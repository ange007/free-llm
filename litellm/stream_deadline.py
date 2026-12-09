# -*- coding: utf-8 -*-
"""A deployment's `timeout` bounds how long a streamed call may go without an answer.

Measured on the live gateway (litellm 1.99.0), 2026-09-23:

  * `code-fb2` (`nvidia_nim/z-ai/glm-5.3`, `timeout: 120`) served pilot room `9d187aa5` in 469 s and 316 s,
    first token at 2.5 s and 14.5 s. Over two days 29 of 98 successful glm-5.3 calls took longer than 120 s.
  * Why `timeout` does not bind: LiteLLM hands it to httpx as a *per-read* timeout, and there is no wall
    clock anywhere on the call (`grep wait_for router.py main.py llms/openai/openai.py` is empty). A
    streamed glm-5.3 call sends `reasoning_content` chunks the whole time it thinks - measured straight
    against NIM, one streamed call: headers at 0.3 s, 915 reads, the longest gap between two reads 1.1 s,
    80 s in all for 3,000 reasoning tokens. A read never waits 120 s, so the timeout never fires, and the
    room waits for as long as the model thinks.
  * LiteLLM's own `LITELLM_MAX_STREAMING_DURATION_SECONDS` is one number for every deployment, raises a
    408 that `_handle_stream_fallback_error` re-raises to the client without a fallback, and cuts an answer
    that is already streaming. None of that is what a chain needs.

So this module adds the wall clock, per deployment, and only where a chain can still use it: on a chain
link (a group named `<lane>-fbN` - why not a head, and the one head it does bind, is under LINKS_ONLY below), when a stream has been open
longer than its deployment's own `timeout` and has produced no answer yet - no
`content`, no `tool_calls` - it ends with `MidStreamFallbackError(is_pre_first_chunk=True)`, which
`Router._acompletion_streaming_iterator` answers by walking the group's fallbacks, the same way it answers
a provider failing before its first chunk. Once the answer has started it is never cut: the client has
text it cannot un-receive, and the router would re-raise instead of falling back anyway.

The request's own clock binds every stream as well, head or link (`chain_deadline`'s `fl_chain` record on the call's metadata): a stream that has
produced no answer by the moment the request's budget ends is cut the same way, whatever its row's timeout. Measured 2026-11-02 on one gateway: 82
requests in 6 h ended in `chain_deadline` after 240-522 s (median 300 s) against budgets of 240 and 300 s - "382 s of this request's 240 s spent after 7
attempt(s)" - and every one that overran its budget ended on a stream cut by its row's timeout here. chain_deadline caps an attempt's httpx timeout at what the budget has left, but
that is a per-read timeout, and a stream that sends reasoning chunks never waits a whole read: a link opened with 60 s left ran its full 120-240 s row
timeout. Cut at the budget, the walk ends there (chain_deadline opens no attempt with less than its minimum left). An attempt the budget had already
shortened is `fl_capped` on its row, so its cut is charged to nobody; a head that held the whole budget with no answer is a timeout of its own.

What it does not do: a non-streamed call is still bounded by httpx alone (per read, which for a
non-streamed body is effectively the whole wait, and chain_deadline caps it at the budget's remainder); and the router does not count this ending as a
deployment failure, so it does not drive a cooldown - every such call pays the deployment's `timeout` once.
It never refuses a request and never touches one whose deployment declares no `timeout` and whose request carries no clock.

Measurement (no cut): every streamed call, head or link, counts its own chunk waits (`_gap_observe`) and stamps the totals on
`spend_logs_metadata`: `stream_first_chunk_s`, `stream_first_answer_s` (first content/tool_calls chunk; absent when none came), `stream_gap_max_s` (longest
wait between two chunks, first chunk excluded), `stream_gaps_30` / `stream_gaps_60` (waits over 30 s / 60 s), `stream_chunks`, `stream_answered`. A wait is
the time spent inside `__anext__`, so a slow client is not counted. The input a later stall rule needs (docs/policy.md).
"""
import os
import re
import sys
import time

import litellm
from litellm.exceptions import MidStreamFallbackError
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import live_timeout
except Exception:                                                 # noqa: BLE001 - the rows' own timeouts stand
    live_timeout = None
    try:
        import hookstate
        hookstate.patch("stream_deadline", "live_timeout import", "FAILED", "the rows own timeouts stand")
    except Exception:                                             # noqa: BLE001 - recording never stops a hook
        pass

try:
    import identity                                               # the label LiteLLM carries on a stream (`carried_provider`), named in one place
except ImportError:
    sys.path.append(os.environ.get("FREE_LLM_LIB") or "/usr/local/lib/free-llm")
    try:
        import identity
    except ImportError:
        identity = None

try:
    import stream_stall                                           # the stall rule (pure): log-only unless STREAM_STALL_MODE=apply
except Exception:                                                 # noqa: BLE001 - no rule, the measurement and the row timeouts stand
    stream_stall = None
    try:
        import hookstate
        hookstate.patch("stream_deadline", "stream_stall import", "FAILED", "no stall rule; the measurement and the row timeouts stand")
    except Exception:                                             # noqa: BLE001 - recording never stops a hook
        pass

_original = CustomStreamWrapper.__anext__
WOULD_CUT = {}                                                    # rule -> streams it would have cut (or cut), since this process started

# LINKS_ONLY. The deadline binds on a chain link (`code-fb2`), not on a lane head or a by-name group.
# Measured the first 16 minutes it bound everywhere (2026-09-23 20:46:55 UTC, 44,996-token
# step on `code`): the head nemotron-3-super was cut at 120 s, its own standby twin on OpenRouter at 120 s,
# and `code-fb2` answered at 261 s - where the head had answered the two steps before it in 85 s and 117 s.
# A head is the lane's best model and the step's likeliest answer; cutting it throws the thinking away and
# restarts from zero on a worse one. A link is where the call already arrived by failing, and a link that
# thinks past its row's timeout is what held a pilot room for 469 s.
# The one head it binds on: the head of a lane with a clock of its own (its rows carry `model_info.chain_budget`,
# `live_timeout.lane_budget`). There the head's timeout is the planner's own cut, chosen so the next link still answers
# inside the caller's patience (`lane_roles.head_timeout`: 25 s of a 60 s client, 150 s of a room's 300 s on a lane
# that waits for its answer); a head that is still thinking at that cut is past the point where its answer can reach
# the caller. Measured 2026-10-26: such a head gave its first token at p50 197 s, and every call slower than its 300 s
# row fell to the next link at the moment the room hung up.
LINK = re.compile(r"-fb\d+$")


def _governed(group):
    """True for a group whose stream this module bounds: a chain link, or the head of a lane with a clock of its own."""
    group = str(group or "")
    if LINK.search(group):
        return True
    return bool(live_timeout is not None and live_timeout.lane_budget(group))


def _say(text):
    try:
        sys.stderr.write("stream_deadline: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _router():
    try:
        from litellm.proxy.proxy_server import llm_router
        return llm_router
    except Exception:                                             # noqa: BLE001
        return None


def _deadline_of(wrapper):
    """The deployment's own `timeout` in seconds, 0 when it declares none or cannot be found."""
    cached = getattr(wrapper, "_rig_deadline", None)
    if cached is not None:
        return cached
    seconds = 0.0
    try:
        params = wrapper.logging_obj.model_call_details.get("litellm_params") or {}
        info = params.get("model_info") or {}
        model_id = info.get("id") if isinstance(info, dict) else None
        router = _router()
        deployment = router.get_deployment(model_id=model_id) if (router is not None and model_id) else None
        # A chain link (`<lane>-fbN`) or the head of a lane with a clock of its own: see LINKS_ONLY.
        if deployment is not None and _governed(getattr(deployment, "model_name", "")):
            value = getattr(deployment.litellm_params, "timeout", None)
            if live_timeout is not None:         # the row as config.yaml has it now (model-plan --adapt)
                value = live_timeout.row_timeout(getattr(deployment, "model_name", ""),
                                                 getattr(deployment.litellm_params, "model", "")) or value
            if isinstance(value, (int, float)) and value > 0:
                seconds = float(value)
                if live_timeout is not None:     # a deadline the hang rule lowered under the row's base is named when it fires
                    wrapper._rig_hang_cut = live_timeout.hang_cut_line(
                        getattr(deployment, "model_name", ""), getattr(deployment.litellm_params, "model", ""), seconds)
    except Exception:                                             # noqa: BLE001 - unknown means "no deadline"
        seconds = 0.0
    wrapper._rig_deadline = seconds
    return seconds


def _answering(wrapper):
    """True once any chunk carried answer text or a tool call (reasoning alone is not an answer)."""
    for chunk in getattr(wrapper, "chunks", None) or []:
        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue
        delta = getattr(choices[0], "delta", None)
        if delta is None:
            continue
        if delta.get("content") or delta.get("tool_calls") or delta.get("function_call"):
            return True
    return False


def _chain_end_of(wrapper):
    """The epoch second this request's chain budget ends (`chain_deadline.chain_deadline_of` over the call's metadata), or None: no clock, no bound."""
    cached = getattr(wrapper, "_rig_chain_end", False)
    if cached is not False:
        return cached
    end = None
    try:
        import chain_deadline                                    # the module lane_wait imports too; its router wraps are applied once
        params = wrapper.logging_obj.model_call_details.get("litellm_params") or {}
        end = chain_deadline.chain_deadline_of(params)
    except Exception:                                             # noqa: BLE001 - unknown means "no clock"
        end = None
    wrapper._rig_chain_end = end
    return end


def _carried(stream):
    """The label LiteLLM put on the stream, to hand back on the exception it expects (`identity.carried_provider`); '' where identity is not beside this file."""
    return identity.carried_provider(stream) if identity is not None else ""


GAP_KEYS = ("stream_first_chunk_s", "stream_first_answer_s", "stream_gap_max_s", "stream_gaps_30", "stream_gaps_60", "stream_chunks", "stream_answered",
            "stream_would_cut", "stream_would_cut_s", "stream_stall_mode")


def _has_answer(chunk):
    """True when this chunk carries answer text or a tool call (a reasoning-only chunk is not an answer)."""
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return False
    delta = getattr(choices[0], "delta", None)
    if delta is None:
        return False
    return bool(delta.get("content") or delta.get("tool_calls") or delta.get("function_call"))


def _gap_stamp(wrapper, state):
    """Write the counters to `spend_logs_metadata` of the call (the row of the attempt that ends the request keeps them). Measurement only."""
    params = wrapper.logging_obj.model_call_details.get("litellm_params") or {}
    meta = params.get("metadata")
    if not isinstance(meta, dict):
        return
    tag = meta.get("spend_logs_metadata")
    if not isinstance(tag, dict):
        tag = meta["spend_logs_metadata"] = {}
    tag.update(state)


def _gap_observe(wrapper, chunk, waited, ended=False):
    """Count one wait for the next chunk (`waited` seconds spent inside `__anext__`, so a slow client does not count). O(1) memory: a handful of numbers
    per stream, kept on the wrapper. The first chunk is the time to first chunk, not a gap. Never raises."""
    try:
        st = getattr(wrapper, "_rig_gaps", None)
        if st is None:
            created = getattr(wrapper, "_stream_created_time", None)
            first = (time.time() - created) if isinstance(created, (int, float)) else waited
            st = wrapper._rig_gaps = {"stream_first_chunk_s": None, "stream_first_answer_s": None, "stream_gap_max_s": 0.0,
                                      "stream_gaps_30": 0, "stream_gaps_60": 0, "stream_chunks": 0, "stream_answered": False,
                                      "stream_would_cut": None, "stream_would_cut_s": None, "stream_stall_mode": None}
            st["_t0"] = time.time() - max(first, 0.0)
        if not ended:
            st["stream_chunks"] += 1
            st["_longest"] = max(st.get("_longest", 0.0), waited)
            if st["stream_chunks"] == 1:
                st["stream_first_chunk_s"] = round(max(time.time() - st["_t0"], 0.0), 3)
            else:
                if waited > st["stream_gap_max_s"]:
                    st["stream_gap_max_s"] = round(waited, 3)
                if waited > 30:
                    st["stream_gaps_30"] += 1
                if waited > 60:
                    st["stream_gaps_60"] += 1
            if not st["stream_answered"] and _has_answer(chunk):
                st["stream_answered"] = True
                st["stream_first_answer_s"] = round(max(time.time() - st["_t0"], 0.0), 3)
        _gap_stamp(wrapper, {k: v for k, v in st.items() if k in GAP_KEYS and v is not None})
    except Exception:                                             # noqa: BLE001 - a metric never breaks a request
        pass


def _stall_verdict(wrapper, silence):
    """The stall rule's verdict on this stream right now (`stream_stall.decide`), recorded once per stream: `stream_would_cut` (the rule) and
    `stream_would_cut_s` (the second of the stream it tripped at) on the call's metadata, one line in the journal, one count in `WOULD_CUT`.
    Returns `(rule, cfg)` when the rule trips and the mode is `apply`, else None. Never raises: a rule that cannot be read decides nothing."""
    try:
        if stream_stall is None:
            return None
        cfg = stream_stall.settings()
        if cfg["mode"] == "off":
            return None
        st = getattr(wrapper, "_rig_gaps", None)
        if st is None:
            st = {}
        now = time.time()
        created = getattr(wrapper, "_stream_created_time", None)
        t0 = st.get("_t0") or (created if isinstance(created, (int, float)) else now)
        chunks = st.get("stream_chunks") or 0
        quiet = stream_stall.is_quiet(chunks, st.get("_longest", 0.0), cfg)
        verdict = stream_stall.decide(now - t0, silence, bool(st.get("stream_answered")), quiet, cfg)
        if verdict is None:
            return None
        rule, fire_s = verdict
        if not getattr(wrapper, "_rig_would_cut", False):
            wrapper._rig_would_cut = True
            tag = {"stream_would_cut": rule, "stream_would_cut_s": round(fire_s, 1), "stream_stall_mode": cfg["mode"]}
            st.update(tag)                                        # the stamp of the next chunk keeps it
            _gap_stamp(wrapper, tag)
            WOULD_CUT[rule] = WOULD_CUT.get(rule, 0) + 1
            _say("%s: stall rule %s tripped at %.0f s (chunks so far %d, mode %s; this process %s)"
                 % (getattr(wrapper, "model", "") or "", rule, fire_s, chunks, cfg["mode"], WOULD_CUT))
            try:
                import hookstate
                hookstate.patch("stream_deadline", "stall rule would-cut", "applied", "mode %s: %s" % (cfg["mode"], WOULD_CUT))
            except Exception:                                     # noqa: BLE001 - recording never stops a hook
                pass
        return (rule, cfg) if cfg["mode"] == "apply" else None
    except Exception:                                             # noqa: BLE001 - a verdict never breaks a request
        return None


def _stall_cut(wrapper, rule, cfg):
    """The cut: the same exception a provider failing before its first chunk raises, which the router answers with the group's fallbacks."""
    message = ("stalled at the start of the answer (%s, limits %s); moving to the fallbacks (stream_deadline, stall rule in apply mode)"
               % (rule, {k: v for k, v in cfg.items() if k != "mode"}))
    _say("%s: %s" % (getattr(wrapper, "model", "") or "", message))
    return MidStreamFallbackError(
        message=message, model=getattr(wrapper, "model", "") or "", llm_provider=_carried(wrapper),
        original_exception=litellm.Timeout(message=message, model=getattr(wrapper, "model", "") or "", llm_provider=_carried(wrapper)),
        generated_content="", is_pre_first_chunk=True)


def _governed_wrapper(wrapper):
    """True when a fallback can take over this stream: its group is a chain link or a lane head with a clock of its own (`_governed`)."""
    cached = getattr(wrapper, "_rig_governed", None)
    if cached is not None:
        return cached
    governed = False
    try:
        params = wrapper.logging_obj.model_call_details.get("litellm_params") or {}
        info = params.get("model_info") or {}
        router = _router()
        deployment = router.get_deployment(model_id=info.get("id")) if (router is not None and info.get("id")) else None
        governed = bool(deployment is not None and _governed(getattr(deployment, "model_name", "")))
    except Exception:                                             # noqa: BLE001 - unknown means "no fallback to give it to"
        governed = False
    wrapper._rig_governed = governed
    return governed


async def _bounded(self):
    began = time.time()
    try:
        chunk = await _bounded_cut(self)
    except StopAsyncIteration:
        waited = time.time() - began
        _stall_verdict(self, waited)                              # a stream that ended with no answer after a stall: the record says so
        _gap_observe(self, None, waited, ended=True)
        raise
    waited = time.time() - began
    # The stall rule judges the state BEFORE this chunk counts: a chunk that ends a long silence, or arrives past the first-answer limit while the
    # stream has still no answer, is the proof of the stall. An answer chunk is never cut (the client would keep text the router cannot take back).
    verdict = _stall_verdict(self, waited)
    if verdict is not None and not _has_answer(chunk) and _governed_wrapper(self):
        _gap_observe(self, chunk, waited)
        raise _stall_cut(self, *verdict)
    _gap_observe(self, chunk, waited)
    return chunk


async def _bounded_cut(self):
    if not getattr(self, "_rig_answering", False):
        deadline = _deadline_of(self)
        chain_end = _chain_end_of(self)
        now = time.time()
        elapsed = now - getattr(self, "_stream_created_time", now)
        verdict = _stall_verdict(self, 0.0)
        if verdict is not None and _governed_wrapper(self):
            raise _stall_cut(self, *verdict)
        over_row = deadline > 0 and elapsed > deadline
        over_chain = chain_end is not None and now > chain_end
        if over_row or over_chain:
            if _answering(self):
                self._rig_answering = True
            else:
                if over_row:
                    message = ("no answer after %.0f s against this deployment's timeout of %.0f s "
                               "(stream_deadline); moving to the fallbacks" % (elapsed, deadline))
                else:
                    message = ("no answer after %.0f s and the request's budget is spent (stream_deadline); "
                               "the walk ends at chain_deadline" % elapsed)
                _say("%s: %s" % (self.model, message))
                if over_row and getattr(self, "_rig_hang_cut", None):
                    _say(self._rig_hang_cut)
                raise MidStreamFallbackError(
                    message=message, model=self.model or "", llm_provider=_carried(self),
                    original_exception=litellm.Timeout(message=message, model=self.model or "", llm_provider=_carried(self)),
                    generated_content="", is_pre_first_chunk=True)
    return await _original(self)


_bounded._rig_stream_deadline = True
_bounded_cut._rig_stream_deadline = True
if not getattr(_original, "_rig_stream_deadline", False):
    CustomStreamWrapper.__anext__ = _bounded
try:
    import hookstate
    hookstate.patch("stream_deadline", "stream first-chunk deadline", "applied")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass


class StreamDeadline(CustomLogger):
    """Registered only so the proxy imports this module; the work is the wrapper above."""


handler = StreamDeadline()
try:
    import hookstate
    hookstate.loaded("stream_deadline")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
