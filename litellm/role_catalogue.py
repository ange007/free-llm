# -*- coding: utf-8 -*-
"""The orchestration role catalogue: a versioned core document and the loader that refuses a broken one.

`role_catalogue.json` says which roles a task can be composed of (a card per role: the class of route it needs, the capabilities it
requires, what it may read and write, whether it must be independent of the author) and the selection rules as data. It is not
`guard.json` and not `lane_roles`: lanes are routes, roles are the make-up of a task. The catalogue names a route class and
capabilities, never a lane or a model; the consumer decides which lane or model serves them.

The role set is the engine's own (`task_analysis.STAGE_ROLES`, under the engine's names), `scout`, and the roles added through the
catalogue. `validate` refuses unknown keys, a `route_class` outside `ROUTE_CLASSES` (the lane names `plan`, `code`, `review` are
refused with it), a rule naming an unknown role or an unknown condition, and a catalogue that lacks an engine role.

Stdlib only. `load()` reads the file beside this module; the path classes in `path_classes` are the defaults of the policy keys
`roles.ui_paths` and `roles.security_paths`, which a deployment overrides.
"""
import json
import os

import task_analysis

ROUTE_CLASSES = ("planning", "coding", "reviewing")
CAPABILITIES = ("tools", "browser", "vision", "long_context")
SEES = ("task", "plan", "diff", "author_result")
WRITES = ("none", "tests", "code", "docs")
INDEPENDENCE = ("none", "independent_of_author")
SCOPES = ("both", "rig", "plugin")
PATH_CLASS_KEYS = ("roles.ui_paths", "roles.security_paths")
EXTRA_ROLES = ("scout",)

# What a rule may ask about, and the type of the value it compares with.
CONDITIONS = {
    "always_on_write": bool,
    "readiness_gap": list,
    "verifiability_max": int,
    "risk_min": int,
    "risk_reasons": list,
    "task_type": str,
    "visible_behaviour_unchecked": bool,
    "has_runnable_check": bool,
    "ui_paths_touched": bool,
    "routes_touched": bool,
    "security_paths_touched": bool,
    "new_dependencies": bool,
    "has_tokens": bool,
    "has_preview": bool,
    "has_vision": bool,
    "qa_only_cases": bool,
    "accessibility_in_acceptance": bool,
    "performance_in_acceptance": bool,
    "public_api_changed": bool,
    "has_docs": bool,
    "selected_roles": list,
}

DOC_KEYS = {"catalogue_version", "path_classes", "roles", "rules"}
CARD_KEYS = {"route_class", "required_capabilities", "optional_capabilities", "sees", "writes", "independence", "enabled"}
RULE_KEYS = {"id", "when_any", "add", "scope", "before", "note"}
RULE_REQUIRED = {"id", "when_any", "add"}


class CatalogueError(ValueError):
    """The document is not a valid role catalogue; the message says which part and why."""


def _unknown(where, got, allowed):
    extra = sorted(set(got) - set(allowed))
    if extra:
        raise CatalogueError("%s: unknown key %s" % (where, ", ".join(repr(k) for k in extra)))


def _names(where, value, allowed):
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise CatalogueError("%s: must be a list of names" % where)
    bad = [v for v in value if v not in allowed]
    if bad:
        raise CatalogueError("%s: %s not in %s" % (where, ", ".join(repr(b) for b in bad), "|".join(allowed)))


def _card(name, card):
    where = "role %r" % name
    if not isinstance(card, dict):
        raise CatalogueError("%s: must be an object" % where)
    _unknown(where, card, CARD_KEYS)
    for key in sorted(CARD_KEYS - set(card)):
        raise CatalogueError("%s: missing field %r" % (where, key))
    if card["route_class"] not in ROUTE_CLASSES:
        raise CatalogueError("%s: route_class %r is not one of %s" % (where, card["route_class"], "|".join(ROUTE_CLASSES)))
    _names(where + " required_capabilities", card["required_capabilities"], CAPABILITIES)
    _names(where + " optional_capabilities", card["optional_capabilities"], CAPABILITIES)
    _names(where + " sees", card["sees"], SEES)
    if card["writes"] not in WRITES:
        raise CatalogueError("%s: writes %r is not one of %s" % (where, card["writes"], "|".join(WRITES)))
    if card["independence"] not in INDEPENDENCE:
        raise CatalogueError("%s: independence %r is not one of %s" % (where, card["independence"], "|".join(INDEPENDENCE)))
    if not isinstance(card["enabled"], bool):
        raise CatalogueError("%s: enabled must be true or false" % where)


def _rule(rule, roles):
    where = "rule %r" % (rule.get("id") if isinstance(rule, dict) else rule)
    if not isinstance(rule, dict):
        raise CatalogueError("%s: must be an object" % where)
    _unknown(where, rule, RULE_KEYS)
    for key in sorted(RULE_REQUIRED - set(rule)):
        raise CatalogueError("%s: missing field %r" % (where, key))
    if not isinstance(rule["id"], str) or not rule["id"]:
        raise CatalogueError("%s: id must be a non-empty string" % where)
    _names(where + " add", rule["add"], roles)
    if not rule["add"]:
        raise CatalogueError("%s: add names no role" % where)
    if "before" in rule and rule["before"] not in roles:
        raise CatalogueError("%s: before names unknown role %r" % (where, rule["before"]))
    if rule.get("scope", "both") not in SCOPES:
        raise CatalogueError("%s: scope %r is not one of %s" % (where, rule["scope"], "|".join(SCOPES)))
    if not isinstance(rule["when_any"], list) or not rule["when_any"]:
        raise CatalogueError("%s: when_any must be a non-empty list of conditions" % where)
    for conj in rule["when_any"]:
        if not isinstance(conj, dict) or not conj:
            raise CatalogueError("%s: each when_any entry must be a non-empty object" % where)
        _unknown(where + " condition", conj, CONDITIONS)
        for key, value in conj.items():
            want = CONDITIONS[key]
            if not isinstance(value, want) or (want is int and isinstance(value, bool)):
                raise CatalogueError("%s: condition %r must be a %s" % (where, key, want.__name__))
            if key == "selected_roles":
                _names(where + " selected_roles", value, roles)


def validate(doc):
    """Return `doc` when it is a valid catalogue, else raise CatalogueError naming the part and the reason."""
    if not isinstance(doc, dict):
        raise CatalogueError("catalogue: must be an object")
    _unknown("catalogue", doc, DOC_KEYS)
    version = doc.get("catalogue_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CatalogueError("catalogue_version: must be an integer >= 1")
    classes = doc.get("path_classes")
    if not isinstance(classes, dict) or set(classes) != set(PATH_CLASS_KEYS):
        raise CatalogueError("path_classes: must have exactly the keys %s" % ", ".join(PATH_CLASS_KEYS))
    for key, patterns in classes.items():
        if not isinstance(patterns, list) or not patterns or any(not isinstance(p, str) or not p for p in patterns):
            raise CatalogueError("path_classes %s: must be a non-empty list of patterns" % key)
    roles = doc.get("roles")
    if not isinstance(roles, dict):
        raise CatalogueError("roles: must be an object")
    for name in tuple(task_analysis.STAGE_ROLES) + EXTRA_ROLES:
        if name not in roles:
            raise CatalogueError("roles: missing %r (every STAGE_ROLES name and scout must be in the catalogue)" % name)
    for name, card in roles.items():
        _card(name, card)
    rules = doc.get("rules")
    if not isinstance(rules, list):
        raise CatalogueError("rules: must be a list")
    for rule in rules:
        _rule(rule, roles)
    return doc


def load(path=None):
    """Read and validate the catalogue (the one beside this module by default)."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "role_catalogue.json")
    with open(path, encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except ValueError as exc:
            raise CatalogueError("%s: not valid JSON: %s" % (path, exc))
    return validate(doc)
