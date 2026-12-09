# -*- coding: utf-8 -*-
"""The gateway's counters may only ever remove a deployment on positive evidence: whatever fails, the request passes.

The account counter and the model throttle sit in the path of every request (the filter, the check as a call starts, the events that end it, the lane's wait),
and they read three files (the registry, the policy, the learned limits) and four modules (`call_meter`, `pool_limits`, `model_throttle`, `plan_limits`).
Plain assertions, no pytest, no litellm, no network: `python3 tests/fail-open.py`. Each case breaks one thing and runs every entry point a request goes through:

  * a `pool_limits` that raises (`caps`, or `account_rpm` inside it), a `call_meter` that raises (`blocked`, `reserve`, `start`, `holds`, `finished`),
  * an unreadable policy (a directory, a file that is not YAML, a missing file) and an unreadable learned-limits file (a directory, a file that is not JSON),
  * a module that is missing: each of the four, all of them, and a fresh import of `quota_gate` with `call_meter` unimportable.

In every case a key that is not at its limit keeps all its deployments, the check and the events do not raise, and a key that IS at its limit while the thing
that says so is broken is not held on a guess.
"""
import asyncio
import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="fail-open-")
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
POLICY_TEXT = "enabled: [hetzner, nim]\nkey_scoped_providers:\n- nim\nprovider_rpm:\n  nim: 40\n"
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write(POLICY_TEXT)

import call_meter                                            # noqa: E402
import lane_wait                                             # noqa: E402
import model_throttle                                        # noqa: E402
import plan_limits                                           # noqa: E402
import pool_limits                                           # noqa: E402
import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402

T0 = time.time()
KEY = "HETZNER_INFERENCE_API_KEY"
HETZNER_BASE = provider_map.entry_of("hetzner")["api_base"]
failed = []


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


def deployment(n, key_env, route, base=None):
    params = {"model": route, "api_key": os.environ[key_env]}
    if base:
        params["api_base"] = base
    return {"model_name": "lane", "litellm_params": params, "model_info": {"id": "d-%d" % n}}


DEPS = [deployment(0, KEY, "openai/Qwen3.8-27B", HETZNER_BASE), deployment(1, KEY, "openai/Qwen/Qwen3.8-27B", HETZNER_BASE),
        deployment(2, "NVIDIA_NIM_API_KEY", "nvidia_nim/vendor/model-x")]
EVENT = {"model": "Qwen3.8-27B", "custom_llm_provider": "openai", "api_key": "placeholder",
         "litellm_params": {"api_key": os.environ[KEY], "custom_llm_provider": "openai", "model_info": {"id": "d-0"}, "metadata": {"deployment": "openai/Qwen3.8-27B"}}}


def fresh(calls=3):
    """The counter reset, and `calls` calls counted on the key (10 is its limit)."""
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._POOL_BY_ID.clear()
    quota_gate._METER_SAID.clear()
    clock = Clock(T0)
    for n in range(calls):
        clock.now = T0 + n
        quota_gate.count_call(DEPS[n % 2], clock=clock)


class Router(object):
    fallbacks = []
    cooldown_cache = None

    def get_model_list(self, model_name=None):
        return DEPS[:2] if model_name == "lane" else []


def entry_points(expect_all):
    """Run everything a request passes through; the names of what raised or did not pass."""
    bad = []
    gate = quota_gate.QuotaGate()
    now = time.time()

    def run(name, call, ok=lambda result: True):
        try:
            result = call()
            if not ok(result):
                bad.append(name + " (answer)")
        except Exception as error:                            # noqa: BLE001
            bad.append("%s raised %s: %s" % (name, type(error).__name__, str(error)[:60]))
    run("the filter", lambda: asyncio.run(gate.async_filter_deployments("lane", list(DEPS), [])), lambda kept: kept == DEPS if expect_all else True)
    run("the gate", lambda: asyncio.run(quota_gate.meter_gate(list(DEPS))), lambda kept: kept == DEPS if expect_all else True)
    run("the check as a call starts", lambda: asyncio.run(gate.async_pre_call_check(DEPS[0])))
    run("provider_of", lambda: [quota_gate.provider_of(d, now) for d in DEPS])
    run("keep", lambda: [quota_gate.keep(d, {}, now) for d in DEPS], lambda kept: all(kept) if expect_all else True)
    run("the books lane_wait reads", lambda: quota_gate.spent_now(now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={}))
    run("lane_wait.returns", lambda: lane_wait.returns(Router(), "lane", now, quota_gate.spent_now(now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={})))
    run("the end of a call (success event)", lambda: gate._release_on_success(dict(EVENT)))
    run("the end of a call (a 429)", lambda: gate._learn_from_failure(dict(EVENT, exception=Provider429("429 slow down"))))
    run("the holds file", lambda: quota_gate.publish_holds(now))
    quota_gate.HOLDS.clear()
    return bad


class Broken(Exception):
    pass


def boom(*args, **kwargs):
    raise Broken("this part is broken")


def patched(owner, **replacements):
    """Context-free patch: returns the undo."""
    old = {name: getattr(owner, name) for name in replacements}
    for name, value in replacements.items():
        setattr(owner, name, value)

    def undo():
        for name, value in old.items():
            setattr(owner, name, value)
    return undo


print("1. a component that raises")
for label, owner, names in (("pool_limits.caps", pool_limits, ["caps"]), ("pool_limits.account_rpm (inside caps)", pool_limits, ["account_rpm"]),
                            ("pool_limits.throttle (inside caps)", pool_limits, ["throttle"]), ("call_meter.blocked", call_meter, ["blocked"]),
                            ("call_meter.reserve", call_meter, ["reserve"]), ("call_meter.start", call_meter, ["start"]), ("call_meter.holds", call_meter, ["holds"]),
                            ("call_meter.finished and sample", call_meter, ["finished", "sample"]), ("call_meter.see", call_meter, ["see"]),
                            ("model_throttle.active", model_throttle, ["active"]), ("plan_limits.throttle_of", plan_limits, ["throttle_of"]),
                            ("plan_limits.key_minute_limit", plan_limits, ["key_minute_limit"])):
    fresh(calls=3)
    undo = patched(owner, **{name: boom for name in names})
    try:
        bad = entry_points(expect_all=True)
    finally:
        undo()
    check("%-46s every entry point passes the request" % label, not bad, bad)

fresh(calls=10)
undo = patched(pool_limits, caps=boom)
try:
    bad = entry_points(expect_all=True)
finally:
    undo()
check("a key AT its limit whose limit cannot be read is not held on a guess: every deployment passes", not bad, bad)

print("2. a file that cannot be read")
good_policy = POLICY_TEXT
for label, setup in (("a policy that is a directory", lambda: (os.remove(os.environ["LITELLM_POLICY"]), os.mkdir(os.environ["LITELLM_POLICY"]))),
                     ("a policy that is not YAML", lambda: open(os.environ["LITELLM_POLICY"], "w").write("provider_rpm: [unclosed\n  - : :\n\t")),
                     ("a policy that is a list", lambda: open(os.environ["LITELLM_POLICY"], "w").write("- a\n- b\n")),
                     ("a policy that is missing", lambda: os.remove(os.environ["LITELLM_POLICY"]))):
    if os.path.isdir(os.environ["LITELLM_POLICY"]):
        os.rmdir(os.environ["LITELLM_POLICY"])
    with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
        handle.write(good_policy)
    setup()
    fresh(calls=3)
    bad = entry_points(expect_all=True)
    check("%-46s every entry point passes the request (a key under its limit)" % label, not bad, bad)
    caps = pool_limits.caps(KEY, "hetzner", time.time(), model="Qwen3.8-27B")
    check("%-46s the registry's own figure still holds the key (nothing was invented)" % "", caps.get("account_rpm") == 10, caps)
    nim = pool_limits.caps("NVIDIA_NIM_API_KEY", "nim", time.time(), model="vendor/model-x")
    check("%-46s and the operator's opt-in is not guessed: the provider whose scope was only in the policy is not held" % "", nim == {}, nim)
if os.path.isdir(os.environ["LITELLM_POLICY"]):
    os.rmdir(os.environ["LITELLM_POLICY"])
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write(good_policy)

limits_file = os.environ["QUOTA_GATE_LIMITS_FILE"]
for label, setup in (("a limits file that is a directory", lambda: os.mkdir(limits_file)),
                     ("a limits file that is not JSON", lambda: open(limits_file, "w").write("{not json")),
                     ("a limits file that is a list", lambda: open(limits_file, "w").write("[1, 2]"))):
    for leftover in [name for name in os.listdir(SCRATCH) if name.startswith("model-limits.json")]:
        path = os.path.join(SCRATCH, leftover)
        if os.path.isdir(path):
            os.rmdir(path)
        else:
            os.remove(path)
    setup()
    fresh(calls=3)
    bad = entry_points(expect_all=True)
    check("%-46s every entry point passes the request (a key under its limit)" % label, not bad, bad)
    check("%-46s and learns no limit from it" % "", pool_limits.throttle(KEY, "Qwen3.8-27B", time.time()) == {} and plan_limits.key_minute_limit(pool_limits.learned(time.time()), KEY, time.time()) is None)
for leftover in [name for name in os.listdir(SCRATCH) if name.startswith("model-limits.json")]:
    path = os.path.join(SCRATCH, leftover)
    if os.path.isdir(path):
        os.rmdir(path)
    else:
        os.remove(path)

print("3. a module that is missing")
# a module whose figure is the only thing that held the key leaves it unheld; one that only lowers or adds to a figure the registry gives leaves that figure
for label, names, calls in (("call_meter", ["call_meter"], 10), ("pool_limits", ["pool_limits"], 10), ("model_throttle", ["model_throttle"], 3), ("plan_limits", ["plan_limits"], 3),
                            ("all four", ["call_meter", "pool_limits", "model_throttle", "plan_limits"], 10)):
    fresh(calls=calls)
    undo = patched(quota_gate, **{name: None for name in names})
    undo_pool = patched(pool_limits, plan_limits=None) if "plan_limits" in names else (lambda: None)
    try:
        bad = entry_points(expect_all=True)
    finally:
        undo()
        undo_pool()
    check("%-46s every entry point passes the request%s" % ("no " + label, ", even with the key at what would be its limit" if calls == 10 else " (the registry's figure stands)"), not bad, bad)

print("4. a fresh import of quota_gate where a module cannot be imported")
for missing in ("call_meter", "pool_limits", "model_throttle"):
    quota_gate.HOLDS.clear()
    saved = sys.modules.get(missing)
    sys.modules[missing] = None                               # `import <missing>` raises ImportError
    try:
        spec = importlib.util.spec_from_file_location("quota_gate_without_" + missing, os.path.join(ROOT, "litellm", "quota_gate.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        gate = module.QuotaGate()
        kept = asyncio.run(gate.async_filter_deployments("lane", list(DEPS), []))
        asyncio.run(gate.async_pre_call_check(DEPS[0]))
        gate._release_on_success(dict(EVENT))
        gate._learn_from_failure(dict(EVENT, exception=Provider429("429 slow down")))
        module.holds_now(time.time())
        module.HOLDS.clear()
        check("the proxy starts without %-16s and passes every deployment, counts nothing and learns nothing" % missing,
              kept == DEPS and module.call_meter is None and module.pool_limits is None and module.model_throttle is None, (kept, module.call_meter))
    except Exception as error:                                # noqa: BLE001
        check("the proxy starts without %-16s" % missing, False, "%s: %s" % (type(error).__name__, error))
    finally:
        sys.modules.pop(missing, None)
        if saved is not None:
            sys.modules[missing] = saved

if failed:
    print("\n%d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("\nall claims hold")
