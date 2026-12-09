# -*- coding: utf-8 -*-
"""`litellm/callers.py`: who made a request is read from what the proxy set, never from a field the client wrote.

Plain assertions, no pytest, no litellm, no network: `python3 tests/caller-from-proxy.py`. The kwargs below have the shapes measured on a
gateway host (LiteLLM 1.99.0, a proxy with a custom auth that returns a key with an alias, one request per route, every hook logged):

* `/chat/completions`: the hooks see one dict, `metadata`, the proxy's own (the body's `metadata` merged in, the proxy's `user_api_key_*`
  fields written over it), holding the object `user_api_key_auth`;
* `/v1/messages`: the hooks see `litellm_metadata` (the proxy's, with the object) AND `metadata` (the body's own field: Claude Code's
  `user_id`, or whatever a client writes there); no `user_api_key_*` field of the body's survives on that proxy version, and the other fields do;
* the success and failure hooks see the same two dicts under `litellm_params`.

What it cannot show - that the proxy sets these on every hook of a live request - is the live run described above.
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
sys.path.insert(0, LITELLM)
os.environ["FREE_LLM_LIB"] = os.path.join(HERE, "..", "lib")
for name in ("ROOM_STICKY_CALLERS", "LANE_WAIT_CALLERS", "AGENT_CALLERS", "SERVICE_CALLERS", "CLIENT_CALLERS", "LEAD_CALLERS", "LAST_CHANCE_CALLERS"):
    os.environ.pop(name, None)

import callers                                               # noqa: E402

spec = importlib.util.spec_from_file_location("room_sticky_under_test", os.path.join(LITELLM, "room_sticky.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

failed = []


def check(what, condition, detail=""):
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))
    if not condition:
        failed.append(what)


class Auth(object):
    """What the proxy stores: an object with the key's fields (UserAPIKeyAuth), not a dict."""

    def __init__(self, alias, api_key="hashed-token"):
        self.key_alias, self.api_key = alias, api_key


REAL, SPOOF = "room-real0001-t1", "last-resort-1"
BODY = {"user_api_key_alias": SPOOF, "user_api_key_hash": "spoofhash", "free_llm_class": "agent", "user_id": "u"}


def chat(alias=REAL, body=None):
    """`/chat/completions`: the proxy's dict is `metadata`."""
    return {"metadata": dict(body or {}, user_api_key_auth=Auth(alias), user_api_key_alias=alias, user_api_key_hash="hashed-token")}


def messages(alias=REAL, body=None, params=False):
    """`/v1/messages`: the proxy's dict is `litellm_metadata`, `metadata` is the body's own."""
    kwargs = {"litellm_metadata": {"user_api_key_auth": Auth(alias), "user_api_key_alias": alias, "user_api_key_hash": "hashed-token"}, "metadata": dict(body or {})}
    return {"litellm_params": kwargs} if params else kwargs


# 1. the real alias is read on both routes, and by the success hook
check("chat route: the alias of the key", callers.alias_of(chat()) == REAL)
check("messages route: the alias of the key", callers.alias_of(messages()) == REAL)
check("messages route, Claude Code's own `user_id` in the body's metadata: still the alias of the key (it used to read as '')",
      callers.alias_of(messages(body={"user_id": "user_abc_account_x_session_y"})) == REAL)
check("success / failure hooks (`litellm_params`): both routes", callers.alias_of(messages(params=True)) == REAL
      and callers.alias_of({"litellm_params": chat()}) == REAL)
check("`key_of` is the alias, and for a key with no alias the hash",
      callers.key_of(messages()) == REAL and callers.key_of(messages(alias=None)) == "hashed-token")

# 2. a client's own field is never the caller
check("messages route: a spoofed alias and hash in the body's metadata are ignored", callers.alias_of(messages(body=BODY)) == REAL
      and callers.key_of(messages(body=BODY)) == REAL)
check("... also in the success hook", callers.alias_of(messages(body=BODY, params=True)) == REAL)
check("... also when the key has no alias: the master key is '' and the body cannot make it a caller",
      callers.alias_of(messages(alias=None, body=BODY)) == "" and callers.request_meta(messages(alias=None, body=BODY))["user_api_key_hash"] == "hashed-token")
check("chat route: a body field written over the proxy's is not read (the object settles it)", callers.alias_of(chat(body=BODY)) == REAL)
check("chat route, a master key: '' even if the dict carries an alias the object does not", callers.alias_of({"metadata": dict(chat(alias=None)["metadata"], user_api_key_alias=SPOOF)}) == "")
check("a top-level `user_api_key_alias` (any body field becomes a kwarg) is not read",
      callers.alias_of({"user_api_key_alias": SPOOF, "metadata": {}}) == "" and callers.alias_of(dict(chat(), user_api_key_alias=SPOOF)) == REAL)
forged = {"metadata": {"user_api_key_auth": {"key_alias": SPOOF}, "user_api_key_alias": "x"}, "litellm_metadata": {"user_api_key_auth": "x"}}
check("a `user_api_key_auth` a body can write (a dict, a string) is no proxy object", callers.request_meta(forged)["user_api_key_alias"] == "")
check("a request with a `litellm_metadata` dict never reads `metadata`, whatever it carries (no object)",
      callers.alias_of({"litellm_metadata": {"user_api_key_alias": REAL}, "metadata": {"user_api_key_alias": SPOOF}}) == REAL
      and callers.alias_of({"litellm_metadata": {"model_group": "x"}, "metadata": {"user_api_key_alias": SPOOF}}) == "")

# 3. what was there stays: flat fields without the object, patterns, odd input
check("no object: the flat fields of `metadata` (a hook that has no proxy object) and of `litellm_metadata`",
      callers.alias_of({"metadata": {"user_api_key_alias": REAL}}) == REAL and callers.alias_of({"litellm_metadata": {"user_api_key_alias": REAL}}) == REAL
      and callers.key_of({"metadata": {"user_api_key_hash": "h"}}) == "h" and callers.key_of({"metadata": {"user_api_key_alias": "r", "user_api_key_hash": "h"}}) == "r")
check("odd input is no caller", all(callers.alias_of(k) == "" for k in (None, {}, {"metadata": "text"}, {"metadata": ["x"]}, {"litellm_params": 5}, {"metadata": {}})))
check("patterns fit the whole alias, case-sensitively; `*` fits all; empty fits none",
      callers.fits(("room-*", "batch"), "room-a1") and callers.fits(("batch",), "batch") and not callers.fits(("room-*",), "Room-a1")
      and callers.fits(("*",), "") and not callers.fits((), "x") and not callers.fits(("room-*",), "xroom-1"))
os.environ["CALLER_PATTERNS_TEST"] = "room-*, batch"
check("`allowed` reads the host's setting", callers.allowed("CALLER_PATTERNS_TEST", "", "batch") and not callers.allowed("CALLER_PATTERNS_TEST", "", "other")
      and callers.allowed("UNSET_CALLER_PATTERNS", "lead,lead-*", "lead-x"))

# 4. a module that decides per caller sees the same caller
class Router(object):
    groups = {"lane": ["d0"], "lane-fb1": ["d1"]}
    fallbacks = [{"lane": ["lane-fb1"]}]

    def get_model_list(self, model_name=None):
        return [{"model_info": {"id": i}} for i in self.groups.get(model_name, [])]


def pinned_for(kwargs):
    return rs.decide(Router(), "lane", False, kwargs, 1_000_000.0)


check("room_sticky: a room key on the messages route is pinned, as its own key", (pinned_for(messages()) or [None])[0] == (REAL, "lane"))
check("room_sticky: a body that claims a room key does not get a pin for a key that is not one", pinned_for(messages(alias="open-webui-chat", body=dict(BODY, user_api_key_alias="room-spoof"))) is None)
check("room_sticky: Claude Code's body (a `user_id`) does not hide a room key's alias", pinned_for(messages(body={"user_id": "u"})) is not None)

# 5. nothing reads the caller around the one reader
wait = open(os.path.join(LITELLM, "lane_wait.py"), encoding="utf-8").read()
check("lane_wait asks `callers.alias_of`, it reads no metadata of its own", "callers.alias_of(kwargs)" in wait and 'meta.get("user_api_key_alias")' not in wait)

print()
print("%d failed: %s" % (len(failed), ", ".join(failed)) if failed else "all passed")
sys.exit(1 if failed else 0)
