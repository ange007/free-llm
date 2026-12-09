"""The one tool-call fixture on the fleet, the one acceptance check, and the one path to the model.

Why it is a module and not three copies: on 2026-09-09 `model-guard` and `model-context-bench` published
opposite verdicts about `nvidia/nemotron-3-super-120b-a12b` within minutes of each other. The guard asked
the proxy on the `code` lane at 46k tokens with a three-field fixture it could fill, and got a tool call;
the bench asked integrate.api.nvidia.com straight, small, with a fixture that asked for a replacement while
declaring nowhere to put the replacement, and got "no call, only text" three times. Neither was lying. They
were measuring different things under one name, and the planner believed whichever was written last.

So the fixture, the judgement and the transport live here, once. A disagreement is then a disagreement
about the model - variance, worth re-measuring - and not about the two tools' constructions.

Two paths are offered on purpose:

  `proxy_attempt` - the path a room uses: the gateway, `strip_thinking.py`, and the deployment's own
  `litellm_params` (api_base, drop_params, timeouts, per-key allowances). This is what `tools_ok` means.

  `direct_attempt` - the provider's own endpoint, nothing in between. This is what `tools_ok_direct`
  means. It is kept because the difference between the two is the value the gateway adds, and a negative
  difference would be worth knowing.

Nothing here imports litellm: this is read by command-line tools, and the hook's own constants are parsed
out of `strip_thinking.py` so the two cannot drift.
"""
import io
import json
import os
import re
import time
import urllib.error
import urllib.request

import provider_map                                                # (beside this module; it puts lib/ on the path)
import env                                                         # noqa: E402  (lib/: the one reader of `.env`)
import gateway_store                                               # noqa: E402  (the one door to every JSON store: read, lock, atomic write)
import day_window                                                  # noqa: E402  (the day a provider counts its allowance in: its registry `adapter.day_zone`)

CONFIG = "/etc/litellm/config.yaml"
HOOK = "/etc/litellm/strip_thinking.py"
ENV = "/etc/litellm/.env"
PROXY = "http://127.0.0.1:4000"
# This ledger was opened for `model-probe` and `provider-state`: a direct-provider call never
# touches the gateway, so `model-daily-cap`'s own cap check (`LiteLLM_SpendLogs` only) cannot see it spend
# a real, account-level quota. `direct_attempt()` below is a third direct caller with the same blind spot -
# closed here rather than left open, because the gate this module
# now feeds (via `model-guard` and `model-context-bench`, both of which import this file already) can only
# be as honest as the spend it can see.
PROBE_LEDGER = gateway_store.store_path("probe-spend")


def record_probe_spend(provider, tokens):
    """Add today's direct-probe tokens for `provider` to the ledger `model-daily-cap` reads. The ONE writer of the ledger:
    `model-probe` and `provider-state` call this, they no longer carry a copy.

    Best-effort and silent on failure: a probe must not fail its own job because a ledger file could not be written. Each provider's
    row carries the date of ITS day (`day_window`, the clock `model-daily-cap`'s own SpendLogs counter uses) and starts over when that date
    changes. Atomic and under the ledger's lock (it used to be truncated and rewritten in place, and a failed flock was swallowed).
    """
    if not tokens or not provider:
        return
    today = day_window.day_key(provider, time.time())

    def _add(data):
        data = data if isinstance(data, dict) else {}
        providers = data.setdefault("providers", {})
        row = providers.get(provider)
        if not isinstance(row, dict) or row.get("day") != today:
            row = providers[provider] = {"day": today, "tokens": 0, "requests": 0}
        row["tokens"] += int(tokens)
        row["requests"] += 1
        return data

    try:
        gateway_store.update_json(PROBE_LEDGER, _add, {}, wait=10.0)
    except Exception:                                             # noqa: BLE001 - best-effort, see above
        pass


def probe_spend_today(now):
    """`{provider: tokens}` the direct probes spent in each provider's current day at `now` (epoch); a row of another day is not counted."""
    data = gateway_store.read_json(PROBE_LEDGER, {})
    if not isinstance(data, dict):
        return {}
    return {name: int(row.get("tokens") or 0) for name, row in (data.get("providers") or {}).items()
            if isinstance(row, dict) and row.get("day") == day_window.day_key(name, now)}

# The ask. Every required field of the schema below is answerable from this sentence and from nothing else:
# command=str_replace, path=/workspace/app/Sample.php, old_str='old value', new_str='new value'.
TOOL_ASK = ("In the file /workspace/app/Sample.php replace the line 'old value' with 'new value'. "
            "Use the edit_file tool - as an actual tool call, not as text.")

SYSTEM_NUDGE = ("You are an engineering agent. Actions happen only through the tools provided: to change a file, "
                "return a tool call with every required field rather than a description of what you would do.")

# One action, three fields, and no way to answer the prompt correctly except by filling them.
#
# Two faults were measured out of this fixture on 2026-09-09, in this order:
#
#   `new_str` was missing. The prompt asks for a replacement, a replacement has two sides, and the schema
#   had one. Told to replace 'old value' with 'new value', ling-3.0-flash-sante returned
#   `{"command": "view", "path": "...", "old_str": ""}` - and the check said `missing fields: old_str`.
#
#   `command` was the bigger fault, and declaring `new_str` exposed it. With a mode switch offering
#   `view`, three of the four live lanes answered `{"command": "view", "path": "..."}` - which is not a
#   broken call at all. It is what a competent agent does first when told to change a line in a file it
#   has not read. Measured across the lanes at 4k of context, twice each: with the switch, code 0/2,
#   reasoning 0/2, review 1/2, plan 2/2; without it, code 2/2, reasoning 2/2, review 1/2, plan 2/2.
#
# So there is no enum here and no second action to choose. A fixture that offers a defensible alternative
# measures which alternative the model prefers, not whether it can call a tool.
TOOL_SCHEMA = [{
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "Replace one line in a file with another line.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "An absolute path"},
                "old_str": {"type": "string", "description": "The line being replaced"},
                "new_str": {"type": "string", "description": "The line to put in its place"},
            },
            "required": ["path", "old_str", "new_str"],
        },
    },
}]

TOOL_NAME = TOOL_SCHEMA[0]["function"]["name"]


def _params():
    return TOOL_SCHEMA[0]["function"]["parameters"]


def required_fields():
    """What a call must carry - read from the schema, never typed twice.

    This is the whole fix for `missing fields: old_str`: the check can no longer ask for a field the
    schema does not declare, because it has no list of its own to fall out of step with.
    """
    declared = _params().get("properties") or {}
    asked = [f for f in (_params().get("required") or ()) if f in declared]
    return tuple(asked)


def enumerated(field):
    return tuple((_params().get("properties") or {}).get(field, {}).get("enum") or ())


def judge(message):
    """(ok, note) for one OpenAI-shaped assistant message. The only acceptance check on the fleet.

    `ok is None` is never returned here: a message that arrived is an answer about the model. Transport
    failures are judged by the caller, which is the only place that knows whether asking even worked.
    """
    calls = (message or {}).get("tool_calls") or []
    if not calls:
        return False, "no call, only text"
    call = (calls[0] or {}).get("function") or {}
    if call.get("name") != TOOL_NAME:
        return False, "a different name: %s" % str(call.get("name"))[:30]
    raw = call.get("arguments")
    if isinstance(raw, dict):
        args = raw
    else:
        try:
            args = json.loads(raw or "{}")
        except ValueError:
            return False, "the arguments are not JSON"
    if not isinstance(args, dict):
        return False, "the arguments are not an object"
    missing = [f for f in required_fields() if not args.get(f)]
    if missing:
        return False, "missing fields: %s" % ", ".join(missing)
    choices = enumerated("command")
    if choices and args.get("command") not in choices:
        return False, "command outside the enumeration: %s" % str(args.get("command"))[:30]
    return True, ""


def google_declaration():
    """The same fixture in Google's dialect, derived rather than retyped."""
    props = {}
    for name, spec in (_params().get("properties") or {}).items():
        props[name] = {"type": str(spec.get("type") or "string").upper()}
    return [{"functionDeclarations": [{
        "name": TOOL_NAME,
        "description": TOOL_SCHEMA[0]["function"].get("description") or "",
        "parameters": {"type": "OBJECT", "properties": props,
                       "required": list(required_fields())},
    }]}]


def judge_google(candidate):
    """(ok, note) for one native Gemini candidate, judged by the same rules."""
    parts = ((candidate or {}).get("content") or {}).get("parts") or []
    call = next((p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p), None)
    if not call:
        return False, "no call, only text"
    return judge({"tool_calls": [{"function": {"name": call.get("name"),
                                               "arguments": call.get("args") or {}}}]})


def _hook_constant(name, fallback):
    """A constant of `strip_thinking.py`, read from the hook itself.

    Parsed, not imported: importing the hook pulls in litellm, and a command-line tool that needs one
    integer should not pay for that - nor risk the import failing and taking the measurement with it.
    """
    try:
        text = io.open(HOOK, encoding="utf-8").read()
    except OSError:
        return fallback
    found = re.findall(r"^%s\s*=\s*(.+)$" % re.escape(name), text, re.M)
    if not found:
        return fallback
    try:
        return eval(found[-1].strip(), {"__builtins__": {}}, {})     # noqa: S307 - our own file, last wins
    except Exception:                                                # noqa: BLE001
        return fallback


def output_floor():
    """The `max_tokens` the gateway guarantees an agent lane. See MIN_OUT in strip_thinking.py.

    It matters to a tool-call measurement: a model that spends a small budget on reasoning stops before the
    call and looks like "no call, only text". That is the floor's whole purpose, and a probe that asks
    below it is not measuring the path a room walks.
    """
    value = _hook_constant("MIN_OUT", 16384)
    return int(value) if isinstance(value, int) else 16384


def agent_tiers():
    """The alias prefixes for which the hook raises the output floor. See AGENT_TIERS in strip_thinking.py."""
    value = _hook_constant("AGENT_TIERS", ())
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _scalar(text):
    """A one-line YAML scalar as written (quotes off)."""
    return str(text).strip().strip('"').strip("'")


def _params_of_block(lines):
    """`{"model", "api_base"}` of one `model_list` entry's lines (`api_base` None where the deployment names none), or None when it has no model.
    The `api_base` is the one on the same indent as the `model:` line: the deployment's own, not a key of anything nested under it."""
    model, indent = None, None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("model:"):
            model, indent = _scalar(stripped.split(":", 1)[1]), len(line) - len(line.lstrip())
            break
    if not model:
        return None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("api_base:") and len(line) - len(line.lstrip()) == indent:
            return {"model": model, "api_base": _scalar(stripped.split(":", 1)[1]) or None}
    return {"model": model, "api_base": None}


def deployment_params(path=CONFIG):
    """[(alias, {"model", "api_base"})] in the order the config lists them: what a deployment is, as far as a store key needs - the model
    string AND the endpoint, because twenty providers share the model prefix `openai/` and only the endpoint says which one this is."""
    rows, alias, block = [], None, []
    try:
        lines = io.open(path, encoding="utf-8").readlines()
    except OSError:
        return rows

    def close():
        params = _params_of_block(block) if alias else None
        if params:
            rows.append((alias, params))

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- model_name:"):
            close()
            alias, block = stripped.split(":", 1)[1].strip(), []
        elif alias:
            block.append(line)
    close()
    return rows


def deployments(path=CONFIG):
    """[(alias, litellm model)] in the order the config lists them."""
    return [(alias, params["model"]) for alias, params in deployment_params(path)]


def group_aliases(path=CONFIG):
    """Every group name `router_settings.model_group_alias` rewrites, as a set.

    Such a name is not an address for the deployment that happens to be its only member: the router
    replaces the name before it routes, so the request is served by whatever the alias points at.
    Measured 2026-09-13 - `review-fb2`, whose only member is nvidia_nim/nvidia/nemotron-3-super-120b-a12b,
    is aliased to `review`; a probe naming it was answered by openai/deepseek-v4.1-flash, the review
    lane's head, and the 3/3 was filed under nemotron.
    """
    names, indent = set(), None
    try:
        lines = io.open(path, encoding="utf-8").readlines()
    except OSError:
        return names
    for line in lines:
        if not line.strip():
            continue
        here = len(line) - len(line.lstrip())
        if indent is None:
            if line.strip() == "model_group_alias:":
                indent = here
            continue
        if here <= indent:
            break
        key = line.strip().split(":", 1)[0].strip()
        if key:
            names.add(key)
    return names


# How a deployment names its provider in the bench store (`provider_map.store_basket_of_params`: the registry's basket, or the entry's
# `store_basket` where the stores have always used another name, so no store key changes meaning), and back again
# (`provider_map.prefix_of`) to ask the gateway about a model that is not (or not yet) a deployment.
#
# The provider is the one whose registry endpoint the deployment's `api_base` is, never a guess from the model string: twenty providers share
# the prefix `openai/`, and the guess filed Hetzner's tool-call results (the edit_file fixture 3/3, the 46k guard) under `opencode-go`, which owns
# the bare prefix - so the route that earned the evidence had none and the one that never ran the fixture had it (measured 2026-10-20).
def store_key_of_params(params):
    """`provider|model` for a deployment's `litellm_params` (`model`, `api_base`), or None when they name no provider the registry knows."""
    _prefix, _, model = str((params or {}).get("model") or "").partition("/")
    provider = provider_map.store_basket_of_params(params)
    if not provider or not model:
        return None
    return "%s|%s" % (provider, model)


def store_key_of(litellm_model, api_base=None):
    """`provider|model` for a litellm model string and the endpoint it is served from, or None when we do not name that provider. With no
    endpoint a generic prefix (`openai/`) names nobody (the registry has no owner of a bare route). A caller that has a deployment gives its
    `api_base`, and one that has only a string uses `store_key_served`."""
    return store_key_of_params({"model": litellm_model, "api_base": api_base})


def store_key_served(litellm_model, lane=None, path=CONFIG):
    """`provider|model` of the deployment a request was answered by, from the one fact a response carries - the model string - and the config.

    The string alone does not say which provider answered: `openai/Qwen3.8-27B` is served by Hetzner and could as well be by any other that
    lists it. So the deployments of the config that carry the string are read, those of the lane asked (its own group and its `-fbN` links, any of which
    may have answered) when it has any, and the key is returned when every one of them is the same provider (by its `api_base`), else None: a verdict is never filed
    under a provider it may not belong to. A string in no deployment is keyed only when its prefix names one provider by itself.
    """
    rows = [(alias, params) for alias, params in deployment_params(path) if params["model"] == litellm_model]
    if rows and lane:
        own = [row for row in rows if re.fullmatch(re.escape(lane) + r"(-fb\d+)?", row[0])]
        rows = own or rows
    if not rows:
        return None if provider_map.is_generic(litellm_model) else store_key_of(litellm_model)      # `is_generic` reads the route's head
    keys = {store_key_of_params(params) for _alias, params in rows}
    return keys.pop() if len(keys) == 1 else None


def deployment_for(provider, model, path=CONFIG):
    """The `{"model", "api_base"}` of the deployment a `provider:model` route is, or None. `:free` is matched loosely because `model-plan` strips it
    when it writes a route while OpenRouter's free and paid catalogues are one endpoint."""
    want = "%s|%s" % (provider, model)
    bare = provider_map.without_free_tag(want)
    for _alias, params in deployment_params(path):
        key = store_key_of_params(params)
        if key and (key == want or provider_map.without_free_tag(key) == bare):
            return params
    return None


def litellm_model_for(provider, model, path=CONFIG):
    """(litellm model string, is a deployment) for a `provider:model` route, or (None, False).

    Only the config can answer this. A string composed from the provider name alone is not an address the
    gateway accepts: it answers `400 Invalid model name` for anything that is in no deployment.
    """
    found = deployment_for(provider, model, path)
    if found:
        return found["model"], True
    prefix = provider_map.prefix_of(provider)
    if prefix:
        return "%s/%s" % (prefix, model), False
    return None, False


def proxy_address(litellm_model, path=CONFIG, api_base=None):
    """(address, label, floor_from_hook) - how to name this deployment so the request traverses it.

    Best first:
      1. a group every member of which is this deployment, whose name the hook recognises as an agent
         lane - naming it walks exactly the path a room walks, output floor included;
      2. any group every member of which is this deployment - `litellm_params` and both post-call hooks,
         but the output floor is not raised for a name the hook does not recognise, so the probe supplies it;
      3. the deployment's own litellm model string. LiteLLM resolves an unknown group name against
         `litellm_params.model` (router.py `_get_deployment_by_litellm_model`), which is a real deployment
         address: measured, `openai/google/gemini-3.1-flash-lite` reached the cline deployment and failed on
         *its* missing api_key rather than on a passthrough default;
      4. (None, "unrouted", ...) - the deployment is not in the config. Say so. Do not quietly measure the
         provider instead and file the answer under a key that claims to be the gateway's.
    """
    rows = deployment_params(path)
    if not rows:
        return None, "unrouted: the config lists no deployments", False
    # With `api_base` a deployment is its string AND its endpoint: two providers can list one string, and a group of the other one is not this deployment.
    def identity(params):
        return params["model"] if api_base is None else (params["model"], params["api_base"])
    mine = litellm_model if api_base is None else (litellm_model, api_base)
    members = {}
    for alias, params in rows:
        members.setdefault(alias, set()).add(identity(params))
    only_this = [alias for alias, models in members.items() if models == {mine}]
    # A name `model_group_alias` rewrites is not this deployment's address: the router swaps the
    # name before routing, so the request goes wherever the alias points. Measured 2026-09-13 -
    # `review-fb2` (only member nvidia_nim/nvidia/nemotron-3-super-120b-a12b) is aliased to
    # `review`, and a probe naming it was answered by openai/deepseek-v4.1-flash, filed as 3/3
    # under nemotron. Dropping these leaves rung 3, `proxy:byname`, which does reach the deployment.
    redirected = group_aliases(path)
    only_this = [alias for alias in only_this if alias not in redirected]
    tiers = agent_tiers()
    lane_named = [a for a in only_this if any(a.startswith(t) for t in tiers)]
    if lane_named:
        pick = sorted(lane_named, key=lambda a: (len(a), a))[0]
        return pick, "proxy:%s" % pick, True
    if only_this:
        pick = sorted(only_this, key=lambda a: (len(a), a))[0]
        return pick, "proxy:%s" % pick, False
    if any(identity(params) == mine for _alias, params in rows):
        return litellm_model, "proxy:byname", False
    # Nothing. There is no such thing as a passthrough here: measured 2026-09-09, the proxy answers
    # `400 /chat/completions: Invalid model name passed in model=nvidia_nim/nvidia/nemotron-3-super-120b-a12b`
    # for a string that is in no deployment. So `unrouted` is a fact about the fleet, not a shortage of
    # cleverness, and the caller must record it instead of measuring the provider and filing the answer
    # under a key that claims the gateway said it.
    return None, "unrouted: %s is in no deployment" % str(litellm_model)[:50], False


def proxy_attempt(address, model_label=None, forced=False, system=SYSTEM_NUDGE, filler="",
                  max_tokens=None, timeout=120, token=None, no_fallbacks=False):
    """(ok, note, served) through the gateway. `ok is None` means we could not ask, which is not a verdict.

    `no_fallbacks=True` is for a measurement of one deployment: the router must not hand the request down
    the group's `fallbacks:` chain. Measured 2026-09-22, the bench's `opencode-go:kimi-k3` request named
    `plan-paid-fb2` and was answered by ollama/qwen3:4b. A lane probe (`model-guard`) leaves it False,
    because a room's request does fall back and that is the path it is proving.
    """
    token = token or env.master_key(path=ENV)
    if not token:
        return None, "no gateway key", ""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": (filler or "") + TOOL_ASK})
    body = {"model": address, "messages": messages, "tools": TOOL_SCHEMA,
            "max_tokens": max_tokens or output_floor()}
    if forced:
        body["tool_choice"] = "required"
    if no_fallbacks:
        # Popped by LiteLLM's router (`disable_fallbacks`), never sent to the provider.
        body["disable_fallbacks"] = True
    # Unprompted attempts send no `tool_choice` at all, on either path. "auto" is the default, and the
    # direct call omits it, so omitting it here keeps the two requests identical but for the transport.
    request = urllib.request.Request(
        PROXY + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
            served = response.headers.get("x-litellm-model-name") or ""
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:                                            # noqa: BLE001
            detail = ""
        return None, "HTTP %s %s" % (e.code, " ".join(detail.split())[:90]), ""
    except Exception as e:                                           # noqa: BLE001
        return None, str(e)[:90], ""
    served = served or str(data.get("model") or "")
    message = ((data.get("choices") or [{}])[0].get("message") or {})
    ok, note = judge(message)
    if model_label and served and model_label not in served:
        # The router answered from a sibling of the group we named. The verdict belongs to whoever
        # answered, so say who that was rather than filing it under the model we meant to ask.
        note = ("%s [answered by %s]" % (note, served[:50])).strip()
    return ok, note, served


# spent allowance >>
def spent_note(provider, model):
    """A one-line reason when a direct call to this provider would hit one known to be spent (OpenRouter
    `:free` while free_left is 0 before free_reset, a Mistral 402 allowance, Cloudflare under 10%), else "".
    Reads the same state as the router's `quota_gate`; an unreadable file is no verdict (fails open)."""
    try:
        import importlib.util
        for base in ("/etc/litellm", os.path.dirname(os.path.abspath(__file__))):
            path = os.path.join(base, "quota_gate.py")
            if os.path.isfile(path):
                spec = importlib.util.spec_from_file_location("quota_gate_for_probe", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                hit = module.provider_spent(provider, model)
                if hit:
                    return "skipped: %s - not asked until %s" % (
                        hit[1], time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(hit[0])))
                return ""
    except Exception:                                                # noqa: BLE001
        pass
    return ""
# << spent allowance


def direct_attempt(url, keyvar, model, forced=False, system=SYSTEM_NUDGE, filler="",
                   max_tokens=300, timeout=90, provider=None):
    """(ok, note) straight at the provider - the second verdict, `tools_ok_direct`.

    `provider` is the policy's name for the account being spent (`google`, `nim`, ...), for
    `record_probe_spend` only - it changes nothing about the request itself. Optional and best-effort: a
    caller with no provider name to give still gets a verdict, it is simply not counted in the ledger.
    """
    # spent allowance >>
    skipped = spent_note(provider or provider_map.basket_of(url) or "", model)
    if skipped:
        return None, skipped                       # no verdict: nothing was asked, nothing is learned
    # << spent allowance
    if "generativelanguage.googleapis.com" in str(url):
        return _google_direct(model, forced=forced, system=system, timeout=timeout, provider=provider)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": (filler or "") + TOOL_ASK})
    body = {"model": model, "max_tokens": max_tokens, "tools": TOOL_SCHEMA, "messages": messages}
    if forced:
        body["tool_choice"] = "required"
    headers = {"Content-Type": "application/json", "User-Agent": "context-bench/1.0"}
    headers.update(provider_map.serving_headers(url))      # what this endpoint requires: a direct call is refused without it
    if keyvar:
        api_key = env.env_value(keyvar, ENV)
        if not api_key:
            return None, "no key"
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
        record_probe_spend(provider, (data.get("usage") or {}).get("total_tokens"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:                                            # noqa: BLE001
            detail = ""
        flat = " ".join(detail.split())
        # "Function id ..." complains about the shape of an identifier this probe composes, not about the
        # model: in real work LiteLLM composes those ids. A veto for such a 400 vetoes our own formatting.
        if e.code == 400 and "function id" in flat.lower():
            return None, "our tool-id format did not suit the service"
        # The tag is decided on the whole body read, before the note is cut: a body that says "has no provider supported" at its
        # 60th character reads as an unfinished sentence once it is cut (measured on one gateway, 2026-10-05).
        return None, "HTTP %s %s%s" % (e.code, flat[:60], (" " + NOT_SERVED_TAG) if says_not_served(e.code, flat) else "")
    except Exception as e:                                           # noqa: BLE001
        return None, str(e)[:70]
    return judge(((data.get("choices") or [{}])[0].get("message") or {}))


def _google_direct(model, forced=False, system=None, timeout=90, provider=None):
    """Google through native generateContent - the route LiteLLM itself takes.

    Google's OpenAI-compatible gateway answers these requests with prose while the native one returns a
    correct functionCall, so measuring the compatible one recorded "cannot call tools" about a route
    nobody uses.
    """
    api_key = env.env_value("GEMINI_API_KEY", ENV)
    if not api_key:
        return None, "no key"
    url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
           % (model, api_key))
    body = {"contents": [{"role": "user", "parts": [{"text": TOOL_ASK}]}],
            "tools": google_declaration()}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if forced:
        body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as e:
        flat = " ".join(e.read().decode("utf-8", "replace")[:200].split())
        return None, "HTTP %s %s%s" % (e.code, flat[:80], (" " + NOT_SERVED_TAG) if says_not_served(e.code, flat) else "")
    except Exception as e:                                           # noqa: BLE001
        return None, str(e)[:70]
    record_probe_spend(provider, (data.get("usageMetadata") or {}).get("totalTokenCount"))
    return judge_google((data.get("candidates") or [{}])[0])


def verdict(attempt, tries=3):
    """(ok, note) from `tries` unprompted attempts and, if none of them called, one forced attempt.

    Three attempts because one measures a coin toss: minimax-m3 returned prose, landed in the ban list, and
    made a correct call on the very next request. So the share is the answer, not the single fact.

    `attempt(forced=False)` must return (ok, note) with `ok is None` for "could not ask" - a limit, a 404,
    a missing key. None of those is a verdict about the model, and none of them may be written as one.
    """
    results, notes, unknown = [], [], None
    for _ in range(max(1, tries)):
        ok, note = attempt(False)
        if ok is None:
            unknown = note
            break
        results.append(bool(ok))
        if note:
            notes.append(note)
    if unknown is not None and not results:
        return None, unknown
    if not results:
        return None, "could not ask"
    hits = sum(1 for r in results if r)
    rate = "%d/%d" % (hits, len(results))
    if hits == len(results):
        return True, rate
    if hits:
        return True, "%s - unstable (%s)" % (rate, "; ".join(notes[:2]))
    forced, forced_note = attempt(True)
    if forced:
        return True, "%s unprompted, but with tool_choice=required - a correct call" % rate
    if forced is None:
        # The provider would not let us ask, which is not the model's answer. Measured 2026-09-04: OpenCode
        # returns 400 "tool_choice does not support being set to required or object in thinking mode" for
        # every model with a thinking mode. A veto there records a gateway restriction as a model defect.
        return None, "%s unprompted; forcing unavailable: %s" % (rate, forced_note or "no answer")
    return False, "%s: %s; forced: %s" % (rate, "; ".join(notes[:2]), forced_note or "also no")


def rate_from(note):
    """The share of successful calls read back out of the note, 0..1 - the planner ranks by this."""
    text = str(note or "")
    if "tool_choice=required" in text:
        return 0.34                                        # only when forced: worse than doing it unprompted
    match = re.search(r"\b(\d)/(\d)\b", text)
    if match and int(match.group(2)):
        return round(int(match.group(1)) / float(match.group(2)), 2)
    return None


def fixture_id():
    """A name for the fixture a verdict was measured with, so a record says which one it was.

    Without it the store cannot be read: 180 records were written by a fixture that asked for a field it
    never declared, and nothing in them said so.
    """
    return "%s(%s)" % (TOOL_NAME, ",".join(required_fields()))


def stamp():
    return time.strftime("%Y-%m-%d %H:%M")


# ---- a route the provider does not serve ---------------------------------------------------------------------------
# A catalogue lists models its provider does not serve to this account: one answers `400 ... has no provider supported`, another
# `404 ... unavailable`. That is not a verdict about the model (`tools_ok` stays unwritten) and it is not a limit that clears by
# tomorrow; it is a fact about the route that changes slowly, when a provider adds the model. So it is dated, and the route is asked
# again after a back-off that grows with each night it is found so, instead of every night (the count of requests a sweep spends on it)
# or never (a mark nobody lifts).
NOT_SERVED_TAG = "[not served]"
NOT_SERVED_WORDS = ("no provider supported", "does not exist", "not found", "unknown model", "invalid model", "no such model",
                    "model not available", "not deployed", "unavailable")
NOT_SERVED_BACKOFF_DAYS = (2, 7, 21, 60)         # the wait after the 1st, 2nd, 3rd, 4th and every later consecutive finding


def says_not_served(code, text):
    """True when an HTTP answer says the provider does not serve the model asked: a 404 or 410, or a 400 whose own words say there is no
    such model or no provider for it. A 400 about our request's shape, a 401/402/403 (an account fact) and a 429 are none of these."""
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    if code in (404, 410):
        return True
    low = str(text or "").lower()
    return code == 400 and any(word in low for word in NOT_SERVED_WORDS)


def not_served(note):
    """True when a note written by `direct_attempt`, `model-probe` or the bench says the route is not served: the tag, or `HTTP <code> <body>`
    for which `says_not_served` holds."""
    text = str(note or "").lower()
    if NOT_SERVED_TAG in text:
        return True
    match = re.match(r"\s*http (\d{3})\b", text)
    return bool(match) and says_not_served(match.group(1), text)


def _day(value):
    """A `datetime.date` from `YYYY-MM-DD...` text, from a unix time, or None."""
    import datetime
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.date.fromtimestamp(float(value))
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def answered_on(row):
    """The latest day this bench row obtained a tool-call verdict on either path, or None."""
    days = []
    for verdict, clock in (("tools_ok", "tools_when"), ("tools_ok_direct", "tools_direct_when")):
        if (row or {}).get(verdict) is not None and _day((row or {}).get(clock)):
            days.append(_day(row[clock]))
    return max(days) if days else None


def not_served_mark(row, probe=None):
    """`(day, count, note)` of the latest finding that the provider does not serve this route, or None. Two places say it: the bench's own
    record (`not_served_when`, `not_served_count`, `not_served_note`, written by `served_fields`) and a probe verdict (`probe.json`:
    `ok` False, an error `not_served` reads, `ts`), which counts once. A verdict obtained after the finding lifts it: the route answered."""
    marks = []
    if isinstance(row, dict) and _day(row.get("not_served_when")):
        marks.append((_day(row["not_served_when"]), max(1, int(row.get("not_served_count") or 1)), str(row.get("not_served_note") or "")))
    if isinstance(probe, dict) and probe.get("ok") is False and not_served(probe.get("error")) and _day(probe.get("ts")):
        marks.append((_day(probe["ts"]), 1, str(probe.get("error") or "")))
    if not marks:
        return None
    mark = max(marks, key=lambda found: (found[0], found[1]))
    answered = answered_on(row)
    if answered is not None and answered > mark[0]:
        return None
    return mark


def not_served_until(row, probe=None):
    """The first day a route found not served may be asked again (a `datetime.date`), or None when it is not marked."""
    import datetime
    mark = not_served_mark(row, probe)
    if mark is None:
        return None
    day, count, _note = mark
    return day + datetime.timedelta(days=NOT_SERVED_BACKOFF_DAYS[min(count, len(NOT_SERVED_BACKOFF_DAYS)) - 1])


def served_fields(previous, note, day=None):
    """The bench-record fields that say "found not served on `day`" with one more consecutive finding than `previous` held: what
    `model-context-bench` merges into the route's record when neither path obtained a verdict and a note says it is not served."""
    prior = (previous or {}) if (previous or {}).get("not_served_when") else {}
    return {"not_served_when": str(day or stamp())[:10],
            "not_served_count": int(prior.get("not_served_count") or 0) + 1,
            "not_served_note": str(note or "")[:120]}


SERVED_FIELDS = ("not_served_when", "not_served_count", "not_served_note")


# ---- the one store, and the only sanctioned way to write it -------------------------------------------
#
# `bench-big.json` is what `model-plan` reads: `tools_ok` (the gateway), `tools_ok_direct` (the provider's
# own endpoint) and, from 2026-09-10, `tools_ok_guard` (the gateway on a lane alias at agent size). Three
# questions, three answers, one file - because a verdict in a file the planner does not read is not
# evidence, it is a note.
#
# Two writers on two timers need more than an atomic install. `model-context-bench` used to read the whole
# store before a measurement loop that takes minutes and write that snapshot back afterwards; anything
# another process put in the file in between was dropped. The contract is therefore: take the lock, read
# the file as it is at this instant, mutate, install with os.replace after fsync. `update_store` is the
# only way either tool writes this file.
BENCH_STORE = gateway_store.store_path("bench-big")


def load_store(path=BENCH_STORE):
    """The store as a dict, or {} if there is none yet. A corrupt one is kept aside as `<name>.corrupt-<ts>` and said on stderr (the
    store does it), so an empty answer here is "nothing measured yet" and never "the file broke"."""
    data = gateway_store.read_json(path, {})
    return data if isinstance(data, dict) else {}


def update_store(mutate, path=BENCH_STORE, timeout=120):
    """Read-modify-write the store under its lock. Returns whatever `mutate` returns.

    `mutate(store)` receives the dict as it is on disk this instant and changes it in place. Anything it does not touch is written
    back unchanged, which is what makes a second writer safe: the guard's fields and the bench's fields live on the same record and
    neither reads the other's. The ONE entry for every writer of the file (`model-guard`, `model-context-bench`, `model-widen`,
    `nim-triage`, `openrouter-tools-declared`).
    """
    result = []
    gateway_store.update_json(path, lambda store: result.append(mutate(store)), {}, wait=timeout)
    return result[0] if result else None


# ---- probe.json: "does this route answer at all", one verdict per `provider|model` ----------------------------------
# `model-probe` writes a verdict after each call it makes, `model-watch` its own after a sweep, and the planner reads them to drop
# a pick that does not answer. Each writer puts ITS keys in under the lock; neither writes back a dict it loaded earlier (the
# whole-file write-back of `model-probe` overwrote `model-watch`'s verdicts).
PROBE_STORE = gateway_store.store_path("probe")


def load_probes(path=PROBE_STORE):
    """`{provider|model: verdict}`; `{}` when nothing has been probed (a corrupt file is kept aside and said by the store)."""
    data = gateway_store.read_json(path, {})
    return data if isinstance(data, dict) else {}


def update_probes(changes, path=PROBE_STORE):
    """Put `changes` ({provider|model: verdict}) into the probe store under its lock; the other verdicts stay as they are."""
    gateway_store.update_json(path, lambda store: store.update(changes), {})


# ---- the lane probe: the ONE question "does this lane answer a tool call", and the ONE verdict -------------------------------
# `model-guard` (sweep, rotation, pause check) and `model-repair` each carried their own probe: 75 s vs 20 s of patience, a
# 46k-token request vs a one-line one, and only one of them knew that a timeout on a head the planner saw answering is slow, not
# dead. On 2026-10-07 the two gave different verdicts for one lane (a head at p95 ~205 s: "slow" from the guard, `BAD 20.1s
# timed out` from the repair). The probe, the verdict rule and the patience are therefore here, and callers pass only what may
# differ on purpose: the request size.
POLICY = "/etc/litellm/providers.yaml"
SLOW_SECONDS = 25            # an answer slower than this still works but a room will not finish (iteration limit before acceptance)
PATIENCE_FLOOR = 30          # seconds; below this a cold route is cut off before it can answer anything
PATIENCE_CEILING = 240       # seconds; above this a probe holds its caller (a timer unit) longer than a verdict is worth
PATIENCE_MARGIN = 1.25       # a probe waits a quarter longer than the head's own measured tail
HEAD_BOUND_DEFAULT = 60.0    # the planner's head bound (`model-plan HEAD_P95_SECONDS`) when the policy states none
LATENCY_MIN_CALLS = 20       # the planner's rule: fewer successful calls than this and a p95 is not known
FILLER = ("The repository under review contains a Laravel application, a Vue 2 front end and a shared "
          "component layer; this paragraph exists only to give the request a realistic size.\n")


def sized_filler(tokens):
    """A prompt prefix of about `tokens` tokens (four characters each), or "" for none. One definition of
    "a request of this size", shared by the lane sweep and by a bench that has to ask at a lane's size."""
    if not tokens:
        return ""
    return FILLER * max(1, (int(tokens) * 4) // len(FILLER)) + "\n"


def looks_like_text(answer):
    """Is this an answer at all, or a model emitting noise?

    Measured case: a model answered 200 with `<unk><unk>...` and mixed-script fragments while the gateway counted every call as
    a success. The prompt is English, so a reply that is mostly outside the Latin range, or carries the unknown-token marker, is
    not an answer.
    """
    if not answer:
        return True
    if "<unk>" in answer or "\ufffd" in answer:
        return False
    letters = [c for c in answer if c.isalpha()]
    if len(letters) < 12:
        return True
    latin = sum(1 for c in letters if ord(c) < 0x250)
    return (latin / float(len(letters))) > 0.7


def _policy(path):
    try:
        import yaml
        return yaml.safe_load(io.open(path, encoding="utf-8").read()) or {}
    except Exception:                                              # noqa: BLE001 - no policy: the defaults stand
        return {}


def head_route(lane, config=CONFIG):
    """The `litellm_params.model` of the deployment at the head of `lane`, or ''."""
    try:
        chain, _ = gateway_store.lane_chain(gateway_store.load_config(config), lane)
        return str(((chain[0] if chain else {}).get("litellm_params") or {}).get("model") or "")
    except Exception:                                              # noqa: BLE001 - unreadable config: no head known
        return ""


def lane_patience(lane, config=CONFIG, policy=POLICY):
    """Seconds a probe of `lane` waits: the one rule, whoever asks.

        patience = clamp(PATIENCE_MARGIN * max(bound, p95), PATIENCE_FLOOR, PATIENCE_CEILING)

    `bound` is what the planner lets this lane's head be: the policy's `tiers.<lane>.head_p95_seconds`, else `head_p95_seconds`,
    else HEAD_BOUND_DEFAULT. `p95` is the head route's measured p95 from the reliability store's `_latency` table (the spend log),
    counted only with LATENCY_MIN_CALLS calls behind it. A head the planner relaxed past the bound (speed is relaxed before
    quality) is probed for as long as its own tail, so a probe never cuts off a head that behaves as measured; a head with no
    measurement gets the bound. Nothing here depends on the caller, a provider or a model.
    """
    pol = _policy(policy)

    def seconds(value):
        try:
            return float(value) if float(value) > 0 else None
        except (TypeError, ValueError):
            return None

    bound = (seconds(((pol.get("tiers") or {}).get(lane) or {}).get("head_p95_seconds"))
             or seconds(pol.get("head_p95_seconds")) or HEAD_BOUND_DEFAULT)
    p95 = 0.0
    route = head_route(lane, config)
    if route:
        table = ((gateway_store.read_json(gateway_store.store_path("reliability", config), {}) or {})
                 .get("_latency") or {}).get("deployments") or {}
        row = table.get(route) if isinstance(table, dict) else None
        if isinstance(row, dict) and int(row.get("n") or 0) >= LATENCY_MIN_CALLS:
            p95 = seconds(row.get("p95")) or 0.0
    return int(min(PATIENCE_CEILING, max(PATIENCE_FLOOR, PATIENCE_MARGIN * max(bound, p95))))


def head_answered_lately(lane, config=CONFIG, policy=POLICY, now=None):
    """Minutes since the lane's head route was last seen answering, inside the planner's evidence window, else None."""
    route = head_route(lane, config)
    try:
        sighting = gateway_store.last_answered(route, config) if route else None
        window = gateway_store.evidence_hours(_policy(policy)) * 3600.0
    except Exception:                                              # noqa: BLE001 - no record: the probe decides
        return None
    now = now or time.time()
    if sighting and now - sighting <= window:
        return int((now - sighting) / 60)
    return None


def _is_timeout(error):
    reason = getattr(error, "reason", error)
    return isinstance(reason, TimeoutError) or "timed out" in str(error).lower()


class LaneProbe(tuple):
    """`(verdict, seconds, served model, detail)`, plus `.status`/`.body` of an HTTP refusal and `.patience` it waited."""
    status, body, patience = 0, "", 0

    def __new__(cls, verdict, took, served, detail, status=0, body="", patience=0):
        self = tuple.__new__(cls, (verdict, took, served, detail))
        self.status, self.body, self.patience = status, body, patience
        return self

    @property
    def answers(self):
        """The lane can be used: it called the tool (ok), or it is slow and not shown dead."""
        return self[0] in ("ok", "slow")


def invalid_model_name(probe):
    """Whether a probe was answered `400 Invalid model name`: the router does not serve the name asked."""
    return getattr(probe, "status", 0) == 400 and "invalid model name" in str(getattr(probe, "body", "")).lower()


def lane_in_config(lane, config=CONFIG):
    """Whether config.yaml names `lane` (a `model_name` or a `model_group_alias` key). Unreadable: False."""
    try:
        return lane in gateway_store.served_names(gateway_store.load_config(config))
    except Exception:                                              # noqa: BLE001
        return False


def unserved_names(token, config=CONFIG, proxy=PROXY):
    """Names config.yaml has that the running proxy's `/v1/models` does not list: None when either cannot be read.

    One cheap GET, no model call. The file and the router can disagree for hours (2026-10-08) without any request failing
    loudly, so the guard asks this every pass.
    """
    try:
        wanted = gateway_store.served_names(gateway_store.load_config(config))
        request = urllib.request.Request(proxy + "/v1/models", headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(request, timeout=15) as answer:
            served = {str(m.get("id") or "") for m in (json.load(answer).get("data") or [])}
    except Exception:                                              # noqa: BLE001 - unknown is not a difference
        return None
    wanted.discard("")
    return sorted(wanted - served) if served else None


def reload_for_missing_lane(lane):
    """Restart the proxy onto config.yaml (`--now --force`: the file is right, the proxy is not). Returns True when asked."""
    try:
        gateway_store.reload_gateway("a lane in config.yaml answers Invalid model name: %s" % lane, now=True, force=True)
        return True
    except Exception:                                              # noqa: BLE001
        return False


def lane_probe(lane, token, size=0, patience=None, config=CONFIG, policy=POLICY, proxy=PROXY):
    """`_ask_lane`, except that `400 Invalid model name` for a lane config.yaml names is the gateway's fault, not the lane's.

    Measured 2026-10-08: the proxy served 6 of 9 lanes while the file had all 9; the 0.0 s answers to `code` and `review` read
    as two dead lanes and paused every room for 12 hours. A lane the file names and the router does not serve has no model
    to be dead: the router is restarted onto the file once (`--now --force`) and the lane asked again. Still refused: the
    verdict is `gateway` (never `dead`), which no caller may turn into a pause, a deny or a floor change.
    """
    result = _ask_lane(lane, token, size, patience, config, policy, proxy)
    if not invalid_model_name(result) or not lane_in_config(lane, config):
        return result
    reload_for_missing_lane(lane)
    again = _ask_lane(lane, token, size, patience, config, policy, proxy)
    if not invalid_model_name(again):
        return again
    return LaneProbe("gateway", again[1], "", "gateway: Invalid model name for %s, which config.yaml names" % lane,
                     again.status, again.body, again.patience)


def _ask_lane(lane, token, size=0, patience=None, config=CONFIG, policy=POLICY, proxy=PROXY):
    """Ask the gateway's lane alias for one tool call. The only probe of a lane; the only verdict rule.

    Verdicts, in the order they are decided:
      dead     - HTTP error, connection failure, or a timeout on a head NOT seen answering inside the planner's evidence window
      slow     - a timeout on a head that WAS seen answering inside that window (slow is not dead: on 2026-10-07 the planner led
                 three lanes with a route at p95 ~205 s, a fixed 75 s probe called all of them dead and held every room 8 hours),
                 or a correct tool call that took over SLOW_SECONDS
      garbage  - 200, but the text is noise (`looks_like_text`)
      prose    - 200, but no tool call an agent can use (no call, or a call missing a required field: `judge`)
      ok       - a correct tool call inside SLOW_SECONDS
    `size` is the prompt in tokens (0: the fixture alone), the caller's one choice: the sweep asks at agent size because the
    point is not to ask a smaller question than the work asks; a repair pass asks small because it only needs to know whether
    the lane answers. `patience` is `lane_patience()` unless a caller overrides it (a test, an operator flag).
    Returns a `LaneProbe`.
    """
    patience = int(patience or lane_patience(lane, config, policy))
    # The output ceiling is sent rather than left to `strip_thinking.py` to raise: the hook only lifts it for a name it knows as
    # an agent lane, and sending it makes every caller's request identical whatever name it travels under.
    body = json.dumps({
        "model": lane,
        "messages": [{"role": "system", "content": SYSTEM_NUDGE},
                     {"role": "user", "content": sized_filler(size) + TOOL_ASK}],
        "tools": TOOL_SCHEMA, "max_tokens": output_floor(),
    }).encode()
    request = urllib.request.Request(proxy + "/chat/completions", data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + token})
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=patience) as response:
            data = json.load(response)
            served = response.headers.get("x-litellm-model-name") or ""
    except urllib.error.HTTPError as error:
        raw = error.read()[:1200]
        return LaneProbe("dead", time.time() - started, "", "HTTP %s" % error.code, error.code,
                         raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw), patience)
    except Exception as error:                                     # noqa: BLE001 - the failure is the result
        took = time.time() - started
        seen = head_answered_lately(lane, config, policy) if _is_timeout(error) else None
        if seen is not None:
            return LaneProbe("slow", took, "", "no answer in %ds; its head answered %d min ago" % (patience, seen),
                             0, "", patience)
        return LaneProbe("dead", took, "", str(error)[:70], 0, "", patience)

    took = time.time() - started
    message = (data.get("choices") or [{}])[0].get("message", {}) or {}
    served = served or str(data.get("model") or "")
    content = str(message.get("content") or "")
    if not looks_like_text(content):
        return LaneProbe("garbage", took, served, "answer is not text: %s" % content[:60].replace("\n", " "), 0, "", patience)
    called, why = judge(message)
    if not called:
        # "Answers, but not with something an agent can use" is one bucket: a call that omits a required field belongs in it as
        # squarely as a paragraph of prose. Judged by the function the bench judges by.
        return LaneProbe("prose", took, served,
                         why if message.get("tool_calls") else "prose: %s" % content[:60].replace("\n", " "), 0, "", patience)
    return LaneProbe("slow" if took > SLOW_SECONDS else "ok", took, served, "tool call", 0, "", patience)
