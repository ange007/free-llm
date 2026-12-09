# -*- coding: utf-8 -*-
"""Only the worker ladder's key may call the `last-chance` lane (paid money is
spent only by an explicit last rung).

`last-chance` is the queue of pay-as-you-go providers the owner marked on the panel. It is spent by one
caller: a room the ladder has moved to its last rung after the free rungs failed. The ladder does that with
`dispatch.switch_profile`, which puts the last-chance key kept in the room client's profile on the room.
This callback is the gateway's half of that contract:

  * a request for `last-chance` (or `last-chance-fbN`) is admitted when the caller's key alias is
    that of the last-chance key and refused with a 403 and a sentence otherwise - a room key, the bridge's shared
    key, the master key and a key with no alias are all "otherwise";
  * that key may call nothing but `last-chance`.

Why a key and not a header or a flag in the request: the ladder runs in the bridge container, which holds
no management token and cannot edit a room's key (the caller's hand-over code says so at length), and the clean
round that follows a lane switch runs on the shared key. A key kept in the room client's profile store is the one
thing both processes can already hand to a room, and it carries a money cap of its own
(`max_budget`/`budget_duration`, set by `last-chance-key`).

Fail-closed. Unlike `strip_thinking`, whose failures return the payload untouched, an error inside this hook
REFUSES a `last-chance` request: the lane spends money, and "could not decide" is not a yes. Requests for
any other lane are passed through whatever happens here.

Every refusal is one line in the journal and one JSON line in `LAST_CHANCE_LOG`
(default /var/lib/litellm/last-chance-refusals.jsonl) with the alias, the model and the room the caller
named in `x-litellm-spend-logs-metadata` (a claim, not an identity). Every admitted call is one journal
line as well: this is the only place that sees each spend of the queue.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import last_chance                                          # noqa: E402
import gateway_store                                         # noqa: E402  (the one door to every store, the append-only logs too)

try:
    from litellm.integrations.custom_logger import CustomLogger
except Exception:                                           # noqa: BLE001 - tests import this without litellm
    class CustomLogger(object):                             # type: ignore[no-redef]
        pass

try:
    from fastapi import HTTPException
except Exception:                                           # noqa: BLE001
    class HTTPException(Exception):                         # type: ignore[no-redef]
        def __init__(self, status_code=500, detail=None):
            super().__init__(str(detail))
            self.status_code = status_code
            self.detail = detail

LOG = os.environ.get("LAST_CHANCE_LOG", "/var/lib/litellm/last-chance-refusals.jsonl")


def _room_claimed(data):
    """The room a caller says it is, from the spend-log metadata the proxy already parsed. Best effort."""
    meta = (data or {}).get("metadata") or {}
    said = meta.get("spend_logs_metadata") if isinstance(meta, dict) else None
    if isinstance(said, dict):
        return str(said.get("room") or "")
    return ""


def _record(kind, alias, model, room, why=""):
    line = {"at": int(time.time()), "kind": kind, "alias": alias, "model": model, "room": room[:36]}
    if why:
        line["why"] = why[:240]
    print("last_chance_gate: %s %s" % (kind, json.dumps(line, sort_keys=True)))
    try:
        gateway_store.append_line(LOG, json.dumps(line, sort_keys=True))
    except OSError:
        pass                                                 # the journal line above is the record


class LastChanceGate(CustomLogger):
    """Admit or refuse a request before anything else in the callback list sees it."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = str((data or {}).get("model") or "")
        try:
            alias = str(getattr(user_api_key_dict, "key_alias", None) or "")
            allowed, why = last_chance.decide(model, alias)
        except Exception as error:                           # noqa: BLE001
            if last_chance.base_lane(model) != last_chance.LANE:
                return data
            allowed, why, alias = False, "the gate could not decide (%s), so it refused" % str(error)[:80], ""
        if allowed:
            if last_chance.base_lane(model) == last_chance.LANE:
                _record("admitted", alias, model, _room_claimed(data))
            return data
        _record("refused", alias, model, _room_claimed(data), why)
        raise HTTPException(status_code=403, detail={"error": why})


handler = LastChanceGate()
try:
    import hookstate
    hookstate.loaded("last_chance_gate")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
