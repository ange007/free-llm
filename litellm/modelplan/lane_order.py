"""`modelplan.lane_order` - the order of an agent lane's chain by rating class and band, and who of the head group leads it (`quality_order`), with what the
outcome class (`outcome_rank`) changes or would change there (`outcome_notes`: the shadow report). Level 7: it may import levels 0-6 and no module of its own level.
"""

import provider_map
try:
    import lane_served                        # the one reader of "who serves a lane" (`serves`, `family`)
except ImportError:                    # then a lane is kept apart from the other lane's head only
    lane_served = None

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import ordering as _ordering
from modelplan import outcome_rank as _outcome_rank
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state


def _quality_chain(name, movable, tier, pol, use_outcomes=None):
    """`movable` in quality order: by class, banded by rating (rows of equal rating by the outcome class, then the cache class), and the best
    contender at the front. Returns `(chain, contenders, banded_first)`: `contenders` is the head group (`head_order`), empty when none may
    lead; `banded_first` is the route the banding put first, before the contender took the front."""
    def tie(m):
        return (_outcome_rank.outcome_tie(m, name, use_outcomes), -_evidence.cache_held_class(m))
    ordered = []
    for cls in (0, 1, 2):
        group = [m for m in movable if _scoring.quality_class(m, name, tier) == cls]
        if cls == 0 and _ordering.latency_ranked(name, pol):          # at or above the floor a latency-ranked lane is in its wait order (`ordering.wait_order`)
            ordered.extend(_ordering.wait_order(name, group, pol))
            continue
        ordered.extend(_ordering.banded(group, lambda m: _scoring.published_rating(m, name, tier), tie))
    contenders = _ordering.head_order(name, ordered, pol, use_outcomes)
    first = ordered[0] if ordered else None
    if contenders and contenders[0] is not first:
        ordered = [contenders[0]] + [m for m in ordered if m is not contenders[0]]
    return ordered, contenders, first


def _rated_text(item, name, tier):
    value = _scoring.published_rating(item, name, tier)
    return "%.1f" % value if value is not None else "unrated"


def outcome_notes(name, tier, movable, pol, main, contenders):
    """What the outcome class changes (policy `shadow`: would change) at the head of `name`, as sentences for the report: the head it puts in
    front of the planner's and why (equal rating, or the head is clearly worse by its rooms), and the routes inside the rating band that have a better class but a lower rating (they stay behind: the
    rating stands). `main` is the chain built the way the policy says, `contenders` its head group."""
    mode = _state.OUTCOME_RANK.get("mode")
    notes = []
    if mode not in ("shadow", "apply") or not main:
        return notes
    other = _quality_chain(name, movable, tier, pol, use_outcomes=(mode != "apply"))[0]     # the other way round: the class on in shadow, off in apply
    if other and other[0] is not main[0]:
        shown, behind = (other[0], main[0]) if mode == "shadow" else (main[0], other[0])
        why = "it is clearly worse by its rooms, inside the rating band" if _outcome_rank.outcome_demote(behind, name, True) else "equal rating"
        notes.append("%s %s ahead of %s (rated %s and %s; %s): %s | %s" % (
            str(shown.get("id"))[:40], "would lead" if mode == "shadow" else "leads", str(behind.get("id"))[:40],
            _rated_text(shown, name, tier), _rated_text(behind, name, tier), why,
            _outcome_rank.outcome_words(shown, name), _outcome_rank.outcome_words(behind, name)))
    head = main[0]
    better = [] if _outcome_rank.outcome_demote(head, name, True) else [r for r in contenders if r is not head and _outcome_rank.outcome_class(r, name) > _outcome_rank.outcome_class(head, name)
              and (_scoring.published_rating(r, name, tier) or 0.0) < (_scoring.published_rating(head, name, tier) or 0.0)]
    if better:
        notes.append("%d route(s) inside the %g-point rating band have a better outcome class than the head and a lower rating (%s): the rating stands" % (
            len(better), _settings.TIE_WINDOW, ", ".join(str(r.get("id"))[:30] for r in better[:3])))
    return notes


def quality_order(name, picked, pol):
    """Order a room lane's chain by rating class and band, and give the head to the best contender.
    The local floor and the links behind it (`big_unusable`) stay where `chain_for` put them. The outcome class (`outcome_rank`) only orders
    routes of equal rating; with the policy at `shadow` it changes nothing and `OUTCOME_MOVES` says what it would."""
    if not _scoring.is_loop(name, pol) or len(picked) < 2 or pol is None:
        return picked
    tier = _lane_rules.lane_tier(name, pol)
    cut = next((i for i, m in enumerate(picked) if provider_map.is_local(m.get("provider"))), len(picked))
    movable = [m for m in picked[:cut] if not _evidence.big_unusable(m)]
    rest = [m for m in picked if not any(m is x for x in movable)]
    ordered, contenders, first = _quality_chain(name, movable, tier, pol)
    if contenders and contenders[0] is not first:
        print("   %s: %s leads (%s) - %s was ahead of it (%s)" % (
            name, str(contenders[0].get("id"))[:40], _rated_text(contenders[0], name, tier), str(first.get("id"))[:40], _rated_text(first, name, tier)))
    _state.OUTCOME_MOVES.pop(name, None)
    notes = outcome_notes(name, tier, movable, pol, ordered, contenders)
    if notes:
        _state.OUTCOME_MOVES[name] = notes
    return ordered + rest


def model_key(item):
    """What two rows share when they are one model: `scoring.id_stem` (the id without provider directory, `:free` tag, precision tag and a flagship's
    size tail), so the same weights served by two providers are one; a moving alias, which names whatever the vendor points it at, is its own id."""
    whole, stem = _scoring.id_stem(item.get("id"))
    return stem or whole or str(item.get("id") or "").lower()


def apart_models(lanes, rows=()):
    """`{model key: lane}` of the models `lanes` are led and served by: the head this run planned for a lane (`LANE_SUMMARY`), else the head of its live chain (a lane
    the run has not planned yet, a run of `--lanes X` plans no other lane: the lane it is kept apart from still has a head); and the model that really serves the
    lane (`state.SERVED`, 24 h, where `lane_served.serves` says one model answered most of it), as the key of every row of `rows` of that family. A head the
    chain falls through is not what a room on the lane talks to: measured 2026-10-26 on one gateway, `code` was headed by one model and 41% served by the
    model that headed `strong`, so a room escalated from `code` met the model it had worked with."""
    out = {}
    for lane in lanes:
        head = (_state.LANE_SUMMARY.get(lane) or {}).get("head")
        if head is None:
            live = _ordering.live_members(lane)
            head = {"id": live[0][0]} if live else None          # a route: its last path part is the id
        if head is not None:
            out.setdefault(model_key(head), lane)
        served = _state.SERVED.get(lane)
        if lane_served is not None and lane_served.serves(served):
            for row in rows or ():
                if lane_served.family(row.get("id")) == served.get("dominant"):
                    out.setdefault(model_key(row), lane)
    return out


def bound_wins(name, tier, head, rows, taken, pol):
    """Why the head of `name` stays the model of the lane it is kept apart from, when the lane's speed bound is the reason, else "": the other models
    of its rating band (rated within `TIE_WINDOW` points of it, at the lane's floor, not the model kept apart) are over the lane's head bound. In words,
    for the plan's report."""
    rated = _scoring.published_rating(head, name, tier)
    if rated is None or _ordering.over_lane_bound(head, name, pol):
        return ""
    slow = [r for r in rows if model_key(r) not in taken and _scoring.quality_class(r, name, tier) == 0
            and (_scoring.published_rating(r, name, tier) or 0.0) >= rated - _settings.TIE_WINDOW and _ordering.over_lane_bound(r, name, pol)]
    if not slow:
        return ""
    return ("every other model of its rating band is over the lane's %.0f s head bound (%s): the speed bound wins over keeping the lanes apart, "
            "it leads both" % (_ordering.lane_head_bound(name, pol), ", ".join("%s %s" % (str(r.get("id"))[:30], _evidence.latency_text(r)) for r in slow[:3])))


def keep_apart(name, tier, picked, pol, pool=None, heads_taken=None):
    """Role `apart_from`: the model that heads, or really serves (`apart_models`), a lane this one is kept apart from does not head it, and stands behind the other models of its rating band in
    its first links, where such a model can lead (one model should not carry every lane on top of its own work). The band is the planner's own notion of
    "rated the same" (`head_order`: the best class, within `TIE_WINDOW` points of the best rating, nothing that is blocked from leading); the model that
    replaces the head is the best of the band that meets the role's measured requirements (`head_gaps`) and carries at most `APART_PENALTY_SLACK`
    more lead penalty than the head it replaces (policy `apart_penalty_slack`) - a model outside the band, or less fit to lead than that, never takes
    the head to buy a different one. Nothing leaves the chain: the model moves behind. `pool`: the lane's whole candidate list (`chain_for`'s output,
    which a mid-chain cut may have thinned). A head that changes provider moves its count (`HEAD_COUNT`, `heads_taken`). The order the lanes are planned in is the
    demand order and stays (a lane planned earlier is booked first; moving one moves every lane between): a lane the run has not planned yet is read from the
    live config (`apart_models`), so its head of the previous run stands for it until it is planned.

    The lane's speed bound wins over keeping it apart: the band holds only routes that may lead by the lane's head rules, its head bound
    (`ordering.over_lane_bound`) included, so the rule picks among the heads within the bound and never hands the head to a model over it. Where the
    only other models of the rating band are over the bound, the lane takes the model of the lane it is kept apart from, and the report says so
    (`bound_wins`). Measured 2026-10-31 on one gateway: `strong`'s band was the model heading `code` (step p95 45-55 s inside its time-box) and two
    routes over the 120 s bound (p95 219 s and 186 s); a head over the bound is a slow room on every step, one model on two lanes is not."""
    apart = tuple(_scoring.role(name, pol)["apart_from"])
    if not apart or pol is None or not picked or not _scoring.is_loop(name, pol):
        return picked
    cut = next((i for i, m in enumerate(picked) if provider_map.is_local(m.get("provider"))), len(picked))
    movable = [m for m in picked[:cut] if not _evidence.big_unusable(m)]
    more = [r for r in (pool or []) if not any(r is p for p in picked) and not provider_map.is_local(r.get("provider"))
            and not _evidence.big_unusable(r) and not _eligibility.unfit_reason(r, pol)[0]]
    taken = apart_models([lane for lane in apart if lane != name], rows=movable + more)
    if not taken:
        return picked
    band = _ordering.head_order(name, movable + more, pol)
    same, other = [r for r in band if model_key(r) in taken], [r for r in band if model_key(r) not in taken]
    tier = tier or _lane_rules.lane_tier(name, pol)
    head, out = picked[0], list(picked)

    def said(what):                        # the head's rating and what keeps it apart, in the report, on every run
        print("   %s: %s (rated %s) %s" % (name, str(head.get("id"))[:40], _rated_text(head, name, tier), what))
    if not same or not other:
        if model_key(head) in taken:
            slow = bound_wins(name, tier, head, movable + more, taken, pol)
            said("heads %s as well and %s - left alone" % (taken[model_key(head)], slow or "no other model of its rating band may lead here"))
        else:
            said("leads, and is not the model that heads %s" % ", ".join(sorted(set(taken.values()))))
        return picked
    if model_key(head) not in taken:
        said("leads, and is not the model that heads %s" % ", ".join(sorted(set(taken.values()))))
    else:
        bar = _ordering.lead_penalty(head, name, pol) + int(_evidence._policy_number(pol, "apart_penalty_slack", _settings.APART_PENALTY_SLACK))
        new = next((r for r in other if not _ordering.head_gaps(r, name, tier, pol) and _ordering.lead_penalty(r, name, pol) <= bar), None)
        if new is None:
            said("heads %s as well and no other model of its rating band may lead here - left alone" % taken[model_key(head)])
            return picked
        print("   %s: %s leads (rated %s) - %s heads %s (rated %s), and a lane kept apart from it does not take its model while another model rated as high can lead"
              % (name, str(new.get("id"))[:40], _rated_text(new, name, tier), str(head.get("id"))[:40], taken[model_key(head)], _rated_text(head, name, tier)))
        out = [new] + [r for r in picked if r is not new]
        old_provider, new_provider = str(head.get("provider") or ""), str(new.get("provider") or "")
        if old_provider != new_provider:
            _state.HEAD_COUNT[old_provider] = max(0, _state.HEAD_COUNT.get(old_provider, 0) - 1)
            _state.HEAD_COUNT[new_provider] = _state.HEAD_COUNT.get(new_provider, 0) + 1
            if heads_taken is not None:
                if not _state.HEAD_COUNT[old_provider]:
                    heads_taken.discard(old_provider)
                heads_taken.add(new_provider)
    peers, mine = {id(r) for r in other}, {id(r) for r in same}
    rest = out[1:]
    last = max((i for i, r in enumerate(rest) if id(r) in peers), default=-1)
    ahead = [r for r in rest[:max(last, 0)] if id(r) in mine]            # the model of the other lane's head, in front of a peer of its band (none behind: nothing to stand behind)
    if ahead:
        keep = [r for r in rest if not any(r is a for a in ahead)]
        at = max(i for i, r in enumerate(keep) if id(r) in peers) + 1
        rest = keep[:at] + ahead + keep[at:]
        print("   %s: %s stand(s) behind the other models of the rating band (the model heads %s)"
              % (name, ", ".join(str(r.get("id"))[:30] for r in ahead), taken[model_key(ahead[0])]))
    return out[:1] + rest


__all__ = ['apart_models', 'bound_wins', 'keep_apart', 'model_key', 'outcome_notes', 'quality_order']
