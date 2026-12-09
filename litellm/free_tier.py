# -*- coding: utf-8 -*-
"""A free tier that sits behind an owner's step: the models it covers and the limits it gives, read from the registry.

A provider can price every model and still give
a few of them free on an account that has a payment method (SambaNova: `access: free_tier_card`), or give its free models
more allowance after a one-time top-up (OpenRouter: `access: free_tier_topup`). The registry entry says so as data:

    "access": "free_tier_card",
    "free": false,                                   # the account as a whole is metered
    "free_tier": {"models": ["DeepSeek-V3.1", ...],  # ids (or fnmatch patterns) the tier covers
                  "limits": {"rpm": 20, "rpd": 20, "tpd": 200000},      # per model
                  "topup": {"usd": 10, "once": true, "limits": {"rpd": 1000}}}   # free_tier_topup only

The planner treats a covered model as free, within those limits, once a call shows the account answers (`account_open`); until then
the models are as priced as the registry's `free: false` says. Nothing here names a provider: the entry carries everything.
Stdlib only.
"""


ACCESS = ("free_tier_card", "free_tier_topup")
LIMIT_KEYS = ("rpm", "rpd", "tpd")


def spec_of(entry):
    """The `free_tier` mapping of a registry entry whose `access` is one of ACCESS, else None."""
    if not isinstance(entry, dict) or entry.get("access") not in ACCESS:
        return None
    found = entry.get("free_tier")
    return found if isinstance(found, dict) and found.get("models") else None


def covers(spec, model_id):
    """True when the tier covers `model_id`: `identity.tier_covers`, the one reading of a `free_tier` list (an id, with or without a vendor path, or an
    fnmatch pattern; case-insensitive)."""
    import identity                                     # provider_map has put the library directory on the path
    return identity.tier_covers(spec, model_id)


def limits(spec):
    """`{rpm, rpd, tpd}` of the tier (only the numbers it states), per model."""
    raw = (spec or {}).get("limits") or {}
    out = {}
    for key in LIMIT_KEYS:
        try:
            value = int(raw.get(key))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            out[key] = value
    return out


def day_capacity(spec, step_tokens):
    """Requests per day a covered model affords at a request of `step_tokens` tokens: the smaller of the daily request limit and the
    daily token limit divided by the request size; None when the tier states neither."""
    stated = limits(spec)
    found = []
    if "rpd" in stated:
        found.append(stated["rpd"])
    if "tpd" in stated and step_tokens and step_tokens > 0:
        found.append(int(stated["tpd"] // step_tokens))
    return min(found) if found else None


def account_open(row):
    """True when a call has shown the account answers: its `providers-state` row says it answered (a real call or a probe) and
    is not waiting on the owner. A row nobody has read, or one that is failing, is closed."""
    if not isinstance(row, dict):
        return False
    return bool(row.get("answers")) and row.get("state") != "failing" and row.get("error_kind") != "needs_owner"


def probe_first(ids, spec):
    """`ids` with the models the tier covers first: a probe of a covered model costs nothing, one of a priced model may answer 402
    for the balance and say nothing about the card."""
    covered = [i for i in ids if covers(spec, i)] if spec else []
    return covered + [i for i in ids if i not in covered]
