# -*- coding: utf-8 -*-
"""`modelplan.state.FLOWS` (which top-level def writes and which only reads each run singleton) says what the code does.

Measured 2026-10-25: `callback_rows` (the `interactive` lane's room gate, in `modelplan/write.py`) began to read `POLICY_CACHE` and FLOWS was not
updated; no test compared the table with the code, so the core's suite stayed green while a consumer that holds the same table as a golden file
could not. The table is derived here from the planner's own source (the launcher `litellm/model-plan` and every module of `litellm/modelplan/`
but `state.py`): a singleton is a bare name or `_state.NAME`; a def WRITES it with a mutating call, an item assignment or deletion, an augmented
assignment, or a rebinding under `global`, and READS it otherwise; nested functions count for the def that holds them. Plain assertions,
offline: `python3 tests/state-flows-match-the-code.py`.

  1. FLOWS equals the table the code gives, for every singleton FLOWS lists (a def that reads or writes one FLOWS does not credit to it fails)
  2. every name in `state.SINGLETONS` is in FLOWS, or is one of the few that are used but kept out of the table (a ratchet: it may only shrink)
  3. `callback_rows` is a POLICY_CACHE reader
"""
import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
LITELLM = os.path.join(ROOT, "litellm")
sys.path[:0] = [os.path.join(ROOT, "lib"), LITELLM]

MUTATORS = {"clear", "update", "add", "discard", "remove", "pop", "popitem", "setdefault", "append", "extend", "insert", "sort",
            "difference_update", "intersection_update", "symmetric_difference_update"}
# Singletons in `state.SINGLETONS` that the modules use but FLOWS has never listed. A new singleton belongs in FLOWS; do not add to this.
UNTRACKED = {"AUDITIONED", "MARKED_MODULES", "SPENT_ROWS"}

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def planner_source():
    parts = []
    with open(os.path.join(LITELLM, "model-plan"), encoding="utf-8") as fh:
        parts.append(fh.read())
    for base, dirs, names in os.walk(os.path.join(LITELLM, "modelplan")):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(names):
            if name.endswith(".py") and name != "state.py":
                with open(os.path.join(base, name), encoding="utf-8") as fh:
                    parts.append(fh.read())
    return "\n".join(parts)


def singleton_of(node, watched):
    if isinstance(node, ast.Name) and node.id in watched:
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "_state" and node.attr in watched:
        return node.attr
    return None


def table(source, watched):
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    out = {name: {"writers": set(), "readers": set()} for name in watched}
    for top in tree.body:
        if not isinstance(top, ast.FunctionDef):
            continue
        rebound = {n for node in ast.walk(top) if isinstance(node, ast.Global) for n in node.names}
        for node in ast.walk(top):
            name = singleton_of(node, watched)
            if name is None:
                continue
            up = parent.get(node)
            write = ((isinstance(up, ast.Attribute) and up.value is node and up.attr in MUTATORS and isinstance(parent.get(up), ast.Call))
                     or (isinstance(up, ast.Subscript) and up.value is node and isinstance(up.ctx, (ast.Store, ast.Del)))
                     or (isinstance(node.ctx, ast.Store) and name in rebound)
                     or (isinstance(up, ast.AugAssign) and up.target is node))
            out[name]["writers" if write else "readers"].add(top.name)
    return {name: {"writers": sorted(rows["writers"]), "readers": sorted(rows["readers"] - rows["writers"])}
            for name, rows in sorted(out.items())}


from modelplan import state                                                     # noqa: E402

print("1. FLOWS equals the table the code gives")
flows = state.FLOWS
derived = table(planner_source(), set(flows) | set(state.SINGLETONS))
for name in sorted(flows):
    check("%s: writers and readers" % name, flows[name] == derived[name],
          "FLOWS %s, code %s" % (flows[name], derived[name]))

print("2. every singleton is in FLOWS, bar the ones that have always been left out")
missing = sorted(set(state.SINGLETONS) - set(flows) - UNTRACKED)
check("no singleton of state.SINGLETONS is missing from FLOWS", not missing, " ".join(missing))
check("the left-out list says what is true (each is a singleton, none is in FLOWS)",
      UNTRACKED <= set(state.SINGLETONS) and not (UNTRACKED & set(flows)), sorted(UNTRACKED & set(flows)))

print("3. callback_rows reads POLICY_CACHE")
check("callback_rows is a POLICY_CACHE reader in FLOWS", "callback_rows" in flows["POLICY_CACHE"]["readers"])

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
