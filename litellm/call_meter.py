# -*- coding: utf-8 -*-
"""The calls the proxy has started, counted per account key and per (key, model), and the calls in flight per (key, model): the counter the gateway's holds read.

Why it exists. LiteLLM's per-deployment `rpm` counts each deployment on its own, so five lanes on one key whose provider allows 10 requests a minute can
send 50 (measured on one gateway, 2026-10-19..20: a key documented at 10 a minute served six lanes and reached 11 in a clock minute and 12 in a sliding 60 s,
while the planner printed "lanes uncapped" for it). A limit that belongs to the ACCOUNT has to be counted at the account, across every deployment that
carries the key. The same counter answers a model's own limit: one model of a key answered 429 at a median of 3 calls a minute while its account allowed 40, so
what that model may be sent is a figure of its own - calls a minute, or calls in flight - learned from its 429s (`model_throttle`) and held here.

A sliding window of call starts per key and per (key, model), and the starts of the calls not yet ended. Pure and in memory (a restart forgets it, which fails
open: nothing is held until the calls are counted again). It knows no provider and no model: what a key or a model may be sent comes in as `caps` from
`pool_limits` - `account_rpm` (calls a minute the key may start) and `rpm` / `concurrency` (what one model of the key may be sent), each with the sentence
(`account_why`, `model_why`) that ends up in the hold's reason - and a caller (`quota_gate`) turns a block into a hold. Stdlib only.

The DAY (`caps["day"]`, `pool_limits.day_cap`): a model whose 429s taught the gateway a per-day request limit is counted in its provider's day, and the
calls of that day are PACED. Measured 2026-10-28..11-04 on one gateway: a free account whose models allow 20 requests a day each spent them by the early
afternoon (UTC) and answered 82-96 % of what it was sent at 13-15 UTC with a 429 - every one a round trip and, for a room, a fall to the next link. The
day's calls are spread over the day instead: by any moment the model may have been sent `burst` calls plus the share of its limit that the elapsed part
of the day stands for (`day_next`), and once the limit is reached it is held until the day ends. Only a model whose day WOULD run out is paced: one
that used its whole day today or on one of the SCARCE_DAYS before (`scarce`); any other is only held at its limit. With `pace` off only that last rule
holds (the model is held once its day's limit is used - what a parked model was before, without the re-plan). The day's count, and the last day the
model used whole, survive a restart of the proxy through the holds file (`days`, `restore_days`).
"""
import collections
import threading
import time

WINDOW = 60.0              # the provider's minute
GUARD = 1.0                # a call that left us at 60.0 s may reach the provider a moment before one that left at 0.0 s: count each a second longer
PEAK_HOURS = 24            # the peak is the busiest minute of this many hours
INFLIGHT_MAX = 600.0       # a call whose end was never seen (a cancelled request) stops counting as in flight after this long
LOAD_CAP = 12              # a load reading above this is counted as this one
LOAD_KEEP = 2000           # calls counted in a model's load before every count is halved: the load is what the model carried lately
RESERVE_TTL = 8.0          # a place the filter held for a call that never started (the request went elsewhere) is given back after this long
POLL = 2.0                 # a block with no known end (a model at its concurrency: a call in flight ends when it ends) is looked at again after this
ACCOUNT = "*"              # the model name a hold on the whole key carries
SCARCE_DAYS = 2            # a model that used its whole day within this many days before today is paced today (`scarce`)

Block = collections.namedtuple("Block", "key model until why kind")

_LOCK = threading.RLock()
_STARTS = {}               # (key, model | ACCOUNT) -> deque of the start epochs still inside the window
_FLIGHT = {}               # (key, model) -> deque of the start epochs of calls not yet ended
_ACCOUNTS = {}             # key -> (limit, why) the key was last held to
_POOLS = {}                # (key, model) -> {"rpm", "concurrency", "why"} the model was last held to
_PEAKS = {}                # key -> {hour -> busiest 60 s count seen in it}
_LOAD = {}                 # (key, model) -> what the model carried when each call was sent, and when one was refused (see `load`)
_PENDING = {}              # (key, model | ACCOUNT) -> deque of the stamps of places held for calls the filter let through and that have not started yet
_HELD = collections.Counter()   # key -> calls the counter kept off the provider (refused or filtered out), since the proxy started
_DAY = {}                  # (key, model) -> [start, end, calls started] of the model's provider day
_SINCE = [time.time()]


def reset():
    """Forget everything (a test, or a proxy that starts again)."""
    with _LOCK:
        for table in (_STARTS, _FLIGHT, _ACCOUNTS, _POOLS, _PEAKS, _LOAD, _PENDING, _HELD, _DAY):
            table.clear()
        _SINCE[0] = time.time()


def _recent(name, now):
    rows = _STARTS.get(name)
    if rows is None:
        return ()
    while rows and now - rows[0] >= WINDOW + GUARD:
        rows.popleft()
    return rows


def calls(key, model, now):
    """How many calls started under (`key`, `model`) in the last 60 s; `ACCOUNT` as the model counts the whole key."""
    with _LOCK:
        _expire(now)
        return sum(1 for stamp in _recent((key, model), now) if now - stamp < WINDOW)


def in_flight(key, model, now):
    """How many calls under (`key`, `model`) have started and not ended."""
    with _LOCK:
        rows = _FLIGHT.get((key, model))
        while rows and now - rows[0] >= INFLIGHT_MAX:
            rows.popleft()
        return len(rows or ())


def _free_at(name, limit, now):
    """The epoch the window under `name` holds fewer than `limit` calls again, or None when it holds fewer now."""
    rows = _recent(name, now)
    if not limit or len(rows) < limit:
        return None
    return rows[len(rows) - limit] + WINDOW + GUARD


def blocked(key, model, caps, now):
    """The `Block` that keeps a call to (`key`, `model`) from being sent now, else None. Reads only: nothing is counted.
    The account's limit is looked at first (every lane shares it), then the model's own."""
    caps = caps or {}
    with _LOCK:
        _expire(now)
        until = _free_at((key, ACCOUNT), caps.get("account_rpm"), now)
        if until is not None:
            return Block(key, ACCOUNT, until, caps.get("account_why") or "account limit of %s a minute" % caps["account_rpm"], "account")
        until = _free_at((key, model), caps.get("rpm"), now)
        if until is not None:
            return Block(key, model, until, caps.get("model_why") or "model limit of %s a minute" % caps["rpm"], "model")
        limit = caps.get("concurrency")
        if limit and in_flight(key, model, now) >= limit:
            return Block(key, model, now + POLL, caps.get("model_why") or "model limit of %s in flight" % limit, "model")
        day = caps.get("day")
        if day and day["start"] <= now < day["end"]:
            used = day_used(key, model, day, now)
            until = day_next(dict(day, pace=bool(day.get("pace")) and scarce(key, model, day)), used, now)
            if until is not None:
                return Block(key, model, until, _day_why(day, used, until), "day")
    return None


def scarce(key, model, day):
    """True when (`key`, `model`) used its whole day on this day or one of the SCARCE_DAYS before it: its day WOULD run out before it resets, so it is
    paced. A model that never used its day is only held at its limit - measured on the same week, an account with a learned 1000 a day answered 99.6 % of
    what it was sent, and pacing its bursts would have sent 535 room calls to another link for nothing."""
    with _LOCK:
        row = _DAY.get((key, model))
        ran_out = float(row[3]) if row and len(row) > 3 and row[3] else 0.0
        return ran_out >= day["start"] - SCARCE_DAYS * 86400.0 - 7200.0      # two hours of slack: a day is 23 to 25 hours long


def day_next(day, used, now):
    """The epoch the day `day` (`{"limit", "start", "end", "pace", "burst"}`) lets the call after `used` go, None when it may go now. The limit used is
    held to the end of the day; paced, `burst` calls plus the elapsed share of the day's limit may have gone by `now`."""
    limit, start, end = day["limit"], day["start"], day["end"]
    if used >= limit:
        return end
    if not day.get("pace"):
        return None
    burst = max(1, int(day.get("burst") or 1))
    span = max(1.0, end - start)
    if used + 1 <= burst + limit * (now - start) / span:
        return None
    return min(end, start + (used + 1 - burst) * span / limit)


def _day_why(day, used, until):
    if used >= day["limit"]:
        return "the day's %d calls are used (a per-day limit its 429s named), held until the day ends" % day["limit"]
    return "day pace: %d of %d calls used, the next one at %s" % (used, day["limit"], time.strftime("%H:%M UTC", time.gmtime(until)))


def day_used(key, model, day, now):
    """The calls of (`key`, `model`) started in the day `day`, and the places the filter holds for it."""
    with _LOCK:
        row = _DAY.get((key, model))
        used = row[2] if row and row[0] == day["start"] else 0
        return used + len(_PENDING.get((key, model)) or ())


def _count_day(key, model, now):
    day = (_POOLS.get((key, model)) or {}).get("day")
    if not day or not day["start"] <= now < day["end"]:
        return
    row = _DAY.get((key, model))
    if row and row[0] > day["start"]:
        return                                                  # a call of the day before, counted late: that day is over
    if not row or row[0] != day["start"]:
        row = _DAY[(key, model)] = [day["start"], day["end"], 0, row[3] if row else 0]      # a new day: the count starts again, the last day it ran out stays
    row[2] += 1
    if row[2] >= day["limit"]:
        row[3] = day["start"]


def days(now):
    """`{"key|model": [start, end, calls, the start of the last day it used whole]}` of the days running or ended within SCARCE_DAYS: what the holds
    file carries over a restart of the proxy."""
    with _LOCK:
        return {"%s|%s" % name: list(row) for name, row in sorted(_DAY.items()) if now < row[1] + SCARCE_DAYS * 86400.0}


def restore_days(rows, now):
    """Take back what `days` published (the proxy restarted): a count of the same day already larger here stands, and so does a later day here."""
    with _LOCK:
        for name, row in (rows or {}).items():
            try:
                key, model = str(name).split("|", 1)
                start, end, used = float(row[0]), float(row[1]), int(row[2])
                ran_out = float(row[3]) if len(row) > 3 and row[3] else 0
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            mine = _DAY.get((key, model))
            if now >= end + SCARCE_DAYS * 86400.0 or (mine and (mine[0] > start or (mine[0] == start and mine[2] >= used))):
                continue
            _DAY[(key, model)] = [start, end, used, max(ran_out, float(mine[3]) if mine and mine[3] else 0)]


def _discard(name, stamp):
    rows = _STARTS.get(name)
    if rows:
        try:
            rows.remove(stamp)
        except ValueError:
            pass


def _expire(now):
    """Give back the places held for calls that never started."""
    for (key, model), held in _PENDING.items():
        while held and now - held[0] >= RESERVE_TTL:
            stamp = held.popleft()
            _discard((key, ACCOUNT), stamp)
            if model != ACCOUNT:
                _discard((key, model), stamp)


def reserve(key, model, caps, now):
    """The check and a place in one step, for the filter: return the `Block` when (`key`, `model`) is held now, else count the call it lets through on the
    key (and on `model`, unless `model` is ACCOUNT: the candidate list had several models of the key) and return None. `start` takes the place back when the
    call really starts, `_expire` gives it back after RESERVE_TTL when it never does. Between the filter and the start the router awaits, so without the
    place five requests that all saw a key with one place left would all be sent."""
    with _LOCK:
        _expire(now)
        see(key, model, caps)
        found = blocked(key, model, caps, now)
        if found is not None:
            return found
        _STARTS.setdefault((key, ACCOUNT), collections.deque()).append(now)
        if model != ACCOUNT:
            _STARTS.setdefault((key, model), collections.deque()).append(now)
        _PENDING.setdefault((key, model), collections.deque()).append(now)
    return None


def start(key, model, now):
    """Count one call that is being sent: on the key, on the model, in flight; and the busiest minute the key has made."""
    with _LOCK:
        _expire(now)
        taken = _PENDING.get((key, model))
        if taken:                                   # the filter already counted this call on the key and the model
            taken.popleft()
        else:
            account = _PENDING.get((key, ACCOUNT))
            if account:                             # it counted the call on the key only (the models of the candidate list were not told apart)
                account.popleft()
            else:
                _STARTS.setdefault((key, ACCOUNT), collections.deque()).append(now)
            _STARTS.setdefault((key, model), collections.deque()).append(now)
        _FLIGHT.setdefault((key, model), collections.deque()).append(now)
        _count_day(key, model, now)
        _count_load(key, model, in_flight(key, model, now), calls(key, model, now))
        busiest = calls(key, ACCOUNT, now)
        hours = _PEAKS.setdefault(key, {})
        hour = int(now // 3600)
        if busiest > hours.get(hour, 0):
            hours[hour] = busiest
            for old in [h for h in hours if h <= hour - PEAK_HOURS]:
                del hours[old]


def _new_load():
    return {"n": 0, "flight": collections.Counter(), "calls": collections.Counter(),
            "refused": {"n": 0, "flight": collections.Counter(), "calls": collections.Counter()}}


def _count_load(key, model, flight, recent):
    """Count one call sent under (`key`, `model`) with the readings it was sent at: the calls in flight and the calls of the last 60 s, itself included."""
    row = _LOAD.setdefault((key, model), _new_load())
    row["n"] += 1
    row["flight"][min(flight, LOAD_CAP)] += 1
    row["calls"][min(recent, LOAD_CAP)] += 1
    if row["n"] > LOAD_KEEP:
        row["n"] //= 2
        for counts in (row["flight"], row["calls"], row["refused"]["flight"], row["refused"]["calls"]):
            for reading in list(counts):
                counts[reading] //= 2
        row["refused"]["n"] //= 2


def refused(key, model, flight, recent):
    """A 429 refused a call of (`key`, `model`) that carried `flight` calls in flight and `recent` calls of the last 60 s (itself included)."""
    with _LOCK:
        row = _LOAD.setdefault((key, model), _new_load())
        row["refused"]["n"] += 1
        row["refused"]["flight"][min(flight, LOAD_CAP)] += 1
        row["refused"]["calls"][min(recent, LOAD_CAP)] += 1


def load(key, model):
    """What (`key`, `model`) has carried since the proxy started, as plain counts: `{"n": calls sent, "flight": {reading: calls}, "calls": {reading: calls},
    "refused": {"n", "flight", "calls"}}` - each call counted once at the readings it was sent at, each 429 once at the readings it refused. The contrast a
    limit read from the refusals has to survive: a limit that is real refuses what carries more, and answers what carries no more."""
    with _LOCK:
        row = _LOAD.get((key, model)) or _new_load()
        return {"n": row["n"], "flight": dict(row["flight"]), "calls": dict(row["calls"]),
                "refused": {"n": row["refused"]["n"], "flight": dict(row["refused"]["flight"]), "calls": dict(row["refused"]["calls"])}}


def finished(key, model, now):
    """A call under (`key`, `model`) ended, answered or failed: the oldest call still in flight is the one that did."""
    with _LOCK:
        in_flight(key, model, now)                  # forgets the calls whose end was never seen
        rows = _FLIGHT.get((key, model))
        if rows:
            rows.popleft()


def sample(key, model, now):
    """`(calls in flight, calls started in the last 60 s)` under (`key`, `model`), the call that is being read included: what a 429 is recorded with."""
    return in_flight(key, model, now), calls(key, model, now)


def see(key, model, caps):
    """Remember the limits a caller saw for (`key`, `model`), so a hold can be listed before the next call is counted."""
    caps = caps or {}
    with _LOCK:
        if caps.get("account_rpm"):
            _ACCOUNTS[key] = (caps["account_rpm"], caps.get("account_why") or "")
        else:
            _ACCOUNTS.pop(key, None)                # the limit lapsed: nothing is held any more
        if caps.get("rpm") or caps.get("concurrency") or caps.get("day"):
            _POOLS[(key, model)] = {"rpm": caps.get("rpm"), "concurrency": caps.get("concurrency"), "why": caps.get("model_why") or "",
                                    "day": caps.get("day")}
        else:
            _POOLS.pop((key, model), None)


def admit(key, model, caps, now):
    """Count the call and return None when it may be sent; the `Block` (and nothing counted) when it may not. One step under one lock:
    the check and the count cannot be split by another request."""
    with _LOCK:
        see(key, model, caps)
        found = blocked(key, model, caps, now)
        if found is not None:
            _HELD[key] += 1
            return found
        start(key, model, now)
    return None


def note_held(key):
    """The counter kept a call off `key` without counting it (a deployment filtered out of a candidate list)."""
    with _LOCK:
        _HELD[key] += 1


def holds(now):
    """Every `Block` in force now: the accounts that are at their limit and the models at their own."""
    with _LOCK:
        found = [blocked(key, ACCOUNT, {"account_rpm": limit, "account_why": why}, now) for key, (limit, why) in sorted(_ACCOUNTS.items())]
        found += [blocked(key, model, {"rpm": row["rpm"], "concurrency": row["concurrency"], "model_why": row["why"], "day": row.get("day")}, now)
                  for (key, model), row in sorted(_POOLS.items())]
    return [block for block in found if block]


def peak(key, now):
    """The busiest 60 s count of `key` in the last PEAK_HOURS, 0 when it was never counted."""
    with _LOCK:
        hour = int(now // 3600)
        return max([n for h, n in (_PEAKS.get(key) or {}).items() if h > hour - PEAK_HOURS] or [0])


def snapshot(now):
    """What the counter knows, for the file the scripts outside the proxy read: per key its limit, its calls in the last minute, its peak and
    the calls it kept off the provider since the proxy started. Names only, never a key."""
    with _LOCK:
        keys = sorted(set(_ACCOUNTS) | set(_PEAKS))
        return {key: {"limit": (_ACCOUNTS.get(key) or (None, ""))[0], "why": (_ACCOUNTS.get(key) or (None, ""))[1],
                      "calls": calls(key, ACCOUNT, now), "peak": peak(key, now), "held": int(_HELD.get(key, 0)), "since": round(_SINCE[0], 1)}
                for key in keys}
