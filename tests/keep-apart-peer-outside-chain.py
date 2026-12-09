# -*- coding: utf-8 -*-
"""`lane_order.keep_apart` with the band's only other model outside the chain.

A lane kept apart from another lane's head (role `apart_from`) puts the other model of its rating band at the head. When that model is not in the lane's chain (its provider is
unsafe mid-chain, so `_cut_midchain` took it out from behind the head, but it may lead) and the chain holds the model that is kept apart, the pass looked for "the peers" behind
the head to stand the model behind, found none, and failed on `max()` of nothing: `rest[:last]` with `last` of -1 is every row but the last. A policy that gives any lane the
rule (`roles: {reasoning: {apart_from: [strong]}}`, which docs/policy.md says it may) stopped the planner with a traceback. With no peer behind the head there is nothing
to stand behind: the head changes and the rest of the chain stays.

Plain assertions, no pytest: `python3 tests/keep-apart-peer-outside-chain.py`. Nothing under /etc/litellm is read.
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
    """A fresh `model-plan` module with the store paths redirected under `scratch` (as tests/review-lane-overall.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_keep_apart_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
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


def model(provider, id_, overall, agentic, capacity):
    return {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": capacity, "free": True, "tool_call": True,
            "categories": {"agentic": agentic}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}


scratch = tempfile.mkdtemp(prefix="keep-apart-")
try:
    pol = {"enabled": ["nim", "mistral"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [], "require_tool_calls": [], "midchain_unsafe": ["mistral"],
           "capacity": {"nim": 57600, "mistral": 2000}, "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False,
           "roles": {"reasoning": {"apart_from": ["strong"]}}, "tiers": {"strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                                                                          "reasoning": {"want": "quality", "min_quality": 60}}}
    rows = [model("nim", "alpha-x", 77.0, 90.0, 57600), model("mistral", "beta-x", 75.0, 60.0, 2000), model("nim", "delta-x", 66.0, 65.0, 57600)]
    module = load_model_plan(scratch)
    lane_order, lane_rules, state = importlib.import_module("modelplan.lane_order"), importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    alpha, beta, delta = (dict(m) for m in rows)
    state.LANE_SUMMARY["strong"] = {"head": alpha}                    # `strong` is headed by alpha-x; `reasoning` is kept apart from it
    try:
        out, crashed = lane_order.keep_apart("reasoning", tiers["reasoning"], [alpha, delta], pol, pool=[alpha, beta, delta]), ""
    except ValueError as error:
        out, crashed = [], str(error)
    ids = [m["id"] for m in out]
    check("the band's only other model (beta-x, outside the chain: its provider is unsafe mid-chain) takes the head and nothing fails", not crashed and ids[:1] == ["beta-x"], crashed or str(ids))
    check("the chain behind it is what it was: nothing leaves, nothing moves (no peer behind the head to stand behind)", ids == ["beta-x", "alpha-x", "delta-x"], str(ids))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all keep-apart checks hold")
sys.exit(0)
