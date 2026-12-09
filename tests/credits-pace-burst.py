# -*- coding: utf-8 -*-
"""A per-call credit allowance may spend a burst of its day at once, then the elapsed share of the day (the counter's `day_pace.burst`).

Measured 2026-11-05 on a gateway: a free credit allowance (a daily balance of 246 magicubes, refilled 1.5 hours late) was read at 17:45 UTC with 4 spent
and held `today's pace: 4 of 246 magicubes used` until 17:49 UTC: the allowance was `day_start * elapsed / period + cheapest` = 3.2 credits, with no
burst, while the call counter (`call_meter.day_next`, policy `day_pace.burst` 0.1) lets a model's day go 10 % at once. A provider that used 1.6 % of its
day was paused, and with it every lane routed to it.

Plain assertions, no pytest, no litellm, no network: `python3 tests/credits-pace-burst.py`. The provider is whichever registry entry has a credits
config with a balance endpoint; nothing here names one. Checked here:

  1. the recorded reading (4 of 246 used, 14 min into the allowance) is not a pace hold; before the burst it was, until 17:49 UTC;
  2. a spend past the burst plus the elapsed share is still held, until the moment the elapsed share catches up;
  3. burst 0 gives the old reading back (the recorded hold, to the second), so the figure is the policy's and not a constant in the formula;
  4. the policy's `day_pace.burst` is the figure `quota-watch` reads.
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = tempfile.mkdtemp(prefix="credits-pace-")
atexit.register(shutil.rmtree, os.environ["QUOTA_GATE_DIR"], ignore_errors=True)
sys.modules["litellm"] = None

import provider_map                                          # noqa: E402
import quota_state as qs                                     # noqa: E402


def check(claim, ok, detail=""):
    print("  %-100s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


path = os.path.join(ROOT, "litellm", "quota-watch")
loader = importlib.machinery.SourceFileLoader("quota_watch_under_test", path)
watch = importlib.util.module_from_spec(importlib.util.spec_from_loader("quota_watch_under_test", loader))
loader.exec_module(watch)

entry = next(e for e in provider_map.load().entries
             if isinstance(((e.get("adapter") or {}).get("quota") or {}).get("balance"), dict) and qs.credits_conf(e["adapter"]["quota"]))
quota = entry["adapter"]["quota"]
KEY = (entry.get("env") or ["KEY"])[0]

# the recorded state (epoch seconds): the refill clock's day began 16:00 UTC, the balance rose to 246 at 17:30:14, the reading is at 17:45
DAY_START, ALLOWANCE_APPEARED, NOW = 1793894400, 1793899814.1637895, 1793900700.0
NEXT_REFILL = 1793980800


class Answer:
    def __init__(self, available):
        self.body = json.dumps({"data": {"available_balance": available, "total_balance": available, "frozen_amount": 0}}).encode()

    def read(self):
        return self.body


def read(available, burst=None, now=NOW):
    prior = {"kind": qs.CREDITS_KIND, "available": 246.0, "day": DAY_START, "day_from": ALLOWANCE_APPEARED, "day_start_available": 246.0}
    window, _source = watch.read_credits(entry, quota, {KEY: "x"}, now, lambda request, timeout=None: Answer(available), None, prior, burst)
    return window


print("1. the recorded reading")
window = read(242.0, burst=0.1)
check("4 of 246 used, 14 min in: no hold", window["hold_until"] is None and window.get("hold_kind") is None, str(window["hold_why"]))
check("the window says what was spent and the day's budget", window["day_used"] == 4.0 and window["day_budget"] == 246.0)
check("the default (no figure passed) is the policy's default burst", read(242.0)["hold_until"] is None)

print("2. past the burst")
window = read(246.0 - 30.0, burst=0.1)
check("30 of 246 used (burst 24.6 + elapsed 2.7 + one call) is held as a pace hold", window["hold_kind"] == qs.HOLD_PACE and window["hold_until"], str(window["hold_why"]))
check("held until the elapsed share catches up, before the day ends", NOW < window["hold_until"] < NEXT_REFILL)
check("a spend a call under the line is not held", read(246.0 - 27.0, burst=0.1)["hold_until"] is None)

print("3. burst 0 is the old reading")
window = read(242.0, burst=0.0)
check("4 of 246 used with no burst is held until 17:49:26 UTC, as the panel showed", window["hold_until"] == 1793900966, str(window["hold_until"]))

print("4. the figure is the policy's")
check("`day_pace.burst` 0.25 is what quota-watch reads", watch.pool_limits.day_pace({"day_pace": {"burst": 0.25}})["burst"] == 0.25)
check("the constant it falls back to is the counter's default", watch.DAY_BURST == watch.pool_limits.DAY_PACE_DEFAULT["burst"])
print("ok")
