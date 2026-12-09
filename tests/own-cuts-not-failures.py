# -*- coding: utf-8 -*-
"""A timeout the gateway made itself, and a 429, are no failure of the deployment: the failing mark, the slow flag and the rest read answers.

Measured 2026-10-25..31 on one gateway: the fastest strong head (one key at 10 requests a minute) was rested 8 times (10.5 h) and marked failing on its
strong lane twice (12 h), and each time the lane's head went to a route with a p50 of 62 s. The spend log held no 429 of it in the week - the key's own
counter (`call_meter`, tests/key-rpm-cap.py) kept it at its minute - and of its 964 timeouts, 459 were the planner's own time-box cutting it at 45-60 s
(every one stamped as a failed link too) and 352 a chain budget that had shortened its timeout. latency_plan already left a capped row out; it counted
the box cuts, and model-health counted both. Replayed over the week without the gateway's own cuts: 0 h failing on strong, one 30-minute rest.

Plain assertions, no database: `python3 tests/own-cuts-not-failures.py`. The SQL was run read-only against the measured gateway's spend log (strong
timeouts of that head 335 -> 19 in 7 days, its 24 h `broken` 148 -> 1).

  1. one rule: `latency_plan.OWN_CUT_ROW_SQL` / `OWN_CUT_LINK_SQL` (a chain-budget cap, or a box cut the request's `fl_box_cuts` names) is in the
     failing mark's and slow flag's query and in both of model-health's spend-log queries, applied to timeout classes only
  2. the rule is data of the request, never a provider or a model name
  3. a 429 is a rate signal: no failing mark (only timeout classes, empty and hung answers are failures there), no blame and no rest in model-health
     (`throttled` is not a blamed kind; a stamped 429 link is not counted at all)
"""
import atexit
import importlib.machinery
import importlib.util
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="own-cuts-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import latency_plan as lp                                     # noqa: E402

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

# 1. one rule, in every reader --------------------------------------------------------------------------------------------------------------------------
print("1. the gateway's own cuts are left out by one rule, in every reader")
check("a box cut is read from the request's own record (`fl_box_cuts`) and matched on the model", "fl_box_cuts" in lp.OWN_CUT_ROW_SQL
      and "cut->>'model' = model" in lp.OWN_CUT_ROW_SQL and "cut->>'model' = link->>'model'" in lp.OWN_CUT_LINK_SQL)
check("a chain-budget cap stays left out (`fl_capped` / `capped`)", "fl_capped" in lp.OWN_CUT_ROW_SQL and "link->>'capped'" in lp.OWN_CUT_LINK_SQL)

# The same rule, in Python, over the calls one read of the log gives (`latency_plan.stats_rows`, and model-health's counts of the same calls).
NOW, US = 1_800_000_000.0, 1000000


def call(age, status="failure", error="Timeout", meta=None, model="prov/model-a", seconds=30.0):
    start = int(round((NOW - age) * US))
    return {"start_us": start, "end_us": start + int(seconds * US), "model": model, "model_id": "id-" + model, "model_group": "strong", "status": status,
            "prompt_tokens": 100, "completion_tokens": 0, "api_base": "https://x/v1", "custom_llm_provider": "openai", "key_alias": "room-1",
            "error_information": {"error_class": error} if error else None, "spend_logs_metadata": meta}


calls = [call(60), call(120, meta={"fl_capped": "true"}), call(180, meta={"fl_box_cuts": [{"model": "prov/model-a"}]}),
         call(240, meta={"fl_box_cuts": [{"model": "prov/other"}]}), call(300, error="InternalServerError", meta={"fl_capped": "true"}),
         call(360, status="success", error=None, model="prov/model-d", meta={"fl_box_cuts": [{"model": "prov/model-a"}], "fl_failed_links": [
             {"model": "prov/model-b", "group": "strong-fb1", "error": "Timeout", "code": "408"}, {"model": "prov/model-c", "error": "Timeout", "capped": "true"},
             {"model": "prov/model-a", "error": "Timeout"}]})]
recent = lp.stats_rows(calls, NOW)[0]
timeouts = sorted((entry[0], round(NOW - entry[1])) for entry in recent if entry[2] is None)
check("the failing mark's and slow flag's rows leave out a row the gateway cut (chain cap or box) and a stamped link it cut, and count the rest",
      timeouts == [("prov/model-a", 60), ("prov/model-a", 240), ("prov/model-b", 360)], timeouts)
health._CALLS.update(at=None, since=None, rows=None, error="")
rows, error = health.rows_from_log(30, now=NOW, read=lambda columns, since: calls)
groups = {(r["model"], r["class"], bool(r.get("stamped"))): r["count"] for r in rows}
check("model-health's rows leave out a timeout the gateway made itself, by the same rule (and its stamped links, by the link rule)",
      not error and groups.get(("prov/model-a", "Timeout", False)) == 2 and groups.get(("prov/model-b", "Timeout", True)) == 1
      and ("prov/model-c", "Timeout", True) not in groups and ("prov/model-a", "Timeout", True) not in groups, groups)
check("only a timeout class is left out: a 5xx under a capped timeout still counts", groups.get(("prov/model-a", "InternalServerError", False)) == 1, groups)
old_calls = [dict(row, spend_logs_metadata={"rig_" + key[3:]: value for key, value in row["spend_logs_metadata"].items()} if row["spend_logs_metadata"] else None)
             for row in calls]
health._CALLS.update(at=None, since=None, rows=None, error="")
old_rows, old_error = health.rows_from_log(30, now=NOW, read=lambda columns, since: old_calls)
check("rows stored with the old `rig_` stamp names (capped, box cuts, failed links) are read by model-health as the new ones",
      not old_error and {(r["model"], r["class"], bool(r.get("stamped"))): r["count"] for r in old_rows} == groups)

# 2. data, not names ----------------------------------------------------------------------------------------------------------------------------------
print("2. the rule names no provider and no model")
names = set()
try:
    import provider_map
    names = {str(e.get("id") or "").lower() for e in provider_map.load().entries if e.get("id")}
except Exception:                                             # noqa: BLE001 - the words below still apply
    pass
text = (lp.OWN_CUT_ROW_SQL + lp.OWN_CUT_LINK_SQL).lower()
named = sorted(name for name in names if len(name) > 3 and re.search(r"\b%s\b" % re.escape(name), text))
check("no provider id of the registry appears in the rule", bool(names) and not named, named)
check("no model name either (the model is compared with the request's own record)", not re.search(r"qwen|gemini|llama|step-|nemotron|gpt", text))

# 3. a 429 is a rate signal ------------------------------------------------------------------------------------------------------------------------------
print("3. a 429 is a rate signal, never a failing or a health mark")
check("the failing mark counts only timeout classes as a failure of an attempt", "RateLimitError" not in lp.TIMEOUT_CLASSES)
check("model-health classes a 429 `throttled`", health.classify("RateLimitError", "429", "https://api.example") == "throttled")
check("and `throttled` is not a kind the route is blamed for (no blame, no rest)", "throttled" not in health.BLAMED)
stamped = [{"base": "https://api.example/v1", "provider": "", "model": "prov/model-a", "group": "strong", "status": "failure", "class": "RateLimitError",
            "code": "429", "count": 7, "min_prompt": 0, "mean_completion": 0.0, "tiny": 0, "chat": 0, "size_fault": False, "nothing": 0, "held": 0,
            "stamped": True}]
real_rows = health.rows_from_log
health.rows_from_log = lambda minutes: (stamped, "")
try:
    routes, _client, _err = health.gather(30)
finally:
    health.rows_from_log = real_rows
check("a stamped 429 link is not counted against the route at all", all(not entry.get("kinds") for entry in routes.values()), routes)

if failed:
    print("\n%d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("\nall claims hold")
