# -*- coding: utf-8 -*-
"""`strong`: the lane's speed bound wins over keeping it apart from `code`, and its head has a first-token cut of its own.

Measured 2026-10-31 on one gateway (spend log, 7 days): `strong` was led by a route of p95 219 s against its 120 s head bound; the only route of its
rating band inside the bound was the model heading `code` (step p95 45-55 s inside its time-box), and the other two routes of the band were over it
(p95 219 s and 186 s). The head over the bound answered 500 of its 3,989 calls after 120 s, and its row's 120 s timeout - a per-read timeout - never
cut a streamed head that thinks.

  1. `lane_order.keep_apart`: where every other model of the rating band is over the lane's head bound, the lane takes the model of the lane it is
     kept apart from, and the plan says so (`bound_wins`); where a model of the band is inside the bound, the lanes are kept apart as before.
  2. `lane_roles`: `strong`'s head is cut at the lower of its own head bound and the room's first-token budget (120 s), its chain budget is that
     cut, one link and the margin (270 s), and the planner writes both on its rows, which is what the gateway's stream deadline reads.

Plain assertions, no pytest: `python3 tests/strong-speed-bound-over-apart.py`. Nothing under /etc/litellm is read.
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
    """A fresh `model-plan` module with the store paths redirected under `scratch` (as tests/lane-heads-capacity-bound-apart.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_strong_speed_%d" % id(scratch)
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


def model(provider, id_, rating, capacity=57600):
    return {"provider": provider, "id": id_, "quality": rating, "context": 262144, "latency": 1000, "capacity": capacity, "free": True,
            "tool_call": True, "categories": {"agentic": rating, "coding": rating, "reasoning": rating, "overall": rating},
            "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}


scratch = tempfile.mkdtemp(prefix="strong-speed-")
try:
    # ---- 1. the bound wins over keeping the lanes apart -----------------------------------------------------------------------------------
    print("1. `strong` kept apart from `code`, under its own head bound")
    module = load_model_plan(scratch)
    lane_order, lane_rules = importlib.import_module("modelplan.lane_order"), importlib.import_module("modelplan.lane_rules")
    state, ordering = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.ordering")
    pol = {"enabled": ["nim", "hetzner", "groq"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [], "require_tool_calls": [], "midchain_unsafe": [],
           "capacity": {"nim": 57600, "hetzner": 2000, "groq": 1000}, "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {},
           "default_lanes": False, "tiers": {"strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                                             "code": {"want": "quality", "min_quality": 40}}}
    rows = [model("hetzner", "vendor/quick-x", 78.2), model("nim", "vendor/slow-x", 77.7), model("groq", "vendor/slower-x", 74.1)]
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    over = set()
    ordering.over_lane_bound = lambda item, name, p, now=None: item.get("id") in over

    def strong():
        """`strong`'s chain after `keep_apart`, with `code` headed by vendor/quick-x, and what the pass said."""
        state.LANE_SUMMARY.clear()
        state.SERVED.clear()
        state.LANE_SUMMARY["code"] = {"head": {"provider": "openrouter", "id": "vendor/quick-x"}}
        quick, slow, slower = (dict(m) for m in rows)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            chain = lane_order.keep_apart("strong", tiers["strong"], [quick, slow, slower], pol, pool=[quick, slow, slower])
        return [m["id"] for m in chain], out.getvalue()

    got, said = strong()
    check("a model of the band inside the bound (both are): the lanes are kept apart, the peer heads `strong`", got[0] == "vendor/slow-x", got)
    over.update({"vendor/slow-x"})
    got, said = strong()
    check("the one peer inside the bound leads (the apart rule applies among the heads within the bound)", got[0] == "vendor/slower-x", (got, said))
    over.update({"vendor/slower-x"})
    got, said = strong()
    check("every other model of the band over the bound: `strong` takes the model that heads `code`, nothing leaves the chain",
          got == ["vendor/quick-x", "vendor/slow-x", "vendor/slower-x"], got)
    check("... and the plan says the speed bound won, naming the lane's bound and the models over it",
          "speed bound wins" in said and "120 s head bound" in said and "vendor/slow-x" in said and "vendor/slower-x" in said, said)
    over.add("vendor/quick-x")
    got, said = strong()
    check("a head over the bound itself is not said to win by the bound (the hold judges it, not this pass)",
          got[0] == "vendor/quick-x" and "speed bound wins" not in said and "left alone" in said, said)
    over.clear()
    rows[1]["categories"]["agentic"], rows[2]["categories"]["agentic"] = 71.0, 72.0
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    got, said = strong()
    check("no peer inside the rating band at all: the head stays and the bound is not named", got[0] == "vendor/quick-x" and "speed bound" not in said, said)

    # ---- 2. the first-token cut of `strong`'s head --------------------------------------------------------------------------------------
    print("2. `strong`'s head is cut by its own role data")
    lane_roles = importlib.import_module("lane_roles")
    spec = lane_roles.role_of("strong")
    cut = lane_roles.head_timeout(spec)
    check("the cut is the lower of the role's head bound and the room's first-token budget: 120 s",
          cut == min(float(spec["head_p95_max"]), lane_roles.first_token_budget(spec)) == 120.0, (cut, spec["head_p95_max"], lane_roles.first_token_budget(spec)))
    check("the chain budget is the cut, one link and the margin, inside the room's patience: 270 s",
          lane_roles.chain_budget(spec) == cut + lane_roles.LINK_SECONDS + lane_roles.CHAIN_MARGIN == 270.0
          and lane_roles.chain_budget(spec) <= lane_roles.ROOM_PATIENCE, lane_roles.chain_budget(spec))
    check("it follows the role: a bound of 200 s is cut at the room's 150 s, one inside the link timeout (100 s) has no clock of its own",
          (lane_roles.head_timeout(lane_roles.role_of("strong", {"roles": {"strong": {"head_p95_max": 200}}})),
           lane_roles.head_timeout(lane_roles.role_of("strong", {"roles": {"strong": {"head_p95_max": 100}}}))) == (150.0, None))
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(pol)
    writer = importlib.import_module("modelplan.writer")
    item = model("nim", "vendor/slow-x", 77.7)
    head, link = writer.as_entry("strong", item), dict(writer.as_entry("strong", item, link=True), model_name="strong-fb1")
    check("the planner writes the head row at the cut and every row of the lane with its budget",
          head["litellm_params"]["timeout"] == 120 and link["litellm_params"]["timeout"] == 120
          and head["model_info"]["chain_budget"] == link["model_info"]["chain_budget"] == 270, (head, link))
    import yaml                                                                       # noqa: E402
    config = os.path.join(scratch, "config.yaml")
    with open(config, "w", encoding="utf-8") as fh:
        yaml.safe_dump({"model_list": [head, link, writer.as_entry("code", item)]}, fh)
    live_timeout = importlib.import_module("live_timeout")
    live_timeout.CONFIG, live_timeout._stamp, live_timeout._checked = config, None, 0.0
    check("the gateway reads `strong`'s budget from its rows, so `stream_deadline` holds its head to the cut; `code` keeps the gateway's own budget",
          live_timeout.lane_budget("strong") == 270.0 and live_timeout.lane_budget("strong-fb1") == 270.0 and not live_timeout.lane_budget("code"),
          (live_timeout.lane_budget("strong"), live_timeout.lane_budget("code")))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all strong speed checks hold")
sys.exit(0)
