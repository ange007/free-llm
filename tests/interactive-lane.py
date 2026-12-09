# -*- coding: utf-8 -*-
"""A person's own client (an IDE agent, a browser assistant that hangs up at 60 s) has a lane of its own, `interactive`: fast and reliable, never a room's.

Measured 2026-10-25 on one gateway (the panel's usage, one day): the head of `strong` answered 1,724 calls at 44.7 s on average and 55 of them failed
(timeouts at 120 s, then a fallback at about 37 s); `code` was served by routes at 3.4 s, 3.7 s, 20 s and 36 s; rooms share both lanes. A client with a
60 s timeout on either got nothing back on its slow calls. The role `interactive` (`lane_roles`, data; no provider or model name in code):

  tools      a model must call tools (an agent loop)
  floor_q    the floor is the median agentic rating of the routes that pass the hard checks (derived; the live ratings are two clusters and
             the median is the foot of the upper one)
  rank       [latency, floor]: among the routes at or above the floor the shortest expected wait leads and orders the chain (p90 when it answers, the
             head timeout when it fails, weighted by the failure share); never a route under the floor for its speed; equal waits prefer image input
  patience   60 s: a 50 s chain, the head cut at 25 s (also the p95 a head may have), every link given the rest
  rooms      false: a room's key is refused (`room_gate`)

Plain assertions, no pytest, no litellm, no network: `python3 tests/interactive-lane.py`. Fixtures are shaped like the evidence above; nothing under /etc/litellm is read.

  1. the role is data: its fields, a policy `roles:` block overrides them, a bad value is ignored, a legacy list written before it decides nothing for it,
     it is a default lane (a policy that does not name it still plans it, so `/v1/models` lists it) and a client lane
  2. membership and ordering: tool calls required, the derived floor, the fastest route above the floor leads, a higher rating does not lift a slower route,
     a faster route under the floor stays behind, failures count in the wait, equal waits put image input first, each provider's fastest route enters the chain
  3. the clock: the rows the planner writes (head 25 s, links 25 s, a 50 s budget), `--adapt` never grows the head past its share, the gateway's walk
     opens the next link after a cut head and stops before the client hangs up
  4. a failing mark does not reorder the lane (the gateway holds the head at call time: tests/failing-head-hold.py); a live head is replaced by a clearly faster one only
  5. rooms are excluded: no room lane counts it, a room's key is refused on it and on its links, every other caller is not, and the gate is listed first
"""
import asyncio
import datetime
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
os.environ.update(AGENT_CALLERS="room-*", SERVICE_CALLERS="service-*", CLIENT_CALLERS="client-*")     # the classes' patterns, whatever the host's hooks.env says
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")
LANE = "interactive"

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def route(provider, id_):
    return importlib.import_module("provider_map").route_prefix(provider) + id_


def load_model_plan(scratch, rows=()):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/lane-needs-by-role.py does). The stores of `rows` are laid
    down first: reliability.json (`_latency` from each row's `_lat` = (n, p50, p90, p95), `_daily` from its `_calls` = (calls, answered) today) and
    bench-big.json (a gateway tool verdict for each row whose `_tools` is True)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    latency, daily, bench = {}, {}, {}
    for m in rows:
        key = route(m["provider"], m["id"])
        if m.get("_lat"):
            n, p50, p90, p95 = m["_lat"]
            # the latency store files a deployment under its store key, not its route string (35432de, 8b9f6f0: "latency and cache share read the store key alone")
            pm = importlib.import_module("provider_map")
            latency[pm.store_key(pm.written_params(m["provider"], m["id"]))] = {"n": n, "p50": p50, "p90": p90, "p95": p95}
        if m.get("_calls"):
            daily[key] = {today: list(m["_calls"])}
        if m.get("_tools"):
            bench["%s|%s" % (m["provider"], m["id"])] = {"tools_ok": True, "tools_rate": 1.0, "big_ok": 2, "big_correct": 2, "big_tries": 2}
    with open(os.path.join(live, "reliability.json"), "w", encoding="utf-8") as fh:
        json.dump({"_latency": {"deployments": latency}, "_daily": {"providers": {}, "deployments": daily}}, fh)
    with open(os.path.join(live, "bench-big.json"), "w", encoding="utf-8") as fh:
        json.dump(bench, fh)
    name = "model_plan_interactive_%d" % id(scratch)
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


def model(provider, id_, agentic, lat=None, calls=None, tools=True, image=None, **extra):
    """A catalogue row; `lat` (n, p50, p90, p95) its latency on record, `calls` (calls, answered) its day, `tools` a gateway tool verdict, `image` whether its
    row states image input (None: it states no inputs)."""
    row = {"provider": provider, "id": id_, "quality": agentic, "context": 262144, "latency": 1000, "capacity": 5000, "free": True, "tool_call": True,
           "categories": {"agentic": agentic, "coding": agentic, "reasoning": agentic}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0,
           "probe_slow": False, "_lat": lat, "_calls": calls, "_tools": tools}
    if image is not None:
        row["input_modalities"] = ["image", "text"] if image else ["text"]
    row.update(extra)
    return row


def policy(**overrides):
    """A host policy that still holds the legacy lists (as the live one does): they name the room lanes, never `interactive`."""
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": ["code", "strong"], "smart_first_tiers": ["code", "strong"], "midchain_unsafe": [],
           "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000}, "model_capacity": {}, "local_floor": "qwen3:4b",
           "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {LANE: dict(importlib.import_module("modelplan.settings").DEFAULT_TIERS[LANE]),
                     "code": {"want": "quality", "min_quality": 40}}}
    pol.update(overrides)
    return pol


def plan(module, rows, pol, lane=LANE):
    """One lane planned the way a run plans it (the lane rules first). Returns (chain, tiers)."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    state.reset()
    state.POLICY_CACHE.update(pol)
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules([dict(m) for m in rows], pol, tiers)
    pol = dict(pol, tiers=tiers)
    picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol)
    return picked, tiers


def ids(chain):
    return [m["id"] for m in chain]


# The evidence's shapes. Agentic ratings; latency (n, p50, p90, p95) in seconds; a day's (calls, answered).
DEEP = model("nim", "deep-x", 77.7, lat=(1724, 40.0, 110.0, 120.0), calls=(1724, 1669), image=True)      # `strong`'s head: slow, 55 failures
MID = model("mistral", "mid-x", 78.2, lat=(500, 36.0, 60.0, 70.0), calls=(500, 495), image=True)          # the best rated: 36 s
LITE = model("groq", "lite-x", 59.5, lat=(400, 3.4, 6.0, 8.0), calls=(400, 396), image=True)              # 3.4 s, rated at the median
MINI = model("openrouter-free", "mini-x:free", 7.3, lat=(300, 3.7, 5.0, 6.0), calls=(300, 300), image=False)  # 3.7 s, rated far under the floor
QUICK = model("nim", "quick-x", 66.0, lat=(300, 8.0, 14.0, 18.0), calls=(300, 297), image=False)         # a second fast route above the floor
NOTOOLS = model("mistral", "chat-x", 80.0, lat=(300, 2.0, 3.0, 4.0), calls=(300, 300), tools=False, tool_call=False)   # fastest and best rated: no tool calls
# The low cluster of agentic ratings among tool-calling routes (the live pool has two: 21 of 50 under 34): small or old models, slow or unmeasured here.
OLD_A = model("nim", "old-a", 10.6, lat=(200, 12.0, 30.0, 40.0), calls=(200, 190))
OLD_B = model("groq", "old-b", 24.5)
POOL = [DEEP, MID, LITE, MINI, QUICK, NOTOOLS, OLD_A, OLD_B]

scratch = tempfile.mkdtemp(prefix="interactive-lane-")
try:
    # ---- 1. the role is data ------------------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch, POOL)
    lane_roles = importlib.import_module("lane_roles")
    settings = importlib.import_module("modelplan.settings")
    lane_rules = importlib.import_module("modelplan.lane_rules")
    spec = lane_roles.role_of(LANE)
    check("the role: an agent loop with tool calls, judged on the agentic rating at the pool's median, ranked by latency above that floor, free only, sized to its demand",
          (spec["shape"], spec["steps"], spec["tools"], spec["category"], spec["floor_q"], tuple(spec["rank"]), spec["paid"], spec["needs_calls_per_day"])
          == ("loop", False, True, "agentic", 0.5, ("latency", "floor"), "no", "demand"), str(spec))
    check("...a person's client waits 60 s on it, no room may call it, image input is preferred, and a client key may call it as an agent lane",
          (spec["patience"], spec["rooms"], spec["prefer_vision"], spec["client"]) == (60.0, False, True, "agent"), str(spec))
    check("no other shipped role carries the new fields: every other lane keeps the room's clock, rooms and its own rank",
          all(s["patience"] is None and s["rooms"] is True and s["prefer_vision"] is False and tuple(s["rank"]) != ("latency", "floor")
              for lane, s in lane_roles.table().items() if lane not in (LANE, "vision") and not lane.endswith("-free")))      # a derived `-free` variant (P3-2) has no rooms by design; `vision` (P4-3) is no room's lane and prefers image input
    legacy = policy()
    check("a legacy list written before the lane existed decides nothing for it: `require_tool_calls: [code, strong]` still leaves it needing tool calls",
          lane_roles.role_of(LANE, legacy)["tools"] is True and lane_roles.role_of(LANE, legacy)["smart_first"] is False
          and lane_roles.role_of("code", legacy)["tools"] is True and lane_roles.role_of("review", legacy)["tools"] is None,
          str({lane: lane_roles.role_of(lane, legacy)["tools"] for lane in (LANE, "code", "review")}))
    own = lane_roles.role_of(LANE, {"roles": {LANE: {"patience": 90, "rooms": True, "floor_q": 0.5, "rank": ["speed", "quality"]}}})
    check("the policy's `roles:` block overrides every field", (own["patience"], own["rooms"], own["floor_q"], tuple(own["rank"])) == (90, True, 0.5, ("speed", "quality")), str(own))
    bad = lane_roles.role_of(LANE, {"roles": {LANE: {"patience": 25, "rooms": "no", "rank": ["latency"], "prefer_vision": 1}}})
    check("a value it cannot hold is ignored (a patience too short to open one link, a word for a bool, a rank of one word)",
          (bad["patience"], bad["rooms"], tuple(bad["rank"]), bad["prefer_vision"]) == (60.0, False, ("latency", "floor"), True), str(bad))
    tiers = {"code": {"want": "quality"}}
    added = lane_rules.default_lanes({}, tiers)
    check("it is a default lane: a policy that does not name it plans it (so its rows are written and `/v1/models` lists it), and `default_lanes: false` turns it off",
          LANE in added and tiers[LANE] == settings.DEFAULT_TIERS[LANE] and LANE not in lane_rules.default_lanes({"default_lanes": False}, {}), str(added))
    view = lane_roles.client_view()
    check("a client key may call it: `client_lanes` lists it, the published view says its patience and that no room may call it",
          LANE in lane_roles.client_lanes() and view[LANE]["client"] == "agent" and view[LANE]["patience"] == 60.0 and view[LANE]["rooms"] is False
          and "60 s" in view[LANE]["why"], str(view[LANE]))

    # ---- 2. membership and ordering ---------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch, POOL)
    ordering = importlib.import_module("modelplan.ordering")
    pol = policy()
    chain, tiers = plan(module, POOL, pol)
    floors = importlib.import_module("modelplan.lane_rules").lane_floors(tiers, pol)
    check("the floor is derived from the pool: the median agentic rating of the routes that pass the hard checks (tool calls among them)",
          floors.get(LANE, {}).get("floor") == 59.5 and floors[LANE]["source"] == "derived" and floors[LANE]["category"] == "agentic", str(floors.get(LANE)))
    check("a route that cannot call tools is not in the lane, however fast and well rated", "chat-x" not in ids(chain), str(ids(chain)))
    check("the fastest route at or above the floor leads (3.4 s, rated 59.5), not the best rated (36 s, 78.2) nor `strong`'s slow head (40 s, 55 failures)",
          ids(chain)[:1] == ["lite-x"], str(ids(chain)))
    above = [i for i in ids(chain) if i in ("lite-x", "quick-x", "mid-x", "deep-x")]
    check("the routes at or above the floor stand in order of their wait: a higher rating never lifts a slower route", above == ["lite-x", "quick-x", "mid-x", "deep-x"], str(ids(chain)))
    eligibility = importlib.import_module("modelplan.eligibility")
    check("a faster route under the floor (3.7 s, rated 7.3) is not taken for its speed: the floor is the lane's membership rule (`eligible`), as on every floored lane",
          "mini-x:free" not in ids(chain) and not eligibility.eligible(dict(MINI), tiers[LANE], dict(pol, tiers=tiers), LANE)
          and eligibility.eligible(dict(LITE), tiers[LANE], dict(pol, tiers=tiers), LANE), str(ids(chain)))
    check("another modality by name stays out (an image generator, a speech model), but a vision chat model is welcome where image input is preferred",
          eligibility.wrong_modality({"id": "maker/thing-image"}, LANE) and eligibility.wrong_modality({"id": "maker/voice-tts"}, LANE)
          and not eligibility.wrong_modality({"id": "maker/chat-11b-vision"}, LANE) and eligibility.wrong_modality({"id": "maker/chat-11b-vision"}, "code"))
    short_pool = [MINI, LITE, DEEP]
    module = load_model_plan(scratch, short_pool)
    short_chain, _tiers = plan(module, short_pool, pol)
    check("...and where the lane is short and widened under its floor, such a route stands behind every route at or above it",
          ids(short_chain)[0] == "lite-x" and ("mini-x:free" not in ids(short_chain) or ids(short_chain).index("mini-x:free") > ids(short_chain).index("deep-x")),
          str(ids(short_chain)))
    module = load_model_plan(scratch, POOL)
    ordering = importlib.import_module("modelplan.ordering")
    wait = ordering.expected_wait(dict(DEEP), LANE, pol)
    share = 55.0 / 1724
    check("the wait is the p90 when it answers and the head's timeout when it fails, weighted by the failure share", abs(wait - ((1 - share) * 110.0 + share * 25.0)) < 0.05, str(wait))
    check("a head may not have a p95 over its own cut: 25 s on this lane, the room lanes' 60 s elsewhere",
          ordering.lane_head_bound(LANE, pol) == 25.0 and ordering.lane_head_bound("code", pol) == 60.0
          and ordering.over_lane_bound(dict(MID), LANE, pol) and not ordering.over_lane_bound(dict(QUICK), LANE, pol))
    flaky = model("mistral", "flaky-x", 70.0, lat=(300, 3.0, 5.0, 6.0), calls=(300, 180))           # fast when it answers, 40% failures
    steady = model("groq", "steady-x", 70.0, lat=(300, 5.0, 9.0, 11.0), calls=(300, 300))
    module = load_model_plan(scratch, [flaky, steady])
    ordering = importlib.import_module("modelplan.ordering")
    check("failures count in the wait: a route at p90 5 s that fails 40% of its calls (13 s) comes after a steady one at 9 s",
          ids(ordering.wait_order(LANE, [dict(flaky), dict(steady)], pol)) == ["steady-x", "flaky-x"],
          str([(m["id"], ordering.expected_wait(m, LANE, pol)) for m in (flaky, steady)]))
    text = model("mistral", "text-x", 75.0, lat=(300, 3.0, 5.5, 7.0), calls=(300, 300), image=False)
    seeing = model("groq", "seeing-x", 62.0, lat=(300, 3.4, 6.0, 8.0), calls=(300, 300), image=True)
    unknown = model("nim", "blind-x", 90.0, lat=(300, 2.0, 5.8, 7.0), calls=(300, 300))
    module = load_model_plan(scratch, [text, seeing, unknown])
    ordering = importlib.import_module("modelplan.ordering")
    rows = [dict(text), dict(unknown), dict(seeing)]
    check("waits within the tie (5.5, 5.8 and 6.0 s) are the same speed: the route that states image input goes first, then one that states nothing, then text only",
          ids(ordering.wait_order(LANE, rows, pol)) == ["seeing-x", "blind-x", "text-x"], str(ids(ordering.wait_order(LANE, rows, pol))))
    plain = dict(pol, roles={LANE: {"prefer_vision": False}})
    check("...and with `prefer_vision` off the rating decides between them", ids(ordering.wait_order(LANE, rows, plain)) == ["blind-x", "text-x", "seeing-x"],
          str(ids(ordering.wait_order(LANE, rows, plain))))
    fresh = model("mistral", "fresh-x", 95.0)                                                          # no latency on record
    check("an unmeasured route goes after every measured one (unknown is not fast)", ids(ordering.wait_order(LANE, rows + [dict(fresh)], pol))[-1] == "fresh-x")
    slow_star = model("nim", "slow-star", 79.0, lat=(500, 30.0, 50.0, 60.0), calls=(500, 500))
    fast_one = model("nim", "fast-one", 74.0, lat=(500, 2.0, 4.0, 5.0), calls=(500, 500))
    spare = [model("mistral", "m-%d" % i, 70.0 + i, lat=(300, 10.0 + i, 15.0 + i, 18.0), calls=(300, 300)) for i in range(2)]
    rows = [slow_star, fast_one] + spare
    module = load_model_plan(scratch, rows)
    chain_mod, state = importlib.import_module("modelplan.chain"), importlib.import_module("modelplan.state")
    state.reset()
    state.POLICY_CACHE.update(pol)
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    importlib.import_module("modelplan.lane_rules").resolve_lane_rules([dict(m) for m in rows], pol, tiers)
    _eligible, by_provider, _order, _rejected = chain_mod.candidates(LANE, tiers[LANE], [dict(m) for m in rows], dict(pol, tiers=tiers), "quality", 2)
    check("each provider's FASTEST route at or above the floor is its first candidate, not its best scored one (a flagship would take the provider's slot)",
          [m["id"] for m in by_provider.get("nim", [])][:1] == ["fast-one"], str({p: [m["id"] for m in q] for p, q in by_provider.items()}))
    _eligible, by_provider, _order, _rejected = chain_mod.candidates("code", tiers["code"], [dict(m) for m in rows], dict(pol, tiers=tiers), "quality", 2)
    check("...on that lane only: `code` still offers the provider's best scored route first", [m["id"] for m in by_provider.get("nim", [])][:1] == ["slow-star"],
          str({p: [m["id"] for m in q] for p, q in by_provider.items()}))
    module = load_model_plan(scratch, POOL)
    chain, _tiers = plan(module, POOL, dict(pol, bound_tolerance=0), lane="code")          # the strict bound: mid-x (p95 70 s) is 17% over code's 60 s
    check("another lane on the same pool is untouched: `code` keeps its own rule - the fastest of the routes within 5 points of the best rated one that may lead, "
          "so the 3.4 s route rated 6.5 points under that one does not lead it", ids(chain)[:1] == ["quick-x"], str(ids(chain)))

    # ---- 3. the clock ----------------------------------------------------------------------------------------------------------------------
    module = load_model_plan(scratch, POOL)
    writer, state = importlib.import_module("modelplan.writer"), importlib.import_module("modelplan.state")
    live_timeout = importlib.import_module("live_timeout")
    lp = importlib.import_module("latency_plan")
    check("the role's clock: a 50 s chain inside the client's 60 s, the head cut at 25 s, a link given the other 25 s, and the next link still opens after a cut head",
          (lane_roles.chain_budget(spec), lane_roles.head_timeout(spec), lane_roles.link_timeout(spec)) == (50.0, 25.0, 25.0)
          and lane_roles.chain_budget(spec) + lane_roles.CLIENT_MARGIN == spec["patience"] and lane_roles.chain_budget(spec) - lane_roles.head_timeout(spec) >= lane_roles.MIN_LINK)
    longer = lane_roles.role_of(LANE, {"roles": {LANE: {"patience": 90}}})
    check("it follows the policy: a client that waits 90 s gets an 80 s chain and a 40 s head; one that waits as long as a room gets no clock of its own",
          (lane_roles.chain_budget(longer), lane_roles.head_timeout(longer)) == (80.0, 40.0)
          and lane_roles.chain_budget(lane_roles.role_of(LANE, {"roles": {LANE: {"patience": 300}}})) is None)
    state.reset()
    state.POLICY_CACHE.update(pol)
    head, link, work = writer.as_entry(LANE, dict(LITE)), writer.as_entry(LANE, dict(QUICK), link=True), writer.as_entry("code", dict(LITE))
    check("the planner writes the head row at 25 s, every link at 25 s, the 50 s budget on each, and a room lane's rows as they were (120 s, no budget)",
          head["litellm_params"]["timeout"] == 25 and link["litellm_params"]["timeout"] == 25 and head["model_info"]["chain_budget"] == link["model_info"]["chain_budget"] == 50
          and work["litellm_params"]["timeout"] == 120 and "chain_budget" not in work["model_info"] and head["model_info"]["client"] == "agent", str((head, link, work)))
    link["model_name"] = LANE + "-fb1"
    cfg = {"model_list": [head, link, work], "router_settings": {"fallbacks": [{LANE: [LANE + "-fb1"]}]}}
    check("the gateway reads the lane's budget from its rows", live_timeout.budgets_of(cfg) == {LANE: 50.0}, str(live_timeout.budgets_of(cfg)))
    check("`--adapt` holds the head to its share of that budget (25 s) and a link to the budget (50 s); a room lane keeps the 120 s and 240 s",
          lp.ceiling_for(LANE, chained={LANE}, budget=50.0) == 25.0 and lp.ceiling_for(LANE + "-fb1", chained={LANE}, budget=50.0) == 50.0
          and lp.ceiling_for("code", chained={"code"}) == 120.0 and lp.ceiling_for("code", chained={"code"}, budget=450.0) == 120.0)
    now = time.time()
    slow_now = [[route("groq", "lite-x"), now - 60 - i, 20.0, LANE] for i in range(10)] + [[route("groq", "lite-x"), now - 30, None, LANE]]
    lp.adapt_cfg(cfg, lp.build_stats(slow_now, {}), now)
    check("a head whose p90 climbs to 20 s and that timed out once is not given more than 25 s", cfg["model_list"][0]["litellm_params"]["timeout"] == 25,
          str(cfg["model_list"][0]["litellm_params"]))

    # the gateway's walk (chain_deadline), with a stub router: the pure parts of the module, no litellm
    class _Timeout(Exception):
        def __init__(self, message="", model="", llm_provider="", **_kw):
            super().__init__(message)
            self.message = message

    class _Router(object):
        async def make_call(self, original_function, *args, **kwargs):
            return "answered"

        def _get_timeout(self, kwargs, data):
            return (data or {}).get("timeout")

        def _time_to_sleep_before_retry(self, e, *args, **kwargs):
            return 0

        async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
            return None

        @staticmethod
        def generate_model_id(model_group, litellm_params):
            return model_group

    stub = types.ModuleType("litellm")
    stub.Timeout = _Timeout
    stub.__path__ = []
    for name, attrs in (("litellm.integrations", {}), ("litellm.integrations.custom_logger", {"CustomLogger": object}), ("litellm.router", {"Router": _Router})):
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub
    config_path = os.path.join(scratch, "config.yaml")
    import yaml
    with open(config_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh)
    live_timeout.CONFIG, live_timeout._stamp, live_timeout._checked = config_path, None, 0.0
    sys.modules.pop("chain_deadline", None)
    deadline = importlib.import_module("chain_deadline")
    check("the gateway gives a request on the lane its own 50 s, shorter than a room's 240 s, and a room lane keeps 240 s",
          deadline.budget_for({"model": LANE}) == 50.0 and deadline.budget_for({"model": LANE + "-fb1"}) == 50.0 and deadline.budget_for({"model": "code"}) == deadline.CHAIN_SECONDS,
          str((deadline.budget_for({"model": LANE}), deadline.budget_for({"model": "code"}))))
    meta = {"deployment_model_name": LANE, "deployment": route("groq", "lite-x")}
    kwargs = {"model": LANE, "metadata": meta}
    router = _Router()
    first = asyncio.run(deadline._make_call(router, None, **kwargs))
    head_cut = deadline._get_timeout(router, kwargs, {"timeout": 25})
    check("the head's attempt opens with the whole 50 s ahead and is cut at its row's 25 s", first == "answered" and head_cut == 25.0
          and abs(meta[deadline.KEY]["deadline"] - meta[deadline.KEY]["start"] - 50.0) < 0.01, str(meta.get(deadline.KEY)))
    clock = meta[deadline.KEY]
    clock["start"], clock["deadline"] = clock["start"] - 25.5, clock["deadline"] - 25.5            # the head was cut: 25.5 s of the 50 are gone
    meta.update(deployment_model_name=LANE + "-fb1", deployment=route("nim", "quick-x"))
    second = asyncio.run(deadline._make_call(router, None, **kwargs))
    link_cut = deadline._get_timeout(router, kwargs, {"timeout": 25})
    check("after a cut head the next link is opened and given what is left (24.5 s, under its own 25 s)", second == "answered" and 24.0 <= link_cut <= 24.6, str(link_cut))
    clock["start"], clock["deadline"] = clock["start"] - 10.0, clock["deadline"] - 10.0             # the link refused fast, 10 s more: 14.5 s left
    try:
        asyncio.run(deadline._make_call(router, None, **kwargs))
        stopped = None
    except Exception as error:                                                                   # noqa: BLE001
        stopped = error
    check("with less than a link's 20 s left the walk stops: the client hears an error inside its 60 s, not silence", isinstance(stopped, _Timeout), repr(stopped))
    for name in ("litellm", "litellm.integrations", "litellm.integrations.custom_logger", "litellm.router", "chain_deadline"):
        sys.modules.pop(name, None)

    # ---- 4. a failing head is held at call time, the planner does not reorder for it ----------------------------------------------------
    module = load_model_plan(scratch, POOL)
    leading, _tiers = plan(module, POOL, pol)
    check("the planner does not read a failing mark: the same head leads the lane (the gateway holds a failing head at call time: tests/failing-head-hold.py)",
          ids(leading)[0] == "lite-x" and "quick-x" in ids(leading), str(ids(leading)))
    fail_cfg = {"model_list": [{"model_name": LANE, "litellm_params": {"model": route("groq", "lite-x"), "timeout": 25}, "model_info": {}},
                               {"model_name": LANE + "-fb1", "litellm_params": {"model": route("nim", "quick-x"), "timeout": 25}, "model_info": {}}]}
    answering = importlib.import_module("modelplan.answering")
    spend = [[route("groq", "lite-x"), now - 60 - i, None, LANE] for i in range(6)] + [[route("nim", "quick-x"), now - 60 - i, 9.0, LANE] for i in range(6)]
    lp.adapt_cfg(fail_cfg, lp.build_stats(spend, {}), now, fail_rules=answering.head_failing_rules(pol))
    check("`--adapt` marks a head that failed 6 of 6 calls on the lane, and not the link that answered", lp.failing(fail_cfg) == {(LANE, route("groq", "lite-x")): True},
          str(lp.failing(fail_cfg)))
    stability = importlib.import_module("modelplan.stability")
    plan_gate = importlib.import_module("plan_gate")
    rules = plan_gate.policy(pol)
    tier = dict(pol["tiers"][LANE], min_quality=59.5)
    module = load_model_plan(scratch, [LITE, QUICK, MINI])
    stability, ordering = importlib.import_module("modelplan.stability"), importlib.import_module("modelplan.ordering")
    check("a live head is replaced by a challenger at or above the floor whose wait is clearly shorter (by the hold's `speed_margin`)",
          "expected wait" in stability.clearly_faster(dict(LITE), dict(QUICK), LANE, tier, pol, rules), stability.clearly_faster(dict(LITE), dict(QUICK), LANE, tier, pol, rules))
    check("...never by one under the floor, however fast", stability.clearly_faster(dict(MINI), dict(QUICK), LANE, tier, pol, rules) == "")

    # ---- 5. rooms are excluded -------------------------------------------------------------------------------------------------------
    lane_served = importlib.import_module("lane_served")
    check("no room lane counts it (`lane_served.room_lanes`: the lanes a room's conversation runs on)", LANE not in lane_served.room_lanes() and "code" in lane_served.room_lanes(),
          str(lane_served.room_lanes()))
    cache_share, lane_roles_mod = importlib.import_module("cache_share"), importlib.import_module("lane_roles")
    check("...nor the room statistics (`cache_share.agent_lanes`, the step lanes of quota-watch: one rule, `lane_roles.loop_lanes`)",
          LANE not in cache_share.agent_lanes({}) and "code" in cache_share.agent_lanes({}) and cache_share.agent_lanes({}) == lane_roles_mod.loop_lanes({}),
          str(cache_share.agent_lanes({})))
    room_gate = importlib.import_module("room_gate")

    def caller(alias):
        return {"metadata": {"user_api_key_auth": types.SimpleNamespace(key_alias=alias, metadata={}, api_key="hash-" + alias)}}

    check("a room's key (class `agent`) is refused on the lane and on each of its links",
          room_gate.decide(LANE, caller("room-0a1b2c3d-x"), {})[0] is False and room_gate.decide(LANE + "-fb3", caller("room-0a1b2c3d-x"), {})[0] is False)
    check("...and is not this gate's business on its own lanes", room_gate.decide("code", caller("room-0a1b2c3d-x"), {}) == (True, ""))
    check("a client's key, a key no class claims and the master key are let through", all(room_gate.decide(LANE, caller(alias), {})[0] for alias in ("client-ide", "someone", "")))
    check("the policy may open the lane to rooms (`roles: {interactive: {rooms: true}}`)", room_gate.decide(LANE, caller("room-0a1b2c3d-x"), {"roles": {LANE: {"rooms": True}}})[0])

    async def hook(alias, model_name):
        auth = types.SimpleNamespace(key_alias=alias, metadata={}, api_key="h")
        return await room_gate.handler.async_pre_call_hook(auth, None, {"model": model_name}, "completion")
    try:
        asyncio.run(hook("room-0a1b2c3d-x", LANE))
        refused = None
    except Exception as error:                                                                   # noqa: BLE001
        refused = error
    check("the proxy hook answers a room 403 with a sentence that names the lane", getattr(refused, "status_code", None) == 403 and LANE in str(getattr(refused, "detail", "")), repr(refused))
    check("...and passes a client's request unchanged", asyncio.run(hook("client-ide", LANE)) == {"model": LANE})
    module = load_model_plan(scratch, POOL)
    write, state = importlib.import_module("modelplan.write"), importlib.import_module("modelplan.state")
    state.reset()
    state.POLICY_CACHE.update(pol)
    row = next((r for r in write.callback_rows() if r[1] == settings.ROOM_GATE_CALLBACK), None)
    check("the planner lists the gate first in the proxy's callbacks while a lane says `rooms: false`", row is not None and row[2] == {"first": True}
          and row[0].endswith("room_gate.py"), str(row))
    state.POLICY_CACHE.update(roles={LANE: {"rooms": True}})
    # e8a15f9 (2026-11-18): every derived `<lane>-free` / `-paid` variant is `rooms: False`, so the gate is listed whenever the variants exist; what this
    # lane's `rooms: true` must still do is keep the lane itself off the list the gate refuses rooms on.
    closed = lane_roles.lanes_where(state.POLICY_CACHE, "rooms", False)
    check("...and the lane is not among the lanes the gate refuses rooms on once the policy opens it (other lanes stay closed)",
          LANE not in closed and closed, str(closed))
    manifest = open(os.path.join(HERE, "..", "install", "manifest.tsv"), encoding="utf-8").read()
    check("the gate is installed beside the other callbacks (a manifest row)", "litellm/room_gate.py\t{etc}/room_gate.py\t644\tmodule" in manifest)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all interactive-lane checks hold")
sys.exit(0)
