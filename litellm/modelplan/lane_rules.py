"""`modelplan.lane_rules` - what each lane asks of a model and of a provider before the chain is built: `resolve_lane_rules` (the floors, the derived strict floor, the room window of
a lane, the condense window), `provider_headroom`, `lane_need`, `head_bar`, `below_head_bar`, the default lanes. Level 5: it may import levels 0-4 and no module of its own level.
"""

import time
import gateway_store
import lane_roles
import provider_map

try:
    import quota_state                      # the one quota state: used-up windows, scarce allowances, purses
except ImportError:                   # then no window is known spent and only the registry says what is scarce
    quota_state = None

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import limits as _limits
from modelplan import outcome_rank as _outcome_rank
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def default_lanes(pol, tiers):
    """Add the lanes of DEFAULT_TIERS that `tiers` does not define; returns the names added."""
    if (pol or {}).get("default_lanes") is False:
        return []
    added = [name for name in _settings.DEFAULT_TIERS if name not in tiers]
    for name in added:
        tiers[name] = dict(_settings.DEFAULT_TIERS[name])
    return added
def note_lane_modes(name, tier):
    """A lane whose policy says `tool_calls: false` makes no tool call: it takes a model that cannot call tools, as the
    one-completion lanes do."""
    if isinstance(tier, dict) and tier.get("tool_calls") is False:
        _state.TOOLS_OPTIONAL_TIERS.add(name)
def window_room_share(pol):
    """The share of a paced premium window's daily budget the room lanes may plan on (policy `window_room_share`, 0..1); the rest is for the
    lanes of one completion per call."""
    try:
        return min(1.0, max(0.0, float((pol or {}).get("window_room_share", _settings.WINDOW_ROOM_SHARE))))
    except (TypeError, ValueError):
        return _settings.WINDOW_ROOM_SHARE
def clears_strict_floor(item, tier, pol, tier_name=""):
    """Does this model clear the tier's floor WITHOUT the free-model relief?

    Used to keep a relieved model out of first place. The relief (`quality_relief`) exists so that a
    free model just under the bar can hold the deep end of a chain instead of the local 8B; it was
    never meant to choose the model that does the work. Measured case: `reasoning` at `agentic >= 70`
    still proposed minimax-m3 at 63.5 as primary.
    """
    floor = (tier or {}).get("min_quality") or 0
    if not floor:
        return True
    have, _cat = _scoring.rating_of(item, tier_name, tier)
    if have is None:
        have = item.get("quality")
    if have is None:
        # Unranked but measured at our size: `eligible()` already decided that case on our own
        # evidence, so do not overrule it here.
        return True
    return have >= floor
def lane_tier(name, pol):
    return ((pol or {}).get("tiers") or {}).get(name) or {}
def room_lane_min_daily(pol):
    """Requests a day a model needs to head a ROOM lane (role `shape: loop`): policy `room_lane_min_daily`, else `ROOM_LANE_MIN_DAILY`.

    A room is a loop of hundreds of calls (measured on one gateway: 1,229 room calls in one day), so an allowance of tens a day is spent in
    minutes. The lane's own measured demand cannot set this bar: it is what the head managed to serve, so a lane led by a 20-a-day
    model measures 17 a day and the model looks like enough (`review`, 2026-10-06). Such a model may still sit in a single-shot lane
    and deep in a chain."""
    try:
        return max(0, int((pol or {}).get("room_lane_min_daily", _settings.ROOM_LANE_MIN_DAILY)))
    except (TypeError, ValueError):
        return _settings.ROOM_LANE_MIN_DAILY
def asks_for(name, pol):
    """What lane `name`'s role says its head must afford (`needs_calls_per_day`): "room", "demand", a number, or None. A loop role that says nothing is "room":
    a lane a room runs steps on has always been held to the room bar."""
    role = _scoring.role(name, pol)
    asked = role["needs_calls_per_day"]
    return asked if asked is not None else "room" if role["shape"] == "loop" else None
def lane_need(name, tier, pol, want=None):
    """`(requests a day the head of lane `name` must afford, the words that say where it comes from)`. The tier's own `min_capacity` (policy) first, else the
    role's number; else the volume the primary has to survive: the primary's share (policy `primary_share`; a chain exists for the overflow, so one free model need not carry the whole peak) of 1.5 times the lane's busiest-day volume, which
    the role's `needs_calls_per_day` reads as the calls of the lane's head in the day (`room`, the planner's old reading: raised to the room bar) or as what the lane
    is really asked for over a week, its fallbacks' calls counted (`demand`: `stores.lane_demand`, no bar of its own); no volume known, a figure by the lane's `want`.
    A lane of one completion per call (role `few_calls`) needs one."""
    asked, need, source = asks_for(name, pol), (tier or {}).get("min_capacity"), "from the policy"
    want = want or (tier or {}).get("want") or "quality"
    if need is None and isinstance(asked, (int, float)):
        need, source = int(asked), "the role's own figure"
    if need is None:
        peak = _stores.lane_demand(name) if asked == "demand" else (_stores.load_usage() or {}).get(name)
        if peak:
            share = float((pol or {}).get("primary_share") or 1.0)
            need, source = int(peak * 1.5 * share), "%s %d/day, the primary's share %d%%" % ("demand" if asked == "demand" else "peak", peak, int(share * 100))
        else:
            need, source = {"quality": 200, "balance": 1000, "speed": 1000, "throughput": 10000}.get(want, 200), "the role's default (no measurements)"
    if _scoring.role(name, pol)["few_calls"]:
        return min(need, 1), "a single-shot lane: any learned or declared capacity serves"
    if asked == "room" and need < room_lane_min_daily(pol):
        return room_lane_min_daily(pol), "a room lane: a room is hundreds of calls, so the lane's measured demand (%s) is not the bar" % need
    return need, source
def free_row(item):
    """True for a row that costs nothing per call: a free model, not one of a paced subscription's window (`_paced`: money, however it is billed)."""
    return bool(item.get("free")) and not item.get("_paced")
def stands_short(item, name, pol):
    """True when `item`'s allowance may be under the lane's need and it still stands (`short_quota` of the role): a FREE row only. A priced row, or one of a
    paced subscription, spends money or a purse that a room lane's loop of calls would drain (the purse rule), so it keeps the room bar."""
    return _scoring.role(name, pol)["short_quota"] != "none" and free_row(item)
def head_bar(name, need, pol, item=None):
    """Requests a day a model must afford to LEAD room lane `name`: any allowance at all where the role lets a short one lead (`short_quota: head`) and the
    row is free (`stands_short`; `item` None: a free one), the room bar on a `room` lane or for a priced row (whatever the lane's own need comes to), else
    the lane's need."""
    if _scoring.role(name, pol)["short_quota"] == "head" and (item is None or free_row(item)):
        return 1
    return room_lane_min_daily(pol) if asks_for(name, pol) == "room" or (item is not None and not free_row(item)) else need
def below_head_bar(item, bar, pol):
    """True when the model's own daily allowance (a paced window counts its room share) is under `bar`, the requests a day a head of its lane must afford
    (`head_bar`). An unknown allowance of a subscription's model is not a measurement and is left to the lane's own capacity rule."""
    cap = item.get("capacity") or 0
    if not cap and item.get("purse_unknown"):
        return False
    if item.get("_paced") and cap:
        cap = int(cap * window_room_share(pol))
    return cap < bar
def provider_headroom(row, name, pol):
    """`""` when the provider of `row` can carry one more room-lane head, else the reason in words.

    Daily: its allowance less what the lanes planned before this one booked on it (`BOOKED`) against the larger of the lane's head bar (`head_bar`) and its
    calls of the day (a lane a short allowance may lead needs one). Per minute: the heads it already carries plus this one, each needing the lane's steps a minute, against the
    provider's requests a minute. Nothing is known about a provider with no stated allowance, so it is not refused."""
    prov = str(row.get("provider") or "")
    tier = lane_tier(name, pol)
    cap = int(row.get("capacity") or 0)
    if not cap:
        # Unknown counts as low (the rule for prices): a model with no stated or learned allowance is not room for another lane.
        return "%s states no daily allowance for %s" % (prov, str(row.get("id") or "")[:30])
    bar = head_bar(name, lane_need(name, tier, pol)[0], pol, row)
    want = bar if bar <= 1 else max(bar, int((_stores.load_usage() or {}).get(name) or 0))     # a lane a short allowance may lead needs only that
    left = cap - _state.BOOKED.get(prov, 0)
    if left < want:
        return "%s has %d requests/day, %d already booked by the lanes planned before, and %s needs %d" % (prov, cap, _state.BOOKED.get(prov, 0), name, want)
    try:
        _tpm, rpm = _limits.per_minute_limits(row, pol)
    except Exception:                                             # noqa: BLE001 - no limit known is no refusal
        rpm = None
    steps = float(tier.get("min_steps_per_minute", (pol or {}).get("min_steps_per_minute")) or 0)
    if rpm and steps and (_state.HEAD_COUNT.get(prov, 0) + 1) * steps > float(rpm):
        return "%s allows %s requests/minute, %d lane head(s) already on it, and each needs %g steps a minute" % (
            prov, rpm, _state.HEAD_COUNT.get(prov, 0), steps)
    return ""
def quantile(values, q):
    """The `q` quantile of `values` by linear interpolation (None for none)."""
    ordered = sorted(values)
    if not ordered:
        return None
    pos = max(0.0, min(1.0, float(q))) * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)
def outcomes_evidence(lane, pol, now=None):
    """`{route: merged rooms}` for the routes that served a merged room on `lane` in the outcomes window, {} when the file is missing or
    older than `outcomes_fresh_hours` (a stale file is no evidence: the lane plans as on a fresh install). A room that was rotated off
    the lane is not counted for it (`model-outcomes` credits it as a failure)."""
    now = time.time() if now is None else now
    data = gateway_store.read_json(_settings.OUTCOMES_FILE, {})
    data = data if isinstance(data, dict) else {}
    try:
        age = now - float(data.get("written"))
        limit = float((pol or {}).get("outcomes_fresh_hours") or _settings.OUTCOMES_FRESH_HOURS) * 3600.0
    except (TypeError, ValueError):
        return {}
    if age > limit:
        return {}
    found = {}
    for route, row in ((((data.get("since") or {}).get("lane_routes") or {}).get(lane)) or {}).items():
        merged = int((row or {}).get("merged_rooms") or 0)
        if merged >= 1:
            key = _limits.stored_key(route)
            found[key] = found.get(key, 0) + merged
    return found
def room_window(pol):
    """Tokens a model must take in one request to serve a room: the larger of the room client SDK's minimum and the condenser ceiling a room grows
    to before it condenses (the room client's profile publisher writes it - the client setting plus the full-profile prefix - into `room-window.json`;
    without that file, the measured step size). One number for every room lane."""
    ceiling = 0
    data = gateway_store.read_json(_settings.ROOM_WINDOW_FILE, {})
    try:
        ceiling = int(float((data if isinstance(data, dict) else {}).get("condenser_ceiling") or 0))
    except (TypeError, ValueError):
        ceiling = 0
    if ceiling <= 0:
        ceiling = _stores.step_tokens(pol)
    return max(int((pol or {}).get("canvas_min_window") or _settings.CANVAS_MIN_WINDOW), ceiling)
def condense_window(pol):
    """Tokens a model must take in one request to serve the `condense` lane. The measured p90 prompt size of the calls asked of the lane
    (`quota-watch` publishes it into `step-size.json`) with headroom; without a fresh reading, half the room window - the condenser summarises
    half of the view a room grows to. Never a typed size (measured 2026-10-11: 4000 against summaries of 7.8-11.1k tokens)."""
    path = gateway_store.store_path("step-size", gateway_store.CONFIG)
    measured = quota_state.measured_condense(path) if quota_state is not None else None
    if measured:
        return int(-(-measured * _settings.CONDENSE_HEADROOM // 1000) * 1000)
    return int(room_window(pol) // 2)
def is_room_lane(name, tier):
    """A lane a room can run on: a lane of agent steps that is not a one-completion lane."""
    spec = _scoring.role(name)
    return spec["steps"] and not spec["few_calls"] and (tier or {}).get("tool_calls") is not False
def resolve_lane_rules(models, pol, tiers, now=None):
    """Write the run's lane rules into `tiers` (the dicts `lane_tier` returns): a room lane's request size is at least `room_window`; a lane
    whose role has a `floor_q` (or with a `floor_quantile`) gets its rating category and, unless the policy pins `min_quality`, a floor that is the
    quantile of the ratings of the routes that pass the HARD checks only (deny, key, context and request cap at the room window, tools,
    benchmark) - not of the routes that already clear a floor, which would be circular. Fewer than `FLOOR_POOL_MIN` rated routes: no floor.
    Also loads the merged-room evidence that admits a route below the floor (`outcomes_evidence`) and what the rooms achieved (`outcome_rank`)."""
    for name in _state.DERIVED_FLOOR:
        tiers.get(name, {}).pop("min_quality", None)       # a floor this module derived earlier is not the policy's pin
    _state.EVIDENCE.clear()
    _state.OUTCOME_RANK.clear()
    _state.OUTCOME_RANK.update(_outcome_rank.outcome_build(pol, now))      # what the rooms achieved, read once: the class that orders routes of equal rating
    _state.DERIVED_FLOOR.clear()
    _state.FLOORS.clear()
    window = room_window(pol)
    for name, tier in tiers.items():
        if is_room_lane(name, tier):
            tier["request_tokens"] = max(int(tier.get("request_tokens") or 0), window)
    if _settings.CONDENSE_LANE in tiers and (tiers[_settings.CONDENSE_LANE] or {}).get("request_tokens") is None:      # a policy that sets its own size keeps it
        cond = condense_window(pol)
        tiers[_settings.CONDENSE_LANE]["request_tokens"] = cond
        tiers[_settings.CONDENSE_LANE].setdefault("step_tokens", cond)
    for name, tier in tiers.items():
        spec = _scoring.role(name, pol)
        if spec["floor_q"] is None and "floor_quantile" not in tier:
            continue
        tier["rating_category"] = tier.get("rating_category") or spec["category"]
        if tier.get("evidence", spec["evidence"]):
            _state.EVIDENCE[name] = outcomes_evidence(name, pol, now)
        if tier.get("min_quality") is not None:
            _state.FLOORS[name] = "pinned by the policy: min_quality %g" % float(tier["min_quality"])
            continue
        q = float(tier.get("floor_quantile", spec["floor_q"] if spec["floor_q"] is not None else 0.5))
        hard = dict(tier, min_quality=0, admit=[""])
        best = {}
        for m in models:
            if not _eligibility.eligible(dict(m), hard, pol, name):
                continue
            value = _scoring.published_rating(m, name, tier)
            if value is not None:
                best[str(m.get("id"))] = max(value, best.get(str(m.get("id")), 0.0))
        if len(best) < _settings.FLOOR_POOL_MIN:
            _state.FLOORS[name] = "no derived floor: %d rated route(s) pass the hard checks (%d needed) - nothing is refused on rating" % (
                len(best), _settings.FLOOR_POOL_MIN)
            continue
        floor = min(round(quantile(best.values(), q), 1), max(best.values()))
        tier["min_quality"] = floor
        _state.DERIVED_FLOOR.add(name)
        _state.FLOORS[name] = "derived %g: the %g quantile of %s on %d routes that pass the hard checks (window %d)" % (
            floor, q, tier["rating_category"], len(best), _limits.request_tokens_for(tier, pol))

def lane_floors(tiers, pol=None):
    """The floor each lane admits a head by, as one run decided it: `{lane: {"floor", "category", "source", "why"}}`. `floor` is the number a head is
    held to (`tier["min_quality"]`: the policy's pin, the shipped default's, or the quantile `resolve_lane_rules` derived), None when the lane has none
    (too few rated routes); `category` the rating it is read in; `source` `pinned` (a number somebody stated), `derived` (this run's quantile) or `none`;
    `why` the sentence the report prints. A lane that states no floor and asks for none is not in it. Call after `resolve_lane_rules`."""
    out = {}
    for name, tier in sorted((tiers or {}).items()):
        tier = tier if isinstance(tier, dict) else {}
        value = tier.get("min_quality")
        if value is None and name not in _state.FLOORS:
            continue
        out[name] = {"floor": float(value) if value is not None else None,
                     "category": tier.get("rating_category") or _scoring.role(name, pol)["category"],
                     "source": "derived" if name in _state.DERIVED_FLOOR else "pinned" if value is not None else "none",
                     "why": _state.FLOORS.get(name) or "pinned by the lane's tier: min_quality %g" % float(value)}
    return out
def publish_floors(tiers, pol, path="guard", now=None):
    """Put `lane_floors` into guard.json, beside `served` and `degraded` (the keys `model-plan` owns; `model-guard` keeps them): `{version, written, lanes}`
    with the lanes of `lane_floors`, so a process outside the planner reads the number a lane admits a head by instead of recomputing it - the guard's
    own `floors` holds the policy's pins only. One locked read-modify-write and an atomic replace. Returns the view written."""
    return _publish("lane_floors", lane_floors(tiers, pol), path, now)
def publish_roles(pol, path="guard", now=None):
    """Put `lane_roles` into guard.json, beside `lane_floors`: `{version, written, lanes, pools}` with `lane_roles.client_view(pol)` (which lanes a person's tool
    may call, and why, and what each lane is for) and `lane_roles.pools(pol)` (the lanes of each purpose, in order), so the key tool that sets a client key's
    `models` and the orchestrator that picks a lane read them instead of holding lists. Same write as `publish_floors`. Returns the view written."""
    return _publish("lane_roles", lane_roles.client_view(pol), path, now, pools=lane_roles.pools(pol))
def publish_order(cfg, path="guard", now=None):
    """Put `lane_order` into guard.json: `{version, written, lanes}` with `written_order(cfg)`, the order the config just written holds every lane in (head first),
    so a reader that shows a lane's queue (usage.json `lead.queue`, the panel) shows the written order and not the policy's. Returns the view written."""
    return _publish("lane_order", written_order(cfg), path, now)
def publish_cards(cfg, path="guard", now=None, document=None):
    """Put `lane_cards` into guard.json beside `lane_order`: the lane-capability document `GET /v1/task-capabilities` serves (`task_capabilities.cards_document(cfg)`),
    as `{version, written, lanes, gatewayOrigin, generatedAt, publicModels}`. It is computed here because the planner knows the chain's order. Same write as
    `publish_order`. `document` is the card document when the caller has built it. Returns the view written."""
    import task_capabilities
    document = document if document is not None else task_capabilities.cards_document(cfg)
    return _publish("lane_cards", document["lanes"], path, now, gatewayOrigin=document["gatewayOrigin"], generatedAt=document["generatedAt"],
                    publicModels=document["publicModels"], configDigest=task_capabilities.config_digest(cfg))
def written_order(cfg):
    """`{lane: [{"alias", "provider", "model"}, ...]}`: each lane's links as the config holds them, head first (the lane's own row, then `-fb1`, `-fb2`, ...).
    `provider` is the account the row is filed under (`provider_map.deployment_basket`, else the route's basket), None when nothing names one."""
    rows = {}
    for entry in (cfg or {}).get("model_list") or []:
        alias = str((entry or {}).get("model_name") or "")
        params = (entry or {}).get("litellm_params") or {}
        if not alias or not isinstance(params, dict):
            continue
        base, _, tail = alias.rpartition("-fb")
        lane, place = (base, int(tail)) if base and tail.isdigit() else (alias, 0)
        provider = provider_map.deployment_basket(params) or provider_map.basket_of_params(params)
        rows.setdefault(lane, []).append((place, {"alias": alias, "provider": provider or None, "model": str(params.get("model") or "")}))
    return {lane: [row for _place, row in sorted(links, key=lambda pair: pair[0])] for lane, links in sorted(rows.items())}
def _publish(key, lanes, path, now, **extra):
    """One locked read-modify-write of guard.json: `key` becomes `{version: 1, written, lanes, **extra}`, every other key stays. Returns the view."""
    view = dict({"version": 1, "written": int(time.time() if now is None else now), "lanes": lanes}, **extra)

    def put(state):
        state = state if isinstance(state, dict) else {}
        state[key] = view
        return state
    gateway_store.update_json(path, put, default=dict)
    return view

__all__ = ['asks_for', 'below_head_bar', 'clears_strict_floor', 'condense_window', 'default_lanes', 'free_row', 'head_bar', 'is_room_lane', 'lane_floors', 'lane_need', 'lane_tier', 'note_lane_modes', 'outcomes_evidence', 'provider_headroom', 'publish_cards', 'publish_floors', 'publish_order', 'publish_roles', 'quantile', 'resolve_lane_rules', 'room_lane_min_daily', 'room_window', 'stands_short', 'window_room_share', 'written_order']
def _say_lane_rules(models, pol, tiers):
    """Decide the lane rules of this run once, and say the floors, the merged-room evidence and the outcome rank."""
    # The lane rules of this run, decided once: the room window, the rating category and the floor of `code`/`review`/`reasoning`
    # (a quantile of the hard-checked pool), and the merged-room evidence that admits a route below the floor.
    resolve_lane_rules(models, pol, tiers)
    for lane, sentence in sorted(_state.FLOORS.items()):
        print("  floor %s: %s" % (lane, sentence))
    for lane, found in sorted(_state.EVIDENCE.items()):
        if found:
            print("  evidence %s: %d route(s) served merged rooms in the outcomes window: %s" % (
                lane, len(found), ", ".join("%s (%d)" % (r, n) for r, n in sorted(found.items(), key=lambda kv: -kv[1])[:8])))
    rank = _state.OUTCOME_RANK
    if rank.get("stale"):
        print("  outcome rank: %s older than its window - no evidence from it (the lanes plan as on a fresh install)" % ", ".join(rank["stale"]))
    table = _outcome_rank.outcome_table(rank)
    if table:
        print("  outcome rank (%s): what a route's rooms achieved against the rest of its lane, from %d rooms on; it orders routes of EQUAL rating only%s" % (
            rank["mode"], rank["min_rooms"], "" if rank["mode"] == "apply" else " and moves nothing in shadow"))
        for line in table:
            print(line)
    # The `reliab` column below is a rate over a stated window, and says so here, because
    # the same figure without a window produced a wrong recommendation from a human reader in minutes.
    print("Reliability: %s" % _evidence.reliability_legend())
