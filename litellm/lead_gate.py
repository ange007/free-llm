# -*- coding: utf-8 -*-
"""Only the orchestrator's own single-shot callers may call the `lead` lane.

`lead` is the presiding service for splitting, review and scouting: one good answer per call. A coding room
makes hundreds of calls and must never spend it. This callback is the gateway's half of that rule, modelled on
`last_chance_gate`:

  * a request for `lead` (or `lead-fbN`) is admitted when the caller's key alias fits a pattern of the host's
    setting LEAD_CALLERS (default `lead,lead-*`; see `callers`), or is one of the aliases listed in the
    environment variable LEAD_CALLER_ALIASES (comma separated); and refused with a 403 and a sentence
    otherwise - a room key (`room-*`), the last-chance rung key, the master key and a key with no alias are
    all "otherwise" unless the host lists them;
  * every other lane is not this gate's business.

Fail-closed for `lead`: an error inside this hook REFUSES a `lead` request (a paid lead provider spends
money) and passes everything else through.

Every refusal is one line in the journal and one JSON line in `LEAD_LOG` (default
/var/lib/litellm/lead-refusals.jsonl) with the alias, the model and the room the caller named in
`x-litellm-spend-logs-metadata` (a claim, not an identity). Every admitted call is one journal line with the
caller it named, so the spend per caller kind (split, review, scout) can be read back.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lead_lane                                             # noqa: E402
import gateway_store                                         # noqa: E402  (the one door to every store, the append-only logs too)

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

LOG = os.environ.get("LEAD_LOG", "/var/lib/litellm/lead-refusals.jsonl")


def extra_aliases():
    return tuple(a.strip() for a in os.environ.get("LEAD_CALLER_ALIASES", "").split(",") if a.strip())


def _claimed(data):
    """`(room, caller)` the request says it is, from the spend-log metadata the proxy already parsed."""
    meta = (data or {}).get("metadata") or {}
    said = meta.get("spend_logs_metadata") if isinstance(meta, dict) else None
    if isinstance(said, dict):
        return str(said.get("room") or ""), str(said.get("caller") or "")
    return "", ""


def _record(kind, alias, model, room, caller, why=""):
    line = {"at": int(time.time()), "kind": kind, "alias": alias, "model": model, "room": room[:36],
            "caller": caller[:40], "for": lead_lane.kind_of(caller)}
    if why:
        line["why"] = why[:240]
    print("lead_gate: %s %s" % (kind, json.dumps(line, sort_keys=True)))
    try:
        gateway_store.append_line(LOG, json.dumps(line, sort_keys=True))
    except OSError:
        pass                                                  # the journal line above is the record


class LeadGate(CustomLogger):
    """Admit or refuse a request for the lead lane before anything else in the callback list sees it."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = str((data or {}).get("model") or "")
        try:
            alias = str(getattr(user_api_key_dict, "key_alias", None) or "")
            allowed, why = lead_lane.decide(model, alias, extra_aliases())
        except Exception as error:                            # noqa: BLE001
            if lead_lane.base_lane(model) != lead_lane.LANE:
                return data
            allowed, why, alias = False, "the gate could not decide (%s), so it refused" % str(error)[:80], ""
        if lead_lane.base_lane(model) != lead_lane.LANE:
            return data
        room, caller = _claimed(data)
        if allowed:
            _record("admitted", alias, model, room, caller)
            return data
        _record("refused", alias, model, room, caller, why)
        raise HTTPException(status_code=403, detail={"error": why})


handler = LeadGate()
try:
    import hookstate
    hookstate.loaded("lead_gate")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
