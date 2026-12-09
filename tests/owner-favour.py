# -*- coding: utf-8 -*-
"""The owner's favour: a deployment he names leads the lanes he names, for the days he names, whatever its rating.

Measured 2026-11-08: free models that no leaderboard rates yet sometimes do very well, and the only way into a lane was our own measured-rating
auditions - slow, a few models an hour, and never the head. The owner asked for a way to say "this one first, for some days". Plain assertions, offline,
every store in a scratch directory: `python3 tests/owner-favour.py`.

  1. a favoured unrated free model heads the lane, ahead of every rated one; without the favour it is in no lane at all (the lane's rating floor)
  2. several favours: in a lane they lead in `rank` order, equal ranks in the order they were set, ahead of every rated model
  3. `lanes`: a favour that names one lane leads that lane only; `all` leads every lane it passes the hard checks for
  4. the hard checks stand: not free, too small a context window, no tool calls - not placed, and the plan says which check and why
  5. an ended favour is not read, a removed one is gone: the next plan is the one without it
  6. the same deployment set twice is one favour (the later replaces); the store holds what was set, read again by a fresh reader
  7. the plan's notes name the lane, the end and the reason; the written row carries them (`model_info.favour`)
  8. the live config's favoured head is no incumbent: no head tenure keeps it in front after the favour has ended
  9. the CLI: set, list and remove, through the same writer
"""
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")
TOOL = os.path.join(HERE, "..", "litellm", "model-favour")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/room-start-planner.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.") or n == "favours"]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_favour_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)

    def put(attr, filename):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)

    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"),
                           ("HEALTH_FILE", "health.json"), ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        put(attr, filename)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    os.environ.pop("FAVOURS_FILE", None)                       # the store sits beside the scratch config
    return module, live


def model(provider, id_, overall, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall} if overall else {},
           "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "reasoning": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


RATED = [model("nim", "alpha", 80), model("mistral", "bravo", 78), model("groq", "charlie", 76), model("openrouter-free", "delta", 60)]


def plan(module, lane, rows, pol):
    """One lane planned the way a run plans it (`plan_lane`). Returns (chain, stdout)."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    state.reset()
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol)
    return picked, out.getvalue()


def ids(chain):
    return [m["id"] for m in chain]


scratch = tempfile.mkdtemp(prefix="owner-favour-")
try:
    module, live = load_model_plan(scratch)
    favours = importlib.import_module("favours")
    gateway_store = module.gateway_store
    state = importlib.import_module("modelplan.state")
    ordering = importlib.import_module("modelplan.ordering")
    writer = importlib.import_module("modelplan.writer")
    now = time.time()
    store = gateway_store.store_path("favours")
    check("the store is the gateway's own `favours` store, beside its config", os.path.dirname(store) == live and store.endswith("favours.json"), store)
    NEW = model("openrouter-free", "newcomer-free", None)
    ROWS = RATED + [NEW]

    # 1. the unrated model is in no lane without a favour; with one it heads
    chain, said = plan(module, "code", ROWS, policy())
    check("without a favour an unrated model is in no lane: the rating floor keeps it out", "newcomer-free" not in ids(chain) and "favour" not in said, ids(chain))
    check("`favours.live` of an empty store is empty", favours.live(now) == [])
    favours.set_favour("openrouter-free:newcomer-free", now + 86400, "owner: unrated free model, one-day look", ["all"], now=now)
    chain, said = plan(module, "code", ROWS, policy())
    check("a favoured unrated free model heads the lane, ahead of every rated one", ids(chain)[0] == "newcomer-free" and set(ids(chain)[1:]) >= {"alpha", "bravo"}, ids(chain))
    check("...and the rated links keep the order they had", ids(chain)[1:] == ids(plan(module, "code", RATED, policy())[0]), ids(chain))
    check("the plan's notes name the lane, the end and the reason",
          "code: favour - newcomer-free (openrouter-free) leads, until %s" % favours.until_text(now + 86400) in said and "one-day look" in said, said)
    check("no `[!!]` alarm for a favoured head under the floor", "NO model that clears" not in said, said)
    check("the placed row carries the favour for the writer", chain[0].get("_favour", {}).get("until") == int(now + 86400), str(chain[0].get("_favour")))
    entry = writer.as_entry("code", chain[0])
    check("the written row says who favoured it, until when and why (`model_info.favour`)",
          entry["model_info"]["favour"]["why"] == "owner: unrated free model, one-day look" and entry["model_info"]["favour"]["until"] == int(now + 86400),
          str(entry.get("model_info")))
    check("the favoured row of one lane does not mark the shared catalogue row", "_favour" not in NEW)

    # 2. several favours: rank, then the time set, ahead of every rated model
    second = model("nim", "second-free", None)
    third = model("groq", "third-free", None)
    ROWS3 = RATED + [NEW, second, third]
    favours.set_favour("nim:second-free", now + 86400, "second", ["all"], rank=1, now=now + 1)
    favours.set_favour("groq:third-free", now + 86400, "third", ["all"], rank=1, now=now + 2)
    favours.set_favour("openrouter-free:newcomer-free", now + 86400, "first, set again", ["all"], rank=2, now=now + 3)       # replaces the earlier favour of the name
    chain, said = plan(module, "code", ROWS3, policy())
    check("favours lead in `rank` order, equal ranks in the order they were set, then the rated models",
          ids(chain)[:3] == ["second-free", "third-free", "newcomer-free"] and ids(chain)[3] in {"alpha", "bravo", "charlie", "delta"}, ids(chain))
    rows = favours.stored()
    check("the same deployment set twice is one favour, the later one", [r["name"] for r in rows].count("openrouter-free:newcomer-free") == 1
          and next(r for r in rows if r["name"] == "openrouter-free:newcomer-free")["why"] == "first, set again", str(rows))
    reread = json.load(open(store, encoding="utf-8"))
    check("the store on disk holds all three, for a fresh reader (a restart reads the same file)", len(reread["favours"]) == 3 and all("set_at" in r and "by" in r for r in reread["favours"]), str(reread))
    del sys.modules["favours"]
    check("...a freshly imported reader sees the same live favours", [r["name"] for r in importlib.import_module("favours").live(now)] ==
          ["nim:second-free", "groq:third-free", "openrouter-free:newcomer-free"])

    # 3. lanes
    favours.set_favour("nim:second-free", now + 86400, "second", ["reasoning"], rank=1, now=now + 1)
    chain_code, _ = plan(module, "code", ROWS3, policy())
    chain_reasoning, said = plan(module, "reasoning", ROWS3, policy())
    check("a favour that names `reasoning` does not lead `code`; the `all` ones lead both",
          "second-free" not in ids(chain_code)[:2] and ids(chain_reasoning)[0] == "second-free" and ids(chain_code)[0] == "third-free", "%s | %s" % (ids(chain_code), ids(chain_reasoning)))

    # 4. the hard checks
    for lane_claim, row, word in (("not free", model("openrouter-free", "paid-new", None, free=False, price_in=1.0, price_out=2.0), "free price class"),
                                  ("a context window under the lane's requests", model("openrouter-free", "small-new", None, context=8000), "context"),
                                  ("no tool calls", model("openrouter-free", "notools-new", None, tool_call=False), "tools")):
        name = "openrouter-free:" + row["id"]
        favours.set_favour(name, now + 86400, "check", ["code"], now=now + 5)
        chain, said = plan(module, "code", RATED + [row], policy(min_context=100000))
        check("%s: not placed" % lane_claim, row["id"] not in ids(chain), ids(chain))
        check("...and the plan says it was not placed and why (%s)" % word, "favour NOT placed - %s" % name in said and word in said.split("favour NOT placed - %s" % name)[1].split("\n")[0].lower(), said)
        favours.remove(name)
    favours.set_favour("openrouter-free:no-such-model", now + 86400, "absent", ["code"], now=now + 6)
    chain, said = plan(module, "code", ROWS, policy())
    check("a favour naming no deployment of the pool is reported, not placed", "favour NOT placed - openrouter-free:no-such-model" in said and "no deployment of that name" in said, said)
    favours.remove("openrouter-free:no-such-model")

    paid_row = model("openrouter-free", "paidlane-new", None, _prepaid=True)       # a paid account's included row: free to the lane, yet a paid row
    favours.set_favour("openrouter-free:paidlane-new", now + 86400, "paid lane", ["scratch"], now=now + 7)
    pol_paid = policy(paid={"openrouter-free": True}, paid_tiers=["code"])      # only `code` takes a paid account: `scratch` takes none
    pol_paid["tiers"]["scratch"] = {"want": "quality", "min_quality": 50}              # a lane no role names: it takes no deployment of a paid account
    chain, said = plan(module, "scratch", RATED + [paid_row], pol_paid)
    check("a lane that takes no paid row says so, and does not place a favour of one",
          "paidlane-new" not in ids(chain) and "favour NOT placed - openrouter-free:paidlane-new" in said and "takes no paid row" in said, said)
    favours.remove("openrouter-free:paidlane-new")

    # a paid account's deployment of price class free (a stated price of zero) may head a `paid: tail` lane: measured 2026-11-09, 30 calls and 760k
    # prompt tokens to three such models left every window of the subscription unchanged; one that is not of class free (here an included row) may not
    tail_row = model("openrouter-free", "tail-new", None)
    incl_row = model("openrouter-free", "incl-new", None, _prepaid=True)
    favours.set_favour("openrouter-free:tail-new", now + 86400, "tail lane", ["code", "reasoning"], now=now + 8)
    favours.set_favour("openrouter-free:incl-new", now + 86400, "included", ["code"], now=now + 9)
    pol_tail = policy(paid={"openrouter-free": True}, paid_fallback_only=["code"])           # `code` lets a paid account stand behind the free ones only; `reasoning` is open
    chain, said = plan(module, "code", RATED + [tail_row, incl_row], pol_tail)
    check("a `paid: tail` lane places a favour of a paid account's deployment of price class free at its head",
          ids(chain)[0] == "tail-new" and "code: favour - tail-new" in said, said)
    check("...and refuses one that is not of class free, saying why", "incl-new" not in ids(chain)[:2] and "favour NOT placed - openrouter-free:incl-new" in said and "paid: tail" in said and "not of price class free" in said, said)
    chain, said = plan(module, "reasoning", RATED + [tail_row], pol_tail)
    check("...while a lane open to a paid account places it too", ids(chain)[0] == "tail-new", ids(chain))
    favours.remove("openrouter-free:tail-new")
    favours.remove("openrouter-free:incl-new")
    # the writer: a favoured row of class free in a `paid: tail` lane is not moved behind the free ones; the same row with no favour is
    paid_pol = policy(paid={"opencode-go": True}, paid_fallback_only=["code"])
    state.reset()
    def entries(stamp):
        head = writer.as_entry("code", model("opencode-go", "stamped-new", None))
        head["model_info"] = dict(head.get("model_info") or {}, price_class="free")
        if stamp:
            head["model_info"]["favour"] = {"name": "opencode-go:stamped-new", "until": 1}
        return {"model_list": [head, dict(writer.as_entry("code-fb1", model("nim", "alpha", 80), link=True), model_name="code-fb1")],
                "router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}}
    check("the writer leaves a paid account's head of price class free in front of a free link, favoured or not (`identity.paid_row`)",
          writer.paid_to_the_tail(entries(False), paid_pol, {"code": None}) == [] and writer.paid_to_the_tail(entries(True), paid_pol, {"code": None}) == []
          and not writer.paid_fallback_violations(entries(True), paid_pol, {"code": None}))
    included = entries(True)
    included["model_list"][0]["model_info"]["price_class"] = "included"
    check("...and moves a head of any other class behind it, favoured or not", writer.paid_to_the_tail(included, paid_pol, {"code": None}) != [])

    # 5. ended and removed
    favours.remove("nim:second-free")
    favours.remove("groq:third-free")
    with open(store, encoding="utf-8") as fh:
        data = json.load(fh)
    for row in data["favours"]:
        row["until"] = now - 1
    gateway_store.write_json("favours", data)
    check("an ended favour is not live", favours.live(now) == [] and len(favours.stored()) == 1)
    chain, said = plan(module, "code", ROWS, policy())
    check("after `until` the next plan is the one without it", ids(chain) == ids(plan(module, "code", RATED, policy())[0]) and "favour" not in said, ids(chain))
    favours.set_favour("openrouter-free:newcomer-free", now + 3600, "again", ["all"], now=now)
    check("a write drops the ended favours", len(favours.stored()) == 1)
    check("remove takes it back; a second remove says there was none", favours.remove("openrouter-free:newcomer-free") and not favours.remove("openrouter-free:newcomer-free"))
    chain, said = plan(module, "code", ROWS, policy())
    check("removed: the plan is the one without it", "newcomer-free" not in ids(chain), ids(chain))
    refused = []
    for args in (("nobody", now + 60, "x"), ("a:b", now - 60, "x"), ("a:b", now + 60, ""), ("a:b", now + 60, "x", [])):
        try:
            favours.set_favour(*args)
        except favours.Refused as why:
            refused.append(str(why))
    check("a name with no `<provider>:<model>` shape, an end in the past, no reason or no lanes is refused", len(refused) == 4, str(refused))

    # 8. a favoured live head is no incumbent
    config = {"model_list": [
        {"model_name": "code", "litellm_params": {"model": "openrouter/newcomer-free"}, "model_info": {"favour": {"until": 1, "why": "x"}, "head_since": 5}},
        {"model_name": "code-fb1", "litellm_params": {"model": "nim/alpha"}},
        {"model_name": "code-fb2", "litellm_params": {"model": "mistral/bravo"}}],
        "router_settings": {"fallbacks": [{"code": ["code-fb1", "code-fb2"]}]}}
    import yaml
    with open(gateway_store.CONFIG, "w", encoding="utf-8") as fh:
        yaml.safe_dump(config, fh)
    state.reset()
    ordering._read_live_lanes()
    positions = state._PREVIOUS["map"].get("code", {})
    keyed = lambda route: importlib.import_module("provider_map").store_key({"model": route}) or route      # noqa: E731  (the live chain keys a deployment)
    check("the favoured live head is not a previous member; the link behind it is read as the head", keyed("openrouter/newcomer-free") not in positions and positions.get(keyed("nim/alpha")) == 0
          and ordering.head_since("code") is None, str(positions))

    # 9. the CLI, through the same writer
    env = dict(os.environ, FAVOURS_FILE=os.path.join(scratch, "cli-favours.json"), LITELLM_CONFIG=gateway_store.CONFIG, LITELLM_CATALOG=os.path.join(live, "model-catalog.json"))
    with open(env["LITELLM_CATALOG"], "w", encoding="utf-8") as fh:
        json.dump({"models": {"openrouter-free": [NEW]}}, fh)

    def tool(*args):
        done = subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, text=True, env=env, timeout=120)
        return done.returncode, done.stdout + done.stderr
    code, out = tool("set", "openrouter-free:newcomer-free", "--days", "1", "--why", "one-day look", "--no-plan")
    check("`set` stores the favour and says its end", code == 0 and ("favour set: openrouter-free:newcomer-free" in out or "favour set: openrouter:newcomer-free" in out) and "until" in out, out)   # the identity layer's public name of the account
    code, out = tool("list")
    check("`list` shows it live with its lanes, end and reason", code == 0 and "live" in out and "all" in out and "one-day look" in out, out)
    code, out = tool("set", "openrouter-free:unknown-model", "--days", "1", "--why", "x", "--no-plan")
    check("`set` of a name the catalogue does not list is refused (exit 2)", code == 2 and "catalogue lists no deployment" in out, out)
    code, out = tool("set", "openrouter-free:newcomer-free", "--why", "x", "--no-plan")
    check("`set` without an end is refused", code == 2 and "--days" in out, out)
    code, out = tool("remove", "openrouter-free:newcomer-free", "--no-plan")
    check("`remove` takes it back", code == 0 and "favour removed" in out, out)
    code, out = tool("list")
    check("...and `list` says there are none", "no favours" in out, out)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("owner-favour: all checks hold")
sys.exit(0)
