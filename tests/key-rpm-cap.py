# -*- coding: utf-8 -*-
"""An account's per-minute limit holds across ALL the lanes that use its key.

Measured on one gateway 2026-10-19..20: a key whose provider allows 10 requests a minute served six lanes (168, 104, 71, 66, 5 and 3 calls) and reached
11 in a clock minute and 12 in a sliding 60 s. The planner printed `lanes uncapped` for such a provider and LiteLLM's per-deployment `rpm` counts each
deployment on its own, so five deployments on one key, each at 10, can send 50 a minute.

Plain assertions, no pytest, no litellm, no network: `python3 tests/key-rpm-cap.py`. Nothing here names a provider except as DATA read from the
registry (the provider that documents its limit per key) and the fixture policy; the control is an account whose scope nobody said.

  1. the figure: registry `limits.rpm` under `rpm_scope: key`, the policy's `provider_rpm`, a learned per-minute limit - the smallest; a provider that
     counts per model (policy `per_model_providers`, or `rpm_scope: model`) and one of unknown scope are not capped from a per-model figure,
  2. the counter: five lanes offering 50 calls a minute to one key at 10 send 10 in any sliding 60 s, and never fewer than the key allows,
  3. the gate, which acts in the FILTER: a key at its limit leaves the candidate list (the other keys stay) and is a hold with its reason; five lanes that ask for
     the last place at once get one; a list the key empties waits for a slot that opens within 5 s and otherwise goes on to the next link; the check as the
     call starts only counts, and never raises or waits (LiteLLM cools a deployment that raises there),
  4. `lane_wait` reads the key's return as an exact time, the holds file carries the key and the counter's busiest minute,
  5. the planner says per account how many lanes share the key and the busiest minute seen against the limit.
"""
import asyncio
import atexit
import json
import os
import random
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="key-rpm-cap-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
os.environ["HETZNER_INFERENCE_API_KEY"] = "fixture-secret-for-the-per-key-provider"
os.environ["NVIDIA_NIM_API_KEY"] = "fixture-secret-for-the-account-provider"
os.environ["GROQ_API_KEY"] = "fixture-secret-for-the-per-model-provider"
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
# the policy of the measured deployment: provider_rpm for seven providers (planning data), none of them declared key-scoped, one declared per-model
BASE_POLICY = ("enabled: [hetzner, nim, groq]\nprovider_rpm:\n  nim: 40\n  llm7: 40\n  cerebras: 30\n  openrouter: 20\n  cohere: 20\n  sambanova: 20\n  groq: 30\n"
               "per_model_providers:\n- groq\n")


def set_policy(extra=""):
    with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
        handle.write(BASE_POLICY + extra)


set_policy()

import call_meter                                            # noqa: E402
import gateway_store                                         # noqa: E402
import lane_wait                                             # noqa: E402
import pool_limits                                           # noqa: E402
import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402

T0 = time.time()
KEY = "HETZNER_INFERENCE_API_KEY"
failed = []


def check(claim, ok, detail=""):
    print("  %-104s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


class Clock(object):
    """A clock the test moves; `sleep` moves it by what the code under test waits."""
    def __init__(self, now):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def deployment(model, key_env, lane, ident, base=None):
    params = {"model": model, "api_key": os.environ[key_env]}
    if base:
        params["api_base"] = base
    return {"model_name": lane, "litellm_params": params, "model_info": {"id": ident}}


HETZNER_BASE = provider_map.entry_of("hetzner")["api_base"]
LANES = ["code", "plan", "strong", "reasoning", "review"]
ON_KEY = [deployment("openai/Qwen3.8-27B", KEY, lane, "h-%s" % lane, HETZNER_BASE) for lane in LANES]
ON_OTHER = deployment("nvidia_nim/stepfun-ai/step-5-preview", "NVIDIA_NIM_API_KEY", "code-fb1", "n-1")


def fresh():
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._METER_SAID.clear()


# 1. the figure ---------------------------------------------------------------------------------------------------------------------------------------
print("1. what an account is held to")
fresh()
limit, why = pool_limits.account_rpm("hetzner", KEY, T0)
check("a registry entry that documents its limit per key holds the key to it (limits.rpm_scope: key)", limit == 10 and "registry" in why, (limit, why))
check("the scope is data in the registry entry, not a branch in the code", provider_map.entry_of("hetzner")["limits"]["rpm_scope"] == "key")
UNDECLARED = {"nim": "NVIDIA_NIM_API_KEY", "llm7": "LLM7_API_KEY", "cerebras": "CEREBRAS_API_KEY", "openrouter": "OPENROUTER_API_KEY", "cohere": "COHERE_API_KEY", "sambanova": "SAMBANOVA_API_KEY"}
check("a provider_rpm with no declared scope is planning data and holds nothing: six providers of the measured deployment stay uncapped on every model and lane",
      all(pool_limits.account_rpm(name, key, T0) == (None, "") and pool_limits.caps(key, name, T0, model="m") == {} and pool_limits.scope(name, pool_limits.policy(T0)) is None
          for name, key in UNDECLARED.items()), [(n, pool_limits.account_rpm(n, k, T0)) for n, k in UNDECLARED.items()])
set_policy("key_scoped_providers:\n- nim\n")
pool_limits.reset()
limit, why = pool_limits.account_rpm("nim", "NVIDIA_NIM_API_KEY", T0)
check("the operator's explicit opt-in (key_scoped_providers) makes that provider_rpm the account's cap, and only that provider's",
      limit == 40 and "providers.yaml" in why and pool_limits.account_rpm("llm7", "LLM7_API_KEY", T0)[0] is None, (limit, why))
set_policy("key_scoped_providers:\n- groq\n")
pool_limits.reset()
check("per_model_providers outranks an opt-in: a provider listed in both is not capped at the account", pool_limits.account_rpm("groq", "GROQ_API_KEY", T0)[0] is None)
set_policy()
pool_limits.reset()
check("a provider the policy says counts per model is not capped at the account from its provider_rpm", pool_limits.account_rpm("groq", "GROQ_API_KEY", T0)[0] is None)
unscoped = [e["id"] for e in provider_map.load().entries if (e.get("limits") or {}).get("rpm") and not (e.get("limits") or {}).get("rpm_scope")
            and e["id"] != "hetzner"]
check("a provider with a registry rpm and no scope is not capped (nobody said the figure is the account's)",
      bool(unscoped) and all(pool_limits.account_rpm(name, "SOME_KEY", T0)[0] is None for name in unscoped), unscoped[:3])
real_learned = pool_limits.learned
store = {"models": {"%s|a" % KEY: {"key": KEY, "model": "a", "at": T0, "limits": {"requests": {"minute": 6}}},
                    "%s|b" % KEY: {"key": KEY, "model": "b", "at": T0, "limits": {"requests": {"minute": 6}}},
                    "%s|c" % KEY: {"key": KEY, "model": "c", "at": T0, "limits": {"requests": {"minute": 9}}},
                    "OLD_KEY|a": {"key": "OLD_KEY", "model": "a", "at": T0 - 40 * 86400, "limits": {"requests": {"minute": 1}}}}}
pool_limits.learned = lambda now=None: store
pool_limits.reset()
limit, why = pool_limits.account_rpm("hetzner", KEY, T0)
check("a per-minute limit the provider's own 429s named on two models of the key lowers the figure (the smallest such figure stands)",
      limit == 6 and "429" in why, (limit, why))
check("a learned limit under a per-model provider does not become the account's", pool_limits.account_rpm("groq", KEY, T0)[0] is None)
store["models"]["%s|b" % KEY]["limits"]["requests"]["minute"] = 8
pool_limits.reset()
check("a figure seen on ONE model is that model's own (providers limit models separately), not the account's: the registry's stands",
      pool_limits.account_rpm("hetzner", KEY, T0)[0] == 10)
store["models"]["%s|b" % KEY]["limits"]["requests"]["minute"] = 6
store["models"]["%s|a" % KEY]["at"] = T0 - 40 * 86400
pool_limits.reset()
check("a learned row nobody has confirmed for a month is not believed", pool_limits.account_rpm("hetzner", KEY, T0)[0] == 10)
pool_limits.learned = real_learned
pool_limits.reset()
check("no key, no basket: no caps", pool_limits.caps("-", "hetzner", T0) == {} and pool_limits.caps(KEY, None, T0) == {})

# 2. the counter ----------------------------------------------------------------------------------------------------------------------------------------
print("2. five lanes on one 10 a minute key")
fresh()
caps = pool_limits.caps(KEY, "hetzner", T0)
sent, moved, rng = [], 0, random.Random(7)
for step in range(0, 600 * 4):                                # ten minutes in quarter-second steps, five lanes each offering a call about every six seconds
    now = T0 + step * 0.25
    for lane in LANES:
        if rng.random() >= 1 / 24.0:
            continue
        block = call_meter.admit(KEY, "model", caps, now)
        if block is None:
            sent.append(now)
        else:
            moved += 1
worst = max(sum(1 for other in sent if t - 60.0 < other <= t) for t in sent)
clock = {}
for t in sent:
    clock[int((t - T0) // 60)] = clock.get(int((t - T0) // 60), 0) + 1
check("the lanes offered far more than 10 a minute (the test is not vacuous)", len(sent) + moved > 400, len(sent) + moved)
check("never more than 10 in any sliding 60 s, so never more than 10 in a clock minute", worst <= 10 and max(clock.values()) <= 10, (worst, clock))
check("the key is used up to its limit (10 minutes, 100 allowed): the counter does not starve it", len(sent) >= 90, len(sent))
check("the calls it would not send are counted as held", call_meter.snapshot(T0 + 600)[KEY]["held"] == moved and moved > 0)
check("the busiest minute is recorded against the limit", call_meter.peak(KEY, T0 + 600) == 10)
fresh()
for n in range(10):
    call_meter.admit(KEY, "model", caps, T0 + n)
blocked = call_meter.blocked(KEY, "model", caps, T0 + 10)
check("a full key says when it is free again: its oldest call plus the minute (and a second of guard)", blocked and abs(blocked.until - (T0 + 61.0)) < 1e-6, blocked)
check("and is free exactly then", call_meter.blocked(KEY, "model", caps, T0 + 60.9) is not None and call_meter.blocked(KEY, "model", caps, T0 + 61.0) is None)

# 3. the gate -------------------------------------------------------------------------------------------------------------------------------------------
print("3. the gate in the proxy")
fresh()
clock = Clock(T0)
for n in range(10):
    clock.now = T0 + n
    quota_gate.count_call(ON_KEY[n % 5], clock=clock)
clock.now = T0 + 10
kept, blocks = quota_gate.meter_filter(ON_KEY + [ON_OTHER], clock.now)
check("a key at its limit leaves the candidate list for every lane that uses it, whatever the deployment", kept == [ON_OTHER], [d["model_info"]["id"] for d in kept])
check("another key stays", ON_OTHER in kept)
spent = quota_gate.spent_now(clock.now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={})
label = quota_gate.hold_label((KEY, "*"))
check("it is a hold, with its reason, in the same books as a model held after a 429", label in spent and "account limit of 10 a minute" in spent[label][1], spent.get(label))
check("the hold ends when the key's oldest call is a minute old", abs(spent[label][0] - (T0 + 61.0)) < 1e-6)
check("`keep` drops every deployment of the key and keeps the other key's", [quota_gate.keep(d, spent, clock.now) for d in ON_KEY + [ON_OTHER]] == [False] * 5 + [True])
check("the reason is journalled once per hold (the key's name, never its value)", quota_gate._METER_SAID.get((KEY, "*")) is True)
quota_gate.meter_filter([ON_OTHER], clock.now)
check("a candidate list with none of the key's links does not end its hold: it is said once, not once per call that falls", quota_gate._METER_SAID.get((KEY, "*")) is True)

# the race: nine calls in the minute, one place left, five lanes ask at once
fresh()
clock = Clock(T0)
for n in range(9):
    clock.now = T0 + n
    quota_gate.count_call(ON_KEY[0], clock=clock)
clock.now = T0 + 20
passed = []


async def ask(deployment_):
    """What the router does with one request: the filter (which the router awaits before it picks a deployment), then the check as the call starts."""
    kept_ = await quota_gate.meter_gate([deployment_], sleep=clock.sleep, clock=clock)
    if kept_:
        await asyncio.sleep(0)                                # the router awaits between the filter and the call: the others get their turn
        quota_gate.count_call(kept_[0], clock=clock)
    passed.append(bool(kept_))


async def five_at_once():
    await asyncio.gather(*[ask(d) for d in ON_KEY])


asyncio.run(five_at_once())
check("five lanes ask for the last place at once: one is let through, four leave the candidate list (the check and the place are one step in the filter)",
      passed.count(True) == 1 and passed.count(False) == 4 and not clock.slept, passed)
check("the minute stays at 10, nothing was sent past the key's limit", call_meter.calls(KEY, "*", clock.now) == 10, call_meter.calls(KEY, "*", clock.now))
check("the place the filter held is the place the call takes: one call, one count", call_meter.snapshot(clock.now)[KEY]["calls"] == 10)

fresh()
clock = Clock(T0)
kept_ = asyncio.run(quota_gate.meter_gate([ON_KEY[0]], sleep=clock.sleep, clock=clock))
check("a lane that asks for a place and gets none it did not use gives it back after %d s" % call_meter.RESERVE_TTL,
      len(kept_) == 1 and call_meter.calls(KEY, "*", T0 + 1) == 1 and call_meter.calls(KEY, "*", T0 + call_meter.RESERVE_TTL + 1) == 0)

fresh()
clock = Clock(T0)
quota_gate.count_call(ON_KEY[0], clock=clock)
for n in range(9):
    clock.now = T0 + 40 + n
    quota_gate.count_call(ON_KEY[1], clock=clock)
clock.now, clock.slept = T0 + 50, []
kept_ = asyncio.run(quota_gate.meter_gate([ON_KEY[2]], sleep=clock.sleep, clock=clock))
check("a slot more than %d s away: the list is empty at once, without sleeping, and the router goes to the next link" % quota_gate.KEY_WAIT, kept_ == [] and not clock.slept, clock.slept)
clock.now = T0 + 58
kept_ = asyncio.run(quota_gate.meter_gate([ON_KEY[2]], sleep=clock.sleep, clock=clock))
check("a slot that opens within %d s is waited for in the filter, and then the call is let through" % quota_gate.KEY_WAIT,
      len(kept_) == 1 and len(clock.slept) == 1 and 2.9 < clock.slept[0] < 3.2, (kept_, clock.slept))

# the check as the call starts never refuses and never waits: LiteLLM cools a deployment that raises there
fresh()
clock = Clock(T0)
for n in range(12):
    clock.now = T0 + n
    gate_ = quota_gate.QuotaGate()
    asyncio.run(gate_.async_pre_call_check(dict(ON_KEY[n % 5])))        # counted at the real clock; none of them may raise or wait
check("`async_pre_call_check` does not raise or wait at the key's limit: it only counts", call_meter.snapshot(time.time())[KEY]["calls"] == 12)

fresh()
gate = quota_gate.QuotaGate()


class Provider429(Exception):
    status_code = 429


gate._hold_from({"model": "openai/Qwen3.8-27B", "api_key": os.environ[KEY], "exception": Provider429("rate limited")}, {}, failed=True)
check("control: the provider's own 429 still holds the model", len(quota_gate.HOLDS) == 1, quota_gate.HOLDS)
fresh()

# 4. lane_wait and the files ----------------------------------------------------------------------------------------------------------------------------
print("4. lane_wait reads the hold; the files carry it")
fresh()
clock = Clock(T0)
for n in range(10):
    clock.now = T0 + n
    quota_gate.count_call(ON_KEY[n % 5], clock=clock)


class Router(object):
    fallbacks = [{"code": ["code-fb1"]}]
    cooldown_cache = None
    groups = {"code": [ON_KEY[0]], "code-fb1": [ON_KEY[1]]}

    def get_model_list(self, model_name=None):
        return self.groups.get(model_name, [])


now = T0 + 12
rows = lane_wait.returns(Router(), "code", now, quota_gate.spent_now(now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={}))
when, precise = lane_wait.earliest(rows)
check("a lane whose every link is on the full key waits for an exact time, the key's return, not a polling backoff", precise and abs(when - (T0 + 61.0)) < 1e-6, rows)


class Refused(Exception):
    status_code = 429


def walk(router, seconds_in_bound=240):
    """One failed walk of lane `code`, as `lane_wait` handles it: the clock is the test's, a sleep moves it."""
    clock_ = Clock(T0 + 12)
    lane_wait._now, lane_wait._sleep = clock_, clock_.sleep
    state = {"start": clock_.now, "deadline": clock_.now + seconds_in_bound}
    try:
        asyncio.run(lane_wait._walk_again(router, "code", Refused(), state, 1))
        return "walked", clock_
    except lane_wait.LaneOutOfQuota as gone:
        return gone, clock_


def fill():
    """The key used up again (a walk moves the test's clock on, and the counter forgets calls a minute old)."""
    call_meter.reset()
    pool_limits.reset()
    clock_ = Clock(T0)
    for n in range(10):
        clock_.now = T0 + n
        quota_gate.count_call(ON_KEY[n % 5], clock=clock_)


head45 = dict(ON_KEY[0], model_info={"id": "h-code", "adapt": {"box": 45}})
Router.groups = {"code": [head45], "code-fb1": [ON_KEY[1]]}
rows_, far_ = lane_wait.live_rows(Router(), "code", now, quota_gate.spent_now(now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={}))
check("a hold of the counter ends within a minute at an exact time, so it is never `far`, though it outlasts the head's 45 s box",
      far_ == {} and len(rows_) == 2 and all(when_ is not None and when_ - now > 45 for _id, when_ in rows_), (rows_, far_))
fill()
outcome, clock_ = walk(Router())
check("every link of the lane is on the used-up key: the lane WAITS for the key (about 49 s of its 220 s bound), it does not get an immediate 429",
      outcome == "walked" and 48 <= sum(clock_.slept) <= 53, (outcome, clock_.slept))
fill()
outcome, clock_ = walk(Router(), seconds_in_bound=60)
check("and a lane whose bound is shorter than the wait gets the 429 that says when the key frees, without sleeping",
      isinstance(outcome, lane_wait.LaneOutOfQuota) and not clock_.slept and abs(outcome.until - (T0 + 61.0)) < 1e-6, (outcome, clock_.slept))
fill()
quota_gate.publish_holds(now)
published = gateway_store.read_json(os.environ["QUOTA_GATE_HOLDS_FILE"])
row = [h for h in published["holds"] if h["key"] == KEY]
check("the holds file lists the key's hold, with the model `*` and its reason", len(row) == 1 and row[0]["model"] == "*" and "account limit" in row[0]["why"], published)
check("and the counter's figures: limit, calls in the minute, busiest minute, calls kept off the provider",
      published["meter"][KEY]["limit"] == 10 and published["meter"][KEY]["calls"] == 10 and published["meter"][KEY]["peak"] == 10, published["meter"])
links = quota_gate.deployment_links([dict(d, litellm_params=dict(d["litellm_params"], api_key="os.environ/" + KEY)) for d in ON_KEY], now,
                                    holds=published["holds"], spent={})
check("`model-cooldowns` joins the key's hold to every deployment of the key",
      all(r["kind"] == "held" and r["until"] > now for rows_ in links.values() for r in rows_) and len(links) == 5, links)

# 5. the planner's text ---------------------------------------------------------------------------------------------------------------------------------
print("5. the planner says per account how many lanes share the key")
from modelplan import limits                                  # noqa: E402

cfg = {"model_list": [{"model_name": lane if n % 2 == 0 else lane + "-fb1",
                       "litellm_params": {"model": "openai/Qwen3.8-27B", "api_base": HETZNER_BASE, "api_key": "os.environ/" + KEY}}
                      for n, lane in enumerate(LANES)]
       + [{"model_name": "bulk", "litellm_params": {"model": "nvidia_nim/stepfun-ai/step-5-preview", "api_key": "os.environ/NVIDIA_NIM_API_KEY"}},
         {"model_name": "bulk-fb1", "litellm_params": {"model": "groq/some-model", "api_key": "os.environ/GROQ_API_KEY"}}]}
pol = {"tiers": {lane: {} for lane in LANES}, "provider_rpm": {"nim": 40, "groq": 30}, "per_model_providers": ["groq"], "key_scoped_providers": ["nim"]}
if os.path.exists(os.environ["QUOTA_GATE_HOLDS_FILE"]):
    os.remove(os.environ["QUOTA_GATE_HOLDS_FILE"])
limits._POOL_LIMITS[:] = []
lines = limits.account_counter_lines(cfg, pol, {})
line = [text for text in lines if KEY in text]
check("one line for the account at 10 a minute, naming the five lanes that share the key and the figure's source",
      len(line) == 1 and "5 lane(s)" in line[0] and "10 a minute" in line[0] and "registry" in line[0], lines)
check("without a reading of the counter it says so", "no busiest minute read yet" in line[0], lines)
gateway_store.write_json(os.environ["QUOTA_GATE_HOLDS_FILE"], {"version": 1, "holds": [], "meter": {KEY: {"limit": 10, "peak": 11, "calls": 3}}})
check("with the proxy's published peak it says the busiest minute against the limit", "busiest minute of 11" in [text for text in limits.account_counter_lines(cfg, pol, {}) if KEY in text][0])
check("an account the policy counts per model is not claimed as held; one the operator declared key-scoped is, with no lane on it",
      all("GROQ_API_KEY" not in text for text in lines) and any("NVIDIA_NIM_API_KEY" in text and "0 lane(s)" in text for text in lines), lines)

if failed:
    print("\n%d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("\nall claims hold")
