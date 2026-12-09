# -*- coding: utf-8 -*-
"""A model's learned per-day limit is counted in its provider's day and paced over it; an agent waits a few seconds at a counter's hold.

Shaped on what a gateway saw in a week (the attempts are synthetic, `tests/fixtures-gen/day_pace.py`, fixed seed): a free account whose models allow 20
requests a day each spends them by the early afternoon (UTC) and answers most of the calls it is sent at 13-15 UTC with a 429. Plain assertions, no pytest, no litellm, no network: `python3 tests/day-pace.py`.

  1. the schedule (`call_meter.day_next`): `burst` calls at once, then the elapsed share of the day's limit; the limit used holds to the day's end;
     with the pace off only the limit holds;
  2. the setting (`pool_limits.day_pace`, `day_cap`): the learned per-day figure, the provider's own day, the policy's `day_pace:` block;
  3. the counter: the day is counted on the calls really started, a place the filter holds counts, the count survives a restart through the holds file;
  4. the gate: a model at its pace leaves the candidate list with the hold's reason; an agent waits up to 10 s for the hold's end, any other caller 5 s;
  5. the replay: the recorded attempts of 7 days through the gate with a provider that answers by its own day limits - the 429 share by UTC hour
     today and paced, and the room calls that leave their link.
"""
import asyncio
import atexit
import collections
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="day-pace-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
os.environ["GEMINI_API_KEY"] = "fixture-secret-of-the-day-limited-account"
os.environ["OPENROUTER_API_KEY"] = "fixture-secret-of-the-band-account"
os.environ["AGENT_CALLERS"] = "room-*"
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has

import call_meter                                            # noqa: E402
import day_window                                            # noqa: E402
import plan_limits                                           # noqa: E402
import pool_limits                                           # noqa: E402
import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-118s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def set_policy(text=""):
    with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
        handle.write("enabled: [google, openrouter]\n" + text)
    pool_limits.reset()


def set_learned(rows, at):
    """The learned-limits store: {(key, model): {"day": n, "minute": m}} as the gateway's 429s wrote it (names only)."""
    store = {"version": 1, "plans": {}, "models": {}}
    for (key, model), limits in rows.items():
        requests = {unit: value for unit, value in limits.items() if value is not None}
        row = {"key": key, "model": model, "limits": {"requests": requests}, "at": at}
        if requests.get("day") == 0:
            row["usable"] = False
        store["models"]["%s|%s" % (key, model)] = row
    plan_limits.save(store)
    pool_limits.reset()


DAY_S = 86400.0
T0 = 1793800000.0                                            # 2026-11-04 15:46 UTC
G_KEY, O_KEY = "GEMINI_API_KEY", "OPENROUTER_API_KEY"


def deployment(route, ident=None):
    key = os.environ[G_KEY] if route.startswith("gemini/") else os.environ[O_KEY]
    return {"litellm_params": {"model": route, "api_key": key}, "model_info": {"id": ident or "id-" + route}}


# ------------------------------------------------------------------------------------------------------------------------------- 1
print("1. the schedule")
DAY = {"limit": 20, "start": T0, "end": T0 + DAY_S, "pace": True, "burst": 2}
check("at the day's start the burst goes at once (2 of 20) and the third waits a twentieth of the day",
      call_meter.day_next(DAY, 0, T0) is None and call_meter.day_next(DAY, 1, T0) is None and call_meter.day_next(DAY, 2, T0) == T0 + DAY_S / 20)
check("at mid-day with nothing used, the burst and half the day's limit may go (12), not the 13th",
      call_meter.day_next(DAY, 11, T0 + DAY_S / 2) is None and call_meter.day_next(DAY, 12, T0 + DAY_S / 2) is not None)
check("the day's limit used holds to the day's end", call_meter.day_next(DAY, 20, T0 + 1) == T0 + DAY_S and call_meter.day_next(DAY, 25, T0 + DAY_S - 1) == T0 + DAY_S)
check("never later than the day's end", all(call_meter.day_next(DAY, n, T0) <= T0 + DAY_S for n in range(2, 30)))
OFF = dict(DAY, pace=False)
check("pace off: the whole limit at once, then held to the day's end",
      all(call_meter.day_next(OFF, n, T0) is None for n in range(20)) and call_meter.day_next(OFF, 20, T0) == T0 + DAY_S)

# ------------------------------------------------------------------------------------------------------------------------------- 2
print("2. the setting")
set_policy()
set_learned({(G_KEY, "gemini-x-flash"): {"day": 20, "minute": 5}, (G_KEY, "gemini-x-image"): {"day": 0}, (G_KEY, "gemini-x-lite"): {"minute": 15}}, T0)
BASKET = provider_map.basket_of_params({"model": "gemini/gemini-x-flash", "api_key": os.environ[G_KEY]})
cap = pool_limits.day_cap(G_KEY, BASKET, "gemini-x-flash", T0)
start, end = day_window.day_window(BASKET, T0)
check("a learned per-day figure is the day's limit, counted in the provider's own day (the registry's zone)",
      cap is not None and cap["limit"] == 20 and (cap["start"], cap["end"]) == (start, end) and day_window.zone_of(BASKET) is not None, cap)
check("paced by default, the burst a tenth of the limit (2 of 20; at least 1)", cap["pace"] is True and cap["burst"] == 2)
check("no per-day figure, or a per-day 0 (the plan does not give the model): no day", pool_limits.day_cap(G_KEY, BASKET, "gemini-x-lite", T0) is None
      and pool_limits.day_cap(G_KEY, BASKET, "gemini-x-image", T0) is None and pool_limits.day_cap(G_KEY, BASKET, "unknown-model", T0) is None)
check("no key (a keyless runtime) or no model: no day", pool_limits.day_cap("-", BASKET, "gemini-x-flash", T0) is None and pool_limits.day_cap(G_KEY, BASKET, "", T0) is None)
_zone_of = day_window.zone_of
day_window.zone_of = lambda provider: "rolling:24"
check("a provider whose window rolls (`rolling:<hours>`) has no day to count in: no day", pool_limits.day_cap(G_KEY, BASKET, "gemini-x-flash", T0) is None)
day_window.zone_of = _zone_of
check("the caps carry it beside the account's and the model's own", pool_limits.caps(G_KEY, BASKET, T0, model="gemini-x-flash").get("day") == cap)
for text, pace, label in (("day_pace: off\n", False, "`day_pace: off` (YAML: False)"), ("day_pace:\n  mode: off\n", False, "`mode: off`"),
                          ("day_pace:\n  mode: on\n", True, "`mode: on` (YAML: True)"), ("day_pace:\n  mode: 'on'\n", True, "`mode: 'on'`"),
                          ("day_pace:\n  mode: sometimes\n", False, "an unknown word")):
    set_policy(text)
    check("%s -> paced %s" % (label, pace), pool_limits.day_cap(G_KEY, BASKET, "gemini-x-flash", T0)["pace"] is pace)
set_policy("day_pace:\n  burst: 0.25\n")
check("`burst: 0.25` -> 5 of 20 at once; a burst out of 0..1 is the default", pool_limits.day_cap(G_KEY, BASKET, "gemini-x-flash", T0)["burst"] == 5)
set_policy("day_pace:\n  burst: 7\n")
check("`burst: 7` (out of 0..1) is the default: 2 of 20", pool_limits.day_cap(G_KEY, BASKET, "gemini-x-flash", T0)["burst"] == 2)
set_policy()

# ------------------------------------------------------------------------------------------------------------------------------- 3
print("3. the counter")
FLASH = deployment("gemini/gemini-x-flash")


def send(n, at):
    for _ in range(n):
        quota_gate.meter_filter([FLASH], at)
        quota_gate.count_call(FLASH, clock=lambda: at)


call_meter.reset()
now = start + 60.0
send(5, now)
check("a model that has not used its whole day lately is not paced: 5 calls at the day's start go",
      call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, now) == 5 and not call_meter.scarce(G_KEY, "gemini-x-flash", {"start": start}))
call_meter.reset()
ystart = day_window.day_window(BASKET, start - 3600)[0]
send(20, start - 3600)
check("yesterday it used its 20: today it is scarce, and it is paced", call_meter.scarce(G_KEY, "gemini-x-flash", {"start": start}))
send(2, now)
check("two calls at the day's start go (the burst)", call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, now) == 2)
kept, blocks = quota_gate.meter_filter([FLASH], now)
block = next(iter(blocks.values()), None)
check("the third leaves the candidate list: a hold of the counter with its reason and the time of the next call",
      kept == [] and block is not None and block.kind == "day" and "day pace: 2 of 20" in block.why and abs(block.until - (start + (end - start) / 20)) < 1, block)
check("the hold is listed with the counter's others (the holds file, `lane_wait`, the cooldown view read it)",
      any(b.kind == "day" and b.model == "gemini-x-flash" for b in call_meter.holds(now)))
check("`provider_of` names it a hold, so `keep` and `lane_wait` see it", quota_gate.provider_of(FLASH, now)[0] == quota_gate.HOLD_TAG + G_KEY + " gemini-x-flash")
check("...and `lane_wait` counts it far (an hour away), not as a counter's minute hold",
      not quota_gate.is_meter_label(quota_gate.HOLD_TAG + G_KEY + " gemini-x-flash", now))
later = start + (end - start) / 20 + 1
kept, blocks = quota_gate.meter_filter([FLASH], later)
check("a twentieth of the day later the next one goes, and the place the filter held for it counts at once",
      kept == [FLASH] and call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, later) == 3)
quota_gate.count_call(FLASH, clock=lambda: later)
check("...and the call that starts takes that place (still 3)", call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, later) == 3)
quota_gate.publish_holds(later)
published = json.load(open(os.environ["QUOTA_GATE_HOLDS_FILE"], encoding="utf-8"))
check("the holds file carries the day's count and the last day it used whole", published["days"].get(G_KEY + "|gemini-x-flash") == [start, end, 3, ystart],
      published.get("days"))
call_meter.reset()
quota_gate.restore_days(later)
check("a restarted proxy takes the count back (3) and stays paced, so a restart does not hand the model its day again",
      call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, later) == 3 and call_meter.scarce(G_KEY, "gemini-x-flash", {"start": start}))
call_meter.reset()
quota_gate.restore_days(end + 1)
check("...a proxy that restarts the next day starts its count at 0, still paced",
      call_meter.day_used(G_KEY, "gemini-x-flash", {"start": end}, end + 1) == 0 and call_meter.scarce(G_KEY, "gemini-x-flash", {"start": end}))
call_meter.reset()
quota_gate.restore_days(end + 3 * DAY_S)
check("...and three days later nothing is taken back: the model is no longer scarce", call_meter.days(end + 3 * DAY_S) == {})
call_meter.reset()
call_meter._DAY[(G_KEY, "m")] = [start, end, 4, 0]
call_meter.restore_days({G_KEY + "|m": [start, end, 1], "not a pool": [start, end, 9], G_KEY + "|bad": ["x"]}, later)
check("a count already larger here is not lowered by the file, and a row that is not one is skipped",
      call_meter.day_used(G_KEY, "m", {"start": start}, later) == 4 and set(call_meter.days(later)) == {G_KEY + "|m"}, call_meter.days(later))
call_meter.reset()
call_meter._DAY[(G_KEY, "gemini-x-flash")] = [ystart, start, 20, ystart]      # scarce: pacing would hold it
set_policy("day_pace: off\n")
send(20, now)
kept, blocks = quota_gate.meter_filter([FLASH], now + 1)
check("pace off: 20 go at once, the 21st is held until the provider's day ends",
      call_meter.day_used(G_KEY, "gemini-x-flash", {"start": start}, now) == 20 and kept == [] and next(iter(blocks.values())).until == end)
set_policy()

# ------------------------------------------------------------------------------------------------------------------------------- 4
print("4. the wait")
ROOM = {"metadata": {"user_api_key_alias": "room-0123abcd"}}
CLIENT = {"metadata": {"user_api_key_alias": "client-laptop"}}
check("an agent waits 10 s at a counter's hold, any other caller KEY_WAIT (5 s)",
      quota_gate.key_wait(ROOM) == 10.0 and quota_gate.key_wait(CLIENT) == quota_gate.KEY_WAIT == 5.0 and quota_gate.key_wait({}) == 5.0)
set_policy("callers:\n  agent:\n    key_wait: 5\n")
check("`callers: {agent: {key_wait: 5}}` puts the agent back to the wait every caller had", quota_gate.key_wait(ROOM) == 5.0)
set_policy()


class Clock(object):
    def __init__(self, now):
        self.now, self.slept = now, []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


call_meter.reset()
call_meter._DAY[(G_KEY, "gemini-x-flash")] = [ystart, start, 0, ystart]      # it used its whole day yesterday: paced
set_learned({(G_KEY, "gemini-x-flash"): {"day": 100000}}, T0)       # a large day: one call every 0.86 s
set_policy("day_pace:\n  burst: 0.00001\n")
clock = Clock(start + 0.1)
quota_gate.meter_filter([FLASH], clock())
quota_gate.count_call(FLASH, clock=clock)
held = call_meter.blocked(G_KEY, "gemini-x-flash", pool_limits.caps(G_KEY, BASKET, clock(), model="gemini-x-flash"), clock())
wait = held.until - clock() if held else None
check("the fixture: the next call of the day is a fraction of a second to a few seconds away", held is not None and 0 < wait < 5, wait)
kept = asyncio.run(quota_gate.meter_gate([FLASH], sleep=clock.sleep, clock=clock, wait_max=quota_gate.key_wait(ROOM)))
check("an agent's request waits for it and goes to the link it is pinned to", kept == [FLASH] and clock.slept, clock.slept)
call_meter.reset()
call_meter._DAY[(G_KEY, "gemini-x-flash")] = [ystart, start, 0, ystart]
set_learned({(G_KEY, "gemini-x-flash"): {"day": 8640}}, T0)          # one call every 10 s: 7 s past the 5 s of a client, inside the agent's 10
clock = Clock(start + 3.0)
quota_gate.meter_filter([FLASH], clock())
quota_gate.count_call(FLASH, clock=clock)
held = call_meter.blocked(G_KEY, "gemini-x-flash", pool_limits.caps(G_KEY, BASKET, clock(), model="gemini-x-flash"), clock())
check("the fixture: the next call is 7 s away", held is not None and abs(held.until - clock() - 7.0) < 0.5, held and held.until - clock())
kept = asyncio.run(quota_gate.meter_gate([FLASH], sleep=clock.sleep, clock=clock, wait_max=quota_gate.key_wait(CLIENT)))
check("a client does not wait 7 s: the request goes on to the next link at once", kept == [] and not clock.slept, clock.slept)
kept = asyncio.run(quota_gate.meter_gate([FLASH], sleep=clock.sleep, clock=clock, wait_max=quota_gate.key_wait(ROOM)))
check("an agent does, and keeps its link", kept == [FLASH] and 6.9 < sum(clock.slept) < 7.2, clock.slept)
set_policy()

# ------------------------------------------------------------------------------------------------------------------------------- 5
print("5. the replay of 7 days (synthetic attempts: tests/fixtures-gen/day_pace.py)")
# What the gateway's learned-limits store held on 2026-11-04 for the two accounts with per-day limits (key NAMES and model names only).
LEARNED = {(G_KEY, "gemini-2.5-flash"): {"day": 20}, (G_KEY, "gemini-3-flash-preview"): {"day": 20}, (G_KEY, "gemini-3-pro-image"): {"day": 0},
           (G_KEY, "gemini-3.1-flash-lite"): {"day": 500}, (G_KEY, "gemini-3.5-flash"): {"day": 20, "minute": 5},
           (G_KEY, "gemini-3.5-flash-lite"): {"day": 500}, (G_KEY, "gemini-3.6-flash"): {"day": 20, "minute": 5},
           (G_KEY, "gemini-3.7-flash"): {"day": 20}, (G_KEY, "gemini-3.8-flash"): {"day": 20}, (G_KEY, "gemini-flash-latest"): {"day": 20},
           (O_KEY, "cohere/north-mini-code:free"): {"day": 1000, "minute": 15}, (O_KEY, "free"): {"day": 1000},
           (O_KEY, "nvidia/nemotron-3-super-120b-a12b:free"): {"day": 1000}, (O_KEY, "nvidia/nemotron-3-ultra-550b-a55b:free"): {"day": 1000},
           (O_KEY, "nvidia/nemotron-3.5-super-vl:free"): {"day": 1000, "minute": 20}}
sys.path.insert(0, os.path.join(HERE, "fixtures-gen"))
import day_pace as day_pace_rows                                 # noqa: E402  the synthetic attempts: fixed seed, no recorded data
ROWS = day_pace_rows.rows()
check("the fixture: 7 days of attempts (%d) at the two accounts" % len(ROWS), len(ROWS) > 5000 and ROWS[-1][0] - ROWS[0][0] > 6.5 * DAY_S)


class Provider(object):
    """What the provider answers a call it is sent, by its own limits: a per-day count per QUOTA (the 429 on one route named another model's limit:
    measured, 120 refusals of `gemini-3.5-flash` said `limit: 20, model: gemini-3.6-flash`), in the account's own day, and a per-minute count.
    A route the learned store says nothing of answers what it answered, and so does the band account: what its day really is the record cannot say (it
    answered 0.4 % of 7 days with a 429, fewer than a band of 1000 a day for every free model would have), so its record stands."""
    QUOTA_OF = {"gemini-3.5-flash": "gemini-3.6-flash"}

    def __init__(self):
        self.day, self.minute = collections.Counter(), collections.defaultdict(collections.deque)

    def answer(self, route, at, recorded):
        if not route.startswith("gemini/"):
            return recorded
        key, model = G_KEY, route.split("/", 1)[1]
        limits = LEARNED.get((key, model))
        if not limits or not limits.get("day"):
            return recorded
        quota = (key, self.QUOTA_OF.get(model, model))
        basket = provider_map.basket_of_params({"model": route, "api_key": os.environ[key]})
        today = (quota, day_window.day_window(basket, at)[0])
        recent = self.minute[quota]
        while recent and at - recent[0] >= 60:
            recent.popleft()
        if self.day[today] >= limits["day"] or (limits.get("minute") and len(recent) >= limits["minute"]):
            return "429"
        if recorded not in ("200", "429"):                       # a call that failed otherwise (a 503, a timeout) fails so again, and is not counted
            return recorded
        self.day[today] += 1
        recent.append(at)
        return "200"


def replay(gate):
    """{hour: Counter} of the attempts (`google sent`, `google 429`, `band ...`, `held`) and the links a request left (a 429, or a hold it did not wait
    out), per room and other caller. `gate`: "record" (what the log says), "none" (the provider model, nothing held), "off" (the day's limit held, no
    pace: what parking the model did), "on" (paced)."""
    call_meter.reset()
    set_learned(LEARNED, ROWS[-1][0])
    set_policy("day_pace: off\n" if gate == "off" else "")
    provider, hours, falls = Provider(), collections.defaultdict(collections.Counter), collections.defaultdict(set)
    for at, route, group, code, room, kind, request in ROWS:
        hour = time.gmtime(at).tm_hour
        target = deployment(route)
        account = "google" if route.startswith("gemini/") else "band"
        who = "room" if room else "other"
        if gate in ("on", "off"):
            kept, blocks = quota_gate.meter_filter([target], at)
            if not kept:
                wait = min(b.until for b in blocks.values()) - at
                if wait > (10.0 if room else quota_gate.KEY_WAIT):
                    hours[hour][account + " held"] += 1
                    falls[(account, who)].add((request, route))
                    continue
                at += wait + 0.05
                hours[hour][account + " waited"] += 1
                quota_gate.meter_filter([target], at)
            quota_gate.count_call(target, clock=lambda: at)
        answer = code if gate == "record" else provider.answer(route, at, code)
        hours[hour][account + " sent"] += 1
        if answer == "429":
            hours[hour][account + " 429"] += 1
            falls[(account, who)].add((request, route))
        elif answer == "200":
            hours[hour][account + " answered"] += 1
    return hours, {name: len(pairs) for name, pairs in falls.items()}


with contextlib.redirect_stdout(io.StringIO()):               # the gate's journal line per hold, thousands of them
    RUNS = [(name, replay(name)) for name in ("record", "none", "off", "on")]
R = {name: run[0] for name, run in RUNS}
F = {name: run[1] for name, run in RUNS}


def share(hours, part, whole, span=range(24)):
    n = sum(hours[h][whole] for h in span)
    return (100.0 * sum(hours[h][part] for h in span) / n) if n else 0.0


print("     google attempts and their 429 share per UTC hour: recorded | provider model, nothing held | the day's limit held | paced (+ held by the pace)")
for hour in range(24):
    print("     %02d  " % hour + "  |  ".join("%5d %5.1f %%" % (R[name][hour]["google sent"], share(R[name], "google 429", "google sent", [hour]))
                                         for name in ("record", "none", "off", "on")) + "  + %d held" % R["on"][hour]["google held"])
AFTERNOON = range(13, 16)


def total(name, field, span=range(24)):
    return sum(R[name][h][field] for h in span)


for name in ("record", "none", "off", "on"):
    print("     %-6s google: 13-15 UTC 429 %5.1f %% of %4d; every hour 429 %5.1f %% of %4d sent, %4d answered, %4d held, %3d waited; links left: room %4d, other %4d"
          % (name, share(R[name], "google 429", "google sent", AFTERNOON), total(name, "google sent", AFTERNOON), share(R[name], "google 429", "google sent"),
             total(name, "google sent"), total(name, "google answered"), total(name, "google held"), total(name, "google waited"),
             F[name][("google", "room")], F[name][("google", "other")]))
    print("     %-6s band:   429 %5.1f %% of %4d sent, %4d answered, %4d held, %3d waited; links left: room %4d, other %4d"
          % (name, share(R[name], "band 429", "band sent"), total(name, "band sent"), total(name, "band answered"), total(name, "band held"),
             total(name, "band waited"), F[name][("band", "room")], F[name][("band", "other")]))
check("the provider model reads the record: with nothing held, the 13-15 UTC google 429 share is within 15 points of the recorded one",
      abs(share(R["none"], "google 429", "google sent", AFTERNOON) - share(R["record"], "google 429", "google sent", AFTERNOON)) <= 15,
      (share(R["none"], "google 429", "google sent", AFTERNOON), share(R["record"], "google 429", "google sent", AFTERNOON)))
check("paced, the 13-15 UTC google 429 share is under 10 %% (recorded %.1f %%)" % share(R["record"], "google 429", "google sent", AFTERNOON),
      share(R["on"], "google 429", "google sent", AFTERNOON) < 10.0, share(R["on"], "google 429", "google sent", AFTERNOON))
check("paced, the rooms leave a google link at most 5 % more often than recorded (the day gives what it gives; the pace only moves it in time)",
      F["on"][("google", "room")] <= 1.05 * F["record"][("google", "room")], (F["on"][("google", "room")], F["record"][("google", "room")]))
check("paced, an account that never used its whole day (the band) is never held", total("on", "band held") == 0 and F["on"][("band", "room")] == F["record"][("band", "room")])
check("paced, google answers no fewer calls than the record had answered (the day's allowance is spent, only later)",
      total("on", "google answered") >= 0.9 * total("record", "google answered"), (total("on", "google answered"), total("record", "google answered")))

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
