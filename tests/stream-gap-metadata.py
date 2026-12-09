# -*- coding: utf-8 -*-
"""Streamed completions record their chunk gaps on the spend-log metadata, and nothing else changes.

Why: a stall rule needs the longest gap between two chunks to tell a long generation from a stalled stream (docs/policy.md: measured 2026-09, 22 of 24
calls over 60 s had a normal first token and then ran under 15 tokens a second). Plain assertions, no litellm, no network: `python3 tests/stream-gap-metadata.py`.

  1. first chunk, first answer chunk (reasoning is not an answer), longest gap, gaps over 30 s and 60 s, chunk count and `stream_answered` are stamped
  2. a stream that ends with no answer says so; a counting error never reaches the request; the stream still ends with StopAsyncIteration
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
WORK = tempfile.mkdtemp(prefix="stream-gap-")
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


class _Wrapper(object):
    script = []                                                   # (seconds to wait, delta) per chunk; exhausted -> StopAsyncIteration

    def __init__(self, script, meta):
        self.script = list(script)
        self.logging_obj = types.SimpleNamespace(model_call_details={"litellm_params": {"metadata": meta}})
        self._stream_created_time = time.time()
        self.chunks, self.model, self.custom_llm_provider = [], "m", "p"
        self.clock = 0.0

    async def __anext__(self):
        if not self.script:
            raise StopAsyncIteration
        wait, delta = self.script.pop(0)
        self.clock += wait
        return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])


def stub_litellm():
    stub = types.ModuleType("litellm")
    stub.__path__ = []
    stub.Timeout = Exception
    subs = {"litellm.exceptions": {"MidStreamFallbackError": Exception}, "litellm.integrations": {},
            "litellm.integrations.custom_logger": {"CustomLogger": object}, "litellm.litellm_core_utils": {},
            "litellm.litellm_core_utils.streaming_handler": {"CustomStreamWrapper": _Wrapper}}
    for name, attrs in subs.items():
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub


stub_litellm()
sd = importlib.import_module("stream_deadline")

# a fake clock: time.time() advances by the scripted wait, so no test sleeps
now = [1000.0]
sd.time = types.SimpleNamespace(time=lambda: now[0])
_orig_original = sd._original


async def run(script, meta):
    w = _Wrapper([], meta)
    w._stream_created_time = now[0]
    steps = list(script)

    async def fake(self):
        if not steps:
            raise StopAsyncIteration
        wait, delta = steps.pop(0)
        now[0] += wait
        return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])
    sd._original = fake
    out = 0
    while True:
        try:
            await sd._bounded(w)
            out += 1
        except StopAsyncIteration:
            return out


print("1. counters")
meta = {}
n = asyncio.run(run([(2.0, {"reasoning_content": "t"}), (40.0, {"reasoning_content": "t"}), (65.0, {"reasoning_content": "t"}),
                     (5.0, {"content": "hi"}), (1.0, {"content": "!"})], meta))
tag = meta.get("spend_logs_metadata") or {}
check("every chunk is passed through (5)", n == 5, n)
check("first chunk at 2 s", tag.get("stream_first_chunk_s") == 2.0, tag)
check("first answer at 2+40+65+5 = 112 s (reasoning is not an answer)", tag.get("stream_first_answer_s") == 112.0, tag)
check("max gap 65 s, one gap over 60 s, two over 30 s", tag.get("stream_gap_max_s") == 65.0 and tag.get("stream_gaps_60") == 1 and tag.get("stream_gaps_30") == 2, tag)
check("5 chunks, answered", tag.get("stream_chunks") == 5 and tag.get("stream_answered") is True, tag)

print("2. no answer, and errors stay out of the request")
meta2 = {}
asyncio.run(run([(1.0, {"reasoning_content": "t"}), (1.0, {"reasoning_content": "t"})], meta2))
tag2 = meta2.get("spend_logs_metadata") or {}
check("reasoning only: stream_answered False, no stream_first_answer_s", tag2.get("stream_answered") is False and "stream_first_answer_s" not in tag2, tag2)
w = _Wrapper([], None)
w.logging_obj = None                                                 # stamping fails: the chunk still goes through
sd._original = None


async def one():
    async def fake(self):
        return "chunk"
    sd._original = fake
    return await sd._bounded(w)


check("a stamping error does not reach the request", asyncio.run(one()) == "chunk")

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
