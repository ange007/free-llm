"""`modelplan.outcome_rank` - what the orchestrator's own rooms achieved on a route, as a small class that breaks ties and demotes a clearly worse head inside the rating band.

Transport scores say a route answers; they do not say
whether the rooms it served ended merged. Two stores written on the orchestrator host and carried here say it:

  `model-outcomes.json`  `since.lane_routes[lane][route]`: the rooms the route served most of on the lane (`rooms`), how many of them merged
                         (`merged_rooms`, judged from git) and how many were rotated off the lane by failed rounds (`left_rooms`). A room that did not
                         merge is a failure of the route: no commit, a red check, a review that never passed and an abandoned room are all "not merged".
  `route-verdicts.json`  `routes[model]`: the first landed review round of each task (ok / changes) per author model, with the served names of
                         the model (`names`), so the planner's route key finds it without knowing how the orchestrator spells a model.

A route is judged against the REST of its lane (leave one out): from `OUTCOME_MIN_ROOMS` rooms on, it is clearly better (+1) when the lower end of
its Wilson interval is at or over the rate of the others, clearly worse (-1) when the upper end is under it, else 0; a route with fewer rooms, or
a lane with fewer rooms elsewhere, has no sign at all. The first-round verdicts are judged the same way against the other models, with the store's
own thresholds. The two signs add and are cut to -1..+1; the class is `NEUTRAL + sign` (0 clearly worse, 1 not known or the same, 2 clearly better).
A stale file is no evidence (`outcomes_fresh_hours`, `route_verdicts_fresh_hours`), and without a file every class is the middle one.

The class is NOT a rating. It does two things and no more (owner, 2026-10-19). It orders routes of EQUAL rating, after the rating and before the
prompt-cache class (`ordering.head_order`, `ordering.banded`); and a route that is CLEARLY worse than the rest of its lane (class 0) sorts behind
its peers inside the TIE_WINDOW rating band the head group is cut from (`outcome_demote`; the head it would lose is held by `stability.hold_head`
only until the dwell is over). A better class never lifts a route over a higher rating, a rating outside the band always leads, and a route is never
admitted or refused by it; an unmeasured route keeps its fair chance (the middle class: neither ahead of a measured-good route nor behind a measured-poor
one). Policy `outcome_rank`: `off`, `shadow` (default: the table and the heads it would choose are printed, no lane moves) or `apply`.
Nothing here names a provider or a model.
Level 3: it may import levels 0-2 and no module of its own level.
"""

import math
import time

import gateway_store

from modelplan import limits as _limits
from modelplan import settings as _settings
from modelplan import state as _state


NEUTRAL = 1


def outcome_mode(pol):
    """`off`, `shadow` or `apply`: the policy's `outcome_rank`, else the default (`shadow`). A word it does not know is `off`, never a guess -
    and so is a YAML boolean: an unquoted `off` in providers.yaml reads as False, and `on` as True, neither of them a mode."""
    raw = (pol or {}).get("outcome_rank")
    if raw is None or raw == "":
        return _settings.OUTCOME_RANK_MODE
    word = str(raw).strip().lower() if isinstance(raw, str) else ""
    return word if word in _settings.OUTCOME_RANK_MODES else "off"


def outcome_wilson(successes, n, z=None):
    """`(lower, upper)` of the Wilson score interval of `successes` in `n` trials; `(0.0, 1.0)` for no trials."""
    if n <= 0:
        return 0.0, 1.0
    z = _settings.OUTCOME_Z if z is None else z
    p = max(0.0, min(1.0, successes / float(n)))
    centre = p + z * z / (2.0 * n)
    spread = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))
    denom = 1.0 + z * z / n
    return max(0.0, (centre - spread) / denom), min(1.0, (centre + spread) / denom)


def outcome_sign(successes, n, other_successes, other_n, min_n):
    """+1 when the route is clearly better than the rest, -1 when clearly worse, 0 when it cannot be told apart, None when there are too few
    trials (`min_n`) on either side to say anything."""
    if n < min_n or other_n < min_n:
        return None
    low, high = outcome_wilson(successes, n)
    rest = other_successes / float(other_n)
    return 1 if low >= rest else -1 if high < rest else 0


def _fresh(doc, hours, now):
    try:
        return now - float(doc.get("written")) <= float(hours) * 3600.0
    except (TypeError, ValueError, AttributeError):
        return False


def _setting(pol, name, default):
    try:
        value = float((pol or {}).get(name))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def outcome_build(pol, now=None):
    """What the two stores say, ready to read: `{"mode", "min_rooms", "lanes": {lane: {"rooms", "merged", "routes": {route: {"rooms", "merged",
    "left", "sign"}}}}, "starts": {lane: {"rooms", "merged", "routes": {route: {"rooms", "merged"}}}}, "verdicts": {"names": {route: model}, "models":
    {model: {"n", "ok", "rooms", "sign"}}}, "stale": [store, ...]}`. `starts` is `since.lane_starts` when the store carries it: each room counted for the
    route it STARTED on, deleted rooms included (`outcome_counts`). A store that is missing, unreadable or older than its window adds nothing (and a
    missing one is not stale). Mode `off` reads nothing."""
    now = time.time() if now is None else now
    mode = outcome_mode(pol)
    min_rooms = int(_setting(pol, "outcome_min_rooms", _settings.OUTCOME_MIN_ROOMS))
    out = {"mode": mode, "min_rooms": min_rooms, "lanes": {}, "starts": {}, "verdicts": {"names": {}, "models": {}}, "stale": []}
    if mode == "off":
        return out
    data = gateway_store.read_json(_settings.OUTCOMES_FILE, {})
    data = data if isinstance(data, dict) else {}
    if data and not _fresh(data, _setting(pol, "outcomes_fresh_hours", _settings.OUTCOMES_FRESH_HOURS), now):
        out["stale"].append("model-outcomes")
    elif data:
        for lane, routes in (((data.get("since") or {}).get("lane_routes")) or {}).items():
            cells = {}
            for route, row in (routes or {}).items():
                cell = cells.setdefault(_limits.stored_key(route), {"rooms": 0, "merged": 0, "left": 0})
                cell["rooms"] += int((row or {}).get("rooms") or 0)
                cell["merged"] += int((row or {}).get("merged_rooms") or 0)
                cell["left"] += int((row or {}).get("left_rooms") or 0)
            rooms, merged = sum(c["rooms"] for c in cells.values()), sum(c["merged"] for c in cells.values())
            for cell in cells.values():
                cell["sign"] = outcome_sign(cell["merged"], cell["rooms"], merged - cell["merged"], rooms - cell["rooms"], min_rooms)
            out["lanes"][str(lane)] = {"rooms": rooms, "merged": merged, "routes": cells}
        for lane, routes in (((data.get("since") or {}).get("lane_starts")) or {}).items():
            cells = {}
            for route, row in (routes or {}).items():
                cell = cells.setdefault(_limits.stored_key(route), {"rooms": 0, "merged": 0})
                cell["rooms"] += int((row or {}).get("rooms") or 0)
                cell["merged"] += int((row or {}).get("merged_rooms") or 0)
            out["starts"][str(lane)] = {"rooms": sum(c["rooms"] for c in cells.values()), "merged": sum(c["merged"] for c in cells.values()),
                                        "routes": cells}
    docs = gateway_store.read_json(_settings.ROUTE_VERDICTS_FILE, {})
    docs = docs if isinstance(docs, dict) else {}
    if docs and not _fresh(docs, _setting(pol, "route_verdicts_fresh_hours", _settings.VERDICTS_FRESH_HOURS), now):
        out["stale"].append("route-verdicts")
    elif docs:
        limits = docs.get("thresholds") or {}
        need_rounds, need_rooms = int(limits.get("min_rounds") or 10), int(limits.get("min_rooms") or 6)
        models = {}
        for model, entry in (docs.get("routes") or {}).items():
            cell = (entry or {}).get("all") or {}
            models[str(model)] = {"n": int(cell.get("n") or 0), "ok": int(cell.get("ok") or 0), "rooms": int(cell.get("rooms") or 0),
                                  "names": [_limits.canonical_route(n) for n in ((entry or {}).get("names") or [])]}
        total_n, total_ok = sum(m["n"] for m in models.values()), sum(m["ok"] for m in models.values())
        for model, m in models.items():
            m["sign"] = (outcome_sign(m["ok"], m["n"], total_ok - m["ok"], total_n - m["n"], need_rounds) if m["rooms"] >= need_rooms else None)
            for name in m.pop("names"):
                out["verdicts"]["names"][name] = model
        out["verdicts"]["models"] = models
    return out


def _lane_cell(rank, lane, item, section="lanes"):
    """`(cell, lane totals)`: the route's cell on `lane` - its cells under each of `limits.store_keys(item)` summed (a store moving to the store
    key keeps the legacy cell's rooms), with its sign worked out on the sum - and the lane's own record; `({}, {})` when the store says nothing."""
    found = ((rank.get(section) or {}).get(lane)) or {}
    cell = _limits.stored_sum(found.get("routes") or {}, item, ("rooms", "merged", "left")) or {}
    if cell:
        rooms, merged = int(found.get("rooms") or 0), int(found.get("merged") or 0)
        cell["sign"] = outcome_sign(cell["merged"], cell["rooms"], merged - cell["merged"], rooms - cell["rooms"],
                                    int(rank.get("min_rooms") or _settings.OUTCOME_MIN_ROOMS))
    return cell, found


def outcome_signs(item, lane):
    """`(merged sign, verdict sign)` of a route on `lane` from this run's `OUTCOME_RANK`; each None when the store says nothing about it."""
    rank = _state.OUTCOME_RANK
    merged = _lane_cell(rank, lane, item)[0].get("sign")
    verdicts = rank.get("verdicts") or {}
    verdict = ((verdicts.get("models") or {}).get(_limits.stored(verdicts.get("names") or {}, item)) or {}).get("sign")
    return merged, verdict


def outcome_class(item, lane):
    """0 (clearly worse than the rest of the lane), 1 (not known, or the same: the middle class) or 2 (clearly better), by what the route's rooms
    achieved. Always 1 with the policy at `off` or without a store."""
    if (_state.OUTCOME_RANK or {}).get("mode") not in ("shadow", "apply"):
        return NEUTRAL
    return NEUTRAL + max(-1, min(1, sum(s for s in outcome_signs(item, lane) if s is not None)))


def outcome_applied(item, lane):
    """The class the ORDER uses: `outcome_class` with the policy at `apply`, else the middle class for every route (shadow reorders nothing)."""
    return outcome_class(item, lane) if (_state.OUTCOME_RANK or {}).get("mode") == "apply" else NEUTRAL


def outcome_tie(item, lane, use=None):
    """The outcome class as a sort key (the better class sorts first): the class the policy applies, or with `use` True/False the class on/off."""
    if use is None:
        return -outcome_applied(item, lane)
    return -outcome_class(item, lane) if use else -NEUTRAL


def outcome_demote(item, lane, use=None):
    """1 when the route's rooms are CLEARLY worse than the rest of its lane (class 0) and the class counts, else 0: the only move the class makes
    across unequal ratings, and only down, inside the rating band the head group is cut from (`ordering.head_order`). A better class never lifts a
    route. `use` as in `outcome_tie`."""
    if use is False:
        return 0
    return int((outcome_class(item, lane) if use else outcome_applied(item, lane)) == 0)


def outcome_share(item, lane):
    """The share of the route's rooms on `lane` that merged, from this run's `OUTCOME_RANK`, when it has at least `min_rooms` of them (the bar its
    class is judged by); None with fewer, with no store, or with the policy at `off`. The weight a room-start mode `outcome` reads (`chain._book`)."""
    rank = _state.OUTCOME_RANK or {}
    cell = _lane_cell(rank, lane, item)[0]
    if not cell or int(cell.get("rooms") or 0) < int(rank.get("min_rooms") or _settings.OUTCOME_MIN_ROOMS):
        return None
    return float(cell.get("merged") or 0) / float(cell["rooms"])


def outcome_counts(item, lane):
    """`(rooms, merged, lane rooms, lane merged)` of the route on `lane` from this run's `OUTCOME_RANK`, the evidence of its Thompson posterior
    (`room_start.posterior`): the rooms the lane STARTED on the route (`starts`, deleted rooms included) when the store carries that lane, else the rooms
    the route served most of (`lanes`; measured 2026-11-05, 14 days: that reading leaves out the deleted rooms - 44 % of code's rooms and 47 % of
    strong's, 14 of those 209 merged - and credits a room that fell back to the link it fell to). Zeros with no store or the policy at `off`."""
    rank = _state.OUTCOME_RANK or {}
    cell, found = _lane_cell(rank, lane, item, "starts" if (rank.get("starts") or {}).get(lane) else "lanes")
    return (int(cell.get("rooms") or 0), int(cell.get("merged") or 0), int(found.get("rooms") or 0), int(found.get("merged") or 0))


def outcome_words(item, lane):
    """What the route's rooms say, in words, for the report: `7/9 merged`, `collecting (3/8)`, the first-round verdicts, or `no rooms on record`."""
    rank = _state.OUTCOME_RANK
    parts = []
    cell = _lane_cell(rank, lane, item)[0]
    if cell:
        parts.append("%d/%d rooms merged%s" % (cell["merged"], cell["rooms"], "" if cell["sign"] is not None else
                                               " (collecting %d/%d)" % (cell["rooms"], rank.get("min_rooms") or _settings.OUTCOME_MIN_ROOMS)))
    verdicts = rank.get("verdicts") or {}
    model = _limits.stored(verdicts.get("names") or {}, item)
    if model:
        m = verdicts["models"][model]
        parts.append("%d/%d first rounds ok%s" % (m["ok"], m["n"], "" if m["sign"] is not None else " (collecting)"))
    return ", ".join(parts) or "no rooms on record"


def outcome_table(rank, limit=6):
    """The report lines of one run: per lane, the routes with the most rooms - rooms, merged, rotated off, the lane's rate without the route
    and the class it gets - and the first-round verdict of each model. Empty without a store."""
    lines = []
    for lane, row in sorted((rank.get("lanes") or {}).items()):
        if not row["rooms"]:
            continue
        for route, cell in sorted(row["routes"].items(), key=lambda kv: (-kv[1]["rooms"], kv[0]))[:limit]:
            if not cell["rooms"]:
                continue
            others = row["rooms"] - cell["rooms"]
            rest = "%.0f%% of %d" % (100.0 * (row["merged"] - cell["merged"]) / others, others) if others else "-"
            lines.append("   %-10s %-52s rooms %3d merged %3d left %2d | rest of the lane %-10s | %s" % (
                lane, route[:52], cell["rooms"], cell["merged"], cell["left"], rest,
                {1: "clearly better", 0: "same as the rest", -1: "clearly worse"}.get(cell["sign"], "collecting (%d/%d)" % (cell["rooms"], rank["min_rooms"]))))
    models = (rank.get("verdicts") or {}).get("models") or {}
    for model, m in sorted(models.items(), key=lambda kv: (-kv[1]["n"], kv[0]))[:limit]:
        lines.append("   first rounds %-40s ok %3d of %3d in %2d rooms | %s" % (
            model[:40], m["ok"], m["n"], m["rooms"],
            {1: "clearly better", 0: "same as the rest", -1: "clearly worse"}.get(m["sign"], "collecting")))
    return lines


__all__ = ['NEUTRAL', 'outcome_applied', 'outcome_build', 'outcome_class', 'outcome_counts', 'outcome_demote', 'outcome_mode', 'outcome_share', 'outcome_sign', 'outcome_signs', 'outcome_table', 'outcome_tie',
           'outcome_wilson', 'outcome_words']
