"""`modelplan.served` - who really answers a lane, and what the plan does about it. Level 7: it may import every module below it.

The planner orders a lane's chain by rating, but the head it writes is often not what answers: a head that times out, is denied by a limit or
hangs through the proxy hands every request to whatever the chain falls to (measured in the spend log, three days to 2026-10-18: `code` was 77%
one model that was not the planner's head, `review` 56% and `strong` 33% another). `lane_served` is the one reader of that figure; this module
is what the plan does with it:

  * `read_served`            fills `state.SERVED` (24 h) and `state.SERVED_WEEK` (7 days) once per run; an unreadable log is "no evidence"
                             and the planner then plans as it did before, and says so - never "every lane is fine";
  * `demote_non_serving_head` a head that served under half of the lane's successful calls in 24 h gives way to the model that did serve,
                             when that model is in the chain and may lead. The reason goes into the plan log;
  * `lane_degraded`          the lanes whose head, or whose real server, the index does not back (unrated, or under the lane's floor);
  * `supply_audit`           what the lane's pool holds at or over the rating bar and why none of it leads: a degraded lane says whether more
                             capacity at that rating exists at all, and what keeps it out, instead of leaving that to a person with the spend log;
  * `served_view`, `write_guard`  the figure `guard.json` carries for the panel: per lane who answered and what is degraded.
"""

import time

import gateway_store
try:
    import lane_served                        # the one reader of the spend log for "who serves a lane"
except ImportError:                    # the planner then plans without served-share evidence, as before, and says so
    lane_served = None

from modelplan import answering as _answering
from modelplan import eligibility as _eligibility
from modelplan import lane_rules as _lane_rules
from modelplan import ordering as _ordering
from modelplan import scoring as _scoring
from modelplan import state as _state


def model_family(item_or_id):
    """One key for one model across providers (the same weights at two providers are one model): `lane_served.family`, so the planner and
    the spend-log reader can never disagree about what counts as the same model."""
    mid = item_or_id.get("id") if isinstance(item_or_id, dict) else item_or_id
    if lane_served is not None:
        return lane_served.family(mid)
    whole, stem = _scoring.id_stem(mid)
    return stem or whole


def read_served(fetch=None, pol=None):
    """Read who served each lane over 24 h and over 7 days into `state.SERVED` / `state.SERVED_WEEK` (a run's singletons), and say what was
    read; the lanes are the room lanes of `pol` (`lane_served.room_lanes`). `fetch(hours)` replaces the spend-log reader in tests. Starts the run's
    `state.DEGRADED` over. Returns True when the log was read."""
    _state.SERVED.clear()
    _state.SERVED_WEEK.clear()
    _state.DEGRADED.clear()
    lanes = lane_served.room_lanes(pol) if lane_served is not None else None
    reader = fetch or ((lambda hours: lane_served.fetch(hours, lanes=lanes)) if lane_served is not None else None)
    if reader is None:
        print("  [!!] lane_served.py is not installed - no served-share evidence this run")
        return False
    day, week = reader(24), reader(168)
    if day is None:
        print("  [!!] the spend log could not be read - no served-share evidence this run")
        return False
    _state.SERVED.update(day)
    _state.SERVED_WEEK.update(week or {})
    print("Served share read from the spend log (24 h): %s" % (
        ", ".join("%s %s %d%% of %d" % (lane, row.get("dominant") or "-", round(100 * float(row.get("dominant_share") or 0)), row.get("ok") or 0)
                  for lane, row in sorted(_state.SERVED.items())) or "nothing in the log"))
    return True


def demote_non_serving_head(name, picked, pol, served=None, fit=None):
    """A head that served under half of the lane's successful calls in the last 24 h (the lane had at least `lane_served.MIN_OK` of them, and the
    head was really tried `SERVED_MIN_ATTEMPTS` times, and it answered fewer than `SERVED_MIN_ANSWERED` of those attempts) is not the head: the model that did serve (at least half) leads when it is in the chain
    and may lead - and clears the lane's rating floor, as every head must (`quality_class` 0); when it does not, the failing head stays and the lane is
    marked degraded (`state.DEGRADED`), never filled with a model under the floor. Hysteresis: a head that is not live yet (one a demotion put behind
    another, or a challenger) must answer `SERVED_MIN_ANSWERED + SERVED_RESTORE_MARGIN` of its attempts to lead, so a ratio near the line does not flip
    the head every run. The reason goes into the plan log. A model that is out of the head position gets no attempts, so it is judged again as soon
    as it has fewer than `SERVED_MIN_ATTEMPTS` of them: the next plan tries it once more. `fit`: the rows a new room of the lane may start on
    (`stability.room_start_fit`). With two models or more in it the rooms are spread over them by design: the head is held to half of its even share
    of the set, not to half of the lane, and the lane counts as served when the SET answered half of it (`lane_served.serves(row, families)`), where
    one model of a spread lane is not meant to. A head that fails its calls is still judged by its own answers, spread or not."""
    served = _state.SERVED if served is None else served
    row = (served or {}).get(name)
    if lane_served is None or not _scoring.is_loop(name, pol) or not picked or not row or int(row.get("ok") or 0) < lane_served.MIN_OK:
        return picked
    rules = _answering.head_failing_rules(pol)            # the numbers the live failing mark of `--adapt` reads too: one definition of "a head that fails its calls"
    families = sorted({model_family(m) for m in fit or ()})
    families = families if len(families) >= 2 else None   # a lane whose rooms start on any link of its set (`room_start`)
    mine = (row.get("models") or {}).get(model_family(picked[0])) or {"ok": 0, "attempts": 0, "share": 0.0}
    if float(mine.get("share") or 0.0) >= lane_served.MIN_SHARE / (len(families) if families else 1) or int(mine.get("attempts") or 0) < rules["min_calls"]:
        return picked
    dom = row.get("dominant")
    said = ("head %s served %d%% of %d successful calls in 24 h (%d attempts, %d ok)%s"
            % (str(picked[0].get("id"))[:36], round(100 * float(mine.get("share") or 0.0)), row["ok"], mine.get("attempts"), mine.get("ok"),
               " - under half of its share of the %d models new rooms start on" % len(families) if families else ""))
    answered = float(mine.get("ok") or 0) / float(mine["attempts"])
    # A head that is live now gives way below SERVED_MIN_ANSWERED; one that is not (it was put behind another, or it is a challenger) must clear
    # the margin on top of it, so a ratio near the line does not flip the head from one run to the next.
    live = _ordering.previous_position(name, picked[0]) == 0
    bar = rules["answered_min"] + (0.0 if live else rules["restore_margin"])
    if answered >= bar:
        print("   %s: %s - it answers %d%% of its attempts, so its volume is what is limited (an allowance, a pace, a cooldown)%s; left as planned"
              % (name, said, round(100 * answered), "" if live else " (a head that is not live yet needs %d%%)" % round(100 * bar)))
        return picked
    tier = _lane_rules.lane_tier(name, pol)
    under = []
    if lane_served.serves(row, families):
        for m in picked[1:]:
            if model_family(m) != dom or _ordering.head_blocked(m, name, pol):
                continue
            if _scoring.quality_class(m, name, tier) != 0:       # the lane's floor binds a replacement as it binds any head: rated, and at or over it
                under.append(m)
                continue
            print("   %s: %s - %s, which served %d%%, leads" % (name, said, str(m.get("id"))[:36], round(100 * float(row["dominant_share"]))))
            return [m] + [x for x in picked if x is not m]
    if under:
        why = "%s is what serves the lane but is %s, so the failing head stays" % (str(under[0].get("id"))[:36], _under_floor(under[0], name, tier))
    else:
        why = "nothing in the chain that served at least half and may lead"
    print("   %s: %s - %s; left as planned, the lane is degraded" % (name, said, why))
    _state.DEGRADED[name] = "%s; %s" % (said, why)
    return picked


def _under_floor(item, name, tier):
    """Why a model is not rated for a lane: unrated, or under the lane's floor."""
    rating = _scoring.published_rating(item, name, tier)
    return "unrated" if rating is None else "rated %.1f, under the lane floor %.0f" % (rating, float((tier or {}).get("min_quality") or 0))


def lane_degraded(plan, pol, served=None, models=None):
    """{lane: reason} for every room lane whose head or whose real server the index does not back: the head has no published rating or one
    under the lane's floor, or the model that served at least half of the lane's successful calls in 24 h is unrated or under
    the lane's floor - the same number the head is held to and the plan admits by (`tier["min_quality"]`: the policy's, else derived from the pool
    by `resolve_lane_rules`), one number per lane, so the flag tells the truth about the planner's own rule. A lane with no floor is marked only for
    an unrated server. A lane is marked, never silently filled with a model that clears nothing."""
    served = _state.SERVED if served is None else served
    out = {}
    for lane, chain in (plan or {}).items():
        if not chain or not _scoring.is_loop(lane, pol):
            continue
        tier = _lane_rules.lane_tier(lane, pol)
        floor = float(tier.get("min_quality") or 0)
        head = chain[0]
        rating = _scoring.published_rating(head, lane, tier)
        reasons = []
        if rating is None:
            reasons.append("head %s has no published rating" % str(head.get("id"))[:36])
        elif floor and rating < floor:
            reasons.append("head %s is rated %.1f, under the lane floor %.0f" % (str(head.get("id"))[:36], rating, floor))
        row = (served or {}).get(lane) or {}
        if lane_served is not None and lane_served.serves(row):
            best = _dominant_rating(row["dominant"], list(models or []) + list(chain), lane, tier)
            if best is None or (floor and best < floor):
                reasons.append("%d%% of the last 24 h's %d successful calls were served by %s (%s)" % (
                    round(100 * float(row["dominant_share"])), row["ok"], row["dominant"],
                    "unrated" if best is None else "rated %.1f, under the lane floor %g" % (best, floor)))
        if reasons:
            out[lane] = "; ".join(reasons)
    return out


def _dominant_rating(family, items, lane, tier):
    """The best published rating among the rows of one model family, or None when the index has none for it."""
    best = None
    for item in items:
        if model_family(item) == family:
            value = _scoring.published_rating(item, lane, tier)
            if value is not None and (best is None or value > best):
                best = value
    return best


def supply_audit(name, tier, models, pol, bar=None):
    """What lane `name`'s pool holds at or over `bar` (default: the lane's own floor, `tier["min_quality"]` - the number `lane_degraded` flags by)
    and what keeps it from leading. Call it right after the lane is
    planned, while the lane's own flags (`_below_room_floor`, ...) are on the rows. `{"bar", "routes", "refused", "fit", "lead", "capacity",
    "held", "why_refused"}`: `routes` the rows the lane may draw on that are rated at or over the bar; `refused` those that fail a hard
    condition (`why_refused` says which, grouped); `fit` the rest; `lead` those of them that may head the lane, with `capacity` the requests a day
    they give together; `held` what keeps the other `fit` rows from leading (`ordering.floor_reason`). It reads the rows and changes nothing."""
    bar = float((tier or {}).get("min_quality") or 0) if bar is None else float(bar)
    rated = [m for m in _eligibility.lane_pool(name, models, pol) if (_scoring.published_rating(m, name, tier) or 0.0) >= bar]
    fit, refused = [], {}
    for m in rated:
        if _eligibility.eligible(dict(m), tier, pol, name):
            fit.append(m)
        else:
            refused.setdefault(_eligibility.why_not_in_lane(m, tier, pol, name), []).append(m)
    lead = [m for m in fit if not _ordering.head_blocked(m, name, pol)]
    ranked = sorted(refused.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:4]
    return {"bar": bar, "routes": len(rated), "refused": len(rated) - len(fit), "fit": len(fit), "lead": len(lead),
            "capacity": sum(int(m.get("capacity") or 0) for m in lead),
            "held": _ordering.floor_reason(name, tier, fit, pol, bar=bar) if len(fit) > len(lead) else "",
            "why_refused": "; ".join("%s (%d)" % (why[:90], len(rows)) for why, rows in ranked)}


def supply_sentence(audit, short=False):
    """`supply_audit` in words: how many routes at or over the bar may lead the lane (and the requests a day they give), else that none can,
    and, unless `short`, what holds the eligible ones back and what refuses the rest."""
    if not audit:
        return ""
    bar, routes, lead = audit["bar"], audit["routes"], audit["lead"]
    if not routes:
        return "no route in this lane's pool is rated %g or over" % bar
    head = ("%d of the %d routes rated %g or over may lead it (%d requests a day together)" % (lead, routes, bar, audit["capacity"])
            if lead else "none of the %d routes rated %g or over may lead it" % (routes, bar))
    parts = [head]
    if not short and audit["held"]:
        parts.append("eligible, held back: %s" % audit["held"])
    if not short and audit["why_refused"]:
        parts.append("refused (%d): %s" % (audit["refused"], audit["why_refused"]))
    return "; ".join(parts)


def served_view(summary, models=None, pol=None):
    """The `served` figure written to guard.json: per lane, successes, the dominant model and its share, the top three models, and the
    dominant model's published rating where the catalogue has one."""
    out, now = {}, int(time.time())
    for lane, row in (summary or {}).items():
        ranked = sorted((row.get("models") or {}).items(), key=lambda kv: (-kv[1]["ok"], kv[0]))
        rating = _dominant_rating(row["dominant"], list(models or []), lane, _lane_rules.lane_tier(lane, pol or {})) if row.get("dominant") else None
        out[lane] = {"at": now, "ok": row.get("ok"), "total": row.get("total"), "dominant": row.get("dominant"),
                     "dominant_share": row.get("dominant_share"), "dominant_rating": rating,
                     "models": [{"model": k, "ok": v["ok"], "share": v["share"], "attempts": v["attempts"]} for k, v in ranked[:3]]}
    return out


def _lanes_replaced(old, new, lanes):
    """`old` with the entries of `lanes` taken from `new` (an entry `new` lacks is dropped); every other lane's entry kept. `lanes` None: `new` whole."""
    new = dict(new or {})
    if lanes is None:
        return new
    kept = {lane: row for lane, row in (old if isinstance(old, dict) else {}).items() if lane not in lanes}
    kept.update({lane: row for lane, row in new.items() if lane in lanes})
    return kept


def write_guard(day, week, degraded, models, pol, path="guard", lanes=None):
    """Put the planner's two figures into guard.json without touching what model-guard keeps there (it re-reads the file under the same lock and
    keeps these two keys from it - `write_state`): `served` (per lane, who answered over 24 h and 7 days) and `degraded` (lane -> why its head or real
    server is not backed by the index). One locked read-modify-write and an atomic replace, so the panel never reads half a file. `lanes` is the
    lanes this run planned when it was not the whole plan (`--lanes X`): only their entries are replaced, the other lanes keep what an earlier run
    wrote - a partial run knows nothing new about them. Returns the `served` written."""
    served = {"written": int(time.time()), "day": served_view(day, models, pol), "week": served_view(week, models, pol)}
    only = None if lanes is None else set(lanes)

    def put(state):
        state = state if isinstance(state, dict) else {}
        before = state.get("served") if isinstance(state.get("served"), dict) else {}
        state["served"] = dict(served, day=_lanes_replaced(before.get("day"), served["day"], only),
                               week=_lanes_replaced(before.get("week"), served["week"], only))
        state["degraded"] = _lanes_replaced(state.get("degraded"), degraded, only)
        return state
    gateway_store.update_json(path, put, default=dict)
    return served


__all__ = ['demote_non_serving_head', 'lane_degraded', 'model_family', 'read_served', 'served_view', 'supply_audit', 'supply_sentence', 'write_guard']
