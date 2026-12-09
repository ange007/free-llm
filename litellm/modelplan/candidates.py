"""`modelplan.candidates` - the routes the tool-call bench should measure because a lane would take them if a tool call were shown for them.

The bench measures what is in the gateway's config, and the planner admits what the bench has measured: a good model that is in no lane is
never measured and so never admitted. This module asks the planner's own gates which routes that is. A route is a candidate when

  * it would stand in a room lane (`eligible`, with the lane's rating floor, context, request cap, deny list and key) or in `lead`
    (`lead_eligible` and the lane's `min_quality`) if a tool call were shown for it: every hard check but the tool evidence is the planner's,
    run on a copy of the row with that one thing granted (`tool_call`, `_tools_confirmed`), so a rule changed there changes this too;
  * and no tool-call verdict of its own is current: it has none, or the latest is older than the stale age (or undated).

A route whose measured tool call failed through the gateway is not a candidate (`capability_barred` keeps it out of the lanes, and the
planner's own deny keeps it out here); a priced model of an account whose paid switch is off is not one either (`lane_policy.priced_blocked`,
the planner's own rule). What the bench then adds - the provider's pace and allowance, the back-off of a route found not served - is the
bench's (`model-context-bench --candidates`). Level 10: it may import every other level.
"""

import argparse
import contextlib
import datetime
import io

import lane_policy
import provider_map

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import marked as _marked
from modelplan import preview as _preview
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state


def measurement_of(item, today):
    """`(state, age)` of the route's tool-call verdict: `("none", None)` when no path has one, `("undated", None)` when it has no date, else
    `("dated", days)`. The gateway's verdict is the one the planner reads first; the provider's own endpoint's stands in where there is none."""
    big = _evidence.big_for(item)
    if big.get("tools_ok") is not None:
        when = big.get("tools_when")
    elif big.get("tools_ok_direct") is not None:
        when = big.get("tools_direct_when")
    else:
        return "none", None
    try:
        return "dated", (today - datetime.date.fromisoformat(str(when or "")[:10])).days
    except ValueError:
        return "undated", None


def _tools_granted(item):
    """A copy of the row as if something showed it calls tools: every other check of the planner then speaks for itself."""
    row = dict(item)
    row["tool_call"] = True
    row["_tools_confirmed"] = True
    row.pop("tools_inherited_from", None)
    row.pop("denied_reason", None)
    return row


def lanes_if_measured(item, tiers, pol, room_lanes=True):
    """`[lane]` the route would stand in if a tool call were shown for it: the room lanes (role `shape: loop`, `room_lanes`) and `lead`.
    The rating of the lane is the published one (`published_rating`), never an estimate from this route's own bench."""
    granted = _tools_granted(item)
    lanes = []
    for name, tier in (tiers or {}).items():
        if not room_lanes or name in _state.TOOLS_OPTIONAL_TIERS or not _scoring.is_loop(name, pol):
            continue
        if _eligibility.eligible(dict(granted), tier, pol, name):
            lanes.append(name)
    if _marked.lead() is not None:
        lead_tier = _marked.lead_tier(pol)
        # A row of the ordinary pool reaches `lead` as one of the free fill (plan_lead: free, and not a provider the lane excludes); a row
        # of the lead pool is a marked provider's own, whose price class the caller has already judged.
        offered = (not room_lanes) or (item.get("free") and str(item.get("provider") or "") not in set(lead_tier.get("exclude_providers") or ()))
        ok, _why = _marked.lead_eligible(dict(granted), lead_tier, pol) if offered else (False, "")
        rating = _scoring.published_rating(granted, _settings.LEAD_LANE, lead_tier)
        if ok and rating is not None and rating >= float(lead_tier.get("min_quality") or 0):
            lanes.append(_settings.LEAD_LANE)
    return lanes


def best_rating(item, lanes, tiers, pol):
    """The highest published rating of the route over the lanes it would stand in, or None when none of them has one for it."""
    lead_tier = _marked.lead_tier(pol) if _marked.lead() is not None else {}
    found = [_scoring.published_rating(item, lane, lead_tier if lane == _settings.LEAD_LANE else (tiers or {}).get(lane)) for lane in lanes]
    found = [value for value in found if value is not None]
    return max(found) if found else None


def tool_candidates(rows, tiers, pol, stale_days, today, lead_rows=()):
    """The candidates among `rows` (the ordinary lanes' pool) and `lead_rows` (the lead lane's own pool, whose providers no room lane draws on),
    best rated first: `[{route, provider, id, rating, lanes, reason, state, age, free}]`, `route` the bench's `provider:model`. A route with
    a current tool-call verdict (younger than `stale_days`) is not listed; one found failing is not either (see the module docstring)."""
    seen, out = set(), []
    for pool, room in ((rows, True), (lead_rows, False)):
        for item in pool:
            provider, model = str(item.get("provider") or ""), str(item.get("id") or "")
            route = "%s:%s" % (provider, model)
            if not provider or not model or provider_map.is_local(provider):
                continue
            if item.get("tool_call") is False:
                continue                                         # the provider says it takes no tools: no lane admits it whatever a bench says
            if not item.get("free") and lane_policy.priced_blocked(pol, provider, item):
                continue                                         # the paid switch of its account is off: a probe is a purchase
            state, age = measurement_of(item, today)
            if state == "dated" and age < stale_days:
                continue                                         # a current verdict: nothing to renew
            lanes = lanes_if_measured(item, tiers, pol, room_lanes=room)
            if not lanes:
                continue
            if route in seen:
                for entry in out:
                    if entry["route"] == route:
                        entry["lanes"] = sorted(set(entry["lanes"]) | set(lanes))
                continue
            seen.add(route)
            out.append({"route": route, "provider": provider, "id": model, "lanes": lanes, "free": bool(item.get("free")),
                        "rating": best_rating(item, lanes, tiers, pol), "state": state, "age": age,
                        "reason": ("never measured" if state == "none" else "measurement undated" if state == "undated"
                                   else "measurement %d days old" % age)})
    return sorted(out, key=lambda entry: (entry["rating"] is None, -(entry["rating"] or 0.0), entry["route"]))


def collect_tool_candidates(stale_days, today=None):
    """The candidates of this gateway today: the planner's own first two phases (`gather`, `build_pool` - what `model-plan --check` runs
    before it plans a lane; they read, write nothing and call no model) and `tool_candidates` over the pool they build. The phases' report
    is not printed. `[]` when the planner has nothing to plan from."""
    args = argparse.Namespace(check=True, write=False, verify=False, no_verify=True, reprobe=False, score=False)
    run = _state.Run(args=args, only=set())
    with contextlib.redirect_stdout(io.StringIO()):
        for phase in (_preview.gather, _preview.build_pool):
            if phase(run) is not None:
                return []
    return tool_candidates(run.pool.models or [], run.inputs.tiers or {}, run.inputs.pol or {}, stale_days,
                           today or datetime.date.today(), lead_rows=run.pool.lead_pool or [])


__all__ = ['best_rating', 'collect_tool_candidates', 'lanes_if_measured', 'measurement_of', 'tool_candidates']
