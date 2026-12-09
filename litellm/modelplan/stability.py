"""`modelplan.stability` - what keeps a lane steady from one plan to the next: widening a lane that came out too short (`widen_lane`, `widen_blocker`,
`widen_report`), settling ties, holding the live head and the live members until `plan_gate` says they may go (`hold_head`, `hold_members`), who may lead (`may_lead`), the urgent order of a caller that
measured a lane dead (`parse_urgent`, `urgent_order`). Level 7: it may import levels 0-6 and no module of its own level.
"""

import time
import lane_policy
import plan_gate
import provider_map
import room_start                     # which link of a lane a new room starts on: the policy (`room_start.covers`)

from modelplan import answering as _answering
from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import ordering as _ordering
from modelplan import outcome_rank as _outcome_rank
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def _widen_ok(rows):
    return len(rows) >= _settings.WIDEN_LINKS and len({r.get("provider") for r in rows}) >= _settings.WIDEN_PROVIDERS


def widen_blocker(m, tier, pol, name):
    """Why a candidate may not enter this lane under ANY relaxation; empty when it may."""
    if provider_map.is_local(m.get("provider")):
        return "the local floor is placed by the chain itself"
    hard = dict(tier or {}, min_quality=0, admit=[""])    # `admit` "" is the shortcut that sits after every hard check
    if not _eligibility.eligible(m, hard, pol, name):
        return m.get("denied_reason") or (
            "it cannot call tools" if m.get("tool_call") is False
            else "its context is under the lane's %d tokens" % _limits.request_tokens_for(tier, pol)
            if (m.get("context") or 0) else "its context is unknown")
    big = _evidence.big_for(m)
    if _evidence.big_unusable(m):
        return "it does not answer at 30k, or answers wrongly"
    learned = _evidence.learned_row(m.get("provider"), m.get("id"))
    if _evidence.learned_refused(learned):
        return "not on this plan (a learned limit of 0, or a call the plan refused)"
    if not _evidence.link_evidence(m):
        return _settings.NO_EVIDENCE
    return ""


def widen_lane(name, tier, models, pol, picked, verify=None):
    """`(picked, relaxed, dropped)`: the lane's chain, brought to `WIDEN_LINKS` links on `WIDEN_PROVIDERS`
    providers when candidates exist at all, with the relaxations it took and the candidates it left out.
    """
    if not _scoring.is_loop(name, pol) or not picked or _widen_ok(picked):
        return picked, [], []
    unsafe = set(pol.get("midchain_unsafe") or ())
    floor = float((tier or {}).get("min_quality") or 0)
    inside = {(m.get("provider"), str(m.get("id"))) for m in picked}
    pool, dropped = [], []
    for m in models:
        if (m.get("provider"), str(m.get("id"))) in inside:
            continue
        why = "its provider is paid" if _quota.row_paid(m, pol) else widen_blocker(m, tier, pol, name)
        if why:
            dropped.append((str(m.get("id")), str(m.get("provider")), why))
            continue
        have, _cat = _scoring.rating_of(m, name, tier)
        if have is None:
            have = m.get("quality")
        pool.append((m, have))
    local = [m for m in picked if provider_map.is_local(m.get("provider"))]
    chain = [m for m in picked if not provider_map.is_local(m.get("provider"))]
    last = None                                              # the one midchain_unsafe link, kept at the end
    relaxed = []
    steps = [("rated at the lane's floor, left out by the chain's own ordering", floor, False, False),
             ("an unrated model behind the rated ones", floor, True, False),
             ("a midchain_unsafe provider as the last link", floor, True, True)]
    for points in _settings.WIDEN_FLOOR_STEPS:
        steps.append(("a floor %d points lower (%g)" % (points, floor - points), floor - points, True, True))
    taken = set(inside)

    def rows():
        return chain + ([last] if last is not None else []) + local

    # Two passes over the same steps: first with no two links of one provider in a row (what a fallback is
    # for), then, only if the lane is still short, allowing it - the same service twice beats one deployment.
    steps = [step + (False,) for step in steps] + [step + (True,) for step in steps]
    for label, lowest, allow_unrated, allow_unsafe, adjacent_ok in steps:
        if _widen_ok(rows()):
            break
        cands = [(m, have) for m, have in pool
                 if (m.get("provider"), str(m.get("id"))) not in taken
                 and (have is None and allow_unrated or have is not None and have >= lowest)]
        # rated before unrated, a measured tool call before an unmeasured one, then the better rating, then
        # the larger allowance
        cands.sort(key=lambda mh: (mh[1] is None, _evidence.big_for(mh[0]).get("tools_ok") is not True,
                                   -(mh[1] or 0), -(mh[0].get("capacity") or 0),
                                   str(mh[0].get("provider")), str(mh[0].get("id"))))   # a total order: no tie is left to input order
        added = []
        safe = [c for c in cands if c[0].get("provider") not in unsafe]
        while safe and not _widen_ok(rows()):
            used = {r.get("provider") for r in chain}
            tail = chain[-1].get("provider") if chain else None
            ordered = ([c for c in safe if c[0].get("provider") not in used]
                       + [c for c in safe if c[0].get("provider") != tail] + (safe if adjacent_ok else []))
            if not ordered:
                break
            m = ordered[0][0]
            safe = [c for c in safe if c[0] is not m]
            taken.add((m.get("provider"), str(m.get("id"))))
            if verify is not None and not verify(m):
                dropped.append((str(m.get("id")), str(m.get("provider")), "it did not answer the live probe"))
                continue
            m["_relaxed"] = label
            chain.append(m)
            added.append(m)
        if allow_unsafe and last is None and not _widen_ok(rows()):
            for m, _have in [c for c in cands if c[0].get("provider") in unsafe]:
                taken.add((m.get("provider"), str(m.get("id"))))
                if verify is not None and not verify(m):
                    dropped.append((str(m.get("id")), str(m.get("provider")), "it did not answer the live probe"))
                    continue
                m["_relaxed"] = label
                last = m
                added.append(m)
                break
        if added:
            relaxed.append((label, [str(m.get("id")) for m in added]))
    for m, have in pool:
        if (m.get("provider"), str(m.get("id"))) not in taken:
            dropped.append((str(m.get("id")), str(m.get("provider")),
                            "rated %s, under the lowest floor tried (%g)" % (have, floor - _settings.WIDEN_FLOOR_STEPS[-1])
                            if have is not None else "no rating and nothing admits it"))
    return rows(), relaxed, dropped


def widen_report(name, picked, relaxed, dropped):
    """The lines for the plan output, and the record the notice at the end of the run reads."""
    for label, ids in relaxed:
        print("   %s: widened - %s: %s" % (name, label, ", ".join(i[:40] for i in ids)))
    providers = len({m.get("provider") for m in picked})
    _state.WIDEN_NOTES[name] = {"relaxed": relaxed, "short": len(picked) < 2, "dropped": dropped,
                         "links": len(picked), "providers": providers}
    if not _widen_ok(picked):
        print("   %s: [!!] only %d link(s) on %d provider(s) after every relaxation"
              % (name, len(picked), providers))
    if not _widen_ok(picked):
        blind = [i for i, _p, w in dropped if w == _settings.NO_EVIDENCE]
        if blind:
            print("   %s: stays narrower - %d candidate(s) have no evidence that they work on this plan, so none was added"
                  % (name, len(blind)))
    if relaxed or not _widen_ok(picked):
        by_reason = {}
        for i, p, w in dropped:
            by_reason.setdefault((p, w[:70]), []).append(i)
        for (p, w), ids in sorted(by_reason.items(), key=lambda kv: -len(kv[1]))[:8]:
            print("   %s: left out %-12s %2d model(s): %s  (%s)" % (name, p, len(ids), ", ".join(x[:26] for x in ids[:3]), w))


def widen_notice(lane, row):
    """The one warn notice for a lane left with fewer than two links: names the dropped candidates."""
    drops = "; ".join("%s on %s: %s" % (i[:36], p, w[:70]) for i, p, w in row["dropped"][:10]) or "none were left"
    _stores.notify_warn("model-plan: lane %s was planned with %d link(s) on %d provider(s) even after relaxing the "
                "rules (unrated allowed, a midchain_unsafe provider last, a lower floor). A lane with one "
                "deployment has nowhere to go when its provider answers 429. Candidates left out: %s"
                % (lane, row["links"], row["providers"], drops), "lane-short-%s" % lane)


def settle_ties(name, tier, picked, pol):
    """Links of one provider that the planner cannot tell apart keep the order the gateway already runs.

    A re-plan with nothing new has to write the same file (`previous_position`), and one pass did not: the adjacency rebuild in
    `chain_for` inserts a later link in front of an earlier one of the same provider, so two tied links came out in the reverse
    of the order the tie-break had given them. A write then put them as (A, B), and the preview straight after - now reading
    (A, B) as the live order - put them as (B, A): measured 2026-10-05 on `review-static-fb3` / `review-static-fb4`
    (DeepSeek-V4-Pro / -0813, both 429 "insufficient balance", equal rating, score and penalty), the only lane diff, flipping on every run.
    Tied links are the ones of one provider with the same score bucket, penalty, busy/unproven/low-capacity marks, slow tail and rating; they
    exchange places among their own slots by live position, so the provider sequence (no two in a row) and every distinguishable
    link stay where the passes put them.

    "Same rating" means within `TIE_WINDOW`, the band inside which `quality_order` itself lets the planner's order stand. Equal to the
    decimal it never held in practice: measured 2026-10-06 on `arbiter-fb3` / `-fb4` of one gateway (opencode-go `mimo-v2.6-pro` 79.6 and
    `minimax-m3` 79.4, both spent to 2026-10-11, same score bucket and penalty), the 0.2 difference kept them out of one group, the
    rebuild reversed them, and every write swapped them (and their max_input_tokens) again. Ratings are clustered from the best down,
    a new cluster starting where a rating falls more than the window under the cluster's best, so no link ever trades places with
    one that is a whole band away."""
    groups = {}
    for index, row in enumerate(picked):
        key = (str(row.get("provider") or ""), _ordering.stable_key(row, name)[0], _ordering.lead_penalty(row, name, pol), bool(row.get("_busy")),
               bool(row.get("_unproven")), bool(row.get("_low_capacity")), _ordering.tail_of(row, name, pol),
               _ordering.expected_wait(row, name, pol) if _ordering.latency_ranked(name, pol) else None)     # a latency-ranked lane tells its links apart by their wait
        groups.setdefault(key, []).append(index)
    out = list(picked)
    for slots in groups.values():
        if len(slots) < 2:
            continue
        rated = sorted(slots, key=lambda i: (-(_scoring.published_rating(picked[i], name, tier) if _scoring.published_rating(picked[i], name, tier)
                                              is not None else -1.0), i))
        clusters, best = [], None
        for i in rated:
            value = _scoring.published_rating(picked[i], name, tier)
            if not clusters or (value is None) != (best is None) or (value is not None and value < best - _settings.TIE_WINDOW):
                clusters.append([])
                best = value
            clusters[-1].append(i)
        for cluster in clusters:
            if len(cluster) > 1:
                slots_here = sorted(cluster)
                ordered = sorted((picked[i] for i in slots_here),
                                 key=lambda r: (_ordering.previous_position(name, r), str(r.get("id") or "")))
                for slot, row in zip(slots_here, ordered):
                    out[slot] = row
    return out


def head_failed(item, name, pol, limit):
    """Why this current head may no longer be kept, or "": unusable
    (`head_blocked`), resting under `model-health`, or a recent failure share over `limit` backed by enough evidence to be believed."""
    # the unfit / big-size rules are room-lane rules
    if _scoring.is_loop(name, pol) and _ordering.head_blocked(item, name, pol, evidence=False):
        return "it can no longer lead (spent, unusable or unfit)"
    rest, why = _evidence.resting(item)
    if rest:
        return "it is resting: %s" % why
    record = _evidence.reliability_record(item)
    value = record.get("value")
    if value is not None and record.get("evidence", 0) >= _settings.RELIABILITY_MIN_EVIDENCE and (1.0 - value) > limit:
        return "its failure share is %.0f%% (limit %.0f%%)" % ((1.0 - value) * 100, limit * 100)
    return ""


def may_lead(item, lane, pol):
    """Can this candidate head `lane` at all: the same admission the ranking applies to a head.

    Not blocked (`head_blocked`: fails at our size, spent window, no fresh answer, a day too small to carry a room),
    and on the lane's floor - a room lane takes only a model rated at or above `min_quality`
    (`quality_class` 0), any other lane one that clears the floor without the free relief (`clears_strict_floor`). Never decided by what stands behind it."""
    tier = _lane_rules.lane_tier(lane, pol)
    if _ordering.head_blocked(item, lane, pol):
        return False
    if _scoring.is_loop(lane, pol):
        return _scoring.quality_class(item, lane, tier) == 0
    return _lane_rules.clears_strict_floor(item, tier, pol, lane)


def _head_band(name, tier, picked, pol):
    """The ids of the rows of `picked` in the band of the row that HEADS the lane (`picked[0]`): its quality class or a better one and, while it is rated,
    within `TIE_WINDOW` points of its rating (`scoring.published_rating`, the rating `ordering.head_order` ranks by). Measured from the head, not from the
    best rating of the chain: a best-rated link that cannot lead (over the head bound) would put the band out of every other link's reach. A lane ranked
    by latency above its floor has the wait's band, so there `head_order` decides."""
    if _ordering.latency_ranked(name, pol):
        return {id(row) for row in _ordering.head_order(name, picked, pol)}
    head = picked[0]
    head_class, head_rating = _scoring.quality_class(head, name, tier), _scoring.published_rating(head, name, tier)
    band = set()
    for row in picked:
        if _scoring.quality_class(row, name, tier) > head_class:
            continue
        rating = _scoring.published_rating(row, name, tier)
        if head_class < 2 and (rating is None or rating < head_rating - _settings.TIE_WINDOW):
            continue
        band.add(id(row))
    return band


def room_start_fit(name, tier, picked, pol, kept_apart=None):
    """The rows of lane `name`'s chain `picked` a NEW room may start on (`room_start`), head first: the head, and every link the planner would let
    lead the lane in its place by the head's own admission - `may_lead` admits it (the floor, the head bound, an answer seen lately, a day a room does not
    spend in minutes), it is in the band of the row that heads the lane (`_head_band`: its quality class or better, within `TIE_WINDOW`
    points of ITS rating), no measured requirement is missing (`ordering.head_gaps`: a measured tool call where the role needs one), its account's window
    is not used up (`_spent`) and it is not the model of a lane this one is kept apart from (`kept_apart(row)`). What a head is held to for being ONE
    row that carries a whole lane is not asked of a link a room merely starts on: no lead penalty (tool rate, tokens a minute, the day's allowance: the
    weights already carry the allowance, `limits.free_share`, and the gateway holds a link that is out), no time-box (a link keeps the link timeout, not
    the head row's box) and no clock (a link of a lane whose head row waits longer keeps the 120 s link timeout; `writer.as_entry`) - measured 2026-11-03
    on one gateway: with those legs the fit set had one member on every lane, so `room_start` spread nothing. [] when the policy spreads no room of this
    lane (`room_start.covers`); [head] when nothing else is fit. Read while the lane's own flags are on the rows (right after it is planned)."""
    if not picked or pol is None or not room_start.covers(name, pol):
        return []
    return [picked[0]] + [row for row, bar in room_start_bars(name, tier, picked, pol, kept_apart) if not bar]


def room_start_bars(name, tier, picked, pol, kept_apart=None):
    """`[(row, bar)]` for every link of `picked` behind the head: "" when `room_start_fit` keeps it, else the FIRST bar that leaves it out, in words
    (the one reading `room_start_fit` decides by; the planner prints it when a lane is not spread, so a set of one is never silent)."""
    band = _head_band(name, tier, picked, pol)
    out = []
    for row in picked[1:]:
        if row.get("_favour"):
            # The owner's favour is the one exception to "the rating decides": it is in no band, only held to the hard bars (no floor, no measured
            # rating or tool gap - the owner's word covers those, as `writer` leads it - but a head that is blocked, a window used up, a lane kept apart).
            if _ordering.head_blocked(row, name, pol):
                bar = "a favour that may not lead now (%s)" % (_ordering.floor_reason(name, tier, [row], pol) or "blocked")
            elif row.get("_spent"):
                bar = "its account's window is used up"
            elif kept_apart is not None and kept_apart(row):
                bar = "kept apart: the model of a lane this one is apart from"
            else:
                bar = ""
            out.append((row, bar))
            continue
        if id(row) not in band:
            bar = "outside the band of the head (rating %s, the head's %s, window %g)" % (
                _scoring.published_rating(row, name, tier), _scoring.published_rating(picked[0], name, tier), _settings.TIE_WINDOW)
        elif row.get("_spent"):
            bar = "its account's window is used up"
        elif not may_lead(row, name, pol):
            bar = "may not lead (%s)" % (_ordering.floor_reason(name, tier, [row], pol) or "see lead_reasons")
        elif _ordering.head_gaps(row, name, tier, pol):
            bar = "; ".join(_ordering.head_gaps(row, name, tier, pol))
        elif kept_apart is not None and kept_apart(row):
            bar = "kept apart: the model of a lane this one is apart from"
        else:
            bar = ""
        out.append((row, bar))
    return out


def clearly_better(challenger, head, name, tier, pol, margin):
    """Why the challenger is a real improvement on the head, or "": a better quality class, a rating `margin` points
    higher, or a head that is more constrained (`lead_penalty`) than the challenger."""
    qc, qh = _scoring.quality_class(challenger, name, tier), _scoring.quality_class(head, name, tier)
    if qc < qh:
        return "a better quality class"
    rc, rh = _scoring.published_rating(challenger, name, tier), _scoring.published_rating(head, name, tier)
    if rc is not None and (rh is None or rc - rh >= margin):
        return "rated %.1f against %s" % (rc, "none" if rh is None else "%.1f" % rh)
    if (_outcome_rank.outcome_demote(head, name) and not _outcome_rank.outcome_demote(challenger, name)       # apply only; inside the rating band only
            and rc is not None and rh is not None and rc >= rh - _settings.TIE_WINDOW):
        return "the head's rooms are clearly worse than the rest of the lane's"
    if _ordering.lead_penalty(challenger, name, pol) < _ordering.lead_penalty(head, name, pol):
        return "the head carries a heavier penalty"
    return ""


def clearly_faster(challenger, head, name, tier, pol, rules):
    """On a lane that ranks speed first (role `rank: [speed, quality]`, `code`): why the challenger is a real improvement on the head
    by speed, or "". It is one when it is rated no more than `margin` points under the head and its measured p95 is at least
    `speed_margin` (a share) under the head's, both measured: the owner's "fastest within 5 points of the best", with a bar a noisy
    tail cannot cross every hour. Only the head: the links behind it keep their quality order.
    On a lane ranked by latency above its floor (`rank: [latency, floor]`) the rating condition is the floor itself (the challenger at or above it) and
    the speed is the expected wait (`ordering.expected_wait`), by the same `speed_margin`."""
    if _ordering.latency_ranked(name, pol):
        if _scoring.quality_class(challenger, name, tier) != 0:
            return ""
        wc, wh = _ordering.expected_wait(challenger, name, pol), _ordering.expected_wait(head, name, pol)
        if wc is None or wh is None or wc > wh * (1.0 - rules["speed_margin"]):
            return ""
        return "an expected wait of %.1f s against %.1f s, at or above the lane's floor" % (wc, wh)
    if tuple(_scoring.role(name, pol)["rank"])[:1] != ("speed",):
        return ""
    rc, rh = _scoring.published_rating(challenger, name, tier), _scoring.published_rating(head, name, tier)
    if rc is None or (rh is not None and rc < rh - rules["margin"]):
        return ""
    pc, ph = _ordering.read_p95(challenger, name, pol), _ordering.read_p95(head, name, pol)
    if pc is None or ph is None or pc > ph * (1.0 - rules["speed_margin"]):
        return ""
    return "p95 %.0f s against %.0f s, rated within %g points" % (pc, ph, rules["margin"])


def within_bound(challenger, head, name, pol):
    """On a room lane: why the live head may not keep the head against this challenger, or "": the head's real p95 is over the bound a head of
    this lane must meet (`ordering.over_lane_bound`) and the challenger may lead (`may_lead`: at or over the floor, inside the bound, answering).
    `head_failed` leaves that leg of `head_blocked` out (a live head is not dropped for a quiet window, and a slow head is the right one when
    nothing that clears the floor meets the bound: `slow_over_weak`), so without this a head over the bound was held against a challenger that
    meets it whenever the two were rated within the margin. Measured 2026-10-26 on one gateway: `strong` kept a head of p95 197 s against its
    120 s bound in front of a route rated 0.5 points higher whose step p95 is 50 s. The challenger's tail must be measured (`LATENCY_MIN_CALLS`):
    a route nobody timed is not "inside the bound". A member behind the head is not judged by it: the bound is about who leads."""
    if not _scoring.is_loop(name, pol) or not _ordering.over_lane_bound(head, name, pol) or not may_lead(challenger, name, pol):
        return ""
    if _evidence.timed(challenger) is None:
        return ""
    return "it is over the lane's %.0f s head bound and the challenger is not" % _ordering.lane_head_bound(name, pol)


def _head_text(row, name, tier):
    """`id (rated 78.2, p50 6.6 p95 67.9 s (421))`: a head candidate as the plan names it when it compares two."""
    rated = _scoring.published_rating(row, name, tier)
    return "%s (%s, %s)" % (str(row.get("id"))[:40], "unrated" if rated is None else "rated %.1f" % rated, _evidence.latency_text(row))


def hold_head(name, tier, picked, pol, heads_taken=None, now=None):
    """The chain with the live head kept in front unless it may not keep it - it failed (`head_failed`), or it is over the lane's head bound
    and the challenger may lead inside it (`within_bound`) - or a challenger beats it by the margin or by speed (`clearly_faster`) after the
    dwell (`plan_gate`). A head that may not lead is not held by the dwell, as neither `plan_gate.hold_members` nor `keep_head_tenure` holds
    one. The plan names both candidates, with their rating and latency, and why the head held or moved."""
    if len(picked) < 2 or pol is None:
        return picked
    challenger = picked[0]
    incumbent = next((r for r in picked[1:] if _ordering.previous_position(name, r) == 0), None)
    if incumbent is None:                                  # no live head, or it is gone from the chain: nothing to hold
        return picked
    rules = plan_gate.policy(pol)
    why = head_failed(incumbent, name, pol, rules["failure_share"]) or within_bound(challenger, incumbent, name, pol)
    better = "" if why else (clearly_better(challenger, incumbent, name, tier, pol, rules["margin"])
                             or clearly_faster(challenger, incumbent, name, tier, pol, rules))
    served = plan_gate.dwell_over(_ordering.live_since(name, incumbent), time.time() if now is None else now, rules)
    pair = "%s against the live head %s" % (_head_text(challenger, name, tier), _head_text(incumbent, name, tier))
    if why or (better and served):
        print("   %s: head %s - the challenger leads: %s" % (name, pair, why or better))
        return picked
    taken = heads_taken if heads_taken is not None else set()
    inc_prov, ch_prov = str(incumbent.get("provider") or ""), str(challenger.get("provider") or "")
    if inc_prov != ch_prov and inc_prov in taken:
        print("   %s: head %s - the challenger leads: another lane's head is on %s" % (name, pair, inc_prov))
        return picked
    print("   %s: head %s - the live head stays: %s"
          % (name, pair, "the challenger is not %.1f points better" % rules["margin"] if not better
             else "%s, and the head entered the lane less than %.0f h ago" % (better, rules["dwell_hours"])))
    rest = [r for r in picked if r is not incumbent]
    if rest and str(rest[0].get("provider") or "") == inc_prov:     # adjacency: never two links of one provider in a row
        other = next((r for r in rest[1:] if str(r.get("provider") or "") != inc_prov), None)
        if other is not None:
            rest = [other] + [r for r in rest if r is not other]
    if inc_prov != ch_prov and heads_taken is not None:
        heads_taken.discard(ch_prov)
        heads_taken.add(inc_prov)
        _state.HEAD_COUNT[ch_prov] = max(0, _state.HEAD_COUNT.get(ch_prov, 0) - 1)
        _state.HEAD_COUNT[inc_prov] = _state.HEAD_COUNT.get(inc_prov, 0) + 1
    return [incumbent] + rest


def keep_head_tenure(name, tier, picked, pol, heads_taken=None, now=None, counted=None):
    """The chain with the live head back in front while it is inside its tenure: the owner's one rule for a lane member (`plan_gate`: one
    margin and one dwell for every member, the head included), with the dwell of the head slot counted from when the head TOOK it
    (`model_info.head_since`, `gateway_store.stamp_heads`) rather than from when it entered the lane.

    Measured 2026-10-26 on a live gateway, 7 days of config.yaml: 222 head changes, 89 of them back to a head that had left the lane
    in the 6 h before. `hold_head` let them through because its dwell counts from `since`, and a member of many days that took the head an
    hour ago had "served" it; 166 of the 222 left no `replaces` line at all (an ordering pass, or a provider another lane's head took).
    Whatever pass moved the head, it is put back here when it still works: it is still in the chain, still working (`head_failed`), still
    admitted to lead (`may_lead`), lacks no measured requirement (`ordering.head_gaps`), and no lane planned before this one took its
    provider for its own head (diversity, as `hold_head` keeps it). The passes after this one still judge it: one that did not serve
    gives way (`served`), and a lane kept apart from another lane's head stays apart.
    A head with no `head_since` led before the record and has served its tenure. Nothing here names a provider or a model.

    `counted` is the provider this lane's head is counted on in this run's `HEAD_COUNT` (None: the lane is not counted, as for a lane
    `one_head_per_provider` leaves alone). The passes between that count and this one may have moved the head without recounting, so the
    count moves from `counted` - not from whoever leads now - to the incumbent's provider, and a provider this lane itself counted is not
    "another lane's head"."""
    if len(picked) < 2 or pol is None or _ordering.previous_position(name, picked[0]) == 0:
        return picked
    incumbent = next((r for r in picked[1:] if _ordering.previous_position(name, r) == 0), None)
    if incumbent is None:                                  # no live head, or it left the chain: it no longer works here
        return picked
    rules = plan_gate.policy(pol)
    took = _ordering.head_since(name)
    now = time.time() if now is None else now
    if plan_gate.dwell_over(took, now, rules):
        return picked
    if (head_failed(incumbent, name, pol, rules["failure_share"]) or not may_lead(incumbent, name, pol)
            or _ordering.head_gaps(incumbent, name, tier, pol)):
        return picked
    challenger = picked[0]
    inc_prov, ch_prov = str(incumbent.get("provider") or ""), str(challenger.get("provider") or "")
    if counted is not None and inc_prov not in (ch_prov, counted) and heads_taken is not None and inc_prov in heads_taken:
        return picked                                       # another lane's head already sits there: diversity wins
    print("   %s: %s keeps the head - it took it %.1f h ago, a head is held %.0f h while it works; %s would have led"
          % (name, str(incumbent.get("id"))[:40], (now - float(took)) / 3600.0, rules["dwell_hours"], str(challenger.get("id"))[:40]))
    rest = [r for r in picked if r is not incumbent]
    if rest and str(rest[0].get("provider") or "") == inc_prov:     # adjacency: never two links of one provider in a row
        other = next((r for r in rest[1:] if str(r.get("provider") or "") != inc_prov), None)
        if other is not None:
            rest = [other] + [r for r in rest if r is not other]
    if counted is not None and counted != inc_prov:
        _state.HEAD_COUNT[counted] = max(0, _state.HEAD_COUNT.get(counted, 0) - 1)
        _state.HEAD_COUNT[inc_prov] = _state.HEAD_COUNT.get(inc_prov, 0) + 1
        if heads_taken is not None:
            if not _state.HEAD_COUNT[counted]:
                heads_taken.discard(counted)
            heads_taken.add(inc_prov)
    return [incumbent] + rest


# A rest is the first half hour of a doubling (`model-health` REST_MINUTES): a member with this little of it left, or one whose broken
# share is not clearly past the rest threshold, is held - it would be back before the restart that removed it had finished.
REST_HOLD_MINUTES = 30
REST_CLEAR_BOUND = 0.5            # `blame_lower` (Wilson lower bound of the broken share, `model-health` rests at 0.35) - clearly past it


def rest_is_short(item, now=None):
    """True for a resting member that is not worth removing: the rest has at most `REST_HOLD_MINUTES` left and its health is
    not clearly below the rest threshold. A longer rest, or a clearly broken route, removes it as before."""
    rest, _why = _evidence.resting(item)
    if not rest:
        return False
    record = _evidence.health_record(item)
    left = (int(record.get("rest_until") or 0) - (time.time() if now is None else now)) / 60.0
    return left <= REST_HOLD_MINUTES and float(record.get("blame_lower") or 0.0) < REST_CLEAR_BOUND


def member_dead(item, name, tier, pol):
    """Why a live member may leave lane `name` now, or "": a fact about the route, never a busy minute.

    A 429 or a timeout on this run's probe is "busy now" (`probe_failure_kind`), and a live member that came back busy
    keeps its place; otherwise one busy minute during a write was a membership change. A refusal (money, 404, no tools),
    a capability failure, a deny, a rest, a lane condition it no longer meets - those remove it. A spent allowance does not: the
    account's quota window used up (`_spent`) or the `daily limit (spent N of N)` deny is a clock's, and the member comes back by
    itself (the quota gate drops it at call time, `lane_wait` waits) - `hold_members` keeps it listed."""
    spent = _eligibility.spent_only(item, name, pol)       # a spent allowance counts only when it is the one thing barring it
    short_rest = rest_is_short(item)                       # held like a spent member: the rest ends before a restart pays off
    if not _eligibility.eligible(item, tier, pol, name, spent_ok=spent, rest_ok=short_rest):
        return "it no longer meets the lane's conditions (%s)" % (item.get("denied_reason") or "size, tools or price")
    resting, why = _evidence.resting(item)             # `eligible` says it too, but not for a row a spent deny stopped it at
    if resting and not short_rest:
        return "it is resting: %s" % why
    barred = _eligibility.capability_barred(item, name, pol)
    if barred:
        return barred
    row = _evidence.stored_probe(item)
    if isinstance(row, dict) and row.get("ok") is False and not row.get("slow"):
        kind = _evidence.probe_failure_kind(row.get("error"))
        if kind == "incapable" or (kind == "other" and not _evidence.answered_now(item, pol)):
            return "its probe failed: %s" % str(row.get("error") or "no answer")[:70]
    if name not in _state.TOOLS_OPTIONAL_TIERS and item.get("provider") in set(pol.get("midchain_unsafe") or ()):
        return "its provider is midchain_unsafe, and a member stands behind the head"
    return ""


def hold_members(name, tier, picked, models, pol, now=None, lead=None):
    """`plan_gate.hold_members` for lane `name`: every live fallback the proposal dropped stays unless it no longer works
    (`member_dead`) or a newcomer beats it by the margin after the dwell. The live head takes back the head slot only while it `may_lead`
    (the admission `keep_head_tenure` holds a head by); the head itself is `lead`'s (`hold_head`, run once inside: `plan_gate.hold_members`)."""
    live = _ordering.live_members(name)
    if not live or not picked:
        return picked if lead is None else lead(picked)
    rules = plan_gate.policy(pol)
    return plan_gate.hold_members(
        picked, live, _ordering.member_rows(name, _eligibility.lane_pool(name, list(models) + list(_state.SPENT_ROWS), pol)),
        _ordering.key_of(name),
        lambda m: member_dead(m, name, tier, pol),
        lambda challenger, member: clearly_better(challenger, member, name, tier, pol, rules["margin"]),
        rules, time.time() if now is None else now, lambda line: print("   %s: %s" % (name, line)),
        spent=lambda m: _eligibility.spent_only(m, name, pol),
        head_ok=lambda m: may_lead(m, name, pol), lead=lead)


def parse_urgent(values):
    """{lane: dead head route or ""} from `--urgent` values (`lane=route`, comma lists allowed)."""
    out = {}
    for value in values or ():
        for part in str(value).split(","):
            lane, _sep, route = part.partition("=")
            if lane.strip():
                out[lane.strip()] = route.strip()
    return out


def urgent_order(name, picked):
    """The chain of an urgent lane: the route its caller measured dead goes from the head to the tail (kept as a last
    resort: a dead head is often one busy provider, not a gone model)."""
    dead = _state.URGENT.get(name)
    if dead and len(picked) > 1 and _ordering._route(picked[0]) == dead:
        print("   %s: %s was measured dead at the head by the caller - it goes to the tail" % (name, dead[:60]))
        return picked[1:] + picked[:1]
    return picked

__all__ = ['_widen_ok', 'clearly_better', 'clearly_faster', 'head_failed', 'hold_head', 'hold_members', 'keep_head_tenure', 'may_lead', 'member_dead', 'parse_urgent', 'rest_is_short', 'room_start_bars', 'room_start_fit', 'settle_ties', 'urgent_order', 'widen_blocker', 'widen_lane', 'widen_notice', 'widen_report', 'within_bound']
