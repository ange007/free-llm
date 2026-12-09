# -*- coding: utf-8 -*-
"""A free model on a paid account is a free row: placed as one, held as one, and the account's priced rows stay as they were.

Measured 2026-11-09 on a live gateway: 30 calls and 759,920 prompt tokens to three free models of a subscription account moved none of the account's
windows (rolling 2.0 / weekly 3.0 / monthly 96.0 before and after). The planner still treated every row of a paid account as paid: behind the free rows of a
`paid: tail` lane, outside every `paid: no` lane. And on 2026-11-10 a favoured free model, placed second in five tail lanes, stood fifth in the config: the
vercel copy of the head (a free row of a paid account, so "paid") became the first paid row, and the free rows that may lead were pulled in front of the
favoured one. Plain assertions, offline, every store in a scratch directory: `python3 tests/free-row-on-a-paid-account.py`.

  1. `identity.paid_row`: paid is the account AND a price class above free - the one rule
  2. the planner: a free row of a paid account may lead a `paid: tail` lane and stands in a `paid: no` lane; a priced row of the same account is placed as before
  3. the writer: the written free row of a paid account is not moved behind a free link, a priced one is; no offence is reported for the free one
  4. a favoured row stays in front of the rows that may lead, behind no paid row of the lane
  5. a 429 that names a balance or an allowance, on a free row of a paid account, holds that row (key and model, learned per row) and never the account;
     the same words on a priced row of it still hold the account, and on a free row of an account that is free as a whole too
  6. `learn_429` names no provider: the words of a spent day band are the registry entry's data
"""
import atexit
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(ROOT, "litellm", "model-plan")
GATE = tempfile.mkdtemp(prefix="free-row-gate-")
atexit.register(shutil.rmtree, GATE, ignore_errors=True)
os.environ["QUOTA_GATE_DIR"] = GATE
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(GATE, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(GATE, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(GATE, "providers.yaml")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["GEMINI_API_KEY"] = "fixture-secret-gemini"
os.environ["MISTRAL_API_KEY"] = "fixture-secret-mistral"

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


# ------------------------------------------------------------------------------------------------------------------------ 1. the rule
import identity                                                          # noqa: E402
import lane_policy                                                       # noqa: E402

print("1. identity.paid_row")
check("a paid account's row of price class free is not paid", identity.paid_row(True, identity.FREE) is False)
check("...an included, a priced and an unknown row of it are", all(identity.paid_row(True, c) for c in (identity.INCLUDED, identity.PRICED, identity.UNKNOWN)))
check("...and a row of an account that is not paid is not, whatever its class", not any(identity.paid_row(False, c) for c in (identity.FREE, identity.PRICED, None)))


# ------------------------------------------------------------------------------------------------------------------------ 2-4. the planner
def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/owner-favour.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.") or n == "favours"]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_free_row_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(ROOT, "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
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
    os.environ.pop("FAVOURS_FILE", None)
    return module, live


def model(provider, id_, overall, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall} if overall else {},
           "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def priced(provider, id_, overall):
    return model(provider, id_, overall, free=False, price_in=0.2, price_out=0.4)


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "scratch": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


RATED = [model("nim", "alpha", 80), model("mistral", "bravo", 78), model("groq", "charlie", 76)]
ACCOUNT = "opencode-go"            # the paid account of the fixture: a subscription whose registry entry marks its free models with a suffix
FREEBIE = model(ACCOUNT, "freebie-free", 95)
PRICEY = priced(ACCOUNT, "pricey", 99)


def plan(module, lane, rows, pol):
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


scratch = tempfile.mkdtemp(prefix="free-row-")
atexit.register(shutil.rmtree, scratch, ignore_errors=True)
try:
    module, live = load_model_plan(scratch)
    writer = importlib.import_module("modelplan.writer")
    quota = importlib.import_module("modelplan.quota")
    state = importlib.import_module("modelplan.state")
    favours = importlib.import_module("favours")
    pol_tail = policy(paid={ACCOUNT: True}, paid_tiers=["code"], paid_fallback_only=["code"])       # `code` lets paid stand behind the free ones; `scratch` takes none

    print("2. the planner")
    check("a free row of a paid account is not a paid row; the priced row of it is", not quota.row_paid(FREEBIE, pol_tail) and quota.row_paid(PRICEY, pol_tail))
    check("...and the same free row on an account that is not paid is not either", not quota.row_paid(FREEBIE, policy()))
    chain, said = plan(module, "code", RATED + [FREEBIE, PRICEY], pol_tail)
    check("a `paid: tail` lane: the free row of the paid account may lead it, by its rating", ids(chain)[0] == "freebie-free", ids(chain))
    check("...the priced row of the same account does not lead it (the writer then places it behind every free row, below)", "pricey" in ids(chain) and ids(chain)[0] != "pricey", ids(chain))
    chain, said = plan(module, "scratch", RATED + [FREEBIE, PRICEY], pol_tail)
    check("a `paid: no` lane: the free row of the paid account stands in it", "freebie-free" in ids(chain), ids(chain))
    check("...the priced row of the account does not", "pricey" not in ids(chain), ids(chain))

    print("3. the writer")

    def written(first, rows):
        """A `code` lane written from `rows` through the planner's own `as_entry` (which stamps each row's price class), head first."""
        entries = [writer.as_entry("code" if not i else "code-fb%d" % i, row, link=bool(i)) for i, row in enumerate(rows)]
        for i, entry in enumerate(entries):
            entry["model_name"] = "code" if not i else "code-fb%d" % i
        return {"model_list": entries, "router_settings": {"fallbacks": [{"code": [e["model_name"] for e in entries[1:]]}]}}, entries

    state.reset()
    cfg, entries = written(None, [FREEBIE, RATED[0]])
    check("as_entry stamps the free row of the paid account `free`, the other row not (a subscription's own row is `included`)",
          entries[0]["model_info"]["price_class"] == "free" and writer.as_entry("code", PRICEY)["model_info"]["price_class"] != "free",
          (entries[0]["model_info"].get("price_class"), writer.as_entry("code", PRICEY)["model_info"].get("price_class")))
    check("a free row of a paid account at the head of a `paid: tail` lane is not moved behind a free link", writer.paid_to_the_tail(cfg, pol_tail, {"code": None}) == []
          and not writer.paid_fallback_violations(cfg, pol_tail, {"code": None}))
    cfg, entries = written(None, [PRICEY, RATED[0]])
    check("...a priced row of it is, as before", writer.paid_to_the_tail(cfg, pol_tail, {"code": None}) != [])

    print("4. a favoured row keeps its place in front of the rows that may lead")
    now = time.time()
    CAT_A, CAT_B = model(ACCOUNT, "newcomer-a-free", None), model(ACCOUNT, "newcomer-b-free", None)
    favours.set_favour("%s:newcomer-a-free" % ACCOUNT, now + 86400, "one-day look", ["all"], rank=0, now=now)
    favours.set_favour("%s:newcomer-b-free" % ACCOUNT, now + 86400, "one-day look", ["all"], rank=1, now=now + 1)
    chain, said = plan(module, "code", RATED + [CAT_A, CAT_B], pol_tail)
    check("both favoured rows of the paid account head a `paid: tail` lane, in the owner's order", ids(chain)[:2] == ["newcomer-a-free", "newcomer-b-free"], ids(chain))
    leaders = writer.leading_deployments(chain, "code", pol_tail)
    check("the rows the owner favoured lead by his word (`leading_deployments`), though no rating says so",
          all((module.provider_map.route_prefix(m["provider"]) + m["id"], module.provider_map.base_of(m["provider"]) or "") in leaders for m in chain[:2]), leaders)
    # the 2026-11-10 shape: a PRICED copy of the head stands second (`twin_first`), the favoured second row third, a rated free row behind them
    cfg, entries = written(None, [chain[0], PRICEY, chain[1], RATED[0]])
    moved = writer.paid_to_the_tail(cfg, pol_tail, {"code": leaders})
    order = [e["litellm_params"]["model"].split("/")[-1] for e in cfg["model_list"]]
    check("the pass that moves a paid row back leaves the favoured second row in front of the rated free row", order.index("newcomer-b-free") < order.index("alpha"), (order, moved))
    favours.remove("%s:newcomer-a-free" % ACCOUNT)
    favours.remove("%s:newcomer-b-free" % ACCOUNT)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

# ------------------------------------------------------------------------------------------------------------------------ 5-6. the gateway
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [mistral]\npaid: {google: true}\n")       # google is the fixture's paid account, mistral is free as a whole
sys.modules["litellm"] = None
import asyncio                                                       # noqa: E402,F401
import call_meter                                                    # noqa: E402
import plan_limits                                                   # noqa: E402
import pool_limits                                                   # noqa: E402
import quota_gate                                                    # noqa: E402


class Provider429(Exception):
    status_code = 429


def event(route, text, price_class, n=1):
    prefix, name = route.split("/", 1)
    key = os.environ["GEMINI_API_KEY" if prefix == "gemini" else "MISTRAL_API_KEY"]
    info = {"id": "dep-%s-%d" % (name, n), "price_class": price_class}
    params = {"api_base": "", "api_key": key, "custom_llm_provider": prefix, "model_info": info, "metadata": {"deployment": route, "model_group": "code"}}
    return {"model": name, "custom_llm_provider": prefix, "api_key": "not-the-deployments", "litellm_params": params,
            "exception": Provider429(text), "traceback_exception": ""}


def fresh():
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._POOL_BY_ID.clear()


print("5. a refusal on a free row of a paid account")
GOOGLE_KEY, MISTRAL_KEY = quota_gate._key_name(os.environ["GEMINI_API_KEY"]), quota_gate._key_name(os.environ["MISTRAL_API_KEY"])
NOW = time.time()
WORDS = {"balance": "litellm.RateLimitError: insufficient balance, please recharge",
         "allowance": "litellm.RateLimitError: You exceeded your current quota, please check your plan and billing details. requests per day (RPD): Limit 1000"}
for kind, text in WORDS.items():
    fresh()
    gate = quota_gate.QuotaGate()
    gate._learn_from_failure(event("gemini/free-row-model", text, "free"))
    check("[%s] the free row is held, by (key, model)" % kind, (GOOGLE_KEY, "free-row-model") in quota_gate.HOLDS, list(quota_gate.HOLDS))
    check("[%s] ...and the account is not spent: nothing learned as the basket's, no priced row of it is filtered" % kind, not gate._learned, gate._learned)
    pool_limits.reset()
    store = plan_limits.load()
    if kind == "allowance":
        row = pool_limits.learned_row(GOOGLE_KEY, "free-row-model", NOW)
        check("[%s] ...and its limit is learned on its own row (`pool_limits.learned_row` of its key and model)" % kind, bool(row) and not pool_limits.learned_row(GOOGLE_KEY, "priced-row-model", NOW), row)
    fresh()
    gate = quota_gate.QuotaGate()
    gate._learn_from_failure(event("gemini/priced-row-model", text, "priced"))
    check("[%s] the same words on a priced row of the account hold the account" % kind, "gemini" in gate._learned, gate._learned)
    fresh()
    gate = quota_gate.QuotaGate()
    gate._learn_from_failure(event("mistral/free-account-model", text, "free"))
    check("[%s] ...and on a free row of an account that is free as a whole" % kind, "mistral" in gate._learned, gate._learned)

print("6. learn_429 names no provider")
text = 'litellm.RateLimitError: 429 {"error": {"message": "Rate limit exceeded: free-models-per-day", "metadata": {"headers": {"X-RateLimit-Reset": "%d"}}}}' % int((NOW + 7200) * 1000)
found = quota_gate.learn_429("openrouter/some-model:free", "https://openrouter.ai/api/v1", text, NOW)
check("the account whose registry entry gives those words is learned spent until the reset header's time", bool(found) and found[0] == "openrouter" and abs(found[1] - (NOW + 7200)) < 2, found)
check("...the same words from an account whose entry gives none teach nothing", quota_gate.learn_429("nvidia_nim/some-model", "https://integrate.api.nvidia.com/v1", text, NOW) is None)
check("...and a body without them teaches nothing", quota_gate.learn_429("openrouter/some-model:free", "https://openrouter.ai/api/v1", "429 slow down", NOW) is None)
code_lines = [line for line in open(os.path.join(ROOT, "litellm", "quota_gate.py"), encoding="utf-8").read().splitlines()
              if re.search(r"learn_429|SPENT_DAY|spent_words", line) is None and re.search(r"""["']openrouter["']""", line)]
check("no line of `quota_gate.py` holds the provider's name as a string", not code_lines, code_lines[:3])
words = [m.get("spent_words") for p in json.load(open(os.path.join(ROOT, "litellm", "providers-registry.json"), encoding="utf-8"))["providers"]
         for m in (((p.get("adapter") or {}).get("quota") or {}).get("meters") or []) if m.get("spent_words")]
check("the words are in the registry, on a free-only meter", len(words) == 1 and "free-models-per-day" in words[0], words)

shutil.rmtree(GATE, ignore_errors=True)
print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("free-row-on-a-paid-account: all checks hold")
sys.exit(0)
