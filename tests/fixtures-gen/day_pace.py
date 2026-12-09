# -*- coding: utf-8 -*-
"""Synthetic attempts for `tests/day-pace.py`: 7 days of requests at two accounts, generated with a fixed seed, nothing recorded from a real system.

`rows()` returns (at, route, group, code, room, kind, request) tuples, the columns the replay reads:
  at       the attempt's time, epoch seconds (the request start plus the seconds of the links before it)
  route    `gemini/<model>` (the account with per-day limits, counted in the Pacific day) or `openrouter/<model>` (the band account, no limit reached)
  group    a made-up lane name, `-fbN` for the N-th fallback link
  code     the status of the attempt ("" for a call that never answered)
  room     True when the caller is an agent (room-*)
  kind     "link" (a failed attempt the request moved on from) or "final" (the last attempt of the request)
  request  12 hex of a hash of the request counter

The day-limited account answers by a simple provider: 20 calls a day per quota (the two newest flash models share one), 500 for the lite model, 429 beyond;
a few calls fail otherwise (503, 400, a timeout) and are not counted. Load is heavy right after the Pacific day starts and in a burst in the afternoon (UTC),
so that the limits are spent early and most of the afternoon's attempts are refused - the shape the pace is meant to flatten.
Deterministic: the same rows on every run. Run it as a script to print the shape.
"""
import collections
import datetime
import hashlib
import random
import zoneinfo

SEED = 20261208
START = datetime.datetime(2026, 10, 29, 0, 0, tzinfo=datetime.timezone.utc).timestamp()     # a UTC midnight, so the hours of LOAD line up
DAYS = 7
REQUESTS = {"google": 1700, "band": 2000}
BURSTS = {0: 7, 8: 9, 9: 5, 13: 13, 14: 8, 15: 5, 16: 4, 18: 3, 19: 3, 22: 2}      # relative request load per UTC hour (1 elsewhere)
LOAD = [BURSTS.get(hour, 1) for hour in range(24)]

# route -> (weight as a first choice, quota it counts against, calls a day)
GOOGLE = {"gemini-3.5-flash": (4, "gemini-3.6-flash", 20), "gemini-3.6-flash": (0.6, "gemini-3.6-flash", 20), "gemini-3.7-flash": (5, "gemini-3.7-flash", 20),
          "gemini-3.8-flash": (4, "gemini-3.8-flash", 20), "gemini-3.5-flash-lite": (2, "gemini-3.5-flash-lite", 500),
          "gemini-3-flash-preview": (0.05, "gemini-3-flash-preview", 20), "gemini-3-pro-image": (0.1, "gemini-3-pro-image", 0),
          "gemma-4-31b-it": (0.1, "gemma-4-31b-it", 1500)}
BAND = {"cohere/north-mini-code:free": 8, "nvidia/nemotron-3.5-super-vl:free": 4, "recursive/flint-v1.0:free": 1.5, "nvidia/nemotron-3-ultra-550b-a55b:free": 0.4,
        "openrouter/free": 0.2, "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": 0.1}
LANES = ("chat", "review", "code", "plan", "summary", "vision")
PACIFIC = zoneinfo.ZoneInfo("America/Los_Angeles")


def request_id(n):
    return hashlib.sha256(("request-%d" % n).encode()).hexdigest()[:12]


def start_times(rng, count):
    """`count` request starts over DAYS days, an hour picked by LOAD, sorted."""
    hours = rng.choices(range(24), weights=LOAD, k=count)
    days = [rng.randrange(DAYS) for _ in hours]
    return sorted(START + day * 86400 + hour * 3600 + rng.random() * 3600 for day, hour in zip(days, hours))


class Provider(object):
    def __init__(self):
        self.used = collections.Counter()

    def answer(self, model, at):
        _weight, quota, limit = GOOGLE[model]
        today = (quota, datetime.datetime.fromtimestamp(at, PACIFIC).date())
        if self.used[today] >= limit:
            return "429"
        self.used[today] += 1
        return "200"


def one_request(rng, provider, n, at, account, room, rows):
    ident, links = request_id(n), 0

    def add(when, route, code, kind):
        group = rng.choice(LANES) + ("-fb%d" % links if links else "")
        rows.append((round(when, 1), route, group, code, room, kind, ident))

    def band_final(when):
        route = "openrouter/" + rng.choices(list(BAND), weights=list(BAND.values()))[0]
        add(when, route, "" if rng.random() < 0.004 else "200", "final")

    if account == "band":
        if rng.random() < 0.012:                                  # the band account refuses now and then: one link, the next route answers
            add(at, "openrouter/" + rng.choices(list(BAND), weights=list(BAND.values()))[0], rng.choice(("429", "503")), "link")
            links, at = 1, at + rng.uniform(2, 10)
        return band_final(at)
    names = list(GOOGLE)
    for _ in range(3):                                            # up to three google links, then the band account or a last refusal
        model = rng.choices(names, weights=[GOOGLE[m][0] for m in names])[0]
        if rng.random() < 0.012:                                  # failed otherwise: not counted by the provider
            code = rng.choice(("503", "503", "400", "408"))
        else:
            code = provider.answer(model, at)
        route = "gemini/" + model
        if code == "200":
            return add(at, route, code, "final")
        add(at, route, code, "link")
        links, at = links + 1, at + rng.uniform(2, 12)
    if rng.random() < 0.8:
        band_final(at)
    else:
        rows[-1] = rows[-1][:5] + ("final", rows[-1][6])


def rows():
    rng, provider, out = random.Random(SEED), Provider(), []
    starts = [(t, "google") for t in start_times(rng, REQUESTS["google"])] + [(t, "band") for t in start_times(rng, REQUESTS["band"])]
    for n, (at, account) in enumerate(sorted(starts)):
        one_request(rng, provider, n, at, account, rng.random() < 0.55, out)
    return sorted(out)


if __name__ == "__main__":
    data = rows()
    print("%d rows, %d requests" % (len(data), len({r[6] for r in data})))
    print(collections.Counter((r[1].split("/")[0], r[3]) for r in data))
