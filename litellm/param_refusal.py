# -*- coding: utf-8 -*-
"""A deployment that refuses a request parameter is learned from its own answer, and the parameter is dropped or coerced for it from then on.

Measured 2026-10-31 on a live gateway (LiteLLM 1.99): the `lead` lane's head answered HTTP 400 `invalid temperature: only 1 is allowed for this
model` to every call that carried `temperature: 0`, in 0.5 s, and the walk fell to the slow fallbacks - 10 / 129 / 16 / 34 / 64 / 12 calls a day
over 10-26..31 (`spend_logs_metadata.fl_failed_links`). The row's `drop_params: true` did not help: LiteLLM drops only what its own table says a model
lacks, and a model reached through the OpenAI-compatible prefix on a custom base is assumed to take everything.

What is here, all of it data and no name of a provider or a model:

  * `parse(status, text, sent)` - which of the parameters the request SENT the refusal names, and the one value it allows when it says so
    (`only 1 is allowed`). A refusal names a parameter only when the 400/422 text holds a refusal word AND the parameter's own name; a name the request
    did not carry is never read, and only tuning parameters (`TUNING`) are ever dropped - never the messages, the tools, the token limit or the format.
  * `note(key, param, fix, text)` - the fact, filed in the `param-refusals` store under `<basket>|<model>`: the key of the ONE identity layer
    (`provider_map.store_basket_of_params`: the endpoint decides, never the model string; `identity.model_key`: the upstream id), so twenty providers
    behind `openai/` stay apart and a model is the same model whatever route spelling reaches it. A deployment the registry cannot name for sure is
    never filed (`key_of` is None): a guess is not written down.
  * `apply(kwargs, params)` - for the deployment about to be called, the learned fixes of the parameters the request carries: `set` (the one value the
    refusal allowed) or `drop` (omitted). `chain_deadline` calls it where the router has chosen the deployment, and, on the first refusal, retries the SAME
    link once at once - the caller never sees the 400 and the chain does not fail over.

A fix is believed for `TTL_DEFAULT_S` (3 days; `PARAM_REFUSAL_TTL_S` moves it) from the last refusal. After that the parameter is sent again: a provider that lifted
the rule answers, one that did not refuses once more and is relearned inside that one call. So nothing learned is permanent and nothing is checked on a timer.
"""
import re
import time

TTL_DEFAULT_S = 3 * 86400
READ_EVERY = 20.0                                                        # seconds the in-process view of the store is reused
STORE = "param-refusals"
STATUSES = (400, 422)
TEXT_MAX = 160
KEEP_TTLS = 4                                                            # a row nothing refreshed for this many TTLs is pruned at the next write

# The parameters that tune an answer. Only these are ever dropped or coerced: leaving one out gives the model's own default, where leaving out the
# messages, the tools, the stop sequences, the response format or the token limit would change what was asked for.
TUNING = frozenset((
    "temperature", "top_p", "top_k", "min_p", "frequency_penalty", "presence_penalty", "repetition_penalty", "seed", "logprobs", "top_logprobs",
    "reasoning_effort", "parallel_tool_calls", "user", "service_tier", "store", "verbosity"))

# Words a provider uses to refuse a value (checked case-insensitively over the refusal text).
REFUSAL = re.compile(
    r"only\s+\S+\s+(?:is|are)\s+(?:allowed|supported)|only\s+supports?|is\s+not\s+(?:allowed|supported|permitted|available)|are\s+not\s+(?:allowed|supported)"
    r"|not\s+(?:allowed|supported|permitted)|unsupported|does(?:n'?t|\s+not)\s+support|do(?:n'?t|\s+not)\s+support|unknown\s+(?:parameter|argument|field)"
    r"|unrecognized|unexpected\s+(?:parameter|argument|field)|extra\s+inputs?|must\s+be|can\s+only\s+be|cannot\s+be|invalid", re.I)
# The one value the refusal allows: `only 1 is allowed`, `must be 1`, `can only be 1`.
ALLOWED = re.compile(r"only\s+(-?\d+(?:\.\d+)?)\s+(?:is|are)\s+(?:allowed|supported)"
                     r"|(?:must|can\s+only)\s+be\s+(?:equal\s+to\s+|exactly\s+|set\s+to\s+)?(-?\d+(?:\.\d+)?)(?![\d.]*\s*(?:and|to|-)\s*\d)", re.I)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse(status, text, sent):
    """`[(param, fix)]` the refusal names: `fix` is `("set", value)` when the text allows exactly one number and the request sent a number,
    else `("drop", None)`. `sent` is the request's own keys and values (a dict). Empty when the status is no refusal of a value or no name is read."""
    try:
        if int(status) not in STATUSES:
            return []
    except (TypeError, ValueError):
        return []
    text = str(text or "")
    if not REFUSAL.search(text):
        return []
    found = []
    for name in sorted(TUNING & set(sent or {})):
        hit = re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name), text, re.I)
        if not hit:
            continue
        allowed = ALLOWED.search(text, hit.start())             # the allowed value is said after the name it belongs to
        value = next((g for g in (allowed.groups() if allowed else ()) if g is not None), None)
        if value is not None and _number(sent[name]):
            found.append((name, ("set", float(value))))
        else:
            found.append((name, ("drop", None)))
    return found


def key_of(params):
    """`<basket>|<model>` for a deployment's `litellm_params` (`model`, `api_base`), or None when the registry cannot name its provider for sure."""
    try:
        import identity
        import provider_map
        reg = provider_map.load().registry
        who = identity.of_params(reg, params)
        name = identity.store_name(who)
        route = str((params or {}).get("model") or "")
        if not name or not route:
            return None
        head, slash, rest = route.partition("/")
        if slash and head in reg.generic:                      # the SDK word of the route is no part of the model: `openai/x` and `x` are one model
            route = rest
        return "%s|%s" % (name, identity.model_key(route, who, reg).product)
    except Exception:                                             # noqa: BLE001 - no identity, nothing is learned or applied
        return None


def load():
    import gateway_store
    return gateway_store.read_json(STORE, {})


_view = {"at": 0.0, "rows": {}}


def _rows(now):
    if now - _view["at"] >= READ_EVERY:
        _view["at"], _view["rows"] = now, load()
    return _view["rows"]


def fixes_for(params, now=None):
    """`{param: row}` learned for this deployment and still believed (last refusal within the TTL)."""
    now = time.time() if now is None else now
    key = key_of(params)
    rows = (_rows(now).get(key) or {}) if key else {}
    return {p: row for p, row in rows.items() if isinstance(row, dict) and now - float(row.get("last") or 0) < _ttl() and p in TUNING}


def note(params, param, fix, text, now=None):
    """File one refusal under the deployment's key. True when it was filed (False: no sure identity, or the store could not be written)."""
    now = time.time() if now is None else now
    key = key_of(params)
    if not key:
        return False
    action, value = fix

    def edit(data):
        row = (data.setdefault(key, {})).get(param)
        row = row if isinstance(row, dict) else {"first": now, "n": 0}
        row.update({"action": action, "last": now, "n": int(row.get("n") or 0) + 1, "text": str(text or "")[:TEXT_MAX]})
        if action == "set":
            row["value"] = value
        else:
            row.pop("value", None)
        data[key][param] = row
        for k in [k for k, rows in data.items() if not isinstance(rows, dict) or not any(
                isinstance(r, dict) and now - float(r.get("last") or 0) < _ttl() * KEEP_TTLS for r in rows.values())]:
            del data[k]
        return data

    try:
        import gateway_store
        gateway_store.update_json(STORE, edit, {})
    except Exception:                                             # noqa: BLE001 - not filed; the call still retries without it
        return False
    finally:
        _view["at"] = 0.0
    return True


def apply(kwargs, params, now=None):
    """Drop or coerce, in `kwargs` (the call about to be made), the learned parameters of this deployment. Returns `[(param, action)]` applied."""
    if not isinstance(kwargs, dict):
        return []
    done = []
    for param, row in fixes_for(params, now).items():
        if param not in kwargs:
            continue
        if row.get("action") == "set" and _number(row.get("value")):
            kwargs[param] = row["value"]
            done.append((param, "set"))
        else:
            kwargs.pop(param, None)
            done.append((param, "drop"))
    return done


def _ttl():
    """Seconds a refusal is believed: `PARAM_REFUSAL_TTL_S` of the process environment (`env.environ`), else `TTL_DEFAULT_S`."""
    try:
        import env
        return float(env.environ("PARAM_REFUSAL_TTL_S", TTL_DEFAULT_S))
    except Exception:                                             # noqa: BLE001 - the default stands
        return float(TTL_DEFAULT_S)
