# -*- coding: utf-8 -*-
"""The day a provider counts its daily allowance in - ONE helper for every counter and every reset.

A provider's "day" does not start at 00:00 UTC for everyone. Google's AI Studio says «Requests per day (RPD) quotas reset at midnight
Pacific time» (https://ai.google.dev/gemini-api/docs/rate-limits); the spend log, the quota gate and the planner counted from 00:00
UTC, so the calls made between 00:00 UTC and Pacific midnight were counted against a day they did not belong to. Measured on one
gateway 2026-10-20: 34 calls to one model counted "today" (170% of its 20 a day) while 21 of them were in the provider's day.

The zone is DATA: the registry entry's `adapter.day_zone` (an IANA name; absent = UTC, the default), with the page that says so in
the entry's `source`. Nothing here names a provider.

  * `window_in(zone, now, at)` `(start, end)` epochs of the day of `now` in an IANA zone (None = UTC); DST-safe, a day is 23, 24 or 25 h;
                              `at` (`HH:MM`) is a day that starts at that clock instead of midnight (a credit refill clock);
                              the zone `rolling:<hours>` is a rolling window: the last `<hours>` up to the next `<hours>`;
  * `day_window(provider, now)` the same for the zone of the registry entry `provider` names (a basket, id, host or route);
  * `day_key(provider, now)`  the provider's local date as `YYYY-MM-DD` (what a dated record means by "today");
  * `day_after(key)`, `starts_at(provider, key)`, `arrived(provider, key, now)`  the date arithmetic of a dated record (a pause that
                              lasts "until 2026-10-26", a ban that lifts "the day after"): the next date, the epoch a date starts at
                              in the provider's zone, and whether the provider's own calendar has reached it;
  * `next_reset(providers, now)` the earliest end of the days of several providers (what a pause that waits for any of them ends at);
  * `since_sql(epoch)`        a spend-log bound: `startTime` is naive UTC and the database session is not UTC, so a bare
                              `to_timestamp()` comparison shifts the bound by the session's offset;
  * `by_day(fetch, provider_of, now)` run a spend-log query once per distinct day start and keep, per row, the run of its own provider.

A zone that cannot be read (no tz database, a typo in a registry overlay) is the UTC day: the old behaviour, never a crash.
"""
import datetime
import os
import sys

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
# The zone arithmetic (no registry in it) is `day_calendar`'s, so that `gateway_store` can have a date key without importing this module; it is
# re-exported here: every other file asks `day_window`.
from day_calendar import (DAY, ROLLING, UTC, _clock, _rolling_hours, _tz, day_after, key_in, since_sql,   # noqa: E402,F401
                          window_in, zone_known)


def zone_of(provider):
    """The registry's `adapter.day_zone` of the entry `provider` names (a name the registry resolves, or the entry itself, a dict); None (UTC)
    when it states none or the registry cannot be read."""
    if not provider:
        return None
    try:
        if isinstance(provider, dict):
            adapter = provider.get("adapter")
            zone = adapter.get("day_zone") if isinstance(adapter, dict) else None
        else:
            import provider_map
            zone = provider_map.adapter(provider).get("day_zone")
    except Exception:                                          # noqa: BLE001 - no registry: every day is the UTC day
        return None
    return str(zone) if zone else None


def day_window(provider, now):
    """`(start, end)` epochs of the provider's current day: where its allowance counts from and when it is renewed."""
    return window_in(zone_of(provider), now)


def day_key(provider, now):
    """The provider's local date for `now` as `YYYY-MM-DD`."""
    return datetime.datetime.fromtimestamp(float(now), _tz(zone_of(provider))).date().isoformat()


def starts_at(provider, key):
    """Epoch the provider's local date `key` begins at (00:00 of that date in its zone; UTC for none)."""
    first = datetime.date.fromisoformat(str(key)[:10])
    return datetime.datetime(first.year, first.month, first.day, tzinfo=_tz(zone_of(provider))).timestamp()


def arrived(provider, key, now):
    """True when the provider's own calendar has reached the date `key`: a pause that lasts "until `key`" is over."""
    return day_key(provider, now) >= str(key)[:10]


def next_reset(providers, now):
    """Epoch the first of `providers` (names the registry resolves; none = the UTC day) is renewed: what a pause that waits for ANY of
    them to answer again ends at."""
    ends = [day_window(name, now)[1] for name in providers or ()]
    return min(ends) if ends else window_in(None, now)[1]


def label(provider, now):
    """What a person reads of the boundary: `00:00 <zone> (07:00 UTC)`, or `00:00 UTC` for the default."""
    zone = zone_of(provider)
    if not zone:
        return "00:00 UTC"
    end = window_in(zone, now)[1]
    return "00:00 %s (%s UTC)" % (zone, datetime.datetime.fromtimestamp(end, UTC).strftime("%H:%M"))


def by_day(fetch, provider_of, now):
    """Rows of a spend-log query counted in each row's OWN provider's day.

    `fetch(since_epoch)` runs the query for one day start and returns its rows (dicts); `provider_of(row)` names the provider of a
    row (any name the registry resolves, or None = UTC). The query runs once per distinct day start among `zones()` (two on a
    host whose registry names one zone), and from each run a row is kept only when its provider's day starts there. Returns
    `(rows, ok)`: `ok` is False when any run could not be read (a run returns None for that), and the rows of the runs that were."""
    starts = {}
    for zone in zones():
        starts.setdefault(window_in(zone, now)[0], zone)
    rows, ok = [], True
    for start in sorted(starts):
        got = fetch(start)
        if got is None:
            ok = False
            continue
        for row in got:
            if day_window(provider_of(row), now)[0] == start:
                rows.append(row)
    return rows, ok


def zones():
    """Every distinct day zone the registry names, with None (UTC) always in: the day starts a counter has to query."""
    out = {None}
    try:
        import provider_map
        for entry in provider_map.load().entries:
            zone = zone_of(entry)
            if zone:
                out.add(zone)
    except Exception:                                          # noqa: BLE001
        pass
    return out
