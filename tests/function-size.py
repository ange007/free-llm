# -*- coding: utf-8 -*-
"""The longest functions of the core stay cut into named phases: each function listed here is at most MAX_LINES lines (`ast`: first line of the
`def` to the last line of its body). They were 200-320 lines each, one for-loop or `if` after another, and a change to one branch meant reading
all of them. The list only grows: a function is added when it has been cut.

Plain assertions, offline: `python3 tests/function-size.py`.
"""
import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
MAX_LINES = 90
SIZED = [
    ("litellm/modelplan/write.py", "assemble"),
    ("litellm/provider-apply", "handle"),
    ("litellm/litellm-reload", "main"),
    ("litellm/task_analysis.py", "heuristic_analysis"),
    ("litellm/modelplan/preview.py", "build_pool"),
    ("litellm/model-setup", "main"),
]

failed = []
for path, name in SIZED:
    with open(os.path.join(ROOT, path), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    found = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(found) != 1:
        failed.append("%s: no single top-level def %s" % (path, name))
        continue
    size = found[0].end_lineno - found[0].lineno + 1
    print("  %-60s %3d lines" % ("%s %s" % (path, name), size))
    if size > MAX_LINES:
        failed.append("%s %s is %d lines, over %d" % (path, name, size, MAX_LINES))

if failed:
    print("\n%d FAILED" % len(failed))
    for line in failed:
        print("  " + line)
    sys.exit(1)
print("\nall listed functions are within %d lines" % MAX_LINES)
sys.exit(0)
