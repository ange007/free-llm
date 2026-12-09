"""`modelplan.rows` - what a written deployment must carry: the serving headers of its endpoint, the callbacks of the gateway (`ensure_callback`: one body for
every callback the planner lists), the refusal of a deployment with no key, and the context fallbacks of a group (only links with a larger window). Level 2: it may
import `settings`, `state` and `stores`, and no module of its own level.

`callback_rows` and `hook_callbacks` are not here: the table names the last-chance and lead gates, which exist only when those modules load (`marked`, level 7).
They move to `write`, the phase that lists them.
"""

import copy
import json
import os

import identity
import lane_chain
import provider_map
from gateway_store import prune_chain_links

from modelplan import settings as _settings
from modelplan import stores as _stores


def deployments_missing_serving_headers(cfg, speak=print):
    """Give every deployment the headers its endpoint requires, whatever route it took into `cfg`.

    The companion of `deployments_without_a_key`, and there for the same reason: a chain the planner
    built, an entry kept from the live config and a head pinned in `providers.yaml` all arrive here, and
    only a pass over the finished `model_list` sees all three. `as_entry` can only serve the first, which
    is how one deployment on a shared endpoint went three days answering nothing but 400.

    A header already carrying a non-empty value is left alone: this fills gaps, it does not overrule.
    """
    fixed = []
    for entry in cfg.get("model_list") or []:
        params = entry.get("litellm_params") or {}
        wanted = provider_map.serving_headers(params.get("api_base"))
        if not wanted:
            continue
        carried = params.get("extra_headers")
        carried = dict(carried) if isinstance(carried, dict) else {}
        missing = sorted(name for name in wanted if not str(carried.get(name) or "").strip())
        if not missing:
            continue
        carried.update(wanted)
        params["extra_headers"] = carried
        entry["litellm_params"] = params
        fixed.append("%s (%s)" % (str(entry.get("model_name")), ", ".join(missing)))
    if fixed:
        speak("   %d deployment(s) given the header their endpoint requires: %s"
              % (len(fixed), ", ".join(sorted(fixed)[:6]) + (" ..." if len(fixed) > 6 else "")))
    return fixed


def ensure_callback(cfg, module_file, handler, replace=None, first=False):
    """List `handler` in `litellm_settings.callbacks` when its module is installed (`module_file` exists). True when the list changed.

    `replace`: a handler it takes the place of - never both, two mechanisms doing one job (`lane_wait` for `rpm_gate`). `first`: a gate
    that has to refuse a request before anything else looks at it goes at the head of the list, any other at the end. The seven callbacks
    this planner lists were seven copies of this body; the table is `callback_rows`."""
    if not os.path.exists(module_file):
        return False
    settings = cfg.setdefault("litellm_settings", {}) or {}
    cfg["litellm_settings"] = settings
    callbacks = settings.get("callbacks") or []
    if isinstance(callbacks, str):
        callbacks = [callbacks]
    callbacks = list(callbacks)
    if replace is not None and replace in callbacks:
        at = callbacks.index(replace)
        callbacks.pop(at)
        if handler not in callbacks:
            callbacks.insert(at, handler)
    elif handler in callbacks:
        return False
    else:
        callbacks.insert(0, handler) if first else callbacks.append(handler)
    settings["callbacks"] = callbacks
    return True


# `general_settings` the proxy process needs whatever the plan, each with why. A key the operator wrote stays as written.
#
# scheduled_job_stagger: LiteLLM shifts each scheduled job by a hash-derived offset (`_OffsetTrigger`), adding it to a zone-aware
# fire time in wall-clock arithmetic. In the repeated hour at the end of summer time that addition lands an hour early, every next
# fire time is again in the past, and the scheduler's catch-up loop (`Job._get_run_times`) never ends: it holds the event loop and
# grows a list until the kernel kills the proxy. Measured 2026-10-25 on a live gateway: the running proxy went from about
# 1 GB to its 4.5 GB limit within two minutes of 01:00 UTC, the start of the repeated hour, and every restart in that hour did the
# same (3 OOM kills, readiness unanswered for minutes) until the hour ended. A stagger spreads replicas apart; one process gains
# nothing from it.
#
# maximum_spend_logs_retention_period: the proxy deletes spend-log rows older than this (every maximum_spend_logs_retention_interval,
# default a day) in bounded batches. Without it LiteLLM_SpendLogs grows for ever: 913 MB and 156,721 rows in a day on the reference
# gateway after a month, and every window query over it costs CPU on a small host. The longest window anything in the core reads is
# seven days (`model-usage`, `model-reliability`, `lane_demand`, `cache_share`, `identity-shadow`, the lift window of `model-daily-cap`),
# so 30 days keeps four times that. The table keeps its disk after the first purge until an operator runs `VACUUM (ANALYZE) "LiteLLM_SpendLogs"`.
PROXY_GENERAL_SETTINGS = {"scheduled_job_stagger": {"enabled": False}, "maximum_spend_logs_retention_period": "30d"}


def proxy_general_settings(cfg):
    """Put the PROXY_GENERAL_SETTINGS keys `general_settings` does not have into it. Returns the sentences to say, one per key added."""
    settings = cfg.get("general_settings")
    if not isinstance(settings, dict):
        settings = cfg["general_settings"] = {}
    said = []
    for key, value in PROXY_GENERAL_SETTINGS.items():
        if key not in settings:
            settings[key] = copy.deepcopy(value)
            said.append("   general_settings.%s set to %s (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)" % (key, json.dumps(value)))
    return said


def group_windows(cfg):
    """{model group: the largest `model_info.max_input_tokens` its deployments declare}; a group none of whose rows declares one is absent.

    The largest, not the smallest: a request too long for one deployment of a group is tried on the others by the router itself (the pre-call check
    keeps only the deployments that fit), so a context error that reaches the chain means every deployment of the group is too small."""
    out = {}
    for item in cfg.get("model_list") or []:
        window = (item.get("model_info") or {}).get("max_input_tokens")
        if isinstance(window, int) and not isinstance(window, bool) and window > 0:
            name = str(item.get("model_name"))
            out[name] = max(out.get(name, 0), window)
    return out


PUBLIC_KEEPS = ("price_class", "free", "max_input_tokens")       # what a deployment's `model_info` says of itself; the rest is a lane's (its weight, its box, its id)


def provider_model_rows(model_list):
    """One row per distinct free deployment of `model_list`, named `<account>:<model>` (`identity.public_name`), with no lane around it: the row's own params
    and the marks that say what it is (`PUBLIC_KEEPS`), `public: true`, and no `fallbacks` anywhere - a call on the name goes to that deployment or answers
    its refusal. Free means the row's stamped `price_class` is `free` (`identity.price_class`): a priced, included or unknown row gets no name, so no key
    can be granted one. The first row of a name wins (two rows of one account and model are one deployment's copies); sorted by name, so the list
    does not move when the planner reorders lanes."""
    reg = provider_map.load().registry
    found = {}
    for row in model_list or []:
        info = row.get("model_info") or {}
        params = row.get("litellm_params") or {}
        if info.get("price_class") != identity.FREE or identity.is_public_name(row.get("model_name")):
            continue
        name = identity.public_name(identity.of_params(reg, params), params.get("model"), reg)
        if name and name not in found:
            kept = {key: info[key] for key in PUBLIC_KEEPS if key in info}
            found[name] = {"model_name": name, "litellm_params": copy.deepcopy(params), "model_info": dict(kept, public=True)}
    return [found[name] for name in sorted(found)]


def with_provider_model_rows(cfg):
    """`cfg` with its public rows made again from its lane rows: the old ones are dropped first, so a deployment that left every lane, or went
    paid, loses its name in the same write. Returns the names now served."""
    lanes = [row for row in cfg.get("model_list") or [] if not identity.is_public_name(row.get("model_name"))]
    named = provider_model_rows(lanes)
    cfg["model_list"] = lanes + named
    return [row["model_name"] for row in named]


def local_context_fallbacks(cfg):
    """Give each model group that has ordinary fallbacks its `context_window_fallbacks`: the other groups of its lane's chain (those before it too: chains are ordered by rating, not window) whose window is LARGER than its own.

    (The name is from when only a local row declared a window; every group whose window is declared has the entry now.)

    A ContextWindowExceededError - what the pre-call check raises once a row declares its window, and what the router maps a provider's "context length
    exceeded" answer to - is routed only through `context_window_fallbacks`, never through `fallbacks`. Measured 2026-09-23: a 44,995-token call to
    `agent` (fallbacks: bulk) answered 400 in 0.0 s instead of being served by `bulk`. The first version mirrored the whole ordinary chain, so a prompt too
    long for one window was sent on to links of the same or a smaller window to be refused there too (2026-10-20: two such errors on one room's model
    group among its 270 s timeouts). Now a link joins the entry unless its declared window is the group's or smaller (a link whose window is not
    declared stays: nothing says it is too small); a group with no such link has no entry, and the request ends at once with the context error.
    A group whose own window is not declared is left as it is. Returns the groups whose entry was added, changed or removed.
    """
    window = group_windows(cfg)
    router = cfg.get("router_settings") or {}
    chains = {}
    for entry in router.get("fallbacks") or []:
        if isinstance(entry, dict):
            for name, chain in entry.items():
                if chain:
                    chains[str(name)] = [str(link) for link in chain]
    # The ordinary fallbacks of a link are only the links AFTER it, but chains are ordered by rating and not by window: a small link late in a chain
    # has its way out BEFORE it (the head). So the candidates of any member of a lane's chain are all the others of that chain, head included.
    def members_of(name):
        head = lane_chain.lane_of(name)
        return [head] + chains[head] if head in chains and (name == head or name in chains[head]) else [name] + chains.get(name, [])

    ordinary = {}
    for name in list(chains):
        members = members_of(name)
        for member in members:
            if member in window and member not in ordinary:
                ordinary[member] = [link for link in members if link != member and window.get(link, window[member] + 1) > window[member]]
    current = [e for e in (router.get("context_window_fallbacks") or []) if isinstance(e, dict)]
    changed = []
    for name, chain in sorted(ordinary.items()):
        have = [e for e in current if name in e]
        if (chain and len(have) == 1 and have[0][name] == chain) or (not chain and not have):
            continue
        current = [e for e in current if name not in e] + ([{name: chain}] if chain else [])
        changed.append(name)
    if changed:
        router["context_window_fallbacks"] = current
        cfg["router_settings"] = router
    return changed


def deployments_without_a_key(cfg, speak=print):
    """Drop every deployment whose key name is absent, and say which one and why. Returns their names.

    The last gate before the file is written, and the only one that sees every route into `cfg`: a chain
    the planner built, an entry kept from the live config, and a head pinned in `providers.yaml`.
    """
    known = _stores.env_names()
    if known is None:
        speak("   [!] %s could not be read - the missing-key check does not apply this pass" % _settings.ENV_FILE)
        return []
    keep, gone = [], []
    for entry in cfg.get("model_list") or []:
        name = _stores.missing_key_name(entry.get("litellm_params") or {})
        if name:
            gone.append((str(entry.get("model_name")), str((entry.get("litellm_params") or {}).get("model")), name))
        else:
            keep.append(entry)
    if not gone:
        return []
    cfg["model_list"] = keep
    for alias, model, name in gone:
        speak("   skipped %-16s %-46s - %s is not in %s" % (alias, model[:46], name, _settings.ENV_FILE))
    # A chain must not lead to a deployment that is gone. `model_group_alias` is left alone on purpose:
    # a name it maps onto a live group still resolves, which is what keeps an older caller working.
    prune_chain_links(cfg)
    return [alias for alias, _model, _name in gone]

__all__ = ['deployments_missing_serving_headers', 'deployments_without_a_key', 'ensure_callback', 'group_windows', 'local_context_fallbacks', 'provider_model_rows', 'with_provider_model_rows']
