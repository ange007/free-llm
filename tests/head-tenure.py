# -*- coding: utf-8 -*-
"""A lane's head that still works keeps the head for its tenure, counted from when it TOOK the head - one rule, every pass.

Measured 2026-10-26 on a live gateway, 552 snapshots of config.yaml over 7 days: 222 changes of a lane's head, 89 of them back
to a head that had left the lane in the 6 h before. The owner's rule (`plan_gate`: one margin and one dwell for every member, the head
included) counted the head's dwell from `model_info.since` - when the route entered the lane - so a member of many days that took the
head an hour ago had always served it, and the next swing (a lead penalty, a rating, a quality class, another lane's head) moved it
again; 166 of the 222 left no `replaces` line at all. Now every config writer stamps `model_info.head_since` on each lane's head
(`gateway_store.stamp_heads`, in `write_config`), and the planner puts a live head that still works back in front while that stamp is
younger than `dwell_hours` (`stability.keep_head_tenure`, the last step of `_hold`). Plain assertions, nothing under /etc/litellm:
`python3 tests/head-tenure.py`.

  1. `stamp_heads`: carried while the same route leads, `now` when another takes the head, none for a head that led before the record
     and none on a row that does not lead; `write_config` stamps for every writer; the stamp is not a row change (no restart, no live row)
  2. `keep_head_tenure`: a working head inside its tenure goes back in front, the provider head counts follow it
  3. ... and does not when the tenure is over, unknown, or the head failed, may not lead, lacks a measured requirement, or another
     lane's head took its provider; nor when the live head already leads or left the chain
  4. `_hold` runs it after every other head rule of its own, and the passes after `_hold` (failing, not serving, apart) still judge it
"""
import copy
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/hold-member-identity.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_head_tenure_%d" % id(scratch)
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
    return module


def model(provider, id_, overall):
    return {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
            "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall},
            "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}


def entry(name, model_id, **info):
    out = {"model_name": name, "litellm_params": {"model": model_id, "timeout": 120}}
    if info:
        out["model_info"] = dict(info)
    return out


def lane_config(head, links, head_info=None):
    rows = [entry("code", head, **(head_info or {}))] + [entry("code-fb%d" % i, m) for i, m in enumerate(links, 1)]
    return {"model_list": rows, "router_settings": {"fallbacks": [{"code": ["code-fb%d" % i for i in range(1, len(links) + 1)]}]}}


def head_row(cfg):
    return next(r for r in cfg["model_list"] if r["model_name"] == "code")


scratch = tempfile.mkdtemp(prefix="head-tenure-")
try:
    module = load_model_plan(scratch)
    import yaml
    gateway_store = module.gateway_store
    state, ordering = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.ordering")
    stability, writer = importlib.import_module("modelplan.stability"), importlib.import_module("modelplan.writer")
    plan_gate = importlib.import_module("plan_gate")
    now = time.time()

    # ---- 1. the stamp -----------------------------------------------------------------------------------------------------------------
    print("1. gateway_store.stamp_heads")
    before = lane_config("prov/a", ["prov/b"], {"head_since": 1000})
    same = lane_config("prov/a", ["prov/c"])
    check("the same route leads: its head_since is carried", gateway_store.stamp_heads(before, same, now) == []
          and head_row(same)["model_info"]["head_since"] == 1000, head_row(same))
    moved = lane_config("prov/b", ["prov/a"])
    moved["model_list"][1]["model_info"] = {"head_since": 1000, "since": 5}            # a writer copied the old head's info onto its new row
    check("another route takes the head: stamped now, and the lane is reported", gateway_store.stamp_heads(before, moved, now) == ["code"]
          and head_row(moved)["model_info"]["head_since"] == int(now), head_row(moved))
    check("the former head, now a link, carries no head_since (its other info stays)", moved["model_list"][1]["model_info"] == {"since": 5},
          moved["model_list"][1])
    old = lane_config("prov/a", ["prov/b"])
    kept = lane_config("prov/a", ["prov/b"])
    check("a head that led before the record keeps none (it has served its tenure)", gateway_store.stamp_heads(old, kept, now) == []
          and "head_since" not in (head_row(kept).get("model_info") or {}), head_row(kept))
    shared = {"since": 5}
    twin = lane_config("prov/b", ["prov/a"])
    twin["model_list"][0]["model_info"] = shared
    twin["model_list"][1]["model_info"] = shared
    gateway_store.stamp_heads(before, twin, now)
    check("two rows that share one model_info dict: only the head is stamped", "head_since" in twin["model_list"][0]["model_info"]
          and "head_since" not in twin["model_list"][1]["model_info"])
    single = {"model_list": [entry("vision", "prov/v")]}
    gateway_store.stamp_heads({"model_list": [entry("vision", "prov/w")]}, single, now)
    check("a group with no chain is not a lane: no stamp", "model_info" not in single["model_list"][0])
    plain, stamped = entry("code", "prov/a"), entry("code", "prov/a", head_since=123)
    check("head_since is not a row change: same row digest, so no restart and no live row", gateway_store._row_digest(plain)
          == gateway_store._row_digest(stamped) and "head_since" in gateway_store.PLANNER_INFO)
    path = os.path.join(scratch, "write-config.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(before, fh)
    gateway_store.write_config(lane_config("prov/b", ["prov/a"]), "a repair", path=path, before=before, lanes=(), preserve_order=False)
    written = gateway_store.load_config(path)
    check("write_config stamps for every writer (a repair here)", (head_row(written).get("model_info") or {}).get("head_since", 0) >= int(now),
          head_row(written))

    # ---- 2./3. the rule ----------------------------------------------------------------------------------------------------------------
    print("2. stability.keep_head_tenure")
    POLICY = {"enabled": ["nim", "groq"], "paid": {}, "tiers": {}}
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(POLICY)
    incumbent, challenger, third = model("nim", "vendor/incumbent", 70.0), model("groq", "vendor/challenger", 80.0), model("groq", "vendor/third", 60.0)
    rules = plan_gate.policy(POLICY)

    def live(head_since):
        """The live config: `incumbent` leads `code` (stamped `head_since`), `challenger` behind it."""
        cfg = {"model_list": [writer.as_entry("code", incumbent), dict(writer.as_entry("code", challenger, link=True), model_name="code-fb1")],
               "router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}}
        if head_since is not None:
            cfg["model_list"][0]["model_info"] = dict(cfg["model_list"][0].get("model_info") or {}, head_since=head_since)
        with open(gateway_store.CONFIG, "w", encoding="utf-8") as fh:
            yaml.safe_dump(cfg, fh)
        state._PREVIOUS.clear()
        state.HEAD_COUNT.clear()
        state.HEAD_COUNT.update({"groq": 1})

    works = {"failed": "", "lead": True, "gaps": []}
    stability.head_failed = lambda item, name, pol, limit: works["failed"]
    stability.may_lead = lambda item, lane, pol: works["lead"]
    ordering.head_gaps = lambda item, name, tier, pol: list(works["gaps"])

    def run(head_since, picked=None, taken=None, counted="groq"):
        live(head_since)
        return [m["id"] for m in stability.keep_head_tenure("code", {}, list(picked or [challenger, incumbent, third]), POLICY,
                                                             heads_taken=taken, now=now, counted=counted)]

    taken = {"groq"}
    got = run(now - 3600, taken=taken)
    check("took the head 1 h ago and works: it goes back in front", got == ["vendor/incumbent", "vendor/challenger", "vendor/third"], got)
    check("... the head counts and the taken providers follow it", state.HEAD_COUNT.get("nim") == 1 and state.HEAD_COUNT.get("groq") == 0
          and taken == {"nim"}, (dict(state.HEAD_COUNT), taken))
    taken = {"nim"}
    got = run(now - 3600, taken=taken, counted="nim")
    check("the incumbent's provider counted by this lane itself is not another lane's head: it goes back, the counts stay",
          got[0] == "vendor/incumbent" and state.HEAD_COUNT.get("groq") == 1 and taken == {"nim"}, (got, dict(state.HEAD_COUNT), taken))
    taken = {"groq"}
    got = run(now - 3600, taken=taken, counted=None)
    check("a lane the head count leaves alone: it goes back, no count moves", got[0] == "vendor/incumbent" and taken == {"groq"}
          and state.HEAD_COUNT == {"groq": 1}, (got, dict(state.HEAD_COUNT), taken))
    print("3. when it does not")
    check("tenure over (25 h of a %g h dwell): the new head stands" % rules["dwell_hours"],
          run(now - 25 * 3600)[0] == "vendor/challenger")
    check("no head_since (it led before the record): the new head stands", run(None)[0] == "vendor/challenger")
    for key, value, why in (("failed", "it is failing its recent calls on this lane", "it failed"), ("lead", False, "it may no longer lead"),
                            ("gaps", ["its tool call is not measured"], "it lacks a measured requirement")):
        saved = works[key]
        works[key] = value
        check("%s: the new head stands" % why, run(now - 3600)[0] == "vendor/challenger")
        works[key] = saved
    check("another lane's head took its provider this run: diversity wins", run(now - 3600, taken={"nim"})[0] == "vendor/challenger")
    check("the live head already leads: unchanged", run(now - 3600, picked=[incumbent, challenger]) == ["vendor/incumbent", "vendor/challenger"])
    check("the live head left the chain: unchanged", run(now - 3600, picked=[challenger, third]) == ["vendor/challenger", "vendor/third"])
    check("the stamp read is the live head's own", (live(now - 7200) or True) and ordering.head_since("code") == now - 7200)

    # ---- 4. where it runs ---------------------------------------------------------------------------------------------------------------
    print("4. the pipeline")
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "chain.py"), encoding="utf-8") as fh:
        source = fh.read()
    hold = source[source.index("def _hold(lane, picked):"):source.index("def _kept_apart(lane, picked):")]
    check("`_hold` runs it last, after hold_members, hold_head and measured_head_first, and not for an urgent lane",
          hold.index("keep_head_tenure") > hold.index("measured_head_first") > hold.index("hold_head") > hold.index("hold_members")
          and hold.index("keep_head_tenure") > hold.index("URGENT"))
    check("... with the provider this lane is counted on (the run's HEAD_COUNT delta since the lane began)",
          "counted=counted" in hold and "lane.counts_before" in hold and "counts_before=dict(_state.HEAD_COUNT)" in source)
    passes = source[source.index("PASSES = ("):]
    check("the not-serving and apart passes still run after `_hold`",
          passes.index("_hold") < passes.index("_serve") < passes.index("_apart") and "_step_off" not in passes)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
