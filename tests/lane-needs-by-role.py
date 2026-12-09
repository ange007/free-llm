# -*- coding: utf-8 -*-
"""What a lane asks of the model that heads it is the lane's ROLE, read from data: its head latency bound, the daily allowance it needs, and what a model with less may do.

Owner, 2026-10-22: a model rated 75 with 20 requests a day, or a slow one, is not weak - for a planner, a reviewer or any lane that needs reasoning that is fine. The planner
held every lane to the bars of a room's work lane (a head's p95 inside 60 s, 300 requests a day) and so kept them out of the lanes of few calls. Three role fields, data in
`lane_roles` and overridable by the policy's `roles:` block (no lane's name and no model's in code):

  `head_p95_max`         seconds a head's real p95 may be: None the policy's `head_p95_seconds` (60), a number, 0 none
  `needs_calls_per_day`  what a head must afford: None by the shape ("room" for a loop lane), "room", "demand" (the spend log's week, fallbacks counted, headroom, no room bar), a number
  `short_quota`          what a model with less may do: none (behind), link (in the chain, never leads), head (may lead, the quota gate hands the lane on when it is spent)

Plain assertions, no pytest: `python3 tests/lane-needs-by-role.py`. Lanes are planned on fixture pools; nothing under /etc/litellm is read.

  1. the fields are data: the room work lanes keep their bars, the lanes of few calls have theirs, the policy overrides, a bad value is ignored, the old `head_bound` is gone
  2. the head bound: per role, the tier's own and the policy's standard bound decide as before, and a slow route is over the bound of a room lane and inside a planner's
  3. the need: a room lane's is the old reading raised to the room bar, a planner's the week's demand with headroom; the policy's `min_capacity` and a one-completion lane decide as before
  4. a lane's plan: a short allowance leads where the role says head, stands in the chain where it says link, and goes behind where it says none; a room lane is unchanged; the one
     place a mid-chain-unsafe provider has in a chain goes to a row that may lead
  5. a route that answered the probe slowly is not sent to the tail of a lane judged on the answer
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


def load_model_plan(scratch, usage=None, demand=None, latency=None):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/review-lane-overall.py does). `usage`, `demand` and `latency`
    are the documents of usage.json (`day.rows`), lane-demand.json and reliability.json's `_latency.deployments` to lay down first."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    if usage is not None:
        with open(os.path.join(live, "usage.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": 2, "day": {"rows": [{"alias": alias, "calls": calls} for alias, calls in usage.items()]}}, fh)
    if demand is not None:
        with open(os.path.join(live, "lane-demand.json"), "w", encoding="utf-8") as fh:
            json.dump(demand, fh)
    if latency is not None:
        with open(os.path.join(live, "reliability.json"), "w", encoding="utf-8") as fh:
            json.dump({"_latency": {"deployments": latency}}, fh)
    name = "model_plan_lane_needs_%d" % id(scratch)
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


def model(provider, id_, overall, agentic=70.0, capacity=1000, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": capacity, "free": True,
           "tool_call": True, "categories": {"agentic": agentic, "coding": overall, "reasoning": overall}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0,
           "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"strong": {"want": "quality", "rating_category": "agentic", "min_quality": 70},
                     "review": {"want": "quality", "min_quality": 60}, "plan": {"want": "quality", "min_quality": 60},
                     "code": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


def plan(module, lane, rows, pol, state_reset=True):
    """One lane planned the way a run plans it (the lane rules first); the rows are copies, so each plan has its own flags. Returns the chain."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    if state_reset:
        state.reset()
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol)
    return picked


def ids(chain):
    return [m["id"] for m in chain]


scratch = tempfile.mkdtemp(prefix="lane-needs-")
try:
    # ---- 1. the fields are data ----------------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch)
    lane_roles = importlib.import_module("lane_roles")
    settings = importlib.import_module("modelplan.settings")
    table = lane_roles.table()
    check("the room work lanes keep their bars: `code` the policy's head bound, `strong` and `reasoning` half the chain's clock; all three the room bar and no short allowance",
          all(table[lane]["needs_calls_per_day"] is None and table[lane]["short_quota"] == "none" for lane in ("code", "strong", "reasoning"))
          and table["code"]["head_p95_max"] is None and table["strong"]["head_p95_max"] == table["reasoning"]["head_p95_max"] == lane_roles.HALF_CHAIN,
          str({lane: (table[lane]["needs_calls_per_day"], table[lane]["short_quota"], table[lane]["head_p95_max"]) for lane in ("code", "strong", "reasoning")}))
    check("half the chain's clock is the planner's own figure (`HEAD_BUDGET_SHARE` of `CHAIN_BUDGET_SECONDS`, no timeout retry)",
          lane_roles.HALF_CHAIN == settings.HEAD_BUDGET_SHARE * settings.CHAIN_BUDGET_SECONDS / (1 + settings.TIMEOUT_RETRIES), str(lane_roles.HALF_CHAIN))
    check("the lanes of few calls that must be right wait for the answer (a room client's patience), and `plan` and `review` take their need from the week's demand and let a short allowance lead",
          all(table[lane]["head_p95_max"] == lane_roles.ROOM_PATIENCE == 300.0 for lane in ("plan", "review", "lead", "arbiter", "review-static", "plan-paid"))
          and all(table[lane]["needs_calls_per_day"] == "demand" and table[lane]["short_quota"] == "head" for lane in ("plan", "review")),
          str({lane: (table[lane]["head_p95_max"], table[lane]["needs_calls_per_day"], table[lane]["short_quota"]) for lane in table}))
    check("the lanes of small calls carry none of the three fields", all(table[lane]["head_p95_max"] is None and table[lane]["needs_calls_per_day"] is None
                                                                           and table[lane]["short_quota"] == "none" for lane in ("fast", "bulk", "condense")))
    own = lane_roles.role_of("code", {"roles": {"code": {"head_p95_max": 0, "needs_calls_per_day": 50, "short_quota": "link"}}})
    check("the policy's `roles:` block sets all three on any lane", (own["head_p95_max"], own["needs_calls_per_day"], own["short_quota"]) == (0, 50, "link"), str(own))
    bad = lane_roles.role_of("review", {"roles": {"review": {"head_p95_max": -1, "needs_calls_per_day": True, "short_quota": "always"}}})
    check("a value of the wrong shape is ignored, never a crash or a new meaning", (bad["head_p95_max"], bad["needs_calls_per_day"], bad["short_quota"]) == (300.0, "demand", "head"), str(bad))
    check("`head_bound` is no field any more (the policy's old spelling is read as `head_p95_max`: see 7)",
          "head_bound" not in lane_roles.FIELDS)

    # ---- 2. the head bound ----------------------------------------------------------------------------------------------------------------
    pol = policy()
    module = load_model_plan(scratch, latency={})
    ordering = importlib.import_module("modelplan.ordering")
    bound = lambda lane, p=None: ordering.lane_head_bound(lane, p if p is not None else pol)      # noqa: E731
    check("a room work lane is held to the policy's 60 s, a lane that waits on every step to 120 s, a lane of few calls to 300 s",
          (bound("code"), bound("fast"), bound("strong"), bound("reasoning")) == (60.0, 60.0, 120.0, 120.0)
          and all(bound(lane) == 300.0 for lane in ("plan", "review", "lead", "arbiter", "review-static", "plan-paid")),
          str({lane: bound(lane) for lane in table}))
    check("the policy's `head_p95_seconds` moves the standard bound and nothing a role states", (bound("code", dict(pol, head_p95_seconds=90)), bound("strong", dict(pol, head_p95_seconds=90)),
                                                                                                  bound("review", dict(pol, head_p95_seconds=90))) == (90.0, 120.0, 300.0))
    check("a tier's own `head_p95_seconds` decides first, and a role at 0 has no bound at all",
          bound("review", dict(pol, tiers=dict(pol["tiers"], review={"head_p95_seconds": 45}))) == 45.0
          and bound("review", dict(pol, roles={"review": {"head_p95_max": 0}})) == float("inf"))
    # the latency store files a deployment under its store key, not its route string (35432de, 8b9f6f0: "latency and cache share read the store key alone")
    route = module.provider_map.store_key(module.provider_map.written_params("nim", "slow-x"))
    latency = {route: {"n": 100, "p50": 86.4, "p95": 151.3}}
    module = load_model_plan(scratch, latency=latency)
    ordering, evidence = importlib.import_module("modelplan.ordering"), importlib.import_module("modelplan.evidence")
    slow = model("nim", "slow-x", 74.0)
    check("a route with p95 151 s and p50 86 s is over the bound of a room lane and of `strong`, and inside a planner's",
          ordering.over_lane_bound(slow, "code", pol) and ordering.over_lane_bound(slow, "strong", pol) and not ordering.over_lane_bound(slow, "review", pol)
          and not ordering.over_lane_bound(slow, "arbiter", pol))
    check("`tail_of` reads the lane's bound: beyond the link timeout for `code` and `strong`, inside for `review`",
          ordering.tail_of(slow, "code", pol) == 2 and ordering.tail_of(slow, "review", pol) == 0 and ordering.tail_of(slow, "strong", pol) == 2,
          str((ordering.tail_of(slow, "code", pol), ordering.tail_of(slow, "review", pol), ordering.tail_of(slow, "strong", pol))))
    module = load_model_plan(scratch, latency={route: {"n": 100, "p50": 130.0, "p95": 200.0}})
    ordering = importlib.import_module("modelplan.ordering")
    check("a typical call over the link timeout that cuts it is too slow for any lane, a planner's included", ordering.over_lane_bound(slow, "review", pol))

    # ---- 3. the need ----------------------------------------------------------------------------------------------------------------------
    now = time.time()
    demand = {"version": 1, "written": now, "window_days": 7,
              "lanes": {"review": {"loop": {"calls_per_day": 177.0}, "single": {"calls_per_day": 29.6}}, "plan": {"loop": {"calls_per_day": 53.2}}}}
    usage = {"code": 373, "review": 19, "review-fb1": 12, "plan": 26}
    module = load_model_plan(scratch, usage=usage, demand=demand)
    lane_rules, stores = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.stores")
    need = lambda lane, p=None, tier=None: lane_rules.lane_need(lane, tier if tier is not None else (p or pol)["tiers"].get(lane) or {}, p or pol)      # noqa: E731
    code_need, review_need = need("code"), need("review")
    check("`code`: the day's calls of its head with headroom and the primary's share, as it always was (373 x 1.5 x 0.6)", code_need[0] == 335 and code_need[1].startswith("peak 373"), str(code_need))
    check("`review`: what the lane is asked for over the week, its links counted (177 + 29.6), with the same headroom - not the head's calls (19)",
          review_need[0] == int(207 * 1.5 * 0.6) and review_need[1].startswith("demand 207/day"), str(review_need))
    check("a reading older than two days is no reading: the day's calls of the lane and its links stand (19 + 12)",
          stores.lane_demand("review", now=now + 3 * 86400) == 31 and stores.lane_demand("review", now=now) == 207)
    check("the policy's own `min_capacity` decides first, on any lane", need("review", tier={"min_capacity": 7})[0] == 7 and need("code", tier={"min_capacity": 7})[0] == 300)
    check("a lane of one completion per call needs one", need("arbiter")[0] == 1 and need("review-static")[0] == 1)
    check("a role's own number is the need", need("fast", dict(pol, roles={"fast": {"needs_calls_per_day": 42}}))[0] == 42)
    module = load_model_plan(scratch, usage={"code": 10, "review": 3}, demand={"version": 1, "written": now, "lanes": {"review": {"loop": {"calls_per_day": 5.0}}}})
    lane_rules = importlib.import_module("modelplan.lane_rules")
    check("a room lane is raised to the room bar whatever it is asked for, a planner is not (5 a day need 4)",
          lane_rules.lane_need("code", {}, pol)[0] == 300 and lane_rules.lane_need("review", {}, pol)[0] == 4,
          str((lane_rules.lane_need("code", {}, pol), lane_rules.lane_need("review", {}, pol))))
    check("the head bar: 300 for a room lane whatever its need, any allowance at all where a short one may lead, the need where it may not",
          lane_rules.head_bar("code", 335, pol) == 300 and lane_rules.head_bar("review", 4, pol) == 1
          and lane_rules.head_bar("review", 4, dict(pol, roles={"review": {"short_quota": "link"}})) == 4
          and lane_rules.head_bar("fast", 16, pol) == 16)

    # ---- 4. a lane's plan -----------------------------------------------------------------------------------------------------------------
    rows = [model("nim", "steady-x", 70.0, capacity=57600), model("mistral", "brief-x", 78.0, capacity=20), model("groq", "third-x", 66.0, capacity=1000)]
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, pol)
    brief = next(m for m in chain if m["id"] == "brief-x")
    check("`review`: a model rated 78 with 20 requests a day leads it (role `short_quota: head`), and is not marked short", chain[0]["id"] == "brief-x"
          and not brief.get("_below_room_floor") and not brief.get("_low_capacity"), str([(m["id"], m["capacity"]) for m in chain]))
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, dict(pol, roles={"review": {"short_quota": "link"}}))
    brief = next((m for m in chain if m["id"] == "brief-x"), {})
    check("with `short_quota: link` it stands in the chain at its rating's place and does not lead; it is not pushed behind for its allowance",
          chain[0]["id"] != "brief-x" and brief and brief.get("_below_room_floor") and not brief.get("_low_capacity"), str([(m["id"], m.get("_below_room_floor"), m.get("_low_capacity")) for m in chain]))
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, dict(pol, roles={"review": {"short_quota": "none"}}))
    brief = next((m for m in chain if m["id"] == "brief-x"), {})
    check("with `short_quota: none` it does not lead and is marked as demoted on its allowance (the work lanes' rule)",
          chain[0]["id"] != "brief-x" and brief.get("_below_room_floor") and brief.get("_low_capacity"), str([(m["id"], m.get("_below_room_floor"), m.get("_low_capacity")) for m in chain]))
    module = load_model_plan(scratch)
    chain = plan(module, "code", rows, pol)
    brief = next((m for m in chain if m["id"] == "brief-x"), {})
    check("`code`, the room work lane, is unchanged: 20 requests a day never lead it and are demoted", chain[0]["id"] != "brief-x" and brief.get("_below_room_floor")
          and brief.get("_low_capacity"), str([(m["id"], m.get("_below_room_floor"), m.get("_low_capacity")) for m in chain]))
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, dict(pol, roles={"review": {"short_quota": "head"}}, tiers=dict(pol["tiers"], review={"want": "quality", "min_quality": 60, "min_capacity": 5000})))
    check("a short allowance leads under any need: the tier's `min_capacity` of 5000 does not keep it out", chain[0]["id"] == "brief-x", str(ids(chain)))

    # a provider that may only lead (midchain_unsafe) has one place in the chain: it goes to a row that may lead, not to a short one the lane will not let lead
    rows = [model("mistral", "brief-x", 78.0, capacity=20), model("mistral", "brief-y", 76.0, capacity=20), model("mistral", "steady-g", 72.0, capacity=1000),
            model("nim", "other-n", 62.0, capacity=57600)]
    own = dict(pol, midchain_unsafe=["mistral"], roles={"review": {"short_quota": "link"}})
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, own)
    check("`review` with `short_quota: link` on a mid-chain-unsafe provider: its only place goes to the row that may lead (steady-g, 72), not to a 20-a-day row, and it heads the lane",
          chain[0]["id"] == "steady-g", str(ids(chain)))

    # ---- 5. a slow probe is not a verdict on a lane judged on the answer -----------------------------------------------------------------
    rows = [model("nim", "steady-x", 70.0, agentic=75.0, capacity=57600), model("openrouter-free", "thinker-x:free", 72.0, agentic=90.0, capacity=1000, probe_slow=True)]
    module = load_model_plan(scratch)
    chain = plan(module, "review", rows, pol)
    thinker = next(m for m in chain if m["id"] == "thinker-x:free")
    check("`review`: a model that answered the probe slowly is not unproven, and the best rated model leads", chain[0]["id"] == "thinker-x:free" and not thinker.get("_unproven"),
          str([(m["id"], m.get("_unproven")) for m in chain]))
    module = load_model_plan(scratch)
    chain = plan(module, "code", rows, pol)
    thinker = next((m for m in chain if m["id"] == "thinker-x:free"), {})
    check("`code` still sends it to the tail of the proven ones: the clock matters there", chain[0]["id"] == "steady-x" and thinker.get("_unproven"),
          str([(m["id"], m.get("_unproven")) for m in chain]))
    rows = [model("nim", "steady-x", 72.0, agentic=72.0, capacity=57600), model("openrouter-free", "thinker-x:free", 74.0, agentic=74.0, capacity=1000, probe_slow=True)]
    module = load_model_plan(scratch)
    chain = plan(module, "strong", rows, pol)
    thinker = next((m for m in chain if m["id"] == "thinker-x:free"), {})
    check("`strong` (a room waits on every step: a 120 s bound, not a long one) keeps the probe-slow tail too: the proven model leads", chain[0]["id"] == "steady-x" and thinker.get("_unproven"),
          str([(m["id"], m.get("_unproven")) for m in chain]))

    # ---- 6. money: a short allowance stands for a FREE row only -----------------------------------------------------------------------------
    steady = model("nim", "steady-x", 70.0, capacity=57600)
    free_short = model("mistral", "brief-x", 78.0, capacity=20)
    priced_short = model("mistral", "pricey-x", 78.0, capacity=20, free=False, price_in=0.5, price_out=0.5)
    paced_short = model("mistral", "paced-x", 78.0, capacity=20, _paced=True)
    module = load_model_plan(scratch)
    chain = plan(module, "plan", [steady, free_short], pol)
    check("control: a free 20-a-day row rated 78 leads `plan` (role `short_quota: head`)", chain[0]["id"] == "brief-x", str(ids(chain)))
    for label, row in (("a priced row", priced_short), ("a row of a paced subscription window", paced_short)):
        module = load_model_plan(scratch)
        chain = plan(module, "plan", [steady, row], pol)
        held = next((m for m in chain if m["id"] == row["id"]), {})
        check("%s with 20 requests a day does not lead `plan`: it keeps the room bar and is demoted behind (the purse rule)" % label,
              chain[0]["id"] == "steady-x" and held.get("_below_room_floor") and held.get("_low_capacity"), str([(m["id"], m.get("_below_room_floor"), m.get("_low_capacity")) for m in chain]))
    lane_rules = importlib.import_module("modelplan.lane_rules")
    check("the head bar: any allowance for a free row, the room bar for a priced one or a paced window's; the room bar for both on `code`",
          lane_rules.head_bar("plan", 74, pol, free_short) == 1 and lane_rules.head_bar("plan", 74, pol, priced_short) == 300 == lane_rules.head_bar("plan", 74, pol, paced_short)
          and lane_rules.head_bar("code", 335, pol, free_short) == 300)

    # ---- 7. the clock of a lane that waits for its answer is its role's: the head's timeout and the chain's budget ----------------------------------
    module = load_model_plan(scratch)
    writer, state = importlib.import_module("modelplan.writer"), importlib.import_module("modelplan.state")
    live_timeout = importlib.import_module("live_timeout")
    spec = lambda lane, p=None: lane_roles.role_of(lane, p)      # noqa: E731
    clock = {lane: (lane_roles.head_timeout(spec(lane)), lane_roles.chain_budget(spec(lane))) for lane in table}
    check("a lane that waits and that no room runs steps on (review-static, arbiter, plan-paid) gets a head timeout of its bound and a budget for it, one link and the margin (300 s, 450 s)",
          all(clock[lane] == (300.0, 450.0) for lane in ("review-static", "arbiter", "plan-paid")), str(clock))
    check("a lane that waits and that a room runs steps on (plan, review) cuts its head at the room's first-token budget, 300 - 30 - 120 = 150 s, and gets a 300 s budget"
          " (measured 2026-10-26: a 300 s head fell to its next link the moment the room hung up)",
          all(clock[lane] == (150.0, 300.0) for lane in ("plan", "review")), str(clock))
    check("a room lane held to half the chain (strong, reasoning) cuts its head at that 120 s bound, under the room's first-token budget, with a 270 s budget",
          all(clock[lane] == (120.0, 270.0) for lane in ("strong", "reasoning")), str(clock))
    check("a lane held to the room's bound has no clock of its own: the usual 120 s link timeout and 240 s budget stand",
          all(clock[lane] == (None, None) for lane in ("code", "fast", "bulk", "condense")), str(clock))
    check("it follows the policy: a bound of 200 s is still a 150 s head on a room's lane and a 300 s budget, no bound or one inside the link timeout none",
          (lane_roles.head_timeout(spec("review", {"roles": {"review": {"head_p95_max": 200}}})), lane_roles.chain_budget(spec("review", {"roles": {"review": {"head_p95_max": 200}}})))
          == (150.0, 300.0) and lane_roles.chain_budget(spec("review", {"roles": {"review": {"head_p95_max": 0}}})) is None
          and lane_roles.chain_budget(spec("review", {"roles": {"review": {"head_p95_max": 100}}})) is None)
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(pol)
    item = model("nim", "slow-x", 74.0)
    head, link, work = writer.as_entry("review", item), writer.as_entry("review", item, link=True), writer.as_entry("code", item)
    check("the planner writes the head row of such a lane with its first-token cut as its timeout, every row of it with the budget, and a work lane's rows as they were",
          head["litellm_params"]["timeout"] == 150 and link["litellm_params"]["timeout"] == 120 and work["litellm_params"]["timeout"] == 120
          and head["model_info"]["chain_budget"] == link["model_info"]["chain_budget"] == 300 and "chain_budget" not in (work.get("model_info") or {}),
          str((head, link, work)))
    check("the gateway reads a lane's budget from its rows (`live_timeout.budgets_of`): the largest of the lane's rows, the `-fbN` links counted in",
          live_timeout.budgets_of({"model_list": [head, link, work, {"model_name": "review-fb2", "model_info": {"chain_budget": 500}}]}) == {"review": 500.0})
    check("the old policy field `head_bound` is honoured as `head_p95_max` (`long` half the chain, `room` the standard bound) unless the new one is stated",
          spec("review", {"roles": {"review": {"head_bound": "long"}}})["head_p95_max"] == lane_roles.HALF_CHAIN
          and spec("review", {"roles": {"review": {"head_bound": "room"}}})["head_p95_max"] is None
          and spec("review", {"roles": {"review": {"head_bound": "long", "head_p95_max": 200}}})["head_p95_max"] == 200)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all lane-needs checks hold")
sys.exit(0)
