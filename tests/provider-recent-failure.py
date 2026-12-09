# -*- coding: utf-8 -*-
"""`provider-state` judges an account by its recent calls, not by its whole day, and counts a call where it was spent.

Measured 2026-11-05 on one gateway: an account answered about 390 calls until 08:21 UTC, then only 402 "API budget exhausted" (58 in the next
hour, 129 in the busiest). The row stayed `working` all day, because a provider was `failing` only when ALL of today's calls had failed - and
its failures were not even counted as its own: LiteLLM logs a call the router failed under the lane it was asked for (`model` = `strong`), and
the lane's name read as whichever provider the config listed last for it. 52 more rows of that lane were the gateway's own "No deployments
available", sent to nobody. Plain assertions, offline, the spend log replaced by recorded rows: `python3 tests/provider-recent-failure.py`.
The providers below are registry entries used as fixtures; the code under test names none.

  1. the spend groups: a row logged under a lane's name counts against the provider its address names; a row sent to nobody counts nowhere
  2. the recorded day: working by its totals, failing by its last hour, with the hour's 402 words - which the gate reads as a spent account
     (`quota_402`, the planner's pause)
  3. the bar: fewer than RECENT_MIN_FAILED failures are a bad minute, unless one is a 402 that says the budget is spent; one answer in the hour
     keeps it working; calls refused for a model outside the plan are not the account's
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="provider-recent-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["FREE_LLM_ETC"] = SCRATCH
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail)[:600] if detail else ""))


path = os.path.join(ROOT, "litellm", "provider-state")
loader = importlib.machinery.SourceFileLoader("provider_state_recent", path)
spec = importlib.util.spec_from_loader("provider_state_recent", loader)
pstate = importlib.util.module_from_spec(spec)
loader.exec_module(pstate)
quota_gate = pstate.quota_gate

REFUSING, OTHER = "mistral", "groq"                         # registry entries with an endpoint; which ones does not matter
REFUSING_BASE = "https://api.mistral.ai/v1/chat/completions"  # a spend row carries the request URL
OTHER_BASE = "https://api.groq.com/openai/v1"
BUDGET = json.dumps({"user_api_key_alias": "room-x", "error_information": {
    "error_code": "402", "error_message": '{"object":"error","message":"API budget exhausted.","type":"billing_api_budget_exhausted","code":"402"}'}})
OK = json.dumps({"user_api_key_alias": "room-x"})
NOW = time.time()


def line(model, status, group, base, provider, sent, count, meta):
    """One `spend_query` group as psql prints it (`-tA`): `identity.SPEND_SELECT`, the count, the 402 window, then the whole text."""
    sample = meta.replace("|", " ") if re.search(r"(^|[^0-9])402([^0-9]|$)", meta) else ""
    ident = ("dep-" + base.split("/")[2]) if sent and base else ""         # the deployment id: one per endpoint here
    return "|".join([base, provider, model, ident, group, status, str(count), sample, meta])


DAY = [line("mistral/vendor-code-model", "success", "strong-fb5", REFUSING_BASE, "mistral", True, 390, OK),
       line("strong", "failure", "strong", REFUSING_BASE, "mistral", True, 560, BUDGET),
       line("strong", "failure", "strong", "", "", False, 52, OK),
       line("openai/vendor-dense-model", "success", "strong", OTHER_BASE, "openai", True, 373, OK)]
HOUR = [line("strong", "failure", "strong", REFUSING_BASE, "mistral", True, 58, BUDGET),
        line("strong", "failure", "strong", "", "", False, 9, OK),
        line("openai/vendor-dense-model", "success", "strong", OTHER_BASE, "openai", True, 40, OK)]


def psql(rows_for):
    """`subprocess.run` for psql: the recorded day for a query from the day's start, the recorded hour for one from RECENT_SECONDS ago."""
    def run(command, **_kwargs):
        since = int(re.search(r"to_timestamp\((\d+)\)", command[-1]).group(1))
        out = rows_for(since)
        return types.SimpleNamespace(returncode=0, stdout="\n".join(out) + "\n", stderr="")
    return run


env = os.path.join(SCRATCH, ".env")
with open(env, "w", encoding="utf-8") as handle:
    handle.write("DATABASE_URL=postgresql://fixture:fixture@localhost:5432/fixture\n")
pstate.ENV_FILE = env
pstate.live_deployments = lambda: []          # the rows' own endpoints and the answered rows' ids say it all here
pstate.subprocess = types.SimpleNamespace(run=psql(lambda since: HOUR if since == int(NOW - pstate.RECENT_SECONDS) else DAY))

# ---- 1. the spend groups -------------------------------------------------------------------------------------------------------------------------------
print("1. where each spend group counts")
spend, note = pstate.spend_today(NOW)
refusing, other = spend.get(REFUSING) or {}, spend.get(OTHER) or {}
check("the account's 560 refusals logged under the lane's name are its own (by their address), with its 390 answers",
      refusing.get("calls") == 950 and refusing.get("failed") == 560, refusing)
check("...and not the provider the config listed last for the lane: that one has its 373 answers and no failure",
      other.get("calls") == 373 and other.get("failed") == 0, other)
check("the 52 rows the gateway answered itself (no deployment, no address) count against nobody",
      sum(row.get("calls", 0) for row in spend.values()) == 950 + 373, {k: v.get("calls") for k, v in spend.items()})
check("the last hour is read too: 58 calls, 58 failed, the 402's words kept",
      (refusing.get("recent") or {}).get("calls") == 58 and (refusing.get("recent") or {}).get("failed") == 58
      and "budget" in ((refusing.get("recent") or {}).get("error_text") or ""), refusing.get("recent"))

# ---- 2. the recorded day ----------------------------------------------------------------------------------------------------------------------------------
print("2. the recorded day")
day_only = dict(refusing)
day_only.pop("recent", None)
check("by the day's totals alone (the old rule) the account is working: 560 of 950 failed", pstate.served_state(day_only)[0] == "working")
state, note, row = pstate.served_state(refusing)
check("by its last hour it is failing, and the note says why", state == "failing" and "all 58 call(s) of the last 60 minutes failed" in note, (state, note))
check("...the row carries the hour's error class and 402 words", row.get("last_error") == "HTTP 402" and "budget" in (row.get("error_text") or ""), row)
check("the other provider of the lane answers in the hour: working", pstate.served_state(other)[0] == "working")
fault = pstate.refusal_402(row.get("last_error"), row.get("error_text"), note)
check("the 402 is read as quota_gate reads it: a spent allowance, a budget, not the owner's step", fault and fault["kind"] == "spent" and fault.get("budget"), fault)
written = {"written": NOW, "providers": {REFUSING: {"basket": REFUSING, "state": state, "last_error": row["last_error"], "note": note,
                                                    "error_text": row.get("error_text"), "error_kind": fault["kind"]}}}
check("...and the gate (and the planner's pause, `quota_pauses`) hold the account out from this row", REFUSING in quota_gate.quota_402(NOW, pstate=written, state={}),
      quota_gate.quota_402(NOW, pstate=written, state={}))

# ---- 3. the bar -----------------------------------------------------------------------------------------------------------------------------------------------
print("3. the bar")


def judged(hour, day_calls=500, day_failed=None):
    """`served_state` of a provider that answered most of its day, with `hour` as its last hour."""
    failed_count = hour.get("failed", 0) if day_failed is None else day_failed
    return pstate.served_state({"calls": day_calls, "failed": failed_count, "last_error": "", "recent": dict({"last_error": "HTTP 503"}, **hour)})


check("two 503s and nothing else in the hour are a bad minute: working", judged({"calls": 2, "failed": 2})[0] == "working")
check("three are not: failing", judged({"calls": 3, "failed": 3})[0] == "failing")
check("one 402 that says the budget is spent is enough (the gate holds the account on one)",
      judged({"calls": 1, "failed": 1, "last_error": "HTTP 402", "error_text": BUDGET})[0] == "failing")
check("one answer in the hour keeps it working, whatever failed beside it", judged({"calls": 40, "failed": 39})[0] == "working")
check("refusals for a model outside the account's plan are the model's: an hour of only those is no verdict on the account",
      judged({"calls": 5, "failed": 5, "model_refused": 5})[0] == "working")
check("no call in the hour: the day decides, as before", judged({}, day_calls=500, day_failed=10)[0] == "working"
      and pstate.served_state({"calls": 20, "failed": 20, "last_error": "HTTP 401"})[0] == "failing")

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
