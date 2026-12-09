# -*- coding: utf-8 -*-
"""When has a streamed answer stalled at its start? One pure rule, and the settings it reads.

`stream_deadline` counts the waits of every streamed call (`stream_first_chunk_s`, `stream_first_answer_s`, `stream_gap_max_s`, ...). This module
turns those waits into a verdict: *would a stall rule have cut this stream, and by which rule*. Nothing here touches a stream; `stream_deadline`
asks, and in the default mode (`log`) only records the answer on `spend_logs_metadata` (`stream_would_cut`, `stream_would_cut_s`) and in a counter.

Measured 2026-11-20 on one gateway (5,080 streamed calls in 4 days, 5,009 completed, 70 that ended with no answer at all):

  * The calls that never answered were NOT silent. They streamed reasoning chunks the whole time (median 684 chunks, longest gap 1-6 s) until
    the row timeout (140-150 s) or the request's budget (230-240 s) ended them: 191 minutes of rooms waiting in 4 days. A gap rule sees none of them.
  * A quiet class exists: a deployment that goes silent before its first chunk or between reasoning bursts and then answers. One such deployment
    had 85 of 846 completed calls with a wait over 45 s (p99 100 s, max 119 s); a 45 s silence cut would have killed them all and caught no failure.
    The deployments that stream steadily (first chunk under 2.5 s, longest gap under 25 s over 1,900 calls) are the opposite: a 45 s silence is a stall.
  * So the class is not a name (rule 1: no provider or model names in code) but what the stream itself has shown: once it has waited longer than
    `quiet_after_s` for one chunk it is `quiet` and gets the long silence limit. A stream with no chunk yet is `quiet` too: nothing says it is chatty.
  * First answer: of completed calls, 0.56% took over 150 s (28 of 5,009); 1.5% over 120 s; 6.1% over 60 s. 33 of the 70 unanswered calls ran past 150 s.

The rule (all numbers are settings, `hooks.env` or the environment; an empty value is unset):

    STREAM_STALL_MODE             off | log | apply   default log (`apply` cuts; it is OFF until someone turns it on)
    STREAM_STALL_FIRST_ANSWER_S   150   no answer chunk (content, tool call) by then, whatever the class
    STREAM_STALL_SILENCE_CHATTY_S 45    chatty stream, no chunk at all for this long, before the answer
    STREAM_STALL_SILENCE_QUIET_S  120   quiet stream (or none seen yet), no chunk for this long, before the answer
    STREAM_STALL_QUIET_AFTER_S    10    one wait for a chunk longer than this makes a stream quiet

Once the answer has started nothing is cut (the client has text it cannot un-receive). Standard library only, plus `env`.
"""
import os
import sys
import time

try:
    import env
except ImportError:
    sys.path.append(os.environ.get("FREE_LLM_LIB") or "/usr/local/lib/free-llm")
    import env

MODES = ("off", "log", "apply")
DEFAULTS = {"first_answer_s": 150.0, "silence_chatty_s": 45.0, "silence_quiet_s": 120.0, "quiet_after_s": 10.0}
_NAMES = {"first_answer_s": "STREAM_STALL_FIRST_ANSWER_S", "silence_chatty_s": "STREAM_STALL_SILENCE_CHATTY_S",
          "silence_quiet_s": "STREAM_STALL_SILENCE_QUIET_S", "quiet_after_s": "STREAM_STALL_QUIET_AFTER_S"}


def _number(name, default):
    try:
        value = float(env.setting(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


_CACHE = [0.0, None]
CACHE_S = 30.0                          # `env.setting` reads hooks.env on every call and this is asked per chunk: a change is seen within 30 s


def settings():
    """The rule's settings now (re-read at most every 30 s): `mode` and the four limits. A bad mode or number falls back to the default (`log`, the table above)."""
    now = time.time()
    if _CACHE[1] is None or now - _CACHE[0] > CACHE_S:
        _CACHE[0], _CACHE[1] = now, _read()
    return dict(_CACHE[1])


def _read():
    mode = str(env.setting("STREAM_STALL_MODE", "log")).strip().lower()
    cfg = {"mode": mode if mode in MODES else "log"}
    for key, name in _NAMES.items():
        cfg[key] = _number(name, DEFAULTS[key])
    return cfg


def is_quiet(chunks, longest_wait, cfg):
    """A stream is quiet once one wait for a chunk exceeded `quiet_after_s`; with no chunk yet it counts as quiet."""
    return chunks <= 0 or longest_wait > cfg["quiet_after_s"]


def decide(elapsed, silence, answered, quiet, cfg):
    """None, or `(rule, fire_s)`: the rule that has tripped and the second of the stream (since it opened) it tripped at.

    `elapsed` seconds since the stream opened, `silence` seconds since its last chunk (0 when a chunk has just arrived), `answered` whether an
    answer chunk (content or tool call) came, `quiet` the class (`is_quiet`). An answered stream is never cut.
    """
    if answered:
        return None
    if elapsed > cfg["first_answer_s"]:
        return ("first_answer", cfg["first_answer_s"])
    limit = cfg["silence_quiet_s"] if quiet else cfg["silence_chatty_s"]
    if silence > limit:
        return ("silence_quiet" if quiet else "silence_chatty", max(elapsed - silence, 0.0) + limit)
    return None
