"""`modelplan.heads` - who leads an agent lane when two lanes would lead on one provider. `one_head_per_provider` is the pass: it picks the head by quality and
fitness first (`_lead_by_quality`), then keeps two agent lanes off the same provider's head (`_other_provider`, with `_lighter_provider` and `_roomier_provider`
for the cases where every provider already leads one). Cut out of `ordering` to keep it under the size limit; it reads `ordering`'s head order and penalties.
Level 7: it may import levels 0-6 and no module of its own level.
"""

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import ordering as _ordering
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state


def _id(row):
    return str(row.get("id"))[:40]


def _first(row, picked):
    """`picked` with `row` at its head."""
    return [row] + [other for other in picked if other is not row]


def _stalled_head(name, picked, fit_rows, pol):
    """Every candidate is withheld (a day too small for a room, or no fresh evidence that it answers): nothing here may be swapped in for the head - a swap
    would be a choice among rows none of which may lead, and it moves with the data. The lane keeps the order the quality rule gave it and the plan says so
    (`floor_reason`). Slow only: the least slow row that may otherwise lead takes the head, not the quality order's slow one. Returns `(picked, stalled)`:
    `stalled` is False when a new head was named (the one-head-per-provider check applies to it)."""
    best = picked[0]
    calm = [r for r in fit_rows if not _ordering.head_blocked(r, name, pol, evidence=False) and _evidence.answer_evidence(r, pol) != ""]
    best = min(calm, key=lambda r: _ordering.p95_rank(r, name, pol)) if calm and _ordering.over_lane_bound(best, name, pol) else best
    if best is not picked[0]:
        print("   %s: no candidate may lead on evidence; %s leads - %s is over the %.0f s head bound"
              % (name, _id(best), _id(picked[0]), _ordering.lane_head_bound(name, pol)))
        return _first(best, picked), False
    print("   %s: no candidate may lead (no fresh answer, or a day too small for a room) - the order stands" % name)
    return picked, True


def _best_fit_head(name, picked, fit_rows, contenders, contender_ids, pol):
    """The least constrained fit link leads: "fitness decides who may lead, the head rule decides who does". Measured on `review`, 2026-09-23: `chain_for`
    returned `UNFIT:ling-3.0-flash-sante | nemotron-3-super:free (passes) | ... | glm-5.3 (no gateway tool verdict)`; the fitness-blind adjacency pass lifted
    glm-5.3 to second place, the unfit head was then moved down (since 2026-10-07 it is excluded), and glm-5.3 inherited the busiest lane. `min` keeps the
    chain's own order among equals. The slow tail is the second key, so it only decides between routes whose lead_penalty is already equal - it never
    buys speed with a condition."""
    in_chain = [row for row in contenders if any(row is p for p in fit_rows)]
    # No contender in the chain: the rating class still comes first (a model under the floor does not take the head from one that clears it because it
    # carries one point less of constraint - `code`, 2026-10-06), and a row that cannot lead is last.
    leaders = [row for row in fit_rows if not _ordering.head_blocked(row, name, pol)] or fit_rows
    best = in_chain[0] if in_chain else contenders[0] if contenders else min(
        leaders, key=lambda row: (_scoring.quality_class(row, name, _lane_rules.lane_tier(name, pol)),
                                  _ordering.lead_penalty(row, name, pol), _ordering.tail_of(row, name, pol)))
    if best is picked[0]:
        return picked
    penalty, penalty_best = _ordering.lead_penalty(picked[0], name, pol), _ordering.lead_penalty(best, name, pol)
    if (_eligibility.unfit_reason(picked[0], pol)[0] or (contender_ids and id(picked[0]) not in contender_ids) or penalty_best < penalty):
        print("   %s: %s leads - %s had reached the head with %s (penalty %d against %d)"
              % (name, _id(best), _id(picked[0]), "a lower rating or none" if contender_ids and id(picked[0]) not in contender_ids else "less evidence",
                 penalty, penalty_best))
        return _first(best, picked)
    if _ordering.tail_of(picked[0], name, pol) > _ordering.tail_of(best, name, pol):
        slow_head = _ordering.tail_of(picked[0], name, pol) == 1
        print("   %s: %s leads - %s passes the same conditions but its real p95 is over the %.0f s %s (%s against %s)"
              % (name, _id(best), _id(picked[0]), _ordering.lane_head_bound(name, pol) if slow_head else _settings.LINK_TIMEOUT_SECONDS,
                 "head bound" if slow_head else "link timeout", _evidence.latency_text(picked[0]), _evidence.latency_text(best)))
        return _first(best, picked)
    return picked


def _lead_by_quality(name, picked, pol, pool):
    """The head the quality rule gives the lane: quality decides who may lead, evidence only orders the rows within `TIE_WINDOW` points of the best rating,
    and the universe includes the lane's whole candidate list. Returns `(picked, contender_ids, stalled)`: the rows the rule lets lead (ids), and whether
    every candidate is withheld."""
    if pol is None:
        return picked, set(), False
    fit_rows = [row for row in picked if not _eligibility.unfit_reason(row, pol)[0]]
    if not fit_rows:
        return picked, set(), False
    universe = fit_rows + [row for row in (pool or []) if not any(row is p for p in picked) and not _eligibility.unfit_reason(row, pol)[0]]
    contenders = _ordering.head_order(name, universe, pol)
    contender_ids = {id(row) for row in contenders}
    stalled = not contenders and any(row.get("_below_room_floor") or _evidence.answer_evidence(row, pol) == ""
                                     or _ordering.over_lane_bound(row, name, pol) for row in universe)
    if stalled:
        picked, stalled = _stalled_head(name, picked, fit_rows, pol)
    else:
        picked = _best_fit_head(name, picked, fit_rows, contenders, contender_ids, pol)
    return picked, contender_ids, stalled


def _roomier_provider(name, picked, head, candidates, taken, pol, bar, bar_tail):
    """No provider with an equal head leads fewer lanes. Sharing the head is the better of the two only while the provider has room for one more lane
    (its day after what the lanes before booked, its requests a minute against the heads already on it). Without it a below-floor head on another
    provider is the lesser harm: two lanes on a spent allowance both stop, one of them behind a floor it does not clear. The other provider may already
    lead a lane (every one does, or the rule before had a different answer): what it needs is room of its own."""
    short = _lane_rules.provider_headroom(picked[0], name, pol) if pol is not None else ""
    # a provider with no room left is one more `_low_capacity` point (`chain_penalty`) on the head it carries
    spare = [row for row in candidates
             if short and str(row.get("provider") or "") != head and not _ordering.head_blocked(row, name, pol)
             and not (pol is not None and _eligibility.unfit_reason(row, pol)[0])
             and not _lane_rules.provider_headroom(row, name, pol)
             and (_ordering.lead_penalty(row, name, pol), _ordering.tail_of(row, name, pol)) <= (bar + 1, bar_tail)]
    if not (short and spare):
        print("   %s: no candidate on a provider outside %s leads with the same evidence - left alone" % (name, ", ".join(sorted(taken))))
        return picked
    alternative = _ordering.head_order(name, spare, pol)[0]            # the quality rule's own order: class, then the rating window
    _state.NO_HEADROOM[name] = (head, short)
    print("   %s: %s has no headroom for another lane head (%s) - %s on %s leads here instead"
          % (name, head, short, _id(alternative), alternative.get("provider")))
    return _first(alternative, picked)


def _lighter_provider(name, picked, taken, candidates, pol, contender_ids, bar, bar_tail):
    """Every provider with an equal head already leads a lane: then the one leading the fewest. Two providers passing the conditions for four lanes is two
    lanes each, not three and one. The booked allowance is already inside `lead_penalty` (`_low_capacity`). With none, `_roomier_provider`."""
    head = str(picked[0].get("provider") or "")
    mine = _state.HEAD_COUNT.get(head, 0)

    def lighter(row):
        prov = str(row.get("provider") or "")
        if prov == head or _state.HEAD_COUNT.get(prov, 0) >= mine:
            return False
        if pol is not None and _eligibility.unfit_reason(row, pol)[0]:
            return False
        if contender_ids and id(row) not in contender_ids:
            return False
        return (_ordering.lead_penalty(row, name, pol), _ordering.tail_of(row, name, pol)) <= (bar, bar_tail)

    fewer = [row for row in candidates if lighter(row)]
    if not fewer:
        return _roomier_provider(name, picked, head, candidates, taken, pol, bar, bar_tail)
    alternative = min(fewer, key=lambda row: _state.HEAD_COUNT.get(str(row.get("provider") or ""), 0))
    print("   %s: every provider with an equal head already leads a lane; %s leads %d, %s %d - %s leads here"
          % (name, head, mine, alternative.get("provider"), _state.HEAD_COUNT.get(str(alternative.get("provider") or ""), 0), alternative.get("provider")))
    return _first(alternative, picked)


def _other_provider(name, picked, taken, pol, pool, contender_ids):
    """The head's provider already leads another lane: the first candidate on an untaken provider takes the head. Fitness is part of the choice, not
    something to sequence around: picking by provider alone could hand the head back to a model that fitness had just pushed down. And no more constrained
    than the head it replaces: `code` was once handed `north-mini-code:free`, whose tool call had never been measured through the gateway, in place of a
    head with a measured 1.0 - diversity bought by lowering the bar. The alternatives come from the lane's whole candidate list (`pool`), because a
    `midchain_unsafe` provider may lead a lane and had already been cut from every position this pass could see."""
    head = str(picked[0].get("provider") or "")
    bar = _ordering.lead_penalty(picked[0], name, pol)
    bar_tail = _ordering.tail_of(picked[0], name, pol)

    def leadable(row):
        if str(row.get("provider") or "") in taken:
            return False
        if pol is not None and _scoring.is_loop(name, pol) and _eligibility.unfit_reason(row, pol)[0]:
            return False
        if contender_ids and id(row) not in contender_ids:
            return False          # diversity never buys a head a rating would not
        return (_ordering.lead_penalty(row, name, pol), _ordering.tail_of(row, name, pol)) <= (bar, bar_tail)     # nor a slower tail than the head it replaces

    candidates = list(picked[1:]) + [row for row in (pool or []) if not any(row is p for p in picked)]
    alternative = next((row for row in candidates if leadable(row)), None)
    if alternative is None:
        return _lighter_provider(name, picked, taken, candidates, pol, contender_ids, bar, bar_tail)
    print("   %s: %s already leads another lane, so %s leads here instead" % (name, head, alternative.get("provider")))
    return _first(alternative, picked)


def one_head_per_provider(name, picked, taken, pol=None, pool=None):
    """Keep two agent lanes off the same provider's head. Returns the chain, and records the head taken.

    `fast` and `bulk` are exempt: their contention costs a title, not a room. Measured reason for the rule:
    three lanes took a Gemini head at once and `plan` began dying on Google's documented 15 requests a
    minute, with the guard's own probes competing for the same allowance.
    """
    if not _scoring.is_loop(name, pol) or not picked:
        return picked
    picked, contender_ids, stalled = _lead_by_quality(name, picked, pol, pool)
    head = str(picked[0].get("provider") or "")
    if head and head in taken and not stalled:
        picked = _other_provider(name, picked, taken, pol, pool, contender_ids)
    lead = str(picked[0].get("provider") or "")
    taken.add(lead)
    _state.HEAD_COUNT[lead] = _state.HEAD_COUNT.get(lead, 0) + 1
    return picked

__all__ = ['one_head_per_provider']
