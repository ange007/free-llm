# -*- coding: utf-8 -*-
"""A call records the time it waited in our layer, and that time is not charged to the provider.

Measured 2026-11-08 on one gateway: a free model asked directly through the gateway answered its first token in 0.6-0.8 s (3 calls, a 30k-token prompt);
the same model in rooms over 72 h answered it at p50 10.2-11.1 s whatever the prompt size. quota_gate's filter waits up to `key_wait` seconds (an agent
10 s) for a held counter slot after chain_deadline stamped the attempt's `fl_link_start`, so that wait was the deployment's own seconds to the planner and to
model-reliability, and nothing recorded it; lane_wait's sleeps between walks were in no reader either. Plain assertions, no pytest, no litellm, no network,
nothing under /etc/litellm: `python3 tests/wait-is-recorded.py`.

  1. chain_deadline.note_wait sums each gate's seconds into `spend_logs_metadata.fl_wait` and `fl_wait_s`; a wait inside the attempt moves `fl_link_start`
     and the attempt's own clock past it, a wait between attempts does not; a tiny, negative, non-numeric wait or a call with no metadata changes nothing
  2. quota_gate's filter: a counter wait is stamped `meter` and moved out of the attempt's start, one journal line from METER_WAIT_SAY_S; no wait, no stamp
  3. lane_wait: the sleep before a walk again is stamped `lane` on the request, the attempt's start left to the next attempt's own stamp
  4. the readers: latency_plan.link_seconds of a row is the provider's time and wait_seconds ours; model-reliability's `wait` uses the same expression
"""
import asyncio
import contextlib
import importlib
import io
import os
import re
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="wait-is-recorded-")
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
    """The Router methods chain_deadline and lane_wait wrap (tests/held-out-walk.py's walk): each group of the chain is one attempt through `make_call`."""
    cooldown_time = 60

    def __init__(self, groups, fallbacks, provider, clock):
        self.groups, self.fallbacks, self.provider, self.clock = groups, fallbacks, provider, clock
        self.cooldown_cache = _Cooldowns()
        self.walks = 0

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
        if not offered:
            raise RouterRateLimitError("No deployments available for selected model. Passed model=%s. cooldown_list=[]" % group)
        deployment = offered[0]["model_info"]["id"]
        self._get_timeout(kwargs=kwargs, data={"model": "openai/%s" % deployment, "timeout": 120})
        answer = self.provider(deployment)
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
    sys.modules["room_sticky"] = None


stub_litellm()
quota_gate = importlib.import_module("quota_gate")
chain_deadline = importlib.import_module("chain_deadline")
lane_wait = importlib.import_module("lane_wait")
lane_chain = importlib.import_module("lane_chain")
latency_plan = importlib.import_module("latency_plan")
ROOM = {"user_api_key_alias": "room-0123abcd-task"}


def opened_attempt(at):
    """A request's kwargs as `_make_call` leaves them when it opens an attempt at epoch `at`: the chain record and the row's `fl_link_start`."""
    kwargs = {"model": "strong", "metadata": dict(ROOM)}
    state = chain_deadline.chain_clock(kwargs, create=True)
    state["link_start"] = at
    kwargs["metadata"]["spend_logs_metadata"] = {"fl_link_start": at}
    return kwargs, state


# ---- 1. the stamp --------------------------------------------------------------------------------------------------------------------------------------------
print("1. chain_deadline.note_wait")
kwargs, state = opened_attempt(1000.0)
chain_deadline.note_wait(kwargs, "meter", 4.0, in_link=True)
tag = kwargs["metadata"]["spend_logs_metadata"]
check("a wait inside the attempt is stamped by gate and in total", tag.get("fl_wait") == {"meter": 4.0} and tag.get("fl_wait_s") == 4.0, tag)
check("...and the attempt's start moves past it, on the row and on the chain's own clock", tag["fl_link_start"] == 1004.0 and state["link_start"] == 1004.0,
      (tag["fl_link_start"], state["link_start"]))
chain_deadline.note_wait(kwargs, "lane", 2.5)
chain_deadline.note_wait(kwargs, "meter", 1.0, in_link=True)
check("waits add up per gate and in total", tag["fl_wait"] == {"meter": 5.0, "lane": 2.5} and tag["fl_wait_s"] == 7.5, tag)
check("a wait between attempts leaves the row's link start alone and moves the failed attempt's clock (its `seconds` are read when the next opens)",
      tag["fl_link_start"] == 1005.0 and state["link_start"] == 1007.5, (tag["fl_link_start"], state["link_start"]))
before = repr(kwargs)
for odd in (0.001, -3.0, float("nan"), float("inf"), "soon", None):
    chain_deadline.note_wait(kwargs, "meter", odd, in_link=True)
check("a tiny, negative, non-finite or unreadable wait changes nothing", repr(kwargs) == before, kwargs)
bare = {"model": "strong"}
chain_deadline.note_wait(bare, "meter", 3.0, in_link=True)
check("a call with no metadata is left with none (no argument a provider might refuse)", bare == {"model": "strong"}, bare)

# ---- 2. quota_gate's filter -----------------------------------------------------------------------------------------------------------------------------------
print("2. quota_gate's counter wait")
check("the counter is loaded here (the filter's wait exists only with it)", quota_gate.call_meter is not None)
DEPLOYMENTS = [{"model_name": "strong", "model_info": {"id": "acct-a"}, "litellm_params": {"model": "openai/acct-a"}}]
real_meter_gate = quota_gate.meter_gate


def waiting(seconds):
    async def meter_gate(deployments, wait_max=None, **_kw):
        await asyncio.sleep(seconds)
        return list(deployments)
    return meter_gate


def filtered(seconds, say_from=None):
    """One pass of the real filter with a counter that holds the call `seconds`: (the deployments kept, the request's kwargs, its chain record, the journal)."""
    quota_gate.meter_gate = waiting(seconds)
    said = quota_gate.METER_WAIT_SAY_S
    if say_from is not None:
        quota_gate.METER_WAIT_SAY_S = say_from
    kwargs, state = opened_attempt(time.time())
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            kept = asyncio.run(quota_gate.QuotaGate().async_filter_deployments("strong", list(DEPLOYMENTS), [], request_kwargs=kwargs))
    finally:
        quota_gate.meter_gate, quota_gate.METER_WAIT_SAY_S = real_meter_gate, said
    return kept, kwargs, state, out.getvalue()


started = time.time()
kept, kwargs, state, journal = filtered(0.3, say_from=0.2)
tag = kwargs["metadata"]["spend_logs_metadata"]
waited = (tag.get("fl_wait") or {}).get("meter")
check("the filter kept what the counter let through", [d["model_info"]["id"] for d in kept] == ["acct-a"], kept)
check("a 0.3 s counter wait is stamped `meter` on the request", isinstance(waited, float) and 0.28 <= waited <= 1.5 and tag.get("fl_wait_s") == waited, tag)
check("...and the attempt's start is after it: the provider's seconds begin when the counter let the call go",
      tag["fl_link_start"] >= started + 0.28 and abs(state["link_start"] - tag["fl_link_start"]) < 0.01, (started, tag["fl_link_start"], state["link_start"]))
check("...with one journal line naming the wait, the lane and the caller",
      journal.count("quota_gate: waited") == 1 and "strong" in journal and "room-0123abcd-task" in journal, journal)
kept, kwargs, state, journal = filtered(0.0)
check("a call the counter let through at once carries no wait and says nothing",
      "fl_wait" not in kwargs["metadata"]["spend_logs_metadata"] and "quota_gate: waited" not in journal, (kwargs["metadata"], journal))
kept, kwargs, state, journal = filtered(0.3)
check("a wait under METER_WAIT_SAY_S is on the row only, not in the journal", "fl_wait" in kwargs["metadata"]["spend_logs_metadata"]
      and "quota_gate: waited" not in journal, journal)

print("2b. through the real attempt: chain_deadline's make_call, the gate's filter, a fallback")


class FilteringRouter(Router):
    """The walk with the gate's real filter inside each attempt, after chain_deadline's `_make_call` opened it - the order LiteLLM's router has."""

    async def _attempt(self, group, **kwargs):
        offered = self.get_model_list(group)
        kept = await quota_gate.QuotaGate().async_filter_deployments(group, offered, [], request_kwargs=kwargs)
        if not kept:
            raise RouterRateLimitError("No deployments available for selected model. Passed model=%s. cooldown_list=[]" % group)
        deployment = kept[0]["model_info"]["id"]
        self._get_timeout(kwargs=kwargs, data={"model": "openai/%s" % deployment, "timeout": 120})
        answer = self.provider(deployment)
        if isinstance(answer, Exception):
            raise answer
        return answer


calls = []


async def first_call_waits(deployments, wait_max=None, **_kw):
    calls.append(1)
    if len(calls) == 1:
        await asyncio.sleep(0.3)                            # the counter holds the first attempt's call 0.3 s
    return list(deployments)


quota_gate.meter_gate = first_call_waits
meta = dict(ROOM)
router = FilteringRouter({"strong": ["acct-a"], "strong-fb1": ["acct-b"]}, [{"strong": ["strong-fb1"]}],
                         lambda deployment: _Error("upstream 503", status_code=503) if deployment == "acct-a" else "answered by %s" % deployment, {})
began = time.time()
try:
    answer = asyncio.run(FilteringRouter.acompletion(router, "strong", [{"role": "user", "content": "hi"}], metadata=meta))
except Exception as error:                                  # noqa: BLE001
    answer = error
finally:
    quota_gate.meter_gate = real_meter_gate
tag = meta.get("spend_logs_metadata") or {}
links = tag.get("fl_failed_links") or []
check("the head failed and its fallback answered, in one walk", answer == "answered by acct-b" and router.walks == 1 and len(calls) == 2, (answer, router.walks, calls))
check("the row carries the head's counter wait", 0.28 <= (tag.get("fl_wait") or {}).get("meter", 0) <= 1.5, tag)
check("the failed head's own seconds do not hold the 0.3 s it waited for the counter", len(links) == 1 and links[0].get("seconds", 9) < 0.2, links)
check("the answering link's start is its own (after the head's wait)", isinstance(tag.get("fl_link_start"), float) and tag["fl_link_start"] >= began + 0.28, tag)

# ---- 3. lane_wait --------------------------------------------------------------------------------------------------------------------------------------------
print("3. lane_wait's sleep between walks")
GROUPS = {"strong": ["acct-a"]}
FALLBACKS = []


def walk(provider):
    clock = {"t": time.time(), "slept": []}

    async def sleep(seconds, *args):
        clock["slept"].append(round(seconds, 2))
        clock["t"] += seconds

    lane_wait._now, lane_wait._sleep = (lambda: clock["t"]), sleep
    lane_wait.returns = lambda r, alias, now, spent=None, held=None, keep=None: [("acct-a", None)]
    lane_wait.JITTER, lane_wait.STAGGER = 0.0, 0.0
    lane_wait._LANES.clear()
    meta = dict(ROOM)
    router = Router(GROUPS, FALLBACKS, provider, clock)
    try:
        result = asyncio.run(Router.acompletion(router, "strong", [{"role": "user", "content": "hi"}], metadata=meta))
    except Exception as error:                              # noqa: BLE001
        result = error
    return result, router, clock["slept"], meta


first = {"acct-a": RateLimitError("upstream 429: slow down")}         # capacity, no known return: lane_wait backs off and walks again


def flaky(deployment):
    return first.pop(deployment) if deployment in first else "answered by %s" % deployment


answer, router, slept, meta = walk(flaky)
tag = meta.get("spend_logs_metadata") or {}
check("a 429 is backed off and walked again (the walk under test)", answer == "answered by acct-a" and router.walks == 2 and slept, (answer, router.walks, slept))
check("the sleep before the second walk is stamped `lane` on the request, the total with it",
      (tag.get("fl_wait") or {}).get("lane") == round(sum(slept), 3) and tag.get("fl_wait_s") == round(sum(slept), 3), (tag, slept))
answer, router, slept, meta = walk(lambda deployment: "answered by %s" % deployment)
check("a request answered on its first walk carries no wait", "fl_wait" not in (meta.get("spend_logs_metadata") or {}), meta)

# ---- 4. the readers ------------------------------------------------------------------------------------------------------------------------------------------
print("4. the readers")
row = {"start_us": 1_000 * 1_000_000, "end_us": 1_012 * 1_000_000, "spend_logs_metadata": {"fl_link_start": 1_009.0, "fl_wait_s": 9.0}}
check("a row's link seconds are the provider's (12 s request, 9 s of it ours: 3 s) and its wait seconds ours",
      latency_plan.link_seconds(row) == 3.0 and latency_plan.wait_seconds(row) == 9.0, (latency_plan.link_seconds(row), latency_plan.wait_seconds(row)))
check("a row with no stamp waited 0 s; an unreadable stamp too",
      latency_plan.wait_seconds({"spend_logs_metadata": {}}) == 0.0 and latency_plan.wait_seconds({"spend_logs_metadata": {"fl_wait_s": "x"}}) == 0.0)
with open(os.path.join(ROOT, "litellm", "model-reliability"), encoding="utf-8") as handle:
    script = handle.read()
found = re.search(r'^WAIT_SEC="(.*)"$', script, re.M)
stamp = re.search(r'^WAIT_STAMP="(.*)"$', script, re.M)
check("model-reliability's wait is latency_plan.WAIT_SECONDS, one expression (the stamp read as the new key, else the old one)",
      found is not None and stamp is not None
      and found.group(1).replace("\\$", "$").replace('\\"', '"').replace("$WAIT_STAMP", stamp.group(1)) == latency_plan.WAIT_SECONDS, found and found.group(1))
check("...read into its per-deployment latency as `wait`, beside the provider's own seconds",
      "($WAIT_SEC) w" in script and "'wait', json_build_object('n', count(*) filter (where w > 0)" in script)

for name in [n for n in sys.modules if n == "litellm" or n.startswith("litellm.")] + ["chain_deadline", "lane_wait", "quota_gate", "room_sticky"]:
    sys.modules.pop(name, None)
shutil.rmtree(WORK, ignore_errors=True)
print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
