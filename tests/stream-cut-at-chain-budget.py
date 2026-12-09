# -*- coding: utf-8 -*-
"""A stream with no answer is cut when its request's budget is spent, not only at its row's timeout: no attempt runs past what the chain has left.

Measured 2026-11-02 on one gateway (LiteLLM 1.99, `journalctl -u litellm`, 6 h): 82 requests ended in `chain_deadline` after 240-522 s, median 300 s,
against budgets of 240 and 300 s ("382 s of this request's 240 s spent after 7 attempt(s)"), and every one that overran ended on a stream cut by its
row's timeout (`MidStreamFallbackError`). chain_deadline capped each attempt's timeout at the budget's remainder, but that reaches httpx as a per-read
timeout, which a stream of reasoning chunks never runs out: a link opened with 60 s left held the request for its whole 120-240 s row timeout.
Plain assertions, no pytest, no litellm, no network, nothing under /etc/litellm: `python3 tests/stream-cut-at-chain-budget.py`.

  1. a link opened shortly before the budget ends is cut when the budget is spent, before its row's timeout, as a timeout before its first chunk
  2. the same link with budget left is not cut; one that has started answering is never cut
  3. the head of a lane with no clock of its own (never cut at its row's timeout, LINKS_ONLY) is cut once its request's budget is spent, and not
     when its request carries no clock
  4. the walk ends there: chain_deadline opens no further attempt, and its error says what the clock did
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
WORK = tempfile.mkdtemp(prefix="stream-chain-cut-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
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


HEAD, LINK = "nvidia_nim/vendor/thinking-head", "openrouter/vendor/thinking-link"

import yaml                                                                          # noqa: E402

CONFIG = os.environ["LITELLM_CONFIG"]
rows = [{"model_name": "review", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {"id": "d-review", "chain_budget": 300}},
        {"model_name": "review-fb1", "litellm_params": {"model": LINK, "timeout": 240}, "model_info": {"id": "d-link", "chain_budget": 300}},
        {"model_name": "code", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {"id": "d-code"}}]
with open(CONFIG, "w", encoding="utf-8") as fh:
    yaml.safe_dump({"model_list": rows}, fh)
live_timeout = importlib.import_module("live_timeout")
live_timeout.CONFIG, live_timeout._stamp, live_timeout._checked = CONFIG, None, 0.0


class _Timeout(Exception):
    def __init__(self, message="", model="", llm_provider="", **_kw):
        super().__init__(message)
        self.message = message


class _MidStream(Exception):
    def __init__(self, message="", model="", llm_provider="", original_exception=None, generated_content="", is_pre_first_chunk=False):
        super().__init__(message)
        self.message, self.original_exception, self.is_pre_first_chunk = message, original_exception, is_pre_first_chunk


_MidStream.__name__ = "MidStreamFallbackError"


def clock(left, budget=300.0, attempts=2):
    """chain_deadline's `fl_chain` record of a request with a `budget` that ends `left` seconds from now (negative: already spent)."""
    now = time.time()
    return {"id": "req-%d" % int(left * 1000), "start": now + left - budget, "deadline": now + left, "attempts": attempts, "patience": 240.0}


class _Wrapper(object):
    """A CustomStreamWrapper as far as stream_deadline reads one: the deployment, how long the stream has been open, what it streamed, the request's clock."""

    def __init__(self, model_id, age, chunks=(), chain=None):
        params = {"model_info": {"id": model_id}}
        if chain is not None:
            params["metadata"] = {"fl_chain": chain}
        self.logging_obj = types.SimpleNamespace(model_call_details={"litellm_params": params})
        self._stream_created_time = time.time() - age
        self.chunks = list(chunks)
        self.model, self.custom_llm_provider = "m", "p"

    async def __anext__(self):
        return "chunk"


class _Router(object):
    def get_deployment(self, model_id=None):
        for row in rows:
            if row["model_info"]["id"] == model_id:
                return types.SimpleNamespace(model_name=row["model_name"], litellm_params=types.SimpleNamespace(**row["litellm_params"]))
        return None


class _ChainRouter(object):
    """The Router methods chain_deadline wraps."""

    async def make_call(self, original_function, *args, **kwargs):
        return "answered"

    def _get_timeout(self, kwargs, data):
        return (data or {}).get("timeout")

    def _time_to_sleep_before_retry(self, e, *args, **kwargs):
        return 0

    async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
        return None

    @staticmethod
    def generate_model_id(model_group, litellm_params):
        return model_group


def stub_litellm():
    """`litellm` and the submodules the two callbacks import, as stubs."""
    stub = types.ModuleType("litellm")
    stub.Timeout = _Timeout
    stub.__path__ = []
    subs = {"litellm.exceptions": {"MidStreamFallbackError": _MidStream},
            "litellm.integrations": {}, "litellm.integrations.custom_logger": {"CustomLogger": object},
            "litellm.litellm_core_utils": {}, "litellm.litellm_core_utils.streaming_handler": {"CustomStreamWrapper": _Wrapper},
            "litellm.proxy": {}, "litellm.proxy.proxy_server": {"llm_router": _Router()},
            "litellm.router": {"Router": _ChainRouter}}
    for name, attrs in subs.items():
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub


stub_litellm()
stream_deadline = importlib.import_module("stream_deadline")


def cut(wrapper):
    """The MidStreamFallbackError `_bounded` raised for `wrapper`, or None when it let the chunk through."""
    try:
        asyncio.run(stream_deadline._bounded(wrapper))
        return None
    except _MidStream as error:
        return error


# ---- 1. a link opened late is cut when the budget is spent ---------------------------------------------------------------------------------------
print("1. the budget binds a link")
late = cut(_Wrapper("d-link", 61, chain=clock(-1.0)))
check("a `review` link (row timeout 240 s) opened with 60 s of a 300 s budget left, silent for 61 s, is cut as the budget is spent - not at 240 s",
      late is not None, repr(late))
check("...before its first chunk, as a timeout, and the message says it was the request's budget",
      late is not None and late.is_pre_first_chunk and isinstance(late.original_exception, _Timeout) and "budget" in str(late), repr(late))

# ---- 2. what is left alone -----------------------------------------------------------------------------------------------------------------------------
print("2. what is not cut")
check("the same link with 30 s of the budget left is not cut (its row's 240 s is not reached either)", cut(_Wrapper("d-link", 61, chain=clock(30.0))) is None)
talking = _Wrapper("d-link", 61, chain=clock(-5.0), chunks=[types.SimpleNamespace(choices=[types.SimpleNamespace(delta={"content": "the review"})])])
check("a stream that has started answering is never cut, budget or not", cut(talking) is None)
check("a link at its row's timeout is still cut with budget left (the row's own bound stands)", cut(_Wrapper("d-link", 241, chain=clock(30.0))) is not None)

# ---- 3. a head with no clock of its own ------------------------------------------------------------------------------------------------------------------
print("3. the head of a lane without a clock of its own")
head = cut(_Wrapper("d-code", 241, chain=clock(-1.0, budget=240.0, attempts=1)))
check("the head of `code` (no clock of its own, never cut at its 120 s row) thinking past its request's 240 s with no answer is cut", head is not None, repr(head))
check("...and not before the budget ends (LINKS_ONLY: its row's timeout does not cut it)", cut(_Wrapper("d-code", 200, chain=clock(40.0, budget=240.0, attempts=1))) is None)
check("...nor when the request carries no clock at all (a call that bypassed chain_deadline)", cut(_Wrapper("d-code", 500)) is None)

# ---- 4. the walk ends at the budget ---------------------------------------------------------------------------------------------------------------------------
print("4. the walk ends")
deadline = importlib.import_module("chain_deadline")
meta = {"deployment_model_name": "review-fb2", "deployment": "mistral/vendor/third", deadline.KEY: clock(-1.0)}
try:
    asyncio.run(deadline._make_call(_ChainRouter(), None, model="review", metadata=meta))
    stopped = None
except Exception as error:                                                       # noqa: BLE001 - the stop is what is asserted
    stopped = error
check("after the cut, chain_deadline opens no other link: the request ends with an error that says the budget was spent",
      stopped is not None and getattr(stopped, "_rig_chain_stop", False) and "spent" in str(stopped), repr(stopped))

for name in [n for n in sys.modules if n == "litellm" or n.startswith("litellm.")] + ["stream_deadline", "chain_deadline"]:
    sys.modules.pop(name, None)
print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
