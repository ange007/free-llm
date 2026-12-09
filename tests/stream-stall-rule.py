# -*- coding: utf-8 -*-
"""The stall rule for a stream that never starts its answer: decided by a pure function, recorded in log mode, cutting only when told to.

Measured 2026-11-20 on one gateway (5,080 streamed calls in 4 days): the 70 calls that never answered streamed reasoning chunks until the row
timeout or the request budget (191 minutes of waiting; longest gap 1-6 s), while a deployment that goes quiet for 45-119 s before answering had 85 of
846 completed calls over 45 s. A rule from gaps alone kills the good quiet ones and misses the bad chatty ones, so the class is what the stream
showed, not a name. Plain assertions, no litellm, no network, nothing under /etc/litellm: `python3 tests/stream-stall-rule.py`.

  1. `decide`: first answer limit, silence limit per class, an answered stream is never cut, the second it tripped at
  2. `settings`: defaults, overrides, an empty value is unset, a bad mode or number falls back
  3. the log-only path (`stream_deadline`): the verdict is stamped once on `spend_logs_metadata` and counted, every chunk still goes through, a quiet
     stream that answers late is not flagged, an answered stream is never flagged, `off` records nothing
  4. `apply` (off by default): cuts a governed stream with the fallback exception, never an answer chunk, never a stream without a fallback
"""
import asyncio
import importlib
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="stream-stall-")
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
HOOKS = os.path.join(WORK, "hooks.env")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
for name in ("STREAM_STALL_MODE", "STREAM_STALL_FIRST_ANSWER_S", "STREAM_STALL_SILENCE_CHATTY_S", "STREAM_STALL_SILENCE_QUIET_S", "STREAM_STALL_QUIET_AFTER_S"):
    os.environ.pop(name, None)
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


class _Cut(Exception):
    def __init__(self, message="", **kw):
        super().__init__(message)
        self.kw = kw


class _Wrapper(object):
    async def __anext__(self):
        raise StopAsyncIteration


def stub_litellm():
    stub = types.ModuleType("litellm")
    stub.__path__ = []
    stub.Timeout = _Cut
    subs = {"litellm.exceptions": {"MidStreamFallbackError": _Cut}, "litellm.integrations": {},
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
sys.modules["hookstate"] = types.SimpleNamespace(patch=lambda *a, **k: None, loaded=lambda *a, **k: None)   # never the host's /run/litellm
stall = importlib.import_module("stream_stall")
stall.CACHE_S = 0.0                                                   # read the settings on every call: the test changes them

# ---- 1. the decision --------------------------------------------------------------------------------------------------------------------------
print("1. decide")
cfg = stall.settings()
check("defaults: log mode, first answer 150 s, silence 45 s chatty / 120 s quiet, quiet after 10 s",
      cfg == {"mode": "log", "first_answer_s": 150.0, "silence_chatty_s": 45.0, "silence_quiet_s": 120.0, "quiet_after_s": 10.0}, cfg)
check("a chatty stream silent for 46 s trips `silence_chatty` at the second the 45 s ran out (elapsed 60 - silence 46 + 45 = 59)",
      stall.decide(60, 46, False, False, cfg) == ("silence_chatty", 59.0), stall.decide(60, 46, False, False, cfg))
check("a chatty stream silent for 44 s does not trip", stall.decide(60, 44, False, False, cfg) is None)
check("a quiet stream silent for 100 s does not trip (the measured quiet class waits up to 119 s and answers)", stall.decide(130, 100, False, True, cfg) is None)
check("a quiet stream silent for 121 s trips `silence_quiet`", stall.decide(130, 121, False, True, cfg) == ("silence_quiet", 129.0))
check("151 s with no answer trips `first_answer` for either class, at 150 s",
      stall.decide(151, 0, False, False, cfg) == ("first_answer", 150.0) and stall.decide(151, 1, False, True, cfg) == ("first_answer", 150.0))
check("150 s exactly with chunks flowing does not trip", stall.decide(150, 0, False, False, cfg) is None)
check("an answered stream is never cut, however long it waited", stall.decide(400, 300, True, True, cfg) is None and stall.decide(400, 300, True, False, cfg) is None)
check("no chunk yet counts as quiet; one wait over `quiet_after_s` makes a stream quiet, a 10 s wait does not",
      stall.is_quiet(0, 0.0, cfg) and stall.is_quiet(5, 10.5, cfg) and not stall.is_quiet(5, 10.0, cfg))

# ---- 2. the settings --------------------------------------------------------------------------------------------------------------------------
print("2. settings")
os.environ.update({"STREAM_STALL_MODE": "Apply", "STREAM_STALL_FIRST_ANSWER_S": "90", "STREAM_STALL_SILENCE_CHATTY_S": "30"})
c = stall.settings()
check("environment overrides, mode case-insensitive", c["mode"] == "apply" and c["first_answer_s"] == 90.0 and c["silence_chatty_s"] == 30.0 and c["silence_quiet_s"] == 120.0, c)
os.environ.update({"STREAM_STALL_MODE": "", "STREAM_STALL_FIRST_ANSWER_S": "", "STREAM_STALL_SILENCE_CHATTY_S": "soon", "STREAM_STALL_SILENCE_QUIET_S": "-5"})
c = stall.settings()
check("an empty value is unset (mode `log`, 150 s); a word or a non-positive number falls back to the default",
      c["mode"] == "log" and c["first_answer_s"] == 150.0 and c["silence_chatty_s"] == 45.0 and c["silence_quiet_s"] == 120.0, c)
os.environ["STREAM_STALL_MODE"] = "cut-everything"
check("an unknown mode is `log`, never `apply`", stall.settings()["mode"] == "log")
with open(HOOKS, "w", encoding="utf-8") as fh:
    fh.write("STREAM_STALL_SILENCE_QUIET_S=200\n")
for name in ("STREAM_STALL_MODE", "STREAM_STALL_SILENCE_QUIET_S", "STREAM_STALL_SILENCE_CHATTY_S"):
    os.environ.pop(name, None)
check("a setting in hooks.env is read (silence quiet 200 s)", stall.settings()["silence_quiet_s"] == 200.0, stall.settings())
os.remove(HOOKS)
import shutil                                                          # noqa: E402
for name in ("STREAM_STALL_FIRST_ANSWER_S", "STREAM_STALL_SILENCE_CHATTY_S", "STREAM_STALL_SILENCE_QUIET_S"):
    os.environ.pop(name, None)

# ---- 3. the log-only path ---------------------------------------------------------------------------------------------------------------------
print("3. log-only path")
sd = importlib.import_module("stream_deadline")
now = [1000.0]
sd.time = types.SimpleNamespace(time=lambda: now[0])                   # a fake clock: no test sleeps


async def run(script, meta, governed=False):
    w = _Wrapper()
    w.logging_obj = types.SimpleNamespace(model_call_details={"litellm_params": {"metadata": meta}})
    w._stream_created_time = now[0]
    w.chunks, w.model, w.custom_llm_provider = [], "m", "p"
    steps = list(script)

    async def fake(self):
        if not steps:
            raise StopAsyncIteration
        wait, delta = steps.pop(0)
        now[0] += wait
        return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])
    sd._original = fake
    sd._governed_wrapper = lambda wrapper: governed
    delivered, error = 0, None
    while True:
        try:
            await sd._bounded(w)
            delivered += 1
        except StopAsyncIteration:
            return delivered, None
        except _Cut as exc:
            return delivered, exc


T = {"reasoning_content": "t"}
A = {"content": "hi"}

sd.WOULD_CUT.clear()
meta = {}
n, err = asyncio.run(run([(1.0, T), (2.0, T), (50.0, T), (3.0, A)], meta))
tag = meta.get("spend_logs_metadata") or {}
check("a chatty stream silent for 50 s before its answer: stamped `silence_chatty` at 3 + 45 = 48 s, mode `log`",
      tag.get("stream_would_cut") == "silence_chatty" and tag.get("stream_would_cut_s") == 48.0 and tag.get("stream_stall_mode") == "log", tag)
check("log mode cuts nothing: all 4 chunks delivered, no error, the answer still stamped", n == 4 and err is None and tag.get("stream_answered") is True, (n, err))
check("the counter counts the stream once", sd.WOULD_CUT == {"silence_chatty": 1}, sd.WOULD_CUT)

meta = {}
n, err = asyncio.run(run([(30.0, T), (100.0, T), (5.0, A)], meta))
tag = meta.get("spend_logs_metadata") or {}
check("a quiet stream (30 s to its first chunk) that waits 100 s and answers is not flagged: it is the good call a silence cut would kill",
      "stream_would_cut" not in tag and n == 3 and tag.get("stream_answered") is True, tag)

meta = {}
n, err = asyncio.run(run([(5.0, T)] * 31 + [(5.0, A)], meta))                # chunks every 5 s: chatty; no answer until 160 s
tag = meta.get("spend_logs_metadata") or {}
check("a chatty stream with no answer by 150 s (reasoning loop): `first_answer` at 150 s, when the next chunk shows it (log: still delivered)",
      tag.get("stream_would_cut") == "first_answer" and tag.get("stream_would_cut_s") == 150.0 and n == 32, tag)
check("counted: first_answer 1, silence_chatty 1", sd.WOULD_CUT == {"silence_chatty": 1, "first_answer": 1}, sd.WOULD_CUT)

meta = {}
asyncio.run(run([(1.0, A), (200.0, A)], meta))
check("an answered stream with a 200 s gap after the answer is never flagged", "stream_would_cut" not in (meta.get("spend_logs_metadata") or {}))

meta = {}
n, err = asyncio.run(run([(1.0, T), (60.0, T)], meta))                       # the stream ends with no answer after the stall
check("a stream that ends with no answer after a silence is flagged too (the failed attempt's row says so)",
      (meta.get("spend_logs_metadata") or {}).get("stream_would_cut") == "silence_chatty", meta)

os.environ["STREAM_STALL_MODE"] = "off"
meta = {}
asyncio.run(run([(1.0, T), (90.0, T), (3.0, A)], meta))
check("`off` records nothing and counts nothing", "stream_would_cut" not in (meta.get("spend_logs_metadata") or {}) and sd.WOULD_CUT["silence_chatty"] == 2,
      (meta, sd.WOULD_CUT))

# ---- 4. apply ----------------------------------------------------------------------------------------------------------------------------------
print("4. apply (off by default)")
os.environ["STREAM_STALL_MODE"] = "apply"
meta = {}
n, err = asyncio.run(run([(1.0, T), (60.0, T), (3.0, A)], meta, governed=True))
check("apply, a governed stream silent for 60 s before its answer: cut with the fallback exception (pre-first-chunk), the second chunk not delivered",
      isinstance(err, _Cut) and err.kw.get("is_pre_first_chunk") is True and n == 1, (n, err))
check("the stamp says `apply`", (meta.get("spend_logs_metadata") or {}).get("stream_stall_mode") == "apply", meta)
meta = {}
n, err = asyncio.run(run([(1.0, T), (60.0, A)], meta, governed=True))
check("apply never cuts the chunk that carries the answer", err is None and n == 2, (n, err))
meta = {}
n, err = asyncio.run(run([(1.0, T), (60.0, T), (3.0, A)], meta, governed=False))
check("apply on a stream with no fallback behind it (not a link, not a lane head with a clock) records the verdict and cuts nothing",
      err is None and n == 3 and (meta.get("spend_logs_metadata") or {}).get("stream_would_cut") == "silence_chatty", (n, err, meta))
meta = {}
n, err = asyncio.run(run([(5.0, T)] * 32, meta, governed=True))
check("apply: a reasoning loop with chunks every 5 s is cut at the first chunk after 150 s", isinstance(err, _Cut) and 30 <= n <= 31, (n, err))
os.environ.pop("STREAM_STALL_MODE")

shutil.rmtree(WORK, ignore_errors=True)
print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
