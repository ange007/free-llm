# -*- coding: utf-8 -*-
"""A 429 from one model holds that model - whatever lane or link it came on - and a 429 that names another model's quota holds that model too.

Measured 2026-11-03/04 on the live gateway: `gemini-3.5-flash` answered 120 Google 429s on the direct `auto` group (13:00-14:18) and the journal has no
`quota_gate: hold` line for them; the 429 body names another model's quota (`model: gemini-3.6-flash`, GenerateRequestsPerDayPerProjectPerModel, `retryDelay`).

The replays below are the error text of a real 429 (spend log row) handed to the failure callback the way LiteLLM hands it. Plain assertions, no pytest,
no litellm, no network: `python3 tests/model-429-hold.py`.
"""
import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="model-429-hold-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["GEMINI_API_KEY"] = "fixture-secret-gemini"
sys.modules["litellm"] = None
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [google]\n")

import call_meter                                            # noqa: E402
import pool_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-112s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


class Provider429(Exception):
    status_code = 429


def body(model, quota_id, delay, per="day"):
    """The error text of a Google 429 as the spend log keeps it (the bytes repr of the body, then the router's trailer)."""
    return ('litellm.RateLimitError: GeminiException - b\'{\\n  "error": {\\n    "code": 429,\\n    "message": "You exceeded your current quota. \\\\n* Quota exceeded for metric: '
            'generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, model: %s, description: Generate content requests per %s limit exceeded '
            'on Free Tier.\\\\nPlease retry in 17h41m32.797754967s.",\\n    "status": "RESOURCE_EXHAUSTED",\\n    "details": [\\n      {\\n        "@type": "type.googleapis.com/google.rpc.QuotaFailure",\\n'
            '        "violations": [\\n          {\\n            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",\\n'
            '            "quotaId": "%s",\\n            "quotaDimensions": {\\n              "location": "global",\\n              "model": "%s"\\n            },\\n'
            '            "quotaValue": "20"\\n          }\\n        ]\\n      },\\n      {\\n        "@type": "type.googleapis.com/google.rpc.RetryInfo",\\n'
            '        "retryDelay": "%ds"\\n      }\\n    ]\\n  }\\n}\\n\'. Received Model Group=auto\nAvailable Model Group Fallbacks=[\'smart-reserve\']\n'
            % (model, per, quota_id, model, delay))


def event(route, group, text, n=1):
    """A failure event as LiteLLM 1.99.0 hands it to a callback (see tests/flight-key.py): the model without the provider prefix, the route in the metadata."""
    prefix, model = route.split("/", 1)
    params = {"api_base": "", "api_key": os.environ["GEMINI_API_KEY"], "custom_llm_provider": prefix,
              "model_info": {"id": "dep-%s-%d" % (group, n)}, "metadata": {"deployment": route, "model_group": group}}
    return {"model": model, "custom_llm_provider": prefix, "api_key": "not-the-deployments", "litellm_params": params,
            "exception": Provider429(text), "traceback_exception": ""}


def fresh():
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._POOL_BY_ID.clear()


gate = quota_gate.QuotaGate()
KEY = quota_gate._key_name(os.environ["GEMINI_API_KEY"])
PER_DAY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
now = time.time()

print("1. a per-day 429 on a fallback link and on the direct group holds the model that answered it")
for route, group in (("gemini/gemini-3.7-flash", "lead-fb1"), ("gemini/gemini-3.8-flash", "lead-fb6"), ("gemini/gemini-3.5-flash", "auto")):
    fresh()
    model = route.split("/", 1)[1]
    gate._learn_from_failure(event(route, group, body(model, PER_DAY, 63692)))
    check("%-26s on %-9s holds (%s, %s) until its reset, not a minute" % (route, group, KEY, model),
          (KEY, model) in quota_gate.HOLDS and quota_gate.HOLDS[(KEY, model)][0] - now > 3600, quota_gate.HOLDS)

print("2. a 429 that names another model's quota holds that model too")
fresh()
gate._learn_from_failure(event("gemini/gemini-3.5-flash", "auto", body("gemini-3.6-flash", PER_DAY, 63692)))
check("gemini-3.5-flash's own pool is held", (KEY, "gemini-3.5-flash") in quota_gate.HOLDS, list(quota_gate.HOLDS))
check("and the pool of gemini-3.6-flash, whose quota the body names", (KEY, "gemini-3.6-flash") in quota_gate.HOLDS, list(quota_gate.HOLDS))
check("both holds are published for the scripts outside the proxy", all(quota_gate.hold_label((KEY, m)) in quota_gate.holds_now(now) for m in ("gemini-3.5-flash", "gemini-3.6-flash")))

print("3. a 429 without a hint holds 60 s and doubles to 900 s while the 429s continue")
fresh()
steps = []
t = now
for i in range(7):
    gate._hold_from(event("gemini/gemini-3.7-flash", "lead-fb1", "litellm.RateLimitError: slow down", i), {}, True, now=t)
    row = quota_gate.HOLDS[(KEY, "gemini-3.7-flash")]
    steps.append(int(row[1]))
    t = row[0] + 1
check("60, 120, 240, 480, 900, 900", steps[:6] == [60, 120, 240, 480, 900, 900], steps)

print("4. a 429 that names its own model's quota holds only that model")
fresh()
gate._learn_from_failure(event("gemini/gemini-3.7-flash", "lead-fb1", body("gemini-3.7-flash", PER_DAY, 63692)))
check("only gemini-3.7-flash is held", [p[1] for p in quota_gate.HOLDS] == ["gemini-3.7-flash"], list(quota_gate.HOLDS))

print("5. a stream the router fails to open (LiteLLM runs no failure callback for it) holds the model that answered 429, and leaves flight")
ROUTE = "gemini/gemini-3.5-flash"
DEPLOYMENT = {"model_name": "auto", "litellm_params": {"model": ROUTE, "api_key": os.environ["GEMINI_API_KEY"]}, "model_info": {"id": "dep-auto-1"}}


async def fetch_stream(text):                                # the name is the router's: `CustomStreamWrapper.fetch_stream`
    raise Provider429(text)


async def open_failure(text, ident="dep-auto-1", learned=False):
    try:
        await fetch_stream(text)
    except Provider429 as error:
        error.failed_deployment_id = ident                   # what `Router._acompletion` stamps on the exception it re-raises
        error._rig_quota_learned = learned
        return await quota_gate.learn_open_failure(error)


fresh()
pool = quota_gate.deployment_pool(DEPLOYMENT)[0]
quota_gate.count_call(DEPLOYMENT, clock=lambda: now)
handed = asyncio.run(open_failure(body("gemini-3.6-flash", PER_DAY, 63692)))
check("the failure was handed to the gate", handed is True)
check("gemini-3.5-flash is held until its reset and gemini-3.6-flash, whose quota the 429 names, with it",
      all(p in quota_gate.HOLDS and quota_gate.HOLDS[p][0] - now > 3600 for p in ((KEY, "gemini-3.5-flash"), (KEY, "gemini-3.6-flash"))), list(quota_gate.HOLDS))
check("the call left flight", call_meter.in_flight(pool[0], pool[1], now + 1) == 0)
fresh()
quota_gate.deployment_pool(DEPLOYMENT)
check("a failure the callback already learned is not learned twice", asyncio.run(open_failure(body("gemini-3.5-flash", PER_DAY, 63692), learned=True)) is False and not quota_gate.HOLDS)
check("a deployment the filter has not seen teaches nothing", asyncio.run(open_failure(body("gemini-3.5-flash", PER_DAY, 63692), ident="dep-unknown")) is False and not quota_gate.HOLDS)
check("a failure of a call that was not a stream opening is left to the callback", asyncio.run(quota_gate.learn_open_failure(Provider429(body("gemini-3.5-flash", PER_DAY, 63692)), "dep-auto-1")) is False and not quota_gate.HOLDS)

print("\n%d failed" % len(failed) if failed else "\nall ok")
sys.exit(1 if failed else 0)
