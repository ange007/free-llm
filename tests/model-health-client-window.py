# -*- coding: utf-8 -*-
"""health.json says which window `client_faults.window` counts.

`client_faults.window` is the count of the last fast step that read ok (the widest of FAST_STEPS = 30, 120, 360 min), but health.json named that width
nowhere: `windows.fast_minutes` is the widest window any ROUTE needed (a quiet fleet: 30) while the client count covered 360, so a reader had to print
"<n> in the fast window (its width is not in this health.json)" (measured 2026-10-19 in an operator's digest). `client_faults.window_minutes` now holds
the step `window` was read over; 0 when no step read ok. Offline: the spend-log reads are replaced by fixtures and nothing is written. Plain assertions:
`python3 tests/model-health-client-window.py`.

  1. every fast step answered (the 360 step the last): window_minutes is 360, and `window` is that step's count
  2. only the 30 step answered (120 and 360 could not read the log): window_minutes is 30 and `window` is the 30 step's count
  3. the 30 and 120 steps answered and 360 did not: 120
  4. no fast step answered: 0 (the fallback window has no client count at all)
"""
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="model-health-window-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


path = os.path.join(ROOT, "litellm", "model-health")
loader = importlib.machinery.SourceFileLoader("model_health", path)
health = importlib.util.module_from_spec(importlib.util.spec_from_loader("model_health", loader))
loader.exec_module(health)

ROUTE = "prov|model-a"


def counters():
    return {"ok": 50, "kinds": {}, "ceiling": 0, "answers": 0, "tiny": 0, "completion_sum": 0.0}


def run(readable):
    """health.json as `main()` would write it when only the fast steps in `readable` could read the log (the slow day always can)."""
    written = []

    def gather(minutes):
        if minutes != health.SLOW_HOURS * 60 and minutes not in readable:
            return {}, {"count": 0, "reasons": {}}, "the log could not be read"
        # a client count that differs by window, so a count read over the wrong step shows
        return {ROUTE: counters()}, {"count": minutes // 10, "reasons": {"x 400": minutes // 10}}, ""

    health.gather = gather
    health.purposes_from_log = lambda hours=None: ({}, "")
    health.load_previous = lambda: {}
    health.say = lambda text: None
    health.say_purposes = lambda purposes: None
    health.notify_purposes = lambda purposes: None
    health.write_atomic = lambda payload: written.append(payload)
    old_argv = sys.argv
    sys.argv = ["model-health"]
    try:
        code = health.main()
    finally:
        sys.argv = old_argv
    return code, (written[-1] if written else None)


print("1. every fast step answered")
code, out = run({30, 120, 360})
faults = (out or {}).get("client_faults") or {}
check("main() wrote health.json", code == 0 and out is not None, code)
check("window_minutes is the last step, 360", faults.get("window_minutes") == 360, faults)
check("window is that step's count (36), day is the day's (144)", (faults.get("window"), faults.get("day")) == (36, 144), faults)
check("the existing keys are still there", {"day", "window", "reasons", "note"} <= set(faults), sorted(faults))

print("2. only the 30 step answered")
code, out = run({30})
faults = (out or {}).get("client_faults") or {}
check("window_minutes is 30", faults.get("window_minutes") == 30, faults)
check("window is the 30 step's count (3)", faults.get("window") == 3, faults)

print("3. the 30 and 120 steps answered")
code, out = run({30, 120})
faults = (out or {}).get("client_faults") or {}
check("window_minutes is 120 and window its count (12)", (faults.get("window_minutes"), faults.get("window")) == (120, 12), faults)

print("4. no fast step answered")
code, out = run(set())
faults = (out or {}).get("client_faults") or {}
check("window_minutes is 0 and window is 0", (faults.get("window_minutes"), faults.get("window")) == (0, 0), faults)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
