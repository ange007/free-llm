# -*- coding: utf-8 -*-
"""A tool-call verdict is filed under the provider whose ENDPOINT answered it, never under the one a shared model prefix names.

Measured on one gateway (2026-10-20): `bench-big.json` held Hetzner's tool-call results (the edit_file fixture 3/3, the 46k guard passed) under
`opencode-go|Qwen3.8-27B` and `opencode-go|Qwen/Qwen3.8-27B`. Those routes are served by Hetzner deployments (api_base inference.hetzner.com): the
model string `openai/Qwen3.8-27B` carries the prefix twenty providers share, and the registry gives that prefix to one (`host_owner`). So the
Hetzner route had no tool evidence under its own key and `opencode-go` had evidence it never earned. Offline: the config is a fixture, no model is
called, no store of a host is read.

Claims:

  1. `provider_map.store_basket_of_params` names the provider by the deployment's `api_base` (`identity.of_params`); a generic prefix with an endpoint the registry does not
     list, or with no endpoint at all, names nobody; a prefix that names one provider is unchanged
  2. `tool_probe.deployment_params` reads the model and the endpoint of each deployment, and `deployments` still reads what it always did
  3. the keys of `store_key_of_params` / `store_key_served` / `deployment_for` / `litellm_model_for` follow the endpoint, `store_key_served` narrows to the
     lane asked and gives no key for a string two providers carry, and `proxy_address` names a group of the deployment's own provider
  4. the bench's route list (`routes_from_config`), the lane guard's record (`record_lane_verdicts`) and the repair's dead-head record file under
     the endpoint's provider, and say so when no provider is proven
  5. `bench-key-migrate` moves the gateway's verdict fields of a misfiled record to the provider the endpoint proves - and nothing else: not what was asked of
     the provider's own endpoint, not a string two providers carry or one the old provider serves itself, not a verdict the proven provider already has;
     a dry run writes nothing and a second run finds nothing
"""
import atexit
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
WORK = tempfile.mkdtemp(prefix="bench-key-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["BENCH_BIG_FILE"] = os.path.join(WORK, "bench-big.json")

import provider_map                                           # noqa: E402
import tool_probe                                             # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s  %s" % (claim, detail))


def load(name, filename):
    path = os.path.join(ROOT, "litellm", filename)
    spec = importlib.util.spec_from_file_location(name, path, loader=importlib.machinery.SourceFileLoader(name, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HETZNER = "https://inference.hetzner.com/v1"                  # the registry's endpoint (moved from /api/v1 on 2026-11-09)
OPENCODE = "https://opencode.ai/inference/go/openai/v1"
LLM7 = "https://api.llm7.io/v1"
VERCEL = "https://ai-gateway.vercel.sh/v1"

# ------------------------------------------------------------------------------------------------ 1. the provider of a deployment
print("1. the provider of a deployment is the one its endpoint is")
named = lambda model, base=None: provider_map.store_basket_of_params({"model": model, "api_base": base})      # noqa: E731
check("openai/Qwen3.8-27B at Hetzner's endpoint is hetzner", named("openai/Qwen3.8-27B", HETZNER) == "hetzner", str(named("openai/Qwen3.8-27B", HETZNER)))
check("... at OpenCode Go's endpoint it is opencode-go", named("openai/Qwen3.8-27B", OPENCODE) == "opencode-go")
check("... at LLM7's and Vercel's endpoints, theirs", (named("openai/x", LLM7), named("openai/x", VERCEL)) == ("llm7", "vercel"))
check("an endpoint with a trailing slash or a request path is the same endpoint",
      named("openai/x", HETZNER + "/") == "hetzner" and named("openai/x", HETZNER + "/chat/completions") == "hetzner")
check("a shared prefix at an endpoint the registry does not list names nobody (not the owner of the bare prefix)",
      named("openai/x", "https://api.unlisted.example/v1") is None)
check("with no endpoint at all a bare route names nobody (the registry has no owner of it)", named("openai/x") is None)
check("a prefix that names one provider is that provider's, with or without an endpoint",
      (named("nvidia_nim/nvidia/x"), named("gemini/g"), named("openrouter/o:free")) == ("nim", "google", "openrouter")
      and named("nvidia_nim/nvidia/x", "https://integrate.api.nvidia.com/v1") == "nim", str((named("nvidia_nim/nvidia/x"), named("gemini/g"))))
check("a local runtime's own endpoint does not turn it into a shared-prefix route", named("ollama_chat/q:4b", "http://localhost:11434") == "ollama")

# ------------------------------------------------------------------------------------------------ the fixture config
CONFIG = """model_list:
- model_name: code
  litellm_params:
    model: nvidia_nim/nvidia/head-model
    timeout: 120
    api_key: os.environ/NVIDIA_NIM_API_KEY
  model_info:
    max_input_tokens: 100000
- model_name: code-fb1
  litellm_params:
    model: openai/Qwen3.8-27B
    timeout: 240
    api_key: os.environ/HETZNER_INFERENCE_API_KEY
    api_base: %(hetzner)s
    drop_params: true
  model_info:
    max_input_tokens: 262144
    adapt:
      base: 120
- model_name: code-fb2
  litellm_params:
    model: openai/kimi-k3
    api_key: os.environ/OPENCODE_GO_API_KEY
    api_base: %(opencode)s
- model_name: code-fb3
  litellm_params:
    model: openai/Qwen/Qwen3.8-27B
    api_key: os.environ/HETZNER_INFERENCE_API_KEY
    api_base: %(hetzner)s
- model_name: review
  litellm_params:
    model: openai/Qwen/Qwen3.8-27B
    api_key: os.environ/HETZNER_INFERENCE_API_KEY
    api_base: %(hetzner)s
- model_name: plan
  litellm_params:
    model: openai/codestral-latest
    api_key: os.environ/LLM7_API_KEY
    api_base: %(llm7)s
- model_name: plan-fb1
  litellm_params:
    model: openai/minimax/minimax-m3.1-flash
    api_key: os.environ/AI_GATEWAY_API_KEY
    api_base: %(vercel)s
- model_name: fast
  litellm_params:
    model: gemini/gemini-3.5-flash-lite
    api_key: os.environ/GEMINI_API_KEY
- model_name: fast-fb1
  litellm_params:
    model: ollama_chat/qwen3:4b
    api_base: http://localhost:11434
- model_name: bulk
  litellm_params:
    model: openai/shared-string
    api_key: os.environ/HETZNER_INFERENCE_API_KEY
    api_base: %(hetzner)s
- model_name: bulk-fb1
  litellm_params:
    model: openai/shared-string
    api_key: os.environ/OPENCODE_GO_API_KEY
    api_base: %(opencode)s
- model_name: arbiter
  litellm_params:
    model: openai/two-lanes
    api_key: os.environ/HETZNER_INFERENCE_API_KEY
    api_base: %(hetzner)s
- model_name: strong
  litellm_params:
    model: openai/two-lanes
    api_key: os.environ/OPENCODE_GO_API_KEY
    api_base: %(opencode)s
- model_name: standalone
  litellm_params:
    model: openai/Not-A-Tier
    api_base: %(hetzner)s
router_settings:
  model_group_alias:
    code-fb3: review
""" % {"hetzner": HETZNER, "opencode": OPENCODE, "llm7": LLM7, "vercel": VERCEL}
CONFIG_PATH = os.path.join(WORK, "config.yaml")
with io.open(CONFIG_PATH, "w", encoding="utf-8") as handle:
    handle.write(CONFIG)

# ------------------------------------------------------------------------------------------------ 2. the config's deployments
print("2. the deployments of a config")
rows = tool_probe.deployment_params(CONFIG_PATH)
check("every deployment gives its alias, its model and its endpoint (None where it names none)",
      len(rows) == 14 and rows[0] == ("code", {"model": "nvidia_nim/nvidia/head-model", "api_base": None})
      and rows[1] == ("code-fb1", {"model": "openai/Qwen3.8-27B", "api_base": HETZNER}), str(rows[:2]))
check("... and `deployments` is those, as it always was",
      tool_probe.deployments(CONFIG_PATH) == [(alias, params["model"]) for alias, params in rows])
check("a key of `model_info` or `router_settings` is not a deployment's endpoint",
      dict(rows)["fast"]["api_base"] is None and rows[-1][0] == "standalone")

# ------------------------------------------------------------------------------------------------ 3. the keys
print("3. the keys follow the endpoint")
key = tool_probe.store_key_of_params
check("a Hetzner deployment's key is hetzner|Qwen3.8-27B, and a model with a slash keeps it",
      key({"model": "openai/Qwen3.8-27B", "api_base": HETZNER}) == "hetzner|Qwen3.8-27B"
      and key({"model": "openai/Qwen/Qwen3.8-27B", "api_base": HETZNER}) == "hetzner|Qwen/Qwen3.8-27B")
check("the same string at OpenCode Go's endpoint is opencode-go's", key({"model": "openai/Qwen3.8-27B", "api_base": OPENCODE}) == "opencode-go|Qwen3.8-27B")
check("`store_key_of` with an endpoint is the same answer; with none a bare route has no key (no owner of it)",
      tool_probe.store_key_of("openai/x", HETZNER) == "hetzner|x" and tool_probe.store_key_of("openai/x") is None
      and tool_probe.store_key_of("nvidia_nim/nvidia/m") == "nim|nvidia/m" and tool_probe.store_key_of("nvidia_nim") is None)
served = lambda model, lane=None: tool_probe.store_key_served(model, lane=lane, path=CONFIG_PATH)      # noqa: E731
check("the string a response names is read against the config: openai/Qwen3.8-27B was served by Hetzner",
      served("openai/Qwen3.8-27B") == "hetzner|Qwen3.8-27B" and served("openai/Qwen3.8-27B", "code") == "hetzner|Qwen3.8-27B")
check("a string two providers carry has no key ...",
      served("openai/two-lanes") is None and served("openai/shared-string") is None, str((served("openai/two-lanes"), served("openai/shared-string"))))
check("... unless the lane asked carries it under one provider (`arbiter` and `strong`), and none when the lane's own chain carries it under two (`bulk`, any of whose links may answer)",
      served("openai/two-lanes", "arbiter") == "hetzner|two-lanes" and served("openai/two-lanes", "strong") == "opencode-go|two-lanes"
      and served("openai/shared-string", "bulk") is None and served("openai/shared-string", "bulk-fb1") == "opencode-go|shared-string",
      str((served("openai/two-lanes", "arbiter"), served("openai/shared-string", "bulk"))))
check("a string in no deployment: a generic prefix names nobody, a prefix that names one provider is that provider's",
      served("openai/unknown-model") is None and served("nvidia_nim/nvidia/other") == "nim|nvidia/other")
check("a deployment's own provider by its string, where the prefix is its alone", served("gemini/gemini-3.5-flash-lite") == "google|gemini-3.5-flash-lite")
found = tool_probe.deployment_for("hetzner", "Qwen/Qwen3.8-27B", CONFIG_PATH)
check("`deployment_for` finds the Hetzner deployment of a route, and none for the provider that never served it",
      found == {"model": "openai/Qwen/Qwen3.8-27B", "api_base": HETZNER} and tool_probe.deployment_for("opencode-go", "Qwen/Qwen3.8-27B", CONFIG_PATH) is None
      and tool_probe.deployment_for("opencode-go", "kimi-k3", CONFIG_PATH)["api_base"] == OPENCODE)
check("`litellm_model_for` says the same: a deployment for hetzner, none for opencode-go (no gateway address, not a measurement of another's)",
      tool_probe.litellm_model_for("hetzner", "Qwen3.8-27B", CONFIG_PATH) == ("openai/Qwen3.8-27B", True)
      and tool_probe.litellm_model_for("opencode-go", "Qwen3.8-27B", CONFIG_PATH) == (None, False),
      str((tool_probe.litellm_model_for("opencode-go", "Qwen3.8-27B", CONFIG_PATH))))
tool_probe.agent_tiers = lambda: ("code", "review", "plan", "reasoning")      # the hook is a live-host file
tool_probe.group_aliases = lambda path=tool_probe.CONFIG: {"code-fb3"}
address = lambda model, base=None: tool_probe.proxy_address(model, CONFIG_PATH, api_base=base)[0]      # noqa: E731
check("`proxy_address` names a group of the deployment's own provider when two providers carry one string",
      address("openai/shared-string", HETZNER) == "bulk" and address("openai/shared-string", OPENCODE) == "bulk-fb1",
      str((address("openai/shared-string", HETZNER), address("openai/shared-string", OPENCODE))))
check("... and as before when no endpoint is given", address("openai/Qwen3.8-27B") == "code-fb1")

# ------------------------------------------------------------------------------------------------ 4. the writers
print("4. the bench, the guard and the repair file under the endpoint's provider")
bench = load("context_bench_key", "model-context-bench")
bench.CONFIG = CONFIG_PATH
routes = bench.routes_from_config()
check("the bench measures hetzner:Qwen3.8-27B for the Hetzner deployment (it measured opencode-go:Qwen3.8-27B before)",
      "hetzner:Qwen3.8-27B" in routes and "opencode-go:Qwen3.8-27B" not in routes and "hetzner:Qwen/Qwen3.8-27B" in routes, str(routes))
check("... llm7's and Vercel's too, the tier chains only, and a shared string once per provider",
      "llm7:codestral-latest" in routes and "vercel:minimax/minimax-m3.1-flash" in routes and "opencode-go:kimi-k3" in routes
      and "hetzner:Not-A-Tier" not in routes and "hetzner:shared-string" in routes and "opencode-go:shared-string" in routes
      and "ollama:qwen3:4b" not in routes and len(routes) == len(set(routes)), str(routes))

guard = load("guard_key", "model-guard")
guard.CONFIG = CONFIG_PATH
guard.STARTED = 0
said = []
guard.say = said.append
store = {}
tool_probe.update_store = lambda mutate, path=None: mutate(store)
rows = {"code": {"verdict": "ok", "served": "openai/Qwen3.8-27B", "detail": "ok tool call", "seconds": 4.0, "checked": 1, "evidence": "probe 46k"},
        "review": {"verdict": "ok", "served": "openai/Qwen/Qwen3.8-27B", "detail": "ok tool call", "seconds": 5.0, "checked": 1, "evidence": "probe 46k"},
        "arbiter": {"verdict": "ok", "served": "openai/two-lanes", "detail": "ok tool call", "seconds": 5.0, "checked": 1, "evidence": "probe 46k"},
        "strong": {"verdict": "prose", "served": "openai/two-lanes", "detail": "prose", "seconds": 6.0, "checked": 1, "evidence": "probe 46k"},
        "bulk": {"verdict": "ok", "served": "openai/shared-string", "detail": "ok tool call", "seconds": 2.0, "checked": 1, "evidence": "probe 46k"}}
guard.record_lane_verdicts(rows)
check("the lane guard files the 46k pass under hetzner, not under opencode-go",
      store.get("hetzner|Qwen3.8-27B", {}).get("tools_ok_guard") is True and store.get("hetzner|Qwen/Qwen3.8-27B", {}).get("tools_ok_guard") is True
      and not any(k.startswith("opencode-go|Qwen") for k in store), str(sorted(store)))
check("... a string two providers carry is filed under the one whose lane was asked: the pass under hetzner, the refusal under opencode-go",
      store.get("hetzner|two-lanes", {}).get("tools_ok_guard") is True and store.get("opencode-go|two-lanes", {}).get("tools_ok_guard") is False, str(sorted(store)))
check("... and a lane whose own chain carries the string under two providers is not recorded at all, the guard says so",
      not any(k.endswith("|shared-string") for k in store) and any("bulk" in line and "not recorded" in line for line in said), str((sorted(store), said[-1:])))

repair = load("repair_key", "model-repair")
repair.CONFIG = CONFIG_PATH
probes = {}
tool_probe.update_probes = lambda changes, path=None: probes.update(changes)
repair.alias_routes = lambda: {"code": "openai/Qwen3.8-27B", "review": "openai/Qwen/Qwen3.8-27B", "bulk": "openai/shared-string"}
check("a dead head is recorded under the provider of its endpoint",
      repair.record_dead_head("review", 3.0, "x") == "hetzner|Qwen/Qwen3.8-27B" and "hetzner|Qwen/Qwen3.8-27B" in probes
      and not any(k.startswith("opencode-go|") for k in probes), str(sorted(probes)))

# ------------------------------------------------------------------------------------------------ 5. the migration
print("5. bench-key-migrate")
migrate = load("bench_key_migrate", "bench-key-migrate")
moves = migrate.proven_moves(tool_probe.deployment_params(CONFIG_PATH))
check("the keys an endpoint proves to be another provider's are the Hetzner, LLM7 and Vercel ones the old rule gave to opencode-go",
      moves.get("opencode-go|Qwen3.8-27B") == "hetzner|Qwen3.8-27B" and moves.get("opencode-go|Qwen/Qwen3.8-27B") == "hetzner|Qwen/Qwen3.8-27B"
      and moves.get("opencode-go|codestral-latest") == "llm7|codestral-latest"
      and moves.get("opencode-go|minimax/minimax-m3.1-flash") == "vercel|minimax/minimax-m3.1-flash", str(moves))
check("... never a string two providers carry (`shared-string`: OpenCode Go serves it itself), a string of the provider's own endpoint, or an unnamed one",
      "opencode-go|shared-string" not in moves and "opencode-go|kimi-k3" not in moves and not any(old.startswith(("nim|", "google|", "ollama|")) for old in moves), str(moves))

GATEWAY = {"tools_ok": True, "tools_note": "3/3", "tools_rate": 1.0, "tools_path": "proxy:code-fb1", "tools_served": "openai/Qwen3.8-27B", "tools_when": "2026-10-20 04:47",
           "tools_fixture": "edit_file", "tools_floor": "hook", "tools_forced": None,
           "tools_ok_guard": True, "tools_guard_lane": "code", "tools_guard_path": "proxy:lane:code", "tools_guard_tokens": 46000, "tools_guard_when": "2026-10-20 04:48"}
ENDPOINT = {"tools_ok_direct": None, "tools_direct_path": "direct:opencode-go", "tools_direct_last_error": "HTTP 404", "big_ok": 1, "big_tries": 1, "big_latency": 4100,
            "when": "2026-10-20 04:47", "tools_sized_ok": True, "tools_sized_tokens": 30000}
STORE = {
    "opencode-go|Qwen3.8-27B": dict(GATEWAY, **ENDPOINT),
    "opencode-go|Qwen/Qwen3.8-27B": dict(GATEWAY, tools_path="proxy:code-fb3"),
    "opencode-go|codestral-latest": dict(GATEWAY, tools_ok=False, tools_ok_guard=None),
    "opencode-go|shared-string": dict(GATEWAY),
    "opencode-go|kimi-k3": dict(GATEWAY),
    "hetzner|Qwen/Qwen3.8-27B": {"tools_ok": False, "tools_note": "its own, measured", "tools_when": "2026-10-19 03:00"},
    "nim|nvidia/m": {"tools_ok": True},
}
store_path = os.path.join(WORK, "migrate-bench-big.json")
with io.open(store_path, "w", encoding="utf-8") as handle:
    json.dump(STORE, handle, sort_keys=True)
before = open(store_path, "rb").read()


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = migrate.main(list(argv) + ["--config", CONFIG_PATH, "--store", store_path])
    return code, out.getvalue()


code, text = run()
check("a dry run says what would move and writes nothing", code == 0 and open(store_path, "rb").read() == before and "would move" in text and "hetzner|Qwen3.8-27B" in text, text[-500:])
code, text = run("--apply")
after = json.load(open(store_path, encoding="utf-8"))
check("--apply moves the Hetzner verdict to hetzner|Qwen3.8-27B: the bench's, the guard's, with their path and note",
      after["hetzner|Qwen3.8-27B"].get("tools_ok") is True and after["hetzner|Qwen3.8-27B"].get("tools_ok_guard") is True
      and after["hetzner|Qwen3.8-27B"].get("tools_path") == "proxy:code-fb1" and after["hetzner|Qwen3.8-27B"].get("tools_guard_tokens") == 46000, str(after.get("hetzner|Qwen3.8-27B")))
check("... and takes them off opencode-go's record, which never ran the fixture",
      not any(field.startswith("tools_") and not field.startswith(("tools_direct", "tools_ok_direct", "tools_sized"))
              for field in after["opencode-go|Qwen3.8-27B"]), str(sorted(after["opencode-go|Qwen3.8-27B"])))
check("what was asked of the provider's own endpoint stays where it was measured, and is not copied",
      after["opencode-go|Qwen3.8-27B"].get("big_ok") == 1 and after["opencode-go|Qwen3.8-27B"].get("tools_sized_ok") is True
      and after["opencode-go|Qwen3.8-27B"].get("tools_direct_path") == "direct:opencode-go"
      and "big_ok" not in after["hetzner|Qwen3.8-27B"] and "tools_sized_ok" not in after["hetzner|Qwen3.8-27B"] and "tools_direct_path" not in after["hetzner|Qwen3.8-27B"])
check("a verdict the proven provider already has is kept; the misfiled one is dropped, not laid over it",
      after["hetzner|Qwen/Qwen3.8-27B"]["tools_ok"] is False and after["hetzner|Qwen/Qwen3.8-27B"]["tools_note"] == "its own, measured"
      and after["hetzner|Qwen/Qwen3.8-27B"].get("tools_ok_guard") is True and "tools_guard_path" in after["hetzner|Qwen/Qwen3.8-27B"]
      and "tools_ok" not in after["opencode-go|Qwen/Qwen3.8-27B"], str(after["hetzner|Qwen/Qwen3.8-27B"]))
check("a verdict of the gateway's that was a failure moves as it was (llm7) and the guard's absent one is not invented",
      after["llm7|codestral-latest"].get("tools_ok") is False and after["llm7|codestral-latest"].get("tools_ok_guard") is None)
check("a string two providers carry, one the old provider serves itself, and another provider's records are left alone",
      after["opencode-go|shared-string"] == STORE["opencode-go|shared-string"] and after["opencode-go|kimi-k3"] == STORE["opencode-go|kimi-k3"]
      and after["nim|nvidia/m"] == STORE["nim|nvidia/m"])
check("the file as it was is kept beside the store", os.path.exists(store_path + ".bak-bench-key-migrate"))
again = open(store_path, "rb").read()
code, text = run("--apply")
check("a second run finds nothing to move and changes nothing", code == 0 and open(store_path, "rb").read() == again and "0 record(s)" in text, text[-300:])

if failed:
    print("\nbench-key: %d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("bench-key: ok")
