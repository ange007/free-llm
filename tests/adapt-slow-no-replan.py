# -*- coding: utf-8 -*-
"""A slow flag or a failing mark moving asks for no replan and does not reach the order.

Measured 2026-11-03 on one gateway (7 days): `quota-replan` ran `model-plan --apply --write` 221 times (~32 a day) because an `--adapt` slow flag moved, and
`ordering.tail_of` counted that flag as "over the lane's bound" though it is relative to the row's own 24 h median (a model at p95 6.8 s was demoted); the
heads of the main lanes changed 26-37 times a day, the review and plan heads swapping between the same two models. The flag is still written (the timeouts
and the failing marks with it); what changed: the exit code of `--adapt` is 0 for both (a failing mark is a gateway hold at call time: tests/failing-head-hold.py), and `tail_of` reads the lane's bound alone.
Plain assertions, offline, every store in a scratch directory: `python3 tests/adapt-slow-no-replan.py`.

  1. `write.adapt_main` after a run that only flips a slow flag: the flag and the timeouts are written, the exit code is 0 and no lane is named
  2. a run that sets a failing mark: the config is written and the exit code is 0, no lane is named
  3. the replan contract (`replan_lanes`, `ADAPT_REPLAN`, `ADAPT_LANES_LINE`) is gone
  4. `ordering.tail_of` ignores a slow flag: 0 inside the lane's bound; the p95 legs (1 over the bound, 2 beyond the link timeout) stand
"""
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

import yaml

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
    """A fresh `model-plan` module with the config, policy and lock paths under `scratch` (as tests/head-failing.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_adapt_slow_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module


HEAD, FALLBACK, OTHER = "nvidia_nim/vendor/head", "openrouter/vendor/fallback", "mistral/vendor/other"
NOW = 1_800_000_000.0


def config():
    return {"model_list": [{"model_name": "condense", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
                           {"model_name": "condense-fb1", "litellm_params": {"model": FALLBACK, "timeout": 120}, "model_info": {}},
                           {"model_name": "strong", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
                           {"model_name": "strong-fb1", "litellm_params": {"model": OTHER, "timeout": 120}, "model_info": {}}]}


def slow_spend():
    """The head answers every call, but in 30 s against a 24 h median of 5 s: the slow flag flips, no failing mark."""
    return [[HEAD, NOW - 100 - i, 30.0, "condense"] for i in range(12)] + [[FALLBACK, NOW - 50 - i, 3.0, "condense"] for i in range(20)]


def failing_spend():
    """The head of `condense` times out 36 of 37 calls: a failing mark on that lane."""
    return ([[HEAD, NOW - i, None, "condense"] for i in range(36)] + [[HEAD, NOW - 100, 3.0, "condense"]]
            + [[FALLBACK, NOW - i, 3.0, "condense"] for i in range(116)])


scratch = tempfile.mkdtemp(prefix="adapt-slow-")
try:
    lp = importlib.import_module("latency_plan")
    module = load_model_plan(scratch)
    write = importlib.import_module("modelplan.write")
    stores = importlib.import_module("modelplan.stores")
    ordering = importlib.import_module("modelplan.ordering")
    state = importlib.import_module("modelplan.state")
    route = importlib.import_module("provider_map").route_prefix

    def adapt(stats):
        """`adapt_main` on a fresh config with `stats` as the spend log. Returns (exit code, config it wrote or None, its output)."""
        with open(module.gateway_store.CONFIG, "w", encoding="utf-8") as fh:
            yaml.safe_dump(config(), fh)
        wrote = []
        real = (stores.load_module, stores.load_policy, module.gateway_store.write_config, lp.load_stats)
        stores.load_module = lambda *a, **k: lp
        stores.load_policy = lambda: {"tiers": {"condense": {"timeout": 120}, "strong": {"timeout": 120}}}
        module.gateway_store.write_config = lambda cfg, why, **k: wrote.append(yaml.safe_load(yaml.safe_dump(cfg)))
        lp.load_stats = lambda now=None, window=0, **k: lp.build_stats(stats, {HEAD: (100, 5.0, 20.0)})
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = write.adapt_main(now=NOW)
        finally:
            stores.load_module, stores.load_policy, module.gateway_store.write_config, lp.load_stats = real
        return code, (wrote[0] if wrote else None), out.getvalue()

    # ---- 1. a slow flag alone ----------------------------------------------------------------------------------------------------------------
    print("1. a slow flag alone")
    code, wrote, said = adapt(slow_spend())
    check("fixture: the head's slow flag flipped and the config was written (the flag stays in the config, as before)",
          wrote is not None and lp.flags(wrote) == {HEAD: True} and "adapt: %s is slow" % HEAD in said, said[-400:])
    check("...no failing mark was set", lp.failing(wrote or {}) == {}, str(lp.failing(wrote or {})))
    check("`--adapt` exits 0 and names no lane: quota-replan runs no planner for a slow flag", code == 0 and "re-plan lanes" not in said, "%s %s" % (code, said[-300:]))

    # ---- 2. a failing mark -------------------------------------------------------------------------------------------------------------------
    print("2. a failing mark")
    code, wrote, said = adapt(failing_spend())
    check("fixture: the head is marked failing on `condense` (written to the config: the gateway holds it out of the lane from there)", wrote is not None and lp.failing(wrote) == {("condense", HEAD): True}, str(lp.failing(wrote or {})))
    check("`--adapt` exits 0 and names no lane: a failing mark asks for no replan either (it is a hold at call time, not a reason to reorder)",
          code == 0 and "re-plan lanes" not in said, "%s %s" % (code, said[-300:]))
    check("...and says the gateway holds it", "the gateway holds it out of the candidate lists" in said, said[-300:])

    # ---- 3. the contract is gone -------------------------------------------------------------------------------------------------------------
    print("3. no replan contract")
    check("`write.replan_lanes`, `latency_plan.ADAPT_REPLAN` and `ADAPT_LANES_LINE` are gone: nothing between `--adapt` and `quota-replan` asks for a plan",
          not hasattr(write, "replan_lanes") and not hasattr(lp, "ADAPT_REPLAN") and not hasattr(lp, "ADAPT_LANES_LINE"))

    # ---- 4. tail_of --------------------------------------------------------------------------------------------------------------------------
    print("4. tail_of")
    pol = {"enabled": ["nim"], "paid": {}, "tiers": {"code": {"want": "quality", "min_quality": 50}}}
    item = {"provider": "nim", "id": "alpha", "quality": 80, "context": 262144, "latency": 1000, "capacity": 1000, "free": True, "tool_call": True,
            "categories": {"coding": 80, "overall": 80}, "price_in": 0.0, "price_out": 0.0}
    state.reset()
    state.ADAPT_SLOW = {route("nim") + "alpha": True, "alpha": True}          # what the old planner loaded from the live rows' slow flags
    check("a route the live config marks slow, inside the lane's bound (no timed calls), counts as 0: it keeps its quality position", ordering.tail_of(item, "code", pol) == 0,
          str(ordering.tail_of(item, "code", pol)))
    check("a route with no flag and no calls reads the same", ordering.tail_of(dict(item, id="beta"), "code", pol) == 0)
    real = (ordering.over_lane_bound, ordering.read_p95)
    try:
        ordering.over_lane_bound = lambda *a, **k: True
        ordering.read_p95 = lambda *a, **k: 20.0
        over = ordering.tail_of(item, "code", pol)
        ordering.read_p95 = lambda *a, **k: 1e6
        beyond = ordering.tail_of(item, "code", pol)
    finally:
        ordering.over_lane_bound, ordering.read_p95 = real
    check("the lane's own bound still counts: a p95 over it (forced here) is 1, beyond the link timeout 2, flag or none", (over, beyond) == (1, 2), str((over, beyond)))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("adapt-slow-no-replan: all checks hold")
sys.exit(0)
