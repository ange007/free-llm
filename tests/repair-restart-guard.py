# -*- coding: utf-8 -*-
"""Prove `model-repair` can tell an absent proxy from a bad model, with no gateway anywhere near it.

The bug this guards against is expensive and slow to reproduce in real life: a repair restarts the proxy,
probes every tier while it is still loading its deployments, reads the resulting `Connection refused` as
"the repair broke what was working", and restores the previous config over a healthy one. That happened
twelve times in twelve hours before `settle()`/`proxy_fault()` existed.

Two claims, both offline:

  1. `proxy_fault()` says yes to the ways an absent proxy fails and no to the ways a model fails
  2. `settle()` reloads through `--now` and reports readiness as a fact, not as an elapsed timer

What is *not* claimed here: the rollback branch in `main()` itself, which needs a live gateway, a config
snapshot and a lock file. Only the two functions it decides with are exercised.
"""
import importlib.machinery                              # noqa: E402 - the tool has no .py suffix, so the
import importlib.util                                  # loader has to be named explicitly
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# The tools import their helpers by bare name: lib/ (tool_probe, budget_gate, ...) and the modules and
# package beside the tools. install.sh puts them where a host looks; a checkout names them here.
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
import provider_map                                                    # noqa: E402,F401  (this checkout's, before tool_probe puts a host's installed copy first on the path)
REPAIR_PATH = os.path.join(HERE, "..", "litellm", "model-repair")
spec = importlib.util.spec_from_file_location(
    "repair", REPAIR_PATH, loader=importlib.machinery.SourceFileLoader("repair", REPAIR_PATH))
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)

failed = []


def check(claim, got, want):
    if got != want:
        failed.append("%s: got %r, wanted %r" % (claim, got, want))
        print("  FAIL  %s: got %r, wanted %r" % (claim, got, want))
    else:
        print("  ok    %s" % claim)


# 1. The proxy is missing, not the model --------------------------------------------------------------
print("1. proxy_fault() separates an absent proxy from a bad model")

# Every one of these is the proxy being unreachable or not yet holding the config on disk. A tier that
# answered before the repair and says one of these afterwards has not been asked, so it has not regressed.
for detail in ("Connection refused",
               "<urlopen error [Errno 111] Connection refused>",
               "connection reset by peer",
               "RemoteDisconnected: Remote end closed connection without response",
               "Invalid model name passed in model=code",
               "[Errno 99] Cannot assign requested address",
               "The read operation timed out",
               "HTTP 502: Bad Gateway",
               "503 Service Unavailable",
               "504 Gateway Timeout"):
    check("absent proxy: %s" % detail[:46], repair.proxy_fault(detail), True)

# These are answers. The proxy took the question and something further down said no - which is exactly the
# case a rollback exists for, and must not be swallowed.
for detail in ("no tool call in the answer",
               "429 openrouter_free_tier_daily",
               "401 AuthenticationError: invalid api key",
               "the model replied with prose",
               "context window exceeded"):
    check("a real failure: %s" % detail[:46], repair.proxy_fault(detail), False)


# 2. settle() waits for a fact ------------------------------------------------------------------------
print("2. settle() reloads with --now and believes /health/readiness, not the clock")

asked = {}


def fake_run(cmd, timeout=1800):
    asked["cmd"] = list(cmd)
    asked["timeout"] = timeout
    return 0, "reloaded\n"


repair.run = fake_run
repair.proxy_ready = lambda seconds=5: True

check("a ready proxy settles", repair.settle("a test"), True)
check("the reload goes through litellm-reload",
      os.path.basename(asked["cmd"][0]), "litellm-reload")
check("--now is passed, so the debounce is skipped", "--now" in asked["cmd"], True)
check("the reason travels with it", "--why" in asked["cmd"], True)
check("the reason names the tool", asked["cmd"][-1].startswith("model-repair: "), True)

# The one case `--now` cannot cover: another caller already holds the reload lock, so `litellm-reload`
# returns 0 at once without restarting anything. A timer would call that settled; the readiness poll does
# not, and the caller gets False so it can refuse to judge a probe on it.
repair.proxy_ready = lambda seconds=5: False
started = time.time()
check("a proxy that never answers does not settle", repair.settle("a test", seconds=1), False)
check("and it gave up inside its own budget, not the default one",
      time.time() - started < repair.SETTLE_WAIT, True)

repair._NOTABLE[:] = []                    # the [!!] line above is a fixture, not news for a human
print("" if failed else "\nboth claims hold")
if failed:
    print("\n%d check(s) failed" % len(failed))
sys.exit(1 if failed else 0)
