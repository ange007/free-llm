# -*- coding: utf-8 -*-
"""Which callers a host lets through a gate or a wait: key aliases matched against patterns the host sets.

The gateway tells its callers apart by the alias of the virtual key they present. Which aliases call the strong single-shot lane (`lead_lane`) or
spend the last-chance purse (`last_chance`) is the host's decision, not the code's: each is a setting (`LEAD_CALLERS`, `LAST_CHANCE_CALLERS`) holding shell-style
patterns separated by commas or white space - `room-*, batch`, `[0-9a-f]` and `?` work as in a shell - read through
`lib/env.py` (the process environment first, then the host's hooks.env) at each decision, so a changed hooks.env needs no
restart. A pattern fits the whole alias, case-sensitively; `*` alone fits every alias, an empty one included. An EMPTY setting is an unset
one (`env.first_set`) and gives the default, so a host that wants a setting to fit no alias names a pattern no alias has.

Every caller also belongs to a CLASS (`class_of`: agent, service, client, other; the table is `caller_classes`), and the class says whether the caller is kept on the link that
holds its prompt cache (`room_sticky`) and how long it may wait for a lane (`lane_wait`). A class is matched by the same kind of patterns (`AGENT_CALLERS`, `SERVICE_CALLERS`,
`CLIENT_CALLERS`) or named by the key's own metadata, `free_llm_class` - and only `client`: a key's metadata can only move it down. `ROOM_STICKY_CALLERS` and `LANE_WAIT_CALLERS` no longer exist.

Stdlib only; imported by the gateway callbacks, which the proxy loads from its own directory.
"""
import fnmatch
import os
import sys


def _host_setting_reader():
    """`lib/env.py` (environment, hooks.env, default), found beside this module, in $FREE_LLM_LIB or in the installed
    library directory; None when it is nowhere, and then the process environment alone answers."""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (os.environ.get("FREE_LLM_LIB") or "", os.path.join(here, "lib"), here, "/usr/local/lib/free-llm"):
        if base and os.path.isfile(os.path.join(base, "env.py")):
            if base not in sys.path:
                sys.path.append(base)
            try:
                import env
                return env
            except Exception:                                # noqa: BLE001 - a broken helper must not stop the proxy loading
                return None
    return None


_READER = []                                                 # [the helper module or None], found once
_HOOKS = {"stamp": None, "values": {}}                       # hooks.env as last read, and the stat it was read at


def reset():
    """Forget what was read (a test that rewrites a file in place within one clock tick)."""
    del _READER[:]
    _HOOKS.update(stamp=None, values={})


def _hooks_value(reader, setting):
    """`setting` in the host's hooks.env, None when it is not there; the file is parsed again only when its stat changes
    (a request asks for up to a dozen patterns: one stat each, not one parse each)."""
    try:
        path = reader.hooks_path()
        info = os.stat(path)
        stamp = (path, info.st_mtime_ns, info.st_size, info.st_ino)
        if _HOOKS["stamp"] != stamp:
            with open(path, encoding="utf-8") as handle:
                _HOOKS.update(stamp=stamp, values=reader.parse(handle.read()))
        return _HOOKS["values"].get(setting)
    except (OSError, UnicodeError):
        _HOOKS.update(stamp=None, values={})
        return None


def _setting(setting, default):
    """The host's value of `setting`: the environment first, then hooks.env, then `default`, by the rule `lib/env.py` states
    (`env.first_set`: an empty value is an unset one). Without the helper on this host the environment alone answers, by the same rule."""
    if not _READER:
        _READER.append(_host_setting_reader())
    reader = _READER[0]
    if reader is None or not hasattr(reader, "first_set"):
        return os.environ.get(setting) or default            # the helper's rule, for a host that has no helper
    found = reader.first_set(os.environ.get(setting), _hooks_value(reader, setting))
    return default if found is None else found


def patterns(setting, default=""):
    """The patterns a host set under `setting`, else `default`: a tuple of words."""
    value = _setting(setting, default)
    return tuple(str(default if value is None else value).replace(",", " ").split())


def fits(listed, alias):
    """True when `alias` fits one of the patterns in `listed`."""
    name = str(alias or "")
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in listed)


def allowed(setting, default, alias):
    """True when `alias` fits the patterns the host set under `setting` (else `default`)."""
    return fits(patterns(setting, default), alias)


def _holders(kwargs):
    """The metadata dicts of a request, `litellm_metadata` ones and `metadata` ones apart: `(proxy_named, plain)`, each a list, the
    call's own first and the `litellm_params` copy a success or failure hook gets after."""
    params = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
    pick = lambda name: [d for d in (kwargs.get(name), params.get(name)) if isinstance(d, dict)]    # noqa: E731
    return pick("litellm_metadata"), pick("metadata")


def _auth_object(held):
    """The proxy's `user_api_key_auth` object of a request, or None. A request body is JSON, so it can only send a dict, a string or a
    number under that name; the proxy's own value is an object, and an object is the one thing a client cannot forge."""
    for meta in held:
        auth = meta.get("user_api_key_auth")
        if auth is not None and not isinstance(auth, (dict, list, tuple, str, bytes, int, float, bool)) and hasattr(auth, "key_alias"):
            return auth
    return None


def request_meta(kwargs):
    """What the proxy says about who made a request: `{"user_api_key_alias", "user_api_key_hash"}`, '' for what it does not say.

    Only proxy-set fields are read, never a field the client wrote. Per route (LiteLLM 1.99.0, `proxy/litellm_pre_call_utils.py`):

    * every route: the proxy stores the authenticated key as the object `user_api_key_auth` in its metadata dict; that is read first, wherever
      it is (`litellm_metadata`, `metadata`, and the same two in `litellm_params` for the success and failure hooks). It also settles a
      request whose key has no alias: the answer is '' and no other field is asked;
    * `/chat/completions`: the proxy names its dict `metadata` (the body's own `metadata` is merged into it, and the proxy writes its
      `user_api_key_*` fields over it); without the object the flat `user_api_key_alias` / `user_api_key_hash` there are read;
    * `/v1/messages` (and batches, responses, files, assistants): the proxy names its dict `litellm_metadata`, and `metadata` is the
      request BODY's own field, written by the client (Claude Code puts its `user_id` there). Once the request carries a `litellm_metadata`
      dict, `metadata` is never read.

    No top-level `user_api_key_alias` is read: a body may carry any top-level field and the proxy sets none of them."""
    named, plain = _holders(kwargs if isinstance(kwargs, dict) else {})
    auth = _auth_object(named + plain)
    if auth is not None:
        return {"user_api_key_alias": str(getattr(auth, "key_alias", None) or ""), "user_api_key_hash": str(getattr(auth, "api_key", None) or "")}
    for meta in named or plain:
        if meta.get("user_api_key_alias") or meta.get("user_api_key_hash"):
            return {"user_api_key_alias": str(meta.get("user_api_key_alias") or ""), "user_api_key_hash": str(meta.get("user_api_key_hash") or "")}
    return {"user_api_key_alias": "", "user_api_key_hash": ""}


def alias_of(kwargs):
    """The alias of the virtual key a request was made with ('' for the master key and for a request with no key)."""
    return request_meta(kwargs)["user_api_key_alias"]


def key_of(kwargs):
    """The caller's own stable key: its alias, else the hash of the key it presented ('' when the request names neither)."""
    return alias_of(kwargs) or request_meta(kwargs)["user_api_key_hash"]


def _classes():
    """`caller_classes` (the table), found beside this module."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.append(here)
    import caller_classes
    return caller_classes


def key_metadata(kwargs):
    """The metadata of the key a request was made with, as the proxy holds it (`{}` when it says none). Read like the alias is, from proxy-set fields only: the
    `metadata` attribute of the `user_api_key_auth` object (which settles it), else `user_api_key_metadata` of the proxy-named dict. The request body's own `metadata` is
    never read: a client must not be able to name its own class."""
    named, plain = _holders(kwargs if isinstance(kwargs, dict) else {})
    auth = _auth_object(named + plain)
    if auth is not None:
        found = getattr(auth, "metadata", None)
        return found if isinstance(found, dict) else {}
    for meta in named or plain:
        if meta.get("user_api_key_alias") or meta.get("user_api_key_hash"):
            found = meta.get("user_api_key_metadata")
            return found if isinstance(found, dict) else {}
    return {}


def class_of(kwargs):
    """The class of the caller (`caller_classes.CLASSES`): the first match of

      1. the key's metadata `free_llm_class`, when it is `client` (the one class a key may name: it can only move a key down; `agent` and `service` are host patterns only);
      2. the host's patterns, `AGENT_CALLERS`, `SERVICE_CALLERS`, `CLIENT_CALLERS`, in that order (`caller_classes.TABLE`) - never for a request with no alias;
      3. `other`: everything else, the master key included.

    Only proxy-set fields are read (`key_metadata`, `alias_of`). `rung` and `lead` are not classes: they are gates decided by `LAST_CHANCE_CALLERS` and `LEAD_CALLERS`."""
    caller_classes = _classes()
    named = key_metadata(kwargs).get("free_llm_class")
    if named in caller_classes.KEY_CLASSES:
        return named
    alias = alias_of(kwargs)
    if alias:
        for cls in caller_classes.MATCH_ORDER:
            row = caller_classes.TABLE[cls]
            if allowed(row["match"], row["default"], alias):
                return cls
    return "other"


def class_policy(kwargs):
    """`{"class": ..., "sticky", "wait", "price", "limits"}` for a request: its class and that class's behaviour (`caller_classes.policy_of`: the shipped row, then the
    host policy's `callers:` block)."""
    caller_classes = _classes()
    cls = class_of(kwargs)
    return dict(caller_classes.policy_of(cls), **{"class": cls})
