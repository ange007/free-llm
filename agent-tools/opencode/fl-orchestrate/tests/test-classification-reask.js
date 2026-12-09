// The classification questions must not loop. The user's "change files" answer is their intent and sticks. research, review and
// plan may write (a confirming test, a probe script, the report or plan file), so only "change" without writes contradicts
// itself: then only the kind is asked again, narrowed to the kinds that fit. A free-text answer is never read by words: it goes
// to the classifier, and when the classifier is unavailable its question comes back with its options. A coordinator that
// translated the questions in the native question tool still has its answers matched (by position, not by words).
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { compatibleKindQuestion } from "../questions.js";
import { ERR, classificationConflict } from "../contracts.js";
import { assessmentDocument } from "./assessment-fixture.js";

const root = mkdtempSync(join(tmpdir(), "fl-classification-reask-"));
const managers = [];
let child = 0;
let treeN = 0;
const mkTree = () => {
  const t = join(root, `t${++treeN}`);
  mkdirSync(t);
  execFileSync("git", ["init", t], { stdio: "ignore" });
  writeFileSync(join(t, "README.md"), "fixture");
  return t;
};
const lane = () => ({ priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 });
const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(), lanes: { plan: lane(), code: lane(), review: lane() } };
const config = { schemaVersion: 1, enabled: true, generation: { providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review" }, researchers: { enabled: false } } };

// The owner's real questions (2026-11-22): five kinds, recommended research / no / light.
const KIND_OPTIONS = ["research", "review", "plan", "debug", "change"].map((label) => ({ label, value: label, description: `${label} task` }));
const QUESTIONS = [
  { id: "kind", question: "What kind of task is this?", header: "Task kind", blocking: true, options: KIND_OPTIONS, recommended: "research" },
  { id: "writes", question: "Should this task change files?", header: "Change files", blocking: true, options: [{ label: "yes", value: true, description: "edit files" }, { label: "no", value: false, description: "read-only" }], recommended: "no" },
  { id: "difficulty", question: "How difficult is it?", header: "Difficulty", blocking: true, options: [{ label: "light", value: "light" }, { label: "normal", value: "normal" }, { label: "heavy", value: "heavy" }], recommended: "light" },
];
const stage = [{ id: "s1", role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "free", depends_on: [] }];
const needsInputDoc = () => ({
  ...assessmentDocument([{ id: "await-classification", role: "researcher", purpose: "await", recommended_lane: "plan", model_tier: "free", depends_on: [] }]),
  task: { kind: null, writes: null, difficulty: null, classified_by: null, confidence: null, reason: "classifier unsure", needs_input: true },
  missing_information: QUESTIONS,
});
const decidedDoc = (task) => ({ ...assessmentDocument(stage), task: { difficulty: "normal", classified_by: "user", confidence: null, reason: "r", needs_input: false, ...task } });
const ok = (doc) => ({ ok: true, doc, diagnostics: {} });
const labels = (q) => q.options.map((o) => o.label).sort();
const unavailable = { ok: false, degraded: true, code: ERR.CLASSIFIER_UNAVAILABLE, message: "assessment error (HTTP 503)", diagnostics: {} };

function make(replies) {
  const calls = [];
  const chat = [];
  let current = { parent: "user0", text: "" };
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async () => ({ id: `c-child-${++child}` }),
    prompt: async (input) => {
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["project"], steps: ["inspect"], acceptance: ["verified"] };
      return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID, cost: 0 }, parts: chat.map((part) => ({ ...part, sessionID })) }],
    diff: async () => [], abort: async () => true, confirmStopped: async () => true,
  } };
  let n = 0;
  const assessment = { assess: async (request) => { calls.push(request); return replies[Math.min(n++, replies.length - 1)]; } };
  const tree = mkTree();
  const manager = new RunManager({ store: false, directory: tree, worktree: tree, config, capabilitySnapshot: snapshot, assessment,
    client: { session: { message: async ({ path }) => path.messageID === "assistant"
      ? { info: { parentID: current.parent, agent: "fl-coordinator" } }
      : { info: { agent: "fl-coordinator" }, parts: [{ type: "text", text: current.text }] } } },
    v2client: v2 });
  managers.push(manager);
  let said = 0;
  const say = (text) => { current = { parent: `user${++said + 100}`, text: text === "do the thing" ? "Go ahead" : text }; return { sessionID: "c-chat", messageID: "assistant", agent: "fl-coordinator" }; };
  // The coordinator calls the native question tool with `questions`; the user's `answers` come back (one array per question).
  let callSeq = 0;
  const toolAnswer = (questions, answers) => {
    chat.push({ type: "tool", tool: "question", callID: `call-${++callSeq}`, state: { status: "completed", time: { start: Date.now() + 50 }, input: { questions }, metadata: { answers } } });
    return manager.answer(say(""), {});
  };
  return { manager, calls, say, toolAnswer, run: () => [...manager.runs.values()].at(-1) };
}
const asTool = (questions) => questions.map((q) => ({ question: q.question, header: q.header, options: q.options }));

const TRANSLATED = [
  { question: "Який це вид завдання?", header: "Тип завдання", options: ["дослідження", "рев'ю", "план", "налагодження", "зміна"].map((label) => ({ label })) },
  { question: "Чи потрібно змінювати файли?", header: "Змінювати файли", options: [{ label: "Так" }, { label: "Ні" }] },
  { question: "Наскільки це складно?", header: "Складність", options: [{ label: "легка" }, { label: "звичайна" }, { label: "важка" }] },
];
const researchDoc = (writes) => decidedDoc({ kind: "research", writes, difficulty: "light" });

try {
  // ---- contracts: only "change" without writes contradicts itself
  for (const kind of ["research", "review", "plan", "debug"]) assert.equal(classificationConflict({ kind, writes: true }), null, kind);
  assert.match(classificationConflict({ kind: "change", writes: false }), /contradicts/);

  // ---- the owner's run (2026-11-22): research + "change files: yes" is accepted at once, as a write run with a writing stage
  {
    const m = make([ok(needsInputDoc()), ok(researchDoc(true))]);
    const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    assert.equal(first.metadata.state, "awaiting_answer", first.output);
    await m.toolAnswer(asTool(first.metadata.questions), [["research (Recommended)"], ["yes"], ["light"]]);
    assert.equal(m.calls.length, 2, "the door is asked with the answers at once");
    assert.deepEqual(m.calls[1].context.classification, { kind: "research", writes: true, difficulty: "light" });
    const run = m.run();
    assert.equal(run.classificationReasks ?? 0, 0, "no re-ask");
    assert.equal(run.mode, "write", "a plain message with task.writes true is a write run");
    const writer = run.stages.find((s) => s.role === "implementer");
    assert.ok(writer, "a writing stage is planned after the research stage");
    assert.deepEqual(writer.depends_on, ["s1"]);
    assert.equal(writer.optionalWrites, true);
    assert.match(writer.purpose, /tests or probe scripts/);
    assert.equal(run.stages.find((s) => s.id === "s1").role, "planner", "the research stage itself is untouched");
    assert.ok(run.stages.some((s) => s.role === "tester") && run.stages.some((s) => s.role === "reviewer"), "the writing stage gets its tester and reviewer");
  }
  {
    // review and plan too; a read run (writes false) gets no writing stage
    for (const kind of ["review", "plan"]) {
      const m = make([ok(needsInputDoc()), ok(decidedDoc({ kind, writes: true, difficulty: "light" }))]);
      const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
      await m.toolAnswer(asTool(first.metadata.questions), [[kind], ["yes"], ["light"]]);
      assert.ok(m.run().stages.some((s) => s.role === "implementer" && s.optionalWrites), `${kind} + writes: a writing stage`);
    }
    const m = make([ok(needsInputDoc()), ok(researchDoc(false))]);
    const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    await m.toolAnswer(asTool(first.metadata.questions), [["research"], ["no"], ["light"]]);
    assert.equal(m.run().mode, "read");
    assert.ok(!m.run().stages.some((s) => s.role === "implementer"), "read-only research has no writing stage");
  }

  // ---- change + "change files: no": the writes answer sticks, only the kind is asked again, with compatible options
  {
    const m = make([ok(needsInputDoc()), ok(decidedDoc({ kind: "debug", writes: false, difficulty: "light" }))]);
    const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    const again = await m.toolAnswer(asTool(first.metadata.questions), [["change"], ["no"], ["light"]]);
    assert.equal(again.metadata.state, "awaiting_answer", again.output);
    assert.equal(m.calls.length, 1, "the contradicting pair is not sent to the door");
    assert.equal(m.run().classificationPartial.writes, false, "the writes answer sticks");
    const open = again.metadata.questions;
    assert.deepEqual(open.map((q) => q.header), ["Task kind"], "only the kind is asked again");
    assert.deepEqual(labels(open[0]), ["debug", "plan", "research", "review"], "only the kinds that do not change files");
    assert.equal(open[0].recommended, "research");
    assert.match(open[0].question, /Asked again: you said the task must not change files/, "the question says why");
    const done = await m.toolAnswer(asTool(open), [["debug"]]);
    assert.equal(done.metadata.state, "done", done.output);
    assert.deepEqual(m.calls[1].context.classification, { kind: "debug", writes: false, difficulty: "light" });
    assert.equal(m.run().classificationReasks, 1, "exactly one re-ask for this scenario");
  }

  // ---- free text is never read by words: it goes to the classifier; with no classifier the question comes back with its options
  {
    const m = make([ok(needsInputDoc()), unavailable, ok(researchDoc(false))]);
    await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    const out = await m.manager.start(m.say("так, треба змінювати файли"), { op: "start", task: "так, треба змінювати файли" });
    assert.equal(m.calls.length, 2, "the free text was sent to the classifier");
    assert.equal(m.calls[1].context.classification, undefined);
    assert.equal(m.calls[1].context.classification_notes[1].answer, "так, треба змінювати файли");
    assert.equal(out.metadata.state, "awaiting_answer", out.output);
    assert.deepEqual(out.metadata.questions.map((q) => q.field), ["kind", "writes", "difficulty"], "every free-text field is unresolved and asked again");
    assert.deepEqual(labels(out.metadata.questions[1]), ["no", "yes"], "with its options");
    assert.deepEqual(m.run().classificationNotes, {}, "the unread text is dropped");
    const done = await m.toolAnswer(asTool(out.metadata.questions), [["research"], ["no"], ["light"]]);
    assert.equal(done.metadata.state, "done", done.output);
    assert.deepEqual(m.calls[2].context.classification, { kind: "research", writes: false, difficulty: "light" });
    assert.equal(m.run().mode, "read");
  }
  {
    // a field answered with an option sticks while only the free-text field is asked again
    const m = make([ok(needsInputDoc()), unavailable, ok(decidedDoc({ kind: "review", writes: false, difficulty: "light" }))]);
    const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    const again = await m.toolAnswer(asTool(first.metadata.questions), [["review"], ["нічого не чіпай, лише подивись"], ["light"]]);
    assert.deepEqual(m.calls[1].context.classification_notes, [
      { field: "kind", answer: "review", value: "review" }, { field: "writes", answer: "нічого не чіпай, лише подивись", value: null }, { field: "difficulty", answer: "light", value: "light" }]);
    assert.equal(again.metadata.state, "awaiting_answer", again.output);
    assert.deepEqual(again.metadata.questions.map((q) => q.field), ["writes"], "only the free-text field comes back");
    assert.deepEqual(m.run().classificationPartial, { kind: "review", difficulty: "light" }, "the option answers are kept");
    const done = await m.toolAnswer(asTool(again.metadata.questions), [["no"]]);
    assert.equal(done.metadata.state, "done", done.output);
    assert.deepEqual(m.calls[2].context.classification, { kind: "review", writes: false, difficulty: "light" });
  }
  {
    // the classifier is unavailable again and again: the re-asks are bounded
    const m = make([ok(needsInputDoc()), unavailable]);
    await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    let out = await m.manager.start(m.say("fix це please"), { op: "start", task: "fix це please" });
    for (let i = 0; i < 6 && out.metadata.state === "awaiting_answer"; i++) out = await m.manager.start(m.say("fix це please"), { op: "start", task: "fix це please" });
    assert.equal(out.metadata.state, "blocked", out.output);
  }
  {
    // a door 400 on a classification built from options is reported as a conflict and re-asked
    const m = make([ok(needsInputDoc()), { ok: false, degraded: true, code: ERR.INVALID_REQUEST, message: "assessment error (HTTP 400)", diagnostics: {} }]);
    const first = await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    const out = await m.toolAnswer(asTool(first.metadata.questions), [["research"], ["no"], ["heavy"]]);
    assert.equal(out.metadata.state, "awaiting_answer", out.output);
    assert.ok(!/assessment unavailable/.test(out.output));
    assert.match(out.output, /classification is not settled/);
    assert.deepEqual(out.metadata.questions.map((q) => q.header).sort(), ["Change files", "Task kind"]);
  }

  // ---- the coordinator translated the questions, headers and labels in the native tool: the answers still count
  {
    const m = make([ok(needsInputDoc()), ok(researchDoc(true))]);
    await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    await m.toolAnswer(TRANSLATED, [["дослідження"], ["Так"], ["легка"]]);
    assert.deepEqual(m.calls[1]?.context.classification, { kind: "research", writes: true, difficulty: "light" });
  }
  {
    // translated conflict: translated "change" + "Ні" -> only the kind comes back, and its translated re-ask is matched too
    const m = make([ok(needsInputDoc()), ok(decidedDoc({ kind: "debug", writes: false, difficulty: "light" }))]);
    await m.manager.start(m.say("do the thing"), { op: "start", task: "do the thing" });
    const again = await m.toolAnswer(TRANSLATED, [["зміна"], ["Ні"], ["легка"]]);
    assert.deepEqual(again.metadata.questions.map((q) => q.header), ["Task kind"], again.output);
    const reasked = [{ question: "Який це вид завдання? Запитано знову.", header: "Тип завдання", options: ["дослідження", "рев'ю", "план", "налагодження"].map((label) => ({ label })) }];
    const done = await m.toolAnswer(reasked, [["налагодження"]]);
    assert.equal(done.metadata.state, "done", done.output);
    assert.deepEqual(m.calls[1].context.classification, { kind: "debug", writes: false, difficulty: "light" });
    assert.equal(m.run().classificationReasks, 1);
  }

  // ---- the narrowed question: the assessment's own compatible recommendation is kept; "writes yes" changes nothing
  {
    assert.equal(compatibleKindQuestion({ ...QUESTIONS[0], recommended: "debug" }, false).recommended, "debug");
    assert.equal(compatibleKindQuestion({ ...QUESTIONS[0], recommended: "change" }, false).recommended, "research", "an incompatible recommendation is replaced");
    assert.equal(compatibleKindQuestion(QUESTIONS[0], true), QUESTIONS[0]);
    assert.equal(compatibleKindQuestion({ ...QUESTIONS[0], options: [] }, false).options.length, 4, "no usable options: the compatible kinds are offered");
    assert.ok(compatibleKindQuestion(QUESTIONS[0], false).question.length <= 400);
  }
  console.log("all classification re-ask tests passed");
} finally {
  for (const manager of managers) await manager.dispose();
  rmSync(root, { recursive: true, force: true });
}
