# -*- coding: utf-8 -*-
"""Whether a *planned* sweep of provider calls still fits inside what is left of that provider's day.
One answer, for every tool on this gateway that spends a batch of calls on a timer rather than in answer to
a real room's request.

Why this exists. `model-guard`, `model-context-bench` and `model-refusals` each spend real, sizeable
requests on a schedule, and nothing anywhere compared a sweep's own cost against the day's remaining
allowance before running it - measured on the gateway 2026-09-21, over five idle days: 2,230 calls and
9,611,934 tokens carrying no room's key alias, 252 of them 20,259-37,578 prompt tokens each. On an idle
day that was roughly 29% of Gemini's daily allowance, spent proving lanes ready for work that never came.
`model-guard` already has two of the three-part fix the owner asked for: it skips a lane carrying real
traffic (`live_traffic()`) and drops to a long idle cadence when nothing has reached the gateway in two
hours (`rig_is_idle()` / `IDLE_EVERY_MIN`). This module is the missing third part: even when a sweep is
otherwise due, spend only what the day's allowance can actually afford, and say so when it cannot.

Where the numbers come from. `model-daily-cap` already owns "how much has this provider spent today" - it
is the only tool that reads `LiteLLM_SpendLogs` grouped by provider *and* merges in the direct-probe
ledger (`/etc/litellm/probe-spend.json`: a probe that never touches the gateway still spends
the same account-level quota, invisible to a query that only reads what the gateway logged). This module
does not re-derive that number a second way; it shells out to the read-only, lock-free
`model-daily-cap --remaining-json` and reads the day's request/token caps from `providers.yaml` itself
(`capacity:`, `provider_token_cap:`) via the same fields `model-usage-json`'s dashboard reads, so this
gate and the dashboard can never disagree about what a cap is.

Which way this fails, and why - on purpose, not by default. If `model-daily-cap --remaining-json` cannot
be run, times out, or answers something this module cannot parse, every provider that is not the local
floor is refused - loudly, with the reason printed, never silently. Proceeding as if the day were fresh is
exactly the failure this module exists to prevent: it would spend a sweep's worth of quota at the one
moment nothing can confirm there is any quota left. Losing one scheduled sweep to a transient failure is a
nightly inconvenience (a nightly pass is already judged "enough" by the rule this module implements);
overspending a provider a real room needs that same day is not. This is the opposite direction from
`model-guard.rig_is_idle()`, which treats "cannot tell whether the orchestrator is idle" as busy so a genuinely
dead lane never goes undiscovered - a deliberately different call for a deliberately different question:
that one guards against under-*checking* a lane, this one guards against over-*spending* a provider.

The one exception: the local floor (a registry `access: local` deployment) is unmetered by design
(`llm-stats`' own reference line, "local unlimited") and is never asked about at all.

Which routes are the local floor and which basket a route spends are `provider_map`'s answers (the registry's
`access`, prefixes, hosts and allowances), the table every other tool on this gateway reads.
"""
import json
import os
import subprocess

import provider_map                                                # (beside this module; it puts lib/ on the path)
import env                                                         # noqa: E402  (a setting: an empty value is an unset one)

MODEL_DAILY_CAP = "/usr/local/bin/model-daily-cap"

# How much of a provider's day this gate leaves alone for real work, by default. Env-tunable per caller.
# Half is a deliberately conservative starting point: the measurement behind this module found idle-day
# probing alone reaching ~29% of Gemini's allowance without any gate at all, which the owner's own framing
# ("a nightly pass is enough") treats as already too much - a sweep should never be the reason less than
# half a provider's day is left over for the rooms that actually need it.
DEFAULT_RESERVE = float(env.environ("BUDGET_GATE_RESERVE", "0.5"))

# A provider `providers.yaml` says nothing about at all (no `capacity`, no `provider_token_cap`) is not a
# failure to report - some providers are genuinely uncapped in the policy. `model-plan`'s own
# `unknown_capacity_grace` (20) is reused here rather than inventing a second "how many is fine when we
# don't know" number; if that policy value ever changes, override with `BUDGET_GATE_UNKNOWN_GRACE`.
UNKNOWN_GRACE = int(env.environ("BUDGET_GATE_UNKNOWN_GRACE", "20"))


class BudgetUnavailable(Exception):
    """`model-daily-cap --remaining-json` could not be read. Callers must treat this as fail-closed."""


def is_local(route_or_model):
    return provider_map.is_local(route_or_model)


def provider_of(route_or_served):
    """The policy's provider name for a route (`nvidia_nim/foo`, `gemini/bar`) or a bare name (`mistral`): `provider_map.deployment_basket` of a route
    (`identity`'s answer; a prefix the registry does not know stays as written), `basket_of` of a name. A generic route (`openai/x`) names no provider
    without its endpoint: it is its own bucket, never the SDK's name that twenty providers share."""
    text = str(route_or_served or "")
    if "/" in text:
        return provider_map.deployment_basket({"model": text}) or text
    return provider_map.basket_of(text) or text


def _read_remaining(timeout=30):
    """{provider: {requests_today, request_cap, tokens_today, token_cap}}, or raises `BudgetUnavailable`.

    Every field can be `None` for a provider the policy has no cap for at all - that is not the same thing
    as this function failing, and callers must tell the two apart (see `_decide`).
    """
    try:
        out = subprocess.run([MODEL_DAILY_CAP, "--remaining-json"],
                             capture_output=True, text=True, timeout=timeout)
    except Exception as error:                                      # noqa: BLE001 - the failure is the reason
        raise BudgetUnavailable("%s --remaining-json did not run: %s" % (MODEL_DAILY_CAP, error))
    if out.returncode != 0:
        raise BudgetUnavailable("%s --remaining-json exited %d: %s"
                                % (MODEL_DAILY_CAP, out.returncode, (out.stderr or "")[-200:]))
    try:
        data = json.loads(out.stdout)
    except ValueError as error:
        raise BudgetUnavailable("%s --remaining-json did not print JSON: %s" % (MODEL_DAILY_CAP, error))
    if not data.get("requests_readable", True):
        raise BudgetUnavailable("model-daily-cap could not read LiteLLM_SpendLogs (DATABASE_URL/psql) - "
                                "today's spend is unknown, not zero")
    return data.get("providers") or {}


def _decide(provider, info, add_requests, add_tokens, reserve):
    """(allowed, reason) for asking `provider` for `add_requests` more calls costing `add_tokens` tokens."""
    if not info or (info.get("request_cap") is None and info.get("token_cap") is None):
        # No cap in the policy at all for this provider - allowed up to a small grace rather than refused
        # outright or allowed without limit; see `UNKNOWN_GRACE`'s docstring above for why this number.
        used = (info or {}).get("requests_today") or 0
        fits = (used + add_requests) <= UNKNOWN_GRACE
        return (fits, "%s: no capacity/token cap in the policy - %s (%d/%d used+asked, grace %d)"
                      % (provider, "allowed on grace" if fits else "refused: grace spent",
                         used + add_requests, UNKNOWN_GRACE, UNKNOWN_GRACE))

    req_cap = info.get("request_cap")
    req_used = info.get("requests_today") or 0
    tok_cap = info.get("token_cap")
    tok_used = info.get("tokens_today") or 0

    if req_cap:
        after = req_used + add_requests
        if after > req_cap:
            return (False, "%s: %d request(s) already today + %d asked would pass the %d/day cap"
                           % (provider, req_used, add_requests, req_cap))
        if after > req_cap * (1 - reserve):
            return (False, "%s: %d + %d would leave under %.0f%% of the %d/day request cap for real work"
                           % (provider, req_used, add_requests, reserve * 100, req_cap))

    if tok_cap and add_tokens:
        after = tok_used + add_tokens
        if after > tok_cap:
            return (False, "%s: %d token(s) already today + ~%d asked would pass the %d/day token cap"
                           % (provider, tok_used, add_tokens, tok_cap))
        if after > tok_cap * (1 - reserve):
            return (False, "%s: %d + ~%d would leave under %.0f%% of the %d/day token cap for real work"
                           % (provider, tok_used, add_tokens, reserve * 100, tok_cap))

    return (True, "%s: fits (%d+%d of %s req/day, %d+~%d of %s tok/day, %.0f%% reserve kept)"
                  % (provider, req_used, add_requests, req_cap or "no cap", tok_used, add_tokens,
                     tok_cap or "no cap", reserve * 100))


def gate(intended, reserve=None, say=print):
    """Decide a whole planned sweep at once. `intended`: iterable of (label, route, requests, tokens).

    Returns `{label: (allowed, reason)}`. Grouped by provider, not decided one label at a time: a sweep
    across several lanes that all resolve to the same provider is one ask against that provider's day, not
    several independent ones that could each read "fits" while the group together does not.

    `route` is whatever names the deployment this label is about to call - a `config.yaml` litellm model
    string (`nvidia_nim/nvidia/x`), a bare policy provider name (`mistral`), or a `provider:model` /
    `provider/model` route. `is_local()` and `provider_of()` both read only the part before the first `/`,
    so any of those shapes resolves the same way.
    """
    reserve = DEFAULT_RESERVE if reserve is None else reserve
    groups = {}
    for label, route, requests, tokens in intended:
        provider = "__local__" if is_local(route) else provider_of(route)
        groups.setdefault(provider, []).append((label, requests, tokens))

    decisions = {}
    remaining, unavailable = None, None
    if any(provider != "__local__" for provider in groups):
        try:
            remaining = _read_remaining()
        except BudgetUnavailable as error:
            unavailable = str(error)

    for provider, rows in groups.items():
        labels = [label for label, _requests, _tokens in rows]
        if provider == "__local__":
            for label in labels:
                decisions[label] = (True, "local floor: unmetered")
            continue
        add_requests = sum(requests for _label, requests, _tokens in rows)
        add_tokens = sum(tokens for _label, _requests, tokens in rows)
        if remaining is None:
            reason = "cannot tell %s's remaining allowance (fail closed): %s" % (provider, unavailable)
            say("[!!] budget-gate: %s" % reason)
            for label in labels:
                decisions[label] = (False, reason)
            continue
        allowed, reason = _decide(provider, remaining.get(provider), add_requests, add_tokens, reserve)
        say(("budget-gate: " if allowed else "[!!] budget-gate: ") + reason)
        for label in labels:
            decisions[label] = (allowed, reason)
    return decisions
