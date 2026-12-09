# -*- coding: utf-8 -*-
"""A provider may ask for a cooldown; how long a deployment stays out is ours to say, and it is seen.

Written after a nineteen-day cooldown nobody could see or override. Measured
on the live gateway (litellm 1.99.0):

  * `Router.deployment_callback_on_failure` picks the cooldown in this order: a deployment's own
    `cooldown_time` > the provider's `retry-after` header > `router_settings.cooldown_time` (60 here).
    Nothing bounds the middle one. On 2026-09-22 at 02:09:46 UTC opencode.ai answered
    `Go usage limit exceeded` with a retry-after of **1,714,455 s** - 02:09:46 + 1,714,455 s is
    2026-10-11 22:24:01 UTC, and the account's monthly window resets at **22:23:59**. So the value is not
    a leak or a unit error: it is, exactly, "come back when the month resets", and the router honoured it
    as a 19.8-day cooldown on four `review` deployments while the file said one minute.
  * Seven days of spend log: `gemini` carried 39 retry values, max **59 s**; every value above 300 s
    (89 of 90 `openai` rows, 82 of 83 router rows) was the subscription's window.
  * The cooldown lives only in this process's memory (no `redis_host` in `router_settings`), no proxy
    endpoint lists it (`grep cooldown` over `proxy/`: only the pre-call internals), and no tool on the
    host read it. `/v1/models` kept advertising `review` throughout.

Two things, both inside the process that owns the state:

  1. **The bound.** `CooldownCache.add_deployment_to_cooldown` is wrapped, once, at class level, so
     every router instance gets it: a requested cooldown longer than `CEILING` is held for `CEILING`
     instead. Shorter requests - Google's `retryDelay`, the router's own 60 s - are untouched, so the
     provider's word is still honoured where it is a throttle. 900 s is 15x the largest throttle
     measured, shorter than the 70-minute `wait_for_lane` bound (so a waiting room can see a lane come
     back), and the same order as the cadence of the tools that own a quota decision (`model-refusals`
     every 10 min, `quota-watch` every few). A quota whose reset time we know is held by its owner
     (`quota_gate` pauses the provider until the window's reset, read from quota-state.json) - a decision with a
     reason and an end, rather than a silent black hole in a cache.
     Not hammering is kept: after a bounded cooldown ends the router still needs
     `RateLimitErrorAllowedFails` (12) refusals inside a minute before it cools the deployment again,
     so the worst case is ~13 instant 429s per deployment per 15 minutes, and the refusals are free.
  2. **The reader.** Every cooldown set, and a throttled refresh from the pre-call hook, publishes the
     router's own active list (`cooldown_cache.get_active_cooldowns`, the router asked rather than
     guessed) to `SNAPSHOT`, with what the provider asked, what was held, and the size of every model
     group - which is what lets `model-cooldowns` say "every deployment of this lane is out". The file
     names the pid that wrote it; a reader that finds another pid knows the router restarted and that
     an in-memory cooldown list did not survive it.
"""
import io
import json
import os
import sys
import threading
import time

from litellm.integrations.custom_logger import CustomLogger
from litellm.router_utils import cooldown_cache as _cooldown_cache

for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import gateway_store                                               # noqa: E402  (the one door to every JSON store: atomic write)

CEILING = float(gateway_store.legacy_env("FREE_LLM_COOLDOWN_CEILING", "900"))
SNAPSHOT = gateway_store.legacy_env("FREE_LLM_COOLDOWN_SNAPSHOT", "/run/litellm/cooldowns.json")
REFRESH_SECONDS = 30.0
RECENT_MAX = 50

LOADED_AT = time.time()
_lock = threading.RLock()
_asked = {}          # model_id -> what the provider asked, what we held, when
_recent = []         # the last RECENT_MAX clamps, kept after they expire: the evidence outlives the cooldown
_last_refresh = [0.0]


def _say(text):
    try:
        sys.stderr.write("cooldown_bound: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _router():
    try:
        from litellm.proxy.proxy_server import llm_router
        return llm_router
    except Exception:                                             # noqa: BLE001
        return None


def _host(api_base):
    text = str(api_base or "")
    if "://" in text:
        text = text.split("://", 1)[1]
    return text.split("/", 1)[0]


def _describe(router, model_id):
    """(model_name, model, api host) of a deployment, or blanks when the router cannot say."""
    try:
        deployment = router.get_deployment(model_id=model_id) if router is not None else None
    except Exception:                                             # noqa: BLE001
        deployment = None
    if deployment is None:
        return "", "", ""
    try:
        params = deployment.litellm_params
        return (str(deployment.model_name or ""), str(getattr(params, "model", "") or ""),
                _host(getattr(params, "api_base", "")))
    except Exception:                                             # noqa: BLE001
        return "", "", ""


def publish(router=None):
    """Write the router's own active cooldown list. Never raises."""
    try:
        router = router if router is not None else _router()
        groups, ids = {}, []
        if router is not None:
            for deployment in list(getattr(router, "model_list", None) or []):
                name = str(deployment.get("model_name") or "")
                model_id = str((deployment.get("model_info") or {}).get("id") or "")
                if name and model_id:
                    groups[name] = groups.get(name, 0) + 1
                    ids.append(model_id)
        active = []
        if router is not None and ids:
            now = time.time()
            for model_id, value in router.cooldown_cache.get_active_cooldowns(ids, None):
                since = float(value.get("timestamp") or 0)
                held = float(value.get("cooldown_time") or 0)
                name, model, host = _describe(router, model_id)
                with _lock:
                    asked = dict(_asked.get(model_id) or {})
                active.append({
                    "id": model_id, "model_name": name, "model": model, "api_host": host,
                    "since": round(since, 1), "held": held, "until": round(since + held, 1),
                    "remaining": round(max(0.0, since + held - now), 1),
                    "asked": asked.get("asked", held), "clamped": bool(asked.get("clamped")),
                    "status": str(value.get("status_code") or ""),
                    "reason": str(value.get("exception_received") or "")[:160],
                })
        with _lock:
            recent = list(_recent)
        body = {"version": 1, "pid": os.getpid(), "loaded": round(LOADED_AT, 1),
                "written": round(time.time(), 1), "ceiling": CEILING,
                "router": router is not None, "groups": groups,
                "cooldowns": sorted(active, key=lambda row: (row["model_name"], row["id"])),
                "clamped_recent": recent}
        gateway_store.write_json(SNAPSHOT, body)
        _last_refresh[0] = time.time()
    except Exception as error:                                    # noqa: BLE001
        _say("the snapshot was not written: %s" % str(error)[:120])


_original = _cooldown_cache.CooldownCache.add_deployment_to_cooldown


def _bounded(self, model_id, original_exception, exception_status, cooldown_time):
    asked = cooldown_time if cooldown_time is not None else self.default_cooldown_time
    try:
        asked_seconds = float(asked)
    except (TypeError, ValueError):
        asked_seconds = None
    held = asked
    clamped = asked_seconds is not None and asked_seconds > CEILING
    if clamped:
        held = CEILING
    result = _original(self, model_id=model_id, original_exception=original_exception,
                       exception_status=exception_status, cooldown_time=held)
    try:
        router = _router()
        name, model, host = _describe(router, model_id)
        event = {"id": model_id, "model_name": name, "model": model, "api_host": host,
                 "at": round(time.time(), 1), "asked": asked_seconds, "held": float(held),
                 "clamped": clamped, "status": str(exception_status),
                 "reason": str(original_exception)[:160]}
        with _lock:
            _asked[model_id] = event
            if clamped:
                _recent.append(event)
                del _recent[:-RECENT_MAX]
        if clamped:
            _say("held %s (%s, %s) for %.0f s; the provider asked %.0f s (%.1f d) - %s"
                 % (name or "?", model or "?", model_id[:12], CEILING, asked_seconds,
                    asked_seconds / 86400.0, str(original_exception).replace("\n", " ")[:120]))
        publish(router)
    except Exception as error:                                    # noqa: BLE001 - the bound already applied
        _say("recording a cooldown failed: %s" % str(error)[:120])
    return result


_bounded._rig_bound = True
if not getattr(_original, "_rig_bound", False):
    _cooldown_cache.CooldownCache.add_deployment_to_cooldown = _bounded
try:
    import hookstate
    hookstate.patch("cooldown_bound", "cooldown ceiling", "applied")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass


class CooldownBound(CustomLogger):
    """Keeps the snapshot fresh while there is traffic; the bound itself needs no hook."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if time.time() - _last_refresh[0] >= REFRESH_SECONDS:
            publish()
        return data


handler = CooldownBound()
try:
    import hookstate
    hookstate.loaded("cooldown_bound")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
publish(None)
_say("loaded: cooldowns longer than %.0f s are held for %.0f s; snapshot %s" % (CEILING, CEILING, SNAPSHOT))
