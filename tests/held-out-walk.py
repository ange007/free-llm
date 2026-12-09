# -*- coding: utf-8 -*-
"""A walk that nothing could answer differently on another try is not walked again for nothing: it waits for a hold that ends soon, or ends at once
with one clear error.

Measured 2026-11-05 on one gateway (LiteLLM 1.99, `journalctl -u litellm`): from 08:21 UTC one account answered every model 402 "API budget
exhausted" in 0.2 s while the other links of `strong` were held (spent, marked failing). Each walk of the lane was one 402 and six "No deployments
available ... cooldown_list=[]"; lane_wait read the walk's 429 as capacity with no known return and walked it again after 2/4/8/15/30 s - 4-7 walks,
44-97 attempts per request ("the client disconnected 61 s into its request, after 44 attempt(s)") - until the client hung up at 60-270 s.
About 350 room calls failed that way. Plain assertions, no pytest, no litellm, no network, nothing under /etc/litellm:
`python3 tests/held-out-walk.py`.

  1. chain_deadline sorts a failed attempt: held out by the gate or refused outright (402 budget, 401) = dead; a 429, a 5xx, or a group the router
     itself had nothing for (a link at its rpm) = live; a record that does not count is None (lane_wait then walks again as before)
  2. the outage's walk (one 402, the rest held out by the gate, no hold ending soon) ends after ONE walk with a `LaneHeldOut` that says so - no sleep
  3. the same walk with a hold that ends within the caller's hold wait (an agent: 10 s) waits for it and is answered on the next walk
  4. a walk the router emptied by itself (a link at its rpm, owner decision C) and one with a live upstream failure still back off and walk again
"""
import asyncio
import atexit
import importlib
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="held-out-walk-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["LITELLM_POLICY"] = os.path.join(WORK, "providers.yaml")
os.environ["QUOTA_GATE_DIR"] = WORK
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(WORK, "holds.json")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


class _Error(Exception):
    def __init__(self, message="", model="", llm_provider="", status_code=None, **_kw):
        super().__init__(message)
        self.message, self.status_code = message, status_code


class RateLimitError(_Error):
    def __init__(self, message="", model="", llm_provider="", **kw):
        super().__init__(message, model, llm_provider, status_code=429, **kw)


class RouterRateLimitError(RateLimitError):
    pass


class _Cooldowns(object):
    def get_active_cooldowns(self, ids, _span):
        return []


class Router(object):
    """The Router methods chain_deadline and lane_wait wrap, and a walk shaped like LiteLLM's: each group of the chain is one attempt through
    `make_call`; the attempt asks the gate's filter for the group's deployments, then (when one is left) `_get_timeout` and the provider.
    `gate(deployment, t)`, `full(group, t)` (the router's own rpm check) and `provider(deployment, t)` see the seconds since the request began."""
    cooldown_time = 60

    def __init__(self, groups, fallbacks, gate, provider, full, clock):
        self.groups, self.fallbacks, self.gate, self.provider, self.full, self.clock = groups, fallbacks, gate, provider, full, clock
        self.cooldown_cache = _Cooldowns()
        self.sent, self.walks = [], 0                       # the deployments a provider was asked, in order; the walks of the chain

    def _t(self):
        return self.clock["t"] - self.clock["start"]

    def get_model_list(self, model_name=None):
        return [{"model_name": model_name, "model_info": {"id": d}, "litellm_params": {"model": "openai/%s" % d}} for d in self.groups.get(model_name, [])]

    async def make_call(self, original_function, *args, **kwargs):
        return await original_function(*args, **kwargs)

    def _get_timeout(self, kwargs, data):
        return (data or {}).get("timeout")

    def _time_to_sleep_before_retry(self, e, *args, **kwargs):
        return 0

    async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
        return None

    async def _attempt(self, group, **kwargs):
        offered = self.get_model_list(group)
        kept = [d for d in offered if self.gate(d["model_info"]["id"], self._t())]
        if offered and not kept:
            quota_gate.held_out(kwargs)                     # what the real filter does when it leaves a group nothing
        if self.full(group, self._t()):
            kept = []                                       # the router's own pre-call check: every link at its rpm
        if not kept:
            raise RouterRateLimitError("No deployments available for selected model, Try again in 60 seconds. Passed model=%s. cooldown_list=[]" % group)
        deployment = kept[0]["model_info"]["id"]
        self._get_timeout(kwargs=kwargs, data={"model": "openai/%s" % deployment, "timeout": 120})
        self.sent.append(deployment)
        answer = self.provider(deployment, self._t())
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def acompletion(self, model, messages, stream=False, **kwargs):
        self.walks += 1
        last = None
        for group in lane_chain.chain_of(self, model):
            try:
                return await self.make_call(self._attempt, group, **dict(kwargs, model=group))
            except Exception as error:                      # noqa: BLE001 - the next group, as the router's fallbacks do
                last = error
        raise last

    @staticmethod
    def generate_model_id(model_group, litellm_params):
        return model_group


def stub_litellm():
    stub = types.ModuleType("litellm")
    stub.RateLimitError, stub.Timeout = RateLimitError, _Error
    stub.__path__ = []
    for name, attrs in {"litellm.integrations": {}, "litellm.integrations.custom_logger": {"CustomLogger": object},
                        "litellm.router": {"Router": Router}}.items():
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub
    sys.modules["room_sticky"] = None                       # no pin wrap: the walk alone


stub_litellm()
quota_gate = importlib.import_module("quota_gate")
chain_deadline = importlib.import_module("chain_deadline")
lane_wait = importlib.import_module("lane_wait")
lane_chain = importlib.import_module("lane_chain")
check("lane_wait wrapped the router's acompletion (the walk loop under test)", getattr(Router.acompletion, "_rig_lane_wait", False))

# ---- 1. what an attempt is ----------------------------------------------------------------------------------------------------------------------------
print("1. chain_deadline sorts a failed attempt")


def attempt(error, picked=False, held=False):
    """`live` after one failed attempt of a fresh record: 1 = live, 0 = dead."""
    state = {"live": 0, "picked": picked, "held": held}
    chain_deadline._count_attempt(state, error)
    return state["live"]


budget = _Error('{"object":"error","message":"API budget exhausted.","type":"billing_api_budget_exhausted","code":"402"}')
check("a 402 the provider answered is dead: another try gets the same refusal", attempt(_Error("payment", status_code=402), picked=True) == 0)
check("...and so is a 401", attempt(_Error("unauthorized", status_code=401), picked=True) == 0)
check("...and a 402 'budget exhausted' whose exception carries no status (quota_gate.spent_budget reads the words)", attempt(budget, picked=True) == 0)
check("a 429, a 503 and a timeout from the provider are live", all(attempt(_Error("x", status_code=code), picked=True) == 1 for code in (429, 503, 408))
      and attempt(_Error("timed out"), picked=True) == 1)
check("a group the gate's books held out whole is dead", attempt(RouterRateLimitError("No deployments"), held=True) == 0)
check("a group the router itself had nothing for (its rpm, a cooldown) is live", attempt(RouterRateLimitError("No deployments")) == 1)
check("a record stamped before the count existed says None: lane_wait walks again as it always did",
      chain_deadline.live_attempts({"id": "x", "start": 1.0, "deadline": 2.0}) is None and chain_deadline.live_attempts({"live": 2}) == 2)
stopped = _Error("budget spent")
stopped._rig_chain_stop = True
check("chain_deadline's own stop is no attempt at all", attempt(stopped) == 0)

# ---- the walk ---------------------------------------------------------------------------------------------------------------------------------------------
GROUPS = {"strong": ["acct-a"], "strong-fb1": ["held-link"], "strong-fb2": ["marked-failing"]}
FALLBACKS = [{"strong": ["strong-fb1", "strong-fb2"]}]
ROOM = {"user_api_key_alias": "room-0123abcd-task"}
REFUSED = _Error("MistralException - API budget exhausted.", status_code=402)


def run(provider, gate, back, full=lambda group, t: False):
    """One room request through lane_wait and chain_deadline on the stub router. `back`: {deployment: seconds after the start when its hold ends, or
    None (no known return)}, what lane_wait reads as each link's return (the cooldowns and holds the real books would give).
    Returns (the answer or the exception, the router, the sleeps)."""
    clock = {"t": time.time(), "slept": []}
    clock["start"] = clock["t"]
    router = Router(GROUPS, FALLBACKS, gate, provider, full, clock)

    async def sleep(seconds, *args):
        clock["slept"].append(round(seconds, 2))
        clock["t"] += seconds

    def returns(r, alias, now, spent=None, held=None):
        out = []
        for group in lane_chain.chain_of(r, alias):
            for deployment in r.groups.get(group, []):
                end = back.get(deployment)
                out.append((deployment, clock["start"] + end if end is not None and clock["start"] + end > now else None))
        return out

    lane_wait._now, lane_wait._sleep, lane_wait.returns = (lambda: clock["t"]), sleep, returns
    lane_wait.JITTER, lane_wait.STAGGER = 0.0, 0.0
    lane_wait._LANES.clear()
    try:
        result = asyncio.run(Router.acompletion(router, "strong", [{"role": "user", "content": "hi"}], metadata=dict(ROOM)))
    except Exception as error:                              # noqa: BLE001 - what the client is answered is the claim
        result = error
    return result, router, clock["slept"]


def held_until(ends):
    """A gate that holds each deployment of `ends` out until that many seconds after the start (None: for the whole request)."""
    return lambda deployment, t: not (deployment in ends and (ends[deployment] is None or t < ends[deployment]))


def answers(refused=(), first=None):
    """A provider: `refused` deployments answer the 402; `first` = {deployment: error} fails that deployment's first call only."""
    first = dict(first or {})

    def provider(deployment, t):
        if deployment in first:
            return first.pop(deployment)
        return REFUSED if deployment in refused else "answered by %s" % deployment
    return provider


# ---- 2. the outage ------------------------------------------------------------------------------------------------------------------------------------------
print("2. the outage's walk ends at once")
outage, router, slept = run(answers(refused={"acct-a"}), held_until({"held-link": 6 * 3600.0, "marked-failing": None}),
                            back={"held-link": 6 * 3600.0, "marked-failing": None})
check("the request ends with one LaneHeldOut, not the walk's bare 'No deployments available'", isinstance(outage, lane_wait.LaneHeldOut), repr(outage))
check("...after ONE walk and no sleep (it was 4-7 walks and 60-270 s)", router.walks == 1 and slept == [], "walks=%d slept=%s" % (router.walks, slept))
check("...one call upstream, the refusing account once", router.sent == ["acct-a"], router.sent)
text = str(outage)
check("...its words say the lane, that its links are held out, the earliest known return and what the provider answered (not only 'No deployments')",
      "lane strong" in text and "held out" in text and "earliest known return" in text and "the last provider answer: MistralException - API budget exhausted" in text, text)
check("...a 429 to the client, as LaneOutOfQuota is", getattr(outage, "status_code", None) == 429, getattr(outage, "status_code", None))

# ---- 3. a hold that ends soon ---------------------------------------------------------------------------------------------------------------------------------
print("3. a hold that ends within the caller's hold wait")
soon, router, slept = run(answers(refused={"acct-a"}), held_until({"held-link": 4.0, "marked-failing": None}),
                          back={"held-link": 4.0, "marked-failing": None})
check("a link back in 4 s (an agent waits up to its key_wait, 10 s) is waited for and the next walk is answered by it",
      soon == "answered by held-link" and router.walks == 2, "%r walks=%d" % (soon, router.walks))
check("...the one sleep is to the hold's end", slept[:1] and 3.9 <= slept[0] <= 4.1, slept)
far, router, slept = run(answers(refused={"acct-a"}), held_until({"held-link": 30.0, "marked-failing": None}),
                         back={"held-link": 30.0, "marked-failing": None})
check("a hold 30 s away is past the agent's hold wait: LaneHeldOut at once, naming that return",
      isinstance(far, lane_wait.LaneHeldOut) and router.walks == 1 and slept == [] and far.until is not None,
      "%r walks=%d slept=%s" % (far, router.walks, slept))

# ---- 4. what still walks again -----------------------------------------------------------------------------------------------------------------------------
print("4. what is still walked again")
rpm, router, slept = run(answers(refused={"acct-a"}), held_until({}), back={}, full=lambda group, t: group != "strong" and t < 1.0)
check("every other link at its rpm (the router's own check, not the gate's books): the walk backs off and is answered on the next",
      rpm == "answered by held-link" and router.walks == 2 and slept[:1] == [lane_wait.BACKOFF[0]], "%r walks=%d slept=%s" % (rpm, router.walks, slept))
flaky, router, slept = run(answers(first={"acct-a": _Error("upstream 503", status_code=503)}), held_until({"held-link": 6 * 3600.0, "marked-failing": None}),
                           back={"held-link": 6 * 3600.0, "marked-failing": None})
check("a 503 from the one link the gate left is live: backoff, walk again, answered", flaky == "answered by acct-a" and router.walks == 2
      and slept[:1] == [lane_wait.BACKOFF[0]], "%r walks=%d slept=%s" % (flaky, router.walks, slept))
every, router, slept = run(answers(), held_until({"acct-a": 60.0, "held-link": 60.0, "marked-failing": 60.0}),
                           back={"acct-a": 60.0, "held-link": 60.0, "marked-failing": 60.0})
check("every link held with a known return inside the bound: the lane still waits for the earliest one, as before",
      every == "answered by acct-a" and router.walks == 2 and slept[:1] and 59.9 <= slept[0] <= 60.1, "%r walks=%d slept=%s" % (every, router.walks, slept))

for name in [n for n in sys.modules if n == "litellm" or n.startswith("litellm.")] + ["chain_deadline", "lane_wait", "quota_gate", "room_sticky"]:
    sys.modules.pop(name, None)
print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
