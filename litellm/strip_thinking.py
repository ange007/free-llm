"""Guardrails applied to every request and response through the gateway: a floor under truncated
output, and cleanup of leftover tool-call markup.

`async_pre_call_hook` raises `max_tokens` to `MIN_OUT` and downgrades `reasoning_effort` from `high` to
`low`, for the agent-facing tiers named in `AGENT_TIERS`. This has to be code, not `litellm_params`: a
client-supplied value always wins over a deployment's declared default (measured against the live router,
2026-09-12 — a `cheap`-tier request sending `max_tokens: 8` came back `finish_reason=length`,
`completion_tokens=5`, even though `cheap` declares `max_tokens: 4096`; the router builds its kwargs as
`{**litellm_params, ..., **kwargs}`, so the request always overrides the config).

`async_post_call_success_hook` strips leftover tool-call markup (`</function>`, `</tool_call>`, …) that
leaks into `content` when a model half-emits a call as text, and trims each tool call's arguments down to
the keys its own request-supplied JSON schema actually declares.

`async_pre_call_deployment_hook` turns reasoning off, request-side, for a model FAMILY (matched on the
resolved deployment string, e.g. `nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b` - not on the lane alias,
which by this point in the request is already gone) whose default chat template prepends a plain-text
reasoning preamble with no delimiter at all: nothing in `async_post_call_success_hook` can strip it
without risking a legitimate answer, so the fix is to ask the model not to write it in the first place.

Fail-safe by construction: an exception in any hook would break every request through the proxy, so
each body is wrapped, and a failure leaves the payload exactly as it arrived.

Removed 2026-09-13: a second half of this file used to strip reasoning-only fields
(`thinking_blocks`, `reasoning_content`) from history and flatten a foreign tool call into prose, so a
Gemini fallback could resume another model's work without choking on a missing `thought_signature`. It
went dead when its caller, `async_pre_call_deployment_hook`, stopped firing on the proxy path under
LiteLLM 1.79. It stayed dead through 1.99, where that same callback started firing again (measured
2026-09-12: 13 calls/minute, each naming the chosen deployment, dispatched from
`utils.py::wrapper_async`) — but by a path this half was never re-wired into. Rather than restore it, it
was deleted: the 400-class failure it existed to prevent («Function call is missing a thought_signature in
functionCall parts») has not recurred since 2026-08-19 — 232 occurrences in the gateway's journal before
that date, 0 in the 24+ days since — so nothing measured justified keeping code with no live caller. Full
removed source and the reasoning behind keeping or discarding it: `/usr/local/bin/retired/
strip-thinking-gemini-flatten.py` (+ `.why`) on this host.
"""
import asyncio
import io
import json
import os
import re
import time

import litellm                                             # noqa: F401  (needed to register the callback)
from litellm.integrations.custom_logger import CustomLogger

import sys
for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import gateway_store as gs                                     # noqa: E402  (the one door to the signature store: read, lock, atomic write)
try:
    import provider_map                                        # noqa: E402  (the registry: what a provider asks of a body, what a model family needs)
except Exception:                                              # noqa: BLE001 - no registry, no quirk applied: the request goes as it came
    provider_map = None

MIN_OUT = 16384


# The tiers an agent runs on: a truncated answer there stops the loop, so the output ceiling must be
# generous. The service aliases (`fast`, `bulk`, `cheap`, `transcribe`) are deliberately not in it. Lane names, not providers: two
# aliases named after a vendor and a model were here and served no lane any more (removed 2026-11-10).
AGENT_TIERS = ("code", "review", "plan", "reasoning", "smart", "deep-review")


def _body_rules(kwargs, model):
    """What the provider serving this deployment asks of a request body (registry `adapter.body`, `provider_map.body_rules`), or {}."""
    if provider_map is None:
        return {}
    return provider_map.body_rules({"model": str(model or ""), "api_base": str((kwargs or {}).get("api_base") or "")})


def _model_rules(model):
    """The registry's `model_quirks` rows for this deployment's model (`provider_map.model_rules`), or []."""
    return provider_map.model_rules(model) if provider_map is not None else []
MIN_OUT = 16384


def _schema_keys(node, depth=0):
    """Every property name in a schema, at any depth and in any variant.

    The question is not "is this name in the flat list" but "does it occur in the schema at all". The first
    destroyed a correct `path` in `file_editor`, because that one lives in an `anyOf` variant; the second
    leaves it in place and still allows cutting `security_rank`, which is nowhere.
    """
    if depth > 8:
        return set()
    keys = set()
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            keys |= set(props)
        for value in node.values():
            keys |= _schema_keys(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            keys |= _schema_keys(value, depth + 1)
    return keys


def _free_form(node, depth=0):
    """Whether the schema allows arbitrary fields - there is no such thing as an extra one there."""
    if depth > 8:
        return False
    if isinstance(node, dict):
        if node.get("additionalProperties") or node.get("patternProperties"):
            return True
        return any(_free_form(value, depth + 1) for value in node.values())
    if isinstance(node, list):
        return any(_free_form(value, depth + 1) for value in node)
    return False


# Tool-call markup that sometimes leaks into the text. When a call is made properly these tags never appear
# in `content`; when a model half-invents one they reach the chat, where they mean nothing. Seen in
# messages: `</function>`, `</tool_call>`.
MARKUP = (
    "<tool_call>", "</tool_call>", "<tool_calls>", "</tool_calls>",
    "<function_calls>", "</function_calls>", "<function>", "</function>",
    "<invoke>", "</invoke>", "<parameter>", "</parameter>",
)


# A tool call that arrived as TEXT. A model asked with `tools` answers with `tool_calls`; one that writes the call into `content` leaves the caller
# nothing to run (measured 2026-10-20: a room ended "finished, 0 commits" after a free model wrote its calls as plain text). The shape is the whole
# evidence, so no provider or model is named: the request offered tools, the answer carries no tool call, and its text is call markup or is one JSON
# call (or a list of them) naming a tool of the request. The answer is stamped on the request's spend-log row (`TEXT_CALL_STAMP`), and the failing
# mark and model-health count that row as an EMPTY answer of its route (`latency_plan.EMPTY_SQL`): the one rule that already steps a route off a lane
# for answers that do nothing. Only a non-streamed answer is read (the deployment hook below does not see a stream).
TEXT_CALL_STAMP = "fl_text_tool_call"
# Anchored: the text must START with the markup (after whitespace and an optional code fence). A prose answer that quotes `<tool_call>` is an answer.
TEXT_CALL_MARKUP = re.compile(r"(?:```[A-Za-z]*\s*)?(?:<tool_calls?>|<function_calls>|<function=|<invoke\b|\[TOOL_CALLS\]|<\|python_tag\|>)", re.I)
_FENCE = re.compile(r"^```[A-Za-z]*\s*(.*?)\s*```$", re.S)


def _tool_names(tools):
    names = set()
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        name = function.get("name") if isinstance(function, dict) else tool.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _called_name(item):
    if not isinstance(item, dict):
        return None
    function = item.get("function")
    for name in (item.get("name"), item.get("tool"), item.get("tool_name"), function if isinstance(function, str) else (function or {}).get("name")):
        if isinstance(name, str) and name:
            return name
    return None


def _deepseek_call_start(text):
    """The text STARTS with one of DeepSeek's own tool-call tokens (`<｜tool▁calls▁begin｜>`, or the mangled remnant `DEEPSEEK_MARKUP_RE` describes)."""
    found = DEEPSEEK_MARKUP_RE.match(text)
    return bool(found) and "tool" in found.group(0).lower()


def answered_call_as_text(request, message):
    """True when `request` offered tools, `message` (a response choice's message, object or dict) has no tool call, and its text is a tool call."""
    request = request if isinstance(request, dict) else {}
    tools = request.get("tools") or (request.get("optional_params") or {}).get("tools")
    if not tools or request.get("tool_choice") == "none":
        return False
    get = message.get if isinstance(message, dict) else (lambda key: getattr(message, key, None))
    content = get("content")
    if get("tool_calls") or not isinstance(content, str) or not content.strip():
        return False
    if TEXT_CALL_MARKUP.match(content.lstrip()) or _deepseek_call_start(content.lstrip()):
        return True
    body = content.strip()
    fenced = _FENCE.match(body)
    try:
        value = json.loads(fenced.group(1) if fenced else body)
    except ValueError:
        return False
    names = _tool_names(tools)
    items = value if isinstance(value, list) else [value]
    return bool(items) and all(_called_name(item) in names for item in items)


def _clean_markup(text):
    """The text without call markup. Empty is better than a string of tags."""
    if not text or not isinstance(text, str):
        return text
    out = text
    for tag in MARKUP:
        out = out.replace(tag, "")
    # `<function=name>` and `<invoke name="…">` are the variants with attributes.
    out = re.sub(r"</?function[^>]*>", "", out)
    out = re.sub(r"</?invoke[^>]*>", "", out)
    out = re.sub(r"</?parameter[^>]*>", "", out)
    return out


# DeepSeek's own tool-call token alphabet, built on U+FF5C (full-width bar `｜`, not ASCII `|`) and
# U+2581 (`▁`, SentencePiece's word-boundary glyph): `<｜tool▁calls▁begin｜>`, `<｜tool▁sep｜>`,
# `<｜tool▁calls▁end｜>`. Measured 2026-09-22: 39 occurrences across every room of the client, all in the `thought` field of an `ActionEvent`,
# all beside a call that still parsed - what surfaced was not a well-formed token but a mangled remnant,
# `<｜DSML｜ calls>`. A literal list would have missed that remnant exactly as it missed this one; the fix
# is a bounded pattern over the family's own shape - a `<...>` span no wider than a real token, carrying
# `｜` or `▁` somewhere inside - not a list of the one string actually seen.
DEEPSEEK_MARKUP_RE = re.compile(r"<[^<>\n]{0,40}[｜▁][^<>\n]{0,40}>")


def _clean_deepseek_markup(text):
    """The text without leftovers of DeepSeek's own markup. Empty is better than a string of tokens."""
    if not text or not isinstance(text, str):
        return text
    return DEEPSEEK_MARKUP_RE.sub("", text)


# A model that signs its thinking wants the signature of each tool call it made sent back with the next turn, or it answers 400
# "Function call is missing a thought_signature". LiteLLM sends the signature back when the history carries it (in the tool call's
# provider_specific_fields, or after `__thought__` in its id) and otherwise sends a documented placeholder - but only for the model names
# its own `_is_gemini_3_or_newer` knows (`"gemini-3" in model`). A history that came from another model, or from a client that rewrote the
# tool call ids, reaches a signing model under any other name (an alias like `-latest`, a robotics or other preview) with nothing to send, and
# the room dies on a non-retryable 400 (measured 2026-10-04, 7 days: 2 deployments, 37 errors).
# So the rule is not a name. The first 400 of that class from a deployment is the evidence: it is kept in SIGNATURE_FILE, and from then on
# every assistant tool call that carries no signature gets the placeholder in `provider_specific_fields`, which LiteLLM turns into the
# part's `thoughtSignature`. A real signature is never touched. A deployment that rejects even the placeholder is marked, and left alone.
SIGNATURE_FILE = gs.store_path("continuation-signatures")
SIGNATURE_ERROR_RE = re.compile(r"(?:missing|without|no)\b[^.\n]{0,24}thought[_ ]?signature", re.I)
SIGNATURE_SEPARATOR = "__thought__"                          # LiteLLM embeds the signature in the tool call id after this
PLACEHOLDER_SIGNATURE = "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="   # base64("skip_thought_signature_validator"), Google's documented one


def _deployment_key(model):
    """A deployment's name without its provider path: the last segment (`gemini/x` and `x` are one model)."""
    return str(model or "").rsplit("/", 1)[-1]


def _fresh_signature_store():
    return {"version": 1, "models": {}}


def _read_signature_store():
    data = gs.read_json(SIGNATURE_FILE)                       # no file: nothing learned yet
    if isinstance(data, dict) and isinstance(data.get("models"), dict):
        return data
    return _fresh_signature_store()


def _call_signature(call):
    """The signature a tool call (dict) already carries, wherever LiteLLM looks for it, else None."""
    for holder in (call, call.get("function") if isinstance(call.get("function"), dict) else None):
        fields = (holder or {}).get("provider_specific_fields")
        if isinstance(fields, dict) and fields.get("thought_signature"):
            return fields["thought_signature"]
    if SIGNATURE_SEPARATOR in str(call.get("id") or ""):
        return str(call["id"]).split(SIGNATURE_SEPARATOR, 1)[1]
    return None


def _sign_unsigned_calls(messages):
    """Copy of `messages` in which the first tool call of every assistant turn that carries no signature gets the placeholder
    (a parallel batch is signed once, on its first call). Returns (new messages, number of turns signed)."""
    out, signed = [], 0
    for message in messages:
        calls = message.get("tool_calls") if isinstance(message, dict) and message.get("role") == "assistant" else None
        if isinstance(calls, list) and calls and isinstance(calls[0], dict) and not _call_signature(calls[0]):
            first = dict(calls[0])
            first["provider_specific_fields"] = dict(first.get("provider_specific_fields") or {},
                                                     thought_signature=PLACEHOLDER_SIGNATURE)
            message = dict(message, tool_calls=[first] + list(calls[1:]))
            signed += 1
        out.append(message)
    return out, signed

# The output ceiling and the reasoning effort are corrected on the fly, not in the config, because a client's
# value overrides any default - measured, not assumed (2026-09-12, 1.99.0): `cheap` carries `max_tokens: 4096`
# in `litellm_params`, and a request with `max_tokens: 8` came back with `finish_reason=length` and
# `completion_tokens=5`. In the router that is one line - `input_kwargs = {**litellm_params, ..., **kwargs}`
# (`router.py::_acompletion`) - and the defaults are poured in through `kwargs.setdefault`. So `litellm_params`
# sets the ceiling only while the client is silent; a floor that must override what the client said cannot be
# written declaratively - which is why these lines stay code. The source was fixed separately - the room client sends
# `reasoning_effort: low` and `max_output_tokens: 16384` - so they work as a safety net that also says aloud
# when it fired.
class StripThinking(CustomLogger):
    """Brings the history into the shape the chosen route agrees to accept."""

    # `async_pre_call_deployment_hook` IS called on 1.99.0 - measured 2026-09-12 with a temporary probe that only
    # printed: 13 calls a minute, each naming the deployment itself (`gemini/gemini-3.1-flash-lite`,
    # `nvidia_nim/nvidia/nemotron-3-super-120b-a12b`, `call_type=CallTypes.acompletion`). On 1.79 it never fired
    # once; in 1.99 `utils.py::wrapper_async` calls it for every async call after the deployment is chosen.
    # Until 2026-09-27 it was not used here, deliberately: the output-ceiling rule is written in terms of the
    # aliases (`AGENT_TIERS`), and the alias no longer reaches a deployment hook - it sees
    # `gemini/gemini-3.1-flash-lite`. What the hook once existed for - flattening another model's tool calls for
    # Gemini - was removed 2026-09-13: 24+ days without a "Function call is missing a thought_signature" did not
    # justify code with no live call. The full text and the reason are in
    # /usr/local/bin/retired/strip-thinking-gemini-flatten.py(.why) and the task file about that removal.
    #
    # nemotron plain-text reasoning preamble >>
    # Now there is a second reason, and for it the deployment hook is the right place: the question about the
    # model family ("is this nemotron") can only be asked after the deployment is chosen, because before that all
    # that is visible is the lane alias (`bulk`, `fast`, ...), not which model stands behind it. Measured
    # 2026-09-27: `nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`, the head of `bulk` (a throughput lane, not a
    # reasoning one), answered "Reply with exactly: OK" with "The user wants me to reply with exactly..." - a prose
    # preamble with no tag at all (`<think>`, `reasoning_content`), so neither `MARKUP` nor `DEEPSEEK_MARKUP_RE`
    # sees it: cutting without a delimiter means cutting at random inside someone else's text, which risks cutting
    # a legitimate answer. It is better not to let the model start reasoning aloud:
    # `chat_template_kwargs: {"thinking": false}` is the vLLM/NIM family's own switch for hybrid reasoning models
    # (the same one Qwen3 drives with `enable_thinking`), and it reaches NIM without `nvidia_nim` knowing about
    # it: `litellm.utils.get_optional_params` (1.79+) merges `extra_body` into `optional_params` centrally, before
    # any provider's `map_openai_params` (checked by injecting into the litellm installed on the gateway itself,
    # 104, 2026-09-27: `NvidiaNimConfig.get_supported_openai_params` has no thinking field of its own for nemotron
    # and does not define `map_extra_body_params` at all, so `extra_body` passes it by unchanged), and the
    # `nvidia_nim` chat path is itself the OpenAI SDK, which mixes `extra_body` into the request body without a
    # schema check.
    # Which families do it is registry data (`model_quirks`: `{"pattern", "strip": "preamble"}`), not a family name here.
    @staticmethod
    def _needs_thinking_off(model):
        return any(rule.get("strip") == "preamble" for rule in _model_rules(model))

    # Mistral routes a request to the cache replica by
    # `prompt_cache_key`; without it a stable prefix hit 0-20% (10 000-token A/B on `fast-fb4`, 2026-10-03),
    # with the room id as the key 99%. LiteLLM drops the key as a top-level param for Mistral
    # (`get_supported_openai_params`), so it travels in `extra_body`, which the http handler merges. Which providers want it is their registry
    # entry's `adapter.body.prompt_cache_key: room`.
    CACHE_KEY_OK = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")

    @staticmethod
    def _room_key(kwargs):
        """The room id a request carries (spend-log claim first, then the session id), else ""."""
        for holder in (kwargs.get("metadata"), kwargs.get("litellm_metadata"),
                       (kwargs.get("litellm_params") or {}).get("metadata")):
            said = holder.get("spend_logs_metadata") if isinstance(holder, dict) else None
            if isinstance(said, dict) and said.get("room"):
                return str(said["room"])
        if kwargs.get("litellm_session_id"):
            return str(kwargs["litellm_session_id"])
        for holder in (kwargs.get("metadata"), kwargs.get("litellm_metadata")):
            if isinstance(holder, dict) and holder.get("session_id"):
                return str(holder["session_id"])
        return ""

    def _with_cache_key(self, kwargs, model):
        """Add `prompt_cache_key` (the room id) to a deployment whose provider asks for it (`adapter.body.prompt_cache_key: room`); never
        overrides a caller's own."""
        if _body_rules(kwargs, model).get("prompt_cache_key") != "room":
            return kwargs
        extra = dict(kwargs.get("extra_body") or {})
        if extra.get("prompt_cache_key"):
            return kwargs
        key = self._room_key(kwargs)
        if not self.CACHE_KEY_OK.match(key):
            return kwargs
        extra["prompt_cache_key"] = key
        kwargs["extra_body"] = extra
        print("strip_thinking: %s - prompt_cache_key set (room)" % model)
        return kwargs

    # A room died after 29 calls on Mistral 400 "Assistant message must have either content or tool_calls, but not none."
    # A model's empty turn (no text, no tool call) is stored in the room's history and sent back on every
    # later request; the other providers accept it, Mistral does not. Measured on one gateway against
    # api.mistral.ai, 2026-10-03: content "" -> 400, content null -> 400, content "" with tool_calls [] -> 400,
    # content " " -> 200, content "." -> 200, dropping the message -> 200. Which providers refuse it is their registry entry's
    # `adapter.body.empty_assistant_turn: fix`.
    EMPTY_TURN_TEXT = " "

    @staticmethod
    def _is_empty_content(content):
        if content is None:
            return True
        if isinstance(content, str):
            return content == ""
        if isinstance(content, list):
            return len(content) == 0
        return False

    def _repair_empty_turns(self, kwargs, model):
        """Give an assistant message with neither text nor tool calls a single space, and drop an empty
        `tool_calls` list. Only for a provider whose registry entry asks (`adapter.body.empty_assistant_turn: fix`); returns the same kwargs."""
        if _body_rules(kwargs, model).get("empty_assistant_turn") != "fix":
            return kwargs
        messages = (kwargs or {}).get("messages")
        if not isinstance(messages, list):
            return kwargs
        fixed = 0
        out = []
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "assistant":
                calls = message.get("tool_calls")
                empty_calls = isinstance(calls, list) and len(calls) == 0
                if (calls is None or empty_calls) and self._is_empty_content(message.get("content")):
                    message = dict(message)
                    message["content"] = self.EMPTY_TURN_TEXT
                    message.pop("tool_calls", None)
                    fixed += 1
                elif empty_calls:
                    message = dict(message)
                    message.pop("tool_calls", None)
                    fixed += 1
            out.append(message)
        if fixed:
            kwargs["messages"] = out
            print("strip_thinking: %s - %d empty assistant turn(s) repaired before the provider saw them"
                  % (model, fixed))
        return kwargs

    def _signature_row(self, model):
        """What the store says about this deployment, or None. The file is re-read when it changes, not per request."""
        try:
            stamp = (SIGNATURE_FILE, os.stat(SIGNATURE_FILE).st_mtime)
        except OSError:
            stamp = (SIGNATURE_FILE, None)
        if stamp != getattr(self, "_signature_stamp", None) or not hasattr(self, "_signature_store"):
            self._signature_stamp, self._signature_store = stamp, _read_signature_store()
        return self._signature_store["models"].get(_deployment_key(model))

    def _continue_signatures(self, kwargs, model):
        """Give an unsigned tool call in the history the placeholder signature, for a deployment that has answered 400 for the want
        of one. Returns the same kwargs."""
        row = self._signature_row(model)
        messages = (kwargs or {}).get("messages")
        if not row or row.get("placeholder_rejected") or not isinstance(messages, list):
            return kwargs
        messages, signed = _sign_unsigned_calls(messages)
        if signed:
            kwargs["messages"] = messages
            print("strip_thinking: %s - %d tool call(s) of the history signed with the placeholder" % (model, signed))
        return kwargs

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        """The evidence: a deployment's 400 that names a missing thought signature. Kept per deployment in SIGNATURE_FILE; one that
        answers it again with the placeholder already in the history is marked `placeholder_rejected` (the placeholder is not enough
        for it: it does not belong on the multi-turn tool lanes).

        The read-modify-write waits for a file lock, so it runs in a worker thread, never on the request event loop."""
        await asyncio.to_thread(self._learn_signature_error, kwargs)

    def _learn_signature_error(self, kwargs):
        try:
            text = "%s %s" % (kwargs.get("exception"), kwargs.get("traceback_exception") or "")
            if not SIGNATURE_ERROR_RE.search(text):
                return
            key = _deployment_key(kwargs.get("model"))
            if not key:
                return
            sent = json.dumps(kwargs.get("messages") or [], default=str)
            seen = {}

            def learn(store):
                if not isinstance(store, dict) or not isinstance(store.get("models"), dict):
                    store = _fresh_signature_store()
                row = store["models"].setdefault(key, {"first_seen": round(time.time(), 1), "count": 0})
                row["count"] = int(row.get("count") or 0) + 1
                row["last_seen"] = round(time.time(), 1)
                row["error"] = text.strip()[:200]
                if PLACEHOLDER_SIGNATURE in sent:
                    row["placeholder_rejected"] = True
                seen["store"], seen["row"] = store, row
                return store
            try:                                           # locked read-modify-write; what the host refuses is learned again by the next 400
                gs.update_json(SIGNATURE_FILE, learn, _fresh_signature_store, wait=3.0)
            except OSError:
                seen.setdefault("row", {"count": 1})
            row = seen["row"]
            if "store" in seen:
                self._signature_store, self._signature_stamp = seen["store"], None
            print("strip_thinking: %s - 400 for a missing thought signature (%d so far)%s"
                  % (key, row["count"], ", the placeholder was refused too" if row.get("placeholder_rejected") else ""))
        except Exception:                                    # noqa: BLE001 - the request is already over; the hook may only fail quietly
            return

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """The deployment hook: `kwargs["model"]` here is already the chosen deployment
        (`nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`), not the lane alias - exactly what is needed to
        ask about the model family and not about the lane."""
        try:
            model = (kwargs or {}).get("model")
            kwargs = self._with_cache_key(kwargs, model)
            kwargs = self._repair_empty_turns(kwargs, model)
            kwargs = self._continue_signatures(kwargs, model)
            if not self._needs_thinking_off(model):
                return kwargs
            extra = dict((kwargs or {}).get("extra_body") or {})
            template = dict(extra.get("chat_template_kwargs") or {})
            if template.get("thinking") is not False:
                template["thinking"] = False
                extra["chat_template_kwargs"] = template
                kwargs["extra_body"] = extra
                print("strip_thinking: %s - chat_template_kwargs.thinking -> false (reasoning preamble family)"
                      % model)
        except Exception:                                    # noqa: BLE001 - the request matters more than the hook
            return kwargs
        return kwargs
    # << nemotron plain-text reasoning preamble

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        """The proxy-level hook: the one that is called on /chat/completions.

        On 1.99.0 `async_pre_call_deployment_hook` is called too (measured 2026-09-12), but the request has to
        be edited here: there the deployment is already chosen, the rule is written in terms of aliases, and
        the `enable_pre_call_checks` checks look at `max_tokens` before the choice.

        The ceiling is raised only for the tiers an agent runs on: a truncated answer there stops the loop.
        Short service calls (`fast`, `bulk`, `cheap`) keep a small ceiling - that is the point of them.
        """
        try:
            alias = str((data or {}).get("model") or "")
            if not any(alias.startswith(t) for t in AGENT_TIERS):
                return data
            asked = data.get("max_tokens")
            try:
                asked = int(asked) if asked else 0
            except (TypeError, ValueError):
                asked = 0
            if asked and asked < MIN_OUT:
                data["max_tokens"] = MIN_OUT
                print("strip_thinking: %s - output ceiling %d -> %d, the answer would be truncated otherwise"
                      % (alias, asked, MIN_OUT))
            if data.get("reasoning_effort") == "high":
                data["reasoning_effort"] = "low"
                print("strip_thinking: %s - reasoning high -> low" % alias)
        except Exception:                                    # noqa: BLE001 - the request matters more than the hook
            return data
        return data

    async def async_post_call_success_deployment_hook(self, request_data, response, call_type):
        """Runs on each deployment's answer, before the spend log is written: an answer that is a tool call written as text is stamped on the request's
        row (`TEXT_CALL_STAMP`), which `latency_plan.EMPTY_SQL` counts as an empty answer. Never changes the answer."""
        try:
            request = request_data if isinstance(request_data, dict) else {}
            texted = any(answered_call_as_text(request, getattr(choice, "message", None))
                         for choice in (getattr(response, "choices", None) or []))
            for name in ("litellm_metadata", "metadata"):
                meta = request.get(name)
                if isinstance(meta, dict):
                    tag = meta.get("spend_logs_metadata")
                    if not isinstance(tag, dict):
                        tag = meta["spend_logs_metadata"] = {}
                    if texted:
                        tag[TEXT_CALL_STAMP] = True
                        print("strip_thinking: %s - the answer is a tool call written as text, counted as an empty answer" % request.get("model"))
                    else:
                        tag.pop(TEXT_CALL_STAMP, None)
                    break
        except Exception:                                    # noqa: BLE001 - the answer matters more
            pass
        return None

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        # First remove the call markup from the text: otherwise `</function>` reaches the chat.
        try:
            for choice in (getattr(response, "choices", None) or []):
                message = getattr(choice, "message", None)
                if message is None:
                    continue
                content = getattr(message, "content", None)
                if isinstance(content, str) and any(tag in content for tag in MARKUP):
                    cleaned = _clean_markup(content).strip()
                    message.content = cleaned
                    print("strip_thinking: call markup removed from the text (%d characters)"
                          % (len(content) - len(cleaned)))
                # DeepSeek's own token family (`｜`/`▁`) leaks the same way - see DEEPSEEK_MARKUP_RE
                # above. Stripped only beside a call that already parsed (`message.tool_calls`): with no
                # parsed action, the whole call may have arrived as text with nothing to show for it,
                # which is a different bug with the opposite fix - logged here, never deleted.
                content = getattr(message, "content", None)
                if isinstance(content, str) and DEEPSEEK_MARKUP_RE.search(content):
                    if getattr(message, "tool_calls", None):
                        cleaned = _clean_deepseek_markup(content).strip()
                        if cleaned != content:
                            message.content = cleaned
                            print("strip_thinking: DeepSeek call markup removed from the text "
                                  "(%d characters)" % (len(content) - len(cleaned)))
                    else:
                        print("strip_thinking: DeepSeek call markup with no recognised call - "
                              "left alone (the whole call may have arrived as text): %r" % content[:200])
        except Exception:                                    # noqa: BLE001 - the answer matters more
            pass
        """Cut from the tool calls the fields that are not in their schema.

        A model now and then adds something of its own to a call - overnight, four times it was `type: ARRAY` in
        `terminal` and `task_tracker`, and pydantic rejected the whole action: `extra_forbidden`. The command
        itself was right. The schemas arrive with the request, so the surplus is visible here and costs nothing.
        """
        try:
            allowed = {}
            for tool in (data.get("tools") or []):
                function = (tool or {}).get("function") or {}
                name = function.get("name")
                params = function.get("parameters") or {}
                # Where the schema allows arbitrary fields, they are the content of the call.
                if _free_form(params):
                    continue
                props = _schema_keys(params)
                if name and props:
                    allowed[name] = props
            if not allowed:
                return response
            for choice in (getattr(response, "choices", None) or []):
                message = getattr(choice, "message", None)
                for call in (getattr(message, "tool_calls", None) or []):
                    function = getattr(call, "function", None)
                    name = getattr(function, "name", None)
                    keys = allowed.get(name)
                    raw = getattr(function, "arguments", None)
                    if not keys or not raw:
                        continue
                    try:
                        args = json.loads(raw)
                    except Exception:                            # noqa: BLE001
                        continue
                    if not isinstance(args, dict):
                        continue
                    extra = [k for k in args if k not in keys]
                    if not extra:
                        continue
                    for key in extra:
                        args.pop(key, None)
                    function.arguments = json.dumps(args, ensure_ascii=False)
                    print("strip_thinking: %s - fields outside the schema removed: %s"
                          % (name, ", ".join(extra)))
        except Exception:                                        # noqa: BLE001 - the answer matters more than the cleanup
            return response
        return response


handler = StripThinking()
try:
    import hookstate
    hookstate.loaded("strip_thinking")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
