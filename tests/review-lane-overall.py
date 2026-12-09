# -*- coding: utf-8 -*-
"""The review lane is ranked by the rating a review is judged by, and its head is not the model that heads `strong` where another model rated as high can lead.

A review is weighed by the reviewer's `overall` rating against the author's. The planner scored the review lane like a work lane - the rating beside the
allowance, the speed and the reliability of each route - so a route rated lower with a bigger allowance outscored a better one, and the lane's head
was the same model that heads `strong` (one model carried 91% of the reviews on top of its room work, 2026-10-21). Two role fields, both data
(`lane_roles`, overridable by the policy's `roles:` block, no lane's name and no model's in code), say what the lane is:

  `weights`     the lane's scoring weights laid over its `want` (the review role: `RATING_ONLY`, the rating alone);
  `apart_from`  the lanes whose head model this lane's head and first links are not, where another model of the same rating band can lead.

Plain assertions, no pytest: `python3 tests/review-lane-overall.py`. The lanes are planned on a fixture pool; nothing under /etc/litellm is read.

  1. the fields are data: the review role has them, no other shipped role does, the policy overrides them, a bad value is ignored
  2. the rating alone orders the review lane's routes; the same routes in another lane keep the composite
  3. the head: the model of `strong`'s head does not head `review` when another model of the band can; the same weights on another provider are one model
  4. it gives way when it should: no peer in the band, a peer too constrained, the rule switched off, the other lane not planned this run
  5. any lane can be given the rule through the policy; a lane that names itself keeps nothing apart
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
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/model-plan-selection.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_review_lane_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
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


def model(provider, id_, overall, agentic, capacity=1000, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": capacity, "free": True,
           "tool_call": True, "categories": {"agentic": agentic}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False,
           "tiers": {"strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                     "review": {"want": "quality", "min_quality": 60}}}
    pol.update(overrides)
    return pol


def pool(peer=75.0, third=74.0):
    """One strong model on two providers (the same weights twice), a peer in its rating band and a third one, and a weak one. Overall /
    agentic: the strong model 77 / 90, the peer `peer` / 60, the third `third` / 70, the weak one 66 / 65."""
    return [model("nim", "alpha-x", 77.0, 90.0, capacity=57600), model("groq", "alpha-x", 77.0, 90.0, capacity=1000),
            model("mistral", "beta-x", peer, 60.0, capacity=2000), model("openrouter-free", "gamma-x:free", third, 70.0, capacity=1000),
            model("nim", "delta-x", 66.0, 65.0, capacity=57600)]


def plan_both(module, rows, pol):
    """strong, then review, the way a run plans them: the lane rules first, one `heads_taken`, `LANE_SUMMARY` filled by the first. Returns {lane: ids}."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    heads, out = set(), {}
    for lane in ("strong", "review"):
        picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol, heads_taken=heads)
        state.LANE_SUMMARY[lane] = {"head": picked[0]}
        out[lane] = picked
    return out, heads


def key(row):
    return importlib.import_module("modelplan.lane_order").model_key(row)


def K(model_id):
    """The key `model_key` gives a model id: the flat stem, so `alpha-x` and `alpha-x:free` on any provider are one."""
    return key({"id": model_id})


scratch = tempfile.mkdtemp(prefix="review-lane-")
try:
    # ---- 1. the fields are data ---------------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch)
    lane_roles = importlib.import_module("lane_roles")
    review = lane_roles.role_of("review")
    check("the review role ranks by its rating alone and is kept apart from `strong`",
          review["weights"] == lane_roles.RATING_ONLY and review["apart_from"] == ("strong",) and review["category"] == "overall", str(review))
    check("`strong`, the rung a room on `code` escalates to, is kept apart from `code` and scores as a work lane",
          lane_roles.role_of("strong")["apart_from"] == ("code",) and lane_roles.role_of("strong")["weights"] is None, str(lane_roles.role_of("strong")))
    # the derived `<lane>-free` variants (P3-2) are their base lane's role: `review-free` and `strong-free` carry the fields of the lanes they come from
    own = lambda lane: lane not in ("review", "strong", "review-free", "strong-free")
    check("no other shipped role carries either field: the work lanes score and order as they did",
          all(spec["weights"] is None and spec["apart_from"] == () for lane, spec in lane_roles.table().items() if own(lane))
          and lane_roles.role_of("review-free")["weights"] == lane_roles.RATING_ONLY and lane_roles.role_of("review-free")["apart_from"] == ("strong-free",),
          str({lane: (s["weights"], s["apart_from"]) for lane, s in lane_roles.table().items() if own(lane)}))
    off = lane_roles.role_of("review", {"roles": {"review": {"weights": None, "apart_from": []}}})
    check("the policy's `roles:` block turns both off (data, not a constant)", off["weights"] is None and off["apart_from"] == (), str(off))
    own = lane_roles.role_of("fast", {"roles": {"fast": {"apart_from": ["strong", "code"], "weights": {"rating": 2, "capacity": 0}}}})
    check("and gives any other lane the same rule, as a tuple of lane names", own["apart_from"] == ("strong", "code") and own["weights"] == {"rating": 2, "capacity": 0}, str(own))
    bad = lane_roles.role_of("review", {"roles": {"review": {"apart_from": "strong", "weights": {"rating": "high"}}}})
    check("a value of the wrong shape is ignored, never a crash or a new meaning", bad["apart_from"] == ("strong",) and bad["weights"] == lane_roles.RATING_ONLY, str(bad))

    # ---- 2. the rating alone orders the review lane ------------------------------------------------------------------------------------
    module = load_model_plan(scratch)
    scoring = importlib.import_module("modelplan.scoring")
    tier = {"want": "quality", "rating_category": "overall"}
    rows = [model("nim", "high-rated", 77.0, 50.0, capacity=400), model("mistral", "lower-rated", 75.0, 50.0, capacity=57600), model("groq", "low", 60.0, 50.0)]
    scores = {}
    for lane in ("review", "reasoning"):
        copy = [dict(r) for r in rows]
        scoring.normalize_pool(copy, lane, tier)
        scores[lane] = {r["id"]: scoring.weighted_score(r, "quality", tier, lane) for r in copy}
    check("review: the better rated route outscores the bigger allowance", scores["review"]["high-rated"] > scores["review"]["lower-rated"] > scores["review"]["low"], str(scores["review"]))
    check("the same routes in a work lane keep the composite: the bigger allowance wins there (the work lanes are unchanged)",
          scores["reasoning"]["lower-rated"] > scores["reasoning"]["high-rated"], str(scores["reasoning"]))
    check("the rating is the lane's `overall` whatever the agentic score says: a route rated lower overall but far higher agentic does not rank above",
          scoring.rating_of(model("nim", "x", 66.0, 95.0), "review", dict(tier))[0] == 66.0)

    # ---- 3. the head: not the model that heads `strong`, where a peer of its band can --------------------------------------------------
    module = load_model_plan(scratch)
    pol = policy()
    planned, heads = plan_both(module, pool(), pol)
    strong_head, review_chain = planned["strong"][0], planned["review"]
    check("fixture: `strong` is headed by the strong model (agentic 90)", key(strong_head) == K("alpha-x"), str([m["id"] for m in planned["strong"]]))
    check("`review` is not headed by it, on whichever provider: the peer of its rating band leads", key(review_chain[0]) == K("beta-x"), str([(m["id"], m["provider"]) for m in review_chain]))
    where = [i for i, m in enumerate(review_chain) if key(m) == K("alpha-x")]
    peers_at = [i for i, m in enumerate(review_chain) if key(m) in (K("beta-x"), K("gamma-x"))]
    check("the strong model stays in the lane, behind every peer of its band (a fallback, not removed)",
          len(where) >= 1 and where[0] > max(peers_at), "%s %s" % (where, [m["id"] for m in review_chain]))
    check("the same weights on two providers are ONE model to this rule: whatever is left of it stands behind the peers (the planner removes a repeat itself)",
          len(where) >= 1 and all(i > max(peers_at) for i in where), str([(m["id"], m["provider"]) for m in review_chain]))
    state = importlib.import_module("modelplan.state")
    check("the heads' provider count follows the head that moved (two lanes, two heads, no stale count)",
          sum(state.HEAD_COUNT.values()) == 2 and {review_chain[0]["provider"], strong_head["provider"]} <= heads, "%s %s" % (state.HEAD_COUNT, heads))

    # ---- 4. and it gives way when it should --------------------------------------------------------------------------------------------
    module = load_model_plan(scratch)
    planned, _heads = plan_both(module, pool(peer=70.0, third=69.0), pol)
    check("no peer inside the 5-point band (70 and 69 under 77): the strong model keeps the head - a lower rating never buys a different one",
          key(planned["review"][0]) == K("alpha-x"), str([(m["id"], m["quality"]) for m in planned["review"]]))
    module = load_model_plan(scratch)
    planned, _heads = plan_both(module, pool(), dict(pol, apart_penalty_slack=-100))
    check("a peer more constrained than the slack allows does not take the head (policy `apart_penalty_slack`)", key(planned["review"][0]) == K("alpha-x"),
          str([m["id"] for m in planned["review"]]))
    module = load_model_plan(scratch)
    planned, _heads = plan_both(module, pool(), dict(pol, roles={"review": {"apart_from": []}}))
    check("the rule off in the policy: the best rated model heads the lane, whoever heads `strong`", key(planned["review"][0]) == K("alpha-x"),
          str([m["id"] for m in planned["review"]]))
    module = load_model_plan(scratch)
    state = importlib.import_module("modelplan.state")
    lane_rules = importlib.import_module("modelplan.lane_rules")
    rows = pool()
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    state._PREVIOUS["map"] = {"strong": {module.provider_map.route_prefix("nim") + "alpha-x": 0}}          # `strong` is not planned this run: its live head stands for it
    alone, _full = module.plan_lane("review", tiers["review"], [dict(m) for m in rows], pol)
    check("a lane not planned in this run is read from the live config: its head model is kept apart from all the same", key(alone[0]) == K("beta-x"),
          str([m["id"] for m in alone]))
    state.reset()
    nothing, _full = module.plan_lane("review", tiers["review"], [dict(m) for m in rows], pol)
    check("with no head known for it anywhere there is nothing to keep apart from", key(nothing[0]) == K("alpha-x"), str([m["id"] for m in nothing]))

    # ---- 5. data, not a lane's name: the policy gives any lane the rule, and a lane that names itself keeps nothing apart -------------------
    module = load_model_plan(scratch)
    lane_rules = importlib.import_module("modelplan.lane_rules")
    state = importlib.import_module("modelplan.state")
    rows = pool()
    own = policy(roles={"reasoning": {"apart_from": ["strong"]}, "review": {"apart_from": ["review"]}})
    own["tiers"] = dict(own["tiers"], reasoning={"want": "quality", "min_quality": 60})
    tiers = {name: dict(tier) for name, tier in own["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, own, tiers)
    strong, _full = module.plan_lane("strong", tiers["strong"], [dict(m) for m in rows], own)
    state.LANE_SUMMARY["strong"] = {"head": strong[0]}
    reasoning, _full = module.plan_lane("reasoning", tiers["reasoning"], [dict(m) for m in rows], own)
    check("`reasoning`, given the rule by the policy alone, is kept apart from `strong` too", key(strong[0]) == K("alpha-x") and key(reasoning[0]) == K("beta-x"),
          str([(m["id"], m["provider"]) for m in reasoning]))
    own_review, _full = module.plan_lane("review", tiers["review"], [dict(m) for m in rows], own)
    check("a lane that names itself keeps nothing apart: `review` is headed by the best rated model", key(own_review[0]) == K("alpha-x"), str([m["id"] for m in own_review]))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all review-lane checks hold")
sys.exit(0)
