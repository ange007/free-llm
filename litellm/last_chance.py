# -*- coding: utf-8 -*-
"""The `last-chance` lane: a SCARCE resource - pay-as-you-go money, or a free allowance too small to spend on ordinary work (a
month's few hundred requests, a trial key) - is used by one explicit last rung and by nothing else.

What a mark saves is derived, not written: money for a provider whose paid requests are on (or that is not free), quota for a
provider whose allowance is scarce (`quota_state.is_scarce`: model-plan keeps its rows out of every room lane and makes them the
last links of the lanes it is a member of). The /providers page says which of the two for each provider.

Paid money is spent only by an explicit last rung. Two kinds of paid provider exist
on this gateway. A subscription such as OpenCode is a normal lane member (its spent window in quota-state.json
holds it). A pay-as-you-go account the owner marks *last chance* (OpenRouter credit, for instance) is different:
it forms ONE ordered queue, the lane `last-chance`, and appears in no other lane - its PRICED band, that
is: a provider with a free band as well (OpenRouter's `:free` models) keeps that band in the normal lanes.
The only way onto that
lane is the worker ladder's last rung (the caller's own ladder, outside this repository), for a room whose free rungs have failed.

This module is the pure half, shared by the three programs that must agree on the words:

  * `model-plan` (builds the lane, refuses a write that breaks the invariant),
  * `last-chance-scrub` (the timer: removes any entry that breaks it from the live config),
  * `last_chance_gate` (the gateway callback: refuses every caller but the ladder's key).

No litellm import, and no I/O of its own: everything takes plain dicts, and the registry is read only through
`provider_map`, so a test needs nothing installed.

Policy shape (`providers.yaml`), written by the panel through `provider-apply`:

    last_chance:
      openrouter: 1          # the allowance basket -> the place in the queue (1 is tried first)
      some-other: false      # switched off again; the entry stays so the file remembers it was there

The enforcement key. The ladder does not use the room's own key for this rung: it puts a key of its own on the room,
and the gateway callback lets `last-chance` be called by that key alone - the key whose alias fits the host's setting
`LAST_CHANCE_CALLERS` (shell patterns, see `callers`). A room key, a shared caller key and the master key are refused
with `REFUSAL` and the refusal is logged.
"""
import os
import re
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        sys.path.insert(0, _base)
        break
import provider_map                                                # noqa: E402
import lane_policy                                                 # noqa: E402
import callers                                                     # noqa: E402  (which key aliases a host lets through: its settings)

LANE = "last-chance"
LEAD_LANE = "lead"                  # lead_lane.LANE: the one lane a last-chance provider may also be in
# The aliases of the virtual keys that may call the lane: the key of the last rung of a worker ladder, which the host mints and
# names. Shell patterns, a host setting (see `callers`); the default is the lane's own name, `last-chance` and `last-chance-*`.
CALLERS_SETTING = "LAST_CHANCE_CALLERS"
DEFAULT_CALLERS = "last-chance,last-chance-*"
_LINK = re.compile(r"-fb\d+$")
NO_ORDER = 10 ** 6

REFUSAL = ("the lane `last-chance` spends pay-as-you-go money and is reachable only by the worker ladder's "
           "last rung, for a room whose free rungs have failed. This caller ('%s') is not that key, so "
           "the request was refused and logged. Free lanes: code, plan, review, reasoning, strong.")
RUNG_KEY_ELSEWHERE = ("the last-chance key may call only the lane `last-chance` (asked for '%s'). "
                      "Refused and logged.")


def base_lane(name):
    """`code-fb2` -> `code`; `litellm_proxy/last-chance` -> `last-chance`."""
    return _LINK.sub("", str(name or "").split("/")[-1])


def queue(pol, key="last_chance"):
    """`[(order, basket)]` for the providers marked last chance, in the order they are tried.

    `key` names the policy block: the presiding service (`lead:`, see lead_lane.py) is marked the same way.

    A value of `false`/`null`/`0` is off. `true` (a flag with no number) sorts after every numbered entry,
    and ties are broken by name, so the queue never depends on the order the file lists things in.
    """
    raw = (pol or {}).get(key) or {}
    rows = []
    if not isinstance(raw, dict):
        return rows
    for basket, value in raw.items():
        if isinstance(value, dict):
            if value.get("on") is False:
                continue
            value = value.get("order", True)
        if value is False or value is None or value == 0:
            continue
        if value is True:
            order = NO_ORDER
        else:
            try:
                order = int(value)
            except (TypeError, ValueError):
                continue
        rows.append((order, str(basket)))
    rows.sort(key=lambda row: (row[0], row[1]))
    return rows


def baskets(pol, key="last_chance"):
    """The marked baskets, in queue order."""
    return [basket for _order, basket in queue(pol, key)]


def names_of(pol, registry=None, key="last_chance"):
    """Every name a marked provider goes by: its basket, and the registry id / allowance it is filed under.

    A provider has more than one name in our files (`nim` the basket, `nvidia_nim` the registry id and the LiteLLM prefix, and
    any former name the registry lists under `aliases`). A check that knew only one would let the other through.
    """
    names = set(baskets(pol, key))
    # Two names for one account (allowance basket, registry id): marking either marks both. `provider_map` knows the
    # live registry; a registry passed in (a test's, a panel's) adds to it.
    for name in list(names):
        names |= provider_map.account_names(name)
    for item in ((registry or {}).get("providers") or []):
        if not isinstance(item, dict):
            continue
        pair = {str(item.get("allowance") or ""), str(item.get("id") or ""), *(str(a) for a in item.get("aliases") or ())} - {""}
        if pair & names:
            names |= pair
    return names


def rank_of(provider, pol, registry=None):
    """The place of `provider` in the queue (0 first), or None when it is not marked last chance."""
    order = baskets(pol)
    for place, basket in enumerate(order):
        if provider in names_of({"last_chance": {basket: 1}}, registry):
            return place
    return None


def row_is_free(row):
    """True for a catalogue row whose price class is free (`provider_map.row_price_class`, `identity.price_class`): the one rule. A prepaid row
    (`_prepaid`) and a subscription's model are included, not free: they sit behind the free rows of the queue."""
    return provider_map.row_price_class(row)[0] == provider_map.FREE


def entry_is_free(entry):
    """True for a written deployment whose price class is free: the class the planner stamped (`model_info.price_class`), else
    `identity.price_class` of the deployment as written (`provider_map.entry_price_class`)."""
    return provider_map.entry_price_class(entry)[0] == provider_map.FREE


def _lane_free(answer):
    """The `free` key of the `lanes:` setting for a price class answer (`identity.costs_nothing`: free, or an included model rated at nothing)."""
    return provider_map.costs_nothing(*answer)


def split_pool(models, pol, registry=None):
    """`(free_of_it, marked)`: the catalogue rows a normal lane may plan from, and the queue's own.

    Last chance covers the PRICED band of a provider only (last chance on OpenRouter
    takes its free band off every lane): a `:free` / zero-priced row of a provider that has both bands stays in `rest`.

    The marked rows are ordered by the queue place of their provider first (stable inside it), so the
    caller's own scoring only decides the order WITHIN one provider.

    A provider the policy's `lanes:` names is split by the setting of the row's own price class (`lane_policy.queued`): the queue's
    when the class is `last` or `strong_last`, the room lanes' when it is `all`. One it does not name keeps the rule above: a provider
    with one band (groq, nim) is wholly the queue's when marked, whatever its rows say about being free.
    """
    marked_names = names_of(pol, registry)
    rest, marked = [], []
    for row in models:
        provider = str(row.get("provider") or "")
        free = _lane_free(provider_map.row_price_class(row))
        queued = lane_policy.queued(pol, provider, free)
        if queued is None:
            queued = not (free and lane_policy.split_account(names_of({"last_chance": {provider: 1}}, registry)))
        (marked if provider in marked_names and queued else rest).append(row)
    marked.sort(key=lambda row: rank_of(str(row.get("provider") or ""), pol, registry) or 0)
    return rest, marked


def measured_pass_stands(entry, now=None):
    """True when the planner stamped this deployment as a measured pass of the lane it stands in and the stamp is still fresh
    (`model_info.measured_pass`: `{"lane", "until"}`, written by `model-plan` for a model that passed our own tests, `measured_rating`).
    The mark that keeps a provider out of the room lanes is the owner's word about the provider; a measured pass is the owner's later word
    about one model on one lane (a subscription's purse lanes), so it stands there until the pass expires - then it is an offender again."""
    stamp = (entry.get("model_info") or {}).get("measured_pass") if isinstance(entry.get("model_info"), dict) else None
    if not isinstance(stamp, dict):
        return False
    try:
        return stamp.get("lane") == base_lane(entry.get("model_name")) and float(stamp.get("until") or 0) > float(time.time() if now is None else now)
    except (TypeError, ValueError):
        return False


def _offenders(cfg, pol, entry_names, registry=None):
    """The `model_list` entries of a marked provider that sit in a lane other than `last-chance` (bar a fresh measured pass: `measured_pass_stands`)."""
    marked = names_of(pol, registry)
    if not marked:
        return []
    # The presiding service for planning and review: a provider the owner marked BOTH
    # last chance and lead may sit in the lane `lead` as well - the owner set both, and the lead lane is
    # reachable only by the orchestrator's own single-shot callers (lead_gate.py), never by a room.
    lead = names_of(pol, registry, key="lead")
    out = []
    for entry in (cfg or {}).get("model_list") or []:
        if not isinstance(entry, dict) or base_lane(entry.get("model_name")) == LANE:
            continue
        names = set(entry_names(entry.get("litellm_params") or {}) or ())
        if not names & marked:
            continue
        if base_lane(entry.get("model_name")) == LEAD_LANE and names & lead:
            continue
        if measured_pass_stands(entry):
            continue
        free = _lane_free(provider_map.entry_price_class(entry))
        queued = next((q for q in (lane_policy.queued(pol, name, free) for name in sorted(names & marked)) if q is not None), None)
        if queued is None:
            queued = not (free and lane_policy.split_account(names))
        if not queued:                                          # this price class is a normal lane's to use
            continue
        out.append(entry)
    return out


def _pair(entry):
    return (str(entry.get("model_name") or ""), str((entry.get("litellm_params") or {}).get("model") or "?"))


def violations(cfg, pol, entry_names, registry=None):
    """`[(model_name, model)]` for every deployment of a marked provider that sits in a lane other than
    `last-chance`. `entry_names(params)` maps a deployment's `litellm_params` to the names it can be filed
    under (`provider_map.names_of_params`)."""
    return [_pair(e) for e in _offenders(cfg, pol, entry_names, registry)]


def _rechain(cfg, lane):
    """Rewrite `lane`'s chain rows for its surviving links, in their chain order, and promote the first link
    when the head went. The links keep their names: renumbering them renamed every row behind a removed one,
    which the running proxy can only take with a restart (gateway_store.link_names). Leaves a lane with no
    deployment left alone (nothing to route to is the caller's report, not something this can repair)."""
    entries = cfg.get("model_list") or []
    # A lane's rows are its head and its `-fbN` links. A public `<account>:<model>` name reads as a "lane" here (`base_lane` keeps what
    # follows the last `/`: `openrouter:openrouter/free` -> `free`) and has no link number: measured 2026-11-09, every `model-plan --write`
    # died in this sort (AttributeError on the missing number) once public names were written, so no plan could be written at all.
    rows = [e for e in entries if base_lane(e.get("model_name")) == lane
            and (str(e.get("model_name")) == lane or _LINK.search(str(e.get("model_name"))))]
    if not rows:
        return
    settings = cfg.setdefault("router_settings", {})
    order = next((row[lane] for row in settings.get("fallbacks") or [] if isinstance(row, dict) and lane in row), [])
    heads = [e for e in rows if str(e.get("model_name")) == lane]
    links = sorted((e for e in rows if str(e.get("model_name")) != lane),
                   key=lambda e: (order.index(e["model_name"]) if e["model_name"] in order else len(order),
                                  int(re.search(r"(\d+)$", str(e["model_name"])).group(1))))
    if not heads and links:
        first = links.pop(0)
        first["model_name"] = lane
        heads = [first]
    chain = [str(entry["model_name"]) for entry in links]
    kept = [row for row in (settings.get("fallbacks") or [])
            if not (isinstance(row, dict) and any(base_lane(head) == lane for head in row))]
    if chain:
        kept.append({lane: chain})
        for position, link in enumerate(chain):
            if chain[position + 1:]:
                kept.append({link: chain[position + 1:]})
    settings["fallbacks"] = kept


def scrub(cfg, pol, entry_names, registry=None):
    """Remove every violating deployment from `cfg` in place; returns the `violations()` list it removed.

    The lanes it touched get chain rows naming only what is left (no link is renamed), and a lane whose head
    was removed is headed by its first surviving link.
    """
    bad = _offenders(cfg, pol, entry_names, registry)
    if not bad:
        return []
    found = [_pair(e) for e in bad]
    ids = {id(e) for e in bad}
    lanes = {base_lane(e.get("model_name")) for e in bad}
    cfg["model_list"] = [e for e in cfg["model_list"] if id(e) not in ids]
    for lane in sorted(lanes):
        _rechain(cfg, lane)
    return found


def hooked(cfg, module_present, name="last_chance_gate.handler"):
    """Put the gate FIRST in `litellm_settings.callbacks` when its module is installed; True when added.

    First, not last: a request the gate refuses must be refused before anything else looks at it (it never
    reaches the router, so `lane_wait` can never hold it) and before the callbacks that edit the payload.
    """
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


def callers_listed():
    """The patterns of the key aliases that may call the lane (setting `LAST_CHANCE_CALLERS`)."""
    return callers.patterns(CALLERS_SETTING, DEFAULT_CALLERS)


def decide(model, key_alias, listed=None):
    """`(allowed, why)` for one request: the gate's whole rule.

    `last-chance` (or a link of it) is allowed for the ladder's key only - an alias that fits `listed` (default: the host's
    `LAST_CHANCE_CALLERS`); that key is allowed nothing else. Everything else is not this gate's business.
    """
    lane = base_lane(model)
    alias = str(key_alias or "")
    rung = bool(alias) and callers.fits(callers_listed() if listed is None else listed, alias)
    if lane == LANE:
        if rung:
            return True, ""
        return False, REFUSAL % (alias or "no key alias")
    if rung and lane:
        return False, RUNG_KEY_ELSEWHERE % lane
    return True, ""
