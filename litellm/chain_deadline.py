# -*- coding: utf-8 -*-
"""One request's walk through its fallbacks has a wall clock.

Measured on the live gateway (litellm 1.99.0):

  * One streamed hard-reasoning request to `code-fb3`, 2026-09-23 23:36:40-23:53:00 EEST, took 980 s and
    ended with no answer: five links, each bounded on its own (stream_deadline.py cuts a link that has not
    answered by its row's `timeout`), and nothing bounding the sum.
  * Nothing in LiteLLM 1.99 bounds it either. `router_settings.timeout` and a row's `timeout` reach httpx as a
    per-read timeout of one attempt; `max_fallbacks` counts links, not seconds; `num_retries: 2` and the
    `retry_policy` multiply every link. `grep wait_for router.py router_utils/fallback_event_handlers.py`
    is empty.

Whose patience the bound is taken from - the room's, because a room is the caller that pays for it:

  * the agent server's LLM client (openhands-sdk 1.49.3 in a room client's container, read from the running
    container): `timeout` 300 s per attempt, `num_retries` 5, `retry_min_wait` 8, `retry_max_wait` 64,
    `stream` False. After 300 s the room has hung up and is already sending its next attempt; anything the
    gateway still does for the first one is work nobody reads, on a quota the retry needs.
  * the chain gets 300 - 30 - 30 = 240 s from its first attempt (`CHAIN_DEADLINE_SECONDS`): the last 30 s
    are margin for the answer to travel back and for the proxy's own pre-call work, and 30 s were once held
    back for rpm_gate's wait (deleted; lane_wait.py now waits INSIDE this budget - its bound is
    min(deadline, start + 240 s) - 20 s - so the figure is kept until a measured change). 240 s is also two of the
    120 s link timeouts the agent lanes carry, so a head plus one full link still fit.
  * the bridge's own stall rungs (`STALL_ERROR_SECONDS` 600, `STALL_SILENT_SECONDS` 2700) are far looser and
    are not what binds.

What it does, per request (one `fl_chain` record in the request's metadata, a few floats, so the spend log
can carry it):

  * the first attempt stamps the clock. Every later attempt - a retry inside a link or a new link - passes
    through `Router.make_call`, and once less than `CHAIN_MIN_LINK_SECONDS` (20 s: model-repair's own
    patience for a tool call) is left, that attempt is not opened: the request ends with the last error a
    real attempt raised (same class and status, message prefixed with what the clock did), or a Timeout when
    there is none. The clone carries no `failed_deployment_id`, so ending the walk cools nothing down.
  * a retry that the router would sleep before is not slept before once the clock has stopped it.
  * an attempt that failed and was followed by another (a timeout, a stream with no first token, a 5xx) is stamped on the request's
    `spend_logs_metadata.fl_failed_links` (`_stamp_failed_link`): the spend log keeps one row per request, so this is the only record of it.
  * every attempt's timeout is capped at what is left of the budget (`Router._get_timeout`), so a link opened
    at 200 s cannot hold the request past 240 s. The head's first attempt starts with 240 s left, so a
    120 s row is untouched; only a row asking for more than the budget (the 300 s local rows) is shortened.
    The row's timeout is first taken from config.yaml (`live_timeout.py`: `model-plan --adapt` moves it with
    the deployment's measured latency without a restart) and THEN capped here, so the planner's value can
    never outlive the remaining budget - the cap is the last step, whatever any other module adds.
  * a stream: stream_deadline.py cuts a stream that has not produced an answer by its row's timeout - on a link,
    or on the head of a lane with a clock of its own - into the same fallback path, which then stops here once the
    budget is spent. It also cuts any stream with no answer yet once THIS budget is spent (`chain_deadline_of`): the
    cap above is httpx's per-read timeout, which a stream of reasoning chunks never runs out (measured 2026-11-02:
    requests ended here up to 222 s past their budget, each on a stream opened with less left than its row's timeout).
    A stream that has started answering is never cut.

  * a caller that has stopped listening ends the walk (2026-10-31, `lead`: after a link hung for its 300 s the next one answered when the splitter had
    hung up at its own 300 s deadline - paid in quota and thrown away, nine times in two days). Two signals, either one: the header
    `x-free-llm-deadline: <epoch seconds>` of a client that says when it stops waiting (`caller_deadline`; the budget is the smaller of the lane's and that,
    never under `CHAIN_MIN_LINK_SECONDS`), and, for a request that is not streamed, the HTTP disconnect itself (`_client_gone`: the proxy's request, kept in a
    context variable by a wrapper of `base_process_llm_request`, asked `is_disconnected()` before every link after the first). LiteLLM already cancels a
    STREAMED request when its client goes, so a stream is not probed. The stop is stamped `spend_logs_metadata.fl_client_gone` and said once.
  * a deployment that refuses a parameter of the request (HTTP 400 naming it: `invalid temperature: only 1 is allowed`) is learned and fixed in place:
    see param_refusal.py. `_get_timeout`, where the router has chosen the deployment, drops or coerces what is known for it; the first refusal is filed
    and the SAME link is retried at once, so the chain does not fail over for a value the model would have answered without. Stamped on
    `spend_logs_metadata.fl_param_fixes`.
  * every failed attempt is sorted for lane_wait.py, which decides whether a failed walk is walked again (`live_attempts`): it is LIVE when another
    try could be answered differently - the router chose a deployment and the provider failed it in a way that passes (a timeout, a 429, a 5xx), or the
    router itself found no deployment the gateway's books had left it (a link at its `rpm`, a cooling one). It is DEAD when the gateway's own books held
    every deployment of its group out (quota_gate's filter left none and marks the record `held`: `quota_gate.held_out`) or the provider refused the call outright (a 4xx other than 408 and 429,
    a 402 whose words say the account's budget is spent). Measured 2026-11-05 on `strong`: one account answered every model 402 "API budget exhausted"
    while the lane's other links were held, so each walk was one 402 in 0.2 s and six "No deployments available"; lane_wait walked it again 4-7 times
    per request, 44-97 attempts, until the client hung up at 60-270 s. A walk with no live attempt is walked again only for a hold that ends soon.

It never refuses a first attempt and changes nothing for a request that finishes inside the budget.
"""
import collections
import contextvars
import math
import os
import sys
import time
import uuid

import litellm
from litellm.integrations.custom_logger import CustomLogger
from litellm.router import Router

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import live_timeout
except Exception:                                                 # noqa: BLE001 - the rows' own timeouts stand
    live_timeout = None


def _patched(name, state, why=""):
    """Record one patch of this module in hooks.json (hookstate); never raises."""
    try:
        import hookstate
        hookstate.patch("chain_deadline", name, state, why)
    except Exception:                                             # noqa: BLE001 - recording never stops a hook
        pass


if live_timeout is None:
    _patched("live_timeout import", "FAILED", "the rows own timeouts stand")

try:
    import param_refusal
except Exception:                                                 # noqa: BLE001 - no refusal is learned or applied
    param_refusal = None
    _patched("param_refusal import", "FAILED", "a refused parameter fails over as before")

try:
    import quota_gate
except Exception:                                                 # noqa: BLE001 - a stream that fails to open teaches the gate nothing
    quota_gate = None
    _patched("quota_gate import", "FAILED", "a stream the router fails to open holds no model")

DEADLINE_HEADER = "x-free-llm-deadline"
LEGACY_DEADLINE_HEADER = "x-rig-deadline"   # compat: the old name, still accepted; removed before the public release
MAX_PARAM_RETRIES = 3          # refused parameters fixed in place per request (one retry each, never the same link and parameter twice)
_REQUEST = contextvars.ContextVar("free_llm_request", default=None)    # the proxy's HTTP request of the call being served

CHAIN_SECONDS = float(os.environ.get("CHAIN_DEADLINE_SECONDS", "240"))
LEAD_SECONDS = float(os.environ.get("LEAD_DEADLINE_SECONDS", "900"))
MIN_LINK_SECONDS = float(os.environ.get("CHAIN_MIN_LINK_SECONDS", "20"))
KEY = "fl_chain"
_LAST = collections.OrderedDict()          # request id -> the last exception a real attempt raised
_LAST_MAX = 512
_ANSWERED = collections.OrderedDict()      # request id -> the last error a provider answered (an attempt sent upstream): `last_answer`
_PENDING_CUT = collections.OrderedDict()   # request id -> (group, model, timeout) of the attempt now running under a hang-lowered row timeout


def _say(text):
    try:
        sys.stderr.write("chain_deadline: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _metadata(kwargs):
    """The request's own metadata dict. None when the call carries none: no clock is invented for it, since
    adding a `metadata` argument to a call that had none could reach a provider function that refuses it."""
    for name in ("litellm_metadata", "metadata"):
        found = kwargs.get(name)
        if isinstance(found, dict):
            return found
    return None


def caller_deadline(kwargs):
    """The epoch second the caller says it stops waiting (`x-free-llm-deadline` header of the request), or None. A value more than a day from now is a clock
    error, not a deadline, and is ignored."""
    try:
        headers = (_metadata(kwargs) or {}).get("headers")
        if not isinstance(headers, dict):
            return None
        lowered = {str(name).lower(): value for name, value in headers.items()}
        for name in (DEADLINE_HEADER, LEGACY_DEADLINE_HEADER):
            if name in lowered:
                stamp = float(str(lowered[name]).strip())
                if math.isfinite(stamp) and abs(stamp - time.time()) < 86400:
                    return stamp
    except Exception:                                             # noqa: BLE001 - no header read, no caller clock
        pass
    return None


def budget_for(kwargs):
    """The wall clock of the request: the lane's (`lane_budget_for`), or what is left until the caller's own `x-free-llm-deadline` when that is sooner
    (never under `MIN_LINK_SECONDS`: the first link is always opened)."""
    lane = lane_budget_for(kwargs)
    stamp = caller_deadline(kwargs)
    if stamp is None:
        return lane
    return min(lane, max(stamp - time.time(), MIN_LINK_SECONDS))


def lane_budget_for(kwargs):
    """The wall clock of the lane: `CHAIN_SECONDS`, `LEAD_SECONDS` for the lane `lead` and its links, or the lane's own `model_info.chain_budget` (longer or shorter).

    The `lead` lane (the presiding service for planning and review) is one single-shot answer from a
    slow strong model with a 300 s timeout per call. The room's 240 s patience (the reason for the figure above)
    is not the caller's there - the orchestrator's own splitter or reviewer waits - so the lane gets room for three of its
    own attempts. A lane that waits for its answer carries its own budget on its rows (the planner's role data). Every other lane is untouched.
    """
    try:
        model = str((kwargs or {}).get("model") or "").split("/")[-1]
        if model == "lead" or (model.startswith("lead-fb") and model[7:].isdigit()):
            return LEAD_SECONDS
        # A lane with a clock of its own carries its budget on its rows (`model_info.chain_budget`, `lane_roles.chain_budget`): a lane that waits for its
        # answer (role `head_p95_max` over the link timeout) its head's timeout and one more link; a lane a person's client waits on (role `patience`,
        # 2026-10-25: a browser assistant hangs up at 60 s) that patience less a margin, SHORTER than the room's - the walk ends while the client still listens.
        if live_timeout is not None:
            own = live_timeout.lane_budget(model)
            if own:
                return float(own)
    except Exception:                                             # noqa: BLE001 - the room's budget it is
        pass
    return CHAIN_SECONDS


def _state(kwargs, create=False):
    metadata = _metadata(kwargs)
    if metadata is None:
        return None
    state = metadata.get(KEY)
    ok = (isinstance(state, dict) and isinstance(state.get("deadline"), (int, float))
          and isinstance(state.get("start"), (int, float)) and isinstance(state.get("id"), str))
    if not ok:
        if not create:
            return None
        now = time.time()
        lane = lane_budget_for(kwargs)
        budget = budget_for(kwargs)
        # `patience`: how long a wait for a free link (lane_wait) may last - the room's 240 s, or the lane's own budget where it waits for its answer;
        # never the 900 s of `lead`, whose callers wait for themselves; never past the caller's own deadline.
        state = {"id": uuid.uuid4().hex[:16], "start": now, "deadline": now + budget, "attempts": 0, "live": 0,
                 "patience": min(budget, lane if lane != LEAD_SECONDS else CHAIN_SECONDS)}
        metadata[KEY] = state
    return state


def chain_clock(kwargs, create=False):
    """The request's `fl_chain` record (`start`, `deadline`, `attempts`), or None. `create` stamps it now.
    For lane_wait.py, which needs the clock before the first link is opened."""
    return _state(kwargs, create)


def live_attempts(state):
    """How many attempts of this request could have been answered differently by another try (see the module's note), or None for a record
    that does not count them (a clock stamped before this count existed): lane_wait then walks again as it always did."""
    if not isinstance(state, dict) or not isinstance(state.get("live"), int):
        return None
    return state["live"]


def _refused_outright(error):
    """True when the provider's answer would be the same on another try at once: a 4xx other than 408 and 429, or a 402 whose words say the
    account's budget is spent (quota_gate's reading, for an exception that carries no status)."""
    code = getattr(error, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return 400 <= code < 500 and code not in (408, 429)
    try:
        return quota_gate is not None and quota_gate.spent_budget(str(getattr(error, "message", None) or error))
    except Exception:                                             # noqa: BLE001
        return False


def last_answer(state):
    """The last error a provider itself answered this request with (an attempt the router sent upstream), or None: what a `LaneHeldOut` quotes,
    rather than the walk's final "No deployments available"."""
    return _ANSWERED.get((state or {}).get("id")) if isinstance(state, dict) else None


def _count_attempt(state, error):
    """Count a failed attempt as live (`live_attempts`) unless it was held out by the gateway's books or refused outright by its provider."""
    try:
        if state is None or not isinstance(state.get("live"), int) or getattr(error, "_rig_chain_stop", False):
            return
        if state.get("picked") and state.get("id"):
            _ANSWERED[state["id"]] = error
            _ANSWERED.move_to_end(state["id"])
            while len(_ANSWERED) > _LAST_MAX:
                _ANSWERED.popitem(last=False)
        if state.get("picked") and _refused_outright(error):
            return
        if not state.get("picked") and state.get("held"):
            return
        state["live"] += 1
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def chain_deadline_of(litellm_params):
    """The absolute deadline stamped on this call's request, or None. For stream_deadline.py."""
    try:
        metadata = (litellm_params or {}).get("metadata") or (litellm_params or {}).get("litellm_metadata")
        state = (metadata or {}).get(KEY) or {}
        value = state.get("deadline")
        return float(value) if isinstance(value, (int, float)) else None
    except Exception:                                             # noqa: BLE001 - unknown means "no clock"
        return None


def _remember(state, error):
    if state is None or error is None or getattr(error, "_rig_chain_stop", False):
        return
    _LAST[state["id"]] = error
    _LAST.move_to_end(state["id"])
    while len(_LAST) > _LAST_MAX:
        _LAST.popitem(last=False)


def _clone(error, note):
    """The same exception class and fields, without `failed_deployment_id`, message prefixed."""
    cls = error.__class__
    clone = cls.__new__(cls)
    try:
        clone.__dict__.update(getattr(error, "__dict__", {}) or {})
    except Exception:                                             # noqa: BLE001
        pass
    clone.__dict__.pop("failed_deployment_id", None)
    text = str(getattr(error, "message", None) or error)
    clone.args = ("%s; last error: %s" % (note, text),)
    if hasattr(error, "message"):
        clone.message = "%s; last error: %s" % (note, text)
    return clone


def _stopped(state, kwargs, gone=False):
    elapsed = time.time() - state["start"]
    note = ("chain_deadline: %.0f s of this request's %.0f s spent after %d attempt(s), %.0f s left - "
            "not opening %s" % (elapsed, state["deadline"] - state["start"], state.get("attempts") or 0,
                                max(0.0, state["deadline"] - time.time()), kwargs.get("model") or "another link"))
    if gone:
        note = ("chain_deadline: the client disconnected %.0f s into its request, after %d attempt(s) - not opening %s"
                % (elapsed, state.get("attempts") or 0, kwargs.get("model") or "another link"))
        _stamp(kwargs, "fl_client_gone", {"seconds": round(elapsed, 1), "attempts": state.get("attempts") or 0})
    last = _LAST.get(state["id"])
    error = None
    if last is not None:
        try:
            error = _clone(last, note)
        except Exception:                                         # noqa: BLE001 - fall back to a plain Timeout
            error = None
    if error is None:
        error = litellm.Timeout(message=note, model=str(kwargs.get("model") or ""), llm_provider="")
    try:
        error._rig_chain_stop = True
    except Exception:                                             # noqa: BLE001
        pass
    if not state.get("said"):
        state["said"] = True
        _say("%s (%s)" % (note, type(error).__name__))
    return error


_original_make_call = Router.make_call
_original_get_timeout = Router._get_timeout
_original_sleep = Router._time_to_sleep_before_retry
_original_common = Router.async_function_with_fallbacks_common_utils


async def _make_call(self, original_function, *args, **kwargs):
    state = None
    try:
        state = _state(kwargs, create=True)
    except Exception:                                             # noqa: BLE001 - no clock, plain call
        state = None
    if state is not None:
        if (state.get("attempts") or 0) > 0 and time.time() > state["deadline"] - MIN_LINK_SECONDS:
            raise _stopped(state, kwargs)
        if (state.get("attempts") or 0) > 0 and (state.get("gone") or await _client_gone(kwargs)):
            state["gone"] = True
            raise _stopped(state, kwargs, gone=True)
        if (state.get("attempts") or 0) > 0:
            _stamp_failed_link(state, kwargs)
        state["attempts"] = (state.get("attempts") or 0) + 1
        state["link_start"] = time.time()
        state["picked"] = state["held"] = False                  # set by `_get_timeout` (a deployment was chosen) and `held_out` (the gate left none)
        _stamp_link_start(kwargs)
    fixed = 0
    while True:
        try:
            result = await _original_make_call(self, original_function, *args, **kwargs)
            break
        except Exception as error:
            if fixed < MAX_PARAM_RETRIES and _learn_refusal(state, error, kwargs):
                fixed += 1                  # the same link again: `_get_timeout` now drops or coerces what it refused
                continue
            _remember(state, error)
            _count_attempt(state, error)
            _mark_held(state, error)
            _say_hang_cut(state, error, kwargs)
            if quota_gate is not None:                                # LiteLLM runs no failure callback for a stream the router fails to open
                await quota_gate.learn_open_failure(error)
            raise
    if state is not None:
        _PENDING_CUT.pop(state["id"], None)
    return result


def _stamp(kwargs, name, record):
    """Append `record` to the list `spend_logs_metadata.<name>` of the request (the spend log keeps it on the row that ends the request)."""
    try:
        meta = _metadata(kwargs)
        if isinstance(meta, dict):
            tag = meta.get("spend_logs_metadata")
            if not isinstance(tag, dict):
                tag = meta["spend_logs_metadata"] = {}
            records = tag.get(name)
            if isinstance(records, dict):
                tag[name] = records = [records]
            if not isinstance(records, list):
                records = tag[name] = []
            if len(records) < FAILED_LINKS_MAX:
                records.append(record)
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


async def _client_gone(kwargs):
    """True when the HTTP client of this (not streamed) request has disconnected. A stream is cancelled by LiteLLM itself, and asking the request
    for its disconnect while the proxy waits on it would take the message the proxy needs, so a stream is not probed."""
    try:
        request = _REQUEST.get()
        if request is None or kwargs.get("stream"):
            return False
        return bool(await request.is_disconnected())
    except Exception:                                             # noqa: BLE001 - unknown means "still listening"
        return False


def _learn_refusal(state, error, kwargs):
    """True when `error` is a deployment's refusal of a parameter this request carried and it is now filed (param_refusal), so that the same link can
    be tried again at once. Once per link and parameter in a request: a refusal that survives the fix is an ordinary failure."""
    try:
        if param_refusal is None or state is None or getattr(error, "_rig_chain_stop", False):
            return False
        link = state.get("link") or {}
        if not link.get("model"):
            return False
        params = {"model": link["model"], "api_base": link.get("api_base") or ""}
        text = str(getattr(error, "message", None) or error)
        done = state.setdefault("refused", [])
        learned = False
        for param, fix in param_refusal.parse(getattr(error, "status_code", None), text, kwargs):
            if (link["model"], param) in done:
                continue
            done.append((link["model"], param))
            if param_refusal.note(params, param, fix, text):
                learned = True
                _stamp(kwargs, "fl_param_fixes", {"model": link["model"], "param": param, "action": fix[0], "value": fix[1]})
                _say("%s refused %s (%s) - filed, the same link is tried again" % (link["model"], param, fix[0]))
        return learned
    except Exception:                                             # noqa: BLE001 - an ordinary failure then
        return False


def _stamp_link_start(kwargs):
    """Tag the request's spend-log row with when THIS attempt began (`spend_logs_metadata.fl_link_start`, epoch seconds).
    The row's `startTime` is the request's, so a fallback's `endTime - startTime` includes every link before it
    (the same model measured p50 19 s as a head and 155 s as the third link). The row ends when the answer does, so
    `endTime - fl_link_start` is the answering link's own time - for a stream too, whose `make_call` returns early.
    A later attempt overwrites it: the row belongs to the attempt that ended the request. latency_plan.LINK_SECONDS
    is the one SQL that reads it."""
    try:
        meta = _metadata(kwargs)
        if isinstance(meta, dict):
            tag = meta.get("spend_logs_metadata")
            if not isinstance(tag, dict):
                tag = meta["spend_logs_metadata"] = {}
            tag["fl_link_start"] = round(time.time(), 3)
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


WAIT_KEY, WAIT_TOTAL_KEY = "fl_wait", "fl_wait_s"
WAIT_MIN_S = 0.01                  # a "wait" shorter than this is the gate's own bookkeeping, not a wait


def note_wait(kwargs, gate, seconds, in_link=False):
    """Record that the request waited `seconds` in one of OUR gates (`gate`: `meter`, the counter slot quota_gate's filter waits for; `lane`, lane_wait's
    sleep between walks of a lane, a quota hold's wait included): `spend_logs_metadata.fl_wait` = {gate: seconds, summed} and `fl_wait_s` = their sum,
    on the row that ends the request.

    Measured 2026-11-08 on one gateway: a model answered its first token in 0.6-0.8 s when asked directly and at p50 10-11 s in rooms over 72 h, and
    nothing told our queueing from the provider's speed. `in_link`: the wait happened inside the attempt now open (the filter runs after `_make_call`
    stamped `fl_link_start`), so that stamp moves on by the same seconds - LINK_SECONDS and the first-token seconds then measure the provider alone, and
    the planner stops charging our wait to the deployment. Either way the attempt's own clock (`link_start`) moves on too: a wait between attempts comes
    after a failed one whose `seconds` `_stamp_failed_link` reads only when the next attempt opens, and the next attempt sets the clock afresh. Never raises."""
    try:
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds < WAIT_MIN_S:
            return
        meta = _metadata(kwargs)
        if not isinstance(meta, dict):
            return
        tag = meta.get("spend_logs_metadata")
        if not isinstance(tag, dict):
            tag = meta["spend_logs_metadata"] = {}
        waits = tag.get(WAIT_KEY)
        if not isinstance(waits, dict):
            waits = tag[WAIT_KEY] = {}
        name = str(gate or "other")
        waits[name] = round(float(waits.get(name) or 0.0) + seconds, 3)
        tag[WAIT_TOTAL_KEY] = round(sum(float(v) for v in waits.values() if isinstance(v, (int, float))), 3)
        if in_link and isinstance(tag.get("fl_link_start"), (int, float)):
            tag["fl_link_start"] = round(float(tag["fl_link_start"]) + seconds, 3)
        state = _state(kwargs)
        if state is not None and isinstance(state.get("link_start"), (int, float)):
            state["link_start"] = float(state["link_start"]) + seconds
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


FAILED_LINKS = "fl_failed_links"
FAILED_LINKS_MAX = 8


def _stamp_failed_link(state, kwargs):
    """Append the attempt that just failed to `spend_logs_metadata.fl_failed_links` of the request: `{model, group, api_base, seconds, error,
    code}` (and `capped` when the chain's budget had shortened its timeout). Called when the NEXT attempt opens - an attempt is only followed by
    another when it failed, the first token missing included (`stream_deadline` or the row's timeout, answered by the router's fallback walk) - so
    the attempt that ends the request is never stamped twice: it is the row itself.

    The spend log has one row per request, the one of the attempt that ended it, so a link that failed before it left no row at all. Measured
    2026-10-26 on one gateway: a lane's head that took its whole 300 s timeout on 363 calls in a day was in no row, and the next link, opened
    when the room hung up, was charged with a 0-token "success" every time. This stamp is the failed attempt's own row: `model-health` and
    `latency_plan` read it."""
    try:
        link = state.pop("link", None)
        if not isinstance(link, dict) or not link.get("model"):
            return
        error = _LAST.get(state["id"])
        inner = getattr(error, "original_exception", None)
        if inner is not None and type(error).__name__ == "MidStreamFallbackError":      # a stream cut before its first token: the cause is the inner error
            error = inner
        record = {"model": str(link.get("model") or ""), "group": str(link.get("group") or ""),
                  "api_base": str(link.get("api_base") or ""),
                  "seconds": round(max(0.0, time.time() - float(state.get("link_start") or time.time())), 1),
                  "error": type(error).__name__ if error is not None else "",
                  "code": str(getattr(error, "status_code", "") or "") if error is not None else ""}
        if link.get("capped"):
            record["capped"] = True
        if link.get("key"):
            record["key"] = str(link["key"])                      # the name of a provider's second key (never a value): one try per key
        meta = _metadata(kwargs)
        if not isinstance(meta, dict):
            return
        tag = meta.get("spend_logs_metadata")
        if not isinstance(tag, dict):
            tag = meta["spend_logs_metadata"] = {}
        links = tag.get(FAILED_LINKS)
        if not isinstance(links, list):
            links = tag[FAILED_LINKS] = []
        if len(links) < FAILED_LINKS_MAX:
            links.append(record)
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _note_link(state, kwargs, data, capped):
    """Remember which deployment this attempt opened (for `_stamp_failed_link`, should it fail)."""
    try:
        meta = _metadata(kwargs) or {}
        state["link"] = {"group": meta.get("deployment_model_name") or "", "model": meta.get("deployment") or (data or {}).get("model") or "",
                         "api_base": (data or {}).get("api_base") or "", "capped": bool(capped)}
        key = quota_gate._params_key(data) if quota_gate is not None else None
        if key:                                                   # a provider's second key, by NAME: `quota_gate.once_per_request` tells it from the first
            state["link"]["key"] = key
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _say_hang_cut(state, error, kwargs=None):
    """One `hang-cut:` line when this attempt ended in a timeout the hang rule had lowered under the row's base
    (see live_timeout.hang_cut_line): the spend log shows nothing of it, so no other evidence exists. A timeout at the row's
    time-box (`model_info.adapt.box`, the planner's cut of a lane's head: live_timeout.box_cut) gets a `box-cut:` line and a stamp on
    the request's spend-log metadata (`fl_box_cuts`), which the answering fallback's row carries: `model-reliability` counts them."""
    try:
        pending = _PENDING_CUT.pop(state["id"], None) if state is not None else None
        if pending is None or getattr(error, "_rig_chain_stop", False):
            return
        if not (isinstance(error, (litellm.Timeout, TimeoutError)) or "Timeout" in type(error).__name__):
            return
        line = live_timeout.hang_cut_line(*pending)
        if line:
            _say(line)
        cut = live_timeout.box_cut(*pending)
        if cut:
            _stamp_box_cut(kwargs, cut)
            _say("box-cut: group=%s model=%s timeout=%g" % (pending[0], pending[1], float(pending[2])))
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _stamp_box_cut(kwargs, cut):
    """Append `{model, seconds}` to `spend_logs_metadata.fl_box_cuts` of the request. The nested dict is shared by every attempt of the request
    (a fallback copies the metadata one level deep), so the row of the link that answers carries the cuts of the links before it."""
    meta = _metadata(kwargs) if kwargs is not None else None
    if not isinstance(meta, dict):
        return
    tag = meta.get("spend_logs_metadata")
    if not isinstance(tag, dict):
        tag = meta["spend_logs_metadata"] = {}
    cuts = tag.get("fl_box_cuts")
    if not isinstance(cuts, list):
        cuts = tag["fl_box_cuts"] = []
    cuts.append(dict(cut))


def _get_timeout(self, kwargs, data):
    value = _original_get_timeout(self, kwargs=kwargs, data=data)
    cut = None
    try:
        # The rows' rpm/tpm, as config.yaml has them now (model-plan's traffic shares), onto the router's deployments: once per write.
        moved = live_timeout.apply_rates(self) if live_timeout is not None else 0
        if moved:
            _say("live-rates: %d deployment(s) took config.yaml's rpm/tpm - no restart" % moved)
    except Exception:                                             # noqa: BLE001 - the deployments keep their numbers
        pass
    try:
        # The row's own value, as config.yaml has it now (model-plan --adapt), unless the caller set one.
        if live_timeout is not None and value == (data or {}).get("timeout"):
            meta = _metadata(kwargs) or {}
            row = live_timeout.row_timeout(meta.get("deployment_model_name"), meta.get("deployment"))
            if row is not None:
                value = row
                cut = (meta.get("deployment_model_name"), meta.get("deployment"), row)
    except Exception:                                             # noqa: BLE001 - keep the row's own value
        pass
    try:
        # A parameter this deployment has refused is left out (or set to the one value it allows) before the call is made: `kwargs` is the very dict
        # `_acompletion` spreads into the call, after this.
        if param_refusal is not None:
            param_refusal.apply(kwargs, data)
    except Exception:                                             # noqa: BLE001 - the call goes as asked
        pass
    try:
        state = _state(kwargs)
        if state is None:
            return value
        state["picked"] = True                                    # the router chose a deployment: this attempt is sent upstream
        _PENDING_CUT.pop(state["id"], None)
        left = state["deadline"] - time.time()
        if left <= 0:
            left = 1.0
        capped = value is None or (isinstance(value, (int, float)) and float(value) > left)
        _note_link(state, kwargs, data, capped)
        # The spend log carries `spend_logs_metadata` on every row: tag the attempt whose timeout the chain's own
        # budget shortened, so `model-plan --adapt` does not charge that timeout to the deployment (latency_plan).
        meta = _metadata(kwargs)
        if isinstance(meta, dict):
            tag = meta.get("spend_logs_metadata")
            if capped and isinstance(tag, dict):
                tag["fl_capped"] = True
            elif capped:
                meta["spend_logs_metadata"] = {"fl_capped": True}
            elif isinstance(tag, dict):
                tag.pop("fl_capped", None)
        if capped:
            return left
        if cut is not None and (live_timeout.hang_cut_line(*cut) or live_timeout.box_cut(*cut)):      # the row's own (lowered or boxed) timeout is the one in force
            _PENDING_CUT[state["id"]] = cut
            while len(_PENDING_CUT) > _LAST_MAX:
                _PENDING_CUT.popitem(last=False)
    except Exception:                                             # noqa: BLE001 - keep the row's own value
        pass
    return value


def _mark_held(state, error):
    """Mark the error of an attempt the gate's books held out whole (no deployment chosen, `held`): a retry of the same group finds the same books, so
    the router does not sleep before it (`_time_to_sleep_before_retry`). Measured 2026-11-09: such a walk slept twice ~2.5 s before its retries, and
    every refused request of a held lane took about 5 s instead of milliseconds."""
    try:
        if state is not None and state.get("held") and not state.get("picked"):
            error._rig_held = True
    except Exception:                                             # noqa: BLE001 - an unmarked error sleeps as before
        pass


def _time_to_sleep_before_retry(self, e, *args, **kwargs):
    if getattr(e, "_rig_chain_stop", False) or getattr(e, "_rig_held", False):
        return 0
    return _original_sleep(self, e, *args, **kwargs)


async def _common_utils(self, e, *args, **kwargs):
    try:
        call_kwargs = kwargs.get("kwargs")
        if call_kwargs is None and len(args) >= 7:
            call_kwargs = args[6]
        if isinstance(call_kwargs, dict):
            _remember(_state(call_kwargs), e)
    except Exception:                                             # noqa: BLE001
        pass
    return await _original_common(self, e, *args, **kwargs)


# The OpenAI SDK retries a timed-out call twice on its own.
# Measured on one gateway against a server that never answers, a 5 s `timeout` took three connections per link on
# `nvidia_nim/...` and one on `openrouter/...` and `mistral/...`: LiteLLM drops `max_retries` for the
# providers it routes through its OpenAI handler (a row's `max_retries: 0` and a call's `max_retries=0` both
# left the client at 2). So a 120 s NIM row cost 360 s inside ONE Router.make_call, which this module neither
# counts nor clamps: 327 of the 1,059 chain_deadline stops of 10-01..10-03 read "362 s ... after 1 attempt".
# The Router has num_retries and fallbacks for a failed attempt; the SDK's retries only hide time from them.
try:
    from litellm.llms.openai.openai import OpenAIChatCompletion
    _original_get_client = OpenAIChatCompletion._get_openai_client

    def _get_openai_client(self, *args, **kwargs):
        if len(args) > 5:                       # (is_async, api_key, api_base, api_version, timeout, max_retries)
            args = args[:5] + (0,) + args[6:]
        else:
            kwargs["max_retries"] = 0
        return _original_get_client(self, *args, **kwargs)

    if not getattr(_original_get_client, "_rig_no_sdk_retries", False):
        _get_openai_client._rig_no_sdk_retries = True
        OpenAIChatCompletion._get_openai_client = _get_openai_client
    _patched("openai sdk retries off", "applied")
except Exception as _error:                                       # noqa: BLE001 - the clamp still works
    _say("could not switch off the OpenAI SDK's own retries: %s" % _error)
    _patched("openai sdk retries off", "FAILED", _error)

if not getattr(_original_make_call, "_rig_chain_deadline", False):
    for fn in (_make_call, _get_timeout, _time_to_sleep_before_retry, _common_utils):
        fn._rig_chain_deadline = True
    Router.make_call = _make_call
    Router._get_timeout = _get_timeout
    Router._time_to_sleep_before_retry = _time_to_sleep_before_retry
    Router.async_function_with_fallbacks_common_utils = _common_utils
    _patched("router wrappers", "applied")
else:
    _patched("router wrappers", "applied", "already wrapped")


# The proxy's HTTP request, kept for the walk of the call it serves (`_client_gone`). LiteLLM hands the router no request: a wrapper around the one
# function that holds both is the least that reaches it.
try:
    from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
    _original_process = ProxyBaseLLMRequestProcessing.base_process_llm_request

    async def _process(self, *args, **kwargs):
        token = _REQUEST.set(args[0] if args else kwargs.get("request"))
        try:
            return await _original_process(self, *args, **kwargs)
        finally:
            _REQUEST.reset(token)

    if not getattr(_original_process, "_rig_keeps_request", False):
        _process._rig_keeps_request = True
        ProxyBaseLLMRequestProcessing.base_process_llm_request = _process
    _patched("client disconnect probe", "applied")
except Exception as _error:                                       # noqa: BLE001 - the deadline header still works
    _say("could not keep the proxy's request for the disconnect probe: %s" % _error)
    _patched("client disconnect probe", "FAILED", _error)


class ChainDeadline(CustomLogger):
    """Registered only so the proxy imports this module; the work is the Router wrappers above."""


handler = ChainDeadline()
try:
    import hookstate
    hookstate.loaded("chain_deadline")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
_say("loaded: %.0f s per request, a new attempt needs %.0f s left" % (CHAIN_SECONDS, MIN_LINK_SECONDS))

# A timeout/rpm/tpm written to config.yaml must not change a deployment's id (live_timeout.keep_ids_stable).
try:
    live_timeout.keep_ids_stable(Router)
    _patched("stable deployment ids", "applied")
except Exception as _error:                                       # noqa: BLE001 - the router keeps its own ids
    _say("could not keep deployment ids stable across timeout/rpm/tpm writes: %s" % _error)
    _patched("stable deployment ids", "FAILED", _error)
