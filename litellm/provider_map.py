# -*- coding: utf-8 -*-
"""The one answer to "which provider is this".

A route string (`nvidia_nim/x`), a host (`integrate.api.nvidia.com`), an `api_base`, a basket name (`nim`) and a
registry id (`nvidia_nim`) all name a provider; the gateway's tools each used to carry their own table of those
names. Every table is derived here from `providers-registry.json` - the file that already says, per provider, its
`id`, `allowance` (the basket), `prefix`, `api_base`, `env` and `access` - so a provider added to the registry is
known everywhere at once and nothing in code tests a provider's name.

The registry is shipped data that an install replaces. A host's own providers (and its corrections to a shipped one) live in
`providers-registry.local.json` beside it (`overlay_path`; `PROVIDER_REGISTRY_LOCAL` names another place): `read_registry` lays it
over the shipped file by `id` (`identity.merge_registry`), `load` and so every lookup below see the merged registry, and so does every tool
that reads the registry file directly through `read_registry`. No install writes the overlay. `publish` writes the merged registry with its hash
to `providers-registry.merged.json`, the one file a reader that cannot see the overlay (the review panel) is given.

Registry fields read (all optional but `id`):
  allowance      the basket the policy, the usage snapshot and the catalogue know it by (default: the id)
  aliases        names the account was filed under before it was renamed (`openrouter-free`): READ as this account, never written.
                 The registry is the one table of them, so the period between a deploy that renames an account and the
                 `allowance-rename --apply` that moves its stored records breaks nothing, and a fresh install has none
  prefix        the LiteLLM prefix, `nvidia_nim/`
  route_prefix   the prefix the planner WRITES where it is not `prefix` (the generate API of a local runtime has no
                 tool calls, so a deployment is written under its chat prefix); a `prefix` row is rewritten to it
  api_base       its endpoint; the host is a key. `env_derived` values (a base built from an account id) count too
  hosts          more hosts that serve it, where `api_base` does not say (a native SDK has no base)
  access         `local` marks the local floor (see `is_local`)
  host_owner     the entry a host that several entries share resolves to when the address names none of their plans
  store_basket   the name the bench and probe stores file a route under, where it is not the basket
  adapter        what a local runtime needs: `num_ctx`, `output_reserve`, `params`, `env_alias`; what an endpoint asks of every call: `session_header`
                 (the header that carries a conversation's session id) and `user_agent` (true: the orchestrator's own; or the text)

A prefix word (`openai`) shared by several entries names none of them: only an endpoint can. A host two entries share
names only its owner, and only when the address names none of their plans. A registry that cannot be read is a loud error (`RegistryError`) the first time a name is asked:
a wrong basket spends the wrong allowance, so there is no silent fallback. Once read, the last good copy is kept if
the file later becomes unreadable. Stdlib only: the gateway's callbacks and every tool import this one file.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# `identity.py` (merge, hash, endpoint matching) is a helper like the others: beside this module, else in the library directory ($FREE_LLM_LIB, the
# checkout's lib/, the installed one) - the one beside the tool wins.
# A checkout's own `lib/` goes to the FRONT even when it is on the path already: a host with the gateway installed (where the tests run) has
# `/usr/local/lib/free-llm` on the path too, and `model-plan` puts it in front, so a checkout's test read the installed, older `identity` (2026-11-09).
_CHECKOUT_LIB = os.path.abspath(os.path.join(HERE, "..", "lib"))
for _lib in (HERE, os.path.join(HERE, "lib"), os.path.join(HERE, "..", "lib"), os.environ.get("FREE_LLM_LIB") or "", "/usr/local/lib/free-llm"):
    if _lib and os.path.isfile(os.path.join(_lib, "identity.py")):
        if os.path.abspath(_lib) == _CHECKOUT_LIB:
            sys.path[:] = [_dir for _dir in sys.path if os.path.abspath(_dir or ".") != _CHECKOUT_LIB]
            sys.path.insert(0, _lib)
        elif os.path.abspath(_lib) not in map(os.path.abspath, sys.path):
            sys.path.insert(0, _lib)
        break
import identity                                                    # noqa: E402  (one merge, one hash, one endpoint rule)


def _model_names():
    import rating_match                                            # loaded when a model name is asked about: it reads stores
    return rating_match


identity.set_names(_model_names)                                   # lib/identity.py names a model by rating_match's `canon`, and may not import it


class RegistryError(RuntimeError):
    """The provider registry is missing or unreadable."""


def registry_path():
    """`PROVIDER_REGISTRY` or `LITELLM_REGISTRY`, else the live file, else the one beside this module (a checkout)."""
    explicit = os.environ.get("PROVIDER_REGISTRY") or os.environ.get("LITELLM_REGISTRY")   # the former is the provider-* tools' name
    if explicit:
        return explicit
    for base in ("/etc/litellm", HERE):
        path = os.path.join(base, "providers-registry.json")
        if os.path.isfile(path):
            return path
    return "/etc/litellm/providers-registry.json"


OVERLAY_NAME = "providers-registry.local.json"


def overlay_path(registry=None):
    """The host's own additions to the registry: `PROVIDER_REGISTRY_LOCAL`, else `providers-registry.local.json` beside the
    registry file (`/etc/litellm` on a host). The shipped registry is data an install replaces; this file is the host's, and no
    install writes it, so a provider a host added survives the next install."""
    explicit = os.environ.get("PROVIDER_REGISTRY_LOCAL")
    if explicit:
        return explicit
    return os.path.join(os.path.dirname(registry or registry_path()), OVERLAY_NAME)


def read_registry(path=None):
    """The parsed registry at `path` (default: `registry_path()`) with the host's overlay laid over it - what every reader of the
    registry file takes instead of `json.load` of it, so the host's additions are seen by every tool alike. Raises what
    `json.load` raises (`OSError`, `ValueError`) for the shipped file, and `ValueError` for an overlay that is present but not a
    registry: an addition that silently vanished would be a wrong basket spent."""
    path = path or registry_path()
    with open(path, encoding="utf-8") as handle:
        shipped = json.load(handle)
    local_path = overlay_path(path)
    try:
        with open(local_path, encoding="utf-8") as handle:
            local = json.load(handle)
    except FileNotFoundError:
        return shipped
    except (OSError, ValueError) as error:
        raise ValueError("the host's registry overlay %s cannot be read: %s" % (local_path, error))
    if not isinstance(local, dict) or not isinstance(shipped, dict):
        raise ValueError("the host's registry overlay %s is not a registry (an object with `providers`)" % local_path)
    return identity.merge_registry(shipped, local)


def _store():
    """The gateway's store module, `gateway_store`: the door the merged registry is written through, and where the live config is. It imports
    this module's dependencies, so this module does not import it (a ring, measured 2026-11-21); a process that publishes has loaded it."""
    module = sys.modules.get("gateway_store")
    if module is None:
        raise RuntimeError("provider_map: import gateway_store before publishing the registry (the store door is not loaded)")
    return module


def merged_path():
    """Where `publish` writes the merged registry: the store `providers-registry-merged` of `gateway_store` (beside the gateway's config; `PROVIDER_REGISTRY_MERGED` moves it)."""
    return _store().store_path("providers-registry-merged")


def is_live_registry(registry=None):
    """True when the registry (default: `registry_path()`) is the one this gateway runs on - the file sits in the directory of its config - and not a
    checkout's or a test's: only the live one is published (`publish`)."""
    return os.path.dirname(os.path.abspath(registry or registry_path())) == os.path.dirname(os.path.abspath(_store().CONFIG))


REFRESH_SECONDS = 3600      # a copy whose content did not change is stamped again after this long: its age says the publisher is alive


def publish(registry=None):
    """Write the merged registry (shipped + the host's overlay) with its `_hash` (`identity.registry_hash`) and `_written` (when) to `merged_path()`,
    through the store door, atomically: the one file a reader that cannot see the overlay (the review panel, carried by `litellm-usage-push`) reads. It is
    written when the content changed or its stamp is older than `REFRESH_SECONDS`, so the panel can tell a registry nobody has published for a day from one
    that did not change. True when the file was written. Raises what `read_registry` raises for a registry that cannot be read - a stale copy is no answer."""
    store = _store()
    merged = read_registry(registry)
    digest, now = identity.registry_hash(merged), time.time()

    def mutate(old):
        if isinstance(old, dict) and old.get("_hash") == digest and now - float(old.get("_written") or 0) < REFRESH_SECONDS:
            return old
        return dict(merged, _hash=digest, _written=int(now))
    return bool(store.update_json("providers-registry-merged", mutate, default={}))


def _stamp(path):
    try:
        info = os.stat(path)
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return None


def host_of(url):
    """The bare lower-case host (and port) of an endpoint, a bare host, or ''. `os.environ/X` is no host."""
    text = str(url or "").strip().lower()
    if not text or text.startswith("os.environ/"):
        return ""
    if "//" in text:
        text = text.split("//", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0]
    return text.rsplit("@", 1)[-1]


# Headers an endpoint requires come from the registry entry that serves it (`adapter`), not from a table here: `session_header` names the
# header that carries a conversation's session id, `user_agent` (true, or the string to send) asks for the orchestrator's own user agent
# rather than an SDK's. Asked of the ADDRESS, not of a provider label: a label only exists for a deployment the planner generated, while a
# hand-written `model_list` entry, a pinned head and a direct call from a probe have only a URL (`View.at`: the exact `api_base`, the longest
# one the URL starts with, else the host). `ox-alpha` (hand-written) spent three days calling `https://opencode.ai/zen/go/v1` with no
# session header - 51 `missing x-opencode-session` failures, 2026-09-10..13 - and 2026-10-18 `model-context-bench --tools-only` got
# `HTTP 400 Missing ...` from a direct call that sent none, so the tool gate could never measure a model on that host.
# The value `serving_headers` gives a session header is the FIXED one of the entry, kept in the file `<entry id>-session` beside the gateway
# config: the value of a caller with no conversation key. A request that has one gets its own (`session_header.py`).
HEADER_FALLBACK = "free-llm"      # the value where the file is unreadable: an opaque id, shared by every caller on this box
USER_AGENT_NAME, USER_AGENT_VERSION = "free-llm", "1.0"      # what `adapter.user_agent: true` sends


def _config_dir():
    """The directory the gateway's stores sit in: `LITELLM_DIR`, else beside `LITELLM_CONFIG`, else `/etc/litellm`."""
    explicit = os.environ.get("LITELLM_DIR")
    if explicit:
        return explicit
    config = os.environ.get("LITELLM_CONFIG")
    return os.path.dirname(config) if config else "/etc/litellm"


def _header_value(filename):
    try:
        with open(os.path.join(_config_dir(), filename), encoding="utf-8") as handle:
            return handle.read().strip() or HEADER_FALLBACK
    except OSError:
        return HEADER_FALLBACK


def session_header(entry):
    """The name of the header that carries a session id for `entry` (registry `adapter.session_header`), or ''."""
    return str(((entry or {}).get("adapter") or {}).get("session_header") or "").strip()


def user_agent(entry):
    """The user agent `entry` asks the orchestrator to send (registry `adapter.user_agent`: true for the orchestrator's own, or the text), or ''."""
    asked = ((entry or {}).get("adapter") or {}).get("user_agent")
    if asked is True:
        return "%s/%s" % (USER_AGENT_NAME, USER_AGENT_VERSION)
    return str(asked).strip() if isinstance(asked, str) else ""


def fixed_session(entry):
    """The one session id every caller shares where it has no conversation key of its own (the file `<id>-session`)."""
    return _header_value("%s-session" % (entry or {}).get("id"))


def entry_serving(url):
    """The registry entry serving an endpoint address (an `api_base`, a request URL or a bare host), or None; a registry that cannot be read is no entry."""
    try:
        return load().at(url) if url else None
    except RegistryError:
        return None


def serving_headers(url):
    """The headers the endpoint at `url` requires, or {} when it requires none: the session header with its fixed value, and the user agent."""
    entry = entry_serving(url)
    wanted = {}
    if session_header(entry):
        wanted[session_header(entry)] = fixed_session(entry)
    if user_agent(entry):
        wanted["User-Agent"] = user_agent(entry)
    return wanted


def _allowance(entry):
    return str(entry.get("allowance") or entry.get("id") or "")


def aliases_of(entry):
    """The former names of an entry (`aliases`), as a tuple of non-empty strings."""
    raw = (entry or {}).get("aliases")
    return tuple(str(a) for a in raw if str(a or "").strip()) if isinstance(raw, (list, tuple)) else ()


def _word(value):
    return str(value or "").strip().rstrip("/")


class View(object):
    """Every lookup table, built once from the parsed registry. Which entry an ENDPOINT names is `identity.Registry.endpoint`'s answer (one
    rule for every reader: scheme, host and default port normalised, a base on a path boundary, an `env_derived` template, a host one entry has,
    else the host's owner); the tables here are the names, the prefix words and the exact bases."""

    def __init__(self, data):
        try:
            self.registry = identity.Registry(data)
        except ValueError:
            raise RegistryError("the provider registry lists no providers")
        self.entries = self.registry.entries           # the registry's own entry objects, so an entry found by name and by endpoint is one object
        # The tables are the registry's own (`identity.Registry`): which words are generic is its `endpoint.generic_prefixes` and any word two entries
        # share, never a word written here.
        self.by_name, self.generic, self.by_word = self.registry.by_name, self.registry.generic, self.registry.by_word
        self.memo = {}                                 # (lookup, name) -> answer: a planner run asks the same names 10^5 times; a new view starts empty

    def at(self, base):
        """The entry serving this endpoint (an `api_base`, a request URL such as `.../chat/completions`, a bare host): `identity.Registry.endpoint`'s
        entry, whether it is sure or only the host's owner."""
        return self.registry.endpoint(base).entry


_STATE = {"path": None, "stamp": None, "view": None, "at": 0.0}
RECHECK_SECONDS = 1.0     # the file is stat()ed at most this often: a planner run asks for a name 10^5 times


def reset():
    """Forget the cached view (a test that rewrites the registry in place)."""
    _STATE.update(path=None, stamp=None, view=None, at=0.0)


def load(path=None):
    """The `View` of the registry, re-read when the file changes. Raises `RegistryError` when it never was readable; once read, a file that later
    breaks (an overlay that is no registry, a shape that does not build) leaves the last good view in use, said once on stderr."""
    path = path or registry_path()
    now = time.monotonic()
    if _STATE["view"] is not None and _STATE["path"] == path and now - _STATE["at"] < RECHECK_SECONDS:
        return _STATE["view"]
    _STATE["at"] = now
    try:
        info = os.stat(path)
        stamp = (info.st_mtime_ns, info.st_size, _stamp(overlay_path(path)))      # the host's overlay changes the view too
    except OSError as error:
        if _STATE["view"] is not None and _STATE["path"] == path:
            return _STATE["view"]
        raise RegistryError("the provider registry %s cannot be read: %s" % (path, error))
    if _STATE["view"] is not None and _STATE["path"] == path and _STATE["stamp"] == stamp:
        return _STATE["view"]
    try:
        view = View(read_registry(path))
    except Exception as error:                  # noqa: BLE001 - OSError, ValueError, RegistryError, a shape nobody expected: whatever breaks the NEW view
        if _STATE["view"] is not None and _STATE["path"] == path:
            _STATE["stamp"] = stamp             # this broken state is not tried again (nor said again) until a file changes
            print("provider_map: the registry %s cannot be read (%s: %s); the last good copy stays in use" % (path, type(error).__name__, str(error)[:120]), file=sys.stderr)
            return _STATE["view"]
        raise RegistryError("the provider registry %s cannot be read: %s" % (path, error))
    _STATE.update(path=path, stamp=stamp, view=view)
    return view


def entry_of(name):
    """The registry entry a basket, id, host, api_base or route names, else None.

    Tried in order: an exact allowance or id; the host of an endpoint; the route's prefix word when only one entry
    carries it, or when it is itself a basket name. A generic prefix (`openai`) names nobody: only an endpoint does.
    """
    text = str(name or "").strip()
    if not text:
        return None
    view = load()
    key = ("entry", text)
    if key not in view.memo:                   # the answer is the view's: a changed registry is a new view with an empty memo
        entry = view.by_name.get(text) or view.at(text)
        if entry is None:
            word = text.split("/", 1)[0]
            entry = view.by_word.get(word) or view.by_name.get(word)
        view.memo[key] = entry
    return view.memo[key]


def entry_of_params(params):
    """The entry a deployment's `litellm_params` spend: `identity.of_params` - its endpoint first (twenty providers share `openai/`), then the
    prefix of its route when that names one provider; None for a generic prefix nobody proved."""
    return identity.of_params(load().registry, params).entry


def declared_day(entry):
    """The requests a day a provider's registry entry declares (an entry, or a name `entry_of` reads): our own ceiling `limits.our_day`,
    else the documented `limits.day`; None when it states neither as a number above zero. The one reading of that figure: the planner
    plans a provider the policy's `capacity:` does not name at it, and `lane_policy` sizes its recommendation by it."""
    if not isinstance(entry, dict):
        entry = entry_of(entry)
    limits = (entry or {}).get("limits") or {}
    for key in ("our_day", "day"):
        value = limits.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    return None


def basket_of(name):
    """The basket (allowance) a route, host, id or basket names, or None."""
    entry = entry_of(name)
    return _allowance(entry) if entry else None


def basket_of_params(params):
    """The basket (allowance) a deployment's `litellm_params` spend, or None."""
    return identity.account_of(identity.of_params(load().registry, params))


def basket_of_spend(row, deployments=None):
    """The basket a spend-log row was spent at (`identity.of_spend`: its endpoint, else its own non-generic provider field, else the deployment
    its `model_id` joins to, else the head of its route), or None. `row`: `api_base`, `provider`, `model`, `model_id`, `status` (see `identity.of_spend`)."""
    return identity.account_of(identity.of_spend(load().registry, row, deployments))


def spend_upstream(row):
    """True when a spend-log row was sent to a provider: it carries the deployment the router chose (`model_id`) or the address it called
    (`api_base`). A row with neither is the gateway's own answer - "No deployments available" for a lane whose links were all held, cooling or
    spent - and spent nothing of any account (measured 2026-11-05: 52 such rows of `strong` in a day, `model` the lane's name). `row`: the
    spend-log columns by name."""
    return bool(str((row or {}).get("api_base") or "").strip() or str((row or {}).get("model_id") or "").strip())


def spend_route(row, lanes=()):
    """The deployment route a spend-log row names, or '' when its `model` is a lane's name: LiteLLM logs a call the router failed under the
    group it was asked for (`model` = `model_group`), whatever deployment it had chosen - measured 2026-11-05, 584 failures of one day logged
    as `strong`, 560 of them one account's 402. Such a row is counted by its provider (`basket_of_spend`: its `api_base`), never as a model.
    `lanes`: every name the proxy answers to (`gateway_store.served_names`), for a row whose `model_group` is empty."""
    model = str((row or {}).get("model") or "").strip()
    if not model or model == str((row or {}).get("model_group") or "").strip() or model in lanes:
        return ""
    return model


def deployment_basket(params):
    """The allowance a written deployment spends, `''` when it names none: the provider `identity.of_params` is sure of (its endpoint, an `env_derived`
    template, or its non-generic prefix). A generic prefix nobody proved gives ''; a prefix the registry does not know stays as written."""
    who = identity.of_params(load().registry, params)
    if who.sure:
        return identity.account_of(who)
    head = str((params or {}).get("model") or "").partition("/")[0]
    return "" if is_generic(head) else head


def store_basket_of_params(params):
    """The name the bench and probe stores file a DEPLOYMENT under, from its `litellm_params`, or None: `identity.of_params` (the provider whose
    registry endpoint its `api_base` is, else the provider its non-generic prefix names) and the entry's store name, for a SURE answer only - a
    guess (a host one provider has, the owner of a shared host) is never filed.

    The endpoint decides, never the model string: twenty providers route through the generic prefix `openai/`, and filing by the string put
    Hetzner's tool-call verdicts under the provider that owned the bare prefix. A generic prefix with no endpoint, or one the registry does not
    list, names nobody."""
    return identity.store_name(identity.of_params(load().registry, params))


def is_generic(word):
    """True for a prefix that names no provider (`openai`, or any shared by several registry entries)."""
    return str(word or "").partition("/")[0] in load().generic


def upstream_id(params):
    """The id the provider of a deployment (`litellm_params`, or `{"model", "api_base"}`) is asked for: `identity.upstream_id` of its route."""
    params = params if isinstance(params, dict) else {}
    registry = load().registry
    return identity.upstream_id(identity.of_params(registry, params), params.get("model"), registry)


def upstream_of(name, model):
    """`identity.upstream_id` of `model` for a caller that holds a provider's name (a basket, an id, its prefix word) rather than a deployment."""
    registry, entry = load().registry, entry_of(name)
    return identity.upstream_id(identity.Who(entry, "named", (entry,)) if entry else identity.NONE, model, registry)


def prefix_of(name):
    """The LiteLLM prefix WORD a basket's deployments carry (`nvidia_nim` for `nim`), or None when it has none of its
    own (it is served through the generic prefix, or the name is unknown)."""
    view = load()
    key = ("prefix", str(name or "").strip())
    if key not in view.memo:
        entry = entry_of(name)
        word = _word(entry.get("route_prefix") or entry.get("prefix")) if entry else ""
        view.memo[key] = word if word and word not in view.generic else None
    return view.memo[key]


def route_prefix(name):
    """The prefix, with its slash, the planner writes in front of a model id for this basket; '' when unknown."""
    entry = entry_of(name)
    return str(entry.get("route_prefix") or entry.get("prefix") or "") if entry else ""


def route_prefixes():
    """Every prefix the planner writes, in registry order, without repeats."""
    seen = []
    for entry in load().entries:
        value = str(entry.get("route_prefix") or entry.get("prefix") or "")
        if value and value not in seen:
            seen.append(value)
    return seen


def env_of(name):
    """The first environment variable holding the key of this provider, or None (a local runtime has no key)."""
    entry = entry_of(name)
    if not entry or entry.get("secret") is False:
        return None
    return (entry.get("env") or [None])[0]


def base_of(name):
    """The `api_base` a deployment of this basket must carry: the endpoint, where the prefix is a generic one that
    names no endpoint of its own; else None (the SDK brings its own)."""
    entry = entry_of(name)
    if not entry or not entry.get("api_base"):
        return None
    word = _word(entry.get("route_prefix") or entry.get("prefix"))
    return str(entry["api_base"]) if word in load().generic else None


def registry_api_base(provider_id, path=None):
    """The registry's own `api_base` of the provider with this id (host overlay included), without a trailing slash; "" when the registry
    cannot be read, has no such provider or the provider names no address. Read from `path` (default `registry_path()`) on every call."""
    try:
        for item in (read_registry(path) or {}).get("providers") or []:
            if item.get("id") == provider_id and item.get("api_base"):
                return str(item["api_base"]).rstrip("/")
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return ""


def names_of(name):
    """Every spelling of one provider: the name given, its basket, its id, its former names (`aliases`) and its prefix words."""
    text = str(name or "")
    entry = entry_of(text)
    found = {text}
    if entry:
        found |= {_allowance(entry), str(entry["id"])} | set(aliases_of(entry))
        found |= {_word(entry.get(key)) for key in ("prefix", "route_prefix")} - load().generic
    return {n for n in found if n}


def account_names(name):
    """The names one account is filed under: its basket, its registry id (`nim`, `nvidia_nim`) and its former names (`aliases`);
    {name} when unknown."""
    entry = entry_of(name)
    return {_allowance(entry), str(entry["id"]), *aliases_of(entry)} if entry else {str(name)}


def alias_table(registry=None):
    """`{former name: allowance}` of every entry's `aliases` - the one table `allowance-rename` renames by. `registry` is a parsed
    registry (default: the live one). An alias that is also a live name is not an alias and is left out."""
    view = View(registry) if registry is not None else load()
    live = {_allowance(e) for e in view.entries} | {str(e["id"]) for e in view.entries}
    return {alias: _allowance(entry) for entry in view.entries for alias in aliases_of(entry) if alias not in live}


def names_of_params(params):
    """Every name a deployment can be filed under: `identity.names_of(identity.of_params(...))` - the spellings of the provider its endpoint (or,
    failing that, its non-generic prefix) names. An answer that is only a guess from the host (a host one provider has, the owner of a shared host)
    is every provider that could be meant, so a guard that asks "is this deployment one of them" fails closed."""
    return set(identity.names_of(identity.of_params(load().registry, params)))


def same_account(first, second):
    """True when two names are one account: the basket and the registry id of one entry, or the same name."""
    one, two = entry_of(first), entry_of(second)
    return str(first) == str(second) or (one is not None and one is two)


def is_local(name, api_base=None):
    """True when the route, basket or endpoint is served by this machine (registry `access: local`)."""
    entry = load().at(api_base) if api_base else None
    entry = entry if entry is not None else entry_of(name)
    return bool(entry) and entry.get("access") == "local"


def local_entries():
    return [e for e in load().entries if e.get("access") == "local"]


def local_entry_of(name):
    """The local registry entry a route or basket names, else None."""
    entry = entry_of(name)
    return entry if entry is not None and entry.get("access") == "local" else None


def adapter(name):
    """The `adapter` object of an entry; {} when it has none."""
    entry = entry_of(name)
    found = entry.get("adapter") if entry else None
    return found if isinstance(found, dict) else {}


def written_route(model):
    """`model` under the prefix the planner writes for its provider (`ollama/x` -> `ollama_chat/x`), else unchanged."""
    text = str(model or "")
    for entry in load().entries:
        old, new = str(entry.get("prefix") or ""), str(entry.get("route_prefix") or "")
        if old and new and old != new and text.startswith(old):
            return new + text[len(old):]
    return text


def free_band(name):
    """True when the account has a free daily band beside its paid balance: a quota meter of its registry entry says `free_only`
    (OpenRouter's `:free` models count against their own requests a day, the priced ones against the credit). Data, never a name:
    the account used to be told apart by a `-free` suffix on its basket (`openrouter-free`), which named a band as if it were an account."""
    return bool(free_band_meters(entry_of(name)))


def free_band_meters(entry):
    """The quota meters of a registry entry that count its FREE band alone (`identity.band_meters`), or []."""
    return identity.band_meters(entry)


def _in_band(who, model):
    """True when `model` is one of the ids the free band of `who`'s account covers: a sure answer, a `free_only` meter, and the id (its route prefix
    taken off: `identity.upstream_id`) listed by the entry's `free_tier` (`identity.tier_covers`)."""
    return bool(who.sure and free_band_meters(who.entry)
                and identity.tier_covers(who.entry.get("free_tier"), identity.upstream_id(who, model).lower()))


def in_free_band(params):
    """True when a deployment (`litellm_params`, or `{"model", "api_base"}`) is a model of its account's free band: the registry's `free_tier` ids of
    an account with a `free_only` meter. The one reading of "this id is the free band": no `:free` suffix in code."""
    params = params if isinstance(params, dict) else {}
    return _in_band(identity.of_params(load().registry, params), params.get("model"))


def in_free_band_of(name, model):
    """`in_free_band` for a caller that holds an account name and a model id (a probe, a scorer): the account's entry, asked of the id."""
    entry = entry_of(name)
    return bool(entry) and _in_band(identity.Who(entry, "named", (entry,)), model)


def free_tags():
    """The id suffixes that name a free band (`identity.Registry.free_tags`: the `*<suffix>` patterns of the `free_tier` of every account with a
    `free_only` meter), longest first. What a reader takes off an id to match it to its priced twin, read from the registry, never typed."""
    return load().registry.free_tags


def without_free_tag(model):
    """`model` without a trailing free-band tag (`free_tags`), else unchanged: one model's free and priced spellings meet here."""
    text = str(model or "")
    for tag in free_tags():
        if text.lower().endswith(tag):
            return text[:-len(tag)]
    return text


def free_tagged(model):
    """True when `model` carries a free-band tag (`free_tags`) whatever account serves it: the vendor's own word for a free id, which every reader of a
    free route has read at any account."""
    return without_free_tag(model) != str(model or "")


def free_route(params):
    """True for a FREE ROUTE (`quota_state.holds`' `free_route`): a model of its account's free band (`in_free_band`), or an id that carries a band's
    tag (`free_tagged`). The one rule the quota gate, the planner and the last-chance guard read; both halves are registry data."""
    params = params if isinstance(params, dict) else {}
    return in_free_band(params) or free_tagged(params.get("model"))


def free_route_of(name, model):
    """`free_route` for a caller that holds an account name and a model id."""
    return in_free_band_of(name, model) or free_tagged(model)


FREE, INCLUDED, PRICED, UNKNOWN = identity.FREE, identity.INCLUDED, identity.PRICED, identity.UNKNOWN
costs_nothing = identity.costs_nothing


def written_params(name, model_id):
    """`{"model", "api_base"}` a row of account `name` is written with (`route_prefix` + id, the account's address): what its identity is read from."""
    return {"model": route_prefix(name) + str(model_id or ""), "api_base": base_of(name) or ""}


def store_key(params):
    """The key a store files a deployment (`litellm_params`, or `{"model", "api_base"}`) under: `identity.store_key` of `identity.of_params`
    (`<store name>|<deployment key>`), else None (no provider is proven: the record is not keyed by guess)."""
    params = params if isinstance(params, dict) else {}
    return identity.store_key(identity.of_params(load().registry, params), params.get("model"))


def row_price_class(row, registry=None, **facts):
    """`identity.price_class` of a catalogue or planned row (its `provider` names the account, `identity.of_row`; `registry` a registry a tool read
    itself, else the loaded one). `facts`: `kinds`, `free_accounts`, `tier_open` where the caller has them; a planned row carries its settled `free`
    flag, which answers for them."""
    row = row if isinstance(row, dict) else {}
    reg = identity.Registry(registry) if registry is not None else load().registry
    return identity.price_class(row.get("id") or row.get("model"), identity.of_row(reg, row), row, **facts)


def entry_price_class(entry):
    """`identity.price_class` of a written deployment (`{"litellm_params", "model_info"}`, or a router deployment): the class the planner stamped
    (`model_info.price_class`) once the facts any reader has are read, else the deployment as written (its cost fields, the account's billing)."""
    entry = entry if isinstance(entry, dict) else {}
    params = entry.get("litellm_params") if isinstance(entry.get("litellm_params"), dict) else entry
    return identity.price_class(params.get("model"), identity.of_params(load().registry, params), entry)


def spent_words(name=None):
    """The words a 429 says when an account's free band is spent for the day: the `spent_words` (patterns, case-insensitive) of the `free_only` quota
    meters of `name`'s registry entry, or of every entry when `name` is None. A provider's own wording is data, never a string in a tool."""
    entries = [entry_of(name)] if name is not None else load().entries
    return [str(m["spent_words"]) for entry in entries if entry for m in free_band_meters(entry) if m.get("spent_words")]


def body_rules(params):
    """What a provider's endpoint asks of a request body (registry `adapter.body`, e.g. `prompt_cache_key: room`, `empty_assistant_turn: fix`) for the
    deployment `params` (`{"model", "api_base"}`), only for a provider `identity` is sure of; {} otherwise."""
    who = identity.of_params(load().registry, params if isinstance(params, dict) else {})
    body = (who.entry.get("adapter") or {}).get("body") if who.sure else None
    return body if isinstance(body, dict) else {}


def model_rules(model):
    """The registry's `model_quirks` rows whose `pattern` (a substring, case-insensitive) is in `model`: what a model family needs whatever serves it
    (e.g. `strip: preamble`). A family's quirk is data, never a family name in a tool."""
    rows = load().registry.data.get("model_quirks") or []
    name = str(model or "").lower()
    return [row for row in rows if isinstance(row, dict) and str(row.get("pattern") or "").lower() and str(row["pattern"]).lower() in name]


def signin(name):
    """The sign-in of an account that is connected, not keyed (registry `adapter.signin`: `{"auth_provider", "verbs": {"start", "forget", "status"}, "listing"}`: `listing` is the module that holds the account's credentials, and says that
    `provider-discover` lists the account's models through it),
    or {}. `name` is a name `entry_of` reads, or a registry entry itself (a tool that read the registry file). The one reader of the sign-in table:
    a second sign-in provider is added by registry data alone."""
    found = ((name.get("adapter") or {}) if isinstance(name, dict) else adapter(name)).get("signin")
    return found if isinstance(found, dict) and found.get("auth_provider") else {}


def chat_base(name, resolve=None):
    """The OpenAI-compatible base a DIRECT call to the provider uses (no `/chat/completions`): the entry's `adapter.openai_base` (a native provider's
    OpenAI-compatible path, a local runtime's `/v1`), else its `api_base` (`os.environ/X` read through `resolve(name)`), else ''."""
    entry = entry_of(name)
    if not entry:
        return ""
    base = str((entry.get("adapter") or {}).get("openai_base") or entry.get("api_base") or "").strip()
    if base.startswith("os.environ/"):
        base = str(resolve(base.split("/", 1)[1]) or "") if resolve else ""
    return base.rstrip("/") if base.startswith(("http://", "https://")) else ""


def chat_endpoints(resolve=None):
    """`{basket: (chat-completions URL, key env or '')}` of every provider a direct call reaches with one key: `chat_base` and `env_of`, cloud
    accounts left out (no base, no OpenAI-compatible path). What the probes, the scorer and the triage call: a provider added to the registry is
    reachable by all of them at once."""
    out = {}
    for entry in load().entries:
        if entry.get("class") == "cloud_account":
            continue
        basket = _allowance(entry)
        base = chat_base(basket, resolve)
        if base:
            out[basket] = (base + "/chat/completions", env_of(basket) or "")
    return out


def _base_of_entry(entry):
    """`chat_base` of a registry entry itself (a tool that read the registry file): `adapter.openai_base`, else an http `api_base`, else ''."""
    base = str(((entry.get("adapter") or {}) if isinstance(entry.get("adapter"), dict) else {}).get("openai_base") or entry.get("api_base") or "").strip()
    return base.rstrip("/") if base.startswith(("http://", "https://")) else ""


def listing(name):
    """How an account lists its models, read from its registry entry (`name` an account name, or the entry itself, as `signin` takes it):
    `adapter.listing` (a provider whose listing the catalogue reads), else `adapter.catalog` (a plan of a vendor priced from its own listing), else
    None - no catalogue tool lists it. The answer is `{url, auth, key_param, root, id, strip, context, methods, prices}`: `url` its own, else the
    chat base + `/models`; `auth` `bearer` (the entry's first key), `query` (the key as the `key_param` query parameter) or `none`; `prices: false`
    when the prices the listing prints are not this account's terms; the rest how the payload reads (`listing_price.listed_items`)."""
    entry = name if isinstance(name, dict) else entry_of(name)
    adapter = (entry or {}).get("adapter") if isinstance((entry or {}).get("adapter"), dict) else {}
    own, catalog = adapter.get("listing"), adapter.get("catalog")
    spec = dict(own) if isinstance(own, dict) else dict(catalog) if isinstance(catalog, dict) and catalog.get("url") else None
    if spec is None:
        return None
    spec.setdefault("url", (_base_of_entry(entry) + "/models") if _base_of_entry(entry) else "")
    spec.setdefault("auth", "bearer" if entry.get("env") else "none")
    return spec if spec["url"] else None


def listing_request(name, key):
    """`(url, headers)` of the listing call of an account (`listing`; a name or the entry), `key` its first key's value: the auth its description
    names, and the headers its endpoint requires (`serving_headers`). None when the account has no listing, or names a key and `key` is empty."""
    spec = listing(name)
    if spec is None or (spec["auth"] in ("bearer", "query") and not key):
        return None
    url, headers = spec["url"], dict(serving_headers(spec["url"]))
    if spec["auth"] == "bearer":
        headers["Authorization"] = "Bearer " + key
    elif spec["auth"] == "query":
        url += ("&" if "?" in url else "?") + "%s=%s" % (spec.get("key_param") or "key", key)
    return url, headers


def listed_accounts(entries=None):
    """The accounts a catalogue tool lists (`listing` answers for them), in the registry's order (`entries`: a registry a tool read itself, else the
    loaded one): a provider added with a listing description needs no function in any tool."""
    return [_allowance(entry) for entry in (load().entries if entries is None else entries)
            if isinstance(entry, dict) and entry.get("id") and listing(entry) is not None]


# ------------------------------------------------------------------------------------------------ renamed accounts
# An account can be renamed (`openrouter-free` -> `openrouter`): the registry keeps the old name under `aliases`, these functions read
# data that still carries it as the account it names, and `allowance-rename` writes it down under the new one with the same rules.
def _alias_pattern(table):
    """A regex matching an alias as a whole name: not part of a longer word or hyphenated name (`openrouter-free` is not in
    `openrouter-free-x`), but found in `openrouter-free|model`, `direct:openrouter-free` and `(openrouter-free)`."""
    import re
    return re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(re.escape(a) for a in sorted(table, key=len, reverse=True)))


def rename_text(text, table=None):
    """`text` with every alias named in it spelt as the account's allowance. `table` is `alias_table()` (the live registry's) by default."""
    table = alias_table() if table is None else table
    if not table or not isinstance(text, str):
        return text
    return _alias_pattern(table).sub(lambda found: table[found.group(1)], text)


def merge_values(kept, other, stats=None):
    """Two values filed under one name: dicts merge key by key (`kept` wins a clash, `other` fills what is missing), lists take what the
    other has that `kept` lacks, anything else is `kept`'s. `stats` (a dict) counts the keys both had (`clashes`)."""
    if isinstance(kept, dict) and isinstance(other, dict):
        out = dict(kept)
        for key, value in other.items():
            if key in out:
                if stats is not None and not isinstance(out[key], (dict, list)):
                    stats["clashes"] = stats.get("clashes", 0) + 1
                out[key] = merge_values(out[key], value, stats)
            else:
                out[key] = value
        return out
    if isinstance(kept, list) and isinstance(other, list):
        return list(kept) + [item for item in other if item not in kept]
    return kept


def rename_tree(data, table=None, text=False, stats=None):
    """`data` (parsed JSON or YAML) with every alias spelt as the account's allowance - a new structure, `data` itself is not touched.

    Always: a dict key or a string equal to an alias. With `text`: an alias named inside any string or key (`alias|model`,
    `direct:alias`, a sentence). Two keys that become one are merged (`merge_values`, the key that already carried the allowance
    wins) and counted in `stats["merged"]`. No alias in the registry gives `data` back as it is."""
    table = alias_table() if table is None else table
    if not table:
        return data
    pattern = _alias_pattern(table) if text else None

    def name(value):
        if not isinstance(value, str):
            return value
        if value in table:
            return table[value]
        return pattern.sub(lambda found: table[found.group(1)], value) if pattern else value

    def walk(node):
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                new_key, new_value = name(key), walk(value)
                if new_key in out:
                    if stats is not None:
                        stats["merged"] = stats.get("merged", 0) + 1
                    # a key spelt the new way already in the file beats the one this run renamed onto it
                    out[new_key] = merge_values(out[new_key], new_value, stats) if key != new_key else merge_values(new_value, out[new_key], stats)
                else:
                    out[new_key] = new_value
            return out
        if isinstance(node, list):
            kept, produced = [], set()
            for original in node:
                item = walk(original)
                if isinstance(item, str) and item != original:
                    produced.add(item)
                if isinstance(item, str) and item in produced and item in kept:     # a name that became one already listed
                    if stats is not None:
                        stats["merged"] = stats.get("merged", 0) + 1
                    continue
                kept.append(item)
            return kept
        return name(node)

    return walk(data)


def count_aliases(text, table=None):
    """How many times `text` names an alias as a whole name (what `rename_text` would change)."""
    table = alias_table() if table is None else table
    return len(_alias_pattern(table).findall(text)) if table and isinstance(text, str) else 0


if __name__ == "__main__":
    # `python3 provider_map.py --publish`: what the install runs once the files are laid (the writers of the registry and the overlay publish too).
    if sys.argv[1:] != ["--publish"]:
        sys.exit("usage: provider_map.py --publish   (write %s)" % merged_path())
    print("%s: %s" % (merged_path(), "published" if publish() else "unchanged"))
