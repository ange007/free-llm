# -*- coding: utf-8 -*-
"""Is a route fast enough to lead a lane: one reading of its speed per lane, one answer, a soft bound.

Measured 2026-10-31 on one gateway: the planner answered "is this route fast enough here" in several places that disagreed - a box read on lanes that
never write one, a p50 leg in one rule only, a one-call probe outranking 2,840 timed calls, an untimed route rated under the floor taking a lane's standby
from one 12% over its bound - and the bound was hard to the second (28 s against 25 s kept a route with p50 3.3 s off a lane). Now:

  1. `ordering.read_p95` is the one reading (the step p95 inside a time-box only where the lane writes one: a room loop lane), and `ordering.bound_leg`
     the one answer (p95, p50, late); `over_lane_bound` and `tail_of` agree, and the late leg counts however few answers a route has
  2. a route timed by real traffic (`LATENCY_MIN_CALLS`) is not judged by its probe: not `_unproven`, and its speed is not zeroed
  3. `fast_second` gives the standby only to a timed route at or above the lane's floor
  4. `bound_tolerance` (default 0.2) softens the p95 leg only, and only for a route with `TIMEBOX_MIN_CALLS` timed calls; 0 is the old strict rule

Plain assertions, no pytest: `python3 tests/soft-time-bounds.py`. Fixture stores under a temporary directory; nothing under /etc/litellm is read.
"""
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
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def model(provider, id_, rating, lat=None, over=None, **extra):
    """A catalogue row; `lat` = (n, p50, p95) of its timed calls, `over` = {seconds: calls over} (what a time-box reads)."""
    row = {"provider": provider, "id": id_, "quality": rating, "context": 262144, "latency": 1000, "capacity": 57600, "free": True, "tool_call": True,
           "categories": {"agentic": rating, "coding": rating, "reasoning": rating, "overall": rating}, "bench": None, "checked": None,
           "price_in": 0.0, "price_out": 0.0, "probe_slow": False, "_lat": lat, "_over": over}
    row.update(extra)
    return row


def load_model_plan(scratch, rows=(), late=()):
    """A fresh `model-plan` module with every store path under `scratch`: reliability.json from the rows' `_lat`/`_over`, bench-big.json with a gateway
    tool verdict for every row, slow-routes.json naming the routes in `late`."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_soft_bounds_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    prefix = module.provider_map.route_prefix
    latency, bench = {}, {}
    for m in rows:
        if m.get("_lat"):
            n, p50, p95 = m["_lat"]
            # the latency store files a deployment under its store key, not its route string (35432de, 8b9f6f0: "latency and cache share read the store key alone")
            latency[module.provider_map.store_key(module.provider_map.written_params(m["provider"], m["id"]))] = dict({"n": n, "p50": p50, "p90": p95, "p95": p95}, **({"over": m["_over"]} if m.get("_over") else {}))
        bench["%s|%s" % (m["provider"], m["id"])] = {"tools_ok": True, "tools_rate": 1.0, "big_ok": 2, "big_correct": 2, "big_tries": 2}
    with open(os.path.join(live, "reliability.json"), "w", encoding="utf-8") as fh:
        json.dump({"_latency": {"deployments": latency}}, fh)
    with open(os.path.join(live, "bench-big.json"), "w", encoding="utf-8") as fh:
        json.dump(bench, fh)
    with open(os.path.join(live, "slow-routes.json"), "w", encoding="utf-8") as fh:
        json.dump({"routes": {prefix(m["provider"]) + m["id"]: {"at": time.time()} for m in late}}, fh)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"), ("HEALTH_FILE", "health.json"),
                           ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"), ("BIG_BENCH", "bench-big.json"),
                           ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"), ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [], "require_tool_calls": [],
           "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000}, "model_capacity": {}, "chain_depth": 6,
           "deny": {}, "default_lanes": False,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                     "review": {"want": "quality", "min_quality": 60}}}
    pol.update(overrides)
    return pol


BOX = {"45": 4, "50": 3, "55": 2, "60": 1}         # 2% of 200 calls over 45 s: a 45 s box fits a 60 s bound
QUICK = model("groq", "quick-x", 60.0, lat=(300, 3.0, 20.0))
EDGE_IN = model("nim", "edge-in", 72.0, lat=(300, 10.0, 66.0))           # 10% over code's 60 s, well measured
EDGE_OUT = model("nim", "edge-out", 72.0, lat=(300, 10.0, 75.0))         # 25% over
THIN = model("mistral", "thin-x", 72.0, lat=(50, 10.0, 66.0))            # 10% over, but 50 calls: no band
BOXED = model("mistral", "boxed-x", 74.0, lat=(200, 8.0, 88.0), over=BOX)
STEADY = model("nim", "steady-x", 75.0, lat=(300, 40.0, 150.0))          # strong: 25% over 120; beyond the link timeout
STRONG_IN = model("groq", "strong-in", 75.0, lat=(300, 30.0, 130.0))     # strong: 8% over 120, inside the band; still beyond the link timeout
TYPICAL = model("openrouter-free", "typical-x", 75.0, lat=(300, 65.0, 110.0))   # a typical call over strong's p50 leg (60 s)
SLOW_LEAD = model("mistral", "slow-lead", 80.0, lat=(200, 10.0, 400.0), over=BOX)  # far over a 300 s lane; a box would fit it
LATE = model("nim", "late-x", 70.0, lat=(5, 50.0, 100.0))                # mostly late: 5 answers only
UNTIMED = model("groq", "untimed-x", 70.0)
ROWS = [QUICK, EDGE_IN, EDGE_OUT, THIN, BOXED, STEADY, STRONG_IN, TYPICAL, SLOW_LEAD, LATE, UNTIMED]
LANES = ("code", "strong", "review", "fast", "interactive", "lead")

scratch = tempfile.mkdtemp(prefix="soft-time-bounds-")
try:
    module = load_model_plan(scratch, ROWS, late=[LATE])
    ordering, evidence, settings = (importlib.import_module("modelplan." + n) for n in ("ordering", "evidence", "settings"))
    pol = policy()
    strict = policy(bound_tolerance=0)

    # ---- 1. one reading, one answer ---------------------------------------------------------------------------------------------------------
    check("the late leg counts at 5 answers (too few to know a p95): over a 60 s and a 120 s bound, not a 300 s one, and its tail is 1",
          [ordering.bound_leg(LATE, lane, pol) for lane in ("code", "strong", "review")] == ["late", "late", ""] and ordering.tail_of(LATE, "code", pol) == 1,
          str([ordering.bound_leg(LATE, lane, pol) for lane in ("code", "strong", "review")]))
    check("a time-box is read only where the lane writes one: code (a room loop) reads the 45 s box, fast and lead read the raw p95",
          (ordering.read_p95(BOXED, "code", pol), ordering.read_p95(BOXED, "fast", pol), ordering.read_p95(SLOW_LEAD, "lead", pol)) == (45.0, 88.0, 400.0),
          str((ordering.read_p95(BOXED, "code", pol), ordering.read_p95(BOXED, "fast", pol), ordering.read_p95(SLOW_LEAD, "lead", pol))))
    check("...so the boxed route leads code and is slow for fast; a route four minutes over lead's bound is beyond the link timeout there (a box no lead row has hid it)",
          (ordering.tail_of(BOXED, "code", pol), ordering.tail_of(BOXED, "fast", pol), ordering.tail_of(SLOW_LEAD, "lead", pol)) == (0, 1, 2),
          str((ordering.tail_of(BOXED, "code", pol), ordering.tail_of(BOXED, "fast", pol), ordering.tail_of(SLOW_LEAD, "lead", pol))))
    check("the p50 leg is one rule: a typical call over 60 s is too slow for strong's head, and its tail says so too",
          ordering.bound_leg(TYPICAL, "strong", pol) == "p50" and ordering.tail_of(TYPICAL, "strong", pol) == 1)
    disagree = [(m["id"], lane) for m in ROWS for lane in LANES for p in (pol, strict)
                if ordering.over_lane_bound(m, lane, p) != (ordering.tail_of(m, lane, p) >= 1)]
    check("`over_lane_bound` is true exactly when `tail_of` is 1 or more (no `--adapt` mark), on every route and lane", not disagree, str(disagree))
    check("the speed-first rank and the stalled pick read the same number", ordering.p95_rank(BOXED, "code", pol) == (0, 45.0) and ordering.p95_rank(UNTIMED, "code", pol) == (1, 0.0))

    # ---- 2. measured traffic beats the probe ------------------------------------------------------------------------------------------------
    chain_mod, scoring = importlib.import_module("modelplan.chain"), importlib.import_module("modelplan.scoring")
    timed_slow = dict(QUICK, probe_slow=True)
    untimed_slow = dict(UNTIMED, probe_slow=True)
    picked, _slow = chain_mod.tail("code", pol["tiers"]["code"], [], pol, [timed_slow, untimed_slow])
    check("a probe-slow route with 300 timed calls is not unproven on code; one nobody timed still is",
          not timed_slow.get("_unproven") and untimed_slow.get("_unproven") is True, str([(m["id"], m.get("_unproven")) for m in picked]))
    check("...and the probe zeroes the speed only of the untimed one",
          scoring.measures(dict(timed_slow), "code", pol["tiers"]["code"])["speed"] > 0 and scoring.measures(dict(untimed_slow), "code", pol["tiers"]["code"])["speed"] == 0.0)
    check("the lead reasons no longer say a timed route did not answer the probe", "did not answer the probe in time" not in ordering.lead_reasons(timed_slow, "code", pol))

    # ---- 3. the standby goes to a timed route at or above the floor -----------------------------------------------------------------------------
    head = model("groq", "head-x", 70.0, lat=(300, 3.0, 10.0))
    over = model("nim", "over-x", 70.0, lat=(300, 20.0, 80.0))              # 33% over code's bound
    fresh = model("mistral", "fresh-x", 65.0)                                # nobody timed it
    weak = model("openrouter-free", "weak-x", 40.0, lat=(300, 3.0, 9.0))     # timed, under code's floor of 50
    ready = model("mistral", "ready-x", 60.0, lat=(300, 4.0, 12.0))
    module = load_model_plan(scratch, [head, over, fresh, weak, ready])
    ordering = importlib.import_module("modelplan.ordering")
    check("an untimed route does not take -fb1 from one over the bound (unknown is not fast)", [m["id"] for m in ordering.fast_second("code", [head, over, fresh], pol)][1] == "over-x")
    check("nor does a timed one rated under the lane's floor", [m["id"] for m in ordering.fast_second("code", [head, over, weak], pol)][1] == "over-x")
    check("a timed one at or above the floor does", [m["id"] for m in ordering.fast_second("code", [head, over, fresh, weak, ready], pol)][1] == "ready-x")

    # ---- 4. the soft bound -----------------------------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch, ROWS, late=[LATE])
    ordering, evidence = importlib.import_module("modelplan.ordering"), importlib.import_module("modelplan.evidence")
    check("the default band is 0.2; a negative or non-numeric value is the default, 0 is honoured",
          [evidence.bound_tolerance(p) for p in ({}, {"bound_tolerance": -1}, {"bound_tolerance": "x"}, {"bound_tolerance": None}, strict, {"bound_tolerance": 0.1})]
          == [0.2, 0.2, 0.2, 0.2, 0.0, 0.1])
    check("10% over code's bound with 300 calls is inside it: no leg, tail 0; 25% over is not", ordering.bound_leg(EDGE_IN, "code", pol) == ""
          and ordering.tail_of(EDGE_IN, "code", pol) == 0 and ordering.bound_leg(EDGE_OUT, "code", pol) == "p95")
    check("the band needs TIMEBOX_MIN_CALLS calls: 10% over with 50 calls is over", settings.TIMEBOX_MIN_CALLS == 100 and ordering.bound_leg(THIN, "code", pol) == "p95")
    check("strong: 8% over 120 s is inside (tail 0, though its p95 is past the link timeout); 25% over is the link-timeout class (2), as before",
          (ordering.tail_of(STRONG_IN, "strong", pol), ordering.tail_of(STEADY, "strong", pol)) == (0, 2))
    check("the band leaves the p50 leg alone", ordering.bound_leg(TYPICAL, "strong", pol) == "p50")
    check("with `bound_tolerance: 0` the edge is strict again", ordering.bound_leg(EDGE_IN, "code", strict) == "p95" and ordering.tail_of(STRONG_IN, "strong", strict) == 2)

    # ---- 5. tolerance 0 is the rule as it was (63d0a5e) -------------------------------------------------------------------------------------
    def old_over(item, name, p):
        """`over_lane_bound` as it stood: box-aware p95 or the p50 leg on known routes, else the late leg."""
        bound, row = ordering.lane_head_bound(name, p), evidence.latency_record(item)
        known = bool(row and int(row.get("n") or 0) >= settings.LATENCY_MIN_CALLS)
        box = ordering.boxed_in(item, name, p) if known else None
        if known and ((box["p95"] if box else float(row.get("p95") or 0)) > bound
                      or (bound > evidence.head_p95_limit(p) and float(row.get("p50") or 0) > min(bound / 2, settings.LINK_TIMEOUT_SECONDS))):
            return True
        return bool(evidence.late_routes().get(ordering._route(item)) and bound <= settings.LINK_TIMEOUT_SECONDS)

    def old_tail(item, name, p):
        """`slow_tail` as it stood: the p95 class only, the box read with the bound and without the lane, on every lane."""
        bound, row = ordering.lane_head_bound(name, p), evidence.latency_record(item)
        if not row or int(row.get("n") or 0) < settings.LATENCY_MIN_CALLS:
            return 0
        box = evidence.timebox(item, p, bound=bound)
        p95 = box["p95"] if box else float(row.get("p95") or 0)
        return 0 if p95 <= bound else 1 if p95 <= max(settings.LINK_TIMEOUT_SECONDS, bound) else 2

    moved = [(m["id"], lane) for m in ROWS for lane in LANES if ordering.over_lane_bound(m, lane, strict) != old_over(m, lane, strict)]
    check("at tolerance 0 `over_lane_bound` answers as before on every route and lane", not moved, str(moved))
    differs = sorted({(m["id"], lane) for m in ROWS for lane in LANES if ordering.tail_of(m, lane, strict) != old_tail(m, lane, strict)})
    meant = [("boxed-x", "fast"), ("late-x", "code"), ("late-x", "fast"), ("late-x", "interactive"), ("late-x", "strong"), ("slow-lead", "fast"), ("slow-lead", "lead"),
             ("typical-x", "strong")]
    check("...and `tail_of` too, except where the old one disagreed with it: a box on a lane that writes none, the late and p50 legs",
          differs == meant, str(differs))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

if failed:
    print("\n%d check(s) failed" % len(failed))
    sys.exit(1)
print("\nall checks passed")
