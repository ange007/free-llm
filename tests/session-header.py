# -*- coding: utf-8 -*-
"""`litellm/session_header.py`: a provider that asks for a session id per conversation gets the caller's own, not one shared by every room.

Plain assertions, no pytest, no litellm, no network: `python3 tests/session-header.py`. The registry is the shipped one with a host overlay of
two fixture providers (one asks for a session header and a user agent text, one only for a user agent), so the cases need no provider's name
in the code under test. What it cannot show - that the proxy calls the deployment hook with the request's metadata and that the header reaches
the wire - is shown on a gateway host with a Router and a real call (`async_pre_call_deployment_hook` on LiteLLM 1.99.0).
"""
import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
SCRATCH = tempfile.mkdtemp(prefix="session-header-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "overlay.json")
os.environ["LITELLM_DIR"] = SCRATCH
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
with open(os.environ["PROVIDER_REGISTRY_LOCAL"], "w", encoding="utf-8") as handle:
    json.dump({"providers": [
        {"id": "fixture_a", "api_base": "https://a.example/v1", "adapter": {"session_header": "X-Fixture-Session", "user_agent": "fixture-agent/9"}},
        {"id": "fixture_b", "api_base": "https://b.example/v1", "adapter": {"user_agent": True}},
        {"id": "fixture_c", "api_base": "https://c.example/v1"},
    ]}, handle)
with open(os.path.join(SCRATCH, "fixture_a-session"), "w", encoding="utf-8") as handle:
    handle.write("rig-fixed-a\n")

import callers                                               # noqa: E402
import provider_map                                          # noqa: E402
import session_header as sh                                  # noqa: E402

failed = []


def check(what, condition, detail=""):
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))
    if not condition:
        failed.append(what)


A, B, C = "https://a.example/v1", "https://b.example/v1", "https://c.example/v1"
GO = json.load(open(os.environ["PROVIDER_REGISTRY"], encoding="utf-8"))
GO = next(e for e in GO["providers"] if (e.get("adapter") or {}).get("session_header") == "x-opencode-session")
GO_BASE = GO["api_base"]


def call(base, alias=None, headers=None, meta="metadata", **more):
    kwargs = {"model": "m", "api_base": base, "messages": []}
    if headers is not None:
        kwargs["extra_headers"] = headers
    if alias is not None:
        kwargs[meta] = {"user_api_key_alias": alias}
    kwargs.update(more)
    return kwargs


def sent(kwargs):
    return asyncio.run(sh.handler.async_pre_call_deployment_hook(kwargs, None)).get("extra_headers") or {}


FIXED = {"X-Fixture-Session": "rig-fixed-a"}

# 1. two rooms, two sessions; one room keeps its own across calls
one, two = sent(call(A, "room-aaaa1111-t1", dict(FIXED)))["X-Fixture-Session"], sent(call(A, "room-bbbb2222-t1", dict(FIXED)))["X-Fixture-Session"]
check("two rooms get two sessions", one != two and one.startswith("rig-") and two.startswith("rig-"), (one, two))
check("a session is rig- and 16 hex digits, and does not contain the key", len(one) == 4 + 16 and "room" not in one and int(one[4:], 16) >= 0, one)
again = [sent(call(A, "room-aaaa1111-t1", dict(FIXED)))["X-Fixture-Session"] for _ in range(3)]
check("one room keeps its session across calls", set(again) == {one}, again)
check("... through the other metadata name a route may use (`litellm_metadata`)",
      sent(call(A, "room-aaaa1111-t1", dict(FIXED), meta="litellm_metadata"))["X-Fixture-Session"] == one)
check("... and a task of the same room under another key is another conversation", sent(call(A, "room-aaaa1111-t2", dict(FIXED)))["X-Fixture-Session"] != one)
check("the session is a function of the key alone (the same on a fresh call of a fresh dict)", sh.session_id("room-aaaa1111-t1") == one)

# 2. a caller with no key gets the fallback
check("a caller with no key keeps the deployment's fixed value", sent(call(A, None, dict(FIXED))) == dict(FIXED, **{"User-Agent": "fixture-agent/9"}),
      sent(call(A, None, dict(FIXED))))
check("an empty alias (the master key) is no key", sent(call(A, "", dict(FIXED)))["X-Fixture-Session"] == "rig-fixed-a")
check("a deployment that carries no header gets the entry's fixed value from its file", sent(call(A, None, None))["X-Fixture-Session"] == "rig-fixed-a")
check("... and a caller with a key gets its own there too", sent(call(A, "room-aaaa1111-t1", None))["X-Fixture-Session"] == one)
hashed = dict(call(A, None, dict(FIXED)), metadata={"user_api_key_hash": "abc123"})
check("a key with no alias is told by the hash of the key", sent(hashed)["X-Fixture-Session"] == sh.session_id("abc123") != "rig-fixed-a")
check("the alias outranks the hash", sent(dict(hashed, metadata={"user_api_key_alias": "room-aaaa1111-t1", "user_api_key_hash": "abc123"}))["X-Fixture-Session"] == one)
check("a header written in another case is replaced, not duplicated",
      sent(call(A, "room-aaaa1111-t1", {"x-fixture-session": "rig-fixed-a"})).get("X-Fixture-Session") == one
      and len([k for k in sent(call(A, "room-aaaa1111-t1", {"x-fixture-session": "rig-fixed-a"})) if k.lower() == "x-fixture-session"]) == 1)
check("the other headers a deployment carries stay", sent(call(A, "room-aaaa1111-t1", {"X-Other": "1"}))["X-Other"] == "1")

# 3. a provider that asks for nothing is untouched
plain = call(C, "room-aaaa1111-t1", {"X-Other": "1"})
check("a provider with no session_header and no user_agent gets the very same kwargs", asyncio.run(sh.handler.async_pre_call_deployment_hook(plain, None)) is plain)
check("an endpoint the registry does not know is untouched", sent(call("https://nowhere.example/v1", "room-a", {"X-Other": "1"})) == {"X-Other": "1"})
check("a request with no api_base is untouched", sent(call(None, "room-a", {"X-Other": "1"}, api_base=None)) == {"X-Other": "1"})
check("a provider that asks only for a user agent gets no session header", "X-Fixture-Session" not in sent(call(B, "room-a")) and
      not any("session" in k.lower() for k in sent(call(B, "room-a"))), sent(call(B, "room-a")))

# 4. the user agent only where asked, the entry's text, or the orchestrator's own
check("a registry text is the user agent", sent(call(A, "room-a", dict(FIXED)))["User-Agent"] == "fixture-agent/9")
check("`user_agent: true` is this gateway's own, with a version", sent(call(B, "room-a"))["User-Agent"] == "free-llm/%s" % provider_map.USER_AGENT_VERSION)
check("no user agent where the entry does not ask", "User-Agent" not in sent(call(C, "room-a", {"X-Other": "1"})))
check("a user agent the deployment already carries stays", sent(call(B, "room-a", {"user-agent": "mine/1"})) == {"user-agent": "mine/1"})

# 5. what the request carried is not edited (the router's own dict is the next attempt's start)
carried = dict(FIXED)
original = call(A, "room-aaaa1111-t1", carried)
sent(original)
check("the deployment's own extra_headers dict is not edited", carried == FIXED and original["extra_headers"] is carried, carried)

# 6. fail open
bad_headers = call(A, "room-a", ["not", "a", "dict"])
check("extra_headers that are not a dict leave the request as it is", asyncio.run(sh.handler.async_pre_call_deployment_hook(bad_headers, None)) is bad_headers)
real_entry = provider_map.entry_serving


def boom(_):
    raise RuntimeError("registry blew up")


provider_map.entry_serving = boom
boomed = call(A, "room-a", dict(FIXED))
check("an error while reading the registry leaves the request unchanged", asyncio.run(sh.handler.async_pre_call_deployment_hook(boomed, None)) is boomed)
provider_map.entry_serving = real_entry
real_key = callers.key_of
callers.key_of = boom
boomed = call(A, "room-a", dict(FIXED))
check("an error while reading the caller's key leaves the request unchanged", asyncio.run(sh.handler.async_pre_call_deployment_hook(boomed, None)) is boomed)
callers.key_of = real_key
for odd in (None, {}, {"api_base": 5}, {"api_base": A, "metadata": "text"}, {"api_base": A, "metadata": ["x"]}):
    try:
        out = asyncio.run(sh.handler.async_pre_call_deployment_hook(odd, None))
        check("odd kwargs %r do not raise" % (odd,), True)
    except Exception as error:                               # noqa: BLE001
        check("odd kwargs %r do not raise" % (odd,), False, error)
saved = os.environ["PROVIDER_REGISTRY"]
os.environ["PROVIDER_REGISTRY"] = os.path.join(SCRATCH, "missing.json")
provider_map.reset()
check("a registry nobody can read is no entry: the request passes unchanged", sent(call(A, "room-a", dict(FIXED))) == FIXED)
os.environ["PROVIDER_REGISTRY"] = saved
provider_map.reset()

# 7. the registry data that drives it, and the direct calls of the tools
check("the shipped Go entry names the header and asks for a user agent, with its source",
      provider_map.session_header(GO) == "x-opencode-session" and provider_map.user_agent(GO) == "free-llm/%s" % provider_map.USER_AGENT_VERSION
      and "opencode.ai/docs/go" in str(GO["adapter"].get("session_source")))
shipped = sent(call(GO_BASE, "room-aaaa1111-t1", {"x-opencode-session": "rig-fixed"}))
check("the shipped Go entry gets the room's session and the orchestrator's user agent",
      shipped.get("x-opencode-session") == one and shipped.get("User-Agent", "").startswith("free-llm/"), shipped)
direct = provider_map.serving_headers("https://opencode.ai/zen/go/v1")
check("a direct call (a tool's probe, a hand-written deployment) asks `serving_headers` and gets the fixed value and the agent",
      set(direct) == {"x-opencode-session", "User-Agent"}, direct)
check("an endpoint that asks for nothing requires no header", provider_map.serving_headers(C) == {} and provider_map.serving_headers("https://nowhere.example") == {})
check("the fixed value is the entry's file", provider_map.serving_headers(A)["X-Fixture-Session"] == "rig-fixed-a")
check("a registry nobody can read requires no header (a probe goes on without)",
      (lambda: (os.environ.__setitem__("PROVIDER_REGISTRY", os.path.join(SCRATCH, "missing.json")), provider_map.reset(),
                provider_map.serving_headers(A))[-1])() == {})
os.environ["PROVIDER_REGISTRY"] = saved
provider_map.reset()

# 8. the reader of the caller's key
check("`callers.key_of`: alias, else hash, else nothing",
      callers.key_of({"metadata": {"user_api_key_alias": "r", "user_api_key_hash": "h"}}) == "r"
      and callers.key_of({"litellm_metadata": {"user_api_key_hash": "h"}}) == "h" and callers.key_of({"metadata": {}}) == "" and callers.key_of(None) == "")

# 9. no provider is named in the code
text = open(os.path.join(ROOT, "litellm", "session_header.py"), encoding="utf-8").read().split('"""', 2)[2]
check("the module's code names no provider", not any(word in text.lower() for word in ("opencode", "hetzner", "nvidia", "openrouter")))

print()
print("%d failed: %s" % (len(failed), ", ".join(failed)) if failed else "all passed")
sys.exit(1 if failed else 0)
