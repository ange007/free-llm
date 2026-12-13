# -*- coding: utf-8 -*-
"""agent-tools/zoo/build-import.py: the Zoo Code import file carries prompts/zoo, an overlay replaces only its own
sections, and the modes land on the profiles they are meant for.

Measured failure this guards: a personal overlay meant to change one mode silently dropped the others, or a typo in an
overlay section name left the repository text in place without a word; and the code mode sent to a gateway lane when
a local model was asked for.

Plain assertions, offline: `python3 tests/zoo-import.py`.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
TOOL = os.path.join(ROOT, "agent-tools", "zoo", "build-import.py")
KEY = "sk-test-zoo-import-0000"

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def run(work, *extra):
    out = os.path.join(work, "import.json")
    if os.path.exists(out):
        os.remove(out)
    done = subprocess.run([sys.executable, TOOL, out, "--client-env", os.path.join(work, "client.env"), *extra],
                          capture_output=True, text=True)
    doc = json.load(open(out, encoding="utf-8")) if os.path.exists(out) else None
    return done, doc


with tempfile.TemporaryDirectory(prefix="tmp-zoo-import-") as work:
    with open(os.path.join(work, "client.env"), "w", encoding="utf-8") as f:
        f.write('FREE_LLM_URL="http://gateway.example:4000"\nFREE_LLM_KEY="%s"\n' % KEY)
    overlay = os.path.join(work, "overlay")
    os.mkdir(overlay)
    with open(os.path.join(overlay, "code.md"), "w", encoding="utf-8") as f:
        f.write("# mine\n\n## role\n\nMy own code role.\n")

    done, doc = run(work, "--overlay", overlay)
    gs = (doc or {}).get("globalSettings", {})
    prompts = gs.get("customModePrompts", {})
    check("an overlay section replaces the repository text of that mode",
          prompts.get("code", {}).get("roleDefinition") == "My own code role.", prompts.get("code"))
    check("modes the overlay does not name keep the repository text",
          prompts.get("orchestrator", {}).get("roleDefinition", "").startswith("You are the orchestrator"))
    check("the review mode is defined with its prompt",
          [m.get("slug") for m in gs.get("customModes", [])] == ["review"])
    check("the gateway key is not printed", KEY not in done.stdout + done.stderr)

    profiles = (doc or {}).get("providerProfiles", {})
    modes = profiles.get("modeApiConfigs", {})
    check("without a local model, code runs on the code-free lane", modes.get("code") == "fl-code", modes)
    lane_urls = {p.get("openAiBaseUrl") for p in profiles.get("apiConfigs", {}).values()}
    check("lane profiles point at the gateway's /v1", lane_urls == {"http://gateway.example:4000/v1"}, lane_urls)

    done, doc = run(work, "--local-url", "http://127.0.0.1:8040/v1", "--local-model", "qwen36")
    modes = (doc or {}).get("providerProfiles", {}).get("modeApiConfigs", {})
    check("with a local model, code and ask run locally and review stays on a lane",
          (modes.get("code"), modes.get("ask"), modes.get("review")) == ("local", "local", "fl-review"), modes)

    with open(os.path.join(overlay, "code.md"), "w", encoding="utf-8") as f:
        f.write("# mine\n\n## rolee\n\nA typo.\n")
    done, doc = run(work, "--overlay", overlay)
    check("an overlay section that prompts/zoo does not have is refused and nothing is written",
          done.returncode != 0 and doc is None and "rolee" in done.stdout + done.stderr, done.stdout + done.stderr)

if failed:
    print("\n%d failed" % len(failed))
    sys.exit(1)
print("\nall passed")
