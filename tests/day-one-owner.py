# -*- coding: utf-8 -*-
"""A provider's day has ONE owner (`litellm/day_window.py`), and every reader that decides when an allowance renews asks it.

Measured 2026-10-22: a reset or a pause was worked out four different ways (a UTC midnight in `model-guard`, the UTC date in the pauses of
`model-daily-cap`, a host-local date in the planner, a fixed `+03` in a comment's arithmetic), so the same provider's day ended at different
instants depending on who asked, and a pause on a Pacific-day provider ended seven to eight hours from the real reset. Helsinki leaves summer
time on 2026-10-25: a reader with a fixed offset is an hour wrong from then on.

Plain assertions, no pytest, no litellm, no database, no network: `python3 tests/day-one-owner.py`. The providers are made up and named by a
table patched into `day_window.zone_of` - nothing here names a real one - and the expected instants are written out in UTC by hand, so the
check is "the reader lands where a calendar says", not "the reader equals the helper it calls":

  a. a UTC-midnight provider,
  b. a provider in a zone with summer time, on the day the clock goes BACK (2026-10-25, 25 h) and the day it goes FORWARD (2026-03-29, 23 h),
  c. a rolling window,

each read by: `model-guard` (`next_reset`), `model-daily-cap` (a date's day, its pauses), `quota_gate` (a per-day hold, a pause's return,
a balance refill), `modelplan.quota.paused_now`, `policy-drift` (`still_paused`), `quota-watch` (the money ceiling, the pace of a window, a
`{day_start}` template), `quota_state` (calendar and refill bounds), `plan_limits` (a provider's probes of the day) and the probe ledger.
"""
import atexit
import importlib.machinery
import importlib.util
import datetime
import io
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
WORK = tempfile.mkdtemp(prefix="day-one-owner-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["QUOTA_GATE_DIR"] = WORK
os.environ["FREE_LLM_ETC"] = WORK
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has

import day_window                                            # noqa: E402
import gateway_store                                         # noqa: E402
import plan_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402
import quota_state as qs                                     # noqa: E402
import tool_probe                                            # noqa: E402

UTC = datetime.timezone.utc
HOURS = 3600.0
HELSINKI, PACIFIC = "Europe/Helsinki", "America/Los_Angeles"
# made-up providers: the zone of each is the data a registry entry would carry
ZONES = {"p-utc": None, "p-helsinki": HELSINKI, "p-pacific": PACIFIC, "p-rolling": "rolling:24"}
_real_zone_of = day_window.zone_of
day_window.zone_of = lambda provider: ZONES[provider] if isinstance(provider, str) and provider in ZONES else _real_zone_of(provider)


def check(claim, ok, detail=""):
    print("  %-118s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


def at(year, month, day, hour=0, minute=0):
    """Epoch of a UTC wall-clock time."""
    return datetime.datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()


def stamp(epoch):
    return datetime.datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M")


def tool(name, module):
    path = os.path.join(ROOT, "litellm", name)
    spec = importlib.util.spec_from_file_location(module, path, loader=importlib.machinery.SourceFileLoader(module, path))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


class Clock(object):
    """`time`, with `time()` fixed: what a tool that reads the clock itself sees."""
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


# the instants every reader is asked at, and the end of the day they sit in, written out in UTC from a calendar (Helsinki: UTC+3 until the
# clock goes back at 04:00 on 2026-10-25, UTC+2 after it; UTC+2 until it goes forward at 03:00 on 2026-03-29, UTC+3 after it)
CASES = [
    # (what, provider, now, start of its day, end of its day)
    ("a UTC provider",                                  "p-utc",     at(2026, 10, 24, 22, 30), at(2026, 10, 24), at(2026, 10, 25)),
    ("a Pacific provider, 03:00 UTC",                   "p-pacific", at(2026, 10, 20, 3),      at(2026, 10, 19, 7), at(2026, 10, 20, 7)),
    ("Helsinki, 01:30 local on the 25 h day (2026-10-25)",  "p-helsinki",    at(2026, 10, 24, 22, 30), at(2026, 10, 24, 21), at(2026, 10, 25, 22)),
    ("Helsinki, noon UTC on the same 25 h day",            "p-helsinki",    at(2026, 10, 25, 12),     at(2026, 10, 24, 21), at(2026, 10, 25, 22)),
    ("Helsinki, the day after it (24 h again, UTC+2)",      "p-helsinki",    at(2026, 10, 26, 10),     at(2026, 10, 25, 22), at(2026, 10, 26, 22)),
    ("Helsinki, 01:00 local on the 23 h day (2026-03-29)",  "p-helsinki",    at(2026, 3, 28, 23),      at(2026, 3, 28, 22), at(2026, 3, 29, 21)),
    ("Helsinki, noon UTC on the same 23 h day",            "p-helsinki",    at(2026, 3, 29, 12),      at(2026, 3, 28, 22), at(2026, 3, 29, 21)),
    ("a rolling 24 h window",                           "p-rolling", at(2026, 10, 24, 22, 30), at(2026, 10, 23, 22, 30), at(2026, 10, 25, 22, 30)),
]
GOLD = {name: (start, end) for name, _p, _n, start, end in CASES}

# ------------------------------------------------------------------------------------------------ 0. the owner itself
print("0. the owner")
for what, provider, now, start, end in CASES:
    got = day_window.day_window(provider, now)
    check("%-52s %s .. %s" % (what, stamp(start), stamp(end)), got == (start, end), "got %s .. %s" % (stamp(got[0]), stamp(got[1])))
check("a day that starts at a clock (`at`) is DST-safe: 10:00 in Helsinki is 07:00 UTC before the clock goes back and 08:00 UTC after it, so the day that opens at 10:00 on 2026-10-24 is 25 h long",
      day_window.window_in(HELSINKI, at(2026, 10, 25, 12), "10:00") == (at(2026, 10, 25, 8), at(2026, 10, 26, 8))
      and day_window.window_in(HELSINKI, at(2026, 10, 25, 5), "10:00") == (at(2026, 10, 24, 7), at(2026, 10, 25, 8)))
check("a rolling window has no date: its key is the UTC date", day_window.day_key("p-rolling", at(2026, 10, 24, 22, 30)) == "2026-10-24")
check("a date is read in the provider's calendar: 22:30 UTC on 2026-10-24 is 2026-10-25 in Helsinki, 2026-10-24 for a UTC provider",
      day_window.day_key("p-helsinki", at(2026, 10, 24, 22, 30)) == "2026-10-25" and day_window.day_key("p-utc", at(2026, 10, 24, 22, 30)) == "2026-10-24")
check("a date starts where the provider's calendar says (Helsinki 2026-10-26 = 22:00 UTC on the 25th, after summer time)",
      day_window.starts_at("p-helsinki", "2026-10-26") == at(2026, 10, 25, 22) and day_window.starts_at("p-utc", "2026-10-26") == at(2026, 10, 26))
check("`arrived` and `day_after`: a pause until 2026-10-26 is over for Helsinki at 22:00 UTC on the 25th and for UTC at 00:00 UTC on the 26th",
      day_window.arrived("p-helsinki", "2026-10-26", at(2026, 10, 25, 22)) and not day_window.arrived("p-helsinki", "2026-10-26", at(2026, 10, 25, 21, 59))
      and day_window.arrived("p-utc", "2026-10-26", at(2026, 10, 26)) and not day_window.arrived("p-utc", "2026-10-26", at(2026, 10, 25, 23, 59))
      and day_window.day_after("2026-10-31") == "2026-11-01" and day_window.day_after("2026-12-31") == "2027-01-01")
check("`next_reset` of several providers is the first of their ends; none is the UTC day's end",
      day_window.next_reset(["p-helsinki", "p-utc"], at(2026, 10, 24, 22, 30)) == at(2026, 10, 25)
      and day_window.next_reset([], at(2026, 10, 24, 22, 30)) == at(2026, 10, 25))

# ------------------------------------------------------------------------------------------------ 1. model-guard
print("1. model-guard: the end of the pause")
guard = tool("model-guard", "guard_under_test")
ROUTE_OF_LANE = {}
guard.served_now = lambda lane: ROUTE_OF_LANE.get(lane, "")
for what, provider, now, start, end in CASES:
    ROUTE_OF_LANE.update(code=provider, plan=provider)
    guard.time = Clock(now)
    got = guard.next_reset({"code": {"verdict": "dead"}, "plan": {"verdict": "ok"}})
    check("%-52s the pause ends %s" % (what, stamp(end)), got == int(end), "got %s" % stamp(got))
guard.time = Clock(at(2026, 10, 24, 22, 30))
ROUTE_OF_LANE.update(code="p-helsinki", plan="p-utc", fast="p-pacific")
check("two lanes out on providers that renew at different times: the pause ends at the FIRST renewal (UTC midnight, not Helsinki's 22:00 next day)",
      guard.next_reset({"code": {"verdict": "dead"}, "plan": {"verdict": "dead"}}) == int(at(2026, 10, 25)))
check("no lane out (broken, not spent): the UTC day's end, as before", guard.next_reset({"code": {"verdict": "prose"}}) == int(at(2026, 10, 25)) and guard.next_reset() == int(at(2026, 10, 25)))

# ------------------------------------------------------------------------------------------------ 2. model-daily-cap
print("2. model-daily-cap: a date's day, its pauses")
cap = tool("model-daily-cap", "daily_cap_under_test")
check("the date a route is read at is its provider's date at every case",
      all(cap.day_of_route(provider + "/some-model", now) == day_window.key_in(ZONES[provider], now) for _what, provider, now, _s, _e in CASES))
check("...Helsinki at 22:30 UTC on 2026-10-24 is already 2026-10-25, a UTC provider is not", cap.day_of_route("p-helsinki/m", at(2026, 10, 24, 22, 30)) == "2026-10-25"
      and cap.day_of_route("p-utc/m", at(2026, 10, 24, 22, 30)) == "2026-10-24")
POLICY = ("paused:\n"
          "  p-helsinki:\n    retry_after: 2026-10-26\n    reason: spent\n"
          "  p-utc:\n    retry_after: 2026-10-26\n    reason: spent\n"
          "  p-rolling:\n    retry_after: 2026-10-26\n    reason: spent\n"
          "deny:\n")
for now, helsinki_over, utc_over, what in ((at(2026, 10, 25, 21, 30), False, False, "21:30 UTC on 2026-10-25: Helsinki is still on the 25th (a fixed +03 would say the 26th)"),
                                       (at(2026, 10, 25, 22, 0), True, False, "22:00 UTC: Helsinki's 26th has begun, UTC's has not"),
                                       (at(2026, 10, 26, 0, 0), True, True, "00:00 UTC on the 26th: both have begun")):
    text, notes = cap.check_pauses(POLICY, datetime.datetime.fromtimestamp(now, UTC).date(), dry_run=True, now=now)
    due = {line.split(":")[0] for line in notes}
    check("a `retry_after` date is read in the provider's calendar - %s" % what, ("p-helsinki" in due) == helsinki_over and ("p-utc" in due) == utc_over, str(sorted(due)))
config = os.path.join(WORK, "config.yaml")
io.open(config, "w", encoding="utf-8").write("model_list: []\n")
cap.io = types.SimpleNamespace(open=lambda path, *a, **k: io.open(config if path == "/etc/litellm/config.yaml" else path, *a, **k))
cap.outcomes_today = lambda: {"p-helsinki/m": (3, 4), "p-utc/m": (3, 4)}
OWNER_POLICY = "paid:\n  p-helsinki: true\n  p-utc: true\npaid_daily_cap:\n  p-helsinki: 5\n  p-utc: 5\n"
for now, helsinki_back, utc_back in ((at(2026, 10, 24, 22, 30), "2026-10-26", "2026-10-25"), (at(2026, 3, 28, 23), "2026-03-30", "2026-03-29")):
    text, notes = cap.owner_cap_pauses(OWNER_POLICY, now)
    got = {}
    for name in ("p-helsinki", "p-utc"):
        got[name] = text.split("  %s:\n" % name, 1)[1].split("retry_after: ", 1)[1].split("\n", 1)[0] if ("  %s:\n" % name) in text.split("paused:", 1)[-1] else None
    check("the owner's cap pauses a paid basket until the NEXT date of ITS day (%s): Helsinki %s, UTC %s" % (stamp(now), helsinki_back, utc_back),
          got == {"p-helsinki": helsinki_back, "p-utc": utc_back}, str(got))

# ------------------------------------------------------------------------------------------------ 3. quota_gate and the planner's pause
print("3. quota_gate, modelplan.quota, policy-drift: when a pause is over")
PER_DAY_429 = 'a 429 with quotaId "GenerateRequestsPerDayPerProjectPerModel"'
for what, provider, now, start, end in CASES:
    until = quota_gate.hold_hint(provider, PER_DAY_429, {}, now)
    check("%-52s a per-day 429 holds until %s" % (what, stamp(end)), until == min(end, now + quota_gate.HOLD_DAY_MAX), stamp(until) if until else "None")
yaml_path = os.path.join(WORK, "providers.yaml")
io.open(yaml_path, "w", encoding="utf-8").write(POLICY)
back = quota_gate._paused(yaml_path)
check("`paused:` dates become the instant the provider's calendar reaches them: Helsinki 22:00 UTC on 2026-10-25 (an hour later than a +03 reading), UTC 00:00",
      back.get("p-helsinki") == at(2026, 10, 25, 22) and back.get("p-utc") == at(2026, 10, 26), str({k: stamp(v) for k, v in back.items()}))
from modelplan import quota as mq                           # noqa: E402
import importlib.util as _u                                  # noqa: E402,F401
policy_doc = {"paused": {"p-helsinki": {"retry_after": "2026-10-26"}, "p-utc": {"retry_after": "2026-10-26"}}}
for now, expected in ((at(2026, 10, 25, 21, 30), {"p-helsinki", "p-utc"}), (at(2026, 10, 25, 22, 0), {"p-utc"}), (at(2026, 10, 26, 0, 0), set())):
    mq.time = Clock(now)
    still = set(mq.paused_now(policy_doc))
    check("the planner keeps a pause until the provider's date arrives - %s: still paused %s" % (stamp(now), sorted(expected)), still == expected, str(sorted(still)))
check("an explicit `today` (a test's date) still stands in for every provider", set(mq.paused_now(policy_doc, "2026-10-26")) == set())
mq.time = time
drift = tool("policy-drift", "policy_drift_under_test")
rule = {"retry_after": "2026-10-26"}
check("policy-drift reads the same rule as the planner: Helsinki's pause is over at 22:00 UTC on the 25th, UTC's at midnight, a rule with no date never",
      drift.still_paused("p-helsinki", rule, at(2026, 10, 25, 21, 30)) and not drift.still_paused("p-helsinki", rule, at(2026, 10, 25, 22, 0))
      and drift.still_paused("p-utc", rule, at(2026, 10, 25, 22, 0)) and not drift.still_paused("p-utc", rule, at(2026, 10, 26, 0, 0))
      and drift.still_paused("p-utc", {"reason": "spent"}, at(2026, 10, 27)) and drift.still_paused("p-utc", "spent", at(2026, 10, 27)))
# the pause a spent allowance writes carries the date it comes back on in the provider's calendar
row = {"detail": "x", "source": "y", "retry_at": at(2026, 10, 25, 22), "next_check": at(2026, 10, 25, 22), "kind": "spent"}
mq._stores.load_module = lambda name, paths, *a, **k: types.SimpleNamespace(quota_402=lambda now=None: {"p-helsinki": dict(row), "p-utc": dict(row, retry_at=at(2026, 10, 26))})
dated = mq.quota_pauses(at(2026, 10, 25, 12))
check("`retry_after` of a spent allowance is the date it returns on in ITS calendar (Helsinki 2026-10-26, UTC 2026-10-26)",
      dated["p-helsinki"]["retry_after"] == "2026-10-26" and dated["p-utc"]["retry_after"] == "2026-10-26", str({k: v["retry_after"] for k, v in dated.items()}))

# ------------------------------------------------------------------------------------------------ 4. quota_state and quota-watch
print("4. quota_state, quota-watch: the day of a window")
for what, provider, now, start, end in CASES:
    zone = ZONES[provider]
    check("%-52s calendar start/reset of a `day` window" % what, (qs.calendar_start("day", now, zone), qs.calendar_reset("day", now, zone)) == (start, end))
CLOCK_ZONE = {"tz": HELSINKI, "at": "10:00"}
check("a refill clock (`at` 10:00 Helsinki) across the clock change: at 12:00 UTC on 2026-10-25 (14:00 local) the refill was 08:00 UTC and the next one is 08:00 UTC tomorrow",
      qs.refill_bounds({"refill": CLOCK_ZONE}, at(2026, 10, 25, 12)) == (at(2026, 10, 25, 8), at(2026, 10, 26, 8)))
check("...an unreadable zone has no clock, never a UTC one by accident", qs.refill_bounds({"refill": {"tz": "Not/AZone", "at": "10:00"}}, at(2026, 10, 25, 12)) == (None, None)
      and qs.refill_bounds({}, at(2026, 10, 25, 12)) == (None, None))
watch = tool("quota-watch", "quota_watch_under_test")
watch.say = lambda text: None
check("`{day_start}` in a meter's template is the start of the provider's day in UTC text: Helsinki 2026-10-24T21:00:00Z on the 25 h day, UTC 2026-10-24T00:00:00Z",
      watch._stamp(at(2026, 10, 24, 22, 30), True, HELSINKI) == "2026-10-24T21:00:00Z" and watch._stamp(at(2026, 10, 24, 22, 30), True) == "2026-10-24T00:00:00Z"
      and watch.substitute({"since": "{day_start}"}, {}, at(2026, 10, 24, 22, 30), HELSINKI) == {"since": "2026-10-24T21:00:00Z"})
for what, provider, now, start, end in CASES:
    entry = {"id": provider, "hosts": ["example.invalid"], "adapter": {"day_zone": ZONES[provider]} if ZONES[provider] else {}}
    seen = {}
    window = watch.money_window(provider, 0.5, entry, {}, now, lambda hosts, since: seen.setdefault("since", since) and 0.1)
    check("%-52s the money ceiling counts from %s and renews %s" % (what, stamp(start), stamp(end)), seen["since"] == start and window["reset"] == int(end),
          "since %s reset %s" % (stamp(seen.get("since", 0)), stamp(window["reset"])))
# the pace of a long window is spread over the provider's days: the day's share is held until the provider's day ends
for what, provider, now, start, end in (c for c in CASES if c[1] != "p-rolling"):
    reset = now + 20 * 86400.0
    key = day_window.key_in(ZONES[provider], now)
    window = {"reset": reset, "left": 90.0, "limit": 100.0, "unit": "requests", "hold_until": None}
    prior = {"reset": int(reset), "day": key, "day_left": 100.0, "day_budget": 5.0}
    watch.pace_day(window, now, prior, ZONES[provider])
    check("%-52s today's share used (10 of 5) is held until the provider's day ends, %s" % (what, stamp(end)),
          window.get("day") == key and window.get("hold_until") == int(end), "day %s hold %s" % (window.get("day"), window.get("hold_until")))

# ------------------------------------------------------------------------------------------------ 5. counters of the day
print("5. plan_limits and the probe ledger: a provider's own day")
for what, provider, now, start, end in (c for c in CASES if c[1] != "p-rolling"):      # a rolling window has no date to count a day by
    store = {}
    for _ in range(plan_limits.PROBES_PER_DAY):
        plan_limits.probe_spent(store, provider, now)
    left_inside = plan_limits.probes_left(store, provider, end - 1)
    left_after = plan_limits.probes_left(store, provider, end)
    check("%-52s the probes of the day are used up until %s, and a new day starts there" % (what, stamp(end)),
          plan_limits.probes_left(store, provider, now) == 0 and left_inside == 0 and left_after == plan_limits.PROBES_PER_DAY,
          "%s %s" % (left_inside, left_after))
tool_probe.PROBE_LEDGER = os.path.join(WORK, "probe-spend.json")
real_now = time.time()
for provider in ("p-helsinki", "p-utc"):
    tool_probe.record_probe_spend(provider, 100)
    tool_probe.record_probe_spend(provider, 50)
today = tool_probe.probe_spend_today(real_now)
check("the probe ledger counts a provider's tokens in its own day", today == {"p-helsinki": 150, "p-utc": 150}, str(today))
check("...and a provider's row of another day is not counted: Helsinki's day ended before a day later, so does UTC's",
      tool_probe.probe_spend_today(real_now + 2 * 86400) == {})
ledger = gateway_store.read_json(tool_probe.PROBE_LEDGER, {})
ledger["providers"]["p-helsinki"]["day"] = "1999-01-01"
gateway_store.write_json(tool_probe.PROBE_LEDGER, ledger)
check("...a row that carries yesterday's date reads as nothing and the others stand", tool_probe.probe_spend_today(real_now) == {"p-utc": 150})
tool_probe.record_probe_spend("p-helsinki", 7)
check("...and the first probe of a new day starts that provider's row over", tool_probe.probe_spend_today(real_now).get("p-helsinki") == 7)
print("day-one-owner: ok")
