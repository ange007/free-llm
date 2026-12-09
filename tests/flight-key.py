# -*- coding: utf-8 -*-
"""A call counted as it starts is found again, and taken out of flight, when its success or failure event arrives.

Review of the in-flight count: `finished` relied on `_hold_from` building the same pool as the check that counted the call. For a route with a generic
`openai/` segment after the provider prefix (`openai/openai/gpt-oss-120b`) the check took the provider prefix off once, while the model of a LiteLLM event has
had it taken off already - `openai/gpt-oss-120b` - and `_hold_from` took the generic one off again: `gpt-oss-120b`. The flight entry then lived until INFLIGHT_MAX
and the model looked busy (a concurrency limit would have held it for ten minutes).

The event shapes below were read from the gateway's own LiteLLM (1.99.0, a Router with mocked answers and a callback that kept what it was given): the event's
`model` is the route without the provider prefix, `custom_llm_provider` is the prefix, its top-level `api_key` is not the deployment's (the real one is in
`litellm_params`), and `litellm_params` carries `model_info.id` and `metadata.deployment`, the full route string of the config.

Plain assertions, no pytest, no litellm, no network: `python3 tests/flight-key.py`. The routes and keys are fixtures.
"""
import atexit
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="flight-key-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["HETZNER_INFERENCE_API_KEY"] = "fixture-secret-one"
os.environ["NVIDIA_NIM_API_KEY"] = "fixture-secret-two"
sys.modules["litellm"] = None
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [hetzner, nim]\n")

import call_meter                                            # noqa: E402
import pool_limits                                           # noqa: E402
import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402

T0 = time.time()
failed = []
HETZNER_BASE = provider_map.entry_of("hetzner")["api_base"]


def check(claim, ok, detail=""):
    print("  %-112s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


class Clock(object):
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Provider429(Exception):
    status_code = 429


# (route in the config, api_base, key env var, what LiteLLM's event calls the model, the prefix it calls the provider)
SHAPES = [("openai/Qwen/Qwen3.8-27B", HETZNER_BASE, "HETZNER_INFERENCE_API_KEY", "Qwen/Qwen3.8-27B", "openai"),
          ("openai/openai/gpt-oss-120b", HETZNER_BASE, "HETZNER_INFERENCE_API_KEY", "openai/gpt-oss-120b", "openai"),
          ("nvidia_nim/vendor/model-x", None, "NVIDIA_NIM_API_KEY", "vendor/model-x", "nvidia_nim"),
          ("openai/Qwen3.8-27B", HETZNER_BASE, "HETZNER_INFERENCE_API_KEY", "Qwen3.8-27B", "openai")]


def deployment(n, route, base, key_env):
    params = {"model": route, "api_key": os.environ[key_env]}
    if base:
        params["api_base"] = base
    return {"model_name": "lane", "litellm_params": params, "model_info": {"id": "deployment-%d" % n}}


def event(n, route, key_env, model, prefix, full=True, exception=None):
    """A success or failure event as LiteLLM 1.99.0 hands it to a callback."""
    params = {"api_base": "", "api_key": os.environ[key_env], "custom_llm_provider": prefix}
    if full:
        params.update(model_info={"id": "deployment-%d" % n}, metadata={"deployment": route, "model_group": "lane"})
    kwargs = {"model": model, "custom_llm_provider": prefix, "api_key": "my-secret-key", "litellm_params": params}
    if exception is not None:
        kwargs["exception"] = exception
    return kwargs


def fresh():
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._POOL_BY_ID.clear()


gate = quota_gate.QuotaGate()
clock = Clock(T0)

print("1. the call is taken out of flight by the event of its own deployment")
for n, (route, base, key_env, model, prefix) in enumerate(SHAPES):
    dep = deployment(n, route, base, key_env)
    pool = quota_gate.deployment_pool(dep)[0]
    for mode in ("the deployment's id is known", "only the route string is known"):
        fresh()
        quota_gate.count_call(dep, clock=clock)
        if mode.startswith("only"):
            quota_gate._POOL_BY_ID.clear()                    # a proxy that restarted, or an event of a deployment the filter has not seen since
        before = call_meter.in_flight(pool[0], pool[1], T0)
        kwargs = event(n, route, key_env, model, prefix)
        gate._hold_from(kwargs, kwargs["litellm_params"], False, now=T0 + 1)
        check("%-34s counted at its start (1 in flight), out of flight at its success, %s" % (route, mode),
              before == 1 and call_meter.in_flight(pool[0], pool[1], T0 + 1) == 0, (pool, before, call_meter.in_flight(pool[0], pool[1], T0 + 1)))

print("2. a failure ends the call too, and the 429 is filed under the pool the filter reads")
route, base, key_env, model, prefix = SHAPES[1]
dep = deployment(1, route, base, key_env)
pool = quota_gate.deployment_pool(dep)[0]
fresh()
quota_gate.count_call(dep, clock=clock)
kwargs = event(1, route, key_env, model, prefix, exception=Provider429("429 slow down"))
gate._hold_from(kwargs, kwargs["litellm_params"], True, now=T0 + 1)
check("the failed call left flight", call_meter.in_flight(pool[0], pool[1], T0 + 1) == 0)
check("and the hold the 429 made is on the deployment's own pool, so the filter finds it", pool in quota_gate.HOLDS and quota_gate.provider_of(dep, T0 + 2)[0] == quota_gate.hold_label(pool),
      (pool, list(quota_gate.HOLDS)))

print("3. what would have gone wrong")
stripped_twice = quota_gate.pool_of("openai", SHAPES[1][3], os.environ["HETZNER_INFERENCE_API_KEY"])
check("the model of that event, stripped of the provider prefix again as the old code did, is another pool than the deployment's", stripped_twice != pool and stripped_twice[1] == "gpt-oss-120b", (stripped_twice, pool))
fresh()
quota_gate.count_call(dep, clock=clock)
check("an event that carries nothing but a model (a test's, an old shape) is still read as before, for the routes it can name",
      quota_gate.event_pool({"model": "Qwen3.8-27B", "custom_llm_provider": "openai", "api_key": os.environ["HETZNER_INFERENCE_API_KEY"]}) == ("HETZNER_INFERENCE_API_KEY", "Qwen3.8-27B"))
fresh()

if failed:
    print("\n%d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("\nall claims hold")
