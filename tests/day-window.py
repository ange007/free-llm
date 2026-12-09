# -*- coding: utf-8 -*-
"""A provider's day starts where the PROVIDER says, not at 00:00 UTC - and every counter and every reset reads it from one helper.

Measured on a gateway 2026-10-20: the panel read «170 % of the daily quota» for a model whose provider allows 20 requests a day and had
served 21 in its own day. The provider's day starts at midnight Pacific time (registry `adapter.day_zone`); the gateway counted from
00:00 UTC, so 13 calls made between 00:00 UTC and Pacific midnight (the 07:00 UTC of that date) were counted against the next day.

Plain assertions, no pytest, no litellm, no database, no network: `python3 tests/day-window.py`. The spend log is a list of timestamps; the
provider is whichever registry entry names a `day_zone`, and the control is one that names none - nothing here names a provider.

  1. the helper: 03:00 UTC belongs to the previous day of a western zone; the days a clock changes are 23 and 25 hours; the default is UTC;
     an unreadable zone is UTC; windows tile,
  2. the registry: a zone is data, with the page that says so beside it; a provider that names none is the UTC day,
  3. the spend-log counters (`by_day`, `model-daily-cap`, `model-usage-json`'s percent, `quota-watch`'s counted windows) count each provider
     in its own day, and the panel percent of the evidence case falls from the UTC reading to the true share,
  4. the resets (`quota_gate`'s hold until the day's end, `quota_state.calendar_*`) follow the same helper,
  5. no spend-log query counts the UTC day by itself any more.
"""
import ast
import atexit
import datetime
import importlib.machinery
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = tempfile.mkdtemp(prefix="day-window-")
atexit.register(shutil.rmtree, os.environ["QUOTA_GATE_DIR"], ignore_errors=True)
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has

import day_window                                            # noqa: E402
import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402
import quota_state as qs                                     # noqa: E402

UTC = datetime.timezone.utc
PT = "America/Los_Angeles"


def check(claim, ok, detail=""):
    print("  %-96s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


def at(year, month, day, hour=0, minute=0, second=0):
    """Epoch of a UTC wall-clock time."""
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp()


def stamp(epoch):
    return datetime.datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M")


def tool(name, module):
    path = os.path.join(ROOT, "litellm", name)
    spec = importlib.util.spec_from_file_location(module, path, loader=importlib.machinery.SourceFileLoader(module, path))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


# ------------------------------------------------------------------------------------------------ 1. the helper
print("1. the helper")
start, end = day_window.window_in(PT, at(2026, 10, 20, 3, 0))
check("a call at 03:00 UTC belongs to the PREVIOUS Pacific day (2026-10-19 07:00 UTC .. 2026-10-20 07:00 UTC)",
      (stamp(start), stamp(end)) == ("2026-10-19 07:00", "2026-10-20 07:00"), "%s .. %s" % (stamp(start), stamp(end)))
check("...and a call at 08:00 UTC is in the next one", day_window.window_in(PT, at(2026, 10, 20, 8, 0))[0] == end)
check("the boundary belongs to the day it opens (07:00:00 is the new day, 06:59:59 the old one)",
      day_window.window_in(PT, end)[0] == end and day_window.window_in(PT, end - 1)[1] == end)

s, e = day_window.window_in(PT, at(2026, 3, 8, 20, 0))
check("the day the clock goes FORWARD (2026-03-08) is 23 hours: 08:00 UTC .. 07:00 UTC", (stamp(s), stamp(e), (e - s) / 3600.0) == ("2026-03-08 08:00", "2026-03-09 07:00", 23.0),
      "%s .. %s" % (stamp(s), stamp(e)))
s, e = day_window.window_in(PT, at(2026, 11, 1, 20, 0))
check("the day the clock goes BACK (2026-11-01) is 25 hours: 07:00 UTC .. 08:00 UTC", (stamp(s), stamp(e), (e - s) / 3600.0) == ("2026-11-01 07:00", "2026-11-02 08:00", 25.0),
      "%s .. %s" % (stamp(s), stamp(e)))
s, e = day_window.window_in(PT, at(2026, 3, 8, 9, 30))
check("a moment after the forward change (01:30 PST... 02:30 PDT does not exist) is still inside the 23-hour day", stamp(s) == "2026-03-08 08:00" and s <= at(2026, 3, 8, 9, 30) < e)

tiled = True
t = at(2026, 2, 20)
while t < at(2026, 12, 1):
    for zone in (PT, "Asia/Kolkata", "Europe/Helsinki", None):
        s, e = day_window.window_in(zone, t)
        tiled = tiled and s <= t < e and day_window.window_in(zone, e)[0] == e and day_window.window_in(zone, s - 1)[1] == s and 23 * 3600 <= e - s <= 25 * 3600
    t += 3600 * 5 + 17 * 60
check("windows tile (every instant is inside its own, the next opens where it ends) for four zones, February to December", tiled)
s, e = day_window.window_in("Asia/Kolkata", at(2026, 10, 20, 3, 0))
check("a half-hour zone works: 03:00 UTC is 08:30 IST, the day opened 2026-10-19 18:30 UTC", stamp(s) == "2026-10-19 18:30" and stamp(e) == "2026-10-20 18:30")

s, e = day_window.window_in(None, at(2026, 10, 20, 3, 0))
check("the default is UTC (no zone: 00:00 UTC .. 00:00 UTC)", (stamp(s), stamp(e)) == ("2026-10-20 00:00", "2026-10-21 00:00"))
check("an unreadable zone is the UTC day, never a crash", day_window.window_in("Not/AZone", at(2026, 10, 20, 3, 0)) == (s, e))
check("day_key follows the zone: 03:00 UTC is 2026-10-19 in Pacific, 2026-10-20 by default",
      day_window.key_in(PT, at(2026, 10, 20, 3, 0)) == "2026-10-19" and day_window.key_in(None, at(2026, 10, 20, 3, 0)) == "2026-10-20")
check("the spend-log bound is read as naive UTC (a bare to_timestamp() is shifted by the session's offset)",
      day_window.since_sql(at(2026, 10, 20)) == "(to_timestamp(%d) AT TIME ZONE 'UTC')" % at(2026, 10, 20))

# ------------------------------------------------------------------------------------------------ 2. the registry
print("2. the registry")
entries = provider_map.load().entries
zoned = [e for e in entries if isinstance(e.get("adapter"), dict) and e["adapter"].get("day_zone")]
check("a provider names a day zone in its registry entry", bool(zoned))
import zoneinfo                                              # noqa: E402
check("every day zone is an IANA name the tz database reads", all(zoneinfo.ZoneInfo(e["adapter"]["day_zone"]) for e in zoned))
check("every day zone cites the page that says so (`adapter.day_zone_source`, an address and the sentence)",
      all(re.search(r"https?://", str(e["adapter"].get("day_zone_source") or "")) and len(str(e["adapter"]["day_zone_source"])) > 60 for e in zoned),
      ", ".join(str(e["id"]) for e in zoned))
ZONED = zoned[0]
ZONE = ZONED["adapter"]["day_zone"]
BASKET = str(ZONED.get("allowance") or ZONED["id"])
PLAIN = next(e for e in entries
             if not (isinstance(e.get("adapter"), dict) and e["adapter"].get("day_zone")) and e.get("prefix") and e.get("hosts")
             and not provider_map.is_generic(str(e["prefix"]).split("/")[0]) and provider_map.basket_of(str(e["prefix"]).split("/")[0]))
PLAIN_BASKET = str(PLAIN.get("allowance") or PLAIN["id"])
check("the helper reads the zone by basket, id, and route", all(day_window.zone_of(n) == ZONE for n in (BASKET, ZONED["id"], ZONED["prefix"] + "some-model")))
check("a provider that names none (and an unknown name, and none at all) is the UTC day",
      day_window.zone_of(PLAIN_BASKET) is None and day_window.zone_of("no-such-provider") is None and day_window.zone_of(None) is None
      and day_window.day_window(PLAIN_BASKET, at(2026, 10, 20, 3, 0)) == day_window.window_in(None, at(2026, 10, 20, 3, 0)))
check("day_window(provider, now) is the zone's window", day_window.day_window(BASKET, at(2026, 10, 20, 3, 0)) == day_window.window_in(ZONE, at(2026, 10, 20, 3, 0)))
check("the helper's code names no zone and no provider (the docstring cites the one measured case)",
      not re.search(r"America|Pacific|Los_Angeles|google|gemini", open(os.path.join(ROOT, "litellm", "day_window.py"), encoding="utf-8").read().split('"""', 2)[2], re.I))

# ------------------------------------------------------------------------------------------------ 3. the counters
print("3. the counters")
NOW = at(2026, 10, 20, 9, 53)
ROUTE = ZONED["prefix"] + "x-flash"                           # the route the spend log carries
OTHER = PLAIN["prefix"] + "y-pro"
BASE = "https://" + str((ZONED.get("hosts") or [""])[0])
# the evidence of 2026-10-20: 12 calls at 00:12-00:14 UTC and one at 05:23 UTC (the PREVIOUS Pacific day), then 21 answers and one failure
# after 07:00 UTC (the day), and one failure at 00:14 that never reached the provider
LOG = [(at(2026, 10, 20, 0, 12, 45) + i * 11, "success") for i in range(12)] + [(at(2026, 10, 20, 0, 14, 23), "failure"), (at(2026, 10, 20, 5, 23, 55), "success")]
LOG += [(at(2026, 10, 20, 7, 0, 30) + i * 60, "success") for i in range(21)] + [(at(2026, 10, 20, 7, 3, 49), "failure")]
UTC_DAY = [row for row in LOG if row[0] >= at(2026, 10, 20)]
PT_DAY = [row for row in LOG if row[0] >= at(2026, 10, 20, 7)]
check("the evidence: 36 attempts since 00:00 UTC, 22 in the provider's day (21 answered)", (len(UTC_DAY), len(PT_DAY), sum(1 for r in PT_DAY if r[1] == "success")) == (36, 22, 21))
LOG_OTHER = [(at(2026, 10, 20, 1) + i * 600, "success") for i in range(10)]          # an unzoned provider: its day is the UTC day


def fake_fetch(since):
    """The spend log of both providers read from `since`: what a query with that lower bound returns."""
    return [{"model": ROUTE, "n": sum(1 for t, _s in LOG if t >= since)}, {"model": OTHER, "n": sum(1 for t, _s in LOG_OTHER if t >= since)}]


rows, ok = day_window.by_day(fake_fetch, lambda row: row["model"], NOW)
got = {row["model"]: row["n"] for row in rows}
check("by_day counts each provider in its own day: the zoned one 22, the unzoned one all 10 of its UTC day", ok and got == {ROUTE: 22, OTHER: 10}, str(got))
check("a run that cannot be read is said (ok False) and its rows are not invented",
      day_window.by_day(lambda since: None if since == at(2026, 10, 20) else fake_fetch(since), lambda row: row["model"], NOW)[1] is False)

# the gateway's counter: the day a model at its learned per-day limit is counted and held in (`call_meter`, `pool_limits.day_cap`)
import call_meter                                            # noqa: E402
call_meter.reset()
for t, _s in sorted(LOG):
    s, e = day_window.day_window(BASKET, t)
    call_meter.admit("FIXTURE_KEY", ROUTE, {"day": {"limit": 1000, "start": s, "end": e, "pace": False, "burst": 1}}, t)
s, e = day_window.day_window(BASKET, NOW)
check("the gateway counts the zoned model 22 in its provider's day (not the 36 of the UTC day)",
      call_meter.day_used("FIXTURE_KEY", ROUTE, {"start": s}, NOW) == 22, str(call_meter.day_used("FIXTURE_KEY", ROUTE, {"start": s}, NOW)))
held = call_meter.blocked("FIXTURE_KEY", ROUTE, {"day": {"limit": 20, "start": s, "end": e, "pace": False, "burst": 1}}, NOW)
check("...so a learned limit of 20 is reached (22 >= 20) and holds it until the provider's day ends", held is not None and held.until == e and held.kind == "day")

# model-daily-cap: the date a parked model comes back on
cap = tool("model-daily-cap", "daily_cap_under_test")
check("a parked model is dated by its provider's day: 03:00 UTC is still 2026-10-19 there, the next date after the Pacific midnight",
      cap.day_of_route(ROUTE, at(2026, 10, 20, 3)) == "2026-10-19" and cap.day_of_route(ROUTE, at(2026, 10, 20, 7, 1)) == "2026-10-20"
      and cap.day_of_route(OTHER, at(2026, 10, 20, 3)) == "2026-10-20")
cap.route_for = lambda name: "%s:%s" % (BASKET, name)
check("a block written on the provider's date is lifted when THAT date changes, not at 00:00 UTC",
      cap.block_day("x-flash", at(2026, 10, 20, 3)) == "2026-10-19" and cap.block_day("x-flash", at(2026, 10, 20, 8)) == "2026-10-20")
cap.route_for = lambda name: None
check("a model the catalogue does not list is the UTC date", cap.block_day("x-flash", at(2026, 10, 20, 3)) == "2026-10-20")

# model-usage-json: the panel percent. The script runs on import, so its own functions are taken out of it.
path = os.path.join(ROOT, "litellm", "model-usage-json")
tree = ast.parse(open(path, encoding="utf-8").read())
keep = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in ("day_fields", "allowances"))
        or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in ("PROVIDER_SQL", "PROVIDER_COLUMNS") for t in n.targets))]
check("model-usage-json's day counter and its SQL were found", len(keep) == 4)


def fake_rows_of(sql, columns):
    since = int(re.search(r"to_timestamp\((\d+)\)", sql).group(1))
    n = sum(1 for t, _s in LOG if t >= since)
    failed = sum(1 for t, s in LOG if t >= since and s != "success")
    return [{"provider": ZONED["prefix"].rstrip("/"), "api_base": BASE, "model": ROUTE, "calls": n, "failed": failed, "tok_in": 0}]


class ClockAt(object):
    @staticmethod
    def time():
        return NOW


space = {"provider_map": provider_map, "identity": __import__("identity"), "day_window": day_window, "time": ClockAt, "rows_of": fake_rows_of, "paid_lanes": {}}
exec(compile(ast.Module(keep, []), path, "exec"), space)           # noqa: S102 - the repository's own function, in a namespace with a fake spend log
rules = {"capacity": {BASKET: 4000}, "model_capacity": {"x-flash": 20}, "enabled": [BASKET], "free_providers": [BASKET]}
row = next(r for r in space["allowances"](rules) if r["provider"] == BASKET)
check("the evidence case: the panel percent is 22 of 20 = 110 %, not 36 of 20 = 180 %", (row["calls"], row["day_capacity"], row["percent"]) == (22, 20, 110.0),
      "calls %s of %s = %s %%" % (row["calls"], row["day_capacity"], row["percent"]))
check("the row says when its allowance renews: the provider's own midnight, and the zone it counts in",
      row["resets_at"] == day_window.day_window(BASKET, NOW)[1] and row["day_start"] == day_window.day_window(BASKET, NOW)[0] and row["day_zone"] == ZONE
      and ZONE in row["day_label"], row["day_label"])
real_zone = day_window.zone_of
day_window.zone_of = lambda provider: None                        # the old behaviour: every day starts at 00:00 UTC
before = next(r for r in space["allowances"](rules) if r["provider"] == BASKET)
day_window.zone_of = real_zone
check("the same log counted from 00:00 UTC reads 36 of 20 = 180 % (what the page said)", (before["calls"], before["percent"]) == (36, 180.0), str((before["calls"], before["percent"])))

# quota-watch: a counted window (a call count against a declared allowance) starts at the provider's own midnight
watch = tool("quota-watch", "quota_watch_under_test")
watch.say = lambda text: None
seen = {}


def fake_calls(hosts, since):
    seen["since"] = since
    return [("m", sum(1 for t, _s in LOG if t >= since))]


meter = {"kind": "day", "unit": "requests", "estimate": {"calls": True, "limit": 20}, "reset": {"calendar": "day"}}
zoned_entry = dict(ZONED, hosts=ZONED.get("hosts") or ["example.invalid"])
window = watch.count_windows(meter, zoned_entry, NOW, fake_calls, {}, 0.0)[0]
check("quota-watch counts a zoned provider's window from its own midnight and it resets there", seen["since"] == day_window.window_in(ZONE, NOW)[0]
      and window["reset"] == int(day_window.window_in(ZONE, NOW)[1]) and window["used"] == 22.0, "since %s reset %s used %s" % (stamp(seen["since"]), stamp(window["reset"]), window["used"]))
unzoned = {k: v for k, v in zoned_entry.items() if k != "adapter"}
window = watch.count_windows(meter, unzoned, NOW, fake_calls, {}, 0.0)[0]
check("...and an unzoned one from 00:00 UTC", seen["since"] == at(2026, 10, 20) and window["reset"] == int(at(2026, 10, 21)) and window["used"] == 36.0)
for template in (watch.CALLS_SQL, watch.COST_SQL, watch.SPEND_SQL):
    check("a quota-watch query takes its bound from `since_sql` (%s), not from date_trunc or a bare to_timestamp(%d)",
          "%s" in template and "date_trunc" not in template and "to_timestamp(%d)" not in template)

# ------------------------------------------------------------------------------------------------ 4. the resets
print("4. the resets")
check("quota_state.calendar_start/reset take the zone (day) and leave the month alone",
      qs.calendar_start("day", NOW, ZONE) == day_window.window_in(ZONE, NOW)[0] and qs.calendar_reset("day", NOW, ZONE) == day_window.window_in(ZONE, NOW)[1]
      and qs.calendar_start("day", NOW) == at(2026, 10, 20) and qs.calendar_reset("day", NOW) == at(2026, 10, 21)
      and qs.calendar_reset("month", NOW, ZONE) == at(2026, 11, 1))
night = at(2026, 10, 20, 3, 0)
until = quota_gate.hold_hint(ZONED["id"], 'a 429 with quotaId "GenerateRequestsPerDayPerProjectPerModel"', {}, night)
check("a per-day 429 at 03:00 UTC holds the zoned model until the provider's midnight (07:00 UTC, 4 h), not until 00:00 UTC next day",
      until == at(2026, 10, 20, 7), stamp(until) if until else "None")
until = quota_gate.hold_hint(PLAIN["id"], 'a 429 with quotaId "GenerateRequestsPerDayPerProjectPerModel"', {}, night)
check("...and the unzoned provider's until the next 00:00 UTC (capped at a day and an hour)", until == min(at(2026, 10, 21), night + quota_gate.HOLD_DAY_MAX), stamp(until) if until else "None")
check("the gate keeps no zone of its own: the fixed-offset fallback for one named provider is gone", not hasattr(quota_gate, "PACIFIC_FALLBACK"))

# ------------------------------------------------------------------------------------------------ 5. no UTC day by itself
print("5. no spend-log query counts the UTC day by itself")
for name in ("model-daily-cap", "model-usage-json", "provider-state", "quota-watch"):
    text = open(os.path.join(ROOT, "litellm", name), encoding="utf-8").read()
    check("%s: no `date_trunc('day', ...)` bound and no bare `to_timestamp(%%d)` comparison" % name, "date_trunc('day'" not in text and not re.search(r'"startTime\\?" >= to_timestamp', text))
manifest = open(os.path.join(ROOT, "install", "manifest.tsv"), encoding="utf-8").read()
check("the helper is installed beside the modules that import it (a manifest row)", re.search(r"^litellm/day_window\.py\t\{etc\}/day_window\.py\t644\tmodule", manifest, re.M) is not None)
print("day-window: ok")
