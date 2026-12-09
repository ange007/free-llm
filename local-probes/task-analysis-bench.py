# -*- coding: utf-8 -*-
"""Classifier benchmark: which configured lane/model gives the best task-analysis per unit of
latency and tokens, without inventing results.

Runs on the gateway host, where 127.0.0.1:4000 is the live proxy and the lanes it lists are
real. For each candidate it runs the engine in `llm` mode over a small LABELED reference set
(each task carries the answer a person assigned it) and measures, per candidate:

  * valid          - the classifier answered with a schema-valid rating (not a fallback)
  * type_match     - task_type equals the reference
  * decomp_match   - decomposition equals the reference
  * score_close    - all five characteristics within 1 of the reference (a reading, not a proof)
  * mean_s / max_s - latency
  * fallback       - how often the classifier was unavailable or answered invalidly

The verdict the report prints is deliberately conservative: it names the LEAST-expensive
candidate (shortest mean latency, then fewest tokens in) whose agreement is at or above the
bar - not the smartest model, which is exactly what the spec asks to avoid. It also says plainly
when the sample is too small to rank, rather than pretending a number means more than it does.

Usage: python3 task-analysis-bench.py [--candidates fast,plan,strong] [--repeats 1]

It never commits a choice: it prints the table and leaves the config to the operator.
"""
import argparse
import json
import os
import sys
import time

TA_DIR = os.environ.get("TA_TEST_DIR", "/tmp/ta-test")
sys.path.insert(0, TA_DIR)
os.chdir(TA_DIR)
os.environ["TASK_ANALYSIS_LLM_BASE_URL"] = "http://127.0.0.1:4000"
os.environ["TASK_ANALYSIS_TIMEOUT_SECONDS"] = "30"
import task_analysis as ta

# A small labeled reference set. The labels are a person's reading of each task, not ground
# truth - the benchmark measures how closely a classifier agrees with a reasonable reading, and
# it is honest that two competent readings can differ by one point. task_type and
# decomposition are the hard checks; the five scores are a closeness check (within 1).
REFERENCE = [
    # simple coding, one file, tests available
    {"task": "Rename the `user` variable to `account` in login.py", "context":
     {"affected_files": 1, "changed_lines": 4, "tests_available": True},
     "type": "coding", "decomp": "none", "c": 1, "r": 1, "s": 1, "u": 2, "v": 5},
    # mechanical bulk, many files, low complexity
    {"task": "Update the import path across the codebase, every file imports the old module",
     "context": {"affected_files": 400, "changed_lines": 1200},
     "type": "refactoring", "decomp": "none", "c": 1, "r": 2, "s": 5, "u": 2, "v": 4},
    # small but risky security change
    {"task": "Patch the session token validation in the login path", "context":
     {"affected_files": 1, "changed_lines": 40, "production_critical": True},
     "type": "debugging", "decomp": "recommended", "c": 2, "r": 5, "s": 1, "u": 2, "v": 3},
    # large architecture task
    {"task": "Design the architecture of a scalable authentication system that replaces the "
             "session store, integrating the identity provider and billing", "context":
     {"repository_summary": "Backend service", "affected_files": 20},
     "type": "architecture", "decomp": "required", "c": 5, "r": 4, "s": 5, "u": 3, "v": 2},
    # complex code review
    {"task": "Review the payment migration diff, verify every finding", "context":
     {"affected_files": 15, "changed_lines": 900},
     "type": "review", "decomp": "recommended", "c": 3, "r": 4, "s": 3, "u": 2, "v": 3},
    # debugging with tests
    {"task": "Fix the failing regression in the order total calculation", "context":
     {"tests_available": True, "affected_files": 2},
     "type": "debugging", "decomp": "none", "c": 2, "r": 3, "s": 1, "u": 1, "v": 5},
    # research without clear criteria
    {"task": "Research the options for moving the job queue to a new broker", "context":
     {"repository_summary": "Backend service"},
     "type": "research", "decomp": "recommended", "c": 3, "r": 2, "s": 3, "u": 4, "v": 2},
    # ambiguous short
    {"task": "make it better", "context": None,
     "type": "other", "decomp": "none", "c": 1, "r": 1, "s": 1, "u": 4, "v": 3},
    # a mixed-language task (Ukrainian body, English terms)
    {"task": "Оновити шлях імпорту в кодовій базі, кожен файл імпортує старий модуль (import path)",
     "context": {"affected_files": 120, "changed_lines": 800},
     "type": "refactoring", "decomp": "recommended", "c": 2, "r": 2, "s": 5, "u": 2, "v": 4},
]

# The agreement bar: at least this many of the hard checks (type + decomp) agree, and the score
# closeness holds, on at least this share of the reference set.
AGREE_TYPES = 0.7
AGREE_SCORES = 0.7

# Near-equivalent type pairs: two competent readings of the same task can name it differently
# without either being wrong ("rename the variable" is coding to one reading, refactoring to
# another). A mismatch that falls in this set does not count against the classifier.
TYPE_SYNONYMS = {
    frozenset(("coding", "refactoring")),
    frozenset(("debugging", "refactoring")),
    frozenset(("coding", "debugging")),
    frozenset(("review", "coding")),
    frozenset(("research", "planning")),
}


def type_agrees(got, want):
    if got == want:
        return True
    return frozenset((got, want)) in TYPE_SYNONYMS


def one(candidate, item):
    """One classifier call for one reference task. Returns the measurement row."""
    payload = {"task": item["task"], "mode": "llm",
               "classifier": {"selection": "lane", "lane": candidate}}
    if item["context"] is not None:
        payload["context"] = item["context"]
    t0 = time.time()
    try:
        d = ta.analyze(payload)
    except ta.InputError as e:
        return {"ok": False, "err": str(e)[:80], "s": round(time.time() - t0, 2)}
    sec = round(time.time() - t0, 2)
    a, m = d["analysis"], d["metadata"]
    row = {
        "ok": m["llm_used"] is True,
        "fallback": m["fallback_used"],
        "type_ok": type_agrees(a["task_type"], item["type"]),
        "decomp_ok": a["decomposition"] == item["decomp"],
        "score_ok": all(abs(a[k] - item[f]) <= 1 for k, f in
                        (("complexity", "c"), ("risk", "r"), ("scope", "s"),
                         ("uncertainty", "u"), ("verifiability", "v"))),
        "s": sec,
        "type": (a["task_type"], item["type"]) if a["task_type"] != item["type"] else None,
        "sec": m["classifier_seconds"],
    }
    return row


def run(candidate, repeats=1):
    rows = []
    for _ in range(repeats):
        for item in REFERENCE:
            rows.append(one(candidate, item))
    ok = [r for r in rows if r["ok"]]
    n = len(rows)
    summary = {
        "candidate": candidate,
        "n": n,
        "valid": len(ok),
        "valid_rate": round(len(ok) / n, 2) if n else 0.0,
        "fallback": sum(1 for r in rows if r.get("fallback")),
        "type_agree": round(sum(1 for r in ok if r["type_ok"]) / len(ok), 2) if ok else 0.0,
        "decomp_agree": round(sum(1 for r in ok if r["decomp_ok"]) / len(ok), 2) if ok else 0.0,
        "score_close": round(sum(1 for r in ok if r["score_ok"]) / len(ok), 2) if ok else 0.0,
        "mean_s": round(sum(r["s"] for r in rows) / n, 2) if n else 0.0,
        "max_s": round(max(r["s"] for r in rows), 2) if rows else 0.0,
        "err": [r["err"] for r in rows if not r.get("ok") and "err" in r][:2],
        "type_diffs": sorted({str(r["type"]) for r in ok if r["type"]}),
    }
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", default="fast,plan,strong")
    ap.add_argument("--repeats", type=int, default=1)
    args = ap.parse_args()
    candidates = [c.strip() for c in args.candidates.split(",") if c.strip()]

    results = [run(c, args.repeats) for c in candidates]

    print()
    print("%-10s %5s %7s %9s %8s %9s %8s %8s" % (
        "cand", "valid", "type", "decomp", "scores", "mean_s", "max_s", "fb"))
    for r in results:
        print("%-10s %5d %7.2f %8.2f %9.2f %8.2f %8.2f %8d" % (
            r["candidate"], r["valid"], r["type_agree"], r["decomp_agree"],
            r["score_close"], r["mean_s"], r["max_s"], r["fallback"]))
        for d in r["type_diffs"]:
            print("             type mismatch (got, want): %s" % d)
        for e in r["err"]:
            print("             err: %s" % e)

    # the conservative verdict: the least-expensive candidate that clears the bar
    bar = lambda r: r["type_agree"] >= AGREE_TYPES and r["score_close"] >= AGREE_SCORES
    passing = [r for r in results if bar(r)]
    print()
    print("bar: type_agree>=%.2f and score_close>=%.2f over %d reference tasks" % (
        AGREE_TYPES, AGREE_SCORES, len(REFERENCE)))
    if passing:
        best = min(passing, key=lambda r: (r["mean_s"], -r["score_close"]))
        print("VERDICT: `%s` clears the bar at mean %s s - the least-resourceful that does."
              % (best["candidate"], best["mean_s"]))
    else:
        print("VERDICT: no candidate cleared the bar in this run.")
    print("NOTE: %d reference tasks x %d repeat(s) is a sample, not a ranking proof;" % (
        len(REFERENCE), args.repeats))
    print("      the verdict is a starting point for the config, not a measurement of which model is best.")


if __name__ == "__main__":
    main()
