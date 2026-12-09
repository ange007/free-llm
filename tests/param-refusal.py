# -*- coding: utf-8 -*-
"""A deployment that refuses a request parameter is learned from its answer; a walk stops when its caller has gone.

Measured 2026-10-31 on a live gateway (LiteLLM 1.99): the head of `lead` answered HTTP 400 `invalid temperature: only 1 is allowed for this
model` to every call with `temperature: 0` (10 / 129 / 16 / 34 / 64 / 12 calls a day over 10-26..31, each falling to the slow links), and when the
the orchestrator's splitter hung up at its 300 s the chain went on opening links for up to 900 s. Plain assertions, no pytest, no litellm, no network, nothing under
/etc/litellm: `python3 tests/param-refusal.py`.

  1. the reading (`param_refusal.parse`): the parameters a refusal names among those the request sent, the one value it allows, nothing for a
     status that is no refusal, a name the request did not carry, or a parameter that is no tuning knob
  2. the key (`param_refusal.key_of`): the identity layer's `<basket>|<model>` - the endpoint decides, a host the registry does not know is never filed
  3. the walk (`chain_deadline`): the first refusal is filed and the SAME link is answered at once, without failing over; the next call is
     fixed before it is made; a model that took the parameter is untouched; a refusal that survives the fix is an ordinary failure; a `set`
     coerces to the allowed value; a stale fact is not believed
  4. the caller's clock (`x-free-llm-deadline`): the budget is the smaller of the lane's and the caller's; no header keeps the lane's
  5. the caller gone: a request not streamed whose client has disconnected opens no further link, and says so; a stream is not probed
"""
import asyncio
import atexit
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="param-refusal-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["PARAM_REFUSALS_FILE"] = os.path.join(WORK, "param-refusals.json")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(WORK, "none.json")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


REFUSAL = "litellm.BadRequestError: OpenAIException - invalid temperature: only 1 is allowed for this model"

# ---- 1. the reading ----------------------------------------------------------------------------------------------------------------------
print("1. parse")
param_refusal = importlib.import_module("param_refusal")
parse = param_refusal.parse
check("`invalid temperature: only 1 is allowed` on a request that sent temperature 0 sets it to 1",
      parse(400, REFUSAL, {"temperature": 0, "messages": []}) == [("temperature", ("set", 1.0))], parse(400, REFUSAL, {"temperature": 0}))
check("`unsupported parameter: 'top_p'` drops it (no value is allowed)",
      parse(400, "Unsupported parameter: 'top_p' is not supported with this model", {"top_p": 0.9, "temperature": 0.2}) == [("top_p", ("drop", None))])
check("a refusal that says only 'must be between 0 and 1' allows no one value: the parameter is dropped",
      parse(400, "invalid temperature: must be between 0 and 1", {"temperature": 3}) == [("temperature", ("drop", None))])
check("a non-numeric parameter is dropped, never coerced",
      parse(422, "reasoning_effort: only high is allowed", {"reasoning_effort": "low"}) == [("reasoning_effort", ("drop", None))])
check("a name the request did not carry is not read", parse(400, REFUSAL, {"top_p": 1}) == [])
check("a server error or a rate limit is no refusal of a value", parse(500, REFUSAL, {"temperature": 0}) == [] and parse(429, REFUSAL, {"temperature": 0}) == [])
check("a 400 with no refusal word names nothing", parse(400, "temperature", {"temperature": 0}) == [])
check("tools, messages, the token limit and the stop sequences are never dropped, whatever a refusal says",
      parse(400, "tools is not supported; max_tokens invalid; messages invalid; stop is not supported",
            {"tools": [], "messages": [], "max_tokens": 5, "stop": ["x"]}) == [])
check("a name inside another word is not the parameter (`top_p` in `stop_prompt`)", parse(400, "stop_top_pk is not supported", {"top_p": 1}) == [])

# ---- 2. the key --------------------------------------------------------------------------------------------------------------------------
print("2. key_of")
with open(os.environ["PROVIDER_REGISTRY"], encoding="utf-8") as fh:
    registry = json.load(fh)
rows = registry.get("providers", registry) if isinstance(registry, dict) else registry
rows = rows if isinstance(rows, list) else list(rows.values())
based = [r for r in rows if isinstance(r, dict) and r.get("api_base") and r.get("id")]
A, B = based[0], based[1]
head_a = {"model": "openai/vendor/head-x", "api_base": A["api_base"]}
head_b = {"model": "openai/vendor/head-x", "api_base": B["api_base"]}
key_a, key_b = param_refusal.key_of(head_a), param_refusal.key_of(head_b)
check("the endpoint names the basket and the upstream id the model: `<basket>|vendor/head-x`",
      bool(key_a) and "|" in key_a and key_a.endswith("|vendor/head-x"), key_a)
check("the same generic route on two providers' endpoints is two keys", key_a and key_b and key_a != key_b, (key_a, key_b))
check("a host the registry does not know is never filed", param_refusal.key_of({"model": "openai/vendor/head-x", "api_base": "https://nowhere.example/v1"}) is None)
check("a deployment with no route is never filed", param_refusal.key_of({"api_base": A["api_base"]}) is None)

# ---- 3. the walk -------------------------------------------------------------------------------------------------------------------------
print("3. chain_deadline: learn, retry the same link, apply")


class _Err(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.message, self.status_code = message, status_code


class _Timeout(Exception):
    def __init__(self, message="", model="", llm_provider="", **_kw):
        super().__init__(message)
        self.message = message


ALWAYS = set()              # deployments that refuse a parameter whatever the request carries
SENT = []                    # what each attempt really sent: (deployment route, its temperature or None)
REFUSES = {head_a["model"] + "@" + A["api_base"]: "temperature"}      # the one deployment that refuses a temperature


class _Router(object):
    """The router as far as chain_deadline reads it: `make_call` chooses the deployment, lets `_get_timeout` fix the call (as `_update_kwargs_with_deployment`
    does on the dict `_acompletion` spreads into the call), and answers or refuses."""
    deployment = head_a

    async def make_call(self, original_function, *args, **kwargs):
        local = dict(kwargs)                                           # `**kwargs` of `_acompletion`: a dict of its own
        meta = local["metadata"]
        meta.update(deployment_model_name="lead", deployment=self.deployment["model"])
        self._get_timeout(local, self.deployment)
        SENT.append((self.deployment["model"], local.get("temperature")))
        if self.deployment["model"] in ALWAYS:
            raise _Err("Unsupported parameter: top_p is not supported", 400)
        refused = REFUSES.get(self.deployment["model"] + "@" + self.deployment["api_base"])
        if refused and refused in local and not (refused == "temperature" and local[refused] == 1.0):
            raise _Err(REFUSAL, 400)
        return "answered"

    def _get_timeout(self, kwargs, data):
        return (data or {}).get("timeout")

    def _time_to_sleep_before_retry(self, e, *args, **kwargs):
        return 0

    async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
        return None

    @staticmethod
    def generate_model_id(model_group, litellm_params):
        return model_group


def stub_litellm(router_class):
    stub = types.ModuleType("litellm")
    stub.Timeout = _Timeout
    stub.__path__ = []
    subs = {"litellm.integrations": {}, "litellm.integrations.custom_logger": {"CustomLogger": object}, "litellm.router": {"Router": router_class}}
    for name, attrs in subs.items():
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub


stub_litellm(_Router)
deadline = importlib.import_module("chain_deadline")
router = _Router()


def call(deployment, temperature=0, lane="lead", headers=None, stream=False):
    """One request through `_make_call`; returns (result or the error raised, the request's metadata)."""
    router.deployment = deployment
    meta = {"headers": headers} if headers else {}
    kwargs = {"model": lane, "metadata": meta, "temperature": temperature, "messages": [{"role": "user", "content": "hi"}]}
    if stream:
        kwargs["stream"] = True
    del SENT[:]
    try:
        return asyncio.run(deadline._make_call(router, None, **kwargs)), meta
    except Exception as error:                                         # noqa: BLE001
        return error, meta


result, meta = call(head_a)
check("the first call is refused, the refusal is filed and the SAME link answers it at once (no failover)",
      result == "answered" and len(SENT) == 2 and SENT[0] == (head_a["model"], 0) and SENT[1] == (head_a["model"], 1.0), (result, SENT))
fixes = (meta.get("spend_logs_metadata") or {}).get("fl_param_fixes")
check("the fix is stamped on the request's spend-log metadata", fixes and fixes[0]["param"] == "temperature" and fixes[0]["action"] == "set", fixes)
stored = json.load(open(os.environ["PARAM_REFUSALS_FILE"], encoding="utf-8"))
check("the store holds it under `<basket>|<model>` with the allowed value and the refusal's words",
      list(stored) == [key_a] and stored[key_a]["temperature"]["action"] == "set" and stored[key_a]["temperature"]["value"] == 1.0
      and "only 1 is allowed" in stored[key_a]["temperature"]["text"], stored)

result, meta = call(head_a)
check("the next call is fixed before it is made: one attempt, temperature already 1.0, no refusal and no stamp",
      result == "answered" and SENT == [(head_a["model"], 1.0)] and "fl_param_fixes" not in (meta.get("spend_logs_metadata") or {}), (result, SENT))
check("a deployment that took the parameter keeps what the caller sent", call(head_b)[0] == "answered" and SENT == [(head_b["model"], 0)], SENT)

REFUSES[head_a["model"] + "@" + A["api_base"]] = "temperature"
store_row = stored[key_a]["temperature"]
# the fix is left out of a refusal that survives it: another deployment refuses even the value 1
other = {"model": "openai/vendor/stubborn", "api_base": B["api_base"]}
ALWAYS.add(other["model"])


def stubborn_call():
    router.deployment = other
    meta = {}
    kwargs = {"model": "lead", "metadata": meta, "top_p": 0.5, "messages": []}
    del SENT[:]
    try:
        return asyncio.run(deadline._make_call(router, None, **kwargs))
    except Exception as error:                                         # noqa: BLE001
        return error


refused_again = stubborn_call()
check("a refusal the fix does not cure is retried once, then an ordinary failure (no loop)",
      isinstance(refused_again, _Err) and len(SENT) == 2 and SENT[0][0] == SENT[1][0], (refused_again, SENT))

# a stale fact is not believed: the same call goes out as the caller asked, is refused again and relearned
data = json.load(open(os.environ["PARAM_REFUSALS_FILE"], encoding="utf-8"))
data[key_a]["temperature"]["last"] = time.time() - 5 * 86400
json.dump(data, open(os.environ["PARAM_REFUSALS_FILE"], "w", encoding="utf-8"))
param_refusal._view["at"] = 0.0
result, meta = call(head_a)
check("a fact older than its TTL is not believed: the parameter goes out again, the refusal is relearned inside the call",
      result == "answered" and SENT[0] == (head_a["model"], 0) and SENT[-1] == (head_a["model"], 1.0), SENT)

# a `drop` for a refusal with no allowed value
REFUSAL_DROP = "Unsupported parameter: 'top_p' is not supported with this model"
drop_dep = {"model": "openai/vendor/drops", "api_base": B["api_base"]}


class _DropRouter(_Router):
    async def make_call(self, original_function, *args, **kwargs):
        local = dict(kwargs)
        local["metadata"].update(deployment_model_name="lead", deployment=drop_dep["model"])
        self._get_timeout(local, drop_dep)
        SENT.append((drop_dep["model"], local.get("top_p")))
        if "top_p" in local:
            raise _Err(REFUSAL_DROP, 400)
        return "answered"


# the class `deadline` patched is `_Router`; swap the original implementation the wrapper calls
original_make_call = deadline._original_make_call
deadline._original_make_call = _DropRouter.make_call
del SENT[:]
meta = {}
result = asyncio.run(deadline._make_call(router, None, model="lead", metadata=meta, top_p=0.9, messages=[]))
check("a refusal with no allowed value drops the parameter and the same link answers", result == "answered" and SENT == [(drop_dep["model"], 0.9), (drop_dep["model"], None)], SENT)
del SENT[:]
result = asyncio.run(deadline._make_call(router, None, model="lead", metadata={}, top_p=0.9, messages=[]))
check("and the next call leaves it out from the start", result == "answered" and SENT == [(drop_dep["model"], None)], SENT)
deadline._original_make_call = original_make_call

# ---- 4. the caller's clock ---------------------------------------------------------------------------------------------------------------
print("4. x-free-llm-deadline")
now = time.time()
lead = deadline.LEAD_SECONDS
budget_plain = deadline.budget_for({"model": "lead", "metadata": {}})
budget_300 = deadline.budget_for({"model": "lead", "metadata": {"headers": {"X-Free-LLM-Deadline": str(now + 300)}}})
check("a `lead` request with no header keeps the lane's %g s" % lead, budget_plain == lead, budget_plain)
check("one whose caller says it stops at now + 300 s gets 300 s (the header name is read in any case)", 298.0 <= budget_300 <= 300.5, budget_300)
check("the old header name `x-rig-deadline` still sets the deadline (compat, removed with LEGACY_DEADLINE_HEADER)",
      298.0 <= deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-rig-deadline": str(now + 300)}}}) <= 300.5)
check("the new header wins when a request carries both",
      298.0 <= deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-rig-deadline": str(now + 100), "x-free-llm-deadline": str(now + 300)}}}) <= 300.5)
check("a deadline further off than the lane's budget does not lengthen it", deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-free-llm-deadline": str(now + 5000)}}}) == lead)
check("a deadline already past still leaves the first link its minimum, never zero",
      deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-free-llm-deadline": str(now - 10)}}}) == deadline.MIN_LINK_SECONDS)
check("a value that is no time (text, a year away) is ignored",
      deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-free-llm-deadline": "soon"}}}) == lead
      and deadline.budget_for({"model": "lead", "metadata": {"headers": {"x-free-llm-deadline": str(now + 9e8)}}}) == lead)
kwargs = {"model": "lead", "metadata": {"headers": {"x-free-llm-deadline": str(now + 300)}}}
state = deadline.chain_clock(kwargs, create=True)
check("the clock stamped on the request ends at the caller's deadline, and the wait for a free link no later",
      abs(state["deadline"] - (now + 300)) < 2 and state["patience"] <= 300.5, state)
state["attempts"] = 1
state["deadline"] = time.time() + 5.0                                  # the caller's 300 s is nearly spent: no link is opened
try:
    asyncio.run(deadline._make_call(router, None, **kwargs))
    stopped = None
except Exception as error:                                             # noqa: BLE001
    stopped = error
check("no link is opened once the caller's deadline is within the minimum link time", stopped is not None and getattr(stopped, "_rig_chain_stop", False), stopped)

# ---- 5. the caller gone -------------------------------------------------------------------------------------------------------------------
print("5. the client disconnected")


class _Request(object):
    def __init__(self, gone):
        self.gone, self.asked = gone, 0

    async def is_disconnected(self):
        self.asked += 1
        return self.gone


async def two_links(request, **extra):
    deadline._REQUEST.set(request)
    meta = {}
    kwargs = dict({"model": "lead", "metadata": meta, "messages": []}, **extra)
    router.deployment = head_b
    first = await deadline._make_call(router, None, **kwargs)
    try:
        second = await deadline._make_call(router, None, **kwargs)
    except Exception as error:                                         # noqa: BLE001
        second = error
    return first, second, meta


req = _Request(gone=True)
first, second, meta = asyncio.run(two_links(req))
check("the first link is always opened (the client has only just connected)", first == "answered" and req.asked == 1, (first, req.asked))
check("the second is not opened when the client has disconnected: a stop that sleeps for nothing, stamped `fl_client_gone`",
      getattr(second, "_rig_chain_stop", False) and "client disconnected" in str(second)
      and (meta.get("spend_logs_metadata") or {}).get("fl_client_gone", [{}])[0].get("attempts") == 1, (second, meta))
req = _Request(gone=False)
first, second, meta = asyncio.run(two_links(req))
check("a client that is still listening gets its second link", second == "answered", second)
req = _Request(gone=True)
first, second, meta = asyncio.run(two_links(req, stream=True))
check("a stream is not probed (LiteLLM cancels it itself, and the probe would take the disconnect it waits for)", second == "answered" and req.asked == 0, (second, req.asked))
first, second, meta = asyncio.run(two_links(None))
check("a call that reached the router with no request (a tool, a test) is never stopped", second == "answered", second)

print("")
print("FAILED: %d" % len(failed) if failed else "all ok")
sys.exit(1 if failed else 0)
