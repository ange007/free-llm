# -*- coding: utf-8 -*-
"""A local deployment's context window is one the router's pre-call check can actually read.

Written for one context window per local model. Measured on the live
gateway (litellm 1.99.0):

  * Every Ollama row carries `model_info.max_input_tokens: 6144` (num_ctx 8192 less a 2048 output
    reserve) and `router_settings.enable_pre_call_checks` is on. A 44,995-token request to `bulk-fb4`,
    `fast-fb5` or `plan-paid-fb2` (qwen3:4b) was refused in 0.0 s with ContextWindowExceededError.
    The same request to `agent` (qwen3:8b) went to Ollama and sat out the 300 s timeout, twice.
  * Why: `Router.get_router_model_info` looks the deployment up as `ollama_chat/qwen3:8b` in
    `litellm.model_cost`. When the router registers a deployment, `register_model` first asks for
    "built-in" info, which for Ollama is Ollama's own /api/show, keyed `qwen3:8b` - so the row's
    `max_input_tokens` lands under the bare `qwen3:8b` and the `ollama_chat/` key is never written.
    Only a second deployment of the same model writes the full key (its built-in lookup no longer
    matches). qwen3:4b has four rows, qwen3:8b and qwen2.5-coder:7b one each. The lookup then raises
    "This model isn't mapped yet", `_pre_call_checks` swallows it (`except Exception` -> log, keep
    the deployment), and a room-sized prompt goes to a model that cannot read it in any timeout.

What this does: before each request, every local deployment (registry `access: local`) the running router holds is
given a `litellm.model_cost` entry under its full key with the smallest `max_input_tokens` its rows
declare (and a zero price - it is local). It does nothing when the entries are already there, which is
every call after the first; this first pass never touches a hosted model. The row's own `model_info` still wins in
`get_router_model_info`, so this only makes the lookup succeed - it does not choose the limit.

Alias routes. Measured 2026-09-24 on the same
gateway: 624 "This model isn't mapped yet. model=openrouter/free" tracebacks in 24 h, every one from
`_pre_call_checks` -> `get_router_model_info`, for the one deployment `openrouter/openrouter/free`
(OpenRouter's free auto-router, then head of `plan`). `get_llm_provider` strips the prefix to
`openrouter/free`; because that already starts with `openrouter/`, the router looks up exactly
`openrouter/free`, which no price map carries - the built-in entry is `openrouter/openrouter/free`, and
the router's own registration writes `openrouter/openrouter/openrouter/free`. The row's `model_info`
(`max_input_tokens: 200000`) cannot help: the lookup raises before the row is merged, so the context check
was skipped on every call to the lane head. Tried on a throwaway `Router` with the live model_list: the
row's `model_info` alone, with a zero price, and with `base_model` all still fail; a `model_cost` entry
under the looked-up key is the one thing that makes it succeed.

So, second pass, for every other deployment: compute the key `get_router_model_info` will ask for, and when
that lookup fails, register it with the row's declared `max_input_tokens` (the smallest over its rows) and
the non-price fields of the built-in entry for the full model string when there is one (mode, tool
support). A price is copied only for a route that is free by its name (its account's free band, registry data) and whose
built-in entry says zero; any other alias gets no price at all, because an unpriced model must not read as
free (`openrouter/openrouter/auto` is listed at 0 in the built-in map and routes to paid models).
"""
import os
import sys

import litellm
from litellm.integrations.custom_logger import CustomLogger

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        sys.path.insert(0, _base)
        break
import provider_map                                                # noqa: E402


def _say(text):
    try:
        sys.stderr.write("local_window: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                             # noqa: BLE001 - never break a request
        pass


def _router():
    try:
        from litellm.proxy.proxy_server import llm_router
        return llm_router
    except Exception:                                             # noqa: BLE001
        return None


def _windows(router):
    """{local route: smallest declared max_input_tokens} over the router's deployments."""
    out = {}
    for item in getattr(router, "model_list", None) or []:
        try:
            params = item.get("litellm_params") or {}
            info = item.get("model_info") or {}
            model = str(params.get("model") or "")
            limit = info.get("max_input_tokens")
        except Exception:                                         # noqa: BLE001 - a typed entry, skip it
            continue
        if provider_map.is_local(model, params.get("api_base")) and isinstance(limit, int) and limit > 0:
            out[model] = min(limit, out.get(model, limit))
    return out


# an-alias-route-has-a-window-the-lookup-can-read >>
PRICE_WORDS = ("cost", "price")


def _free_by_name(model):
    """A route whose own id says it is free (`provider_map.free_route`: its account's free band, or a band's tag on the id - registry data)."""
    return provider_map.free_route({"model": str(model or "")})


def lookup_key(item):
    """(key, provider) that `Router.get_router_model_info` hands to `litellm.get_model_info` for this
    deployment, or (None, None) where it does something else (azure, wildcards) or cannot be read.
    Restated from router.py (1.99.0): get_llm_provider strips the prefix, and the provider is put back
    only when the stripped id does not already start with it."""
    try:
        from litellm.types.router import LiteLLM_Params
        params = item.get("litellm_params") or {}
        if not isinstance(params, LiteLLM_Params):
            params = LiteLLM_Params(**params)
        bare, provider, _key, _base = litellm.get_llm_provider(model=params.model, litellm_params=params)
    except Exception:                                             # noqa: BLE001 - unreadable, leave it
        return None, None
    if not bare or not provider or provider == "azure" or "*" in bare:
        return None, None
    return (bare if bare.startswith(provider + "/") else "%s/%s" % (provider, bare)), provider


def _aliases(router):
    """{lookup key: entry to register} for every non-local deployment whose pre-call lookup fails now."""
    windows, sources = {}, {}
    for item in getattr(router, "model_list", None) or []:
        try:
            params = item.get("litellm_params") or {}
            model = str(params.get("model") or "")
            limit = (item.get("model_info") or {}).get("max_input_tokens")
        except Exception:                                         # noqa: BLE001 - a typed entry, skip it
            continue
        if not model or provider_map.is_local(model, params.get("api_base")):
            continue
        key, provider = lookup_key(item)
        if key is None:
            continue
        try:
            litellm.get_model_info(model=key)
            continue                                              # the lookup already succeeds
        except Exception:                                         # noqa: BLE001 - this is the case we fix
            pass
        base = litellm.model_cost.get(model) or {}
        if not (isinstance(limit, int) and limit > 0):
            limit = base.get("max_input_tokens")
        if not (isinstance(limit, int) and limit > 0):
            continue                                              # no window anywhere: nothing true to say
        windows[key] = min(limit, windows.get(key, limit))
        sources.setdefault(key, (model, provider, base))
    out = {}
    for key, limit in windows.items():
        model, provider, base = sources[key]
        entry = {k: v for k, v in base.items() if not any(word in k for word in PRICE_WORDS)}
        entry.update({"max_input_tokens": limit, "litellm_provider": provider,
                      "mode": base.get("mode") or "chat"})
        if (_free_by_name(model) and base.get("input_cost_per_token") == 0
                and base.get("output_cost_per_token") == 0):
            entry.update({"input_cost_per_token": 0, "output_cost_per_token": 0})
        out[key] = entry
    return out
# << an-alias-route-has-a-window-the-lookup-can-read


_seen = {"router": None, "keys": (), "aliases": {}}   # an-alias-route-has-a-window-the-lookup-can-read: +aliases


def ensure(router=None):
    """Write the missing full keys. Returns how many were written."""
    router = router or _router()
    if router is None:
        return 0
    if _seen["router"] is not router:
        _seen["router"], _seen["keys"] = router, tuple(sorted(_windows(router).items()))
        _seen["aliases"] = _aliases(router)   # an-alias-route-has-a-window-the-lookup-can-read
    missing = [(k, v) for k, v in _seen["keys"] if (litellm.model_cost.get(k) or {}).get("max_input_tokens") != v]
    # an-alias-route-has-a-window-the-lookup-can-read >>
    stale = [(k, e) for k, e in sorted(_seen["aliases"].items())
             if (litellm.model_cost.get(k) or {}).get("max_input_tokens") != e["max_input_tokens"]]
    if not missing and not stale:
        return 0
    # << an-alias-route-has-a-window-the-lookup-can-read
    for key, limit in missing:
        entry = litellm.model_cost.setdefault(key, {})
        entry.update({"max_input_tokens": limit, "litellm_provider": key.split("/", 1)[0], "mode": "chat"})
        entry.setdefault("input_cost_per_token", 0)
        entry.setdefault("output_cost_per_token", 0)
    # an-alias-route-has-a-window-the-lookup-can-read >>
    for key, wanted in stale:
        litellm.model_cost.setdefault(key, {}).update(wanted)
    missing = missing + [(k, e["max_input_tokens"]) for k, e in stale]
    # << an-alias-route-has-a-window-the-lookup-can-read
    try:
        from litellm.utils import _invalidate_model_cost_lowercase_map
        _invalidate_model_cost_lowercase_map()                    # the lookup caches sit behind this
    except Exception:                                             # noqa: BLE001
        try:
            litellm.get_model_info.cache_clear()
        except Exception:                                         # noqa: BLE001
            pass
    _say("registered %s so the pre-call context check can read them"
         % ", ".join("%s=%d" % kv for kv in missing))
    return len(missing)


class LocalWindow(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        try:
            ensure()
        except Exception as error:                                # noqa: BLE001 - never break a request
            _say("could not register: %s" % str(error)[:160])
        return data


handler = LocalWindow()
try:
    import hookstate
    hookstate.loaded("local_window")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
_say("loaded")
