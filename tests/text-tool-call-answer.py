# -*- coding: utf-8 -*-
"""A tool call written as text is a failed answer of its route: the empty-answer count that already marks a route failing on a lane sees it.

Measured 2026-10-20 on one gateway: a room ended "finished, 0 commits" after a free model answered a tool turn with the call as plain text in
`content` (no `tool_calls`), so the caller had nothing to run and the route kept its lane. The rule that counts answers that do nothing is the
spend log's `empty` kind: `latency_plan.EMPTY_SQL` (the failing mark's evidence, kind `empty` in `build_stats`) and model-health's `empty` (`BLAMED`).
They counted only 3 tokens or fewer to a long question, which a text call is not. `strip_thinking` now stamps such an answer
`spend_logs_metadata.fl_text_tool_call` from the response's shape alone (no provider or model is named) and both count the stamp as `empty`.
Plain assertions: `python3 tests/text-tool-call-answer.py`.

  1. the shape: tools offered, no `tool_calls`, and the text is call markup or JSON naming a tool of the request, in a fence or not, one call or a list
  2. what is not one: a real tool call, prose that mentions JSON, JSON that names no tool of the request, no tools offered, `tool_choice: none`, an empty text
  3. the deployment hook stamps the request's spend-log metadata (and clears an old stamp); it never changes the answer or breaks a request
  4. the counts read the stamp: `EMPTY_SQL` (failing mark) and model-health's query and its `empty` kind, with no second rule
  5. the failing mark takes it as it takes any empty answer: a head whose answers are mostly text calls is marked failing on its lane
"""
import asyncio
import atexit
import importlib
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))

try:
    import litellm  # noqa: F401 - present on the gateway host
except ImportError:
    fake = types.ModuleType("litellm")
    fake_integrations = types.ModuleType("litellm.integrations")
    fake_logger = types.ModuleType("litellm.integrations.custom_logger")
    fake_logger.CustomLogger = type("CustomLogger", (), {})
    fake.integrations = fake_integrations
    sys.modules.update({"litellm": fake, "litellm.integrations": fake_integrations, "litellm.integrations.custom_logger": fake_logger})

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load(name, path):
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


st = load("strip_thinking_text_call", os.path.join(HERE, "..", "litellm", "strip_thinking.py"))

TOOLS = [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}},
         {"type": "function", "function": {"name": "file_editor", "parameters": {"type": "object"}}}]
REQUEST = {"model": "vendor/some-model", "tools": TOOLS, "metadata": {}}


def message(content, calls=None):
    return types.SimpleNamespace(content=content, tool_calls=calls)


def texted(content, calls=None, request=None):
    return st.answered_call_as_text(REQUEST if request is None else request, message(content, calls))


# ---- 1. the shape -------------------------------------------------------------------------------------------------------------------------------------
print("1. a call written as text")
check("`<tool_call>` markup with JSON inside", texted('<tool_call>{"name": "terminal", "arguments": {"command": "ls"}}</tool_call>'))
check("`<function=name>` markup", texted("<function=terminal><parameter=command>ls</parameter></function>"))
check("`<function_calls><invoke name=...>` markup", texted('<function_calls><invoke name="terminal"></invoke></function_calls>'))
check("one JSON call naming a tool of the request", texted('{"name": "terminal", "arguments": {"command": "ls"}}'))
check("the same in a code fence", texted('```json\n{"name": "file_editor", "parameters": {"path": "a"}}\n```'))
check("the OpenAI shape written out as text", texted('{"type": "function", "function": {"name": "terminal", "arguments": "{}"}}'))
check("a list of calls", texted('[{"name": "terminal", "arguments": {}}, {"name": "file_editor", "arguments": {}}]'))
check("the answer is a dict, not an object", st.answered_call_as_text(REQUEST, {"content": '{"name": "terminal", "arguments": {}}', "tool_calls": None}))
check("DeepSeek's token family at the start of the text", texted("<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>terminal"))
check("Mistral's `[TOOL_CALLS]` at the start", texted('[TOOL_CALLS] [{"name": "terminal", "arguments": {}}]'))
check("Llama's `<|python_tag|>` at the start", texted('<|python_tag|>{"name": "terminal", "parameters": {}}'))
check("markup after leading whitespace and inside an opening code fence", texted('\n  ```xml\n<tool_call>{"name": "terminal"}</tool_call>\n```'))
check("prose that quotes `<tool_call>` is an answer (a reviewer reading the gateway's own code)",
      not texted("The gateway strips `<tool_call>` and `</tool_call>` tags from the text; see MARKUP in strip_thinking.py.")
      and not texted("Use <function=terminal> to call it, or write [TOOL_CALLS] before a list, or <|python_tag|> for Llama.")
      and not texted('Here is the format:\n<tool_call>{"name": "terminal"}</tool_call>'))
check("a DeepSeek-looking span in the middle of prose is an answer", not texted("It prints <｜tool▁calls▁begin｜> in the thought field."))

# ---- 2. what is not one -----------------------------------------------------------------------------------------------------------------------------
print("2. what is not")
check("a real tool call beside call-shaped text is an answer", not texted('{"name": "terminal", "arguments": {}}', calls=[object()]))
check("prose that mentions a call is an answer", not texted('I will run {"name": "terminal"} next, after reading the file.'))
check("JSON that names no tool of the request is an answer", not texted('{"name": "rm_rf", "arguments": {}}'))
check("a list with one stranger is an answer", not texted('[{"name": "terminal"}, {"name": "stranger"}]'))
check("no tools offered: the text is the answer", not texted('{"name": "terminal", "arguments": {}}', request={"model": "m", "metadata": {}}))
check("`tool_choice: none`: the text is the answer", not texted('{"name": "terminal", "arguments": {}}', request=dict(REQUEST, tool_choice="none")))
check("an empty or missing text is no call (the empty-answer rule has it)", not texted("") and not texted("   ") and not texted(None))
check("plain JSON data is an answer", not texted('{"result": 3}') and not texted("[1, 2, 3]"))

# ---- 3. the hook --------------------------------------------------------------------------------------------------------------------------------------
print("3. the deployment hook")
handler = st.StripThinking()


def run_hook(request, content, calls=None):
    answer = types.SimpleNamespace(choices=[types.SimpleNamespace(message=message(content, calls))])
    out = asyncio.run(handler.async_post_call_success_deployment_hook(request, answer, "acompletion"))
    return out, answer


request = {"model": "vendor/some-model", "tools": TOOLS, "metadata": {"spend_logs_metadata": {"room": "r1"}}}
out, answer = run_hook(request, '<tool_call>{"name": "terminal", "arguments": {}}</tool_call>')
check("the request's spend-log metadata carries the stamp, beside what was already there",
      request["metadata"]["spend_logs_metadata"] == {"room": "r1", st.TEXT_CALL_STAMP: True}, request["metadata"])
check("the answer itself is untouched (the hook returns nothing)", out is None and answer.choices[0].message.content.startswith("<tool_call>"))
out, answer = run_hook(request, "Done: the file is written.")
check("a proper answer clears a stamp an earlier attempt left", st.TEXT_CALL_STAMP not in request["metadata"]["spend_logs_metadata"], request["metadata"])
lit = {"model": "m", "tools": TOOLS, "litellm_metadata": {}, "metadata": {}}
run_hook(lit, '{"name": "terminal", "arguments": {}}')
check("`litellm_metadata` is stamped when the request has it, like chain_deadline's stamps", lit["litellm_metadata"]["spend_logs_metadata"] == {st.TEXT_CALL_STAMP: True}, lit)
try:
    broken = asyncio.run(handler.async_post_call_success_deployment_hook(None, object(), None))
    broke = False
except Exception as error:                                                      # noqa: BLE001
    broke = repr(error)
check("a request or response of a shape it does not know breaks nothing", broken is None and not broke, broke)

# ---- 4. the counts ------------------------------------------------------------------------------------------------------------------------------------
print("4. the counts read the stamp")
lp = importlib.import_module("latency_plan")
check("the failing mark's `EMPTY_SQL` counts a stamped row whatever its size, and still only for a text model that did not hang up",
      "fl_text_tool_call" in lp.EMPTY_SQL and lp.TEXT_CALL_SQL in lp.EMPTY_SQL and "ClientDisconnected" in lp.EMPTY_SQL and "whisper" in lp.EMPTY_SQL,
      lp.EMPTY_SQL)
NOW0 = 1_800_000_000.0
texted_call = {"start_us": int(NOW0 * 1000000), "end_us": int((NOW0 + 5) * 1000000), "model": "openai/vendor/m", "model_id": "id", "model_group": "code", "status": "success",
               "prompt_tokens": 100, "completion_tokens": 120, "error_information": None, "spend_logs_metadata": {"fl_text_tool_call": True}}
plain_call = dict(texted_call, spend_logs_metadata=None, start_us=texted_call["start_us"] + 1000000, end_us=texted_call["end_us"] + 1000000)
recent_rows, medians, _lanes = lp.stats_rows([texted_call, plain_call], NOW0 + 60)
check("every count that decides on an empty answer holds that one definition: the stamped row is `empty` (no seconds) and no sample of the day, the plain one an answer",
      [(entry[2], entry[4]) for entry in sorted(recent_rows, key=lambda entry: entry[1])] == [(None, "empty"), (5.0, "ok")] and medians["openai/vendor/m"][0] == 1, recent_rows)
WORK = tempfile.mkdtemp(prefix="text-tool-call-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(HERE, "..", "lib")
mh = load("model_health_text_call", os.path.join(HERE, "..", "litellm", "model-health"))
mh._CALLS.update(at=None, since=None, rows=None, error="")
counted, _error = mh.rows_from_log(60, now=NOW0 + 60, read=lambda columns, since: [texted_call, plain_call])
check("model-health's counts of the log count the stamped rows", sum(group["texted"] for group in counted) == 1 and sum(group["count"] for group in counted) == 2, counted)


def log_row(count, tiny, texted_):
    return {"base": "https://x/v1", "provider": "openai", "model": "openai/vendor/m", "group": "lane", "status": "success", "class": "", "code": "",
            "count": count, "min_prompt": 3000, "mean_completion": 50.0, "tiny": tiny, "chat": count, "size_fault": False, "nothing": 0, "held": 0,
            "texted": texted_}


mh.rows_from_log = lambda minutes: ([log_row(10, 1, 4)], "")
routes, _client, _err = mh.gather(60)
route = next(iter(routes.values())) if routes else {}
check("model-health counts 1 short answer and 4 text calls as 5 `empty` answers of the route (`BLAMED`), and the other 5 as answers",
      (route.get("kinds") or {}).get("empty") == 5 and route.get("ok") == 5 and route.get("tiny") == 1, routes)
mh.rows_from_log = lambda minutes: ([log_row(10, 1, 0)], "")
route = next(iter(mh.gather(60)[0].values()))
check("...and without the stamp the same log row is one `empty` answer, as before", route["kinds"].get("empty") == 1 and route["ok"] == 9, route)

# ---- 5. the failing mark ---------------------------------------------------------------------------------------------------------------------------
print("5. the failing mark")
HEAD, LINK, NOW = "openai/vendor/texting-head", "nvidia_nim/vendor/answering-link", 1_800_000_000.0
cfg = {"model_list": [{"model_name": "code", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {}},
                      {"model_name": "code-fb1", "litellm_params": {"model": LINK, "timeout": 120}, "model_info": {}}]}
# From the stamp, not from a row somebody already labelled `empty`: each call below goes through the real deployment hook, the metadata it leaves is
# serialised as the spend log's `metadata` column is (JSON), and the row's kind is read from that JSON the way RECENT_SQL's CASE reads it. What cannot be
# proven offline: that Postgres evaluates `TEXT_CALL_SQL` on that JSON (no database here; `->>` on a JSON `true` gives the text 'true', which is what the
# predicate compares with) and that LiteLLM 1.99 serialises the very dict the hook stamped (a read of the installed source, and a check after the deploy).
import json                                                                     # noqa: E402


def logged_row(model, texted_, tokens=120, at=0.0):
    """One spend row as the proxy would write it: the hook ran on the answer, the request's metadata went to the `metadata` column as JSON."""
    request = {"model": model, "tools": TOOLS, "metadata": {"spend_logs_metadata": {"room": "r"}}}
    content = '<tool_call>{"name": "terminal", "arguments": {}}</tool_call>' if texted_ else "Done."
    asyncio.run(handler.async_post_call_success_deployment_hook(
        request, types.SimpleNamespace(choices=[types.SimpleNamespace(message=message(content))]), "acompletion"))
    return {"model": model, "at": at, "completion_tokens": tokens, "prompt_tokens": 3000, "status": "success",
            "metadata": json.loads(json.dumps(request["metadata"]))}


def kind_of(logged):
    """RECENT_SQL's `case when status = 'success' and <empty> then 'empty' ...` for a text model that did not hang up, read from the JSON."""
    stamped = str(((logged["metadata"].get("spend_logs_metadata") or {}).get("fl_text_tool_call"))).lower() == "true"
    short = logged["completion_tokens"] <= 3 and logged["prompt_tokens"] >= 2000
    return "empty" if (short or stamped) else "ok"


logged = [logged_row(HEAD, i % 3 != 0, at=NOW - 60 * i) for i in range(30)] + [logged_row(LINK, False, at=NOW - 60 * i) for i in range(20)]
check("a row whose answer was a text call (120 tokens, so not a short answer) ends as kind `empty`, and a proper answer as `ok`",
      [kind_of(r) for r in logged[:3]] == ["ok", "empty", "empty"] and kind_of(logged[30]) == "ok", [kind_of(r) for r in logged[:3]])
rows = [[r["model"], r["at"], None if kind_of(r) == "empty" else 20.0, "code", kind_of(r)] for r in logged]
answering = importlib.import_module("modelplan.answering")
lp.adapt_cfg(cfg, lp.build_stats(rows, {}), NOW, fail_rules=answering.head_failing_rules(None))
check("a head whose answers are mostly text calls (kind `empty`) is marked failing on its lane, and the link that answers is not",
      lp.failing(cfg) == {("code", HEAD): True}, lp.failing(cfg))

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
