#!/usr/bin/env python3
"""Write a Zoo Code (or Roo Code) settings import file: free-llm lane profiles, an optional local model, a profile per
mode, and the mode prompts from prompts/zoo/*.md.

usage: python3 agent-tools/zoo/build-import.py OUT.json [--overlay DIR] [--client-env FILE]
                                               [--local-url URL --local-model ID [--local-context N]]

  --overlay DIR     your own prompt files with the same names as prompts/zoo/*.md; a `## <key>` section there replaces
                    the repository's (keep personal texts out of the repository this way)
  --client-env FILE the free-llm client file with FREE_LLM_URL and FREE_LLM_KEY (default ~/.config/free-llm/client.env)
  --local-url URL   an OpenAI-compatible local server (for example llama-swap at http://127.0.0.1:8040/v1); with it the
                    code and ask modes run locally, without it they use the code-free lane

Import it in Zoo Code: Settings -> About -> Import, or set `zoo-code.autoImportSettingsPath` and reload the window
(remove the setting afterwards). The import merges: existing profiles and their keys stay. OUT.json holds the gateway
key: delete it after the import.
"""
import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
spec = importlib.util.spec_from_file_location("build_prompts", os.path.join(ROOT, "tools", "build-prompts.py"))
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)

LANES = {"fl-code": "code-free", "fl-strong": "strong-free", "fl-plan": "plan-free", "fl-review": "review-free"}
LANE_CONTEXT = 128000  # what Zoo condenses against; the lanes' heads hold more, a smaller window spends less allowance
MODE_PROFILE = {"orchestrator": "fl-plan", "architect": "fl-plan", "debug": "fl-strong", "review": "fl-review"}
ROLE_MODES = ("code", "debug", "architect", "orchestrator")


def read_env(path):
    values = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def texts(overlay):
    out = {}
    folder = os.path.join(ROOT, "prompts", "zoo")
    for fname in sorted(os.listdir(folder)):
        if fname.endswith(".md"):
            out.update(bp.parse(os.path.join(folder, fname)))
    if overlay:
        for fname in sorted(os.listdir(overlay)):
            if fname.endswith(".md"):
                mine = bp.parse(os.path.join(overlay, fname))
                unknown = sorted(set(mine) - set(out))
                if unknown:
                    raise SystemExit("overlay %s: no such section in prompts/zoo: %s" % (fname, ", ".join(unknown)))
                out.update(mine)
    return out


def openai_profile(pid, base, key, model, context, max_out, temperature=None):
    p = {"id": pid, "apiProvider": "openai", "openAiBaseUrl": base, "openAiApiKey": key, "openAiModelId": model,
         "openAiStreamingEnabled": True, "includeMaxTokens": True, "modelMaxTokens": max_out,
         "openAiCustomModelInfo": {"maxTokens": max_out, "contextWindow": context, "supportsImages": False,
                                   "supportsPromptCache": False}}
    if temperature is not None:
        p["modelTemperature"] = temperature
    return p


def build(args):
    env = read_env(args.client_env)
    url, key = env.get("FREE_LLM_URL"), env.get("FREE_LLM_KEY")
    if not url or not key:
        raise SystemExit("%s: FREE_LLM_URL and FREE_LLM_KEY are required" % args.client_env)
    base = url.rstrip("/") + ("" if url.rstrip("/").endswith("/v1") else "/v1")
    names = {pid: "free-llm: " + lane for pid, lane in LANES.items()}
    configs = {names[pid]: openai_profile(pid, base, key, lane, LANE_CONTEXT, 16000) for pid, lane in LANES.items()}
    modes = dict(MODE_PROFILE)
    current = names["fl-code"]
    if args.local_url:
        current = "Local: %s" % args.local_model
        configs[current] = openai_profile("local", args.local_url, "local", args.local_model, args.local_context,
                                          min(8192, args.local_context // 4), 0.7)
        modes.update(code="local", ask="local")
    else:
        modes.update(code="fl-code", ask="fl-code")
    t = texts(args.overlay)
    review = {"slug": "review", "name": t["review.name"], "roleDefinition": t["review.role"],
              "whenToUse": t["review.when-to-use"], "description": t["review.when-to-use"],
              "groups": ["read", "command", "mcp"], "source": "global"}
    return {
        "providerProfiles": {"currentApiConfigName": current, "apiConfigs": configs, "modeApiConfigs": modes},
        "globalSettings": {
            "customInstructions": t["instructions.custom"],
            "customModePrompts": {m: {"roleDefinition": t["%s.role" % m]} for m in ROLE_MODES},
            "customModes": [review],
        },
    }


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out")
    ap.add_argument("--overlay")
    ap.add_argument("--client-env", default=os.path.join(os.path.expanduser("~"), ".config", "free-llm", "client.env"))
    ap.add_argument("--local-url")
    ap.add_argument("--local-model", default="local")
    ap.add_argument("--local-context", type=int, default=32768)
    args = ap.parse_args(argv)
    doc = build(args)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    profiles = doc["providerProfiles"]
    print("written %s: %d profiles, modes %s" % (args.out, len(profiles["apiConfigs"]),
                                                  ", ".join("%s=%s" % kv for kv in sorted(profiles["modeApiConfigs"].items()))))
    print("it holds the gateway key: delete it after the import")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
