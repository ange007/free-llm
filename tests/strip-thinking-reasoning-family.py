# -*- coding: utf-8 -*-
"""`async_pre_call_deployment_hook` (`litellm/strip_thinking.py`): turns a reasoning model family's chat
template into "no preamble" before the request goes out, rather than trying to strip a plain-text
reasoning lead-in from the answer afterwards.

Ported from the orchestrator's `tests/test_strip_thinking_reasoning_family.py`:
`nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`, head of `bulk` (a throughput lane, not a thinking one),
answered "Reply with exactly: OK" with "The user wants me to reply with exactly..." - a prose preamble
with no `<think>` tag and no marker `MARKUP`/`DEEPSEEK_MARKUP_RE` recognise, so nothing in
`async_post_call_success_hook` ever touched it. The fix asks the model not to think out loud in the
first place: `extra_body: {chat_template_kwargs: {thinking: false}}`, the vLLM/NIM family's own switch.

Follows this repository's own test style (`tests/guard-state-machine.py`): plain assertions, no
pytest, `python3 tests/strip-thinking-reasoning-family.py` runs it directly. `strip_thinking.py` is a
LiteLLM proxy callback file (`import litellm` at module scope, to subclass `CustomLogger`) - a bare stub
of the two symbols it actually needs is enough to import it anywhere, including a fresh clone with no
`litellm` package installed.
"""
import asyncio
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
STRIP_THINKING_PATH = os.path.join(HERE, "..", "litellm", "strip_thinking.py")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))   # the checkout's, never a host's

try:
    import litellm  # noqa: F401 - present on the gateway host, where the real package is installed
except ImportError:
    _fake_litellm = types.ModuleType("litellm")
    _fake_integrations = types.ModuleType("litellm.integrations")
    _fake_custom_logger = types.ModuleType("litellm.integrations.custom_logger")

    class _FakeCustomLogger:
        pass

    _fake_custom_logger.CustomLogger = _FakeCustomLogger
    _fake_litellm.integrations = _fake_integrations
    sys.modules["litellm"] = _fake_litellm
    sys.modules["litellm.integrations"] = _fake_integrations
    sys.modules["litellm.integrations.custom_logger"] = _fake_custom_logger


def load_strip_thinking():
    name = "strip_thinking_test"
    loader = importlib.machinery.SourceFileLoader(name, STRIP_THINKING_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


module = load_strip_thinking()
handler = module.StripThinking()

kwargs = {"model": "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
          "messages": [{"role": "user", "content": "hi"}]}
out = asyncio.run(handler.async_pre_call_deployment_hook(kwargs, "acompletion"))
check("a reasoning-family deployment gets chat_template_kwargs.thinking = False",
      out.get("extra_body", {}).get("chat_template_kwargs", {}).get("thinking") is False, str(out))

kwargs = {"model": "mistral/codestral-latest", "messages": []}
out = asyncio.run(handler.async_pre_call_deployment_hook(kwargs, "acompletion"))
check("a non-reasoning family is left alone", "extra_body" not in out, str(out))

kwargs = {"model": "nvidia_nim/nvidia/nemotron-3-super-120b-a12b",
          "extra_body": {"some_other_param": 42}}
out = asyncio.run(handler.async_pre_call_deployment_hook(kwargs, "acompletion"))
check("an existing extra_body is merged, not overwritten",
      out["extra_body"].get("some_other_param") == 42
      and out["extra_body"].get("chat_template_kwargs", {}).get("thinking") is False, str(out))

kwargs = {"model": "NVIDIA_NIM/NVIDIA/NEMOTRON-3-ULTRA-550B-A55B"}
out = asyncio.run(handler.async_pre_call_deployment_hook(kwargs, "acompletion"))
check("the match is case-insensitive and matches anywhere in the deployment string",
      out.get("extra_body", {}).get("chat_template_kwargs", {}).get("thinking") is False, str(out))

out = asyncio.run(handler.async_pre_call_deployment_hook({}, "acompletion"))
check("a missing model key does not raise (fail-safe by construction)", out == {}, str(out))

data = {"model": "code", "max_tokens": 8, "reasoning_effort": "high"}
out = asyncio.run(handler.async_pre_call_hook(None, None, data, "acompletion"))
check("the existing max_tokens/reasoning_effort floor is unaffected by the new hook",
      out["max_tokens"] == module.MIN_OUT and out["reasoning_effort"] == "low", str(out))

# ---- the body quirks are registry settings (`adapter.body`), the family quirk registry data (`model_quirks`): no provider or family name in the hook
import copy                                                                    # noqa: E402
import json                                                                    # noqa: E402
import tempfile                                                                # noqa: E402

import provider_map                                                            # noqa: E402  (the module the hook reads: strip_thinking put it on the path)

ROOM = {"metadata": {"spend_logs_metadata": {"room": "a1b2c3d4"}}}
EMPTY = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": ""}, {"role": "user", "content": "go on"}]


def deployment(route):
    return dict(copy.deepcopy(ROOM), model=route, messages=copy.deepcopy(EMPTY))


out = asyncio.run(handler.async_pre_call_deployment_hook(deployment("mistral/codestral-latest"), "acompletion"))
check("a deployment of a provider whose adapter asks for it carries the room as prompt_cache_key (recorded case: 0-20% cache hits without it)",
      (out.get("extra_body") or {}).get("prompt_cache_key") == "a1b2c3d4", str(out))
check("...and its empty assistant turn is a single space before the provider sees it (recorded case: 400 on an empty turn)",
      out["messages"][1]["content"] == " ", str(out["messages"]))
out = asyncio.run(handler.async_pre_call_deployment_hook(deployment("nvidia_nim/meta/llama-x"), "acompletion"))
check("a provider whose adapter asks for neither gets neither", "prompt_cache_key" not in (out.get("extra_body") or {}) and out["messages"][1]["content"] == "",
      str(out))

registry_file = os.environ.get("PROVIDER_REGISTRY") or os.path.join(HERE, "..", "litellm", "providers-registry.json")
data = json.load(open(registry_file, encoding="utf-8"))
moved = None
for entry in data["providers"]:
    if isinstance(entry.get("adapter"), dict) and "body" in entry["adapter"]:
        moved = entry["adapter"].pop("body")
for entry in data["providers"]:
    if entry["id"] == "groq":
        entry.setdefault("adapter", {})["body"] = moved
data["model_quirks"] = []
scratch = os.path.join(tempfile.mkdtemp(prefix="strip-thinking-"), "providers-registry.json")
atexit.register(shutil.rmtree, os.path.dirname(scratch), ignore_errors=True)
json.dump(data, open(scratch, "w", encoding="utf-8"))
os.environ["PROVIDER_REGISTRY"] = scratch
provider_map.reset()
out = asyncio.run(handler.async_pre_call_deployment_hook(deployment("mistral/codestral-latest"), "acompletion"))
check("the adapter object taken off the provider turns both of its rules off, with no code change",
      "prompt_cache_key" not in (out.get("extra_body") or {}) and out["messages"][1]["content"] == "", str(out))
out = asyncio.run(handler.async_pre_call_deployment_hook(deployment("groq/llama-x"), "acompletion"))
check("...and put on another provider turns them on there",
      (out.get("extra_body") or {}).get("prompt_cache_key") == "a1b2c3d4" and out["messages"][1]["content"] == " ", str(out))
out = asyncio.run(handler.async_pre_call_deployment_hook({"model": "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"}, "acompletion"))
check("a registry with no model quirk asks no family to stop its preamble", "extra_body" not in out, str(out))
os.environ["PROVIDER_REGISTRY"] = registry_file
provider_map.reset()

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all strip_thinking reasoning-family checks hold")
sys.exit(0)
