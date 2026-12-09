# -*- coding: utf-8 -*-
"""Only the paid client key may call a `<lane>-paid` variant.

A `-paid` variant (policy `paid_variants`, role `paid: only`) is the one place a person's agent may spend real money on purpose: its rows are
paid by design. Every other key must stay away from it - a room's key, a free workstation key and the master key (which has no ceiling) alike.
This callback is the gateway's half of that rule, modelled on `lead_gate`:

  * a request for a lane (or one of its `-fbN` links) that `lane_roles.paid_variant_names` lists is admitted when the caller's key alias fits a
    pattern of the host's setting PAID_CLIENT_ALIAS (default `client-paid`; `workstation-key --paid` issues that key, with a LiteLLM budget
    that is the ceiling on the spend), and refused with a 403 and a sentence otherwise - no alias at all is "otherwise";
  * every other lane is not this gate's business. No lane name is written here: the role table says which lanes are paid variants.

Fail-closed for a `-paid` request: an error inside this hook REFUSES it (money) and passes everything else through.

Every refusal is one journal line and one JSON line in the host setting PAID_VARIANT_LOG (default /var/lib/litellm/paid-variant-refusals.jsonl)
with the alias and the model.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (which key aliases a host lets through: its settings)
import lane_roles                                            # noqa: E402  (what a lane is for: which lanes are paid variants)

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

ALIAS_SETTING = "PAID_CLIENT_ALIAS"
DEFAULT_ALIAS = "client-paid"
LOG_SETTING = "PAID_VARIANT_LOG"
DEFAULT_LOG = "/var/lib/litellm/paid-variant-refusals.jsonl"
LINK = re.compile(r"-fb\d+$")

REFUSAL = ("the lane `%s` is paid by design and reachable only by the paid client key (the host's setting PAID_CLIENT_ALIAS, issued by "
           "`workstation-key --paid` with a budget). This caller ('%s') is not that key, so the request was refused and logged. Use the "
           "free lane instead.")


def client_alias():
    """The alias (a shell pattern, usually one name) of the paid client key: the host's setting, else `client-paid`."""
    found = callers.patterns(ALIAS_SETTING, DEFAULT_ALIAS)
    return found[0] if found else DEFAULT_ALIAS


def client_patterns():
    return callers.patterns(ALIAS_SETTING, DEFAULT_ALIAS)


def lane_of(model):
    """`code-paid` for `code-paid`, `code-paid-fb2` and a provider-prefixed `.../code-paid`."""
    return LINK.sub("", str(model or "").split("/")[-1])


def _policy():
    try:
        import pool_limits
        found = pool_limits.policy()
        return found if isinstance(found, dict) else {}
    except Exception:                                        # noqa: BLE001
        return {}


def decide(model, key_alias, pol=None, listed=None):
    """`(allowed, why)` for one request: the gate's whole rule. Not a paid variant: allowed. A paid variant: allowed for the paid client key only."""
    lane = lane_of(model)
    # A derived `-paid` name is gated whatever the policy says: an unreadable or empty policy, or a lane dropped from `paid_variants`
    # while the config still holds its rows, must never widen access to a lane that spends money.
    derived_paid = lane.endswith(lane_roles.PAID_SUFFIX) and lane not in lane_roles.ROLES
    if not derived_paid and lane not in lane_roles.paid_variant_names(_policy() if pol is None else pol):
        return True, ""
    alias = str(key_alias or "")
    if alias and callers.fits(client_patterns() if listed is None else listed, alias):
        return True, ""
    return False, REFUSAL % (lane, alias or "no key alias")


def _record(alias, model, why):
    line = {"at": int(time.time()), "kind": "refused", "alias": alias, "model": model, "why": why[:240]}
    print("paid_variant_gate: refused %s" % json.dumps(line, sort_keys=True))
    try:
        import gateway_store
        gateway_store.append_line(callers._setting(LOG_SETTING, DEFAULT_LOG), json.dumps(line, sort_keys=True))
    except Exception:                                        # noqa: BLE001 - the journal line above is the record
        pass


class PaidVariantGate(CustomLogger):
    """Admit or refuse a request for a `-paid` variant before anything else in the callback list sees it."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = str((data or {}).get("model") or "")
        alias = str(getattr(user_api_key_dict, "key_alias", None) or "")
        try:
            allowed, why = decide(model, alias)
        except Exception as error:                            # noqa: BLE001 - fail closed for a lane that spends money
            if not lane_of(model).endswith(lane_roles.PAID_SUFFIX):
                return data
            allowed, why = False, "the gate could not decide (%s), so it refused" % str(error)[:80]
        if allowed:
            return data
        _record(alias, model, why)
        raise HTTPException(status_code=403, detail={"error": why})


handler = PaidVariantGate()
try:
    import hookstate
    hookstate.loaded("paid_variant_gate")
except Exception:                                            # noqa: BLE001 - recording never stops a hook
    pass
