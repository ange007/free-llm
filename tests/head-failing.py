# -*- coding: utf-8 -*-
"""A lane's head that fails its calls is marked failing on that lane (the gateway then holds it out of the lane at call time); the mark clears when it answers again.

Measured 2026-10-23 on one gateway: the head of a condensing lane timed out on 36 of its 37 calls (its fallback answered 116 of 116) and another lane's head on 27 of 28, and both stayed
head all day: the planner's head rules read latency, a day's reliability and a served share of room lanes, and none of them reads "this deployment answered under half of its calls on this
lane in the last hour". `model-plan --adapt` (`latency_plan`) marks a (lane, deployment) `failing`; the gateway holds the marked link out of the lane at call time (tests/failing-head-hold.py) and the planner does
not read the mark; the numbers are one reader (`answering.head_failing_rules`), the demotion of `served` reads them too. Plain assertions: `python3 tests/head-failing.py`.

  1. the rules are data: the shipped defaults are the planner's demotion numbers, the policy's `head_failing:` overrides them, a bad value is ignored; `served` reads the same ones
  2. the mark (`latency_plan`): 36 failures of 37 mark the lane's head, 2 of 37 do not, the failures of another lane do not, one failure alone does not; the mark is per (lane, deployment)
  3. hysteresis: it is not cleared before the dwell, nor between the two shares, is cleared after the dwell on a recovered share, and is let go when nothing can judge it; no reorder gap holds a mark back
  4. the numbers come from the rules handed in (a stricter policy marks what the default does not)
  4b. a lane the route is asked seldom on: under `min_calls` calls, its last `streak` calls failing mark it and as many answering clear it (the evidence of 2026-10-24: a review
     head failed 2 calls of 2 while two links answered 28 and 27); a busy lane is judged by its share alone, so two failures in a row there flip nothing
  5. the planner does not read the mark: with the head (or every link) marked failing the chain keeps its order, `head_blocked`, `head_order`, `head_failed` and the lead reasons say nothing of it, and the
     step-off pass, `answering.head_failing` and `ADAPT_FAILING` are gone (the hold is the gateway's: tests/failing-head-hold.py)
"""
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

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
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/lane-needs-by-role.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_head_failing_%d" % id(scratch)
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


def model(provider, id_, overall, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall}, "bench": None, "checked": None,
           "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "condense": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


def plan(module, lane, rows, pol, marks=()):
    """One lane planned the way a run plans it; `marks` ((lane, route)) is set the way the planner used to load the live config's failing marks. Returns the chain."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    state.reset()
    state.ADAPT_FAILING = {mark: True for mark in marks}          # what the planner once loaded from the live rows: it reads nothing like it now, so a stand-in changes no order
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol)
    return picked


def ids(chain):
    return [m["id"] for m in chain]


HEAD, FALLBACK, OTHER = "nvidia_nim/vendor/head", "openrouter/vendor/fallback", "mistral/vendor/other"
NOW = 1_800_000_000.0


def config(extra=None):
    """The rows `adapt_cfg` reads: the head and its fallback on the `condense` lane, the head again on `strong`."""
    rows = [{"model_name": "condense", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
            {"model_name": "condense-fb1", "litellm_params": {"model": FALLBACK, "timeout": 120}, "model_info": {}},
            {"model_name": "strong", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
            {"model_name": "strong-fb1", "litellm_params": {"model": OTHER, "timeout": 120}, "model_info": {}}]
    rows.extend(extra or [])
    return {"model_list": rows}


def spend(head_failed, head_ok, lane="condense", fallback_ok=116, at=NOW - 600, other_lane_ok=0):
    """The spend log's rows [model, epoch, seconds or None (a timeout), lane] of the evidence: a head that timed out on `head_failed` calls, answered `head_ok`, and its fallback."""
    rows = [[HEAD, at - i, None, lane] for i in range(head_failed)]
    rows += [[HEAD, at - 100 - i, 3.0, lane] for i in range(head_ok)]
    rows += [[FALLBACK, at - i, 3.0, lane] for i in range(fallback_ok)]
    rows += [[HEAD, at - i, 3.0, "strong"] for i in range(other_lane_ok)]
    return rows


scratch = tempfile.mkdtemp(prefix="head-failing-")
try:
    lp = importlib.import_module("latency_plan")
    module = load_model_plan(scratch)
    settings = importlib.import_module("modelplan.settings")
    answering = importlib.import_module("modelplan.answering")
    served = importlib.import_module("modelplan.served")
    state = importlib.import_module("modelplan.state")
    RULES = answering.head_failing_rules(policy())

    # ---- 1. the rules are data ----------------------------------------------------------------------------------------------------------
    check("the shipped numbers are the planner's own: half of the calls must answer (`SERVED_MIN_ANSWERED`), at least `SERVED_MIN_ATTEMPTS` of them, a restore margin of `SERVED_RESTORE_MARGIN`, in the last hour",
          (RULES["answered_min"], RULES["min_calls"], RULES["restore_margin"], RULES["window"])
          == (settings.SERVED_MIN_ANSWERED, settings.SERVED_MIN_ATTEMPTS, settings.SERVED_RESTORE_MARGIN, 3600.0) and RULES["dwell"] == 7200.0 and RULES["max_age"] == 6 * 3600.0
          and RULES["streak"] == settings.HEAD_FAILING_STREAK == 2, str(RULES))
    own = answering.head_failing_rules(policy(head_failing={"answered_min": 0.8, "min_calls": 3, "window_minutes": 30, "dwell_minutes": 10, "restore_margin": 0.05, "max_age_hours": 1, "streak": 3}))
    check("the policy's `head_failing:` overrides each of them",
          (own["answered_min"], own["min_calls"], own["window"], own["dwell"], own["restore_margin"], own["max_age"], own["streak"]) == (0.8, 3, 1800.0, 600.0, 0.05, 3600.0, 3), str(own))
    bad = answering.head_failing_rules(policy(head_failing={"answered_min": "most", "min_calls": 0, "window_minutes": True, "dwell_minutes": -5, "restore_margin": 7, "streak": 0}))
    check("a value that is not a number in range is ignored, the default stands", bad == RULES, str(bad))
    check("no policy at all gives the defaults", answering.head_failing_rules(None) == RULES)

    # `served` demotes a live head that answers under the same share: its numbers are the rules' (a head at 60% answered stays under the default, goes under a stricter policy)
    chain = [model("nim", "head", 80), model("mistral", "next", 78)]
    ctx = {"code": {"ok": 120, "total": 130, "dominant": "next", "dominant_share": 0.9,
                    "models": {served.model_family(chain[0]): {"ok": 7, "attempts": 10, "share": 0.05}, "next": {"ok": 100, "attempts": 100, "share": 0.9}}}}
    state.reset()
    pol = policy()
    kept = served.demote_non_serving_head("code", [dict(chain[0]), dict(chain[1])], pol, served=ctx)
    strict = served.demote_non_serving_head("code", [dict(chain[0]), dict(chain[1])], policy(head_failing={"answered_min": 0.8}), served=ctx)
    check("the served-head demotion reads the same rules: a head that answered 7 of 10 stays at the default share (0.5 + the restore margin, as it is not live) and gives way at a policy share of 0.8",
          ids(kept)[0] == "head" and ids(strict)[0] != "head", "%s %s" % (ids(kept), ids(strict)))

    # ---- 2. the mark ----------------------------------------------------------------------------------------------------------------------
    cfg = config()
    report = lp.adapt_cfg(cfg, lp.build_stats(spend(36, 1), {}), NOW, fail_rules=RULES)
    check("36 failures of 37 calls on a lane mark that lane's head failing, and only it", lp.failing(cfg) == {("condense", HEAD): True} and report["failing"] == [("condense", HEAD, True)],
          "%s %s" % (lp.failing(cfg), report["failing"]))
    check("the fallback that answered every call is not marked, and the same deployment on another lane (no failures there) is not either",
          ("condense", FALLBACK) not in lp.failing(cfg) and ("strong", HEAD) not in lp.failing(cfg))
    check("the mark is on the rows of the lane, with its time: the config row is the state", cfg["model_list"][0]["model_info"]["adapt"].get("failing") is True
          and cfg["model_list"][0]["model_info"]["adapt"].get("failing_at") == NOW and "failing" not in (cfg["model_list"][2]["model_info"].get("adapt") or {}))
    check("a run that marks something is a change the caller writes", report["changed"] is True)
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(2, 35), {}), NOW, fail_rules=RULES)
    check("2 failures of 37 mark nothing", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(1, 0, fallback_ok=0), {}), NOW, fail_rules=RULES)
    check("one failure alone is no evidence (fewer than `min_calls` calls and fewer than `streak`): 1 of 1 marks nothing", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(4, 0), {}), NOW, fail_rules=RULES)
    check("4 failures of 4 are (under `min_calls`, the last `streak` of them failed)", lp.failing(cfg) == {("condense", HEAD): True})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(5, 0), {}), NOW, fail_rules=RULES)
    check("5 failures of 5 are", lp.failing(cfg) == {("condense", HEAD): True})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(2, 5), {}), NOW, fail_rules=RULES)
    check("2 failures of 7 (under half, and too few to be clearly over the timeout share: tests/head-timing-out.py) mark nothing", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(36, 1, at=NOW - 4000), {}), NOW, fail_rules=RULES)
    check("failures older than the window are not counted: 36 of 37 an hour and six minutes ago mark nothing", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(36, 1), {}), NOW)
    check("with no rules handed in nothing is marked (the caller that does not know them keeps what it did)", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(36, 1, lane="strong"), {}), NOW, fail_rules=RULES)
    check("the failures of the same deployment on another lane mark that lane (`strong`), not `condense`", lp.failing(cfg) == {("strong", HEAD): True}, str(lp.failing(cfg)))

    # ---- 3. hysteresis -------------------------------------------------------------------------------------------------------------------
    marked = config()
    lp.adapt_cfg(marked, lp.build_stats(spend(36, 1), {}), NOW, fail_rules=RULES)
    later = NOW + 600                                                                       # ten minutes on: the head answers 20 of 20, the dwell (2 h) has not passed
    quick = lp.adapt_cfg(marked, lp.build_stats(spend(0, 20, at=later - 60), {}), later, fail_rules=RULES)
    check("a head that answers again is not cleared before the dwell", lp.failing(marked) == {("condense", HEAD): True} and quick["failing"] == [], str(quick["failing"]))
    after = NOW + 3 * 3600
    cleared = lp.adapt_cfg(marked, lp.build_stats(spend(0, 20, at=after - 60), {}), after, fail_rules=RULES)
    check("it is cleared after the dwell, on a recovered share, and the planner is told", lp.failing(marked) == {} and cleared["failing"] == [("condense", HEAD, False)], str(cleared["failing"]))
    marked = config()
    lp.adapt_cfg(marked, lp.build_stats(spend(36, 1), {}), NOW, fail_rules=RULES)
    lp.adapt_cfg(marked, lp.build_stats(spend(8, 12, at=after - 60), {}), after, fail_rules=RULES)      # 60% answered: over the entry share, under entry + margin
    check("between the two shares it stays as it was (a share on the line does not flip a head each run)", lp.failing(marked) == {("condense", HEAD): True})
    lp.adapt_cfg(marked, lp.build_stats(spend(9, 11, at=after - 60), {}), after, fail_rules=RULES)      # 55%
    check("...and a share that falls back under half after a clear is marked again at once, with no dwell", lp.failing(marked) == {("condense", HEAD): True})
    lp.adapt_cfg(marked, lp.build_stats([], {}), NOW + 2 * 3600, fail_rules=RULES)
    check("with no calls to judge it by (a stepped-off head is asked less) the mark stands", lp.failing(marked) == {("condense", HEAD): True})
    lp.adapt_cfg(marked, lp.build_stats([], {}), NOW + 7 * 3600, fail_rules=RULES)
    check("...until it is `max_age` old, then it is let go for a fresh look", lp.failing(marked) == {})
    # no reorder gap: a mark is a hold, and a hold that waited would keep calling a dead head. A flag that flipped 10 minutes ago (another deployment) holds nothing back.
    held = config()
    held["model_list"][3]["model_info"] = {"adapt": {"slow": True, "flag_at": NOW - 600, "base": 120, "at": NOW - 600}}
    report = lp.adapt_cfg(held, lp.build_stats(spend(36, 1), {}), NOW, fail_rules=RULES)
    check("a slow flag that flipped 10 minutes ago does not hold the mark back: it is written in this run, and no `held` list is left", lp.failing(held) == {("condense", HEAD): True} and "held" not in report and not hasattr(lp, "REORDER_GAP") and not hasattr(lp, "last_reorder"), str(report))

    # ---- 4. the numbers come from the rules ----------------------------------------------------------------------------------------------
    stricter = answering.head_failing_rules(policy(head_failing={"answered_min": 0.9}))
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(5, 32), {}), NOW, fail_rules=RULES)
    check("5 failures of 37 (86% answered) mark nothing at the default share", lp.failing(cfg) == {})
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(5, 32), {}), NOW, fail_rules=stricter)
    check("...and mark the head under a policy that wants 90% answered: the threshold is the policy's, not a literal", lp.failing(cfg) == {("condense", HEAD): True})
    short = answering.head_failing_rules(policy(head_failing={"window_minutes": 5}))
    cfg = config()
    lp.adapt_cfg(cfg, lp.build_stats(spend(36, 1, at=NOW - 600), {}), NOW, fail_rules=short)
    check("a window of 5 minutes does not see failures from ten minutes ago", lp.failing(cfg) == {})
    old_timeout = {"start_us": int((NOW - 3 * 3600) * 1000000), "end_us": int((NOW - 3 * 3600 + 60) * 1000000), "model": HEAD, "model_id": "id", "model_group": "condense",
                   "status": "failure", "prompt_tokens": 100, "completion_tokens": 0, "error_information": {"error_class": "Timeout"}, "spend_logs_metadata": None}
    seen = []
    long_read = lp.load_stats(now=NOW, read=lambda columns, since: seen.append(since) or [old_timeout], window=10 * 3600)
    short_read = lp.load_stats(now=NOW, read=lambda columns, since: seen.append(since) or [old_timeout])
    check("`load_stats` counts a timeout three hours old for a window longer than the slow flag's evidence when the policy makes it so, and not otherwise",
          len(long_read[HEAD]["timeouts"]) == 1 and HEAD not in short_read, (long_read, short_read))
    check("...from one read, as far back as the day or that window (the later is read)", seen == [NOW - 86400 - 60, NOW - 86400 - 60], seen)

    # ---- 4b. a lane the route is asked seldom on -------------------------------------------------------------------------------------------
    def review_config():
        """The evidence's lane: the head, and two links (`-fb3`, `-fb6`) that answered the reviewer's calls."""
        return {"model_list": [{"model_name": "review", "litellm_params": {"model": HEAD, "timeout": 300}, "model_info": {}},
                               {"model_name": "review-fb3", "litellm_params": {"model": OTHER, "timeout": 120}, "model_info": {}},
                               {"model_name": "review-fb6", "litellm_params": {"model": FALLBACK, "timeout": 120}, "model_info": {}}]}

    def calls(outcomes, at=NOW - 60, step=120, lane="review", model=HEAD):
        """The spend log's rows of one deployment on one lane, `outcomes` oldest first ("f" a timeout, "o" an answer), `step` seconds apart, the newest at `at`."""
        rows = []
        for i, mark in enumerate(reversed(outcomes)):
            rows.append([model, at - i * step, None if mark == "f" else 30.0, lane])
        return rows

    links = calls("o" * 27, model=OTHER, step=40) + calls("o" * 28, model=FALLBACK, step=40)
    cfg = review_config()
    report = lp.adapt_cfg(cfg, lp.build_stats(calls("ff") + links, {}), NOW, fail_rules=RULES)
    check("the evidence: a review head that failed 2 calls of 2 while two links answered 27 and 28 is marked failing on that lane, and the links are not",
          lp.failing(cfg) == {("review", HEAD): True} and report["failing"] == [("review", HEAD, True)], "%s %s" % (lp.failing(cfg), report["failing"]))
    for seq, why in (("ffo", "its last call answered"), ("off", None), ("offf", None), ("ooff", "half of the window answered"), ("fof", "its last two did not both fail")):
        cfg = review_config()
        lp.adapt_cfg(cfg, lp.build_stats(calls(seq) + links, {}), NOW, fail_rules=RULES)
        if why:
            check("%s: not marked (%s)" % (seq, why), lp.failing(cfg) == {}, str(lp.failing(cfg)))
        else:
            check("%s: marked (the last two failed, under half answered)" % seq, lp.failing(cfg) == {("review", HEAD): True}, str(lp.failing(cfg)))
    cfg = review_config()
    lp.adapt_cfg(cfg, lp.build_stats(calls("o" * 16 + "ff", step=60), {}), NOW, fail_rules=RULES)
    check("a busy lane is judged by its share alone: two failures in a row after 16 answers in the hour flip nothing", lp.failing(cfg) == {}, str(lp.failing(cfg)))
    cfg = review_config()
    lp.adapt_cfg(cfg, lp.build_stats(calls("fff"), {}), NOW, fail_rules=answering.head_failing_rules(policy(head_failing={"streak": 4})))
    check("the streak is the policy's: 3 failures in a row mark nothing when it asks for 4", lp.failing(cfg) == {})
    marked = review_config()
    lp.adapt_cfg(marked, lp.build_stats(calls("ff"), {}), NOW, fail_rules=RULES)
    soon = NOW + 1800
    lp.adapt_cfg(marked, lp.build_stats(calls("oo", at=soon - 60), {}), soon, fail_rules=RULES)
    check("a seldom-asked head that answers its next two calls is not cleared before the dwell", lp.failing(marked) == {("review", HEAD): True})
    after = NOW + 3 * 3600
    lp.adapt_cfg(marked, lp.build_stats(calls("fo", at=after - 60), {}), after, fail_rules=RULES)
    check("...nor after it on one answer of two", lp.failing(marked) == {("review", HEAD): True})
    back = lp.adapt_cfg(marked, lp.build_stats(calls("oo", at=after - 60), {}), after, fail_rules=RULES)
    check("...and is cleared after it when its last two calls answered", lp.failing(marked) == {} and back["failing"] == [("review", HEAD, False)], str(back["failing"]))
    check("`failing_verdict` with no call order (an older caller) keeps the share rule alone: 2 failures of 2 are no evidence",
          lp.failing_verdict(False, 0, 2, RULES) is False and lp.failing_verdict(False, 0, 2, RULES, outcomes=[False, False]) is True)

    # ---- 5. the planner does not read the mark ---------------------------------------------------------------------------------------------
    rows = [model("nim", "alpha", 80), model("mistral", "bravo", 78), model("groq", "charlie", 76)]
    route = importlib.import_module("provider_map").route_prefix
    ordering, stability, chain = importlib.import_module("modelplan.ordering"), importlib.import_module("modelplan.stability"), importlib.import_module("modelplan.chain")
    free = plan(module, "code", rows, policy())
    check("fixture: without a mark the best rated route leads the room lane", ids(free)[0] == "alpha", str(ids(free)))
    for lane in ("code", "condense"):
        base = plan(module, lane, rows, policy())
        marked_head = {(lane, route(next(m["provider"] for m in rows if m["id"] == ids(base)[0])) + ids(base)[0])}
        same = plan(module, lane, rows, policy(), marks=marked_head)
        every = plan(module, lane, rows, policy(), marks=[(lane, route(m["provider"]) + m["id"]) for m in rows])
        check("%s: the order of the chain is the same with the head marked failing on the lane (the gateway holds it at call time, `tests/failing-head-hold.py`), and with every link marked" % lane,
              ids(same) == ids(base) and ids(every) == ids(base), "%s %s %s" % (ids(base), ids(same), ids(every)))
    check("a route marked failing on a room lane still heads it: `head_blocked` and `head_order` do not read the mark",
          module.head_blocked(dict(rows[0]), "code", policy()) is False and ids(module.head_order("code", [dict(r) for r in rows], policy()))[0] == "alpha")
    check("the step-off is gone: no `step_off_failing_head` in the stability rules, no `_step_off` pass in the chain, no `head_failing` reader, no `ADAPT_FAILING` singleton, no `failing` leg on `head_blocked` or `may_lead`",
          not hasattr(stability, "step_off_failing_head") and not hasattr(chain, "_step_off") and not hasattr(answering, "head_failing") and "ADAPT_FAILING" not in state.SINGLETONS
          and "failing" not in ordering.head_blocked.__code__.co_varnames[:ordering.head_blocked.__code__.co_argcount] and "failing" not in stability.may_lead.__code__.co_varnames[:stability.may_lead.__code__.co_argcount])
    state.ADAPT_FAILING = {("code", route("nim") + "alpha"): True}
    check("`head_failed` does not give a marked live head up either (it asks about the head's spent, resting and reliability)",
          module.head_failed(dict(rows[0]), "code", policy(), 0.4) == "", module.head_failed(dict(rows[0]), "code", policy(), 0.4))
    check("the lead reasons do not name a mark", not any("failing" in why for why in module.lead_reasons(dict(rows[0]), "condense", policy())))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all head-failing checks hold")
sys.exit(0)
