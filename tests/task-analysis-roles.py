# -*- coding: utf-8 -*-
"""Task Analysis: the role selector. `roles[]` comes from the role catalogue's rules (data), in both modes.

Plain assertions, offline, the classifier is a mock transport: `python3 tests/task-analysis-roles.py`.

  1. every catalogue rule fires with the facts of each of its AND-groups and not when any one fact is missing
  2. an input the request does not carry is not a signal (no flag, no paths, a flag of the wrong type, an unknown field)
  3. the request carries paths and flags (bounded, relative), and the HTTP door lets them through
  4. heuristic mode: a UI file in a project with tokens -> ui-designer naming the file; a backend one-liner -> nothing
  5. path classes: the catalogue's defaults, and a deployment's override replaces them
  6. model mode carries roles[] and catalogue_version too, and does not repeat a stage role
  7. a disabled role is never emitted; a scoped rule's entry names its scope
"""
import atexit
import copy
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
ETC = tempfile.mkdtemp(prefix="ta-roles-etc-")
atexit.register(shutil.rmtree, ETC, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = ETC
for key in list(os.environ):
    if key.startswith("TASK_ANALYSIS_") or key == "LITELLM_MASTER_KEY":
        del os.environ[key]
os.environ["TASK_ANALYSIS_CLASSIFIER_SELECTION"] = "lane"
os.environ["TASK_ANALYSIS_CLASSIFIER_LANE"] = "fast"
os.environ["LITELLM_CONFIG"] = os.path.join(ETC, "config.yaml")

import role_catalogue as rc                                             # noqa: E402
import task_analysis as ta                                              # noqa: E402
import task_assessment_http as door_mod                                 # noqa: E402

CAT = rc.load()
failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail)[:300] if detail else ""))


class Fake:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def __call__(self, base, model, messages, params):
        self.calls += 1
        return json.dumps(self.answer)


def heuristic(task, context=None, **kw):
    payload = {"task": task, "mode": "heuristic"}
    if context is not None:
        payload["context"] = context
    return ta.analyze(payload, **kw)


def model(task, kind, writes, context=None):
    payload = {"task": task, "mode": "model"}
    if context is not None:
        payload["context"] = context
    verdict = {"kind": kind, "writes": writes, "difficulty": "normal", "confidence": "high", "reason": "r"}
    return ta.analyze(payload, transport=Fake(verdict))


def names(document):
    return [r["role"] for r in document["roles"]]


def entry(document, role):
    return next((r for r in document["roles"] if r["role"] == role), None)


def stage_roles(document):
    return [s["role"] for s in document["recommendation"]["stages"]]


def facts_of(group):
    """The facts that satisfy one AND-group of a rule, built from the group itself; the roles `selected_roles` names
    come back apart, they are roles already chosen, not facts."""
    facts, chosen = {}, []
    for key, want in group.items():
        if key.endswith("_max") or key.endswith("_min"):
            facts[key[:-4]] = want
        elif key == "selected_roles":
            chosen = list(want)
        elif isinstance(want, list):
            facts[key] = [want[0]]
        else:
            facts[key] = want
    return facts, chosen


def matched(facts, chosen=()):
    return ta.select_roles(CAT, facts, list(chosen))[1]


UI_FILE = "src/components/LoginForm.vue"
UI_TASK = "Restyle the login form so the error state is visible"
ONE_LINER = "Rename the helper parse_row to parse_line in app/service.py"

print("1. every catalogue rule, from its own data")
for rule in CAT["rules"]:
    for n, group in enumerate(rule["when_any"]):
        label = "rule %s group %d" % (rule["id"], n + 1)
        facts, chosen = facts_of(group)
        check("%s fires with its facts" % label, rule["id"] in matched(facts, chosen), (facts, chosen))
        for key in group:
            base = key[:-4] if key.endswith(("_max", "_min")) else key
            lacking = {k: v for k, v in facts.items() if k != base}
            left = [] if key == "selected_roles" else chosen
            check("%s does not fire without %s" % (label, key), rule["id"] not in matched(lacking, left), (lacking, left))
    check("rule %s does not fire on no facts" % rule["id"], rule["id"] not in matched({}))
check("a bool condition needs its value, not just the key",
      "ui-design" not in matched({"ui_paths_touched": True, "has_tokens": False}))
check("a threshold is compared, not just present",
      "tests-before-code" not in matched({"risk": 3, "has_runnable_check": True})
      and "tests-before-code" in matched({"risk": 5, "has_runnable_check": True}))
check("selected_roles needs every listed role",
      "design-review" not in matched({"has_vision": True}, ["ui-designer"])
      and "design-review" in matched({"has_vision": True}, ["ui-designer", "qa-explorer"]))
entries, _ = ta.select_roles(CAT, {"ui_paths_touched": True, "has_tokens": True}, ["ui-designer"])
check("a role that is already a stage is not repeated", [e["role"] for e in entries] == [], entries)
entries, ids = ta.select_roles(CAT, {"ui_paths_touched": True, "accessibility_in_acceptance": True,
                                     "performance_in_acceptance": True}, [])
check("a disabled role is matched but never emitted",
      "accessibility" in ids and "performance" in ids and not entries, (ids, entries))

print("2. an input that is absent is not a signal")
CHECKED = {"tests_available": True}      # a stated check
d = heuristic(UI_TASK, {"paths": [UI_FILE], **CHECKED})
check("paths without has_tokens: no ui-designer", entry(d, "ui-designer") is None, d["roles"])
d = heuristic(UI_TASK, {"has_tokens": True, **CHECKED})
check("has_tokens without paths: no ui-designer", entry(d, "ui-designer") is None, d["roles"])
d = heuristic(UI_TASK, {"paths": [UI_FILE], "has_tokens": False, **CHECKED})
check("has_tokens false: no ui-designer", entry(d, "ui-designer") is None, d["roles"])
d = heuristic(UI_TASK, {"paths": [UI_FILE], "has_tokens": "yes", "has_preview": 1, **CHECKED})
check("a flag of the wrong type is ignored and named in limitations",
      entry(d, "ui-designer") is None and entry(d, "qa-explorer") is None and any("has_tokens" in l for l in d["limitations"]) and any("has_preview" in l for l in d["limitations"]),
      (d["roles"], d["limitations"]))
d = heuristic(UI_TASK, {"paths": [UI_FILE], "has_tokens": True, "has_token": True, "has_tokenz": True, **CHECKED})
check("an unknown context field is not a signal: only the known flag counts",
      entry(d, "ui-designer") is not None and entry(d, "qa-explorer") is None, d["roles"])
d = heuristic(UI_TASK, {"readiness_gap": ["no_such_gap"], **CHECKED})
check("an unknown readiness gap is not a signal", entry(d, "analyst") is None
      and any("no_such_gap" in l for l in d["limitations"]), (d["roles"], d["limitations"]))
d = heuristic(ONE_LINER)
check("no context at all: roles is an empty list and catalogue_version is there (a default low verifiability adds no analyst)",
      d["roles"] == [] and d["catalogue_version"] == CAT["catalogue_version"], d.get("roles"))

print("3. the request carries paths and flags")
req = ta.validate_request({"task": "x y z", "mode": "heuristic", "context": {
    "paths": ["a/b.vue", "./c/d.css", "a/b.vue", "/etc/passwd", "../up.py", "C:\\x.py", "", 7, "w" * 400],
    "has_tokens": True, "has_preview": False, "onbase_red": True, "readiness_gap": ["no_check", "bogus", "no_check"]}})
inp = req["role_inputs"]
check("paths keep only short relative clean ones, once", inp["paths"] == ["a/b.vue", "c/d.css"], inp.get("paths"))
check("flags and known gap names are kept",
      (inp["has_tokens"], inp["has_preview"], inp["onbase_red"], inp["readiness_gap"]) == (True, False, True, ["no_check"]), inp)
check("the context itself is unchanged by them (the heuristic reads it as before)", "paths" not in req["context"]
      and "has_tokens" not in req["context"], req["context"])
req = ta.validate_request({"task": "x y z", "context": {"paths": ["p%d.py" % i for i in range(ta.MAX_PATHS + 50)]}})
check("the count of paths is bounded", len(req["role_inputs"]["paths"]) == ta.MAX_PATHS, len(req["role_inputs"]["paths"]))
req = ta.validate_request({"task": "x y z", "context": {"language": "python"}})
check("a request without the new fields has no role inputs", not req.get("role_inputs"), req.get("role_inputs"))
cleaned = door_mod._validate_integration({"task": "x y z", "context": {
    "paths": ["a.vue"], "has_tokens": True, "has_preview": True, "onbase_red": False, "readiness_gap": ["no_check"], "junk": 1}})
check("the HTTP door lets the new fields through and still drops the unknown one",
      cleaned["context"] == {"paths": ["a.vue"], "has_tokens": True, "has_preview": True, "onbase_red": False,
                             "readiness_gap": ["no_check"]}, cleaned.get("context"))

print("4. heuristic mode")
d = heuristic(UI_TASK, {"paths": [UI_FILE, "app/service.py"], "has_tokens": True})
e = entry(d, "ui-designer")
check("a UI file in a project with tokens yields ui-designer", e is not None, d["roles"])
check("the reason names the rule and the file", e and "ui-design" in e["reason"] and UI_FILE in e["reason"]
      and "app/service.py" not in e["reason"], e)
check("catalogue_version is carried", d["catalogue_version"] == CAT["catalogue_version"])
d = heuristic(ONE_LINER, {"paths": ["app/service.py"], "has_tokens": True, "has_preview": True, "tests_available": True})
check("a backend one-liner yields no role beyond the stages", d["roles"] == [], d["roles"])
d = heuristic(UI_TASK, {"paths": [UI_FILE], "has_tokens": True, "has_preview": True})
check("a UI file with a preview adds qa-explorer", entry(d, "qa-explorer") is not None, d["roles"])
check("ui-reviewer needs vision, which the request does not carry", entry(d, "ui-reviewer") is None, d["roles"])
d = heuristic("Add session expiry to the login flow", {"paths": ["server/auth/session.py"]})
e = entry(d, "security-reviewer")
check("a security path yields security-reviewer naming the file", e is not None and "server/auth/session.py" in e["reason"], d["roles"])
d = heuristic("Refactor the billing module")
check("a money-flow risk reason yields security-reviewer", entry(d, "security-reviewer") is not None, d["roles"])
check("the general reviewer stage is not repeated beside it", "reviewer" in stage_roles(d) and entry(d, "reviewer") is None, (stage_roles(d), d["roles"]))
d = heuristic("Refactor the billing module", {"tests_available": True})
check("risk >= 4 with a runnable check adds test-designer", entry(d, "test-designer") is not None, d["roles"])
d = heuristic("Refactor the billing module", {"tests_available": False})
check("risk >= 4 without a runnable check does not (that is stage 0)", entry(d, "test-designer") is None, d["roles"])
d = heuristic(UI_TASK, {"readiness_gap": ["no_acceptance"], **CHECKED})
e = entry(d, "analyst")
check("a readiness gap adds analyst, scoped to the orchestrator", e is not None and e.get("scope") == "rig", d["roles"])
d = heuristic("Investigate why the nightly job crashes and fix it", CHECKED)
e = entry(d, "debugger")
check("a debugging task adds debugger before implementer", e is not None and e.get("before") == "implementer", d["roles"])
check("an entry of an unscoped rule carries no scope", e is not None and "scope" not in e, e)
check("the old fields are untouched: stages and analysis are still there",
      d["recommendation"]["stages"] and d["analysis"]["risk"] >= 1 and d["policy_version"] == ta.POLICY_VERSION)

print("5. path classes")
d = heuristic("Rotate the vault keys", {"paths": ["svc/vault/keys.py"]})
check("by default svc/vault is not a security path", entry(d, "security-reviewer") is None, d["roles"])
override = {"roles.security_paths": ["*/vault/*"]}
d = heuristic("Rotate the vault keys", {"paths": ["svc/vault/keys.py"]}, path_classes=override)
check("a deployment's override makes it one", entry(d, "security-reviewer") is not None, d["roles"])
d = heuristic("Add session expiry", {"paths": ["server/auth/session.py"]}, path_classes=override)
check("and replaces the default class, it does not add to it", entry(d, "security-reviewer") is None, d["roles"])
d = heuristic(UI_TASK, {"paths": ["web/app.vue"], "has_tokens": True}, path_classes=override)
check("overriding one class leaves the other on its default", entry(d, "ui-designer") is not None, d["roles"])
d = heuristic(UI_TASK, {"paths": ["web/app.vue"], "has_tokens": True}, path_classes={"roles.ui_paths": "oops"})
check("an override that is not a list of patterns is ignored and named",
      entry(d, "ui-designer") is not None and any("roles.ui_paths" in l for l in d["limitations"]), d["limitations"])

print("6. model mode")
d = model("Restyle the login form", "change", True, {"paths": [UI_FILE], "has_tokens": True, "has_preview": True})
check("roles[] and catalogue_version are in a model document",
      isinstance(d.get("roles"), list) and d.get("catalogue_version") == CAT["catalogue_version"], sorted(d))
check("a UI file with tokens and a preview yields ui-designer and qa-explorer",
      names(d) == ["ui-designer", "qa-explorer"], d["roles"])
check("the reason names the file", UI_FILE in entry(d, "ui-designer")["reason"], d["roles"])
d = model("Why does the job crash", "debug", True, None)
check("debug stage of the model template is not repeated as a role",
      "debugger" in stage_roles(d) and entry(d, "debugger") is None, (stage_roles(d), d["roles"]))
d = model("Fix the crash in the job", "change", True)
check("a plain model document carries an empty roles[]", d["roles"] == [], d["roles"])
d = model("Rework the payment flow", "change", True, {"paths": ["x/payments/charge.py"]})
check("model mode reads the same path classes", entry(d, "security-reviewer") is not None, d["roles"])
d = model("Fix the crash in the job", "change", True)
check("the model's own fixed ratings are not signals: no analyst on its constant verifiability",
      entry(d, "analyst") is None and d["analysis"]["verifiability"] <= 3, (d["roles"], d["analysis"]))
undecided = ta.analyze({"task": "Restyle the login form", "mode": "model",
                        "context": {"paths": [UI_FILE], "has_tokens": True}},
                       transport=Fake({"kind": "change", "writes": True, "difficulty": "normal", "confidence": "low", "reason": "r"}))
check("a task the model could not classify still carries roles[]", isinstance(undecided["roles"], list)
      and undecided["catalogue_version"] == CAT["catalogue_version"], undecided.get("roles"))

print("7. the catalogue is the only source of the rules")
alt = copy.deepcopy(CAT)
alt["rules"] = [{"id": "only-rule", "when_any": [{"has_preview": True}], "add": ["scout"]}]
entries, ids = ta.select_roles(alt, {"has_preview": True, "ui_paths_touched": True, "has_tokens": True}, [])
check("a different catalogue gives different roles with the same facts",
      [e["role"] for e in entries] == ["scout"] and ids == ["only-rule"], (entries, ids))
check("each entry has a role and a reason", all(e["role"] and e["reason"] for e in entries), entries)

print()
if failed:
    print("%d FAILED" % len(failed))
    for claim in failed:
        print("  -", claim)
    sys.exit(1)
print("all passed")
