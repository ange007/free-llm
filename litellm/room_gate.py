# -*- coding: utf-8 -*-
"""No room calls a lane whose role says `rooms: false`.

A lane a person's own client calls (`interactive`, owner 2026-10-25: an IDE agent, a browser assistant that hangs up at 60 s) is sized and clocked for
that person: its head is the fastest route above its floor and its demand is the client's. A room is a loop of hundreds of calls; one room on it would
spend the head's allowance and its requests a minute and make the person wait behind it. The orchestrator never offers such a lane to a room, and this callback
is the gateway's half of that rule, modelled on `lead_gate`:

  * a request for a lane (or one of its `-fbN` links) whose role (`lane_roles.role_of`, under the host's policy) says `rooms: false` is refused with a
    403 and a sentence when the caller's class (`callers.class_of`) is `agent` - the class of a room's own key (`AGENT_CALLERS`, default `room-*`);
  * every other caller, and every other lane, is not this gate's business.

Fail-open: an error inside this hook passes the request through (the lane spends no money; a refusal nobody can explain is worse than one room call).
Every refusal is one journal line with the alias and the lane.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (who a request comes from: its caller class)
import lane_roles                                            # noqa: E402  (what a lane is for, `rooms` among it)

try:
    from litellm.integrations.custom_logger import CustomLogger
except Exception:                                            # noqa: BLE001 - tests import this without litellm
    class CustomLogger(object):                              # type: ignore[no-redef]
        pass

try:
    from fastapi import HTTPException
except Exception:                                            # noqa: BLE001
    class HTTPException(Exception):                          # type: ignore[no-redef]
        def __init__(self, status_code=500, detail=None):
            super().__init__(str(detail))
            self.status_code = status_code
            self.detail = detail

ROOM_CLASS = "agent"                                         # `caller_classes`: the class a room's own key is in
LINK = re.compile(r"-fb\d+$")


def _policy():
    """The host's policy (`pool_limits.policy`, re-read at most every few seconds), {} when it cannot be read: the shipped roles then decide."""
    try:
        import pool_limits
        found = pool_limits.policy()
        return found if isinstance(found, dict) else {}
    except Exception:                                        # noqa: BLE001
        return {}


def lane_of(model):
    """`interactive` for `interactive`, `interactive-fb2` and a provider-prefixed `.../interactive`."""
    return LINK.sub("", str(model or "").split("/")[-1])


def decide(model, kwargs, pol=None):
    """`(allowed, why)` for a request for `model` whose call carries `kwargs` (the proxy's metadata: `callers` reads the caller from it)."""
    lane = lane_of(model)
    if lane_roles.role_of(lane, _policy() if pol is None else pol).get("rooms", True):
        return True, ""
    cls = callers.class_of(kwargs)
    if cls != ROOM_CLASS:
        return True, ""
    return False, ("the lane %s is a person's own client lane (role `rooms: false`): a room's key may not call it - call the room's own lane "
                   "(code, strong, ...) instead" % lane)


class RoomGate(CustomLogger):
    """Refuse a room's request for a lane no room may call, before anything else in the callback list sees it."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = str((data or {}).get("model") or "")
        try:
            allowed, why = decide(model, {"metadata": {"user_api_key_auth": user_api_key_dict}})
        except Exception:                                    # noqa: BLE001 - fail open
            return data
        if allowed:
            return data
        alias = str(getattr(user_api_key_dict, "key_alias", None) or "")
        print("room_gate: refused alias=%s model=%s" % (alias[:60], model[:60]))
        raise HTTPException(status_code=403, detail={"error": why})


handler = RoomGate()
try:
    import hookstate
    hookstate.loaded("room_gate")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
