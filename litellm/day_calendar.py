# -*- coding: utf-8 -*-
"""The calendar arithmetic of a provider's day, with no project import: the part of `day_window` that needs no registry.

`day_window` answers "which zone does this provider count its day in" from the registry (`provider_map`), then asks this module for the
window and the date. The two halves are apart because `gateway_store` needs a date key (the restart counter) and `provider_map` needs
`gateway_store`, so one module that did both was a ring (measured 2026-11-21: `gateway_store` -> `day_window` -> `provider_map` ->
`gateway_store`, all three imported inside functions). Everything here takes the zone as an argument; `day_window` re-exports it all, and
it is still `day_window` that every other file asks (rule 11, `tests/day-boundary-scan.py`).

  * `window_in(zone, now, at)`  `(start, end)` epochs of the day of `now` in an IANA zone (None = UTC); DST-safe, a day is 23, 24 or 25 h;
                                `at` (`HH:MM`) is a day that starts at that clock instead of midnight; the zone `rolling:<hours>` is a
                                rolling window: the last `<hours>` up to the next `<hours>`;
  * `key_in(zone, now, at)`     the date of `now` in that zone as `YYYY-MM-DD`;
  * `day_after(key)`            the next date of a dated record;
  * `zone_known(zone)`          whether the window can be computed (an IANA name the tz database reads, or `rolling:<hours>`);
  * `since_sql(epoch)`          a spend-log bound that is read as naive UTC.

A zone that cannot be read (no tz database, a typo in a registry overlay) is the UTC day: the old behaviour, never a crash.
"""
import datetime

DAY = 86400.0
UTC = datetime.timezone.utc


def _tz(zone):
    """The tzinfo of an IANA name, or UTC when there is none or it cannot be read."""
    if not zone:
        return UTC
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(str(zone))
    except Exception:                                          # noqa: BLE001 - no tz database, an unknown name: the UTC day
        return UTC


ROLLING = "rolling:"


def _rolling_hours(zone):
    """Hours of a `rolling:<hours>` window spec, else None (an IANA name, or nothing)."""
    if not isinstance(zone, str) or not zone.startswith(ROLLING):
        return None
    try:
        hours = float(zone[len(ROLLING):])
    except ValueError:
        return None
    return hours if hours > 0 else None


def _clock(at):
    """`(hour, minute)` of an `HH:MM` day-start clock; midnight when it is none or unreadable."""
    try:
        hour, minute = (int(part) for part in str(at).split(":")[:2])
        return (hour, minute) if 0 <= hour < 24 and 0 <= minute < 60 else (0, 0)
    except (TypeError, ValueError):
        return 0, 0


def zone_known(zone):
    """True when `zone` names a window this module can compute: an IANA name the tz database reads, or `rolling:<hours>`. (`window_in`
    reads anything else as UTC; a caller that must not guess - a refill clock whose zone is unknown has no clock - asks first.)"""
    if _rolling_hours(zone):
        return True
    if not zone or not isinstance(zone, str):
        return False
    try:
        import zoneinfo
        zoneinfo.ZoneInfo(zone)
    except Exception:                                          # noqa: BLE001 - no tz database, an unknown name
        return False
    return True


def window_in(zone, now, at=None):
    """`(start, end)` epochs of the day `now` falls in, in the IANA zone `zone` (None or unreadable = UTC).

    Midnight is found on the local calendar (the date, then the next date), never by adding 86400 s: the day a clock goes
    forward is 23 h and the day it goes back is 25 h. `at` (`HH:MM`, local) moves the start of the day from midnight to that clock.
    A `rolling:<hours>` zone has no calendar: the window is the last `<hours>` up to the next `<hours>` (everything counted at `now` has
    left it by its end)."""
    now = float(now)
    hours = _rolling_hours(zone)
    if hours:
        return now - hours * 3600.0, now + hours * 3600.0
    tz = _tz(zone)
    hour, minute = _clock(at)
    first = datetime.datetime.fromtimestamp(now, tz).date()

    def opens(date):
        return datetime.datetime(date.year, date.month, date.day, hour, minute, tzinfo=tz).timestamp()
    if opens(first) > now:                                   # before today's start clock: still in the day that opened yesterday
        first -= datetime.timedelta(days=1)
    return opens(first), opens(first + datetime.timedelta(days=1))

def key_in(zone, now, at=None):
    """`day_key` for an IANA zone given directly (None = UTC; a `rolling:` zone has no calendar and reads as UTC). With `at` the date of the
    day that opened at that clock, so the hours before it still belong to yesterday's date."""
    tz = _tz(zone)
    instant = window_in(zone, now, at)[0] if at and not _rolling_hours(zone) else float(now)
    return datetime.datetime.fromtimestamp(instant, tz).date().isoformat()


def day_after(key):
    """The date after an ISO date (`YYYY-MM-DD`): when a daily allowance counted under `key` is renewed. A date is a label of the
    provider's own calendar, so the next one is a plain calendar step, whatever the length of the day between them."""
    first = datetime.date.fromisoformat(str(key)[:10])
    return (first + datetime.timedelta(days=1)).isoformat()

def since_sql(epoch):
    """A spend-log lower bound for `epoch`: `startTime` is naive UTC, and a `timestamp` compared with a `timestamptz` is read in the
    SESSION's zone (measured: +03 on the gateway's database, so the bound sat three hours late)."""
    return "(to_timestamp(%d) AT TIME ZONE 'UTC')" % int(epoch)
