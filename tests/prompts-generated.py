# -*- coding: utf-8 -*-
"""The prompts the code sends are the ones in prompts/, and every one of them is used.

Measured failure this guards: a prompt edited in prompts/<system>/*.md (the text the documentation points at) while
the code keeps sending the old copy, or a code path asking for a section that no file has. The code reads only the
generated targets of tools/build-prompts.py; this fails when a target is stale, when a section is never referenced, or
when the code names a section that does not exist.

Plain assertions, offline: `python3 tests/prompts-generated.py`.
"""
import importlib.util
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
BUILD = os.path.join(ROOT, "tools", "build-prompts.py")
spec = importlib.util.spec_from_file_location("build_prompts", BUILD)
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


done = subprocess.run([sys.executable, BUILD, "--check"], capture_output=True, text=True)
check("the generated prompt targets match prompts/ now", done.returncode == 0, done.stdout + done.stderr)

USERS = {
    "fl-orchestrate": (os.path.join(ROOT, "agent-tools", "opencode", "fl-orchestrate"), r'(?:promptText|fillPrompt)\("([a-z0-9.-]+)"[,)]'),
    "task-analysis": (os.path.join(ROOT, "litellm"), r'(?:_PROMPTS\[|_fill\()"([a-z0-9.-]+)"'),
}
for system, (folder, pattern) in USERS.items():
    keys = set(bp.load(system))
    used = set()
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", "dist", "tests", "__pycache__")]
        for fname in filenames:
            if fname.endswith((".js", ".py")) and fname != "prompts.generated.js":
                with open(os.path.join(dirpath, fname), encoding="utf-8") as f:
                    used |= set(re.findall(pattern, f.read()))
    check("%s: every section in prompts/%s/ is sent by the code" % (system, system), not keys - used, sorted(keys - used))
    check("%s: the code names only sections that exist" % system, not used - keys, sorted(used - keys))

# A prose section is one line per paragraph once built: a wrapped line must not leave a double space or a stray
# Markdown marker in the text a model reads.
for system in USERS:
    for key, text in bp.load(system).items():
        if "  " in text and "\n" not in text:
            check("%s: %s has no double space" % (system, key), False, repr(text[:80]))

# The gateway's _fill (generated into task_analysis.py) never sends a prompt with a hole or a dropped value.
gen = {"re": re}
exec(bp.py_block(bp.load("task-analysis")), gen)
fill = gen["_fill"]


def refusal(**values):
    try:
        fill("classifier.answers", **values)
    except KeyError as err:
        return str(err)
    return ""


text = fill("classifier.answers", answers="- q1: yes {x}")
check("_fill puts the value into its placeholder, as is", text.endswith("difficulty:\n- q1: yes {x}\n") and "{{" not in text, repr(text[-60:]))
check("_fill refuses a placeholder without a value", "no value for {{answers}}" in refusal(), refusal())
check("_fill refuses a value the section does not use", "unused values task" in refusal(answers="a", task="t"),
      refusal(answers="a", task="t"))

if failed:
    print("\n%d failed" % len(failed))
    sys.exit(1)
print("\nall passed")
