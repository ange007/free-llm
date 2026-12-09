# -*- coding: utf-8 -*-
"""`litellm/role_catalogue.json` and `litellm/role_catalogue.py`: the orchestration role catalogue is a versioned core document, and the loader refuses a document that breaks it.

Plain assertions, no pytest, no network: `python3 tests/role-catalogue.py`.

  1. the shipped catalogue loads and carries a catalogue_version
  2. the role set is exactly the engine's STAGE_ROLES plus `scout` plus the new roles, and the three late roles are disabled
  3. every card has a route_class from planning|coding|reviewing, and the shipped rules name only catalogue roles
  4. the loader refuses, with the reason: an unknown key (card, rule, document), a route_class outside the enum (a lane name included),
     a rule naming an unknown role, a catalogue missing a STAGE_ROLES name, a missing version, an unknown capability
"""
import copy
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only
sys.path.insert(0, LITELLM)

import role_catalogue                                        # noqa: E402
import task_analysis                                         # noqa: E402

failed = []


def check(what, condition, detail=""):
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))
    if not condition:
        failed.append(what)


def refused(doc, *words):
    """The loader refuses `doc`, and the reason names every word in `words`."""
    try:
        role_catalogue.validate(doc)
    except role_catalogue.CatalogueError as exc:
        return all(w in str(exc) for w in words), str(exc)
    return False, "accepted"


SHIPPED = role_catalogue.load()
NEW_ROLES = {"ui-designer", "test-designer", "qa-explorer", "ui-reviewer", "security-reviewer"}
LATE_ROLES = {"a11y-reviewer", "perf-checker", "docs-writer"}


def mutated(fn):
    doc = copy.deepcopy(SHIPPED)
    fn(doc)
    return doc


# 1
check("the shipped catalogue carries a catalogue_version", isinstance(SHIPPED["catalogue_version"], int) and SHIPPED["catalogue_version"] >= 1)
on_disk = json.load(open(os.path.join(LITELLM, "role_catalogue.json")))
check("load() returns the document that ships, unchanged", on_disk == SHIPPED)

# 2
check("the role set is the engine's STAGE_ROLES plus scout plus the new and the late roles",
      set(SHIPPED["roles"]) == set(task_analysis.STAGE_ROLES) | {"scout"} | NEW_ROLES | LATE_ROLES, sorted(SHIPPED["roles"]))
check("the engine names are kept: reviewer, not code-reviewer", "reviewer" in SHIPPED["roles"] and "code-reviewer" not in SHIPPED["roles"])
check("a11y-reviewer, perf-checker and docs-writer are disabled; every other role is enabled",
      all(SHIPPED["roles"][r]["enabled"] is (r not in LATE_ROLES) for r in SHIPPED["roles"]))

# 3
check("every route_class is planning, coding or reviewing",
      all(c["route_class"] in ("planning", "coding", "reviewing") for c in SHIPPED["roles"].values()))
check("the review roles route as reviewing and the implementer as coding",
      all(SHIPPED["roles"][r]["route_class"] == "reviewing" for r in ("reviewer", "qa-explorer", "ui-reviewer", "security-reviewer"))
      and SHIPPED["roles"]["implementer"]["route_class"] == "coding")
check("ui-reviewer requires vision and qa-explorer requires a browser",
      "vision" in SHIPPED["roles"]["ui-reviewer"]["required_capabilities"]
      and "browser" in SHIPPED["roles"]["qa-explorer"]["required_capabilities"])
check("every rule adds only catalogue roles",
      all(set(r["add"]) <= set(SHIPPED["roles"]) for r in SHIPPED["rules"]))
check("security-reviewer is added beside the general reviewer, which no rule removes",
      any(r["add"] == ["security-reviewer"] for r in SHIPPED["rules"]) and not any("remove" in r for r in SHIPPED["rules"]))
check("the path classes are policy keys with defaults and name no project",
      set(SHIPPED["path_classes"]) == {"roles.ui_paths", "roles.security_paths"}
      and all(SHIPPED["path_classes"][k] for k in SHIPPED["path_classes"]))

# 4
ok, why = refused(mutated(lambda d: d["roles"]["scout"].update(colour="red")), "scout", "colour")
check("an unknown key on a card is refused, naming the role and the key", ok, why)
ok, why = refused(mutated(lambda d: d.update(extra=1)), "extra")
check("an unknown key in the document is refused", ok, why)
ok, why = refused(mutated(lambda d: d["rules"][0].update(sparkle=1)), "sparkle")
check("an unknown key in a rule is refused", ok, why)
for bad in ("plan", "code", "review", "fast", ""):
    ok, why = refused(mutated(lambda d, b=bad: d["roles"]["planner"].update(route_class=b)), "planner", "route_class")
    check("route_class %r is refused" % bad, ok, why)
ok, why = refused(mutated(lambda d: d["rules"][0].update(add=["no-such-role"])), "no-such-role")
check("a rule naming an unknown role is refused", ok, why)
ok, why = refused(mutated(lambda d: d["roles"].pop("tester")), "tester", "STAGE_ROLES")
check("a catalogue missing a STAGE_ROLES name is refused", ok, why)
ok, why = refused(mutated(lambda d: d["roles"].pop("scout")), "scout")
check("a catalogue missing scout is refused", ok, why)
ok, why = refused(mutated(lambda d: d.pop("catalogue_version")), "catalogue_version")
check("a catalogue without a version is refused", ok, why)
ok, why = refused(mutated(lambda d: d["roles"]["analyst"].update(required_capabilities=["telepathy"])), "analyst", "telepathy")
check("an unknown capability is refused", ok, why)
ok, why = refused(mutated(lambda d: d["roles"]["analyst"].update(writes="everything")), "analyst", "writes")
check("a writes value outside none|tests|code|docs is refused", ok, why)
ok, why = refused(mutated(lambda d: d["roles"]["analyst"].pop("sees")), "analyst", "sees")
check("a card missing a field is refused", ok, why)
ok, why = refused(mutated(lambda d: d["rules"][0]["when_any"].append({"moon_phase": True})), "moon_phase")
check("a rule condition outside the signal list is refused", ok, why)

if failed:
    print("\n%d check(s) failed" % len(failed))
    sys.exit(1)
print("\nall checks passed")
