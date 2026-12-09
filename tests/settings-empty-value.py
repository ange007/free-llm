# -*- coding: utf-8 -*-
"""An EMPTY setting is an UNSET one, by one rule (`lib/env.py` `first_set`), in every reader of the core.

The orchestrator decided it (`rigconf.first_set`): `NAME=` in an environment or a file never beats the next source or the default with "". The core's
reader let it: `NAME=` in a unit's environment (a blank `Environment=` line, an `EnvironmentFile=` with the key left empty, the seeded
hooks.env that ships `FREE_LLM_NOTIFY=` blank) won over hooks.env and over the caller's default, and `float(os.environ.get("X", "240"))`
died on `X=`. Plain assertions: `python3 tests/settings-empty-value.py`.

  1. `first_set`, `environ` and `setting`: the order environment, hooks.env, default; an empty value is skipped at each step,
  2. the other readers of the same settings take the same rule: `callers.patterns` (read in the proxy, with its own cache of hooks.env),
     `notify.hook_state`, `budget_gate`'s constants,
  3. a ratchet: the core's own `os.environ.get(NAME, default)` readers (which let an empty value win) may fall in number, never rise;
     a new setting is read through `env.environ` / `env.setting`.
"""
import ast
import atexit
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
WORK = tempfile.mkdtemp(prefix="settings-empty-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
BASELINE = os.path.join(HERE, "environ-default.baseline")


def check(claim, ok, detail=""):
    print("  %-118s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


def hooks(text):
    with open(os.path.join(WORK, "hooks.env"), "w", encoding="utf-8") as handle:
        handle.write(text)


def setenv(**values):
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


import env                                                    # noqa: E402

# ------------------------------------------------------------------------------------------------ 1. the helper
print("1. env.first_set / environ / setting")
check("the first value that is set: not None and not empty", env.first_set(None, "", "a", "b") == "a" and env.first_set("x") == "x")
check("none set: None (the caller's default stands), and 0 / False are values", env.first_set(None, "") is None and env.first_set() is None
      and env.first_set("", 0) == 0 and env.first_set(None, False) is False)
hooks("# a seeded file\nSET_IN_FILE=from-file\nEMPTY_IN_FILE=\nBOTH=file\nQUOTED_EMPTY=\"\"\n")
setenv(SET_IN_FILE=None, EMPTY_IN_FILE=None, BOTH="env", ONLY_ENV="e", EMPTY_ENV="", EMPTY_BOTH="", NOWHERE=None, QUOTED_EMPTY=None)
check("the environment wins when it is set", env.setting("BOTH", "default") == "env" and env.setting("ONLY_ENV", "default") == "e")
check("hooks.env answers when the environment has nothing", env.setting("SET_IN_FILE", "default") == "from-file")
check("an EMPTY environment value falls through to hooks.env (it used to win with \"\")", env.setting("BOTH", "default") == "env"
      and (setenv(BOTH=""), env.setting("BOTH", "default"))[1] == "file")
check("...and an empty value in both falls through to the default", (setenv(EMPTY_BOTH=""), env.setting("EMPTY_BOTH", "default"))[1] == "default")
check("an empty line in hooks.env is unset: the default stands (the seeded `FREE_LLM_NOTIFY=` means \"not set\")",
      env.setting("EMPTY_IN_FILE", "default") == "default" and env.setting("QUOTED_EMPTY", "default") == "default")
check("nothing anywhere: the default, None included", env.setting("NOWHERE", "d") == "d" and env.setting("NOWHERE") is None)
check("`environ` reads the process environment alone, empty is unset", env.environ("ONLY_ENV", "d") == "e" and env.environ("EMPTY_ENV", "d") == "d"
      and env.environ("NOWHERE", "d") == "d" and env.environ("SET_IN_FILE", "d") == "d")
check("the orchestrator's rule and the core's are the same: the first of the values that is not None and not \"\"", env.first_set("", None, "v") == "v")

# ------------------------------------------------------------------------------------------------ 2. the other readers
print("2. callers, notify, budget_gate")
import callers                                                # noqa: E402
hooks("LEAD_CALLERS=lead,lead-*\nLAST_CHANCE_CALLERS=\n")
callers.reset()
setenv(LEAD_CALLERS="", LAST_CHANCE_CALLERS="")
check("callers: an empty environment value falls through to hooks.env", callers.patterns("LEAD_CALLERS", "dflt") == ("lead", "lead-*"))
check("callers: an empty hooks.env line falls through to the default (\"an empty setting fits none\" is gone: name a pattern no alias has)",
      callers.patterns("LAST_CHANCE_CALLERS", "x-*") == ("x-*",) and not callers.fits(callers.patterns("LAST_CHANCE_CALLERS", ""), "anything"))
setenv(LEAD_CALLERS="room-*")
check("callers: a set environment value still wins, and a changed hooks.env is read again", callers.patterns("LEAD_CALLERS", "dflt") == ("room-*",))
setenv(LEAD_CALLERS=None, LAST_CHANCE_CALLERS=None)
callers.reset()
check("callers and env.setting agree on every case above", callers.patterns("LEAD_CALLERS", "d") == tuple(env.setting("LEAD_CALLERS", "d").replace(",", " ").split()))
import notify                                                 # noqa: E402
hook_file = os.path.join(WORK, "hook.sh")
with open(hook_file, "w", encoding="utf-8") as handle:
    handle.write("#!/bin/sh\nexit 0\n")
os.chmod(hook_file, 0o755)
hooks("FREE_LLM_NOTIFY=%s\n" % hook_file)
setenv(FREE_LLM_NOTIFY="")
check("notify: `FREE_LLM_NOTIFY=` in the environment no longer switches off the hook hooks.env names", notify.hook_state() == (hook_file, ""))
setenv(FREE_LLM_NOTIFY="/bin/true")
check("notify: naming a hook that keeps the notice and does nothing does (the documented way to stay silent for one call)", notify.hook_state() == ("/bin/true", ""))
setenv(FREE_LLM_NOTIFY=None)
hooks("FREE_LLM_NOTIFY=\n")
check("notify: a blank hook line is no hook, and no fault", notify.hook_state() == (None, ""))
for name in ("BUDGET_GATE_RESERVE", "BUDGET_GATE_UNKNOWN_GRACE"):
    setenv(**{name: ""})
import budget_gate                                            # noqa: E402
check("budget_gate: an empty `BUDGET_GATE_RESERVE=` is the default 0.5, an empty `BUDGET_GATE_UNKNOWN_GRACE=` the default 20 (float('') used to raise)",
      budget_gate.DEFAULT_RESERVE == 0.5 and budget_gate.UNKNOWN_GRACE == 20)

# ------------------------------------------------------------------------------------------------ 3. the ratchet
print("3. no new `os.environ.get(NAME, default)` reader")


def readers():
    """`{file: count}` of the calls that let an empty environment value win over a default: `os.environ.get(name, default)` / `os.getenv(name, default)`."""
    found = {}
    for folder in ("litellm", "lib"):
        base = os.path.join(ROOT, folder)
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if not os.path.isfile(path) or name.endswith((".json", ".service", ".timer", ".tsv", ".md")) or ".bak-" in name:   # `*.bak-*`: local, gitignored, never shipped
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                source = handle.read()
            if not (name.endswith(".py") or source.startswith("#!") and "python" in source.splitlines()[0]):
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and len(node.args) >= 2 and isinstance(node.func, ast.Attribute)):
                    continue
                fn = node.func
                environ_get = fn.attr == "get" and isinstance(fn.value, ast.Attribute) and fn.value.attr == "environ"
                getenv = fn.attr == "getenv" and isinstance(fn.value, ast.Name) and fn.value.id == "os"
                default = node.args[1]
                none_or_blank = isinstance(default, ast.Constant) and default.value in (None, "")      # an empty default: unset and empty read the same
                if (environ_get or getenv) and not none_or_blank:
                    found[folder + "/" + name] = found.get(folder + "/" + name, 0) + 1
    return found


have = readers()
if "--update" in sys.argv:
    with open(BASELINE, "w", encoding="utf-8") as handle:
        handle.write("# file  count of os.environ.get(NAME, default) / os.getenv(NAME, default): readers that let an empty value win. May fall, never rise\n"
                     "# (tests/settings-empty-value.py --update after a count falls). A new setting is read with env.environ(NAME, default) or env.setting.\n")
        for name in sorted(have):
            handle.write("%s %d\n" % (name, have[name]))
    print("baseline written: %d files, %d readers" % (len(have), sum(have.values())))
    raise SystemExit(0)
base = {}
with open(BASELINE, encoding="utf-8") as handle:
    for line in handle:
        if line.strip() and not line.startswith("#"):
            name, count = line.split()
            base[name] = int(count)
rose = {name: (base.get(name, 0), count) for name, count in have.items() if count > base.get(name, 0)}
fell = {name: (count, have.get(name, 0)) for name, count in base.items() if have.get(name, 0) < count}
check("no file gained a reader that lets an empty value win (%d readers in %d files)" % (sum(have.values()), len(have)), not rose,
      "more than the baseline: %s - read it with env.environ(NAME, default)" % rose)
check("the baseline is not stale (a file that lost a reader says so: run with --update)", not fell, "fewer than the baseline: %s" % fell)
print("settings-empty-value: ok")
