"""`modelplan.local` - the local runtime: where it answers (`local_base`), which deployments are local, the window it can serve (`local_window_fits`,
`local_window_rows`) and what it cannot serve (`local_unserved`, the rows the 429s of a local model taught the plan limits). Level 3: it may import
levels 0-2.
"""

import os
import time

import provider_map

try:
    import plan_limits                      # what each model's own 429s said its plan gives
except ImportError:                   # the planner then plans by its declared capacities, and says so
    plan_limits = None

from modelplan import evidence as _evidence
from modelplan import limits as _limits
from modelplan import settings as _settings
from modelplan import state as _state


def local_base(entry):
    """Where a local runtime answers, without a trailing slash.

    The variable the registry lists under `env` is the one the panel's "set endpoint" writes into
    `/etc/litellm/.env`, so the file is read first and the process environment second; `adapter.env_alias` names
    other variables accepted for it (LiteLLM's own name for Ollama's). Then the registry's `api_base`.
    """
    names = list(entry.get("env") or []) + list((entry.get("adapter") or {}).get("env_alias") or [])
    return _settings.env_module().local_base(names, _settings.LOCAL_ENV_FILE, entry.get("api_base"))


def local_entry_of_deployment(params):
    """The local registry entry a deployment's `litellm_params` belong to, else None."""
    entry = provider_map.entry_of_params(params)
    return entry if entry is not None and entry.get("access") == "local" else None


def local_endpoints(cfg):
    """Every deployment of a local runtime carries that runtime's endpoint. Returns [(id, base, rows, changed)].

    Generated and hand-written rows alike: `code-local`, `fast-local` and `agent` were written by hand with
    the gateway's own loopback address, and `bulk-fb5`, `fast-fb5`, `plan-paid-fb2` carried no base at all and fell to
    LiteLLM's default - so a panel that moved the runtime moved none of them.
    """
    seen = {}
    for item in cfg.get("model_list") or []:
        params = item.get("litellm_params") or {}
        entry = local_entry_of_deployment(params)
        base = local_base(entry) if entry else ""
        if not base:
            continue
        row = seen.setdefault(str(entry["id"]), [str(entry["id"]), base, 0, 0])
        row[2] += 1
        if str(params.get("api_base") or "").rstrip("/") != base:
            params["api_base"] = base
            item["litellm_params"] = params
            row[3] += 1
    return [tuple(row) for row in seen.values()]


def local_window_fits(tier_name, tier, pol):
    """True unless `tier_name` needs more than the local model will ever get.

    Every Ollama deployment is capped to
    the local window (`local_window`, above; `local_window_rows`) regardless of what the catalogue claims for the
    model - qwen3:4b's own spec says 262144, but the box has 6 GiB total and a bigger window is real
    RAM (4608-5760 MiB at 32768/40960 against 1152 MiB at 8192, same comment). `eligible()` was
    comparing a lane's `request_tokens` against that claimed 262144 and passing every time; the local
    floor bypasses `eligible()` entirely and is appended unconditionally. Both read as "has a fallback"
    while writing `ollama_chat/qwen3:4b` at `max_input_tokens: 6144` onto a lane that needs 128000 -
    measured live as `review-static-fb5` and `arbiter-fb6`. Scoped to `TOOLS_OPTIONAL_TIERS`: the
    agent lanes already drop the floor over tool-call ability (see `floor_can_call` in `chain_for`),
    and a blanket rule here would also change `plan-paid` (request_tokens 70000, not in
    `require_tool_calls`), which nobody has measured a defect on.
    """
    if tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        return True
    num_ctx, output_reserve = _settings.local_window()
    return num_ctx is None or (num_ctx - output_reserve) >= _limits.request_tokens_for(tier, pol)


def local_row_window(entry):
    """The `max_input_tokens` a local runtime's deployment carries: its adapter's `num_ctx` less the output reserve, or None. The one figure `local_window_rows` writes
    and a strict-free lane's eligibility reads."""
    adapter = (entry or {}).get("adapter") or {}
    return int(adapter["num_ctx"]) - int(adapter.get("output_reserve") or 0) if adapter.get("num_ctx") else None


def local_window_rows(cfg):
    """Every local deployment: its chat prefix, the runtime's `adapter` (num_ctx, params such as think off unless said),
    an honest max_input_tokens. Returns [(entry, [model_name that changed])].

    A generate API has no native tool calls - and a generated fallback row claimed the catalogue's 262144 while the
    runtime served it at 4096. Hand-written rows are included on purpose: they are the other half of every reload.
    """
    out = {}
    for item in cfg.get("model_list") or []:
        params = item.get("litellm_params") or {}
        entry = local_entry_of_deployment(params)
        adapter = (entry or {}).get("adapter") or {}
        if not adapter.get("num_ctx"):
            continue
        before = repr((params, item.get("model_info")))
        params["model"] = provider_map.written_route(params.get("model"))
        params["num_ctx"] = int(adapter["num_ctx"])
        for name, value in (adapter.get("params") or {}).items():
            params.setdefault(name, value)
        # Priced at zero, which a local model is. Without a price LiteLLM never registers the model, the
        # pre-call check cannot resolve its max_input_tokens, swallows that, and keeps the row: measured
        # 2026-09-23, a 44,995-token call to `agent` (qwen3:8b, no price) went to Ollama and waited out its
        # 300 s timeout, while the priced qwen3:4b rows refused the same call in 0.0 s.
        params.setdefault("input_cost_per_token", 0)
        params.setdefault("output_cost_per_token", 0)
        info = item.get("model_info") or {}
        info["max_input_tokens"] = local_row_window(entry)
        item["litellm_params"] = params
        item["model_info"] = info
        if repr((params, info)) != before:
            out.setdefault(str(entry["id"]), (entry, []))[1].append(str(item.get("model_name")))
    return list(out.values())


def local_unserved(prov, m, persist=False, now=None):
    """Why a local runtime's model is not placed, else "". The evidence is the log's own (`model-health`): the model answered none of its
    last 24 h of calls and the endpoint itself failed at least `refusal_min_calls` times - a runtime that cannot load it (no memory for it
    at the window we ask), whatever the cause. The verdict is `plan_limits.served`'s (a held `usable` False under the key and model), kept for
    the registry adapter's `refusal_hold` seconds (a local runtime's data, never a name here) and then asked again. `persist` writes the store."""
    entry = provider_map.local_entry_of(prov) if plan_limits is not None else None
    if entry is None:
        return ""
    record = _evidence.health_record(m)
    if not record:
        return ""
    adapter = entry.get("adapter") or {}
    now = time.time() if now is None else now
    key = provider_map.env_of(prov) or plan_limits.KEYLESS
    ok, attempts = int(record.get("ok_24h") or 0), int(record.get("attempts_24h") or 0)
    broken = int((record.get("kinds_24h") or {}).get("broken") or 0)
    why = "answered %d of %d calls in 24 h, %d failed on the runtime itself - it cannot serve this model on this machine" % (ok, attempts, broken)
    options = dict(hold=float(adapter.get("refusal_hold") or plan_limits.REFUSAL_HOLD),
                   minimum=int(adapter.get("refusal_min_calls") or plan_limits.REFUSAL_MIN))

    def decide(store):
        return plan_limits.served(store, key, m["id"], prov, ok, broken, now, why, **options)
    refused, changed = decide(_state.LEARNED)
    if changed and persist:
        plan_limits.update(lambda fresh: decide(fresh)[1])
    if not refused:
        return ""
    until = float((_evidence._find_row(key, m["id"]) or {}).get("refused_until") or 0)
    return "%s; asked again after %s UTC" % (why, time.strftime("%H:%M", time.gmtime(until)))

__all__ = ['local_base', 'local_endpoints', 'local_entry_of_deployment', 'local_row_window', 'local_unserved', 'local_window_fits', 'local_window_rows']
