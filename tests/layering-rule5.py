# -*- coding: utf-8 -*-
"""Rule 5 holds in the code: `lib/` imports only the standard library or another `lib/` module, and the gateway's own modules
do not import each other in a ring (AGENTS.md rule 5). Plain assertions: `python3 tests/layering-rule5.py`.

Measured on 2026-11-21: four helpers in `lib/` (`budget_gate`, `prune_guard`, `rating_match`, `tool_probe`) put /etc/litellm on
`sys.path` to import `provider_map` / `gateway_store` / `day_window`, which live outside `lib/`; and four function-level imports
(`gateway_store`->`day_window`, `provider_map`->`gateway_store`, `day_window`->`provider_map`, `measured_rating`->`modelplan.scoring`)
closed rings among `gateway_store`, `provider_map`, `day_window`, `measured_rating`, `modelplan.scoring` and `modelplan.stores`.
All of it is gone (the four moved to `litellm/`; `day_calendar` is the leaf `gateway_store` takes a date key from; `provider_map` finds the
store door already loaded; the planner's scoring is handed to `measured_rating`), so this test is strict: no baseline, no exceptions.

  1. every import in `lib/*.py` (at any depth) is the standard library, another `lib/` module, or one of OPTIONAL (a library or a
     host module that a function loads inside a `try` and does without),
  2. no function-level import among RING_MODULES lies on a ring of their import graph,
  3. each LEAVES module imports the standard library only: the shared parts the rings were cut at stay free of the project.
"""
import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
# Not standard library, not in lib/: PyYAML (a tool may use it; a helper loads it inside a try and has a fallback).
OPTIONAL = {"yaml"}
RING_MODULES = ("gateway_store", "provider_map", "day_window", "day_calendar", "measured_rating", "modelplan.scoring", "modelplan.stores")
LEAVES = ("day_calendar",)
STDLIB = set(sys.stdlib_module_names) | {"tomllib"}          # tomllib is 3.11+; this runs on 3.10 too


def parse(path):
    with open(path, encoding="utf-8") as handle:
        return ast.parse(handle.read())


def imports(tree):
    """(line, dotted names the statement may mean, inside a function, relative level) for every import statement."""
    out = []

    def walk(node, in_function):
        for child in ast.iter_child_nodes(node):
            deeper = in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            if isinstance(child, ast.Import):
                out.append((child.lineno, [a.name for a in child.names], in_function, 0))
            elif isinstance(child, ast.ImportFrom):
                base = child.module or ""
                names = [base] + [base + "." + a.name if base else a.name for a in child.names]
                out.append((child.lineno, names, in_function, child.level))
            walk(child, deeper)

    walk(tree, False)
    return out


def lib_offenders():
    lib = os.path.join(ROOT, "lib")
    own = {f[:-3] for f in os.listdir(lib) if f.endswith(".py")}
    found = set()
    for name in sorted(os.listdir(lib)):
        if not name.endswith(".py"):
            continue
        for _line, names, _fn, level in imports(parse(os.path.join(lib, name))):
            if level:
                continue                                    # a relative import stays in lib/
            top = names[0].split(".")[0]
            if top in STDLIB or top in own or top in OPTIONAL:
                continue
            found.add("lib/%s imports %s, which is neither the standard library nor lib/" % (name, top))
    return found


def module_file(dotted):
    parts = dotted.split(".")
    for tail in (os.path.join(*parts) + ".py", os.path.join(*parts, "__init__.py")):
        path = os.path.join(ROOT, "litellm", tail)
        if os.path.exists(path):
            return path
    return None


def ring_edges():
    """The function-level imports among RING_MODULES that lie on a ring of their import graph."""
    edges = {}
    for src in RING_MODULES:
        for _line, names, in_function, level in imports(parse(module_file(src))):
            if level:
                continue
            for dotted in names:
                if dotted in RING_MODULES and dotted != src:
                    edges[(src, dotted)] = edges.get((src, dotted), True) and in_function
    graph = {}
    for a, b in edges:
        graph.setdefault(a, set()).add(b)

    def reaches(start, goal):
        seen, todo = set(), [start]
        while todo:
            node = todo.pop()
            if node == goal:
                return True
            if node not in seen:
                seen.add(node)
                todo.extend(graph.get(node, ()))
        return False

    return {"%s imports %s inside a function, on a ring" % (a, b) for (a, b), fn in edges.items() if fn and reaches(b, a)}


def leaf_offenders():
    found = set()
    for name in LEAVES:
        for _line, names, _fn, level in imports(parse(module_file(name))):
            if level or names[0].split(".")[0] not in STDLIB:
                found.add("%s is a leaf and imports %s" % (name, names[0]))
    return found


def main():
    problems = sorted(lib_offenders() | ring_edges() | leaf_offenders())
    for line in problems:
        print("FAIL %s" % line)
    print("lib/ imports outside lib/: %d, function-level ring edges: %d, leaf imports: %d"
          % (len(lib_offenders()), len(ring_edges()), len(leaf_offenders())))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
