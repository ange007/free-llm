# -*- coding: utf-8 -*-
"""An account whose monthly allowance is used leaves the lanes until the month renews; a local model its runtime has no memory to load leaves
them while the runtime refuses.

Measured 2026-11-02..09 on one gateway (the spend log): a trial key answered every call "You are using a Trial key, which is limited
to 1000 API calls / month" - raised by LiteLLM as a 500 APIConnectionError, so neither the 402 rule nor the 429 rules saw it - 0 answers in 7
days while three lanes and two public names kept it. A local runtime's memory guard answered one model 49 of 49 times "loading <model> at
num_ctx 8192 needs about 4645 MB ...; the host has 3919 MB available", and four lanes kept it. Plain assertions, no pytest, no network:
`python3 tests/spent-month-and-memory.py`. The provider names below are registry fixtures; the code under test names none.

  1. the words: a monthly allowance is told from a per-minute limit
  2. the account check's record of such a refusal is a spent allowance (`quota_402`) until the 1st of next month, as a 402's is
  3. the gateway's own reading of the refusal holds the account out until the 1st
  4. a memory refusal is a refusal of that model, held for MEMORY_HOLD (not a day), keyless runtime included; a 429 is not one
"""
import atexit
import calendar
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="spent-month-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [cohere, ollama]\n")

import plan_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-112s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:600] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


TRIAL = ('litellm.APIConnectionError: Cohere_chatException - {"id":"x","message":"You are using a Trial key, which is limited to 1000 API '
         'calls / month. You can continue to use the Trial key for free or upgrade to a Production key with higher rate limits at '
         '\'https://dashboard.cohere.com/api-keys\'."}')
MINUTE = '{"message":"You are using a Trial key, which is limited to 20 API calls / minute. Please try again later."}'
FLOOR = ('litellm.APIConnectionError: Ollama_chatException - {"error": "ollama-floor: loading granite4:tiny-h at num_ctx 8192 needs about 4645 MB '
         '(measured 4389 MB when it last loaded + margin 256); the host has 3919 MB available (including reclaimable)"}')
NOW = time.time()
stamp = time.gmtime(NOW)
NEXT_MONTH = float(calendar.timegm((stamp.tm_year + (stamp.tm_mon == 12), stamp.tm_mon % 12 + 1, 1, 0, 0, 0)))

# 1 ---------------------------------------------------------------------------------------------------------------------------------
print("1. the words")
check("'limited to 1000 API calls / month' is a monthly allowance used", quota_gate.spent_month(TRIAL))
check("'monthly limit reached' is one too", quota_gate.spent_month("Your monthly usage limit has been reached"))
check("'limited to 20 API calls / minute' is a wait, not this", not quota_gate.spent_month(MINUTE))

# 2 ---------------------------------------------------------------------------------------------------------------------------------
print("2. the account check's record")
pstate = {"written": NOW, "providers": {"cohere": {"basket": "cohere", "state": "failing", "calls": 11, "failed": 11, "last_error": "HTTP 500",
                                                  "note": "", "error_text": TRIAL}}}
rows = quota_gate.quota_402(NOW, pstate=pstate, state={}, quota={})
row = rows.get("cohere") or {}
check("a failing account whose refusal says its month is used is a spent allowance (no 402 in it)", row.get("kind") == "spent", rows)
check("...back on the 1st of next month (UTC)", row.get("retry_at") == NEXT_MONTH, row)
check("...asked again within a day (the trial's own month may start another day)", row.get("next_check", 0) <= NOW + 24 * 3600 + 1, row)
check("...and the gateway's spent verdict holds it out", "cohere" in quota_gate.spent_now(NOW, quota={}, policy=os.environ["LITELLM_POLICY"],
                                                                                             pstate=pstate, state={}))
plain = {"written": NOW, "providers": {"cohere": dict(pstate["providers"]["cohere"], error_text=MINUTE)}}
check("a failing account whose words are a per-minute limit is not", "cohere" not in quota_gate.quota_402(NOW, pstate=plain, state={}, quota={}))

loader = importlib.machinery.SourceFileLoader("provider_state_for_month", os.path.join(ROOT, "litellm", "provider-state"))
spec = importlib.util.spec_from_loader("provider_state_for_month", loader)
provider_state = importlib.util.module_from_spec(spec)
loader.exec_module(provider_state)
fault = provider_state.refusal_402("HTTP 500", TRIAL, "")
check("the account check files the refusal's kind and words (what quota_402 and the planner's pause read)", (fault or {}).get("kind") == "spent", fault)
spend_group = {"model": "cohere/command-a-03-2025", "status": "failure", "model_group": "strong-fb4", "api_base": "https://api.cohere.com/v2/chat",
               "model_id": "id", "count": "11", "sample": "",
               # the spend log's metadata text: the words sit past its first 600 characters, as on the live row
               "detail": '{"status": "failure", "usage_object": "%s", "error_information": {"error_code": "500", "error_message": "%s"}}' % ("x" * 900, TRIAL.replace('"', "'"))}
tallied = provider_state.tally([spend_group], lambda fields: "cohere").get("cohere") or {}
check("...from the spend log: a group with no 402 keeps the words of a used month as its error text (its sample was the 402's only)",
      quota_gate.spent_month(tallied.get("error_text")) and (provider_state.refusal_402(tallied.get("last_error"), tallied.get("error_text"), "") or {}).get("kind") == "spent",
      tallied)
# Measured live 2026-11-09: another account's failed row carried the trial key's words in LiteLLM's fallback tail, and was read as spent.
TAIL = ("litellm.RateLimitError: RateLimitError: OpenAIException - you have reached your hourly usage limit. Received Model Group=strong-fb2\n"
        "Available Model Group Fallbacks=['strong-fb4']\nError doing the fallback: " + TRIAL)
check("words of a used month in the fallbacks' tail are another account's, not this call's", not quota_gate.spent_month(TAIL))
other_group = dict(spend_group, model="openai/gpt-oss:120b", api_base="https://ollama.com/v1",
                   detail=json.dumps({"status": "failure", "error_information": {"error_code": "429", "error_message": TAIL}}))
other = provider_state.tally([other_group], lambda fields: "ollama_cloud").get("ollama_cloud") or {}
check("...so the account check files no used month for the account whose row carried them",
      not quota_gate.spent_month(other.get("error_text")) and not provider_state.refusal_402(other.get("last_error"), other.get("error_text"), ""), other)
check("...and the gateway's own reading holds nothing for them", quota_gate.learn_balance({"model": "openai/gpt-oss:120b", "api_base": "https://ollama.com/v1"}, TAIL, NOW) is None)

# 3 ---------------------------------------------------------------------------------------------------------------------------------
print("3. the gateway's own reading")
found = quota_gate.learn_balance({"model": "cohere/command-a-03-2025"}, TRIAL, NOW)
check("a call refused with those words holds the account out until the 1st", found == ("cohere", NEXT_MONTH), found)
check("a per-minute refusal does not", quota_gate.learn_balance({"model": "cohere/command-a-03-2025"}, MINUTE, NOW) is None)
EVENT_PARAMS = {"api_base": "https://api.cohere.com/v2/chat", "custom_llm_provider": "cohere_chat", "model_info": {"id": "d-trial"},
                "metadata": {"deployment": "cohere/command-a-03-2025", "model_group": "strong-fb4"}}     # what the live failure event carried: no route of its own
found = quota_gate.learn_balance(EVENT_PARAMS, TRIAL, NOW)
check("...also from a failure event whose params name only the endpoint (the route is read from the deployment)", found == ("cohere", NEXT_MONTH), found)


class Trial(Exception):
    status_code = 500


trial_gate = quota_gate.QuotaGate()
trial_gate._learn_from_failure({"model": "command-a-03-2025", "exception": Trial(TRIAL), "litellm_params": dict(EVENT_PARAMS)})
check("the gate's failure callback holds the account out until the 1st", (trial_gate._learned.get("cohere") or (None,))[0] == NEXT_MONTH,
      trial_gate._learned)

# 4 ---------------------------------------------------------------------------------------------------------------------------------
print("4. a runtime with no memory for the model")
check("the guard's answer is a refusal of the model", bool(plan_limits.model_refusal(500, FLOOR)), plan_limits.model_refusal(500, FLOOR))
check("...and of a memory kind", plan_limits.memory_refusal(FLOOR))
check("the runtime's own words are too", plan_limits.memory_refusal("model requires more system memory (9.1 GiB) than is available (3.8 GiB)"))
check("a 429 with memory words is a wait, not a refusal", not plan_limits.model_refusal(429, FLOOR))


class Refusal(Exception):
    status_code = 500


gate = quota_gate.QuotaGate()
event = {"model": "granite4:tiny-h", "exception": Refusal(FLOOR), "custom_llm_provider": "ollama_chat",
         "litellm_params": {"api_base": "http://127.0.0.1:11434", "custom_llm_provider": "ollama_chat", "model_info": {"id": "d-local"},
                            "metadata": {"deployment": "ollama_chat/granite4:tiny-h", "model_group": "code-local"}}}
gate._learn_from_failure(event)
pool = quota_gate.event_pool(event, event["litellm_params"])
hold = quota_gate.HOLDS.get(pool)
check("the keyless runtime's model is held out of every lane", hold is not None, (pool, quota_gate.HOLDS))
check("...for MEMORY_HOLD, not a day", hold is not None and abs(hold[0] - (NOW + plan_limits.MEMORY_HOLD)) < 60, hold)
spent = quota_gate.spent_now(time.time(), quota={}, policy=os.environ["LITELLM_POLICY"], pstate={}, state={})
deployment = {"litellm_params": {"model": "ollama_chat/granite4:tiny-h", "api_base": "http://127.0.0.1:11434"}, "model_info": {"id": "d-local"}}
check("...so the filter leaves it out", not quota_gate.keep(deployment, spent), spent)
store = plan_limits.load()
row = plan_limits.row_for(store, pool[0], pool[1], time.time()) if pool else None
check("...and the planner's store refuses it for MEMORY_HOLD", bool(row) and plan_limits.unusable(row, time.time())
      and float(row.get("refused_until") or 0) <= time.time() + plan_limits.MEMORY_HOLD + 60, row)

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
