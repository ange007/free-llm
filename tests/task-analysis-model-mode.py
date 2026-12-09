# -*- coding: utf-8 -*-
"""Task Analysis, `model` mode: code extracts FACTS, the model decides, no answer is a question.

Plain assertions, offline, the classifier is a mock transport: `python3 tests/task-analysis-model-mode.py`.

  1. a Ukrainian research brief "change nothing" -> research, writes false, one researcher
  2. a bug -> debug: debugger, then implementer + tester only when writes
  3. a feature -> change: planner (not when light) -> implementer -> tester -> reviewer
  4. confidence low -> three blocking questions with options, recommended = the model's answer, no writer
  5. classifier failure / invalid output / an extra key / a self-contradiction -> the same questions
  6. context.classification -> used as it stands (classified_by user), no classifier call
  7. more than 10 files -> every stage heavy (named, affected_files, project.files_affected)
  8. planner / reviewer / debugger are never light
  9. heuristic mode is unchanged by the new inputs
  10. determinism (and across PYTHONHASHSEED)
  11. context.project facts: strict, bad values ignored with a note, used in the prompt and the tester hint
  12. no classifier configured -> ClassifierUnavailable; the HTTP door answers 503 CLASSIFIER_UNAVAILABLE
"""
import atexit
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
ETC = tempfile.mkdtemp(prefix="ta-model-etc-")
atexit.register(shutil.rmtree, ETC, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = ETC
for key in list(os.environ):
    if key.startswith("TASK_ANALYSIS_") or key == "LITELLM_MASTER_KEY":
        del os.environ[key]
os.environ["TASK_ANALYSIS_CLASSIFIER_SELECTION"] = "lane"
os.environ["TASK_ANALYSIS_CLASSIFIER_LANE"] = "fast"
os.environ["LITELLM_CONFIG"] = os.path.join(ETC, "config.yaml")     # no `.env` beside it: no gateway key

import task_analysis as ta                                              # noqa: E402
import task_assessment_http as door_mod                                 # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail)[:300] if detail else ""))


class Fake:
    def __init__(self, answer=None, raise_=None):
        self.answer, self.raise_, self.calls, self.messages = answer, raise_, 0, None

    def __call__(self, base, model, messages, params):
        self.calls += 1
        self.messages = messages
        if self.raise_ == "refused":
            raise ConnectionRefusedError("connection refused")
        if self.raise_ == "timeout":
            raise ta._ClassifierTimeout()
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


def verdict(kind, writes, difficulty="normal", confidence="high", reason="r", **extra):
    return dict({"kind": kind, "writes": writes, "difficulty": difficulty, "confidence": confidence,
                 "reason": reason}, **extra)


def run(task, fake, context=None, mode="model"):
    payload = {"task": task, "mode": mode}
    if context is not None:
        payload["context"] = context
    return ta.analyze(payload, transport=fake)


def roles(document):
    return [s["role"] for s in document["recommendation"]["stages"]]


def diffs(document):
    return {s["id"]: s["difficulty"] for s in document["recommendation"]["stages"]}


def blocking(document):
    return [q for q in document["missing_information"] if q.get("blocking") is True]


UK_RESEARCH = "Дослідити, як працює черга завдань у модулі queue.py, і описати це. Нічого не змінювати."

print("1. a Ukrainian research brief")
f = Fake(verdict("research", False, "normal", reason="asks to investigate, forbids changes"))
d = run(UK_RESEARCH, f)
check("kind research, writes false, classified by the model", (d["task"]["kind"], d["task"]["writes"], d["task"]["classified_by"]) == ("research", False, "model"))
check("one researcher stage", roles(d) == ["researcher"], roles(d))
check("confidence and reason are reported", d["task"]["confidence"] == "high" and d["task"]["reason"])
check("no blocking question", blocking(d) == [])
check("analysis_mode model, llm_used true, no fallback",
      d["metadata"]["analysis_mode"] == "model" and d["metadata"]["llm_used"] is True and d["metadata"]["fallback_used"] is False)
check("the prompt carries the brief as written and the facts, no word-list reading",
      UK_RESEARCH in f.messages[1]["content"] and "files: 1 (named_in_brief)" in f.messages[1]["content"]
      and "task_type" not in f.messages[1]["content"])

print("2. a bug")
d = run("Падає тест test_queue.py: IndexError у queue.py при порожній черзі. Виправ.", Fake(verdict("debug", True)))
check("debug with writes: debugger, implementer, tester", roles(d) == ["debugger", "implementer", "tester"], roles(d))
check("fix depends on the diagnosis, verification on the fix",
      [s["depends_on"] for s in d["recommendation"]["stages"]] == [[], ["diagnosis"], ["fix"]])
d = run("Чому падає черга? Лише знайди причину.", Fake(verdict("debug", False)))
check("debug read-only: the debugger only", roles(d) == ["debugger"], roles(d))

print("3. a feature")
d = run("Додай підтримку пріоритетів у чергу.", Fake(verdict("change", True, "normal")))
check("change: planner, implementer, tester, reviewer", roles(d) == ["planner", "implementer", "tester", "reviewer"], roles(d))
d = run("Виправ одруківку в заголовку.", Fake(verdict("change", True, "light")))
check("light change: no planner", roles(d) == ["implementer", "tester", "reviewer"], roles(d))
check("light: implementer and tester stay light, the reviewer is normal",
      diffs(d) == {"implementation": "light", "validation": "light", "review": "normal"}, diffs(d))
d = run("Підготуй план міграції.", Fake(verdict("plan", False)))
check("plan: one planner", roles(d) == ["planner"], roles(d))
d = run("Перевір цей diff.", Fake(verdict("review", False)))
check("review: one reviewer", roles(d) == ["reviewer"], roles(d))

print("4. confidence low asks, it does not guess")
f = Fake(verdict("change", True, "heavy", confidence="low", reason="unclear whether files change"))
d = run("щось зробити з чергою", f)
qs = blocking(d)
check("three blocking questions", [q["header"] for q in qs] == ["Task kind", "Change files", "Difficulty"], d["missing_information"])
check("kind has 5 options", [o["label"] for o in qs[0]["options"]] == list(ta.CLASSIFY_KINDS))
check("every header is at most 30 chars and every option has label and description",
      all(len(q["header"]) <= 30 and all(o["label"] and o["description"] for o in q["options"]) for q in qs))
check("recommended is the model's low-confidence answer", (qs[0]["recommended"], qs[1]["recommended"], qs[2]["recommended"]) == ("change", "yes", "heavy"))
check("every recommended is the label of an option", all(q["recommended"] in [o["label"] for o in q["options"]] for q in qs))
check("no write stage, one read-only placeholder", roles(d) == ["researcher"] and d["recommendation"]["stages"][0]["id"] == "await-classification")
check("task is undecided and says so", d["task"]["kind"] is None and d["task"]["writes"] is None
      and d["task"]["needs_input"] is True and d["task"]["confidence"] == "low" and d["task"]["suggested"]["kind"] == "change")
check("the document still validates the stage shape", all(s["role"] in ta.STAGE_ROLES and s["difficulty"] in ta.DIFFICULTIES
                                                          for s in d["recommendation"]["stages"]))

print("5. a classifier that failed, or answered badly")
bad = [("refused", Fake(raise_="refused")), ("timeout", Fake(raise_="timeout")),
       ("not json", Fake("I think it is research")),
       ("an extra key", Fake(dict(verdict("research", False), task_type="coding"))),
       ("a string for writes", Fake(dict(verdict("research", False), writes="false"))),
       ("a missing key", Fake({"kind": "research", "writes": False})),
       ("an unknown kind", Fake(verdict("coding", False))),
       ("a contradiction (change that writes nothing)", Fake(verdict("change", False)))]
for name, fk in bad:
    d = run("щось", fk)
    ok = len(blocking(d)) == 3 and roles(d) == ["researcher"] and d["task"]["needs_input"] is True
    check("%s -> questions, no guess" % name, ok, d["limitations"])
d = run("щось", Fake(raise_="refused"))
check("a failure has no recommendation and says why", all(q["recommended"] is None for q in blocking(d))
      and any("no classification was made" in l for l in d["limitations"]))
check("a fenced answer is accepted", run("x", Fake("```json\n" + json.dumps(verdict("research", False)) + "\n```"))["task"]["kind"] == "research")

print("6. the user's answers come back as context.classification")
f = Fake(verdict("research", False))
d = run("щось", f, context={"classification": {"kind": "change", "writes": True, "difficulty": "heavy"}})
check("no classifier call", f.calls == 0)
check("used as it stands, classified by the user", (d["task"]["kind"], d["task"]["writes"], d["task"]["classified_by"]) == ("change", True, "user"))
check("heavy planner chain", roles(d) == ["planner", "implementer", "tester", "reviewer"] and set(diffs(d).values()) == {"heavy"}, diffs(d))
check("llm_used false, no classifier named", d["metadata"]["llm_used"] is False and d["metadata"]["classifier_lane"] is None)
for kind in ("research", "review", "plan"):
    d = run("щось", Fake(), context={"classification": {"kind": kind, "writes": True, "difficulty": "light"}})
    check("%s that may write is valid, decided by the user, one read-only stage" % kind,
          (d["task"]["kind"], d["task"]["writes"], d["task"]["classified_by"], d["task"]["needs_input"]) == (kind, True, "user", False) and len(roles(d)) == 1, roles(d))
d = run("щось", Fake(verdict("research", True)))
check("a classifier that says research with writes true is a decision", (d["task"]["kind"], d["task"]["writes"], d["task"]["needs_input"]) == ("research", True, False))
for bad_cls in ({"kind": "change", "writes": "yes", "difficulty": "light"}, {"kind": "x", "writes": True, "difficulty": "light"},
                {"kind": "change", "writes": False, "difficulty": "light"},
                {"kind": "change", "writes": True}, "change"):
    try:
        run("щось", Fake(), context={"classification": bad_cls})
        check("a bad classification is refused: %r" % (bad_cls,), False)
    except ta.InputError:
        check("a bad classification is refused: %r" % (bad_cls,), True)

print("7. more than 10 files is heavy")
files = " ".join("src/m%d.py" % i for i in range(12))
d = run("Онови імпорти у " + files, Fake(verdict("change", True, "light")))
check("12 named files: every stage heavy", set(diffs(d).values()) == {"heavy"} and "many_files" in d["signals"], diffs(d))
d = run("Онови імпорти", Fake(verdict("change", True, "light")), context={"affected_files": 30})
check("affected_files 30: heavy", set(diffs(d).values()) == {"heavy"})
d = run("Онови імпорти", Fake(verdict("change", True, "light")), context={"project": {"files_affected": 11}})
check("project.files_affected 11: heavy", set(diffs(d).values()) == {"heavy"})
d = run("Онови імпорти", Fake(verdict("change", True, "light")), context={"affected_files": 2, "project": {"files_affected": 99}})
check("affected_files wins over project.files_affected", "heavy" not in diffs(d).values(), diffs(d))
d = run("Онови імпорти у a.py і b.py", Fake(verdict("change", True, "normal")))
check("two files: no heavy", "heavy" not in diffs(d).values())

print("7b. blocking questions carry machine ids and option values; free-text answers go to the classifier")
d = run("щось зробити з чергою", Fake(verdict("change", True, "heavy", confidence="low")))
qs = blocking(d)
check("the three questions have the stable ids kind, writes, difficulty", [q.get("id") for q in qs] == ["kind", "writes", "difficulty"], qs)
check("kind option values are the kind names", [o["value"] for o in qs[0]["options"]] == list(ta.CLASSIFY_KINDS))
check("writes option values are real booleans", [(o["label"], o["value"]) for o in qs[1]["options"]] == [("yes", True), ("no", False)])
check("difficulty option values are the difficulty names", [o["value"] for o in qs[2]["options"]] == ["light", "normal", "heavy"])
for text in ("зроби це, але нічого не ламай", "сделай это, ничего не удаляй", "fix це please"):
    f = Fake(verdict("change", True, "normal"))
    d = run("щось зробити з чергою", f, context={"classification_notes": [
        {"field": "kind", "answer": text, "value": None}, {"field": "writes", "answer": text, "value": None}]})
    user = f.messages[1]["content"]
    check("free text %r reaches the classifier prompt as data, once" % text, user.count(text) == 1 and "kind, writes: <<<" in user, user)
    check("the classifier decides after a free-text answer (%r)" % text, (d["task"]["kind"], d["task"]["classified_by"]) == ("change", "model"))
f = Fake(verdict("research", False, "light"))
d = run("щось", f, context={"classification_notes": [{"field": "writes", "answer": "yes", "value": True}]})
check("an offered option's value sticks over the classifier's own answer", d["task"]["writes"] is True and d["task"]["kind"] == "research")
f = Fake(verdict("change", True))
d = run("щось", f, context={"classification_notes": [{"field": "writes", "answer": "no", "value": False}]})
check("a sticking value that contradicts the kind is no decision: the questions come back", d["task"]["needs_input"] is True and len(blocking(d)) == 3)
f = Fake(verdict("research", False))
run("щось", f, context={"classification_notes": []})
check("no notes: the prompt has no answers block", "answered in their own words" not in f.messages[1]["content"])
f = Fake(verdict("research", False))
run("щось", f, context={"classification": {"kind": "plan", "writes": False, "difficulty": "light"},
                         "classification_notes": [{"field": "kind", "answer": "x", "value": None}]})
check("a given classification wins over notes and no classifier is called", f.calls == 0)
for bad_notes in ("text", [{"field": "kind", "answer": "", "value": None}], [{"field": "color", "answer": "x", "value": None}],
                  [{"field": "kind", "answer": "x", "value": "coding"}], [{"field": "writes", "answer": "x", "value": "yes"}],
                  [{"field": "kind", "answer": "a", "value": None}, {"field": "kind", "answer": "b", "value": None}],
                  [{"field": "kind", "answer": "a", "value": None}] * 4, ["x"]):
    try:
        run("щось", Fake(verdict("research", False)), context={"classification_notes": bad_notes})
        check("bad classification_notes are refused: %r" % (bad_notes,), False)
    except ta.InputError:
        check("bad classification_notes are refused: %r" % (bad_notes,), True)
long_note = run("щось", Fake(verdict("research", False)), context={"classification_notes": [{"field": "kind", "answer": "я" * 900, "value": None}]})
check("a long free-text answer is clipped, not refused", long_note["task"]["kind"] == "research")
f = Fake(verdict("research", False))
run("щось", f, context={"classification_notes": [{"field": "kind", "answer": "я" * 900, "value": None}]})
check("the clipped answer is at most 500 characters in the prompt", f.messages[1]["content"].count("я") == 500)
base_h = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic"})
with_notes = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic", "context": {"classification_notes": "garbage"}})
check("heuristic mode ignores classification_notes (not validated, same document)", json.dumps(base_h, sort_keys=True) == json.dumps(with_notes, sort_keys=True))
door4 = door_mod.Door(token="t", analyzer=lambda p: ta.analyze(p, transport=Fake(verdict("change", True))))
status, code, message, body = door4.analyze_bounded(door_mod._validate_integration(
    {"task": "щось", "mode": "model", "context": {"classification_notes": [{"field": "kind", "answer": "fix це", "value": None}]}}), 20)
check("the door passes classification_notes through (200)", status == 200 and json.loads(body)["task"]["kind"] == "change", (status, code, message))
status, code, message, body = door4.analyze_bounded(door_mod._validate_integration(
    {"task": "щось", "mode": "model", "context": {"classification_notes": [{"field": "nope", "answer": "x", "value": None}]}}), 20)
check("the door answers 400 for a bad note", status == 400, (status, code))
door5 = door_mod.Door(token="t")
status, code, message, body = door5.analyze_bounded(door_mod._validate_integration(
    {"task": "щось", "mode": "model", "context": {"classification_notes": [{"field": "kind", "answer": "fix це", "value": None}]}}), 20)
check("free text with no classifier on the host: 503 CLASSIFIER_UNAVAILABLE (the caller re-asks)", (status, code) == (503, "CLASSIFIER_UNAVAILABLE"), (status, code))

print("8. planner, reviewer and debugger are never light")
for kind, writes in (("plan", False), ("review", False), ("debug", True), ("change", True)):
    d = run("щось", Fake(verdict(kind, writes, "light")))
    check("%s light: planner/reviewer/debugger >= normal" % kind,
          all(s["difficulty"] != "light" for s in d["recommendation"]["stages"] if s["role"] in ("planner", "reviewer", "debugger")))

print("9. heuristic mode ignores the new inputs")
base = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic"})
extra = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic",
                    "context": None})
withp = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic"})
check("same document twice", json.dumps(base, sort_keys=True) == json.dumps(withp, sort_keys=True))
ctx = {"affected_files": 2}
a1 = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic", "context": dict(ctx)})
a2 = ta.analyze({"task": "Fix the failing test in queue.py", "mode": "heuristic",
                 "context": dict(ctx, classification={"kind": "research", "writes": False, "difficulty": "light"},
                                 project={"files_affected": 99, "test_harness": ["pytest"]})})
check("classification and project change nothing in heuristic mode", json.dumps(a1, sort_keys=True) == json.dumps(a2, sort_keys=True))
for ignored_mode in ("heuristic", "auto"):
    bad = ta.analyze({"task": "Fix the failing test in queue.py", "mode": ignored_mode,
                      "context": dict(ctx, classification={"kind": "nonsense", "writes": "yes", "difficulty": 7})})
    good = ta.analyze({"task": "Fix the failing test in queue.py", "mode": ignored_mode, "context": dict(ctx)})
    check("an invalid context.classification is ignored in mode %s (no 400, same document)" % ignored_mode,
          json.dumps(bad, sort_keys=True) == json.dumps(good, sort_keys=True))
check("heuristic never sets task.kind", "task" not in a1 and a1["metadata"]["analysis_mode"] == "heuristic")
check("MODES lists model", "model" in ta.MODES and ta.MODES[:3] == ("heuristic", "llm", "auto"))

print("10. determinism")
doc1 = json.dumps(run(UK_RESEARCH, Fake(verdict("research", False))), sort_keys=True)
doc2 = json.dumps(run(UK_RESEARCH, Fake(verdict("research", False))), sort_keys=True)
check("same input and answer, same document", doc1 == doc2)
snippet = (
    "import json,sys,os\n"
    "sys.path[:0]=[%r,%r]\n"
    "os.environ['FREE_LLM_ETC']=%r\n"
    "import task_analysis as ta\n"
    "t=lambda *a: json.dumps({'kind':'change','writes':True,'difficulty':'normal','confidence':'high','reason':'r'})\n"
    "d=ta.analyze({'task':'Додай src/a.py src/b.py src/c.py','mode':'model','context':{'project':{'languages':['py','js','ts'],'test_harness':['pytest','make-check']}}},transport=t)\n"
    "print(json.dumps(d,sort_keys=True))\n") % (os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm"), ETC)
outs = set()
for seed in ("0", "1", "42"):
    env = dict(os.environ, PYTHONHASHSEED=seed)
    outs.add(subprocess.run([sys.executable, "-c", snippet], env=env, capture_output=True, text=True).stdout)
check("byte-identical under three PYTHONHASHSEED values", len(outs) == 1 and "kind" in list(outs)[0])

print("11. context.project facts")
f = Fake(verdict("change", True, "normal"))
proj = {"files_total": 480, "files_affected": 4, "languages": ["Python", "js"], "test_harness": ["pytest", "make-check"],
        "commits_recent": 37, "repo_size_kb": 5120, "has_ci": True, "unknown_key": "ignored"}
d = run("Додай пріоритети", f, context={"project": proj})
prompt = f.messages[1]["content"]
check("the facts are in the prompt", all(x in prompt for x in ("project files_total: 480", "project languages: js, python",
                                                              "project test_harness: make-check, pytest", "project has_ci: yes",
                                                              "project commits_recent: 37")))
check("the facts are echoed in task.project_facts, unknown keys dropped",
      d["task"]["project_facts"]["files_total"] == 480 and "unknown_key" not in d["task"]["project_facts"]
      and d["task"]["project_facts"]["languages"] == ["js", "python"])
check("the tester's validation names the harness", "make-check, pytest" in [s for s in d["recommendation"]["stages"] if s["role"] == "tester"][0]["validation"])
check("tests are known from the harness: no `coverage unknown` finding",
      not any(x["type"] == "testing_gap" and x["basis"] == "unknown" for x in d["findings"]))
d = run("Додай пріоритети", Fake(verdict("change", True, "normal")), context={"project": {"test_harness": []}})
check("an empty harness is a fact: the document says so",
      "no test harness" in [s for s in d["recommendation"]["stages"] if s["role"] == "tester"][0]["validation"]
      and any(x["type"] == "testing_gap" and x["basis"] == "observed" for x in d["findings"]))
d = run("Додай пріоритети", Fake(verdict("change", True, "normal")), context={"project": {"files_total": -1, "languages": "py", "test_harness": ["a b"],
                                                                                         "has_ci": "yes", "commits_recent": True, "repo_size_kb": 1.5,
                                                                                         "files_affected": 10 ** 9}})
check("bad values are ignored with a note, never a failure",
      d["task"].get("project_facts") is None and sum("ignored" in l for l in d["limitations"]) == 7 and d["task"]["kind"] == "change", d["limitations"])
d = run("Додай пріоритети", Fake(verdict("change", True, "normal")), context={"project": "big"})
check("a project that is not an object is a note", any("not an object" in l for l in d["limitations"]))
check("more than 8 list items is ignored", ta.project_facts({"languages": ["a%d" % i for i in range(9)]})[0] == {})

print("12. no classifier configured, and the door")
try:
    ta.analyze({"task": "щось", "mode": "model"})
    check("no gateway key and no transport -> ClassifierUnavailable", False)
except ta.ClassifierUnavailable:
    check("no gateway key and no transport -> ClassifierUnavailable", True)
try:
    ta.analyze({"task": "щось", "mode": "model", "classifier": {"selection": "model"}}, transport=Fake(verdict("research", False)))
    check("a bad request-level classifier override is the caller's fault (InputError -> 400)", False)
except ta.InputError:
    check("a bad request-level classifier override is the caller's fault (InputError -> 400)", True)
except ta.ClassifierUnavailable:
    check("a bad request-level classifier override is the caller's fault (InputError -> 400)", False, "got 503-class error")
# the same override changes nothing when the host itself has no classifier at all: still 503
saved_lane = os.environ.pop("TASK_ANALYSIS_CLASSIFIER_LANE")
os.environ["TASK_ANALYSIS_CLASSIFIER_SELECTION"] = "model"
try:
    ta.analyze({"task": "щось", "mode": "model", "classifier": {"selection": "model"}}, transport=Fake(verdict("research", False)))
    check("host without any classifier + override -> still ClassifierUnavailable", False)
except ta.ClassifierUnavailable:
    check("host without any classifier + override -> still ClassifierUnavailable", True)
except ta.InputError:
    check("host without any classifier + override -> still ClassifierUnavailable", False, "got InputError")
finally:
    os.environ["TASK_ANALYSIS_CLASSIFIER_SELECTION"] = "lane"
    os.environ["TASK_ANALYSIS_CLASSIFIER_LANE"] = saved_lane
f = Fake(verdict("research", False))
ta.analyze({"task": "щось", "mode": "model", "context": {"classification": {"kind": "plan", "writes": False, "difficulty": "light"}}})
check("a given classification needs no classifier at all (no 503)", True)
door = door_mod.Door(token="t")
status, code, message, body = door.analyze_bounded(door_mod._validate_integration({"task": "щось", "mode": "model"}), 20)
check("the door answers 503 CLASSIFIER_UNAVAILABLE", (status, code) == (503, "CLASSIFIER_UNAVAILABLE") and message, (status, code, message))
door2 = door_mod.Door(token="t")
status, code, message, body = door2.analyze_bounded(door_mod._validate_integration(
    {"task": "щось", "mode": "model", "context": {"classification": {"kind": "plan", "writes": False, "difficulty": "light"}}}), 20)
check("the door passes context.classification through (200, classified by the user)",
      status == 200 and json.loads(body)["task"]["classified_by"] == "user", (status, code, message))
door3 = door_mod.Door(token="t", analyzer=lambda p: ta.analyze(p, transport=Fake(verdict("research", False))))
status, code, message, body = door3.analyze_bounded(door_mod._validate_integration({"task": UK_RESEARCH, "mode": "model"}), 20)
check("the door serves mode model (200)", status == 200 and json.loads(body)["task"]["kind"] == "research")
status, code, message, body = door3.analyze_bounded(door_mod._validate_integration(
    {"task": "щось", "mode": "model", "context": {"classification": {"kind": "change", "writes": False, "difficulty": "light"}}}), 20)
check("a contradicting classification is a 400", status == 400, (status, code))
try:
    door_mod._validate_integration({"task": "x", "mode": "bogus"})
    check("an unknown mode is refused", False)
except ValueError as err:
    check("an unknown mode is refused and the message lists model", "model" in str(err))

print()
if failed:
    print("FAILED %d: %s" % (len(failed), "; ".join(failed)))
    sys.exit(1)
print("all checks passed")
