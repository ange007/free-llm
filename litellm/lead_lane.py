# -*- coding: utf-8 -*-
"""The `lead` lane: the presiding service for single-shot planning, splitting and review.

The 2026-10-04 design review recommends spending the strong model where one
good answer is worth a lot - splitting a task, reviewing a diff, scouting a project - and not on coding rooms,
which make hundreds of calls. This is the scaffold for that: a lane `lead`, built the way `last-chance` is,
and a setting to choose which service presides over it.

  * The owner marks a provider *lead* on its panel card (`lead:` in providers.yaml, `{basket: place}` like
    `last_chance:`). Marked providers head the lane in that order.
  * Behind them, and when nothing is marked, the lane is the strongest FREE models by rating - slow ones
    included, with a 300 s timeout per call, because a single-shot answer tolerates minutes. Only real
    incapacity keeps a model out (no tools, context too small, 404/410/401/402); the room-oriented denials
    (too slow for a room, refuses a room's request size) do not apply here. Different providers are
    fallbacks of each other.
  * The lane is reachable only by the host's own single-shot callers (`decide`): the keys whose alias fits the host's
    setting `LEAD_CALLERS` (shell patterns, see `callers`). A room key is refused and logged (`lead_gate.py`).
    Rooms that write code never get it.

A provider may be both lead and last-chance, but only when the owner sets both (the panel shows a warning);
`last_chance._offenders` lets such a provider sit in `lead` as well as `last-chance`.

Pure rules, no I/O and no litellm import: everything takes plain dicts. Shared by `model-plan` (builds the
lane), `lead_gate` (the gateway callback) and tests.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import last_chance as _lc                                   # noqa: E402
import callers as _callers                                  # noqa: E402  (which key aliases a host lets through: its settings)

LANE = "lead"
POLICY_KEY = "lead"
# The aliases that may call the lane: the keys of a host's own single-shot callers (a splitter, a reviewer, a scout), which the
# host names. Shell patterns, a host setting (see `callers`); the default is the lane's own name, `lead` and `lead-*`.
CALLERS_SETTING = "LEAD_CALLERS"
DEFAULT_CALLERS = "lead,lead-*"
# `spend_logs_metadata.caller` -> the kind the panel groups the lane's spend by.
CALLER_KINDS = {"rig-autodispatch-split": "split", "lead-review": "review", "lead-scout": "scout"}
KINDS = ("split", "review", "scout")
_LINK = re.compile(r"-fb\d+$")

REFUSAL = ("the lane `lead` is the presiding service for single-shot planning, splitting and review, and is "
           "reachable only by the callers the host lists (the setting LEAD_CALLERS). This caller ('%s') "
           "is not one of them, so the request was refused and logged. A room that writes code uses its own "
           "lane: code, plan, review, reasoning, strong.")


def base_lane(name):
    """`lead-fb2` -> `lead`; `litellm_proxy/lead` -> `lead`."""
    return _LINK.sub("", str(name or "").split("/")[-1])


def queue(pol):
    """`[(order, basket)]` for the providers marked lead, first place first (same rules as last chance)."""
    return _lc.queue(pol, POLICY_KEY)


def baskets(pol):
    return _lc.baskets(pol, POLICY_KEY)


def names_of(pol, registry=None):
    """Every name a lead provider goes by (basket, registry id, LiteLLM prefix)."""
    return _lc.names_of(pol, registry, POLICY_KEY)


def rank_of(provider, pol, registry=None):
    """The place of `provider` among the lead providers (0 first), or None when it is not marked lead."""
    for place, basket in enumerate(baskets(pol)):
        if provider in _lc.names_of({POLICY_KEY: {basket: 1}}, registry, POLICY_KEY):
            return place
    return None


def marked_rows(models, pol, registry=None):
    """The catalogue rows of the lead providers, in the owner's order (stable inside one provider)."""
    names = names_of(pol, registry)
    rows = [row for row in models if str(row.get("provider") or "") in names]
    rows.sort(key=lambda row: rank_of(str(row.get("provider") or ""), pol, registry) or 0)
    return rows


def both_marked(pol, registry=None):
    """The baskets marked both lead and last chance (the panel warns about these)."""
    lead = names_of(pol, registry)
    return sorted(b for b in _lc.baskets(pol) if _lc.names_of({"last_chance": {b: 1}}, registry) & lead)


def _key(row):
    return (str(row.get("provider") or ""), str(row.get("id") or ""))


def chain(marked, free, per_provider=3, free_per_provider=2, max_len=8):
    """The lane's rows, best first: `marked` (lead providers' rows, already in the owner's order, best first
    inside a provider, `per_provider` of each) then `free` (strongest free models, rating first), with
    neighbouring links on different providers wherever the pool allows - a chain exists so that one
    provider's bad hour is survivable. A row appears once.
    """
    out, seen, counts = [], set(), {}
    for row in marked:
        provider = str(row.get("provider") or "")
        if _key(row) in seen or counts.get(provider, 0) >= per_provider:
            continue
        seen.add(_key(row))
        counts[provider] = counts.get(provider, 0) + 1
        out.append(row)
    fresh = {}
    pool = []
    for row in free:
        provider = str(row.get("provider") or "")
        if _key(row) in seen or fresh.get(provider, 0) >= free_per_provider:
            continue
        fresh[provider] = fresh.get(provider, 0) + 1
        pool.append(row)
    while pool and len(out) < max_len:
        last = str(out[-1].get("provider") or "") if out else ""
        pick = next((r for r in pool if str(r.get("provider") or "") != last), pool[0])
        pool.remove(pick)
        seen.add(_key(pick))
        out.append(pick)
    return out[:max_len]


def callers_listed():
    """The patterns of the key aliases that may call the lane (setting `LEAD_CALLERS`)."""
    return _callers.patterns(CALLERS_SETTING, DEFAULT_CALLERS)


def decide(model, key_alias, extra_aliases=(), listed=None):
    """`(allowed, why)` for one request: the gate's whole rule.

    `lead` (or a link of it) is allowed for the host's own single-shot callers only: a key alias that fits `listed` (default:
    the host's `LEAD_CALLERS`) or is one of `extra_aliases`. A room key, the last-chance rung key, the master key and a key
    with no alias are all refused (unless the host lists them). Everything else is not this gate's business.
    """
    if base_lane(model) != LANE:
        return True, ""
    alias = str(key_alias or "")
    if alias and (alias in set(extra_aliases or ()) or _callers.fits(callers_listed() if listed is None else listed, alias)):
        return True, ""
    return False, REFUSAL % (alias or "no key alias")


def kind_of(caller):
    """`split`, `review` or `scout` for a spend row's `caller`; `other` for anything else."""
    return CALLER_KINDS.get(str(caller or ""), "other")


def hooked(cfg, module_present, name="lead_gate.handler"):
    """Put the gate FIRST in `litellm_settings.callbacks` when its module is installed; True when added.
    It and `last_chance_gate.handler` decide different lanes, so their order does not matter."""
    if not module_present:
        return False
    settings = cfg.setdefault("litellm_settings", {}) or {}
    cfg["litellm_settings"] = settings
    callbacks = settings.get("callbacks") or []
    if isinstance(callbacks, str):
        callbacks = [callbacks]
    if name in callbacks:
        return False
    settings["callbacks"] = [name] + list(callbacks)
    return True
