# -*- coding: utf-8 -*-
"""A dead head of a seldom-asked lane stays marked failing.

Measured 2026-11-10: a route that answered 0 of 8 calls on 2026-11-06 and 0 of 6 on 2026-11-08 headed the `lead` lane again, because `lead` gets 2 to 8 calls a day: an hour never holds
the `streak` calls the streak leg of `latency_plan.failing_verdict` needs, so the mark was let go at `max_age` (6 h) every time. With fewer than `streak` calls in the hour the last `streak`
calls over `streak_window` (24 h) are read; the mark is let go at max age only when they are not all failures. Plain assertions: `python3 tests/seldom-lane-dead-head.py`.

  1. the rule is data: `streak_window` is 24 h by default, the policy's `head_failing.streak_hours` overrides it
  2. 0 answered of the last 2 calls over 10 h (one of them in the hour) marks the lane's head, and a standing mark stands past `max_age` over them
  3. one answered call among the last 2 lets it go at `max_age` (and marks nothing new)
  4. a lane with `streak` calls in the hour is judged as before (tests/head-failing.py)
"""
import importlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


lp = importlib.import_module("latency_plan")
answering = importlib.import_module("modelplan.answering")
settings = importlib.import_module("modelplan.settings")
RULES = answering.head_failing_rules(None)
HEAD = "openai/vendor/dead-head"
NOW = 1_800_000_000.0
HOUR = 3600.0


def config():
    return {"model_list": [{"model_name": "lead", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
                           {"model_name": "lead-fb1", "litellm_params": {"model": "mistral/vendor/other", "timeout": 120}, "model_info": {}}]}


def stats(*calls):
    """`calls`: (hours ago, answered) of the head on `lead`."""
    return lp.build_stats([[HEAD, NOW - hours * HOUR, 30.0 if ok else None, "lead"] for hours, ok in calls], {})


check("1. the span is a rule of the policy: 24 h by default, `head_failing.streak_hours` overrides it",
      RULES["streak_window"] == 24 * HOUR == 3600.0 * settings.HEAD_FAILING_STREAK_HOURS
      and answering.head_failing_rules({"head_failing": {"streak_hours": 48}})["streak_window"] == 48 * HOUR)

cfg = config()
lp.adapt_cfg(cfg, stats((10, False), (0.2, False)), NOW, fail_rules=RULES)
check("2a. 0 answered of the last 2 calls, one 10 h old and one in the hour: the head is marked failing", lp.failing(cfg) == {("lead", HEAD): True}, str(lp.failing(cfg)))
cfg = config()
lp.adapt_cfg(cfg, stats((12, False), (10, False)), NOW, fail_rules=RULES)
check("2a'. the same two failures with no call in the hour mark nothing (old evidence alone marks nothing: tests/head-failing.py)", lp.failing(cfg) == {}, str(lp.failing(cfg)))

marked = config()
for row in marked["model_list"][:1]:
    row["model_info"]["adapt"] = {"failing": True, "failing_at": NOW - 8 * HOUR}
report = lp.adapt_cfg(marked, stats((12, False), (10, False)), NOW, fail_rules=RULES)
check("2b. a mark 8 h old (past max_age 6 h) over those two failures stands: no flip, nothing reported", lp.failing(marked) == {("lead", HEAD): True} and not report["failing"], str(report["failing"]))

older = config()
older["model_list"][0]["model_info"]["adapt"] = {"failing": True, "failing_at": NOW - 8 * HOUR}
lp.adapt_cfg(older, stats((30, False), (28, False)), NOW, fail_rules=RULES)
check("2c. the same two failures older than the span are no evidence: the mark is let go at max age", lp.failing(older) == {}, str(lp.failing(older)))

answered = config()
answered["model_list"][0]["model_info"]["adapt"] = {"failing": True, "failing_at": NOW - 8 * HOUR}
lp.adapt_cfg(answered, stats((12, False), (10, True)), NOW, fail_rules=RULES)
check("3a. one answered call among the last 2: the mark past max_age is let go", lp.failing(answered) == {}, str(lp.failing(answered)))
fresh = config()
lp.adapt_cfg(fresh, stats((12, False), (10, True)), NOW, fail_rules=RULES)
check("3b. ...and the same calls mark nothing", lp.failing(fresh) == {})
young = config()
young["model_list"][0]["model_info"]["adapt"] = {"failing": True, "failing_at": NOW - 2 * HOUR}
lp.adapt_cfg(young, stats((12, False), (10, True)), NOW, fail_rules=RULES)
check("3c. a young mark with one answer among the last 2 stays until max age (as before)", lp.failing(young) == {("lead", HEAD): True})

busy = config()
lp.adapt_cfg(busy, stats(*([(0.1, True)] * 16 + [(0.05, False), (0.04, False)])), NOW, fail_rules=RULES)
check("4. a busy hour is judged by its share alone: two failures after 16 answers mark nothing", lp.failing(busy) == {}, str(lp.failing(busy)))

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all seldom-lane-dead-head checks hold")
