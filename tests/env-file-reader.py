# -*- coding: utf-8 -*-
"""One reader of the gateway's `.env` (`lib/env.py`: `file_value`, `env_value`, `master_key`, `local_base`), and no copy of it.

Measured 2026-11-21: `master_key` was written five times (litellm-reload, model-autoroute, model-prune, model-repair, tool_probe, plus
llm-verify's `_master_key`), `env_value` five times (model-daily-cap, model-health, nim-triage, provider-state, tool_probe) and the
Ollama address three times ("the copies must stay identical" - they had not: one read the registry from a hard-coded path). They
disagreed on a quoted value (two kept the quotes, so a quoted DATABASE_URL did not parse), a trailing ` # comment` (kept), an
`export NAME=` line (missed), a repeated name (first or last won), a missing file (a copy raised), the process environment
(only tool_probe's looked) and `master_key` itself (prune took the first `sk-` of any line of `.env`, which may be another key).

Plain assertions, offline, fixtures in a temporary directory: `python3 tests/env-file-reader.py`.
  1. the file's syntax: bare, single and double quotes, an `export` prefix, a trailing comment, a `#` inside a word, an unbalanced quote,
     a repeated name (the last wins), an empty value (unset), a missing file ("")
  2. the process environment beats the file for `env_value`, the file beats it for `local_base`; an empty value never wins
  3. `master_key`: the name `LITELLM_MASTER_KEY`; a config's literal; a config's `os.environ/NAME` reference (resolved, and "" when
     NAME is unset - no fall-back to another key); a config that names none; a config that cannot be read; never raises
  4. `local_base`: the first set name, the alias, a trailing slash cut, the fall-back
  5. a ratchet: no tool or module defines `master_key`, `_master_key`, `env_value` or `ollama_base` again, and the raw readers
     (`startswith(name + "=")`, `startswith("LITELLM_MASTER_KEY=")`) that remain may fall in number, never rise
"""
import ast
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path[:0] = [os.path.join(ROOT, "lib")]
WORK = tempfile.mkdtemp(prefix="tmp-env-file-reader-")
os.environ["FREE_LLM_ETC"] = WORK
for name in ("TESTVAR_A", "TESTVAR_B", "LITELLM_MASTER_KEY", "OLLAMA_BASE_URL", "OLLAMA_API_BASE", "OTHER_MASTER"):
    os.environ.pop(name, None)

import env  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-104s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def write(name, text):
    path = os.path.join(WORK, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


try:
    dotenv = write(".env", """# comment
BARE=plain
SINGLE='single value'
DOUBLE="double value"
export EXPORTED=exported
COMMENTED=kept # not this
HASHED=a#b
QUOTED_HASH="a # b"
UNBALANCED="oops
TWICE=first
TWICE=second
EMPTY=
SPACED=  padded
DATABASE_URL="postgresql://u:p@db:5432/x"
LITELLM_MASTER_KEY=sk-from-file
OLLAMA_BASE_URL=http://file-host:11434/
""")
    got = lambda name, path=dotenv: env.file_value(name, path)  # noqa: E731
    check("a bare value", got("BARE") == "plain", got("BARE"))
    check("single and double quotes are taken off", (got("SINGLE"), got("DOUBLE")) == ("single value", "double value"), (got("SINGLE"), got("DOUBLE")))
    check("a quoted DATABASE_URL has no quotes (two copies kept them)", got("DATABASE_URL") == "postgresql://u:p@db:5432/x", got("DATABASE_URL"))
    check("an `export NAME=` line is read (two copies missed it)", got("EXPORTED") == "exported", got("EXPORTED"))
    check("a trailing ` # comment` is not part of the value", got("COMMENTED") == "kept", got("COMMENTED"))
    check("a `#` inside a word, and inside quotes, stays", (got("HASHED"), got("QUOTED_HASH")) == ("a#b", "a # b"), (got("HASHED"), got("QUOTED_HASH")))
    check("an unbalanced quote does not raise and is stripped", got("UNBALANCED") == "oops", got("UNBALANCED"))
    check("a repeated name: the last assignment wins, as for bash and systemd", got("TWICE") == "second", got("TWICE"))
    check("an empty value, an absent name and a padded value", (got("EMPTY"), got("NOPE"), got("SPACED")) == ("", "", "padded"),
          (got("EMPTY"), got("NOPE"), got("SPACED")))
    check("a missing file is \"\", not an exception", env.file_value("BARE", os.path.join(WORK, "absent.env")) == "")
    check("a name that is a prefix of another does not match it", got("BAR") == "" and got("TWIC") == "")

    # 2. the order of the sources
    os.environ["BARE"] = "from-process"
    check("env_value: the process environment beats the file", env.env_value("BARE", dotenv) == "from-process")
    os.environ["BARE"] = ""
    check("env_value: an empty process value falls to the file", env.env_value("BARE", dotenv) == "plain")
    del os.environ["BARE"]
    check("env_value: the file alone, and neither", (env.env_value("SINGLE", dotenv), env.env_value("NOPE", dotenv), env.env_value("", dotenv))
          == ("single value", "", ""))
    os.environ["BARE"] = "from-process"
    check("env_value(file_first=True): the file beats the process environment", env.env_value("BARE", dotenv, file_first=True) == "plain")
    del os.environ["BARE"]
    check("the default path is <FREE_LLM_ETC>/.env", env.env_value("BARE") == "plain" and env.gateway_env_path() == dotenv)

    # 3. master_key
    check("master_key without a config: LITELLM_MASTER_KEY from the file", env.master_key(path=dotenv) == "sk-from-file")
    os.environ["LITELLM_MASTER_KEY"] = "sk-from-process"
    check("master_key: the process environment first", env.master_key(path=dotenv) == "sk-from-process")
    del os.environ["LITELLM_MASTER_KEY"]
    ref = write("ref.yaml", "model_list: []\ngeneral_settings:\n  master_key: os.environ/OTHER_MASTER   # the name the config chose\n  other: 1\n")
    lit = write("lit.yaml", "general_settings:\n  master_key: \"sk-literal\"\n")
    none = write("none.yaml", "general_settings:\n  database_url: x\nrouter_settings:\n  master_key: not-this-block\n")
    check("master_key: a config's reference to an unset name is \"\", not another key", env.master_key(ref, dotenv) == "")
    with open(dotenv, "a", encoding="utf-8") as handle:
        handle.write("OTHER_MASTER=sk-other\n")
    check("master_key: a config's `os.environ/NAME` is resolved through the file", env.master_key(ref, dotenv) == "sk-other")
    check("master_key: a config's literal is returned as written", env.master_key(lit, dotenv) == "sk-literal")
    check("master_key: a config that names none falls to LITELLM_MASTER_KEY (not a key of another block)",
          env.master_key(none, dotenv) == "sk-from-file")
    check("master_key: an unreadable config falls to LITELLM_MASTER_KEY", env.master_key(os.path.join(WORK, "gone.yaml"), dotenv) == "sk-from-file")
    check("master_key: nothing anywhere is \"\", and does not raise", env.master_key(path=os.path.join(WORK, "absent.env")) == "")
    other_key = write("other.env", "OPENAI=sk-not-the-master\nLITELLM_MASTER_KEY=\n")
    check("master_key: another key's `sk-` line is never taken for the master (model-prune did)", env.master_key(path=other_key) == "")

    # 4. local_base
    names = ("OLLAMA_BASE_URL", "OLLAMA_API_BASE")
    check("local_base: the file's value, trailing slash cut", env.local_base(names, dotenv, "http://registry/") == "http://file-host:11434")
    os.environ["OLLAMA_BASE_URL"] = "http://process-host:1/"
    check("local_base: the file beats the process environment (the panel writes the file)", env.local_base(names, dotenv) == "http://file-host:11434")
    os.environ.pop("OLLAMA_BASE_URL")
    bare = write("bare.env", "OTHER=1\n")
    os.environ["OLLAMA_API_BASE"] = "http://alias-host:2/"
    check("local_base: the alias name answers when the first is unset", env.local_base(names, bare, "http://registry") == "http://alias-host:2")
    os.environ.pop("OLLAMA_API_BASE")
    check("local_base: the fall-back, then nothing", (env.local_base(names, bare, "http://registry/"), env.local_base(names, bare)) == ("http://registry", ""))
finally:
    shutil.rmtree(WORK, ignore_errors=True)

# 5. no copy again
NAMED = {"master_key", "_master_key", "env_value", "ollama_base"}
RAW = re.compile(r'startswith\(name ?\+ ?"="\)|startswith\("LITELLM_MASTER_KEY="\)')
# the raw `.env` readers that remain outside the shared helper (counts may fall, never rise): each reads one or two names for its own tool
RAW_BASELINE = {"litellm/identity-shadow": 1, "litellm/model-context-bench": 1, "litellm/model-guard": 1, "litellm/model-probe": 1,
                "litellm/model-refusals": 1, "litellm/model-watch": 1, "litellm/provider-discover": 1, "litellm/task_analysis.py": 1,
                "litellm/workstation-key": 1}
defined, raw = [], {}
for folder in ("litellm", "lib"):
    for base, dirs, files in os.walk(os.path.join(ROOT, folder)):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "fixtures")]
        for name in files:
            path = os.path.join(base, name)
            shown = os.path.relpath(path, ROOT).replace(os.sep, "/")
            if shown == "lib/env.py":
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
            except (OSError, UnicodeError):
                continue
            first = text.split("\n", 1)[0]
            if not (name.endswith(".py") or ("python" in first and first.startswith("#!"))):
                continue
            hits = len(RAW.findall(text))
            if hits:
                raw[shown] = hits
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in NAMED:
                    defined.append("%s:%d def %s" % (shown, node.lineno, node.name))
check("no tool or module defines master_key, _master_key, env_value or ollama_base itself (use lib/env.py)", not defined, defined)
rose = {k: v for k, v in raw.items() if v > RAW_BASELINE.get(k, 0)}
check("no new raw `.env` line reader (`startswith(name + \"=\")`): the ones that remain may fall, never rise", not rose, rose)

print("FAILED: %s" % ", ".join(failed) if failed else "all ok")
sys.exit(1 if failed else 0)
