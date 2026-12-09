# -*- coding: utf-8 -*-
"""A room keeps talking to the model that holds its prompt cache, unless that model fails.

A room is one long tool-using conversation that re-sends 30-47k tokens a step, and the provider answers most of them from the
prefix it cached for the model that served the last step. The router chooses a model per request, so on a lane (a group whose
fallbacks are further groups) the room moved between models with no failure at all, and each move restarted the cache. Measured in
the spend log of one gateway (litellm 1.99.0), 7 days to 2026-10-19, successful calls of the five room lanes: of 21,895 calls that
followed another call of the same room within ten minutes, 3,970 (18%) were served by a different model - 72 with a failure row
between the two, 1,448 by a fallback link, 2,450 by the lane's own group (mostly the return from a fallback to the head) - and the
cache read after such a switch was 8 to 34 points below the read after a call on the same model, by lane; 75% of the switches were
a bounce, A to B and back to A within three calls. A lane's weight-0 standby copy was one cause (the planner writes one again where a
lane's head has a twin on another allowance: measured 2026-10-20, `code` and `review` carry a `gemini` copy and `plan` an `openrouter` one at
weight 0, and an answer from it was read as the head answering, so the pin never saw a fall); the rest is the walk itself: a head that hangs or answers 429 every other request sends that request down the chain, and the next request starts at the
head again.

What this does. ONE class-level wrap, `Router.acompletion` - the proxy calls it once per chat request (the same seam `lane_wait`
wraps; `lane_wait` imports this module first so that its wrap is the OUTER one: when a walk fails it is walked again over the whole
lane, and each walk starts here). For a caller whose class is sticky (`caller_classes`: `agent`, the key a room presents, and `client`), a non-streaming request to a lane whose fallbacks are all links of that lane (`<lane>-fbN`):

  * the pin of (caller, lane) is the group of the lane's chain that holds the caller's prompt cache: the lane group itself (its head)
    or a link. A request with a pin on a link starts at that link, with the rest of the chain, the head first, as its fallbacks (also
    as its context-window and content-policy fallbacks: the pinned link may have a smaller window than the head), through the
    router's own per-request lists. A link that is cooling or spent is not offered by the router, so a pinned link that is down costs
    no time: the request goes down the chain at once;
  * a call answered by a group other than the pin is a FALL, and so is a call answered by a STANDBY: a deployment whose `litellm_params.weight`
    is 0 inside a group that holds another that is not (the router picks it only when the others are cooling or failed this request, and it
    is another model, so the cache of the pinned one is not on it). One fall changes nothing (the provider's cache for the pinned group is
    still warm and it may answer the very next request). After `FALL_LIMIT` falls among the last `FALL_WINDOW` answers (three in a row,
    or every other request) the pin moves to the fallen answer closest to the head: the pin follows the model that is answering;
  * the first answer of a caller pins the lane head when the head answered. When a link answered (the head failed that once) the pin is
    still the head, with that one fall counted: one sample is not a reason to leave the head for good;
  * a pin on a link is released `RETURN_SECONDS` after it was set, so a room does not stay on a fallback for good once the head is back:
    it becomes a head pin that already carries `FALL_LIMIT - 1` falls, so the next request goes through the lane as before and one more
    fall (the head still failing) puts it back on the link that answers. The cost is a cold call per interval when the head is back,
    and one failed attempt per interval, not one per request, when it is not;
  * a pin whose request failed altogether while it started at a link is released at once: the next request goes through the lane;
  * a pin idle for `IDLE_SECONDS` is released: a provider's prompt cache does not outlive about ten minutes of silence, so there is
    nothing left to protect (`cache_share.GAP_MINUTES` measures the same ten minutes);
  * a pin whose deployment is no longer in its group (the planner rewrote the config), or whose group left the chain, is released.

Which group answered is read from the answer itself (`_hidden_params["model_id"]`, the deployment id the router chose), matched to the
groups of the lane's chain. Nothing here names a provider or a model. Pins are in memory: a restart forgets them, and the next answer
pins again - the lane's head, which is where an unpinned request goes anyway.

What it does not do. A stream (the room's SDK does not stream) is neither pinned nor read. A request that names its own `fallbacks` or
`specific_deployment`, a request to a link directly (`code-fb2`), a lane with no fallbacks or whose fallbacks include another lane, a
key with no alias (the master key), a key the host did not list and any error while deciding are passed through unchanged. Two
deployments of ONE group (a head and its weight-0 standby) are one pin - the router's weights decide between them, as before - but an
answer from the standby is counted as a fall, so a head that keeps failing over to its copy moves the pin to the link that answers like any
other failing head (a pin whose falls are all standby answers has no other group to move to and stays where it is).

A room's HOME (`room_start`, 2026-11-03). A new room of the `agent` class on a lane the policy's `room_start:` covers does not start on the head
by default: it starts on the link of the lane's fit set (the rows the planner wrote a `model_info.room_start` weight on, less what is held right
now - a router cooldown, a quota hold, a failing mark) that a weighted rendezvous hash of its key picks (`room_start.pick`), and that link is the
pin's HOME. Every rule above that came back to the head comes back to the home instead: the first answer pins the home (a link answering first
leaves the home pinned with that fall counted), a pin on another link returns to the home after `RETURN_SECONDS`, three falls move the pin to the
fallen answer nearest the home in the order the request walks (the home, then the chain head first), and a request that started at a link other
than the home and failed altogether releases the pin, so the next one starts at the home again. A pin whose home has left the fit set is released
and the room picks again from the set as it is. A room with no fit set, a client, a lane the policy does not cover and the mode `off` have the
lane's head as their home: everything above, as it was. Each request the rule covers carries `spend_logs_metadata.fl_room_start` (the mode, the
home and its model, the group the request started at, the size of the fit set, whether this was the room's first call, and under `thompson` the draw
of the link it picked - the home, or in shadow the link it would have picked): the A/B is read from it.

A READER's request (`reader_bar`, 2026-11-04). A request whose spend-log metadata asks for a reader (`reader`: models to leave out, a rating bar)
walks only the groups of its chain that hold a deployment that reads: its pin, its home and its start are chosen among them (the first of them when
none of those reads), and this module's deployment filter keeps only the deployments that read inside them. A chain with none that reads stands as
it is (fail open). Everything above, as it was, for a request that asks for none.

Journal: one `room_sticky: ...` line when a pin moves to a link or a pin on a link is released; never one per request.
"""
import collections
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (which key aliases a host lets through, and its numbers)
import caller_classes                                         # noqa: E402  (which classes are kept on a link)
import lane_chain                                            # noqa: E402  (a lane and the groups its fallbacks reach)
import reader_bar                                            # noqa: E402  (a reader's request: the groups and deployments that may answer it)
import room_start                                            # noqa: E402  (which link a new room starts on: the policy, the pick)

try:
    from litellm.integrations.custom_logger import CustomLogger
    from litellm.router import Router
except Exception:                                            # noqa: BLE001 - tests import the pure helpers without litellm
    Router = None

    class CustomLogger(object):                              # type: ignore[no-redef]
        pass

# Settings, read at each request (the environment, then the host's hooks.env: a change needs no restart).
# Seconds a pin may sit unused (a provider's cache is gone after about ten minutes of silence).
IDLE_SETTING, IDLE_SECONDS = "ROOM_STICKY_IDLE_SECONDS", 600.0
# Seconds after which a pin on a link that is not the lane's head is released, so the head is tried again.
RETURN_SETTING, RETURN_SECONDS = "ROOM_STICKY_RETURN_SECONDS", 900.0
# The pin moves after this many falls among the last FALL_WINDOW answers.
FALL_SETTING, FALL_LIMIT = "ROOM_STICKY_FALLS", 3
FALL_WINDOW = 6
MAX_PINS = 4096                        # callers remembered; the least recently used is forgotten first
_RETURNING = ""                        # the answer a head pin that has just come back from a link carries in place of the falls it inherits
_STANDBY = "(standby)"                 # the group an answer from a weight-0 copy is filed under: no group of the chain, so a fall that names nowhere to go

_now = time.time
_PINS = collections.OrderedDict()      # (key alias, lane) -> {"group", "id", "since", "seen", "home", "answers": deque of (group, deployment id)}


def _say(text):
    try:
        sys.stderr.write("room_sticky: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                        # noqa: BLE001 - never break a request
        pass


def _number(setting, default):
    """A host's number under `setting`, else `default`; a value that is not a positive number is the default."""
    try:
        words = callers.patterns(setting, "")
        value = float(words[0]) if words else float(default)
        return value if value > 0 else float(default)
    except Exception:                                        # noqa: BLE001
        return float(default)


def _deployments(router, group):
    return [d for d in (router.get_model_list(model_name=group) or []) if isinstance(d, dict)]


def _id_of(deployment):
    return str((deployment.get("model_info") or {}).get("id") or "")


def group_of(router, chain, model_id):
    """The group of `chain` that holds deployment `model_id`, or None."""
    if not model_id:
        return None
    for group in chain:
        if any(_id_of(d) == str(model_id) for d in _deployments(router, group)):
            return group
    return None


def _model_of(router, group, model_id):
    """The model string of deployment `model_id` in `group`, for the journal only; "?" when it cannot be found."""
    for deployment in _deployments(router, group):
        if _id_of(deployment) == str(model_id):
            return str((deployment.get("litellm_params") or {}).get("model") or "?")
    return "?"


def _weight_of(deployment):
    """The router weight written on a deployment (`litellm_params.weight`), or None when it carries none (the router's default, 1)."""
    try:
        value = (deployment.get("litellm_params") or {}).get("weight")
        return None if value is None or isinstance(value, bool) else float(value)
    except (AttributeError, TypeError, ValueError):
        return None


def is_standby(router, group, model_id):
    """True when deployment `model_id` of `group` has weight 0 and the group holds another that has not: a standby copy, answering only because the
    others did not. A group of nothing but weight-0 deployments has no standby (the router has no better choice there, so that answer is the group's)."""
    peers = _deployments(router, group)
    mine = next((d for d in peers if _id_of(d) == str(model_id)), None)
    if mine is None or _weight_of(mine) is None or _weight_of(mine) > 0:
        return False
    return any(_id_of(d) != str(model_id) and (_weight_of(d) is None or _weight_of(d) > 0) for d in peers)


def _still_there(router, pin):
    """The pinned deployment is still in its group (a planner write may have replaced it)."""
    return not pin.get("id") or group_of(router, [pin["group"]], pin["id"]) is not None


def _new_pin(group, model_id, now, answers=(), home=None):
    """A pin on `group`; `home` is the link the room came back to (`room_start`), the pinned group when none is said."""
    return {"group": group, "id": model_id, "since": now, "seen": now, "home": home or group,
            "answers": collections.deque(answers, maxlen=FALL_WINDOW)}


def _home_of(pin, lane):
    return pin.get("home") or lane


def _falls(pin):
    return [answer for answer in pin["answers"] if answer[0] != pin["group"]]


def _release(key, lane, pin, why):
    _PINS.pop(key, None)
    if pin["group"] != lane or _home_of(pin, lane) != lane:
        _say("%s on %s released from %s (%s)" % (key[0], lane, pin["group"], why))


# ---- a new room's home (`room_start`) ------------------------------------------------------------------------------------------------------------------
def _policy():
    """The host's policy (`pool_limits.policy`, re-read every few seconds), {} when it cannot be read: then nothing is spread."""
    try:
        import pool_limits
        found = pool_limits.policy()
        return found if isinstance(found, dict) else {}
    except Exception:                                        # noqa: BLE001
        return {}


def _start_weights(group, model):
    """`{mode: weight}` the planner wrote on the row `(group, model)` (`live_timeout.start_weights`: config.yaml at call time, a row marked failing has none)."""
    try:
        import live_timeout
        return live_timeout.start_weights(group, model)
    except Exception:                                        # noqa: BLE001 - no weight: not a start
        return {}


def _cooling(router, ids):
    """The deployment ids of `ids` the router has in a cooldown now."""
    try:
        return {str(model_id) for model_id, _info in (router.cooldown_cache.get_active_cooldowns([i for i in ids if i], None) or [])}
    except Exception:                                        # noqa: BLE001 - unreadable: nobody is known to cool
        return set()


def _held(deployment, now):
    """True when the quota gate holds `deployment` now (`quota_gate.keep` over this process's own verdict, re-read every few seconds)."""
    try:
        import quota_gate
        spent = quota_gate.handler._verdict()
        return bool(spent) and not quota_gate.keep(deployment, spent, now)
    except Exception:                                        # noqa: BLE001 - no verdict, nothing held
        return False


def fit_rows(router, chain, by, now):
    """{group: weights} of the groups of `chain` a new room may start on, by the weights of mode `by`: the planner's fit set (its rows' `room_start`
    weights, `room_start.weights_of`) less what is held right now - a deployment in a router cooldown, one the quota gate holds, a row marked failing
    (no weight is read for it). A group's weights are its best deployment's by `by`; a weight-0 standby copy is not the group's (`is_standby`)."""
    out = {}
    for group in chain:
        deployments = [d for d in _deployments(router, group) if not is_standby(router, group, _id_of(d))]
        cooling = _cooling(router, [_id_of(d) for d in deployments])
        best = None
        for deployment in deployments:
            weights = _start_weights(group, str((deployment.get("litellm_params") or {}).get("model") or ""))
            weight = weights.get(by)
            if weight and _id_of(deployment) not in cooling and not _held(deployment, now) and (best is None or float(weight) > best[by]):
                best = weights
        if best is not None:
            out[group] = best
    return out


def fit_set(router, chain, by, now):
    """{group: weight} of `fit_rows` by mode `by`."""
    return {group: float(weights[by]) for group, weights in fit_rows(router, chain, by, now).items()}


def _pick_by(key, by, rows):
    """`(home, draw)` of room `key` over `rows` (`fit_rows` by `by`): the Thompson pick and its draw, or the weighted rendezvous pick and no draw."""
    if by == "thompson":
        return room_start.thompson_pick(key, rows)
    return room_start.pick(key, {group: float(weights[by]) for group, weights in rows.items()}), None


def start_plan(router, lane, chain, alias, cls, now):
    """`{"mode", "fit", "home", "shadow", "draw"}` for a request the room-start rule covers (the `agent` class, a lane of `room_start.lanes`, a policy
    that spreads), else None. `home` is the link a room of no pin starts on: the pick over the fit set, the lane's head when the set is empty (the mode
    `off` has none); `shadow` the link the mode's own weights would have picked while it is shadow (`outcome`, `thompson`), else None; `draw` the
    Thompson draw of the link it picked (the home when applied, the shadow pick in shadow), else None."""
    if cls != room_start.AGENT:
        return None
    pol = _policy()
    if not room_start.covers(lane, pol):
        return None
    mode = room_start.mode_for(alias, pol)
    by = room_start.picks_by(mode, pol)
    rows = fit_rows(router, chain, by, now) if by else {}
    key = room_start.room_key(alias, lane)
    home, sample = _pick_by(key, by, rows) if rows else (None, None)
    shadow = None
    if mode in room_start.SHADOWED and by != mode:
        shadow, sample = _pick_by(key, mode, fit_rows(router, chain, mode, now))
        shadow = shadow or lane
    return {"mode": mode, "fit": {group: float(weights[by]) for group, weights in rows.items()}, "home": home or lane, "shadow": shadow, "draw": sample}


def pinned_group(router, lane, chain, key, now, plan=None):
    """The group a request of `key` on `lane` should start at: its live pin's group (the lane itself for a head pin), or None (no pin).
    An expired pin is released here, and so is one whose home is no longer a room start (`plan`: this request's `start_plan`; None: the rule does
    not cover it, and every home is the lane's head); a pin on a link that is not its home and has been held `RETURN_SECONDS` becomes a pin on the
    home carrying the falls it needs to go back to the link at the next one."""
    pin = _PINS.get(key)
    if pin is None:
        return None
    home = _home_of(pin, lane)
    why = None
    if now - pin["seen"] > _number(IDLE_SETTING, IDLE_SECONDS):
        why = "idle"
    elif pin["group"] not in chain:
        why = "left the chain"
    elif not _still_there(router, pin):
        why = "its deployment was replaced"
    elif home != lane and (plan is None or home not in plan["fit"]):
        why = "its home %s is no longer a room start" % home
    elif home == lane and plan is not None and plan["fit"] and lane not in plan["fit"]:
        why = "the head is no longer a room start"
    if why is not None:
        _release(key, lane, pin, why)
        return None
    if pin["group"] != home and now - pin["since"] > _number(RETURN_SETTING, RETURN_SECONDS):
        _say("%s on %s released from %s (back to %s after %.0f s)" % (key[0], lane, pin["group"], "the head" if home == lane else "its home " + home, now - pin["since"]))
        _PINS[key] = _new_pin(home, None, now, [(_RETURNING, None)] * max(0, int(_number(FALL_SETTING, FALL_LIMIT)) - 1), home=home)
        return home
    return pin["group"]


def learn(router, lane, chain, key, answer, now, home=None):
    """Read which group answered and move the caller's pin accordingly (see the module's account of falls). `home`: the link a NEW pin comes back to
    (`start_plan`), the lane's head when None; a pin keeps the home it was made with."""
    hidden = getattr(answer, "_hidden_params", None)
    model_id = hidden.get("model_id") if isinstance(hidden, dict) else None
    answered = group_of(router, chain, model_id)
    if answered is None:
        return
    if is_standby(router, answered, model_id):
        answered = _STANDBY                                          # the weight-0 copy answered, not the group's own: a fall
    pin = _PINS.get(key)
    if pin is None:
        # the home answered: pinned. Another link answered (the home failed this once): the home is still the pin, with that fall counted
        home = home or lane
        _PINS[key] = _new_pin(home, model_id if answered == home else None, now, [] if answered == home else [(answered, model_id)], home=home)
    else:
        home = _home_of(pin, lane)
        pin["seen"] = now
        pin["answers"].append((answered, model_id))
        fallen = _falls(pin)
        if len(fallen) >= int(_number(FALL_SETTING, FALL_LIMIT)):
            real = [a for a in fallen if a[0] in chain]              # the answers that name a group, not the falls a returning pin inherits
            if real:
                walk = [home] + [group for group in chain if group != home]     # the order a request of this room walks: its home, then the chain head first
                target = min(real, key=lambda a: walk.index(a[0]))
                if target[0] != home:
                    _say("%s on %s moved from %s to %s (%s) after %d falls in %d answers"
                         % (key[0], lane, pin["group"], target[0], _model_of(router, target[0], target[1]), len(fallen), len(pin["answers"])))
                _PINS[key] = _new_pin(target[0], target[1], now, home=home)
        elif answered == pin["group"]:
            pin["id"] = model_id
            if any(a[0] == _RETURNING for a in pin["answers"]):          # the home answered: the falls it inherited were not its own
                pin["answers"] = collections.deque((a for a in pin["answers"] if a[0] != _RETURNING), maxlen=FALL_WINDOW)
    _PINS.move_to_end(key)
    while len(_PINS) > MAX_PINS:
        _PINS.popitem(last=False)


def _reader_plan(router, chain, kwargs):
    """`reader_bar.plan` for the request (the groups of `chain` that hold a reader it asked for), None when it asks none or on any error."""
    try:
        return reader_bar.plan(router, chain, kwargs)
    except Exception:                                        # noqa: BLE001 - no reading of the ask: the request goes as it came
        return None


def route_reading(router, model, stream, kwargs, now):
    """`route` and the reader plan of the request (`reader_bar.plan`, None when it asks for no reader): `(key, lane, chain, start, plan, reader)`.
    A request that asks for a reader and whose chain holds one walks only the groups that read - the pin, the home and the start are chosen among
    them, its first group when none of those reads; with none that reads, the chain stands (`reader["open"]`)."""
    if stream or "fallbacks" in kwargs or kwargs.get("specific_deployment"):
        return None
    alias = callers.alias_of(kwargs)                         # the same reader every per-caller module uses
    lane = str(model)
    policy = callers.class_policy(kwargs) if alias else None
    if not alias or not policy["sticky"] or lane_chain.lane_of(lane) != lane:
        return None
    chain = lane_chain.chain_of(router, lane)
    if len(chain) < 2 or any(lane_chain.lane_of(group) != lane for group in chain):
        return None                                          # nothing to choose between, or a chain that reaches another lane
    key = (alias, lane)
    reader = _reader_plan(router, chain, kwargs)
    if reader is not None and not reader["open"]:
        chain = reader["groups"]                             # a pin or a home outside it is released or passed over below
    plan = start_plan(router, lane, chain, alias, policy.get("class"), now)
    start = pinned_group(router, lane, chain, key, now, plan)
    if start is None:
        start = plan["home"] if plan else lane
    if start not in chain:
        start = chain[0]                                     # the lane's head does not read: the first group that does
    return key, lane, chain, (start if start != lane else None), plan, reader


def route(router, model, stream, kwargs, now):
    """`(key, lane, chain, start, plan)` for a request this module acts on, else None. `start` is the group to ask first (None: the lane); `plan` the
    room-start plan (`start_plan`), None when that rule does not cover the request."""
    act = route_reading(router, model, stream, kwargs, now)
    return None if act is None else act[:5]


def decide(router, model, stream, kwargs, now):
    """`(key, lane, chain, start)` for a request this module acts on, else None (`route` without the room-start plan: the shape callers have read since
    2026-10-19). `start` is the group to ask first (None: the lane)."""
    act = route(router, model, stream, kwargs, now)
    return None if act is None else act[:4]


def _group_model(router, group):
    """The model string of a group's own deployment (not a standby), for the request's record; "" when it holds none."""
    for deployment in _deployments(router, group):
        if not is_standby(router, group, _id_of(deployment)):
            return str((deployment.get("litellm_params") or {}).get("model") or "")
    return ""


def stamp(router, kwargs, lane, start, plan, first):
    """Put the room-start record on the request's spend-log row (`spend_logs_metadata.fl_room_start`): the mode, the home and its model, the group the
    request started at, how many links the fit set had, whether the room had no pin before this call (its first call, or the first after an idle
    release), the mode's own pick while it is shadow, and the Thompson draw of the link it picked (`draw`). A request with no metadata dict gets none
    (no argument is invented for it)."""
    for name in ("litellm_metadata", "metadata"):
        meta = kwargs.get(name)
        if isinstance(meta, dict):
            break
    else:
        return
    tag = meta.get("spend_logs_metadata")
    if not isinstance(tag, dict):
        tag = meta["spend_logs_metadata"] = {}
    record = {"mode": plan["mode"], "home": plan["home"], "home_model": _group_model(router, plan["home"]), "start": start or lane,
              "fit": len(plan["fit"]), "first": bool(first)}
    if plan.get("shadow"):
        record.update(shadow=plan["shadow"], shadow_model=_group_model(router, plan["shadow"]))
    if plan.get("draw") is not None:
        record["draw"] = round(float(plan["draw"]), 4)
    tag[room_start.STAMP] = record


def _window_of(router, group):
    """The largest `model_info.max_input_tokens` the router's deployments of `group` declare, else None."""
    best = None
    for item in getattr(router, "model_list", None) or []:
        if isinstance(item, dict) and str(item.get("model_name")) == group:
            window = (item.get("model_info") or {}).get("max_input_tokens")
            if isinstance(window, int) and not isinstance(window, bool) and window > 0:
                best = max(best or 0, window)
    return best


def context_rest(router, chain, start):
    """`context_window_fallbacks` for a request this module starts at `start`: the groups of the WHOLE chain, before `start` too, whose declared window
    is larger than `start`'s (a link whose window is not declared stays, as in the planner's entry). Chains are ordered by rating, not by window, so a
    small link late in the chain has its way out in the head; the router's own entry for `start` is not used - it may be the tail only. A prompt too long
    for the window it was started at must not walk on to a link with the same or a smaller one: with none larger the list is empty and it ends at once.
    `start`'s own window not declared: the whole rest of the chain, as before."""
    own = _window_of(router, start)
    rest = [group for group in chain if group != start]
    if own is not None:
        rest = [group for group in rest if (_window_of(router, group) or own + 1) > own]
    return [{start: rest}] if rest else []


def failed_start(key, lane, start):
    """A request that started at `start` (a link, not the lane) failed altogether: a pin sitting there is released, so the next request starts at the
    room's home - unless `start` IS the home, which then stays the pin as a head pin does when a request through the lane fails."""
    pin = _PINS.get(key)
    if pin is not None and pin["group"] == start and start != _home_of(pin, lane):
        _release(key, lane, pin, "a request started there and failed altogether")


def _mark_pinned(kwargs):
    """Say on the request's own metadata dict that the room has a pin (`fl_pinned`); a request with no such dict gets none (no argument is invented for it)."""
    for name in ("litellm_metadata", "metadata"):
        meta = kwargs.get(name)
        if isinstance(meta, dict):
            meta["fl_pinned"] = True
            return


def _install():
    original = Router.acompletion

    async def acompletion(self, model, messages, stream=False, **kwargs):
        try:
            act = route_reading(self, model, stream, kwargs, _now())
        except Exception:                                    # noqa: BLE001 - no decision, no pin: the request goes as it came
            act = None
        if act is None:
            return await original(self, model, messages, stream=stream, **kwargs)
        key, lane, chain, start, plan, reader = act
        if key in _PINS:
            _mark_pinned(kwargs)                             # the quota gate never makes a pinned call the probe of a held link (`quota_gate.failing_filter`)
        if plan is not None:
            try:
                stamp(self, kwargs, lane, start, plan, key not in _PINS)
            except Exception:                                # noqa: BLE001 - a record is never worth a request
                pass
        if reader is not None:
            try:
                reader_bar.mark(kwargs, reader, key[0], lane)
            except Exception:                                # noqa: BLE001
                pass
            if not reader["open"] and start is None:
                start = lane                                 # the lane reads: still its own walk, over the groups that read only
        if start is None:
            answer = await original(self, model, messages, stream=stream, **kwargs)
        else:
            rest = [{start: [group for group in chain if group != start]}]
            try:
                answer = await original(self, start, messages, stream=stream,
                                        **dict(kwargs, fallbacks=rest, context_window_fallbacks=context_rest(self, chain, start), content_policy_fallbacks=rest))
            except Exception:
                if start != lane:                            # a reader's own walk from the head fails as a walk through the lane does
                    failed_start(key, lane, start)
                raise
        try:
            learn(self, lane, chain, key, answer, _now(), home=plan["home"] if plan else None)
        except Exception:                                    # noqa: BLE001 - a pin that could not be read is no pin
            pass
        return answer

    layer = original                                         # wrapped already, under or beside another wrap (`_rig_wraps` is its inner)?
    while layer is not None and not getattr(layer, "_rig_room_sticky", False):
        layer = getattr(layer, "_rig_wraps", None)
    if layer is None:
        acompletion._rig_room_sticky = True
        acompletion._rig_wraps = original
        Router.acompletion = acompletion


class RoomSticky(CustomLogger):
    """Registered so the proxy imports this module; the work is the one Router wrap above, and the one filter a reader's request needs: inside the
    groups it walks, only the deployments that read (`reader_bar.kept`)."""

    async def async_filter_deployments(self, model, healthy_deployments, messages, request_kwargs=None, parent_otel_span=None):
        try:
            return reader_bar.kept(healthy_deployments, request_kwargs)
        except Exception:                                    # noqa: BLE001 - never remove on an error
            return healthy_deployments


if Router is not None:
    _install()
    _start_said = room_start.settings(_policy())
    _say("loaded: sticky classes %s, idle %.0f s, head retried after %.0f s, a pin moves after %d falls in %d answers; a new agent room starts by `room_start` %s%s"
         % (",".join(c for c in caller_classes.CLASSES if caller_classes.policy_of(c)["sticky"]) or "(none: off)", _number(IDLE_SETTING, IDLE_SECONDS), _number(RETURN_SETTING, RETURN_SECONDS),
            int(_number(FALL_SETTING, FALL_LIMIT)), FALL_WINDOW, _start_said["mode"], " (A/B %s)" % "/".join(_start_said["ab"]) if _start_said["ab"] else ""))

handler = RoomSticky()
try:
    import hookstate
    hookstate.loaded("room_sticky")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
