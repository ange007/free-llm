# -*- coding: utf-8 -*-
"""A link marked failing is a request's last resort, never the reason it is refused; a held lane is answered at once, with a return of its own links.

Measured 2026-11-09 on one gateway (LiteLLM 1.99, `journalctl -u litellm`, the spend log): a reviewer room asked for a reader rated 71+
(`reader_bar`), which left two groups of `review`: its head (one model paced to 20 calls a day, one marked failing) and a link with the same
marked model. `failing_filter` kept the mark because the lane's other, unrated links were usable - but not for this request - so every walk
was held out whole. 355 requests in 3.5 h ended in a `LaneHeldOut` after about 5 s (two retry sleeps of a group the gate had held out whole)
that named "the earliest known return 2026-11-10T00:00:00Z": the return of a link the reader could not use. Plain assertions, no pytest, no
litellm, no network, nothing under /etc/litellm: `python3 tests/held-lane-last-resort.py`.

  1. the reviewer's walk: the marked links are let in on a second walk at once, and the request is answered by one (it was a LaneHeldOut)
  2. the same for a stream (no lane_wait loop): one more walk with the marked links, answered
  3. a walk with no marked link held out is not walked again for nothing: LaneHeldOut as before
  4. the 429's return is one of the request's own links (not a link its reader bar left out), and its Retry-After is capped
  5. a retry of a group the gate held out whole is not slept before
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
WORK = tempfile.mkdtemp(prefix="held-lane-last-resort-")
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
    def __init__(self, ends):
        self.ends = ends                                    # {deployment id: epoch its cooldown ends}

    def get_active_cooldowns(self, ids, _span):
        return [(i, {"timestamp": self.ends[i] - 60.0, "cooldown_time": 60.0}) for i in ids if i in self.ends]


class Router(object):
    """A walk shaped like LiteLLM's: each group of the chain is one attempt through `make_call`; the attempt runs the deployment filters the proxy
    runs (the reader's keep, the gate's books for `paced`, quota_gate's real `failing_filter`), then asks the provider."""
    cooldown_time = 60

    def __init__(self, groups, fallbacks, held, cooling=None):
        self.groups, self.fallbacks, self.held = groups, fallbacks, held
        self.cooldown_cache = _Cooldowns(cooling or {})
        self.sent, self.walks, self.errors = [], 0, []

    def get_model_list(self, model_name=None):
        return [{"model_name": model_name, "model_info": {"id": d}, "litellm_params": {"model": "openai/%s" % d}} for d in self.groups.get(model_name, [])]

    async def make_call(self, original_function, *args, **kwargs):
        return await original_function(*args, **kwargs)

    def _get_timeout(self, kwargs, data):
        return (data or {}).get("timeout")

    def _time_to_sleep_before_retry(self, e, *args, **kwargs):
        return 2.5                                          # what LiteLLM computes for a group with no healthy deployment

    async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
        return None

    async def _attempt(self, group, **kwargs):
        offered = self.get_model_list(group)
        keep = (kwargs.get("metadata") or {}).get("fl_reader_keep")
        kept = [d for d in offered if not keep or d["model_info"]["id"] in keep]
        kept = [d for d in kept if d["model_info"]["id"] not in self.held]
        kept = quota_gate.failing_filter(group, kept, request_kwargs=kwargs, spent={})
        if offered and not kept:
            quota_gate.held_out(kwargs)                     # what the real filter does when it leaves a group nothing
            raise RouterRateLimitError("No deployments available for selected model, Try again in 60 seconds. Passed model=%s. cooldown_list=[]" % group)
        deployment = kept[0]["model_info"]["id"]
        self._get_timeout(kwargs=kwargs, data={"model": "openai/%s" % deployment, "timeout": 120})
        self.sent.append(deployment)
        return "answered by %s" % deployment

    async def acompletion(self, model, messages, stream=False, **kwargs):
        self.walks += 1
        last = None
        keep = (kwargs.get("metadata") or {}).get("fl_reader_keep")
        for group in lane_chain.chain_of(self, model):
            if keep and not any(d in keep for d in self.groups.get(group, [])):
                continue                                    # room_sticky walks only the groups that hold a reader
            try:
                return await self.make_call(self._attempt, group, **dict(kwargs, model=group))
            except Exception as error:                      # noqa: BLE001 - the next group, as the router's fallbacks do
                self.errors.append(error)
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

# The lane, as on 2026-11-09: `paced` is the head's rated model, held by the gate's day pace; `marked` is the other rated model, marked failing on
# the lane by `model-plan --adapt`; `plain-a` and `plain-b` are links the reader's bar leaves out (and are usable on the lane's books).
GROUPS = {"review": ["paced", "marked"], "review-fb4": ["marked"], "review-fb5": ["plain-a"], "review-fb2": ["plain-b"]}
FALLBACKS = [{"review": ["review-fb4", "review-fb5", "review-fb2"]}]
MARKED = {"openai/marked"}


class _LiveTimeout(object):
    @staticmethod
    def failing_links(group, now):
        return set(MARKED)

    @staticmethod
    def lane_links(group, now):
        return [{"litellm_params": {"model": "openai/%s" % d}, "model_info": {"id": d}} for g in GROUPS for d in GROUPS[g]]


quota_gate.live_timeout = _LiveTimeout()


def run(held, keep, stream=False, cooling=None):
    """One reviewer request through lane_wait and chain_deadline on the stub router. Returns (the answer or the exception, the router, the sleeps)."""
    clock = {"t": time.time(), "slept": []}

    async def sleep(seconds, *args):
        clock["slept"].append(round(seconds, 2))
        clock["t"] += seconds

    router = Router(GROUPS, FALLBACKS, held, cooling)
    lane_wait._now, lane_wait._sleep = (lambda: clock["t"]), sleep
    lane_wait.JITTER, lane_wait.STAGGER = 0.0, 0.0
    lane_wait._LANES.clear()
    meta = {"user_api_key_alias": "room-0123abcd-review", "fl_pinned": True, "fl_reader_keep": list(keep)}
    try:
        result = asyncio.run(Router.acompletion(router, "review", [{"role": "user", "content": "review this"}], stream=stream, metadata=meta))
    except Exception as error:                              # noqa: BLE001 - what the client is answered is the claim
        result = error
    return result, router, clock["slept"]


# ---- 1. the reviewer ------------------------------------------------------------------------------------------------------------------------------------
print("1. the reviewer's walk: the marked links are its last resort")
answer, router, slept = run(held={"paced"}, keep={"paced", "marked"})
check("the request is answered by the marked link (it was a LaneHeldOut after ~5 s)", answer == "answered by marked", repr(answer))
check("...on the second walk, with no sleep", router.walks == 2 and slept == [], "walks=%d slept=%s" % (router.walks, slept))
check("...one call upstream", router.sent == ["marked"], router.sent)

# ---- 2. a stream ------------------------------------------------------------------------------------------------------------------------------------------
print("2. a stream has no lane_wait loop: one more walk all the same")
answer, router, slept = run(held={"paced"}, keep={"paced", "marked"}, stream=True)
check("a streamed request is answered by the marked link on a second walk", answer == "answered by marked" and router.walks == 2,
      "%r walks=%d" % (answer, router.walks))

# ---- 3. nothing marked was held out ----------------------------------------------------------------------------------------------------------------------
print("3. no second walk for nothing")
MARKED.clear()
nothing, router, slept = run(held={"paced", "marked"}, keep={"paced", "marked"})
check("every reading link held by the gate's books and none marked: one walk, a LaneHeldOut at once",
      isinstance(nothing, lane_wait.LaneHeldOut) and router.walks == 1 and slept == [], "%r walks=%d slept=%s" % (nothing, router.walks, slept))
MARKED.add("openai/marked")

# ---- 4. whose return ---------------------------------------------------------------------------------------------------------------------------------------
print("4. the return the 429 names is one of the request's own links")
start = time.time()
far, router, slept = run(held={"paced", "marked"}, keep={"paced"}, cooling={"paced": start + 3600.0, "plain-a": start + 600.0})
until = getattr(far, "until", None)
check("a 429 from the gateway (LaneHeldOut or LaneOutOfQuota)", isinstance(far, (lane_wait.LaneHeldOut, lane_wait.LaneOutOfQuota)), repr(far))
check("...whose return is the reader's own link (an hour), not the unread link back in 10 minutes",
      until is not None and until >= start + 3500.0, "until=%s (start+%s)" % (until, None if until is None else round(until - start)))
check("...and whose Retry-After is capped at %d s, not the hour" % lane_wait.RETRY_AFTER_MAX,
      getattr(far, "retry_after", None) == int(lane_wait.RETRY_AFTER_MAX) and (getattr(far, "headers", None) or {}).get("retry-after") == str(int(lane_wait.RETRY_AFTER_MAX)),
      "%s %s" % (getattr(far, "retry_after", None), getattr(far, "headers", None)))
check("lane_wait.retry_after: a return 20 s away is said as 20 s", lane_wait.retry_after(lane_wait._now() + 20.0) in (20, 21))

# ---- 5. no sleep before a retry the books decide --------------------------------------------------------------------------------------------------------
print("5. a group held out whole is retried without a sleep")
held_errors = [e for e in router.errors if getattr(e, "_rig_held", False)]
check("the walk's errors of groups the gate held out whole are marked", len(held_errors) == len(router.errors) and held_errors, router.errors)
check("...and the router sleeps 0 s before retrying one (it slept ~2.5 s twice per request)",
      held_errors and chain_deadline._time_to_sleep_before_retry(router, held_errors[0], 2, 2) == 0)
check("an unmarked error still sleeps what the router says", chain_deadline._time_to_sleep_before_retry(router, _Error("503"), 2, 2) == 2.5)

for name in [n for n in sys.modules if n == "litellm" or n.startswith("litellm.")] + ["chain_deadline", "lane_wait", "quota_gate", "room_sticky"]:
    sys.modules.pop(name, None)
print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
