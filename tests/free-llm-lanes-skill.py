# -*- coding: utf-8 -*-
"""The free-llm-lanes skill's lane table is the shipped roles, and its text names only lanes that exist.

Measured failure this guards: a skill that tells an agent which lane to use for a job outlives the roles it was written from (a lane renamed,
dropped, or gaining a `-free` variant) and sends subagents to a name the gateway refuses with 403. `reference.md` is generated from
`litellm/lane_roles.py` by `agent-tools/skills/free-llm-lanes/build-reference.py`; this fails when the file is stale.

Plain assertions, offline: `python3 tests/free-llm-lanes-skill.py`.
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SKILL = os.path.join(ROOT, "agent-tools", "skills", "free-llm-lanes")
sys.path[:0] = [os.path.join(ROOT, "litellm"), os.path.join(ROOT, "lib")]
import lane_roles  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


done = subprocess.run([sys.executable, os.path.join(SKILL, "build-reference.py"), "--check"], capture_output=True, text=True)
check("reference.md is what lane_roles generates now", done.returncode == 0, done.stdout + done.stderr)

text = open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8").read()
front = text.split("---")[1] if text.startswith("---") else ""
check("frontmatter has name and description", "name: free-llm-lanes" in front and "description:" in front)

table = lane_roles.table({})
named = {m for m in re.findall(r"`([a-z]+(?:-[a-z]+)*)`", text) if m in table or m.endswith(("-free", "-paid"))}
check("every `<lane>-free` in SKILL.md is a variant the roles derive", all(n in table for n in named if n.endswith("-free")),
      sorted(n for n in named if n.endswith("-free") and n not in table))
check("every external lane is in the skill text", all("`%s`" % lane in text for lane in lane_roles.external_lanes({})),
      [l for l in lane_roles.external_lanes({}) if "`%s`" % l not in text])
for token in re.findall(r"free-llm/([a-z][a-z-]*)", text):
    check("snippet model free-llm/%s is a lane" % token, token in table, token)
print("FAILED: %s" % ", ".join(failed) if failed else "all passed")
sys.exit(1 if failed else 0)
