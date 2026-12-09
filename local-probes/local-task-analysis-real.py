# -*- coding: utf-8 -*-
"""Runs on the gateway host: compares the heuristic reading against a REAL LLM reading for each
real task, using the live proxy at 127.0.0.1:4000. The classifier lane is `fast`."""
import json
import os
import sys

TA_DIR = os.environ.get("TA_TEST_DIR", "/tmp/ta-test")
sys.path.insert(0, TA_DIR)
os.chdir(TA_DIR)
os.environ["TASK_ANALYSIS_LLM_BASE_URL"] = "http://127.0.0.1:4000"
os.environ["TASK_ANALYSIS_TIMEOUT_SECONDS"] = "30"
os.environ["TASK_ANALYSIS_CLASSIFIER_LANE"] = "fast"
import task_analysis as ta

tasks = json.load(open(os.path.join(TA_DIR, "real-tasks.json"), encoding="utf-8"))
for item in tasks:
    title = item["title"]
    h = ta.analyze({"task": item["task"], "mode": "heuristic"})
    try:
        l = ta.analyze({"task": item["task"], "mode": "llm"})
        m = l["metadata"]
        meta = "llm_used=%s sec=%s" % (m["llm_used"], m["classifier_seconds"])
        a = l["analysis"]
    except ta.InputError as e:
        l, a, meta = None, None, "refused: %s" % str(e)[:50]
    ha = h["analysis"]
    print("=" * 104)
    print("TASK:", title[:92])
    print("  H  type=%-11s c=%d r=%d s=%d u=%d v=%d conf=%.2f decomp=%-11s strat=%-17s" % (
        ha["task_type"], ha["complexity"], ha["risk"], ha["scope"], ha["uncertainty"],
        ha["verifiability"], ha["confidence"], ha["decomposition"], h["recommendation"]["strategy"]))
    if l:
        print("  L  type=%-11s c=%d r=%d s=%d u=%d v=%d conf=%.2f decomp=%-11s strat=%-17s  %s" % (
            a["task_type"], a["complexity"], a["risk"], a["scope"], a["uncertainty"],
            a["verifiability"], a["confidence"], a["decomposition"], l["recommendation"]["strategy"], meta))
        extra = [s for s in l["signals"] if s.startswith("llm:")]
        print("      llm_signals:", "; ".join(extra)[:140] if extra else "(none extra)")
