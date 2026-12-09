"""`modelplan.ordering` - the order of a lane before it is built into a chain: who heads it (`head_order`, `smart_first`; `quality_order` is in `lane_order`), the bounds a head must clear, the penalties,
one head per provider (`heads.one_head_per_provider`), the live position a member keeps between runs (`previous_position`, `_read_live_lanes`, `stable_key`). Level 6: it may import levels 0-5 and no module of its own level.
"""

import gateway_store
import lane_roles
import plan_gate
import provider_map
from gateway_store import lane_chain

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import outcome_rank as _outcome_rank
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def fast_second(name, picked, pol):
    """Give the `-fb1` slot (and so the head group's standby) to a route inside the head bound, when the
    one there is over it and a later link is at least as fit (fit, same or lower lead_penalty, another
    provider than the head, at or above the lane's floor, and timed by real traffic: a route nobody timed is not "inside the bound" -
    measured 2026-10-31, an untimed route rated under `interactive`'s floor took its standby from one 12% over the bound).
    Returns the chain; only the order changes."""
    if not _scoring.is_loop(name, pol) or len(picked) < 3 or not tail_of(picked[1], name, pol):
        return picked
    bar = lead_penalty(picked[1], name, pol)
    bar_tail = tail_of(picked[1], name, pol)
    head_provider = str(picked[0].get("provider") or "")
    tier = _lane_rules.lane_tier(name, pol)
    for row in picked[2:]:
        if (_eligibility.unfit_reason(row, pol)[0] or tail_of(row, name, pol) >= bar_tail or provider_map.is_local(row.get("provider"))
                or str(row.get("provider") or "") == head_provider or lead_penalty(row, name, pol) > bar
                or _evidence.timed(row) is None or _scoring.quality_class(row, name, tier) != 0):
            continue
        print("   %s: %s takes -fb1 and the standby - %s is over the %.0f s head bound (%s against %s)"
              % (name, str(row.get("id"))[:40], str(picked[1].get("id"))[:40], lane_head_bound(name, pol),
                 _evidence.latency_text(picked[1]), _evidence.latency_text(row)))
        return [picked[0], row] + [m for m in picked[1:] if m is not row]
    print("   %s: -fb1 %s is over the %.0f s head bound (%s) and no later link is as fit - left alone"
          % (name, str(picked[1].get("id"))[:40], lane_head_bound(name, pol), _evidence.latency_text(picked[1])))
    return picked


def relax_first(name, pol):
    own = str(_lane_rules.lane_tier(name, pol).get("relax_first") or "").strip()
    return own if own in ("speed", "quality") else _scoring.role(name, pol)["relax_first"]


def lane_head_bound(name, pol):
    """Seconds a route's real p95 may be and still LEAD lane `name`: the tier's `head_p95_seconds` (policy data), else the role's `head_p95_max`
    (`lane_roles`: `ROOM_PATIENCE` for a lane of few calls that must be right, 0 for no bound), else, on a lane a person's client waits on (role
    `patience`, `lane_roles.hurries`), its head's timeout (a head whose p95 is over the cut would be cut on more than one call in twenty), else the
    head bound (`head_p95_seconds`, 60) of a room working lane. The cost of a head that hangs is not this number: that is the row's timeout, which
    the chain budget bounds (`latency_plan`)."""
    try:
        own = float(_lane_rules.lane_tier(name, pol).get("head_p95_seconds"))
        if own > 0:
            return own
    except (TypeError, ValueError):
        pass
    spec = _scoring.role(name, pol)
    longer = spec["head_p95_max"]
    if longer is None and lane_roles.hurries(spec):
        return float(lane_roles.head_timeout(spec))
    return _evidence.head_p95_limit(pol) if longer is None else float(longer) or float("inf")


# ---- a lane ranked by latency above its floor (role `rank: [latency, floor]`) ----------------------------------------------------------------
# Owner, 2026-10-25: for a person's client latency is a first-class criterion, the one exception to "a secondary signal never outranks the rating".
# The rule, stated once: among the routes at or above the lane's rating floor (quality class 0) that may lead, the shortest expected wait leads and
# orders the chain; a route under the floor is never placed ahead of one at or above it for its speed (the classes stay in order), and the floor is
# the lane's own (`floor_q`, derived from the pool like every floor).
# Two waits that differ by less than LATENCY_TIE_SHARE of the faster (or LATENCY_TIE_SECONDS) are the same speed: between them a route that states
# image input goes first where the role prefers it (`prefer_vision`), then the higher rating - so a noisy tenth of a second never reorders a lane.
LATENCY_TIE_SHARE = 0.2
LATENCY_TIE_SECONDS = 2.0


def latency_ranked(name, pol=None):
    """True for a lane whose role ranks by the measured wait above its floor (`rank: [latency, floor]`)."""
    return tuple(_scoring.role(name, pol)["rank"])[:1] == ("latency",)


def expected_wait(item, name, pol):
    """The seconds a person waits on this route as the lane's head, or None when its latency is not known (fewer than `LATENCY_MIN_CALLS`
    answers): `(1 - f) x p90 + f x T`, the route's p90 when it answers (`model-reliability`'s `_latency`, the answering link's own seconds; its p95
    where an older file has no p90) and the lane's head timeout T when it fails (a failure is cut there and handed on), weighted by its failure
    share f (`evidence.reliability_of`: the route's recent days, its provider's where its own record is thin; nothing known counts as none)."""
    row = _evidence.timed(item)
    if row is None:
        return None
    p90 = row.get("p90") if row.get("p90") is not None else row.get("p95")
    answered = _evidence.reliability_of(item)
    fail = min(1.0, max(0.0, 1.0 - float(answered))) if answered is not None else 0.0
    cut = lane_head_bound(name, pol)
    cut = cut if cut != float("inf") else _settings.LINK_TIMEOUT_SECONDS
    return round((1.0 - fail) * float(p90 or 0) + fail * cut, 2)


def states_vision(item):
    """2 when the route's catalogue row states image input, 0 when it states its inputs without one, 1 when it states none (unknown is between)."""
    found = item.get("input_modalities")
    if not isinstance(found, (list, tuple)):
        return 1
    return 2 if "image" in {str(x).lower() for x in found} else 0


def wait_order(name, rows, pol):
    """`rows` in the lane's latency order: the measured ones first - repeatedly the shortest `expected_wait` left and every row within the tie of it,
    those by `states_vision` (where the role prefers it), then the rating, then the wait - then the unmeasured ones by rating. Every row is returned once."""
    tier = _lane_rules.lane_tier(name, pol)
    vision = bool(_scoring.role(name, pol)["prefer_vision"])
    waits = [(r, expected_wait(r, name, pol)) for r in rows]
    left = [(r, w) for r, w in waits if w is not None]
    out = []
    while left:
        best = min(w for _r, w in left)
        band = [(r, w) for r, w in left if w <= best + max(LATENCY_TIE_SECONDS, LATENCY_TIE_SHARE * best)]
        pick = min(band, key=lambda pair: (-(states_vision(pair[0]) if vision else 0), -(_scoring.published_rating(pair[0], name, tier) or 0.0), pair[1]))
        out.append(pick[0])
        left = [(r, w) for r, w in left if r is not pick[0]]
    unknown = [r for r, w in waits if w is None]
    return out + sorted(unknown, key=lambda r: -(_scoring.published_rating(r, name, tier) or 0.0))


def same_speed(a, b):
    """True when two expected waits count as the same speed (`wait_order`'s tie), both known."""
    if a is None or b is None:
        return False
    low = min(a, b)
    return abs(a - b) <= max(LATENCY_TIE_SECONDS, LATENCY_TIE_SHARE * low)


def tail_of(item, name, pol):
    """How slow the route is as a head of lane `name`: 0 inside the lane's bound (or not known - too few calls is not evidence of slowness),
    1 over it (`over_lane_bound`, every leg) but with its p95 inside the link timeout, 2 with its p95 beyond the link timeout as well.
    The `slow` flag `model-plan --adapt` writes (latency_plan.py: a p90 over twice the row's own 24 h median) is not counted: it is relative to the row's own past,
    not to the lane's bound, and a replan on every flip swapped the same heads back and forth (221 in 7 days, 2026-11-03)."""
    if not over_lane_bound(item, name, pol):
        return 0
    p95 = read_p95(item, name, pol)
    return 2 if p95 is not None and p95 > max(_settings.LINK_TIMEOUT_SECONDS, lane_head_bound(name, pol)) else 1


def read_p95(item, name, pol):
    """The one reading of this route's speed as a head of lane `name`, in seconds, or None when too few calls make it known
    (`evidence.timed`): the step p95 inside the time-box the lane cuts it at (`boxed_in`: only a room loop lane writes a box), else its real p95."""
    row = _evidence.timed(item)
    if row is None:
        return None
    box = boxed_in(item, name, pol)
    return float(box["p95"]) if box else float(row.get("p95") or 0)


def boxed_in(item, name, pol):
    """The time-box (`evidence.timebox`) that lets this route lead room lane `name`, or None. The route's tail is over the lane's bound (or the chain
    has cut it at its box already) and a cut at `seconds` bounds it: `as_entry` gives the lane's head row that timeout and `over_lane_bound` reads the
    step p95 inside the box instead of the raw tail. A lane that is not a room loop has no box."""
    if pol is None or not _scoring.is_loop(name, pol):
        return None
    return _evidence.timebox(item, pol, bound=lane_head_bound(name, pol), lane=name)


def over_lane_bound(item, name, pol, now=None):
    """True when the route is too slow to lead lane `name` (`bound_leg` says which leg). A slow route that answers still sits in the chain;
    it only does not lead a lane whose bound it cannot meet."""
    return bool(bound_leg(item, name, pol, now))


def bound_leg(item, name, pol, now=None):
    """Why the route is too slow to lead lane `name`, or "": the one answer every rule that asks it reads (`head_blocked`, `tail_of`, `floor_reason`,
    `lead_reasons`, `within_bound` ...).
      "p95"  - its p95 as this lane reads it (`read_p95`: the step p95 inside the lane's time-box) is over the lane's bound, beyond the band
               `evidence.bound_tolerance` grants a route with `TIMEBOX_MIN_CALLS` timed calls (inside it the route counts as inside the bound);
      "p50"  - on a lane with a longer bound than a room's, a typical call over half of it or over the link timeout that cuts it: a model that
               is always slow, not only slower than itself;
      "late" - `model-refusals` found it mostly late and the bound is no longer than the link timeout. Whatever its count of answers: a route that
               mostly times out has few successful calls, and too few to know its p95 must not hide it."""
    bound = lane_head_bound(name, pol)
    p95 = read_p95(item, name, pol)
    band = _evidence.bound_tolerance(pol) if p95 is not None and int(_evidence.timed(item).get("n") or 0) >= _settings.TIMEBOX_MIN_CALLS else 0.0
    if p95 is not None and p95 > bound * (1.0 + band):
        return "p95"
    if p95 is not None and bound > _evidence.head_p95_limit(pol) and float(_evidence.timed(item).get("p50") or 0) > min(bound / 2, _settings.LINK_TIMEOUT_SECONDS):
        return "p50"
    late = _evidence.late_routes(now)
    return "late" if (late.get(_route(item)) or late.get(str(item.get("id") or ""))) and bound <= _settings.LINK_TIMEOUT_SECONDS else ""


def head_blocked(item, name, pol, evidence=True):
    """A route that cannot lead whatever it is rated: fails at our size, local, paid on a lane where paid only falls back, or named unfit for agent work by the
    policy. A failing mark is not read here: it is load-dependent, so it is a hold at call time (`quota_gate`), not a fact of the order.
    On a room lane also: a day's allowance a room spends in minutes, and no fresh evidence that it answers (`answer_evidence`). The evidence leg is for who may
    START leading (`head_failed` passes `evidence=False`, so a live head is not dropped for a quiet window)."""
    loop = _scoring.is_loop(name, pol)
    return bool(_evidence.big_unusable(item) or provider_map.is_local(item.get("provider"))
                or (loop and item.get("_below_room_floor"))    # a day's allowance a room spends in minutes
                or (loop and evidence and _evidence.answer_evidence(item, pol) == "")
                or (loop and evidence and over_lane_bound(item, name, pol))
                or (_scoring.paid_tail(name, pol or {}) and _quota.row_paid(item, pol or {}))
                or _eligibility.unfit_reason(item, pol or {})[0])


def head_order(name, rows, pol, use_outcomes=None):
    """Who may lead `name`, best first: the best quality class present, then only the rows within TIE_WINDOW
    points of the best rating in it, then evidence (`lead_penalty`), not-busy, the real latency tail, then a route whose rooms are CLEARLY worse than the
    rest of its lane behind its band peers (`outcome_rank`, policy `apply`; a better class never lifts a route over a higher rating). A role that ranks
    `[speed, quality]` (`code`, owner 2026-10-11) then takes the fastest measured p95 (an unmeasured route after every measured one);
    then the rating, between EQUAL ratings the route whose rooms achieved more (`outcome_rank`, policy `outcome_rank: apply`) and then the one that keeps
    a room's prefix warm (`evidence.cache_held_class`; neither ahead of a higher rating), the planner's own order last. `use_outcomes`: True or False
    says whether the outcome class counts whatever the policy says (the shadow report asks both ways); None follows the policy.
    A role that ranks `[latency, floor]` (`interactive`, owner 2026-10-25): at or above the floor the band is not the rating's but the wait's - the
    routes of the least constraint as fast as the fastest of them, in `wait_order`; under the floor the rating rule below stands."""
    tier = _lane_rules.lane_tier(name, pol)
    speed_first = tuple(_scoring.role(name, pol)["rank"])[:1] == ("speed",)
    usable = [(i, r) for i, r in enumerate(rows) if not head_blocked(r, name, pol)]
    if not usable:
        return []
    classes = {i: _scoring.quality_class(r, name, tier) for i, r in usable}
    top = min(classes.values())
    pool = [(i, r) for i, r in usable if classes[i] == top]
    if top == 0 and latency_ranked(name, pol):
        # Latency first above the floor (role `rank: [latency, floor]`): every route at or above it competes, not only those near the best rating; the head
        # group is the routes of the best constraint that are as fast as the fastest of them (`same_speed`), so no other rule (one head per provider) buys a slower head.
        def gate(pair):
            return (lead_penalty(pair[1], name, pol), 1 if pair[1].get("_busy") else 0, tail_of(pair[1], name, pol), _outcome_rank.outcome_demote(pair[1], name, use_outcomes))
        least = min(gate(pair) for pair in pool)
        pool = [pair for pair in pool if gate(pair) == least]
        ordered = wait_order(name, [r for _i, r in pool], pol)
        known = [w for w in (expected_wait(r, name, pol) for r in ordered) if w is not None]
        if known:
            ordered = [r for r in ordered if same_speed(expected_wait(r, name, pol), min(known))]
        return ordered
    if top < 2:
        best = max(_scoring.published_rating(r, name, tier) for _i, r in pool)
        pool = [(i, r) for i, r in pool if _scoring.published_rating(r, name, tier) >= best - _settings.TIE_WINDOW]

    def key(pair):
        i, r = pair
        return (lead_penalty(r, name, pol), 1 if r.get("_busy") else 0, tail_of(r, name, pol), _outcome_rank.outcome_demote(r, name, use_outcomes),
                p95_rank(r, name, pol) if speed_first else (0, 0.0), -(_scoring.published_rating(r, name, tier) or 0.0), _outcome_rank.outcome_tie(r, name, use_outcomes),
                -_evidence.cache_held_class(r), i)
    return [r for _i, r in sorted(pool, key=key)]


def p95_rank(item, name, pol):
    """`(0, p95)` for a route whose tail is measured (`read_p95` on lane `name`), `(1, 0)` for one that is not: the fastest known first, the unknown after."""
    p95 = read_p95(item, name, pol)
    return (0, p95) if p95 is not None else (1, 0.0)


def banded(rows, rate, tie=None):
    """`rows` (already in the planner's order) with a higher rating never behind a lower one more than TIE_WINDOW points under it:
    inside the window the planner's own order stands; only rows of EQUAL rating go by `tie(row)` (smallest first): by default the route that
    keeps a room's prefix warm (`evidence.cache_held_class`), in `quality_order` the route whose rooms achieved more and then that one."""
    tie = tie or (lambda r: (-_evidence.cache_held_class(r),))
    out, left = [], list(rows)
    while left:
        best = max((rate(r) for r in left if rate(r) is not None), default=None)
        if best is None:
            out.extend(left)
            break
        first = next(r for r in left if rate(r) is not None and rate(r) >= best - _settings.TIE_WINDOW)     # the planner's own order
        pick = min((r for r in left if rate(r) == rate(first)), key=tie)   # equal ratings only
        out.append(pick)
        left = [r for r in left if r is not pick]
    return out


def below_floor_head(name, tier, picked):
    """`(floor, "rated 11.2" | "unrated")` when the head of an agent lane is rated under the lane's `min_quality` (or not rated at all), else
    None. The planner lets such a model lead only when nothing that clears the floor can (`chain_for`, `head_order`); the caller says so."""
    floor = float((tier or {}).get("min_quality") or 0)
    if not _scoring.is_loop(name) or not picked or not floor or provider_map.is_local(picked[0].get("provider")) or picked[0].get("_favour"):
        return None                                  # a favoured head is the owner's word, said in its own line (`favour.place`)
    value = _scoring.published_rating(picked[0], name, tier)
    if value is not None and value >= floor:
        return None
    return "%g" % floor, ("rated %.1f" % value) if value is not None else "unrated"


def slow_over_weak(name, tier, picked, rows, pol):
    """When the head is below the lane's quality floor, the strongest candidate that clears the floor and is held back ONLY by the lane's
    latency bound leads instead: speed is relaxed before quality. Owner, 2026-10-07: a slow strong model (z-ai/glm-5.3-flash, 74% answered,
    p95 over 60 s) beats a fast weak one (rated 11.2) on `code`, `reasoning` and `review`. The candidate must still pass every other head
    condition `floor_reason` names (a room's daily volume, fit for agent work, usable at our size, an answer seen lately);
    nothing here knows a provider or a model."""
    if not below_floor_head(name, tier, picked):
        return picked
    best = None
    for row in rows:
        if (provider_map.is_local(row.get("provider")) or _scoring.quality_class(row, name, tier) != 0
                or row.get("_below_room_floor") or _eligibility.unfit_reason(row, pol)[0] or _evidence.big_unusable(row)
                or not over_lane_bound(row, name, pol) or _evidence.answer_evidence(row, pol) == ""):
            continue
        rating = _scoring.published_rating(row, name, tier) or 0
        if best is None or rating > (_scoring.published_rating(best, name, tier) or 0):
            best = row
    if best is None:
        return picked
    print("   %s: no head clears the quality floor within the %g s bound - %s leads (rated %.1f, slower than the bound) "
          "ahead of %s: speed is relaxed before quality"
          % (name, lane_head_bound(name, pol), str(best.get("id"))[:40], _scoring.published_rating(best, name, tier) or 0,
             str(picked[0].get("id"))[:40]))
    key = (best.get("provider"), best.get("id"))
    return [best] + [m for m in picked if (m.get("provider"), m.get("id")) != key]


def floor_reason(name, tier, rows, pol, bar=None):
    """Why no model that clears the lane's floor leads it, in words: what each such candidate in `rows` fails, grouped, and the shared
    provider that had no headroom when that was the cause. `bar`: only the candidates rated at or over it (the lane's floor still applies)."""
    reasons = {}
    for row in rows:
        if provider_map.is_local(row.get("provider")) or _scoring.quality_class(row, name, tier) != 0 or (bar and (_scoring.published_rating(row, name, tier) or 0.0) < bar):
            continue
        if row.get("_below_room_floor"):
            why = "%s requests/day cannot carry a room lane (needs %d)" % (row.get("capacity") or 0, _lane_rules.head_bar(name, _lane_rules.lane_need(name, tier, pol)[0], pol, row))
        elif _eligibility.unfit_reason(row, pol)[0]:
            why = "named unfit for agent work"
        elif _evidence.big_unusable(row):
            why = "fails at our request size"
        elif over_lane_bound(row, name, pol):
            why = "answers, but slower than this lane's %g s bound" % lane_head_bound(name, pol)
        elif _evidence.answer_evidence(row, pol) == "":
            why = "no answer seen in the last %g h (probe or traffic)" % _evidence.head_evidence_hours(pol)
        else:
            why = "free to lead"
        reasons.setdefault((str(row.get("provider") or ""), why), []).append(str(row.get("id") or "").split("/")[-1])
    parts = ["%s %s: %s" % (prov, "%d model(s)" % len(ids) if len(ids) > 3 else ", ".join(ids), why)
             for (prov, why), ids in sorted(reasons.items())]
    shared = _state.NO_HEADROOM.get(name)
    if shared:
        parts.append("the candidates that clear it share provider %s, which has no headroom (%s)" % shared)
    return "; ".join(parts) if parts else "no candidate in the chain is rated at or above it"


def single_shot_order(name, picked, pol):
    """Quality within latency for a lane of ONE completion per call (role `few_calls`): the links whose measured tail is inside the head
    bound come first, in the order the planner gave them (its quality order); a link whose real p95 is over the bound goes behind them -
    still in the chain, a fallback. The same measurement and bound the agent lanes' head rule reads (`tail_of`, `head_p95_seconds`), so
    nothing here knows a provider or a model: a slow one is whatever the spend log says is slow. Measured 2026-10-06: the strongest-rated
    model led `lead` and `review-static` with a p50 of 98-178 s and 41 failures, mostly 408, while four models rated 67-73 answered in
    seconds. The local floor and what sits behind it stay where `chain_for` put them."""
    if not _scoring.role(name, pol)["few_calls"] or len(picked) < 2:
        return picked
    cut = next((i for i, m in enumerate(picked) if provider_map.is_local(m.get("provider"))), len(picked))
    movable, rest = picked[:cut], picked[cut:]
    ordered = sorted(movable, key=lambda m: tail_of(m, name, pol))
    if any(a is not b for a, b in zip(ordered, movable)):
        print("   %s: %s leads - %s answers slower than the %.0f s head bound (%s)" % (
            name, str(ordered[0].get("id"))[:40], str(movable[0].get("id"))[:40], lane_head_bound(name, pol), _evidence.latency_text(movable[0]))
            if ordered[0] is not movable[0] else
            "   %s: the links over the %.0f s head bound go behind the ones inside it" % (name, lane_head_bound(name, pol)))
        ordered = spread_providers(name, ordered)
    return ordered + rest


def busy_fallback(name, picked, full, pol):
    """A head that answered 429 in the probe stays the head, but the link behind it is another provider's
    and not busy itself, so a refusal at the head costs one hop, not the lane."""
    if not picked or not picked[0].get("_busy"):
        return picked
    head = picked[0]
    if (len(picked) > 1 and picked[1].get("provider") != head.get("provider")
            and not picked[1].get("_busy") and not provider_map.is_local(picked[1].get("provider"))):
        return picked
    pool = list(picked[1:]) + [r for r in (full or []) if not any(r is p for p in picked)]
    alt = next((r for r in pool if r.get("provider") != head.get("provider")
                and not provider_map.is_local(r.get("provider")) and not r.get("_busy") and not head_blocked(r, name, pol)), None)
    if alt is None:
        print("   %s: %s is busy now and no other provider's link is free to stand behind it"
              % (name, str(head.get("id"))[:40]))
        return picked
    print("   %s: %s is busy now (%s) - %s on %s stands behind it"
          % (name, str(head.get("id"))[:40], head.get("_busy"), str(alt.get("id"))[:40], alt.get("provider")))
    return [head, alt] + [m for m in picked[1:] if m is not alt]


def volume_reserve(name, tier, models, pol, picked):
    """A free route with volume and proven tool calls, to stand in front of the local floor.

    Not a quality judgement: the reserve does not clear the tier's floor and never becomes primary. It exists because the
    alternative at that depth is the local 8B, and «free, big, calls tools, never runs out» beats it on every axis that
    matters once the day's quotas are gone.
    """
    rules = pol.get("volume_reserve") or {}
    if not _scoring.role(name, pol)["volume_reserve"]:
        return None
    need = rules.get("min_capacity") or 5000
    free_providers = set(pol.get("free_providers") or ())
    already = {(m.get("provider"), m.get("id")) for m in picked}
    best = None
    for m in models:
        if (m.get("provider"), m.get("id")) in already:
            continue
        if not _quota.free_account(m.get("provider"), free_providers) or provider_map.is_local(m.get("provider")):
            continue
        if (m.get("capacity") or 0) < need:
            continue
        if _eligibility.denied(m, name, pol):
            continue
        if _eligibility.eligible(m, tier, pol, name):
            continue                       # already past the threshold — an ordinary candidate, not a reserve
        # Same floor as `eligible()`, or this path readmits exactly what that one just rejected:
        # a reserve is chosen from the models that did NOT pass the threshold.
        if (m.get("context") or 0) < _limits.request_tokens_for(tier, pol):
            continue
        big = _evidence.big_for(m)
        if not (big.get("big_ok") and big.get("big_correct") == big.get("big_ok")
                and big.get("tools_ok") is True):
            continue
        # Not chosen by the tier's weights: there speed and reliability lifted gpt-oss-20b above the 120b,
        # while the index gives the 120b more on every axis (overall 49 against 42, coding 57 against 29). A reserve
        # answers "what will work when the quotas are gone", so we take the stronger model, not the quicker one.
        index, _cat = _scoring.rating_of(m, name, tier)
        strength = index if index is not None else (m.get("quality") or 0)
        m["_reserve_strength"] = strength
        if best is None or strength > (best.get("_reserve_strength") or 0):
            best = m
    if best is not None:
        best["_reserve"] = True
    return best


def previous_position(name, item):
    """Where this route stands in the live chain of lane `name` (0 = head), or 99 when it is not there.

    The tie-break that makes a re-plan with nothing new write the same file: two candidates the planner
    cannot tell apart keep the order the gateway already runs, instead of the order of the catalogue or
    of a set.
    """
    _read_live_lanes()
    table = _state._PREVIOUS["map"].get(name, {})
    return next((table[key] for key in _limits.store_keys(item) + [_route(item)] if key in table), 99)


def _read_live_lanes():
    """Fill `_PREVIOUS` once per run from the live config: "map" {lane: {key: position}} and "live" {lane: [(key,
    since)]}, the key `provider_map.store_key` (one deployment; the route only where no provider is proven), the chain head first, `since` the row's `model_info.since` (plan_gate), and "head_since" {lane: when its head took the head}
    (`gateway_store.stamp_heads`). A test may set "map" alone."""
    if "map" in _state._PREVIOUS:
        return
    table, members, owners, took = {}, {}, {}, {}
    try:
        live = _stores.load_yaml(gateway_store.CONFIG) or {}
    except Exception:                                         # noqa: BLE001 - no config, no history
        live = {}
    lanes = sorted({plan_gate.lane_of(e.get("model_name")) for e in (live.get("model_list") or [])})
    for lane in lanes:
        chain, _mirrors = lane_chain(live, lane)
        # A deployment the owner favoured (`model_info.favour`) led by the owner's word, not by a judgement of the planner: it is no incumbent,
        # so a head tenure or a dwell never keeps it in front after the favour has ended, and the head behind it is read as it stood.
        chain = [entry for entry in chain if not (entry.get("model_info") or {}).get("favour")]
        for index, entry in enumerate(chain):
            route = provider_map.store_key(entry.get("litellm_params") or {}) or str((entry.get("litellm_params") or {}).get("model") or "")
            if index == 0:
                took[lane] = (entry.get("model_info") or {}).get("head_since")
            if route not in table.setdefault(lane, {}):
                table[lane][route] = index
                members.setdefault(lane, []).append((route, (entry.get("model_info") or {}).get("since")))
                owners.setdefault(lane, {})[route] = frozenset(provider_map.names_of_params(entry.get("litellm_params") or {}))
    _state._PREVIOUS["map"], _state._PREVIOUS["live"], _state._PREVIOUS["owners"] = table, members, owners
    _state._PREVIOUS["head_since"] = took


def live_owners(name):
    """`{route: names}` of lane `name`'s live chain: every name the provider of each live deployment goes by, read from its `litellm_params` by the
    resolver the writer's guards use (`provider_map.names_of_params`, one identity layer). A route string alone names no provider: twenty providers
    share `openai/`, and two of them serve `Qwen/...` ids under the same string. Empty when nothing is known (a test that set positions only)."""
    _read_live_lanes()
    return _state._PREVIOUS.get("owners", {}).get(name, {})


def same_provider(item, names):
    """True when catalogue row `item` is of the provider a live deployment's `names` (`live_owners`) say - or when nothing says (no names)."""
    if not names:
        return True
    return bool(provider_map.account_names(str(item.get("provider") or "")) & set(names))


def live_members(name):
    """`[(route, since)]` of lane `name`'s live chain, head first."""
    _read_live_lanes()
    if "live" not in _state._PREVIOUS:                               # a test set the positions only: nothing is known of `since`
        return [(route, None) for route, _pos in sorted(_state._PREVIOUS["map"].get(name, {}).items(), key=lambda kv: kv[1])]
    return _state._PREVIOUS["live"].get(name, [])


def member_rows(name, rows):
    """`{route: row}`: the catalogue row each live member of lane `name` is, for `plan_gate.hold_members` (`stability.hold_members`,
    `marked.hold_marked`). A row stands for a live member only when it is of the provider that deployment spends (`same_provider` over
    `live_owners`): two providers share `openai/` and serve the same id, so the route string alone matched a live link of one to the row of the
    other. Measured 2026-10-26 on one gateway: a live `review` link of a free provider was matched to a last-chance provider's row with the same
    route, held in its place, and the writer's last-chance guard refused every write after it. The first row wins (an unspent row is listed before
    a spent one)."""
    owners, key = live_owners(name), key_of(name)
    out = {}
    for row in rows or ():
        route = key(row)
        if route not in out and same_provider(row, owners.get(route)):
            out[route] = row
    return out


def key_of(name):
    """`row -> key` as lane `name`'s live chain files it: the row's store key (`limits.row_key`), or its route where the live record holds the
    route alone (a record set by route). What `plan_gate.hold_members` compares a proposal with the live chain by."""
    live = {member for member, _since in live_members(name)}
    return lambda row: next((key for key in _limits.store_keys(row) + [_route(row)] if key in live), _limits.row_key(row))


def live_since(name, item):
    """When this route entered lane `name` (`model_info.since`), or None (not in the lane, or before the record)."""
    route = key_of(name)(item)
    return next((since for member, since in live_members(name) if member == route), None)


def head_since(name):
    """When the live head of lane `name` took the head (`model_info.head_since`, `gateway_store.stamp_heads`), or None (no live head,
    or it led before the record)."""
    _read_live_lanes()
    return (_state._PREVIOUS.get("head_since") or {}).get(name)


def stable_key(item, name=""):
    """Sort key: score in 0.01 buckets, then the live position, then provider and id - never input order."""
    return (-int(round(float(item.get("_score") or 0) * 100)), previous_position(name, item),
            str(item.get("provider") or ""), str(item.get("id") or ""))


def lead_penalty(item, name, pol):
    """How constrained this model is as the head of lane `name`: 0 is a head that passes every condition.

    `chain_penalty` plus what sends a link to the tail: unmeasured at our size, broken at it, paid on a
    lane where paid may only fall back, local. `one_head_per_provider` compares two of these; it never
    trades a head for a more constrained one to buy provider diversity.
    """
    pol = pol or {}
    needs = _scoring.needs_tools(name, pol)
    score = chain_penalty(item, needs)
    if item.get("_unproven"):
        score += 8
    if _evidence.big_unusable(item):
        score += 16
    if _scoring.paid_tail(name, pol) and _quota.row_paid(item, pol):
        score += 16
    if provider_map.is_local(item.get("provider")):
        score += 32
    return score


def lane_booking_share(pol):
    """The share of a head's daily band one lane may book on its provider: policy `lane_booking_share` (0 < share <= 1), else `LANE_BOOKING_SHARE`."""
    try:
        share = float((pol or {}).get("lane_booking_share"))
    except (TypeError, ValueError):
        return _settings.LANE_BOOKING_SHARE
    return share if 0 < share <= 1 else _settings.LANE_BOOKING_SHARE


def lane_booking(head, demand, pol):
    """Requests a day the lane `head` leads books on its provider (`BOOKED`): its measured demand, but never more than `lane_booking_share`
    of the head's own band. Measured 2026-10-12: one lane needing 484 of a 500-a-day band booked 484, so every other lane saw that provider
    at 'limit 0%' and fell to candidates nobody had measured. The rest of the lane's demand is carried by its fallbacks."""
    band = int((head or {}).get("capacity") or 0)
    if not band:
        return int(demand)
    return min(int(demand), int(band * lane_booking_share(pol)))


def head_gaps(item, name, tier, pol):
    """What a head of lane `name` lacks as MEASURED fact, in words (empty: nothing lacks). The role says what the lane needs
    (`lane_roles`): a lane whose role needs tool calls needs a measured tools verdict; a lane whose role ranks by rating needs a published
    rating above zero (not the pool-relative `_score`: that is 0 for the weakest of a pool, rated or not). A route lacking either may stand later in the chain (an audition), never at its head."""
    if provider_map.is_local(item.get("provider")):
        return []
    spec = _scoring.role(name, pol)
    gaps = []
    if spec["tools"] is True and item.get("_tools_unknown"):
        gaps.append("its tool call is not measured through the gateway")
    if tuple(spec["rank"])[:1] == ("quality",):
        value = _scoring.published_rating(item, name, tier)
        if value is None or value <= 0:
            gaps.append("it has no rating above zero for %s" % (spec["category"],))
        elif ((item.get("_rating_imputed")
               or ((tier or {}).get("rating_category") or spec["category"]) in ((item.get("categories") or {}).get("imputed") or []))
              and _evidence.reliability_record(item).get("value") is None):
            # A fitted rating is the index's guess; with no served call on record at all there is nothing measured behind it.
            gaps.append("its rating is a fitted estimate and nothing it served is on record")
    return gaps


def measured_head_first(name, tier, picked, pol):
    """The chain with a head that meets its role's measured requirements (`head_gaps`) in front. A head that lacks one gives way to the
    first link that has none; when no link qualifies the live head stays (stability) rather than an unmeasured route being promoted."""
    if len(picked) < 2 or pol is None or not head_gaps(picked[0], name, tier, pol):
        return picked
    why = "; ".join(head_gaps(picked[0], name, tier, pol))
    # Evidence decides inside the TIE_WINDOW and never lifts a model across a wider gap (owner rule, `head_order`): a rated head with an
    # unmeasured tools verdict gives way only to a link within the window of its own rating.
    # A missing or fitted rating is a different gap: it gives way to any link that has one.
    seen = _scoring.published_rating(picked[0], name, tier) if all("tool call" in g for g in head_gaps(picked[0], name, tier, pol)) else None

    def near(row):
        have = _scoring.published_rating(row, name, tier)
        return seen is None or have is None or have >= seen - _settings.TIE_WINDOW

    ready = next((r for r in picked[1:] if not head_gaps(r, name, tier, pol) and near(r)), None)
    if ready is None:
        ready = next((r for r in picked[1:] if previous_position(name, r) == 0), None)
        if ready is None:
            return picked
        print("   %s: no link meets the role's measured requirements - the live head %s stays (%s: %s)"
              % (name, str(ready.get("id"))[:40], str(picked[0].get("id"))[:40], why))
    else:
        print("   %s: %s does not lead - %s" % (name, str(picked[0].get("id"))[:40], why))
    return [ready] + [r for r in picked if r is not ready]


def lead_reasons(item, name, pol):
    """The conditions this model fails as a head of `name`, in words, with numbers where there are any."""
    pol = pol or {}
    needs = _scoring.needs_tools(name, pol)
    big = _evidence.big_for(item)
    out = []
    if needs and item.get("_tools_unknown"):
        out.append("tool call not measured through the gateway (%s)"
                   % str(big.get("tools_last_error") or big.get("tools_path") or "never")[:40])
    if needs and item.get("_weak_tools"):
        out.append("tool rate %s < %s" % (item.get("_weak_tools"), pol.get("min_tool_rate")))
    if item.get("_low_tpm"):
        out.append("%s tokens/min < %d steps x %d" % (item.get("_low_tpm"), int(pol.get("min_steps_per_minute") or 0),
                                                     _stores.step_tokens(pol)))
    if item.get("_low_capacity"):
        out.append("daily allowance %s, %s booked on it by the lanes planned so far, this one included"
                   % (item.get("capacity"), _state.BOOKED.get(item.get("provider"), 0)))
    if item.get("_reserve"):
        out.append("volume reserve - below the lane's quality floor")
    if item.get("_unproven") and not item.get("_tools_unknown"):
        if item.get("_slow") or item.get("probe_slow"):
            out.append("did not answer the probe in time")
        elif item.get("latency"):
            out.append("probe %d ms - slower than the local yardstick" % int(item.get("latency")))
        else:
            out.append("unproven")
    if _evidence.big_unusable(item):
        out.append("fails at our request size")
    leg, bound = bound_leg(item, name, pol), lane_head_bound(name, pol)          # the-planner-reads-a-heads-latency-tail
    if leg == "p95":
        out.append("real p95 %.0f s over the %.0f s head bound" % (read_p95(item, name, pol), bound))
    elif leg == "p50":
        out.append("a typical call (p50 %.0f s) too slow for the %.0f s head bound" % (float(_evidence.timed(item).get("p50") or 0), bound))
    elif leg == "late":
        out.append("mostly late (timeouts) in `model-refusals`")
    return out or ["passes"]


def chain_penalty(item, needs_tools):
    """How unfit a model is to lead a tier: the larger the number, the deeper into the chain it goes.

    The order of pain: cannot call tools (every second or third step wasted) > cannot hold our tokens per
    minute (the third step of a minute is a refusal) > a small daily allowance (refusals from midday on) >
    price (that one is our own bookkeeping, not the provider's limit).
    """
    weak = item.get("_weak_tools")
    score = 0
    if needs_tools and (weak or item.get("_tools_unknown")):
        score += 4
    if item.get("_low_tpm"):
        score += 2
    if item.get("_low_capacity"):
        score += 1
    if item.get("_reserve"):
        score += 1
    return score


def smart_first(name, tier, pol, picked):
    """Reorder the free head of a thinking tier by rating: brains before reflexes."""
    threshold = pol.get("prefer_rating_above")
    if threshold is None or not _scoring.role(name, pol)["smart_first"]:
        return picked
    # A flat-rate subscription does not bill per call, so it is not what this rule guards against.
    # Without this, every model behind the $10/month plan was excluded from "smarter first" — including
    # the only one that passes 7/7 of our own tasks — and a tier needing two calls a day was led by a
    # weaker model. The purse is bounded elsewhere (purse_capacity + the tier's capacity floor).
    #
    # Except on a lane whose role keeps paid at the tail (`paid: tail`), and except while the purse is spent.
    # This exemption is how the subscription reached the head of `reasoning`: the block above had just
    # placed it behind every free candidate, and then this one lifted it back to first place on rating,
    # because "flat rate" was read as "not paid". `paid: tail` is a statement about the *service*,
    # not about how it bills, and a spent purse answers `Go usage limit exceeded` whatever the rate is.
    # `purse_capacity()` cannot be the bound the comment relies on here: it returns `None` for the free
    # band, which is precisely the model that led the lane.
    flat = _quota.flat_rate_baskets()
    if _scoring.paid_tail(name, pol):
        flat = set()
    paid = _quota.paid_accounts(pol) - flat

    def rating(m):
        value, _cat = _scoring.rating_of(m, name, tier)
        return float(value or 0)

    # Intelligence does not cancel call reliability: a model that calls a tool 2 times out of 3 will waste a
    # third of the tier's steps. The check had just shown that on `nemotron-ultra` (0.67).
    def calls_reliably(m):
        if not _scoring.needs_tools(name, pol):
            return True
        big = _evidence.big_for(m)
        floor = pol.get("min_tool_rate")
        rate_value = big.get("tools_rate")
        if big.get("tools_ok") is not True:
            return False
        return floor is None or rate_value is None or float(rate_value) >= float(floor)

    smart, rest = [], []
    for m in picked:
        if (not _quota.row_paid(m, pol, paid) and not provider_map.is_local(m.get("provider"))
                and not m.get("_low_tpm")
                # "demoted on the daily allowance: do not lift it back" (`chain_for`): with the step measured, a 20-requests-a-day model of
                # rating 67 passed the tokens-a-minute rule and this lifted it over the lane's own head, on a lane that needs thousands
                and not m.get("_low_capacity")
                and rating(m) >= float(threshold) and calls_reliably(m)):
            smart.append(m)
        else:
            rest.append(m)
    if not smart:
        return picked
    smart.sort(key=lambda m: (-round(rating(m), 1), stable_key(m, name)))
    for m in smart:
        print("   smarter first: %-38s rating %.1f" % (m["id"][:38], rating(m)))
    return smart + rest


def spread_providers(name, picked, pol=None):
    """Reorder a chain so no two adjacent links share a provider. Returns the chain.

    A chain exists so that one provider's bad hour is survivable; three consecutive links on one provider
    is the same as having one link. Measured: all four agent lanes had exactly that, on the same provider.

    Given `pol`, the reorder also respects fitness: while any candidate outside `agent_unfit` is left in the
    pool, only those are considered for the next position, so this pass can reorder freely among links of
    equal fitness but can never lift an unfit link above a fit one. Without `pol` fitness is not consulted. Either way every row is emitted exactly once: this is a reorder, never a truncation.
    """
    if len(picked) < 3:
        return picked
    out, pool = [picked[0]], list(picked[1:])
    while pool:
        previous = str(out[-1].get("provider") or "")
        # The fitness floor for this position: an unfit link is only reachable once no fit one is left.
        group = pool
        if pol is not None and _scoring.is_loop(name, pol):
            group = [row for row in pool if not _eligibility.unfit_reason(row, pol)[0]] or pool
        choice = next((row for row in group if str(row.get("provider") or "") != previous), None)
        if choice is None:
            if group is pool:
                # Everything left is the same provider as the position before. Keeping it beats truncating
                # the chain: a repeated provider still answers when the first link is merely slow.
                out.extend(pool)
                break
            # Only the fit group is exhausted for adjacency, not the chain. Take the fit link anyway and
            # accept the repeated provider: reaching past it for an unfit one is the defect this fixes.
            choice = group[0]
        pool.remove(choice)
        out.append(choice)
    moved = sum(1 for before, after in zip(picked, out) if before is not after)
    if moved:
        runs = []
        provider, count = None, 0
        for row in out:
            current = str(row.get("provider") or "")
            count = count + 1 if current == provider else 1
            provider = current
            runs.append(count)
        print("   %s: %d link(s) reordered so no two in a row share a provider (longest run now %d)"
              % (name, moved, max(runs or [1])))
    return out


def _route_of(row):
    """The key a row is held and exempted by inside one run (`limits.row_key`): one deployment, never a route string two providers share."""
    return _limits.row_key(row)


def _route(row):
    """The route a row is written as: what a route-keyed record of another tool (`model-refusals`' late routes, an `--urgent` route) names."""
    return provider_map.route_prefix(row.get("provider")) + str(row.get("id") or "")

__all__ = ['LATENCY_TIE_SECONDS', 'LATENCY_TIE_SHARE', '_read_live_lanes', '_route', '_route_of', 'banded', 'below_floor_head', 'bound_leg', 'boxed_in', 'busy_fallback', 'chain_penalty', 'expected_wait', 'fast_second', 'floor_reason', 'head_blocked', 'head_gaps', 'head_order', 'head_since', 'key_of', 'lane_booking', 'lane_booking_share', 'lane_head_bound', 'latency_ranked', 'lead_penalty', 'lead_reasons', 'live_members', 'live_owners', 'live_since', 'member_rows', 'measured_head_first', 'over_lane_bound', 'p95_rank', 'previous_position', 'read_p95', 'relax_first', 'same_provider', 'same_speed', 'single_shot_order', 'slow_over_weak', 'smart_first', 'spread_providers', 'stable_key', 'states_vision', 'tail_of', 'volume_reserve', 'wait_order']
