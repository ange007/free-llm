# -*- coding: utf-8 -*-
"""`litellm/model-score`: where its JavaScript checks run, and how it introduces itself to a provider. Plain assertions, offline, nothing
executed and nothing asked of a provider (the subprocess and the HTTP call are replaced by recorders): `python3 tests/model-score.py`.

  1. MODEL_SCORE_JS_CMD, when set, is the command the JS checks run with
  2. unset: model-written JS is never run with a local node (it would run unsandboxed); the checks read as unchecked
     (None, not failed) and the tool says so once
  3. compat: SK_MCP_URL alone still finds the container over ssh; with MODEL_SCORE_JS_CMD set it is not looked at
  4. the User-Agent a provider sees names this tool, not an orchestrator
"""
import importlib.machinery
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import types
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SCRATCH = tempfile.mkdtemp(prefix="tmp-model-score-")
os.environ["FREE_LLM_ETC"] = SCRATCH                     # an empty hooks.env directory: only the environment answers
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
for name in ("MODEL_SCORE_JS_CMD", "SK_MCP_URL"):
    os.environ.pop(name, None)
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
failed = []


def check(claim, ok, detail=""):
    print("  %-120s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:400] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


loader = importlib.machinery.SourceFileLoader("model_score_tool", os.path.join(ROOT, "litellm", "model-score"))
ms = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(ms)
ms.SCRIPT = os.path.join(SCRATCH, "score_case.js")
ANSWER = "function f(a, k) { return 1; }"
PRINTS = "[3,9,null]"                                      # what a correct `code` answer prints


class Host:
    """The boundary: which commands this host has, what a JS run prints, and every command run."""

    def __init__(self, node=False, ssh_ok=False):
        self.node, self.ssh_ok, self.calls = node, ssh_ok, []

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        text = " ".join(argv) if isinstance(argv, list) else str(argv)
        if argv[:2] == ["bash", "-c"] and "command -v" in text:
            return types.SimpleNamespace(returncode=0 if self.node else 1, stdout="", stderr="")
        if argv[:2] == ["bash", "-c"] and "process.exit(0)" in text:
            return types.SimpleNamespace(returncode=0 if self.ssh_ok else 255, stdout="", stderr="")
        return types.SimpleNamespace(returncode=0, stdout=PRINTS, stderr="")


def scored(host, **settings):
    """check_code(ANSWER) on `host` with these settings in the environment: (verdict, the commands run, what was printed to stderr)."""
    for name in ("MODEL_SCORE_JS_CMD", "SK_MCP_URL"):
        os.environ.pop(name, None)
    os.environ.update(settings)
    ms.RUNNER, ms._JS_WARNED, ms.subprocess = None, False, types.SimpleNamespace(run=host.run)
    seen, sys.stderr = sys.stderr, io.StringIO()
    try:
        verdict = ms.check_code(ANSWER)
        again = ms.check_code(ANSWER)                          # the second call must not say it again
        said = sys.stderr.getvalue()
    finally:
        sys.stderr = seen
        for name in settings:
            os.environ.pop(name, None)
    return verdict, again, host.calls, said


try:
    verdict, _, calls, _ = scored(Host(node=True), MODEL_SCORE_JS_CMD="my-runner --flag")
    check("model-score runs the JS check with the configured command, the script path last, and not with the local node",
          verdict is True and ["my-runner", "--flag", ms.SCRIPT] in calls and not any(c[:1] == ["node"] for c in calls), calls)

    verdict, again, calls, said = scored(Host(node=True))
    check("without MODEL_SCORE_JS_CMD model-written JS is never run with a local node, even when one is installed",
          not any(c[:1] in (["node"], ["nodejs"]) for c in calls) and verdict is None and again is None, calls)
    check("with no setting the JS check reads as unchecked (None), not failed, and the tool says so once, naming the setting",
          said.count("no JS checks") == 1 and "MODEL_SCORE_JS_CMD" in said, said)
    check("with no setting nothing is run over ssh", not any("ssh" in " ".join(c) for c in calls), calls)

    verdict, _, calls, _ = scored(Host(node=False, ssh_ok=True), SK_MCP_URL="http://devbox.example:3001/mcp")
    ssh = [" ".join(c) for c in calls if "ssh" in " ".join(c)]
    check("compat: only SK_MCP_URL set, no node: the check runs in the container on that URL's host over ssh",
          verdict is True and len(ssh) == 3 and all("root@devbox.example" in line for line in ssh) and "agent-canvas" in ssh[-1], ssh)

    verdict, _, calls, _ = scored(Host(node=False, ssh_ok=True), SK_MCP_URL="http://devbox.example:3001/mcp", MODEL_SCORE_JS_CMD="my-runner")
    check("MODEL_SCORE_JS_CMD set: SK_MCP_URL is not looked at", verdict is True and not any("ssh" in " ".join(c) for c in calls), calls)

    sent = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"choices": [{"message": {"content": "ok"}}]}'

    real_urlopen = urllib.request.urlopen
    urllib.request.urlopen = lambda request, timeout=0: sent.append(request) or Reply()
    ms.endpoint_for, ms.key, ms._spent_note = (lambda provider: ("http://provider.example/v1/chat/completions", "")), (lambda var: ""), (lambda p, m: None)
    try:
        answer = ms.ask("p", "m", "hi", 5)
    finally:
        urllib.request.urlopen = real_urlopen
    agent = sent[0].get_header("User-agent") if sent else None
    check("a provider is called with the User-Agent free-llm-model-score/1.0", answer[0] == "ok" and agent == "free-llm-model-score/1.0", (answer, agent))
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall model-score checks hold")
