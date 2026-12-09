"""`modelplan.start_weights` - the weights a lane's new rooms start on its fit links by, and how they are reported: `weights` (per link and mode), `shares` (the share of
the lane's new rooms each link gets) and `words` (one link's weights for the plan's report). Cut out of `chain` to keep it under the size limit; `chain._book` books them.
Level 4: it may import levels 0-3 and no module of its own level.
"""

import room_start                     # which link of a lane a new room starts on: the mode its weights are booked by

from modelplan import limits as _limits
from modelplan import outcome_rank as _outcome_rank
from modelplan import scoring as _scoring


def weights(name, tier, fit, favour_share=0.0):
    """`[(row, {mode: weight})]` for `fit`, the fit set of a lane whose rooms are spread (`chain._room_start_fit`), [] when fewer than two links are fit: then
    every room starts on the head, as before. Per mode: `equal` 1, `rating` the row's published rating on the lane, `outcome` the share of its rooms that
    merged x 100 where it has `OUTCOME_MIN_ROOMS` of them (`outcome_rank.outcome_share`), else its rating, `thompson` 1 (the room's draw from the
    link's posterior is the rest, at the gateway: `room_start.thompson_pick`); each times the share of its provider's day the lanes booked before this
    one left free (`limits.free_share`), so a provider near its limit gets fewer new rooms and one booked full none. Beside the weights, `beta`: the
    link's posterior of its merge share on this lane (`room_start.posterior` of `outcome_rank.outcome_counts`)."""
    out = []
    for row in fit:
        free = _limits.free_share(row)
        rating = float(_scoring.published_rating(row, name, tier) or 0.0)
        merged = _outcome_rank.outcome_share(row, name)
        base = {"equal": 1.0, "rating": rating, "outcome": 100.0 * merged if merged is not None else rating, "thompson": 1.0}
        found = {mode: round(value * free, 4) for mode, value in base.items() if round(value * free, 4) > 0}
        if found:
            found[room_start.BETA] = [round(value, 3) for value in room_start.posterior(*_outcome_rank.outcome_counts(row, name))]
            out.append((row, found))
    return _lift_favours(out, favour_share) if len(out) >= 2 else []


def _lift_favours(starts, floor):
    """`starts` with every live favour's weight in every mode raised until its share of the lane's new rooms is at least `floor` (at most an even share of the
    set): the owner's favour is tried whatever its rating (unrated: no rating weight) or its room outcomes say; its outcomes still count (its posterior is
    untouched, so a bad one stays under a good one's share). Under `thompson` the weight is a factor of the draw, raised until the share the draws win reaches it."""
    held = [i for i, (row, _found) in enumerate(starts) if row.get("_favour")]
    if not held or not floor or floor <= 0:
        return starts
    floor = min(floor, 1.0 / len(starts))
    for mode in ("equal", "rating", "outcome"):
        for _ in range(len(held) + 2):
            for i in held:
                total = sum(found.get(mode, 0.0) for _row, found in starts)
                own = starts[i][1].get(mode, 0.0)
                if total > own and own < floor * total:
                    starts[i][1][mode] = round(floor / (1.0 - floor) * (total - own), 4)
    for _ in range(40):
        won = shares(starts, "thompson")
        low = [i for i in held if won[i] < floor]
        if not low:
            break
        for i in low:
            starts[i][1]["thompson"] = round(starts[i][1]["thompson"] * 1.3, 4)
    return starts


def shares(starts, by):
    """[share of the lane's new rooms] of each fit link of `starts` (`weights`) under mode `by`: its weight's share of the set's, or under
    `thompson` the share of rooms its draws win (`room_start.shares`: the gateway's own pick over many room keys); [] when nothing is spread by `by`."""
    if not by or not starts:
        return []
    if by == "thompson":
        won = room_start.shares({index: found for index, (_row, found) in enumerate(starts)})
        return [won.get(index, 0.0) for index in range(len(starts))]
    total = sum(found.get(by, 0.0) for _row, found in starts)
    return [found.get(by, 0.0) / total for _row, found in starts] if total > 0 else []


def words(found, share=None):
    """One fit link's weights for the plan's report: `equal 1 rating 80 ...`, the posterior as `beta a/b`, and its Thompson share of new rooms."""
    text = " ".join("%s %g" % (mode, value) for mode, value in sorted(found.items()) if mode != room_start.BETA)
    if found.get(room_start.BETA):
        text += " beta %g/%g" % tuple(found[room_start.BETA])
    return text + (" (thompson %.0f%% of new rooms)" % (100 * share) if share is not None else "")
