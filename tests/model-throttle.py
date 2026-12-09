# -*- coding: utf-8 -*-
"""A model's own throttle is learned from its 429s and held, instead of being sent into the next one.

Measured on one gateway 2026-10-19..20: one model answered 429 207 times in 20 h, every one preceded by 10 or fewer calls of its own in the prior 60 s (median 3),
while its account allows 40 a minute and peaked at 21. Each 429 held the model for 60 s; the lane's head then answered 57% of requests, and the answers of the
lane's fifth link came after about 134 s of waiting (step p95 141 s). The spend log never shows a 429 (retries and holds absorb it), and nothing recorded what
the model was carrying when it refused.

Plain assertions, no pytest, no litellm, no network: `python3 tests/model-throttle.py`. The models and keys below are fixtures; the code under test names none.

  1. the readings: a concurrency limit is read where the 429s agree on the calls in flight, a rate limit where they agree on the calls of the minute, and a
     median-3 history reads as a limit of 2 a minute; too few readings, or 429s on a lone call, read as no limit,
  2. the store: a 429 is recorded on the model's row of the learned-limits file with its readings, the limit is in force until it lapses, and a lapsed limit
     is re-learned by the next 429 at once,
  3. the counter: a model is held at its calls in flight or its calls a minute, the account's limit first,
  4. the gate, end to end against a fake provider that refuses a third concurrent call: five 429s teach the limit, and the next five bursts send two calls
     and hold the third in the gateway - no 429 - as a hold with its reason; a 429 that names its own limit teaches nothing here,
  5. `lane_wait` does not sleep out a hold longer than the lane's step: a lane whose every link is held that long ends at once.
"""
import asyncio
import atexit
import os
import random
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="model-throttle-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
os.environ["NVIDIA_NIM_API_KEY"] = "fixture-secret-for-the-account-provider"
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [nim]\nprovider_rpm:\n  nim: 40\nkey_scoped_providers:\n- nim\n")

import call_meter                                            # noqa: E402
import gateway_store                                         # noqa: E402
import lane_wait                                             # noqa: E402
import model_throttle                                        # noqa: E402
import plan_limits                                           # noqa: E402
import pool_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402

T0 = time.time()
KEY = "NVIDIA_NIM_API_KEY"
MODEL = "vendor/model-x"
failed = []


def check(claim, ok, detail=""):
    print("  %-108s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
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


def deployment(ident, lane="code", model="nvidia_nim/" + MODEL, **info):
    return {"model_name": lane, "litellm_params": {"model": model, "api_key": os.environ[KEY]}, "model_info": dict({"id": ident}, **info)}


HEAD = deployment("head", adapt={"box": 50})


def fresh():
    call_meter.reset()
    pool_limits.reset()
    quota_gate.HOLDS.clear()
    quota_gate._METER_SAID.clear()
    for name in (os.environ["QUOTA_GATE_LIMITS_FILE"], os.environ["QUOTA_GATE_HOLDS_FILE"]):
        if os.path.exists(name):
            os.remove(name)


# 1. the readings ---------------------------------------------------------------------------------------------------------------------------------------
print("1. what the 429s' readings say")
rows = [[T0 + n * 60, 3, spread] for n, spread in enumerate([1, 4, 9, 2, 7, 3])]
check("429s that agree on the calls in flight (3 each, the minute's calls anywhere from 1 to 9) read as a concurrency limit of 2",
      model_throttle.estimate(rows)[0] == {"concurrency": 2}, model_throttle.estimate(rows)[0])
rows = [[T0 + n * 60, spread, 4] for n, spread in enumerate([2, 5, 3, 6, 2, 4])]
check("429s that agree on the calls of the minute (4 each) read as a rate limit of 3 a minute", model_throttle.estimate(rows)[0] == {"rpm": 3}, model_throttle.estimate(rows)[0])
history = [[T0 + n * 60, flight, calls] for n, (flight, calls) in enumerate(zip([1, 1, 2, 1, 1, 3, 1, 1, 2, 1], [2, 3, 3, 3, 4, 4, 5, 3, 2, 10]))]
check("the measured history (median 3 calls of its own in the minute, rarely more than one in flight) reads as 2 a minute",
      model_throttle.estimate(history)[0] == {"rpm": 2}, model_throttle.estimate(history)[0])
WEATHER = {"n": 1900, "flight": {1: 1000, 2: 800, 3: 100}, "calls": {1: 400, 2: 350, 3: 300, 4: 225, 5: 155, 6: 114, 7: 77, 8: 280},
           "refused": {"n": 237, "flight": {1: 166, 2: 69, 3: 2}, "calls": {1: 20, 2: 37, 3: 51, 4: 49, 5: 39, 6: 16, 7: 14, 8: 11}}}
REAL = {"n": 200, "flight": {1: 100, 2: 90, 3: 10}, "calls": {1: 60, 2: 60, 3: 40, 4: 20, 5: 10, 6: 5, 7: 3, 8: 2},
        "refused": {"n": 6, "flight": {3: 6}, "calls": {3: 2, 4: 2, 5: 2}}}
check("the same readings against the load the model carried when it answered (refused at every load, 1 call in 6 above the candidate): not a limit",
      model_throttle.estimate(history, WEATHER) == (None, True), model_throttle.estimate(history, WEATHER))
check("a candidate the model really refuses above (6 of the 10 calls sent at 3 in flight) is confirmed by the load",
      model_throttle.estimate([[T0 + n * 60, 3, spread] for n, spread in enumerate([1, 4, 9, 2, 7, 3])], REAL)[0] == {"concurrency": 2})
check("too little load counted to judge: no limit, and `judged` False so that a limit already in force is left alone",
      model_throttle.estimate(history, dict(WEATHER, n=model_throttle.MIN_LOAD - 1)) == (None, False))
row = {}
for n, calls in enumerate([2, 3, 3, 3, 4, 4]):
    model_throttle.add_sample(row, T0 + n * 60, 1, calls)
check("without a load, the readings alone make a limit", model_throttle.active(row, T0 + 400) == {"rpm": 2}, row["throttle"])
model_throttle.add_sample(row, T0 + 500, 1, 3, dict(WEATHER, n=5))
check("a load too small to judge leaves the limit in force", model_throttle.active(row, T0 + 501) == {"rpm": 2})
model_throttle.add_sample(row, T0 + 600, 1, 3, WEATHER)
check("a load that says the refusals do not depend on it takes the limit away", model_throttle.active(row, T0 + 601) == {} and "limit" not in row["throttle"], row["throttle"])
check("fewer than %d readings are no limit" % model_throttle.MIN_SAMPLES, model_throttle.estimate(rows[:model_throttle.MIN_SAMPLES - 1])[0] is None)
check("429s on a lone call say nothing about our rate: no limit", model_throttle.estimate([[T0 + n, 1, 1] for n in range(8)])[0] is None)
row = {}
for n in range(4):
    model_throttle.add_sample(row, T0 + n * 60, 3, 3)
check("below the number of readings the row keeps them and names no limit", len(row["throttle"]["samples"]) == 4 and "limit" not in row["throttle"])
model_throttle.add_sample(row, T0 + 240, 3, 3)
check("the fifth reading makes the limit", model_throttle.active(row, T0 + 241) == {"concurrency": 2}, row)
check("a 429 within %d s of the last is the same hold's straggler, not another reading" % model_throttle.SAMPLE_GAP,
      model_throttle.add_sample(row, T0 + 245, 3, 3) is False and len(row["throttle"]["samples"]) == 5)
check("the limit is believed for %d h after the last 429 and then not" % (model_throttle.LAPSE // 3600),
      model_throttle.active(row, T0 + 240 + model_throttle.LAPSE - 1) == {"concurrency": 2} and model_throttle.active(row, T0 + 240 + model_throttle.LAPSE + 1) == {})
for n in range(40):
    model_throttle.add_sample(row, T0 + 1000 + n * 60, 3, 3)
check("readings are kept to the latest %d" % model_throttle.SAMPLE_KEEP, len(row["throttle"]["samples"]) == model_throttle.SAMPLE_KEEP)
model_throttle.add_sample(row, T0 + 1000 + model_throttle.SAMPLE_TTL + 5000, 3, 3)
check("and forgotten after %d h" % (model_throttle.SAMPLE_TTL // 3600), len(row["throttle"]["samples"]) == 1, row["throttle"]["samples"])

# 2. the store ------------------------------------------------------------------------------------------------------------------------------------------
print("2. the learned-limits store")
fresh()
for n in range(5):
    plan_limits.update(lambda store, n=n: plan_limits.record_throttle(store, KEY, MODEL, "nim", 3, 3, T0 + n * 60))
store = plan_limits.load()
saved = store["models"]["%s|%s" % (KEY, MODEL)]
check("the 429s are rows of the one learned-limits file, with their readings, under the key's NAME and the model",
      saved["key"] == KEY and saved["model"] == MODEL and len(saved["throttle"]["samples"]) == 5 and saved["throttle"]["limit"] == {"concurrency": 2}, saved)
check("`throttle_of` reads the limit, the model named with or without its vendor path",
      plan_limits.throttle_of(store, KEY, MODEL, T0 + 400) == {"concurrency": 2} and plan_limits.throttle_of(store, KEY, "other/" + MODEL.split("/")[-1], T0 + 400) == {"concurrency": 2})
check("another model of the key is not limited by it", plan_limits.throttle_of(store, KEY, "vendor/model-y", T0 + 400) == {})
check("the row says nothing about what the plan gives the model (no limits, no verdict)", plan_limits.capacity(saved) is None and not plan_limits.unusable(saved))
check("`pool_limits.caps` hands the limit to the counter with its reason, and only for the model that has one",
      pool_limits.caps(KEY, "nim", T0 + 400, model=MODEL).get("concurrency") == 2 and "learned from 5 429s" in pool_limits.caps(KEY, "nim", T0 + 400, model=MODEL)["model_why"]
      and "concurrency" not in pool_limits.caps(KEY, "nim", T0 + 400, model="vendor/model-y") and pool_limits.caps(KEY, "nim", T0 + 400, model=MODEL)["account_rpm"] == 40)
pool_limits.reset()
check("a limit that lapsed holds nothing", "concurrency" not in pool_limits.caps(KEY, "nim", T0 + 240 + model_throttle.LAPSE + 1, model=MODEL))

# 3. the counter ----------------------------------------------------------------------------------------------------------------------------------------
print("3. the counter holds a model at its limit")
call_meter.reset()
caps = {"concurrency": 2, "model_why": "model limit of 2 in flight", "account_rpm": 40, "account_why": "account limit of 40 a minute"}
check("two calls are admitted, the third is held until a call ends (looked at again in %d s)" % call_meter.POLL,
      call_meter.admit(KEY, MODEL, caps, T0) is None and call_meter.admit(KEY, MODEL, caps, T0 + 1) is None
      and call_meter.admit(KEY, MODEL, caps, T0 + 2).until == T0 + 2 + call_meter.POLL)
call_meter.finished(KEY, MODEL, T0 + 3)
check("a call that ends frees a place", call_meter.admit(KEY, MODEL, caps, T0 + 3) is None and call_meter.in_flight(KEY, MODEL, T0 + 3) == 2)
check("a call whose end was never seen stops counting in flight after %d s" % call_meter.INFLIGHT_MAX, call_meter.in_flight(KEY, MODEL, T0 + call_meter.INFLIGHT_MAX + 3) == 0)
call_meter.reset()
caps = {"rpm": 3, "model_why": "model limit of 3 a minute"}
for n in range(3):
    call_meter.admit(KEY, MODEL, caps, T0 + n)
block = call_meter.blocked(KEY, MODEL, caps, T0 + 10)
check("a model at its calls a minute is held until its oldest call is a minute old", block is not None and abs(block.until - (T0 + 61)) < 1e-6 and block.kind == "model", block)
check("another model of the key is not held by it", call_meter.blocked(KEY, "vendor/model-y", caps, T0 + 10) is None)
call_meter.reset()
both = {"account_rpm": 2, "account_why": "account", "concurrency": 1, "model_why": "model"}
call_meter.admit(KEY, MODEL, both, T0)
call_meter.finished(KEY, MODEL, T0 + 1)
call_meter.admit(KEY, "vendor/model-y", {"account_rpm": 2, "account_why": "account"}, T0 + 2)
check("the account's limit is looked at before the model's", call_meter.blocked(KEY, MODEL, both, T0 + 3).kind == "account")
check("a reading of calls in flight and calls of the minute is one call", call_meter.sample(KEY, "vendor/model-y", T0 + 3) == (1, 1))

# 4. the gate, end to end ------------------------------------------------------------------------------------------------------------------------------
print("4. a limit that is real is learned and held; refusals that do not depend on the load are not")
fresh()
gate = quota_gate.QuotaGate()
clock = Clock(T0)
stats = {"sent": 0, "refused": 0, "held": 0, "throttled": 0}      # held: by the 429 hold that was always there; throttled: by the limit learned here
on_provider = []


class Provider429(Exception):
    status_code = 429


def event(failed_call, error=None):
    kwargs = {"model": "nvidia_nim/" + MODEL, "api_key": os.environ[KEY]}
    if error is not None:
        kwargs["exception"] = error
    gate._hold_from(kwargs, {}, failed_call, now=clock.now)


def spent():
    return quota_gate.spent_now(clock.now, quota={}, policy=os.path.join(SCRATCH, "none.yaml"), pstate={}, state={})


def dispatch(ident, refuses):
    """What the router does with one call: the filter, then the check before the call; the fake provider (`refuses(calls it carries)`) answers it."""
    if quota_gate.meter_block(HEAD, clock.now) is not None:
        stats["throttled"] += 1
        return None
    if not quota_gate.keep(HEAD, spent()):
        stats["held"] += 1
        return None
    if not asyncio.run(quota_gate.meter_gate([HEAD], sleep=clock.sleep, clock=clock)):
        stats["throttled"] += 1
        return None
    quota_gate.count_call(HEAD, clock=clock)
    stats["sent"] += 1
    if refuses(len(on_provider)):
        stats["refused"] += 1
        event(True, Provider429("429 rate limited, try again later"))
        return None
    on_provider.append(ident)
    return ident


def settle(answered):
    clock.now += 5
    for call in [c for c in answered if c is not None]:
        on_provider.remove(call)
        event(False)
    clock.now += 65


def burst(size, refuses):
    answered = [dispatch(n, refuses) for n in range(size)]
    held_why = spent().get(quota_gate.hold_label((KEY, MODEL)))
    settle(answered)
    return held_why


CAPACITY = 2                                                  # the real limit of the fake provider: a third concurrent call is a 429


def at_capacity(carrying):
    return carrying >= CAPACITY


for n in range(40):                                           # the model's ordinary day: one call at a time, and the gateway counts what it carries
    burst(1, at_capacity)
check("ordinary traffic teaches nothing: no 429, no limit, nothing held", stats == {"sent": 40, "refused": 0, "held": 0, "throttled": 0} and not plan_limits.load()["models"], stats)
for n in range(5):
    burst(3, at_capacity)
check("without a limit, each burst sends its third call into a 429", stats["refused"] == 5 and stats["held"] == 0 and stats["throttled"] == 0, stats)
learned = plan_limits.load()["models"]["%s|%s" % (KEY, MODEL)]
check("the fifth 429 makes the limit, and the 429s were all at 3 calls in flight",
      learned["throttle"]["limit"] == {"concurrency": 2} and [s[1] for s in learned["throttle"]["samples"]] == [3] * 5, learned["throttle"])
check("each reading is the model's calls in flight and calls of the last 60 s, the refused call included, and the load it was judged against is kept",
      all(s[1] == 3 and s[2] == 3 for s in learned["throttle"]["samples"]) and learned["throttle"]["load"]["n"] == 55 and learned["throttle"]["load"]["refused"]["n"] == 5,
      learned["throttle"])
reasons = [burst(3, at_capacity) for n in range(5)]
check("the next five bursts send two calls each and hold the third in the gateway: no 429 reaches the provider",
      stats["refused"] == 5 and stats["throttled"] == 5 and stats["sent"] == 40 + 15 + 10, stats)
check("the held call is a hold with its reason, in the books `lane_wait` reads (the model, what it was learned from)",
      all(r is not None and "model limit of 2 in flight" in r[1] and "learned from 5 429s" in r[1] for r in reasons), reasons)
clock.now += model_throttle.LAPSE
before = stats["refused"]
answered = [dispatch(n, at_capacity) for n in range(3)]
check("after the lapse the model is tried again: a third call is sent and refused", stats["refused"] == before + 1)
check("and that one 429 re-learns the limit at once, from the readings kept", plan_limits.throttle_of(plan_limits.load(), KEY, MODEL, clock.now) == {"concurrency": 2})
settle(answered)

# the measured case: the model refuses a share of what it is sent, at any load (a provider's capacity that comes and goes)
fresh()
stats.update(sent=0, refused=0, held=0, throttled=0)
on_provider.clear()
rng = random.Random(5)
clock.now = T0 + 100000
for n in range(150):
    burst(rng.choice([1, 1, 2, 2, 3]), lambda carrying: rng.random() < 0.15)
weather = plan_limits.load()["models"]["%s|%s" % (KEY, MODEL)]["throttle"]
check("refusals that do not depend on the load: the 429s are recorded with their readings (the data is there to read)", stats["refused"] >= 20 and len(weather["samples"]) >= 5, (stats, len(weather["samples"])))
check("and no limit is learned from them: the contrast with what the model carried when it answered says the load did not decide",
      "limit" not in weather and plan_limits.throttle_of(plan_limits.load(), KEY, MODEL, clock.now) == {} and stats["throttled"] == 0, (stats, weather.get("limit")))

fresh()
text_limit = Provider429("429 You exceeded your quota: requests per minute (RPM): Limit 5, try again")
clock.now = T0 + 5000
quota_gate.count_call(HEAD, clock=clock)
event(True, text_limit)
check("a 429 that names its own limit is the existing path's (limits_from_429) and teaches no throttle reading",
      "throttle" not in (plan_limits.load()["models"].get("%s|%s" % (KEY, MODEL)) or {}), plan_limits.load())

fresh()
for n in range(5):
    plan_limits.update(lambda store, n=n: plan_limits.record_throttle(store, KEY, MODEL, "nim", 3, 3, T0 + n * 60))
clock.now = T0 + 400
for n in range(2):
    quota_gate.count_call(HEAD, clock=clock)
published_now = clock.now
quota_gate.meter_filter([HEAD], published_now)
quota_gate.publish_holds(published_now)
doc = gateway_store.read_json(os.environ["QUOTA_GATE_HOLDS_FILE"])
links = quota_gate.deployment_links([dict(HEAD, litellm_params=dict(HEAD["litellm_params"], api_key="os.environ/" + KEY))], published_now, holds=doc["holds"], spent={})
check("the holds file lists the model at its limit, and `model-cooldowns` joins it to the deployment with the reason",
      any(h["key"] == KEY and h["model"] == MODEL and "in flight" in h["why"] for h in doc["holds"]) and links["code"][0]["kind"] == "held"
      and "in flight" in links["code"][0]["why"], (doc["holds"], links))

# 5. lane_wait ------------------------------------------------------------------------------------------------------------------------------------------
print("5. a hold longer than the lane's step is not waited for while another link remains")
fresh()


class Router(object):
    def __init__(self, groups, fallbacks=()):
        self.groups, self.fallbacks, self.cooldown_cache = groups, [{"code": list(fallbacks)}] if fallbacks else [], None

    def get_model_list(self, model_name=None):
        return self.groups.get(model_name, [])


class Refused(Exception):
    status_code = 429


def walk(router, hold_seconds, state_seconds=240):
    clock_ = Clock(T0 + 9000)
    lane_wait._now, lane_wait._sleep = clock_, clock_.sleep
    quota_gate.HOLDS.clear()
    for model, seconds in hold_seconds.items():
        quota_gate.HOLDS[(KEY, model)] = (clock_.now + seconds, 60.0)
    state = {"start": clock_.now, "deadline": clock_.now + state_seconds}
    try:
        asyncio.run(lane_wait._walk_again(router, "code", Refused(), state, 1))
        outcome = "walked"
    except lane_wait.LaneOutOfQuota as gone:
        outcome = gone
    return outcome, clock_


other = deployment("tail", lane="code-fb1", model="nvidia_nim/vendor/model-z")
check("the lane's step is its head's time-box", lane_wait.step_bound(Router({"code": [HEAD]}), "code") == 50.0)
check("or its timeout, the tightest of the group", lane_wait.step_bound(Router({"code": [deployment("a", **{}), dict(deployment("b"), litellm_params={"model": "x/y", "timeout": 30})]}), "code") == 30.0)
outcome, clock_ = walk(Router({"code": [HEAD], "code-fb1": [other]}, ["code-fb1"]), {MODEL: 120.0, "vendor/model-z": 100.0})
check("every link held for longer than the step: there is nothing to prefer, so the lane waits for the earliest return inside its bound (100 s of 220), as it always did",
      outcome == "walked" and 99 <= sum(clock_.slept) <= 104, (outcome, clock_.slept))
outcome, clock_ = walk(Router({"code": [HEAD], "code-fb1": [other]}, ["code-fb1"]), {MODEL: 300.0, "vendor/model-z": 400.0})
check("and when even the earliest return is past its bound the lane gets the 429 that says when, without sleeping",
      isinstance(outcome, lane_wait.LaneOutOfQuota) and not clock_.slept and abs(outcome.until - (T0 + 9000 + 300)) < 1e-6, (outcome, clock_.slept))
outcome, clock_ = walk(Router({"code": [HEAD]}), {MODEL: 30.0})
check("a hold within the step is waited for, exactly (control: the wait the lane always did)", outcome == "walked" and 29 <= sum(clock_.slept) <= 33, (outcome, clock_.slept))
bare = {"code": [dict(HEAD, model_info={"id": "head"})]}
outcome, clock_ = walk(Router(bare), {MODEL: 120.0})
check("a lane that names no step bound waits as before (nothing is skipped on a guess)", outcome == "walked" and 119 <= sum(clock_.slept) <= 125, (outcome, clock_.slept))
outcome, clock_ = walk(Router({"code": [HEAD], "code-fb1": [other]}, ["code-fb1"]), {MODEL: 120.0})
check("a link that is not held keeps the lane walking: the long hold on the head is not waited for", outcome == "walked" and sum(clock_.slept) < 20, (outcome, clock_.slept))

if failed:
    print("\n%d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("\nall claims hold")
