# -*- coding: utf-8 -*-
"""A provider that asks for a session id per conversation gets the caller's own, and the orchestrator's own user agent where it asks for one.

Some endpoints route and cache by a session the client names: OpenCode Go "asks for a stable session ID in x-opencode-session for each
conversation" and for the client's own user agent "rather than a generic SDK or HTTP-library name" (https://opencode.ai/docs/go/, read
2026-10-20), and answers HTTP 400 MissingSessionID without the header. The planner wrote ONE fixed value into every such deployment
(`extra_headers`), so every room and lane shared a single session: nothing the provider routes or caches by could tell two rooms apart,
and the traffic did not look like the coding-agent traffic the plan is meant for.

What this does. ONE hook, `async_pre_call_deployment_hook`: LiteLLM calls it once per attempt, AFTER the router has chosen the deployment and
BEFORE the request goes out, with the kwargs of that attempt - so it knows the endpoint (`api_base`) and the caller's key (the request's
`metadata`), which the proxy-level `async_pre_call_hook` cannot know together: it runs before a lane picks its deployment, so a header
it set would go to every provider the lane may fall to, and the request's own `extra_headers` replace the deployment's whole dict
instead of adding to it. For the endpoint's registry entry (`provider_map.entry_serving`):

  * `adapter.session_header` names the header: it is set to `rig-<sha1 of the caller's key, 16 hex digits>`. The caller's key is the alias
    of the virtual key it presented (a room's key is `room-<id>-<task>`, minted once for that conversation), else the hash of the key;
    the same caller keeps one session across its calls and two callers never share one. A caller with no key (the master key, a tool's
    own call) keeps the deployment's fixed value, or the entry's (`provider_map.fixed_session`) where the deployment carries none;
  * `adapter.user_agent` sets `User-Agent` (`free-llm/<version>`) unless the deployment already carries one.

An entry that asks for neither is not touched, and nothing here names a provider. Fail open: any error leaves the request as it came.
Only `extra_headers` of this attempt's kwargs change (a copy: the router's own dict is not edited, so the next attempt starts from the
deployment's value again).
"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (the caller's key, read as every per-caller module reads it)
import provider_map                                          # noqa: E402  (what an endpoint asks of a call: registry `adapter`)

try:
    from litellm.integrations.custom_logger import CustomLogger
except Exception:                                            # noqa: BLE001 - tests import the pure helpers without litellm
    class CustomLogger(object):                              # type: ignore[no-redef]
        pass

SESSION_PREFIX = "rig-"
DIGITS = 16


def session_id(key):
    """The session id of a caller's key: short, stable, and not the key (an alias is written into a provider's logs)."""
    return SESSION_PREFIX + hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:DIGITS]


def _without(headers, name):
    """`headers` with every spelling of `name` removed (header names are not case sensitive)."""
    return {k: v for k, v in headers.items() if str(k).lower() != name.lower()}


def with_session(kwargs):
    """`kwargs` for this attempt with the headers the endpoint asks for, or `kwargs` itself when it asks for none or the request has no endpoint."""
    base = (kwargs or {}).get("api_base")
    entry = provider_map.entry_serving(base) if base else None
    name, agent = provider_map.session_header(entry), provider_map.user_agent(entry)
    if not name and not agent:
        return kwargs
    carried = kwargs.get("extra_headers")
    if carried is not None and not isinstance(carried, dict):
        return kwargs
    headers = dict(carried or {})
    if name:
        key = callers.key_of(kwargs)
        if key:
            headers = _without(headers, name)
            headers[name] = session_id(key)
        elif not any(str(k).lower() == name.lower() and str(v or "").strip() for k, v in headers.items()):
            headers[name] = provider_map.fixed_session(entry)
    if agent and not any(str(k).lower() == "user-agent" and str(v or "").strip() for k, v in headers.items()):
        headers["User-Agent"] = agent
    return dict(kwargs, extra_headers=headers)


class SessionHeader(CustomLogger):
    """Registered so the proxy calls the deployment hook; the work is `with_session`."""

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        try:
            return with_session(kwargs)
        except Exception:                                    # noqa: BLE001 - the request matters more than its header
            return kwargs


handler = SessionHeader()
try:
    import hookstate
    hookstate.loaded("session_header")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
