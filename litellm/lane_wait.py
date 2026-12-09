# -*- coding: utf-8 -*-
"""A request whose whole lane is out of capacity waits for the earliest return instead of failing at once
(from a design and an independent
review of it; the review wins where they differ).

Measured on the gateway 2026-10-03/04 (one gateway, litellm 1.99.0): 3,125 of 7,950 `POST /chat/completions` (39%)
were answered 429 in the flood night, and the room's SDK answered each with up to five more attempts after a
blind 8-64 s backoff. LiteLLM never waits: `should_retry_this_error` raises as soon as no healthy deployment
exists, and "Try again in 60 seconds" is the configured cooldown, not the time left.

What this does. ONE class-level wrap, `Router.acompletion` - the proxy calls it once per chat request and the
fallback recursion never goes through it (`async_function_with_fallbacks` is re-entered on every hop, so a wrap
there would sleep mid-chain; that was the design's seam bug, found by the review). When the walk of the whole
chain has failed:

  * the earliest instant any link of the chain can take the request is computed from what the router and the
    gateway already know: a cooling deployment's `timestamp + cooldown_time` (router.cooldown_cache), a spent
    provider's return time (quota_gate.spent_now). A link that is neither cooling nor spent (a router `rpm`
    ceiling, a provider's 429 not yet cooled) has no known return: a short 2/4/8/15/30 s backoff stands in;
  * if that instant is inside the bound, the request sleeps to it and the chain is walked again with the same
    kwargs (the `fl_chain` record in the metadata survives, so chain_deadline still counts attempts and still
    refuses a link with under 20 s left);
  * otherwise the request ends at once with one `LaneOutOfQuota` (a 429): "all providers for lane X are out of
    quota until <ISO T>" - when T is known (every link cooling or spent); with the original error when it is not.

The bound is `min(fl_chain deadline, fl_chain start + CHAIN_SECONDS) - CHAIN_MIN_LINK_SECONDS`: the room's
patience is 300 s per attempt (openhands-sdk), and a service key (`SERVICE_CALLERS`), which may wait too, is also
admitted to `lead` whose own budget is 900 s. Never derived from that 900: a wait bounded only by the request's
own deadline could hold a 300 s client for 880 s.

Who waits: the class of the caller says (`caller_classes`, `callers.class_policy`; non-streaming chat completions only). `chain` waits up to the bound below; a number is the seconds
the sleeping may take from the first failed walk, inside that bound (a client with a short patience: the person at an IDE retries on its own); 0 never waits. The shipped table:
rooms (`agent`), services and `other` (the master key and every key no class claims) wait the chain, a `client` 20 s; a host narrows it in the policy's `callers:` block
(`callers: {other: {wait: 0}}`: the master key, the lead callers and the rung do not wait - a client whose own timeout is shorter would hold a request nobody reads).
Anything that is not a chat completion gets the answer it got before. A started stream is never re-run because
no stream waits.

Stagger. 45 sleepers waking in the same second would hit the returning link together. Waiters take one
`asyncio.Lock` per lane (FIFO), re-read the earliest return, and are released one per `LANE_WAIT_STAGGER`
seconds; a waiter whose link was cooled again by the one before it goes back to sleep without walking.
A cancelled task cancels the sleep (`CancelledError` is a BaseException and is never caught here); but the proxy cancels a
NON-streaming request only when it is torn down, not on a client hang-up, so a client that left keeps its waiter until the
bound (one walk nobody reads). The shared bridge key also makes direct `review-static` / `arbiter` calls with a 150 s client
timeout: those lanes never wait (`NO_WAIT_LANES`).

A link a hold after a provider's 429 keeps out for longer than one STEP of the lane (`step_bound`: the head's time-box, else its timeout) is not waited for
while another link remains: a call to it could not answer within the step the lane has, so the walk goes on with the others. When every link is held that
long the lane waits for the earliest return inside its bound, as before. A key or a model held by the gateway's own counter ends within a minute at an exact
time and is never counted as far. Measured on one gateway 2026-10-19..20: the head of a lane (step bound 50 s) answered 429 and was held for 60 s
each time; 41 of 41 answers of the lane's fifth link came after about 134 s of waiting, a step p95 of 141 s.

A walk none of whose attempts could be answered differently by another try (`chain_deadline.live_attempts`: every group held out by the gateway's own
books, or refused outright by its provider - a 402 "budget exhausted", a 401) is not polled: when a link's return is known and comes within the hold
wait of the caller's class (`quota_gate.key_wait`: an agent 10 s, the rest 5 s) the request waits for it and walks again, as quota_gate's filter waits
for a counter's hold; otherwise it ends at once with one `LaneHeldOut` (a 429 that says what held the lane and the earliest known return). A walk
whose every link has a known return still waits for the earliest one inside its bound, as above. Measured 2026-11-05 on `strong`: one account answered
402 "API budget exhausted" to every model while the lane's other links were held; each walk failed in milliseconds and the backoff walked it again 4-7
times (44-97 attempts) until the client hung up at 60-270 s, for about 350 room calls.

One journal line per request that waited or gave up (`lane_wait: ...`); no second set of books.

This replaces `rpm_gate.py` (498 lines, deleted in the same change). rpm_gate decided before the call, once, and
only when every link looked out of budget, so it never saw a chain that went bad during the walk; its own
journal shows 21 waits and 6 give-ups in 24 h against thousands of completions, and "500 eligible, 0 waited"
since the 10:06 restart. A router `rpm` ceiling is covered here: a link at its limit is filtered by the router,
the walk fails, and the backoff above polls until the minute window frees.
"""
import asyncio
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (which key aliases a host lets through: its settings)
import caller_classes                                         # noqa: E402  (how long a class may wait)
import lane_chain                                            # noqa: E402  (a lane and the groups its fallbacks reach)

try:
    import litellm
    from litellm.integrations.custom_logger import CustomLogger
    from litellm.router import Router
    _BASE_ERROR = litellm.RateLimitError
except Exception:                                            # noqa: BLE001 - tests import the pure helpers without litellm
    litellm = None
    Router = None
    _BASE_ERROR = Exception

    class CustomLogger(object):                              # type: ignore[no-redef]
        pass

CHAIN_SECONDS = float(os.environ.get("CHAIN_DEADLINE_SECONDS", "240"))
MIN_LINK_SECONDS = float(os.environ.get("CHAIN_MIN_LINK_SECONDS", "20"))
# Seconds between two released waiters of one lane, and the random spread on top of a sleep's end.
STAGGER = float(os.environ.get("LANE_WAIT_STAGGER", "1.0"))
JITTER = float(os.environ.get("LANE_WAIT_JITTER", "1.0"))
# Stand-in for "no return time is known" (a router rpm ceiling, a provider 429 not yet cooled): poll after these.
BACKOFF = (2.0, 4.0, 8.0, 15.0, 30.0)
MAX_WALKS = 8                       # walks of one request, the first included

# Lanes a caller reaches directly with a client timeout shorter than the bound (the bridge's calls to review lanes: 150 s).
NO_WAIT_LANES = tuple(w for w in os.environ.get("LANE_WAIT_NO_WAIT_LANES", "review-static,arbiter").split(",") if w)
# 4xx other than these is the request's own fault: no capacity coming back changes the answer.
RETRYABLE_4XX = (408, 429)

_now = time.time
_sleep = asyncio.sleep
_LANES = {}                         # lane -> asyncio.Lock, one FIFO queue per lane


def _say(text):
    try:
        sys.stderr.write("lane_wait: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                        # noqa: BLE001 - never break a request
        pass


def _refused(model, who, error, walked, started):
    """One journal line for a request the client is refused (a 429 / 5xx it will see) on its first walk: it used to leave none, so "No fallback
    model group found" (alias `lane`, 2026-11-10) was invisible. A request's own 4xx fault is not a refusal. Called once per request: it raises right after."""
    if client_error(error):
        return
    _say("refused: %s, %s after %.1f s and %d walk(s): %s %s" % (model, who, _now() - started, walked,
                                                               getattr(error, "status_code", None) or type(error).__name__, " ".join(str(error).split())[:200]))


chain_of = lane_chain.chain_of                             # the chain of a lane, read from the router's fallbacks (lane_chain.py)


def bound_of(state):
    """Latest instant a wait may end: min(deadline, start + patience) - MIN_LINK_SECONDS, or None.

    `patience` is CHAIN_SECONDS, the room's patience, or the lane's own budget where it waits for its answer (`chain_deadline` stamps it); the `lead`
    budget (900 s) is deliberately not what limits it."""
    try:
        return min(float(state["deadline"]), float(state["start"]) + float(state.get("patience") or CHAIN_SECONDS)) - MIN_LINK_SECONDS
    except Exception:                                        # noqa: BLE001 - no clock, no wait
        return None


def returns(router, alias, now, spent=None, held=None, keep=None):
    """`[(deployment id, instant or None)]` for every deployment of the lane's chain: when it can take a request.

    An instant for a cooling deployment (router cooldown cache) or a provider known to be spent
    (`quota_gate`); None for one that is neither - it is available as far as those books say, so whatever
    stopped it (an rpm ceiling, a provider 429 not yet counted) has no known end.

    `held`, when given, is filled with `{deployment id: return instant}` for the deployments whose return is a quota_gate hold after a provider's 429 (a guess at
    when the provider is back), so a caller can tell them from a cooling or spent one and from a key or a model held at its limit by the gateway's own counter
    (`quota_gate.is_meter_label`: an exact end, at most a minute and a second away).

    `keep`, when given, is the deployment ids the request may be answered by (`request_keeps`: a reader's bar): the others are no return of its."""
    deployments = []
    for group in chain_of(router, alias):
        deployments.extend(d for d in (router.get_model_list(model_name=group) or []) if isinstance(d, dict))
    if keep:
        deployments = [d for d in deployments if str((d.get("model_info") or {}).get("id") or "") in keep] or deployments
    ids = [str((d.get("model_info") or {}).get("id") or "") for d in deployments]
    cooling = {}
    try:
        for model_id, info in router.cooldown_cache.get_active_cooldowns([i for i in ids if i], None) or []:
            stamp = float(info.get("timestamp") or 0)
            length = float(info.get("cooldown_time") or getattr(router, "cooldown_time", 0) or 0)
            cooling[model_id] = stamp + length
    except Exception:                                        # noqa: BLE001 - unreadable: nobody is known to cool
        cooling = {}
    out = []
    for model_id, deployment in zip(ids, deployments):
        when = cooling.get(model_id)
        if when is None and spent:
            try:
                import quota_gate
                provider, _free = quota_gate.provider_of(deployment, now)
                if not quota_gate.keep(deployment, spent, now):
                    when = float(spent[provider][0])
                    if held is not None and provider.startswith(quota_gate.HOLD_TAG) and not quota_gate.is_meter_label(provider, now):
                        held[model_id] = when
            except Exception:                                # noqa: BLE001
                when = None
        out.append((model_id, when if (when is None or when > now) else None))
    return out


def step_bound(router, alias):
    """Seconds one step of the lane `alias` may take: the tightest bound among the deployments of its head group - the planner's time-box (`model_info.adapt.box`,
    the cut of the lane's head), else the row's own `timeout`. None when no deployment names one."""
    bounds = []
    try:
        for deployment in router.get_model_list(model_name=alias) or []:
            if not isinstance(deployment, dict):
                continue
            box = ((deployment.get("model_info") or {}).get("adapt") or {}).get("box")
            seconds = box if _seconds(box) else (deployment.get("litellm_params") or {}).get("timeout")
            if _seconds(seconds):
                bounds.append(float(seconds))
    except Exception:                                        # noqa: BLE001 - no bound is no skipping
        return None
    return min(bounds) if bounds else None


def _seconds(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def live_rows(router, alias, now, spent=None, keep=None):
    """`(rows, far)`: `returns` without the links a hold after a provider's 429 keeps out for longer than one step of the lane (`step_bound`), and `{id: return}`
    for those. A link held for longer than a step cannot answer within the step the lane has, so while another link remains the walk goes on with the others.
    When EVERY link is that far out there is nothing to prefer: the lane waits for the earliest return (inside its own bound, else `LaneOutOfQuota` with that
    time), as it always did. A key or a model held by the gateway's own counter ends in at most 61 s at an exact time: it is never far. Measured
    2026-10-19..20: a lane head held for 60 s after each 429, its step bound 50 s, answered by its fifth link after about 134 s of waiting."""
    held = {}
    rows = returns(router, alias, now, spent, held=held, keep=keep) if keep else returns(router, alias, now, spent, held=held)
    step = step_bound(router, alias)
    far = {model_id: when for model_id, when in held.items() if step and when - now > step}
    if len(far) >= len(rows):
        return rows, {}
    return [row for row in rows if row[0] not in far], far


def earliest(rows):
    """`(instant, precise)`: the earliest return, and whether every link had a known one. `(None, False)` when
    the chain has no deployment at all (nothing to wait for)."""
    if not rows:
        return None, False
    known = [when for _id, when in rows if when is not None]
    if len(known) == len(rows):
        return min(known), True
    return None, False


def client_error(error):
    code = getattr(error, "status_code", None)
    return isinstance(code, int) and 400 <= code < 500 and code not in RETRYABLE_4XX


def rate_limited(error):
    code = getattr(error, "status_code", None)
    if code == 429:
        return True
    return type(error).__name__ in ("RateLimitError", "RouterRateLimitError", "RouterRateLimitErrorBasic")


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


HELD_RETRY_SECONDS = 60             # the answer's `Retry-After` when no return time is known: the router's own cooldown
# The longest `Retry-After` the gateway itself says: a return hours away (a day's allowance) is a reason to go elsewhere, not to sleep until it,
# and links with no known return may come back sooner. 300 s is a room's patience for one call.
RETRY_AFTER_MAX = float(os.environ.get("LANE_RETRY_AFTER_MAX") or 300)      # an empty setting is unset (tests/settings-empty-value.py)


def retry_after(until):
    """Whole seconds from now to `until` (at least 1), else HELD_RETRY_SECONDS: the `Retry-After` of a 429 the gateway itself answers - a client with one
    deployment to ask (a public `<account>:<model>` name has no chain) is told when to ask again instead of being sent to another model."""
    try:
        return int(min(RETRY_AFTER_MAX, max(1, int(float(until) - _now() + 0.999))))
    except (TypeError, ValueError):
        return HELD_RETRY_SECONDS


def _tell_retry(error, until):
    error.retry_after = retry_after(until)
    error.headers = dict(getattr(error, "headers", None) or {}, **{"retry-after": str(error.retry_after)})


class LaneOutOfQuota(_BASE_ERROR):
    """A 429 that says when the lane is back: every link is cooling or spent and the earliest return is past
    what the request may wait."""

    def __init__(self, lane, until):
        self.lane, self.until = lane, until
        text = "all providers for lane %s are out of quota until %s" % (lane, iso(until))
        if litellm is not None:
            super().__init__(message=text, llm_provider="gateway", model=str(lane))
        else:
            super().__init__(text)
        _tell_retry(self, until)


class LaneHeldOut(_BASE_ERROR):
    """A 429 for a walk nothing could answer differently on another try (the gateway's books hold its links out, or their providers refused the call
    outright), with no link back within the hold wait: said at once instead of walked again until the client hangs up."""

    def __init__(self, lane, until, error, answered=None):
        self.lane, self.until = lane, until
        back = ("the earliest known return is %s" % iso(until)) if until else "no return time is known"
        said = ("; the last provider answer: %s" % str(getattr(answered, "message", None) or answered)[:300]) if answered is not None else ""
        text = ("lane %s: no link can take the request now - every link is held out by the gateway (spent, held, marked failing or already "
                "tried) or refused it outright; %s%s; last error: %s" % (lane, back, said, str(getattr(error, "message", None) or error)[:200]))
        if litellm is not None:
            super().__init__(message=text, llm_provider="gateway", model=str(lane))
        else:
            super().__init__(text)
        _tell_retry(self, until)


def _answered(state):
    """The last error a provider answered this request with (`chain_deadline.last_answer`), or None."""
    try:
        import chain_deadline
        return chain_deadline.last_answer(state)
    except Exception:                                        # noqa: BLE001 - the message goes without it
        return None


def request_keeps(kwargs):
    """The deployment ids a reader's request may be answered by (`reader_bar.KEEP` on its metadata), else None: every deployment of its chain."""
    for name in ("litellm_metadata", "metadata"):
        meta = (kwargs or {}).get(name)
        keep = meta.get("fl_reader_keep") if isinstance(meta, dict) else None
        if isinstance(keep, list) and keep:
            return set(str(i) for i in keep)
    return None


def _open_failing(state):
    """`quota_gate.open_failing`: True when the walk held out links marked failing and may be walked once more with them in."""
    try:
        import quota_gate
        return quota_gate.open_failing(state)
    except Exception:                                        # noqa: BLE001 - no reading, no second walk
        return False


def held_wait(kwargs):
    """Seconds a caller may wait for a hold to end when its whole walk was held out: its class's `key_wait` (quota_gate's own reading). 0 without it."""
    try:
        import quota_gate
        return float(quota_gate.key_wait(kwargs))
    except Exception:                                        # noqa: BLE001 - no reading, no wait
        return 0.0


def _lane_lock(alias):
    lock = _LANES.get(alias)
    if lock is None:
        lock = _LANES[alias] = asyncio.Lock()
    return lock


def _spent_now():
    try:
        import quota_gate
        return quota_gate.spent_now(_now())
    except Exception:                                        # noqa: BLE001 - no verdict, nothing is spent
        return {}


async def _walk_again(router, alias, error, state, walked, limit=None, dead=False, hold_wait=0.0, keep=None):
    """Decide what follows a failed walk: sleep to the earliest return (and return), or raise.

    Raises `error` itself when there is nothing to wait for or the wait does not fit, `LaneOutOfQuota` when
    the return is known and past the bound. `limit`: the instant a caller of limited patience stops waiting (`caller_classes`), else the chain's bound alone.
    `dead`: no attempt of the walk could be answered differently by another try (`chain_deadline.live_attempts`); unless every link has a known return,
    it is walked again only after a return that comes within `hold_wait` seconds, else `LaneHeldOut` at once. `keep`: the deployments the request may be
    answered by (`request_keeps`), so a return it names is one of its own links."""
    if getattr(error, "_rig_chain_stop", False) or client_error(error) or walked >= MAX_WALKS:
        raise error
    bound = bound_of(state)
    if bound is None:
        raise error
    if limit is not None:
        bound = min(bound, limit)                            # a class with a short patience: the sleeping ends by then, inside the chain's own bound
    now = _now()
    rows, _far = live_rows(router, alias, now, _spent_now(), keep=keep)
    when, precise = earliest(rows)
    if dead and not precise:
        known = [instant for _id, instant in rows if instant is not None]
        soon = min(known) if known else None
        if soon is None or soon > min(bound, now + max(0.0, hold_wait or 0.0)):
            raise LaneHeldOut(alias, soon, error, _answered(state))
        when = soon                                          # a hold that ends within the caller's hold wait: wait for it, then walk once more
    elif not precise:
        if not rows or not rate_limited(error):
            raise error                                      # a real failure with links left: not capacity
        when = now + BACKOFF[min(walked - 1, len(BACKOFF) - 1)]
        if when > bound:
            raise error
    elif when > bound:
        raise LaneOutOfQuota(alias, when)
    while True:
        delay = when - _now()
        if delay > 0:
            await _sleep(delay + random.uniform(0, JITTER))
        async with _lane_lock(alias):
            now = _now()
            rows_now, _far_now = live_rows(router, alias, now, _spent_now(), keep=keep)
            when_now, precise_now = earliest(rows_now)
            if now + STAGGER > bound:                        # a long queue must not carry a waiter past its bound
                if precise_now and when_now > now:
                    raise LaneOutOfQuota(alias, when_now)
                raise error
            if not precise_now or when_now <= now:
                await _sleep(STAGGER)                        # one released waiter per stagger tick
                return
            when = when_now
            if when > bound:
                raise LaneOutOfQuota(alias, when)


def _dead_record(kwargs, model):
    """The `fl_chain` record of a request none of whose attempts could be answered differently by another try (`chain_deadline.live_attempts` 0), else None."""
    try:
        import chain_deadline
        state = chain_deadline.chain_clock(dict(kwargs, model=model))
        return state if chain_deadline.live_attempts(state) == 0 else None
    except Exception:                                        # noqa: BLE001
        return None


def _install():
    try:
        import room_sticky                                   # noqa: F401  - its wrap goes on FIRST, so this one is the outer: a walk that
    except Exception:                                        # noqa: BLE001  fails is walked again over the whole lane, and each walk
        pass                                                 # starts at the link the room is pinned to (room_sticky.py); absent: no pin
    original = Router.acompletion

    async def acompletion(self, model, messages, stream=False, **kwargs):
        who, state, patience, _t0 = None, None, None, _now()
        try:
            if not stream:
                who = callers.alias_of(kwargs)               # the one reader: proxy-set fields only
                patience = caller_classes.waits(callers.class_policy(kwargs))
                if patience is not None and re.sub(r"-fb\d+$", "", str(model)) not in NO_WAIT_LANES:
                    import chain_deadline
                    state = chain_deadline.chain_clock(dict(kwargs, model=model), create=True)
        except Exception:                                    # noqa: BLE001 - no clock, no wait
            state = None
        if state is None:
            try:
                return await original(self, model, messages, stream=stream, **kwargs)
            except Exception as error:                       # a stream, or a caller that never waits: one more walk only when its marked links were its last resort
                again = _dead_record(kwargs, model)
                if again is None or not _open_failing(again):
                    _refused(model, who, error, 1, _t0)
                    raise
                _say("walked again with its links marked failing: %s, %s - nothing else could take the request" % (model, callers.alias_of(kwargs)))
                return await original(self, model, messages, stream=stream, **kwargs)
        started, walked, limit = _now(), 0, None
        while True:
            walked += 1
            live = chain_deadline.live_attempts(state)
            try:
                answer = await original(self, model, messages, stream=stream, **kwargs)
            except Exception as error:                       # CancelledError is not an Exception: it propagates
                if isinstance(patience, float) and limit is None:
                    limit = _now() + patience                # the first failed walk starts the sleeping a client with a short patience is given
                dead = live is not None and chain_deadline.live_attempts(state) == live
                if dead and _open_failing(state):
                    _say("walked again with its links marked failing: %s, %s - nothing else could take the request" % (model, who))
                    continue
                asleep = _now()
                try:
                    try:
                        await _walk_again(self, str(model), error, state, walked, limit, dead=dead, hold_wait=held_wait(kwargs) if dead else 0.0,
                                          keep=request_keeps(kwargs))
                    finally:                                 # the request's time in our layer, on its spend-log row (`fl_wait.lane`), given up or not
                        chain_deadline.note_wait(kwargs, "lane", _now() - asleep)
                except LaneOutOfQuota as gone:
                    _say("gave up: %s, %s asked %d time(s) over %.0f s - out of quota until %s"
                         % (model, who, walked, _now() - started, iso(gone.until)))
                    raise
                except LaneHeldOut as out:
                    _say("held out: %s, %s after %.1f s and %d walk(s): no attempt could be answered by another try, %s"
                         % (model, who, _now() - started, walked, ("earliest known return %s" % iso(out.until)) if out.until else "no return time known"))
                    raise
                except Exception:
                    if walked > 1:
                        _say("gave up: %s, %s after %.0f s and %d walk(s): %s"
                             % (model, who, _now() - started, walked, type(error).__name__))
                    else:
                        _refused(model, who, error, walked, started)
                    raise
                continue
            if walked > 1:
                _say("waited: %s, %s was answered after %.1f s and %d walk(s)"
                     % (model, who, _now() - started, walked))
            return answer

    if not getattr(original, "_rig_lane_wait", False):
        acompletion._rig_lane_wait = True
        acompletion._rig_wraps = original
        Router.acompletion = acompletion


class LaneWait(CustomLogger):
    """Registered only so the proxy imports this module; the work is the one Router wrap above."""


if Router is not None:
    _install()
    _say("loaded: waits are bounded by min(fl_chain deadline, start + %.0f s) - %.0f s, by class: %s"
         % (CHAIN_SECONDS, MIN_LINK_SECONDS, ", ".join("%s %s" % (c, caller_classes.waits(caller_classes.policy_of(c)) or "never") for c in caller_classes.CLASSES)))

handler = LaneWait()
try:
    import hookstate
    hookstate.loaded("lane_wait")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
