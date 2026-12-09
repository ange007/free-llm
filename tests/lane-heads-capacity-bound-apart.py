# -*- coding: utf-8 -*-
"""Why so few providers could head an agent lane, and why `strong` kept the room's own model: three rules, each at its one place.

Measured 2026-10-26 on one gateway (`model-plan --check`, read-only): `strong` had one provider with a head that passes, `review` and `plan`
two. The best route of `strong` (rated 78.2 agentic, 1,700 calls a day served as a fallback) was refused as a head of every lane for
"daily allowance 0": its provider was added from the panel, the policy's `capacity:` has no line for it, and the planner read a missing
line as 0 while the provider's registry entry declares 2,000 a day. Once it could lead, `strong` still kept a head whose real p95 was
197 s against the lane's 120 s bound, because a live head is held unless a challenger is 5 points better. Plain assertions, no pytest:
`python3 tests/lane-heads-capacity-bound-apart.py`. Nothing under /etc/litellm is read.

  1. capacity: the policy's line wins (a 0 too), then a `model_capacity` pattern, then the registry's declared day (`our_day`, else `day`), else 0;
     `lane_policy.recommend_for` sizes a provider by the same figure; no registry entry declares a request-size cap as a day
  2. the head bound: a live head over the lane's bound gives way to a challenger that may lead inside it, inside the dwell too (a head that may
     not lead is not held by the dwell: `plan_gate.hold_members` and `keep_head_tenure` agree); not to a challenger over the bound too, not on a
     lane that is not a room loop; the members behind the head are not judged by it
  3. `strong` is kept apart from `code`: the model that heads `code`, or that really serves it (`lane_served.serves`), does not head `strong`
     where a peer of its rating band can; a share under the bar, or no peer, leaves the head alone
  4. the report's `providers with a head that passes` counts a route only when the lane's own head rules admit it (`preview.lead_block`):
     a lead penalty of 0 under the floor or over the head bound is not a head that passes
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
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/head-tenure.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_heads_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"),
                           ("HEALTH_FILE", "health.json"), ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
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


scratch = tempfile.mkdtemp(prefix="lane-heads-")
try:
    module = load_model_plan(scratch)
    provider_map, lane_policy = module.provider_map, importlib.import_module("lane_policy")
    limits = importlib.import_module("modelplan.limits")

    # ---- 1. capacity ------------------------------------------------------------------------------------------------------------------
    print("1. a provider's daily capacity")
    hetzner = provider_map.entry_of("hetzner") or {}
    declared = (hetzner.get("limits") or {}).get("our_day")
    check("fixture: the registry declares a day for hetzner (our_day)", isinstance(declared, int) and declared > 0, hetzner.get("limits"))
    check("declared_day reads our_day first, by name or by entry", provider_map.declared_day("hetzner") == declared == provider_map.declared_day(hetzner))
    check("... else the documented day", provider_map.declared_day({"limits": {"day": 300}}) == 300
          and provider_map.declared_day({"limits": {"our_day": 0, "day": 300}}) == 300)
    check("... and None when the entry states neither (a money ceiling is not a day)",
          provider_map.declared_day({"limits": {"usd_day": 0.25, "rpm": 20}}) is None and provider_map.declared_day("no-such-provider") is None)
    check("a provider the policy's `capacity:` does not name plans at its declared day, not 0",
          limits.capacity_for("hetzner", "Qwen3.8-27B", {}, {"nim": 57600}) == declared)
    check("the policy's line wins over the registry, a 0 too (the owner's number)",
          limits.capacity_for("hetzner", "Qwen3.8-27B", {}, {"hetzner": 300}) == 300 and limits.capacity_for("hetzner", "Qwen3.8-27B", {}, {"hetzner": 0}) == 0)
    check("a `model_capacity` pattern wins over both", limits.capacity_for("hetzner", "Qwen3.8-27B", {"qwen3.8": 27}, {}) != 27
          and limits.capacity_for("hetzner", "qwen3.8-27b", {"qwen3.8": 27}, {}) == 27)
    check("a provider that declares no day plans at 0, as before", limits.capacity_for("vercel", "x", {}, {}) == 0)
    rec = lane_policy.recommend_for("hetzner", {}, stores={"catalogue": {"hetzner": [{"id": "x", "free": True, "quality": 70.0}]}, "quota": {}, "limits": {}})
    check("lane_policy sizes the provider by the same declared day", ((rec.get("free_reason") or {}).get("vars") or {}).get("per_day") == declared, rec)
    with open(os.path.join(HERE, "..", "litellm", "providers-registry.json"), encoding="utf-8") as fh:
        registry = json.load(fh)
    capped_days = [e.get("id") for e in registry.get("providers") or [] if (e.get("limits") or {}).get("request_cap") is not None
                   and (e.get("limits") or {}).get("request_cap") in ((e.get("limits") or {}).get("our_day"), (e.get("limits") or {}).get("day"))]
    check("no registry entry states its request-size cap as a day (cloudflare's 6,000 tokens was read as 6,000 requests a day)", not capped_days, capped_days)

    # ---- 2. the head bound ------------------------------------------------------------------------------------------------------------
    print("2. a live head over its lane's bound")
    import yaml
    state, ordering = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.ordering")
    stability, writer = importlib.import_module("modelplan.stability"), importlib.import_module("modelplan.writer")
    POLICY = {"enabled": ["nim", "hetzner"], "paid": {}, "tiers": {}}
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(POLICY)
    now = time.time()
    slow, fast = model("nim", "vendor/slow-strong", 77.7), model("hetzner", "vendor/fast-strong", 78.2)

    def live(since):
        """The live config: `slow` leads `strong` (in the lane since `since`), `fast` behind it."""
        head = writer.as_entry("strong", slow)
        head["model_info"] = dict(head.get("model_info") or {}, since=int(since))
        cfg = {"model_list": [head, dict(writer.as_entry("strong", fast, link=True), model_name="strong-fb1")],
               "router_settings": {"fallbacks": [{"strong": ["strong-fb1"]}]}}
        with open(module.gateway_store.CONFIG, "w", encoding="utf-8") as fh:
            yaml.safe_dump(cfg, fh)
        state._PREVIOUS.clear()
        state.HEAD_COUNT.clear()

    over, timed = {"vendor/slow-strong"}, {"vendor/slow-strong": 6166, "vendor/fast-strong": 5178}
    ordering.over_lane_bound = lambda item, name, pol, now=None: item.get("id") in over
    importlib.import_module("modelplan.evidence").latency_record = lambda item: {"n": timed.get(item.get("id"), 0)}
    stability.head_failed = lambda item, name, pol, limit: ""

    def run(since, lane="strong"):
        live(since)
        return [m["id"] for m in stability.hold_head(lane, {}, [dict(fast), dict(slow)], POLICY, now=now)]

    check("over the bound, the challenger meets it, the dwell is over: the challenger leads", run(now - 30 * 3600)[0] == "vendor/fast-strong")
    check("... inside the dwell too: a head that may not lead is not held by the dwell (2026-11-01)", run(now - 3600)[0] == "vendor/fast-strong")
    over.add("vendor/fast-strong")
    check("a challenger over the bound too is no improvement: the live head stays", run(now - 30 * 3600)[0] == "vendor/slow-strong")
    over.discard("vendor/fast-strong")
    timed["vendor/fast-strong"] = 3
    check("a challenger whose tail nobody measured (3 calls) is not inside the bound: the live head stays", run(now - 30 * 3600)[0] == "vendor/slow-strong")
    timed["vendor/fast-strong"] = 5178
    check("the reason is said", "head bound" in stability.within_bound(fast, slow, "strong", POLICY), stability.within_bound(fast, slow, "strong", POLICY))
    check("a lane that is not a room loop is not judged by it", stability.within_bound(fast, slow, "fast", POLICY) == "")
    check("the members behind the head are not judged by it (`clearly_better`, the members' rule, does not read the bound)",
          stability.clearly_better(fast, slow, "strong", {}, POLICY, 5.0) == "")

    # ---- 3. strong is kept apart from code --------------------------------------------------------------------------------------------
    print("3. `strong` and the lane a room escalates from")
    module = load_model_plan(scratch)
    lane_roles = importlib.import_module("lane_roles")
    lane_order, lane_rules = importlib.import_module("modelplan.lane_order"), importlib.import_module("modelplan.lane_rules")
    state, served = importlib.import_module("modelplan.state"), importlib.import_module("lane_served")
    check("the shipped `strong` role is kept apart from `code`", lane_roles.role_of("strong")["apart_from"] == ("code",))
    pol = {"enabled": ["nim", "hetzner", "groq"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [], "require_tool_calls": [], "midchain_unsafe": [],
           "capacity": {"nim": 57600, "hetzner": 2000, "groq": 1000}, "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {},
           "default_lanes": False, "tiers": {"strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                                             "code": {"want": "quality", "min_quality": 40}}}
    rows = [model("nim", "vendor/alpha-x", 78.0), model("hetzner", "vendor/beta-x", 77.0), model("groq", "vendor/delta-x", 72.0)]
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)

    def strong(code_head=None, dominant=None, share=0.0, ok=0):
        state.LANE_SUMMARY.clear()
        state.SERVED.clear()
        if code_head is not None:
            state.LANE_SUMMARY["code"] = {"head": {"provider": "openrouter", "id": code_head}}
        if dominant is not None:
            state.SERVED["code"] = {"ok": ok, "total": ok, "dominant": served.family(dominant), "dominant_share": share, "models": {}}
        alpha, beta, delta = (dict(m) for m in rows)
        return [m["id"] for m in lane_order.keep_apart("strong", tiers["strong"], [alpha, beta, delta], pol, pool=[alpha, beta, delta])]

    check("nothing known of `code`: the best rated model heads `strong`", strong()[0] == "vendor/alpha-x", strong())
    got = strong(code_head="vendor/alpha-x")
    check("`code` is headed by the same weights (another provider): the peer of the band heads `strong`, the model stays in the chain",
          got[0] == "vendor/beta-x" and "vendor/alpha-x" in got, got)
    got = strong(code_head="other/zeta", dominant="vendor/alpha-x", share=0.6, ok=200)
    check("`code` is headed by another model but really served by it (60% of 200 calls): the peer heads `strong`", got[0] == "vendor/beta-x", got)
    got = strong(code_head="other/zeta", dominant="vendor/alpha-x", share=0.41, ok=1153)
    check("a share under `lane_served.MIN_SHARE` (41%) is no one model serving the lane: the head stays", got[0] == "vendor/alpha-x", got)
    got = strong(code_head="other/zeta", dominant="vendor/alpha-x", share=0.9, ok=10)
    check("too few calls to know (`lane_served.MIN_OK`): the head stays", got[0] == "vendor/alpha-x", got)
    rows[1]["categories"]["agentic"] = 71.0
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    got = strong(code_head="vendor/alpha-x")
    check("no peer inside the band (71 and 72 under 78): the strong model keeps the head - a lower rating never buys a different one", got[0] == "vendor/alpha-x", got)

    # ---- 4. the report counts a head that passes by the lane's own head rules ----------------------------------------------------------
    print("4. `providers with a head that passes`")
    preview = importlib.import_module("modelplan.preview")
    check("a route the lane admits as a head: nothing held back", preview.lead_block(dict(rows[0]), "strong", tiers["strong"], pol) == "")
    low = model("groq", "vendor/low-x", 60.0)
    said = preview.lead_block(low, "strong", tiers["strong"], pol)
    check("a route rated under the lane's floor does not pass, whatever its lead penalty", "under the lane's floor 70" in said, said)
    slow_row = dict(rows[0])
    importlib.import_module("modelplan.ordering").over_lane_bound = lambda item, name, pol, now=None: item is slow_row
    said = preview.lead_block(slow_row, "strong", tiers["strong"], pol)
    check("a route over the lane's head bound does not pass", "slower than this lane's 120 s bound" in said, said)
    said = preview.lead_block(dict(rows[2], _spent=1), "strong", tiers["strong"], pol)
    check("a live member held while its account's window is used up does not pass until the reset", "used up" in said, said)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all lane-head checks hold")
sys.exit(0)
