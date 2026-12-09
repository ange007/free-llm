"""When a live lane member may be replaced: one margin and one dwell for every member, the head included (stable lanes S2).

Measured on one gateway: the planner rewrote lane membership about once an hour (22 restarts on 2026-10-10). A 10-10 23:55 write
changed the head of `fast` and every link behind it, gave `condense` a new head and dropped `plan-fb5`; only the head had
any hysteresis (`hold_head`), a fallback had none, so a half-point swing in a rating or one busy probe moved it.

The rule (owner, 2026-10-11): a live member that still works is replaced only by a challenger at least `margin` points
better on the lane's own rating (or a better quality class), and only after it has served `dwell_hours` in the lane. A
member that no longer works (spent, denied, refused, capability-failed, gone from the pool) leaves at once, and a lane a
caller measured dead (`--urgent`) is re-planned with no hold at all. A busy minute is not "no longer works": a 429 or a
timeout with fresh answer evidence keeps the member (the planner's `member_dead` says which).

`since` (epoch seconds the route entered its lane) lives in the row's own `model_info`, which the proxy does not read and
which is not part of a deployment's id (`Router.generate_model_id` hashes model_name and litellm_params; gateway_store
`_row_digest` leaves `since` out), so recording it restarts nothing. A row with no `since` predates the record: it has
served long enough. Policy `stability:` (margin, failure_share, dwell_hours, speed_margin) overrides the defaults; nothing here
names a provider or a model.

`speed_margin` is the head rule of a lane that ranks speed first (`lane_roles`, `code`): a live head is replaced by a faster
newcomer only when the newcomer is rated within `margin` of it and its measured p95 is at least this share under the head's.
"""
import re

DEFAULTS = {"margin": 5.0, "failure_share": 0.4, "dwell_hours": 24.0, "speed_margin": 0.25}
_LINK = re.compile(r"-fb\d+$")


def policy(pol):
    """The stability numbers: DEFAULTS, with the policy's `stability:` numbers over them."""
    out = dict(DEFAULTS)
    for key, value in ((pol or {}).get("stability") or {}).items():
        if key in out and isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = float(value)
    return out


def dwell_over(since, now, rules):
    """True when a member that entered its lane at `since` has served `dwell_hours` (no `since`: it has)."""
    try:
        return now - float(since) >= rules["dwell_hours"] * 3600.0
    except (TypeError, ValueError):
        return True


def lane_of(model_name):
    """`code` for `code` and `code-fb3`."""
    return _LINK.sub("", str(model_name or ""))


def _since_of(row):
    info = row.get("model_info") if isinstance(row.get("model_info"), dict) else {}
    return info.get("since")


def stamp_since(before, cfg, now, key_of=None):
    """Give every lane row of `cfg` the `model_info.since` its deployment had in the same lane of `before`; a deployment new to its
    lane gets `now`. One that was there with no `since` keeps none (it predates the record). Returns the rows stamped now. `key_of(params)`
    names a deployment (the planner passes `provider_map.store_key`: two providers serving one route string are two); the route as written
    where it gives none."""
    def key(row):
        params = row.get("litellm_params") or {}
        return lane_of(row.get("model_name")), (key_of(params) if key_of else None) or str(params.get("model") or "")
    held = {}
    for row in (before or {}).get("model_list") or []:
        if key(row) not in held or held[key(row)] is None:
            held[key(row)] = _since_of(row)
    fresh = 0
    for row in cfg.get("model_list") or []:
        if key(row) in held:
            since = held[key(row)]
            if since is None:
                continue
        else:
            since = int(now)
            fresh += 1
        info = row.get("model_info") if isinstance(row.get("model_info"), dict) else {}
        info["since"] = since
        row["model_info"] = info
    return fresh


def hold_members(picked, live, pool, route_of, dead_why, beats, rules, now, say, spent=None, head_ok=None, lead=None):
    """The proposed chain `picked` with every live member put back that may not be replaced yet.

    `live` is the lane's live chain as `[(route, since)]`, head first; `pool` maps a route to the planner's candidate row
    for this lane. A live member missing from `picked`:
      * leaves when it is not in `pool` or `dead_why(row)` gives a reason - removals apply at once;
      * leaves when `picked` has no newcomer for its place (the chain only got shorter: the running proxy applies a
        dropped link by itself, no restart);
      * is replaced when the best newcomer `beats` it (margin) and it has served the dwell;
      * otherwise is held: it takes back the slot of the weakest newcomer behind the head. The head slot is the live head's
        alone: only the live head (the first of `live`) takes back a newcomer's head slot. A held fallback that took it decided the
        head by a member's dwell, out of sight of the head hold: measured 2026-11-01 on one gateway, a fallback rated 17.5 (under
        `strong`'s floor of 70) that entered the lane hours before took the slot of the only newcomer, the proposed head rated 78.2,
        and the live head - over the lane's head bound - was then compared with it and stayed.

    `lead(chain)` is the lane's head hold (`stability.hold_head`): the chain with the live head kept in front or the challenger
    leading. It runs once - at the end, or first when a held fallback's only slot would be the proposed head: the head is then
    decided between the newcomer and the live head, a newcomer that does not lead is a fallback's slot, and with no slot behind
    the head left the held fallback leaves. Without `lead` (a lane with no head hold) the head is the proposal's.

    `spent(row)` says a member's allowance is used up until a reset (not dead: `dead_why` gives no reason for it). Such a member
    stays listed in its old place, never as the head, and takes the slot of the weakest newcomer only while the lane has an
    unspent live member; a lane with none keeps its newcomers - a substitute is added only then, and serves the dwell like any
    member. Taking it out and bringing it back after the reset was two restarts for nothing.

    `head_ok(row)` False says the live head may not lead any more (`stability.may_lead`: under the floor, over the head bound, ...):
    holding it must not put it back at the head for the dwell. It is held like a fallback - a slot behind the head, or it leaves.
    """
    live_routes = {route for route, _since in live}
    chosen = {route_of(row) for row in picked}
    out = list(picked)
    newcomers = [row for row in picked if route_of(row) not in live_routes]
    stays, led = [], False
    for place, (route, since) in enumerate(live):
        if route in chosen:
            continue
        row = pool.get(route)
        why = "it is in no candidate list of this lane any more" if row is None else dead_why(row)
        if why:
            say("%s leaves - %s" % (route[:50], why))
            continue
        if spent is not None and spent(row):
            stays.append((place, route, row))
            continue
        if not newcomers:
            say("%s leaves - the chain is shorter and nothing takes its place" % route[:50])
            continue
        better = beats(newcomers[0], row)
        if better and dwell_over(since, now, rules):
            say("%s is replaced by %s - %s" % (route[:50], route_of(newcomers.pop(0))[:50], better))
            continue
        if place == 0 and (head_ok is None or head_ok(row)):
            weakest = newcomers.pop()
        else:
            slots = [item for item in newcomers if item is not out[0]]
            if not slots and place and lead is not None and not led:     # the head first: a newcomer that does not lead is a fallback's slot
                out, led = lead(out), True
                slots = [item for item in newcomers if item is not out[0]]
            if not slots:
                say("%s leaves - the only slot held for it is the head, %s" % (
                    route[:50], "and it may not lead" if place == 0 else "and %s leads" % route_of(out[0])[:50]))
                continue
            weakest = slots[-1]
            newcomers[:] = [item for item in newcomers if item is not weakest]
        out[next(i for i, item in enumerate(out) if item is weakest)] = row
        say("%s stays in place of %s - %s" % (
            route[:50], route_of(weakest)[:50],
            "the challenger is not %.1f points better" % rules["margin"] if not better
            else "it entered the lane less than %.0f h ago" % rules["dwell_hours"]))
    floor = 1                                              # after the head, and after the spent members put back before it
    for place, route, row in stays:
        if newcomers and any(route_of(item) in live_routes and not spent(item) for item in out):
            weakest = newcomers.pop()
            out = [item for item in out if item is not weakest]
            swap = " in place of %s" % route_of(weakest)[:50]
        else:
            swap = ""
        at = min(max(place, floor), len(out))
        out.insert(at, row)
        floor = at + 1
        say("%s stays%s - its allowance is used up until a reset that restores it by itself" % (route[:50], swap))
    return out if led or lead is None else lead(out)
