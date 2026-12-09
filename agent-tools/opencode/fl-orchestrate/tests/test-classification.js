// Assessment mode "model": task classification (kind / writes / difficulty), the plain-message write rule, the questions
// the door asks when it cannot classify, the re-assessment with context.classification, CLASSIFIER_UNAVAILABLE, and the
// offline project facts sent as context.project.
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { AssessmentClient, sanitizeContext } from "../assessment.js";
import { ALLOWED, ERR, assessmentQuestions, classificationFromAnswers, readClassificationAnswers, taskInfoOf, validateConfig, validateAssessmentDocument } from "../contracts.js";
import { DEFAULT_OPTIONS } from "../default-config.js";
import { collectProjectFacts, clearProjectFactsCache } from "../project-facts.js";
import { assessmentDocument } from "./assessment-fixture.js";

const root = mkdtempSync(join(tmpdir(), "fl-classification-"));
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
const config = (extra = {}) => ({ schemaVersion: 1, enabled: true, generation: { providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review" }, researchers: { enabled: false } }, ...extra });

const QUESTIONS = [
  { id: "kind", question: "What kind of task is this?", header: "Task kind", blocking: true, options: [{ label: "research", value: "research", description: "read and report" }, { label: "change", value: "change", description: "modify code" }], recommended: "research" },
  { id: "writes", question: "Should the task change files?", header: "Change files", blocking: true, options: [{ label: "Yes", value: true, description: "edit files" }, { label: "No", value: false, description: "read-only" }], recommended: "No" },
  { id: "difficulty", question: "How difficult is it?", header: "Difficulty", blocking: true, options: [{ label: "light", value: "light" }, { label: "normal", value: "normal" }, { label: "heavy", value: "heavy" }], recommended: "normal" },
];
const withTask = (doc, task) => ({ ...doc, task });
const planner = (role = "planner") => [{ id: "s1", role, purpose: "inspect", recommended_lane: role === "implementer" ? "code" : "plan", model_tier: "free", depends_on: [] }];
const needsInputDoc = () => ({
  ...withTask(assessmentDocument([{ id: "await-classification", role: "researcher", purpose: "await", recommended_lane: "plan", model_tier: "free", depends_on: [] }]),
    { kind: null, writes: null, difficulty: null, classified_by: null, confidence: null, reason: "classifier unsure", needs_input: true }),
});
const decidedDoc = (task, stages = planner()) => withTask(assessmentDocument(stages), { difficulty: "normal", classified_by: "model", confidence: "high", reason: "r", needs_input: false, ...task });
const blockedDoc = (doc, questions) => ({ ...doc, missing_information: questions });

// A manager whose assessment answers come from `replies` (functions of the request), recording every request.
function make({ replies, cfg = config(), tree = mkTree(), client = null }) {
  const calls = [];
  const created = [];
  let current = { parent: "user0", text: "" };
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async (input) => { created.push(input); return { id: `c-child-${++child}` }; },
    prompt: async (input) => {
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["project"], steps: ["inspect"], acceptance: ["verified"] };
      return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID, cost: 0 }, parts: [] }],
    diff: async () => [], abort: async () => true, confirmStopped: async () => true,
  } };
  let n = 0;
  const assessment = client ?? { assess: async (request) => { calls.push(request); const reply = replies[Math.min(n++, replies.length - 1)]; return typeof reply === "function" ? reply(request) : reply; } };
  const manager = new RunManager({ store: false, directory: tree, worktree: tree, config: cfg, capabilitySnapshot: snapshot, assessment,
    client: { session: { message: async ({ path }) => path.messageID === "assistant"
      ? { info: { parentID: current.parent, agent: "fl-coordinator" } }
      : { info: { agent: "fl-coordinator" }, parts: [{ type: "text", text: current.text }] } } },
    v2client: v2 });
  managers.push(manager);
  let session = "c-chat";
  let said = 0;
  const say = (text, { envelope = false } = {}) => {
    if (!envelope && /^(?:(?:--write|--dry) )?(?:fix the parser|look into the flaky test|how does the parser work)$/.test(text)) {
      text = text.replace(/^(?:(--write|--dry) )?.*$/, (_, flag) => `${flag ? `${flag} ` : ""}Go ahead`);
    }
    current = { parent: `user${++said + 100}`, text: envelope ? `[FL-ORCHESTRATE v1\nop=run\nargs=${text}\n]` : text };
    return { sessionID: session, messageID: "assistant", agent: "fl-coordinator" };
  };
  return { manager, calls, created, say, run: () => [...manager.runs.values()].at(-1) };
}
const ok = (doc) => ({ ok: true, doc, diagnostics: {} });

try {
  // ---- contracts: mode model is allowed and the default; the door's 503 code is known
  assert.ok(ALLOWED.assessmentModes.includes("model"));
  assert.equal(DEFAULT_OPTIONS.assessment.mode, "model", "default assessment.mode is model");
  assert.ok(validateConfig({ schemaVersion: 1, assessment: { mode: "model" } }).ok);
  assert.ok(validateAssessmentDocument({ ...assessmentDocument(planner()), metadata: { ...assessmentDocument(planner()).metadata, analysis_mode: "model" } }).ok, "a document with analysis_mode model is valid");
  assert.equal(ERR.CLASSIFIER_UNAVAILABLE, "CLASSIFIER_UNAVAILABLE");
  assert.deepEqual(taskInfoOf(decidedDoc({ kind: "change", writes: true })), { kind: "change", writes: true, difficulty: "normal", classifiedBy: "model", confidence: "high", reason: "r", needsInput: false });
  assert.equal(taskInfoOf(assessmentDocument(planner())), null, "no task block: null");

  // ---- plain message: write only when task.writes === true (or --write)
  {
    const m = make({ replies: [ok(decidedDoc({ kind: "change", writes: true }))] });
    const out = await m.manager.start(m.say("fix the parser"), { op: "start", task: "fix the parser" });
    assert.equal(m.run().mode, "write", "task.writes true -> a plain message runs in write mode");
    assert.match(out.output, /task: kind change, changes files yes, difficulty normal \(classified by model, confidence high\)/);
    assert.match(out.output, /write mode: the assessment says this task changes files/);
  }
  {
    const m = make({ replies: [ok(decidedDoc({ kind: "research", writes: false }))] });
    const out = await m.manager.start(m.say("how does the parser work"), { op: "start", task: "how does the parser work" });
    assert.equal(m.run().mode, "read");
    assert.match(out.output, /read-only run \(task kind: research\)/);
    assert.match(out.output, /send the message again starting with --write/);
  }
  {
    const m = make({ replies: [ok(assessmentDocument(planner()))] }); // no task block at all (heuristic door)
    const out = await m.manager.start(m.say("fix the parser"), { op: "start", task: "fix the parser" });
    assert.equal(m.run().mode, "read", "without task.writes a plain message stays read-only");
    assert.match(out.output, /--write/);
  }
  {
    const m = make({ replies: [ok(decidedDoc({ kind: "research", writes: false }, planner("implementer")))] });
    await m.manager.start(m.say("--write fix the parser"), { op: "start", task: "fix the parser" });
    assert.equal(m.run().mode, "write", "a typed --write wins over task.writes false");
  }
  {
    // /fl-run is unchanged: task.writes true does not turn write mode on
    const m = make({ replies: [ok(decidedDoc({ kind: "change", writes: true }))] });
    const out = await m.manager.start(m.say("fix the parser", { envelope: true }), { op: "start" });
    assert.equal(m.run().mode, "read");
    assert.ok(!/read-only run/.test(out.output), "the plain-message note is not shown for /fl-run");
  }
  {
    const m = make({ replies: [ok(decidedDoc({ kind: "change", writes: false }))] });
    await m.manager.start(m.say("--write fix the parser", { envelope: true }), { op: "start" });
    assert.equal(m.run().mode, "write", "/fl-run --write keeps working");
  }

  // ---- CLASSIFIER_UNAVAILABLE: a clear report, no heuristic fallback
  {
    const m = make({ replies: [{ ok: false, degraded: true, code: ERR.CLASSIFIER_UNAVAILABLE, message: "assessment error (HTTP 503)", diagnostics: {} }] });
    const out = await m.manager.start(m.say("fix the parser"), { op: "start", task: "fix the parser" });
    assert.equal(out.metadata.state, "blocked");
    assert.match(out.output, /CLASSIFIER_UNAVAILABLE/);
    assert.match(out.output, /no heuristic fallback was used and nothing ran/);
    assert.equal(m.calls.length, 1, "no second request in another mode");
    assert.equal(m.created.length, 0);
  }

  // ---- needs_input: questions, no placeholder stage, reassessment
  const noteOf = (field, answer) => ({ field, answer, value: null });
  {
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS)), ok(decidedDoc({ kind: "research", writes: false, difficulty: "heavy", classified_by: "user", confidence: null }))] });
    const first = await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    assert.equal(first.metadata.state, "awaiting_answer", first.output);
    assert.equal(m.created.length, 0, "the placeholder stage await-classification is never run");
    assert.equal(m.run().stages.length, 0);
    const asked = first.metadata.questions;
    assert.deepEqual(asked.map((q) => q.header), ["Task kind", "Change files", "Difficulty"]);
    assert.deepEqual(asked.map((q) => q.field), ["kind", "writes", "difficulty"], "the door's question ids are kept");
    assert.deepEqual(asked[1].options.map((o) => o.value), [true, false], "the option values are kept");
    assert.match(first.output, /AWAITING_ANSWER/);
    assert.equal(m.calls.length, 1);
    const second = await m.manager.start(m.say("research, read-only, heavy"), { op: "start", task: "research, read-only, heavy" });
    assert.equal(m.calls.length, 2, "the door is asked once more");
    assert.equal(m.calls[1].context.classification, undefined, "a free-text answer is not turned into a classification by the plugin");
    assert.deepEqual(m.calls[1].context.classification_notes, ["kind", "writes", "difficulty"].map((f) => noteOf(f, "research, read-only, heavy")), "the free text goes to the classifier as it was written");
    assert.equal(second.metadata.state, "done", second.output);
    assert.ok(m.created.length >= 1 && m.created[0].title.endsWith(" s1"), "after the answers the real plan runs (its first child is stage s1, not the await-classification placeholder; a heavy planner also gets a critic)");
    assert.match(second.output, /classified by user/);
    assert.equal(m.run().mode, "read");
  }
  {
    // questions.mode recommended: classification questions are NEVER assumed - they are asked, the door is not called again
    const m = make({ cfg: config({ questions: { mode: "recommended" } }), replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS)), ok(decidedDoc({ kind: "research", writes: false, classified_by: "user", confidence: null }))] });
    const out = await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    assert.equal(m.calls.length, 1, "no assumed classification, no second request");
    assert.equal(out.metadata.state, "awaiting_answer", out.output);
    assert.ok(!/Assumptions taken without you/.test(out.output));
    const done = await m.manager.start(m.say("research, read-only, normal"), { op: "start", task: "research, read-only, normal" });
    assert.equal(done.metadata.state, "done", done.output);
    assert.equal(m.calls[1].context.classification_notes.length, 3);
  }
  for (const [language, text] of [["Ukrainian", "просто подивись, нічого не міняй"], ["Russian", "просто посмотри, ничего не меняй"], ["mixed", "fix це please"]]) {
    // the plugin reads no words: whatever the user wrote that is not an offered option goes to the classifier unread
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS)), ok(decidedDoc({ kind: "review", writes: false, difficulty: "light", classified_by: "model" }))] });
    await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    const out = await m.manager.start(m.say(text), { op: "start", task: text });
    assert.equal(m.calls.length, 2, `${language} free text: the door is asked again`);
    assert.equal(m.calls[1].context.classification, undefined, `${language} free text is not resolved locally`);
    assert.deepEqual(m.calls[1].context.classification_notes, ["kind", "writes", "difficulty"].map((f) => noteOf(f, text)), `${language} free text reaches the classifier context unchanged`);
    assert.equal(out.metadata.state, "done", out.output);
    assert.equal(m.run().taskInfo.kind, "review", "the classifier's decision is the run's classification");
  }
  {
    // an answer that is exactly a canonical value is accepted at once; the rest of a plain message stays free text for the classifier
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS)), ok(decidedDoc({ kind: "research", writes: false, difficulty: "normal", classified_by: "model" }))] });
    await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    await m.manager.start(m.say("heavy"), { op: "start", task: "heavy" });
    assert.deepEqual(m.calls[1].context.classification_notes.map((n) => [n.field, n.value]), [["kind", null], ["writes", null], ["difficulty", "heavy"]], "difficulty heavy is a canonical token and sticks; the other two fields hold free text");
    assert.equal(m.calls[1].context.classification_notes[2].answer, "heavy");
  }
  {
    // still undecided after the answers: blocked, no endless loop
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS)), ok(blockedDoc(needsInputDoc(), QUESTIONS))] });
    await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    const out = await m.manager.start(m.say("research, read-only, heavy"), { op: "start", task: "research, read-only, heavy" });
    assert.equal(m.calls.length, 2);
    assert.equal(out.metadata.state, "blocked", out.output);
    assert.match(out.output, /could not be classified even with your answers/);
    assert.equal(m.created.length, 0);
  }
  {
    // a dry run asks nothing
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS))] });
    const out = await m.manager.start(m.say("--dry look into the flaky test"), { op: "start", task: "look into the flaky test" });
    assert.equal(out.metadata.state, "done");
    assert.match(out.output, /dry run: the assessment needs your classification/);
  }
  {
    // the free text really leaves the plugin in the HTTP body (only the network is faked), and no classification does
    const bodies = [];
    const docs = [blockedDoc(needsInputDoc(), QUESTIONS), decidedDoc({ kind: "change", writes: true, classified_by: "model" }, planner("implementer"))];
    const fetchImpl = async (url, init) => { bodies.push(JSON.parse(init.body)); return new Response(JSON.stringify(docs[Math.min(bodies.length - 1, 1)]), { status: 200, headers: { "content-type": "application/json" } }); };
    const m = make({ client: new AssessmentClient({ url: "http://127.0.0.1:1/v1/task-assessment", getToken: () => "t", cacheTtlSec: 0, fetchImpl }) });
    const first = await m.manager.start(m.say("look into the flaky test"), { op: "start", task: "look into the flaky test" });
    assert.equal(first.metadata.state, "awaiting_answer", first.output);
    await m.manager.start(m.say("fix це please"), { op: "start", task: "fix це please" });
    assert.equal(bodies.length, 2);
    assert.equal(bodies[1].mode, "model");
    assert.equal(bodies[1].context.classification, undefined);
    assert.deepEqual(bodies[1].context.classification_notes, ["kind", "writes", "difficulty"].map((f) => noteOf(f, "fix це please")), "the outgoing request carries the user's words for the classifier");
  }

  // ---- a bare message or a one-word /fl-run brief in any language never dispatches
  for (const word of ["Роби", "continue", "продовжуй"]) {
    const m = make({ replies: [] });
    const refused = await m.manager.start(m.say(word), { op: "start", task: word });
    assert.equal(refused.metadata.code, "INVALID_REQUEST", `${word}: a bare plain message carries no task`);
    assert.equal(m.calls.length, 0);
    assert.equal(m.created.length, 0);
  }
  for (const word of ["continue", "продовжуй"]) {
    const m = make({ replies: [ok(blockedDoc(needsInputDoc(), QUESTIONS))] });
    const out = await m.manager.start(m.say(word, { envelope: true }), { op: "start" });
    assert.equal(out.metadata.state, "awaiting_answer", `${word} via /fl-run: the door could not classify it, so it asks`);
    assert.equal(m.created.length, 0, `${word}: nothing was dispatched`);
  }
  {
    const m = make({ replies: [] });
    const brief = "Inspect the parser and explain the failure without changing any files.";
    const message = `--dry --direct ${brief}`;
    const report = await m.manager.start(m.say(message), { op: "start", task: message });
    assert.equal(report.metadata.state, "done", report.output);
    assert.equal(m.run().task, brief);
    assert.equal(m.run().mode, "read");
    assert.equal(m.created.length, 0);
  }

  // ---- answers -> classification (readClassificationAnswers): by question id and option value, never by words
  {
    const qs = assessmentQuestions({ missing_information: QUESTIONS });
    const answer = (...labels) => qs.map((q, i) => ({ question: q.question, answer: [labels[i]] }));
    assert.deepEqual(classificationFromAnswers(qs, answer("change", "Yes", "light")), { kind: "change", writes: true, difficulty: "light" }, "option labels map to their values");
    assert.deepEqual(classificationFromAnswers(qs, answer("research", "No", "heavy")), { kind: "research", writes: false, difficulty: "heavy" });
    assert.equal(classificationFromAnswers(qs, []), null, "no answer: never the recommended options");
    assert.equal(classificationFromAnswers(qs, answer("change (Recommended)", "Yes", "normal")).kind, "change", "the (Recommended) suffix is ignored");
    assert.equal(classificationFromAnswers([qs[0]], answer("change")), null, "an incomplete set is not a classification");
    // a canonical token is accepted
    const token = readClassificationAnswers(qs, answer("review", "false", "heavy"));
    assert.deepEqual(token.values, { kind: "review", writes: false, difficulty: "heavy" }, "exact canonical tokens: a kind name, true/false, a difficulty name");
    // the label path: the contradiction is the only conflict
    assert.match(readClassificationAnswers(qs, answer("change", "No", "light")).conflict, /contradicts/, "change + No conflicts");
    assert.equal(readClassificationAnswers(qs, answer("change", "No", "light")).classification, null);
    assert.equal(readClassificationAnswers(qs, answer("research", "Yes", "light")).conflict, null, "research that may write is not a conflict");
    assert.equal(readClassificationAnswers(qs, answer("research", "Yes", "light")).classification?.writes, true);
  }
  for (const [language, text] of [["Ukrainian", "нічого не змінюй, лише подивись"], ["Russian", "ничего не меняй"], ["mixed", "fix це please"], ["English", "read only"]]) {
    const qs = assessmentQuestions({ missing_information: QUESTIONS });
    const read = readClassificationAnswers(qs, qs.map((q) => ({ question: q.question, answer: [text] })));
    assert.deepEqual(read.values, {}, `${language} free text resolves no field locally`);
    assert.deepEqual(Object.keys(read.notes), ["kind", "writes", "difficulty"], `${language} free text is kept for the classifier`);
    assert.equal(read.notes.writes, text);
    assert.equal(read.classification, null);
  }
  {
    // a question is identified by its id: the header and question text may be in another language, or empty
    const translated = assessmentQuestions({ missing_information: [
      { ...QUESTIONS[0], question: "Який це вид завдання?", header: "Тип завдання" },
      { ...QUESTIONS[1], question: "Чи потрібно змінювати файли?", header: "" },
      { ...QUESTIONS[2], question: "Насколько это сложно?", header: "Сложность" },
    ] });
    const read = readClassificationAnswers(translated, translated.map((q, i) => ({ question: q.question, answer: [["research", "No", "heavy"][i]] })));
    assert.deepEqual(read.classification, { kind: "research", writes: false, difficulty: "heavy" }, "mapped by id, not by header text");
    // a question without a valid id is not a classification question, whatever its words say
    const noId = assessmentQuestions({ missing_information: QUESTIONS.map(({ id, ...q }) => q) });
    const none = readClassificationAnswers(noId, noId.map((q) => ({ question: q.question, answer: ["research"] })));
    assert.deepEqual(none.values, {}, "no id: nothing is read from the text");
    assert.deepEqual(none.notes, {});
    // a label whose option has no machine value is not read locally
    const bare = assessmentQuestions({ missing_information: [{ ...QUESTIONS[1], options: [{ label: "Yes" }, { label: "No" }] }] });
    assert.deepEqual(readClassificationAnswers(bare, [{ question: bare[0].question, answer: ["No"] }]).values, {}, "a label without a value is free text");
  }

  // ---- the client: 503 CLASSIFIER_UNAVAILABLE and the request body
  {
    const bodies = [];
    const respond = (status, body) => async (url, init) => {
      bodies.push(JSON.parse(init.body));
      return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    };
    const client = (status, body) => new AssessmentClient({ url: "http://127.0.0.1:1/v1/task-assessment", getToken: () => "t", cacheTtlSec: 0, fetchImpl: respond(status, body) });
    for (const code of ["CLASSIFIER_UNAVAILABLE", "classifier_unavailable"]) {
      const res = await client(503, { error: { code } }).assess({ task: "fix it", mode: "model" });
      assert.equal(res.ok, false);
      assert.equal(res.code, ERR.CLASSIFIER_UNAVAILABLE, `503 ${code} maps to CLASSIFIER_UNAVAILABLE`);
    }
    const plain503 = await client(503, {}).assess({ task: "fix it", mode: "model" });
    assert.equal(plain503.code, ERR.ASSESSMENT_UNAVAILABLE, "a bare 503 stays ASSESSMENT_UNAVAILABLE");
    bodies.length = 0;
    await client(200, assessmentDocument(planner())).assess({ task: "fix it", mode: "model", context: {
      classification: { kind: "change", writes: true, difficulty: "light" },
      project: { files_total: 42, files_affected: 2, languages: ["javascript", "BAD LANG!"], test_harness: ["npm"], commits_recent: 7, repo_size_kb: 900, has_ci: true, secret: "x" },
    } });
    assert.equal(bodies[0].mode, "model");
    assert.deepEqual(bodies[0].context.classification, { kind: "change", writes: true, difficulty: "light" });
    assert.deepEqual(bodies[0].context.project, { files_total: 42, files_affected: 2, commits_recent: 7, repo_size_kb: 900, languages: ["javascript"], test_harness: ["npm"], has_ci: true }, "project facts are allowlisted and bounded");
    bodies.length = 0;
    await client(200, assessmentDocument(planner())).assess({ task: "fix it", mode: "model", context: { classification_notes: [
      { field: "kind", answer: "  fix   це please ", value: null }, { field: "writes", answer: "yes", value: true }, { field: "writes", answer: "twice", value: false },
      { field: "difficulty", answer: "я".repeat(900), value: "huge" }, { field: "color", answer: "x", value: null }, { field: "kind", answer: "   ", value: null }, "x"] } });
    const notes = bodies[0].context.classification_notes;
    assert.deepEqual(notes.map((n) => n.field), ["kind", "writes", "difficulty"], "one note per known field, at most three, no empty answer");
    assert.equal(notes[0].answer, "fix це please", "the answer is whitespace-normalized");
    assert.equal(notes[0].value, null);
    assert.equal(notes[1].value, true, "an offered option's value is kept");
    assert.equal(notes[2].answer.length, 500, "a long answer is clipped");
    assert.equal(notes[2].value, null, "an invalid value becomes null");
    assert.equal(sanitizeContext({ classification_notes: [] }), null, "no notes: nothing is sent");

    assert.equal(sanitizeContext({ classification: { kind: "nope", writes: true, difficulty: "light" } }), null, "an invalid classification is dropped");
    assert.equal(sanitizeContext({ classification: { kind: "change", writes: "yes", difficulty: "light" } }), null);
  }

  // ---- project facts: counts and enums only, bounded, offline
  {
    clearProjectFactsCache();
    const tree = mkTree();
    mkdirSync(join(tree, "src")); mkdirSync(join(tree, ".github", "workflows"), { recursive: true });
    writeFileSync(join(tree, "src", "a.js"), "x"); writeFileSync(join(tree, "src", "b.js"), "y"); writeFileSync(join(tree, "src", "c.py"), "z");
    writeFileSync(join(tree, "package.json"), JSON.stringify({ scripts: { test: "node --test" } }));
    writeFileSync(join(tree, ".github", "workflows", "ci.yml"), "name: ci");
    execFileSync("git", ["-C", tree, "add", "-A"], { stdio: "ignore" });
    execFileSync("git", ["-C", tree, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], { stdio: "ignore" });
    const facts = collectProjectFacts(tree, { filesAffected: 2, useCache: false });
    assert.equal(facts.files_total, 6);
    assert.deepEqual(facts.languages, ["javascript", "python"]);
    assert.deepEqual(facts.test_harness, ["npm"]);
    assert.equal(facts.has_ci, true);
    assert.equal(facts.commits_recent, 1);
    assert.equal(facts.files_affected, 2);
    assert.ok(Number.isInteger(facts.repo_size_kb));
    assert.ok(!JSON.stringify(facts).includes("a.js"), "no file names");
    assert.deepEqual(Object.keys(sanitizeContext({ project: facts }).project).sort(), Object.keys(facts).sort(), "every fact passes the client's allowlist");
    assert.equal(collectProjectFacts(join(root, "does-not-exist"), { useCache: false }), null, "a missing directory just omits the facts");
    // the manager sends them with the first request
    const m = make({ tree, replies: [ok(decidedDoc({ kind: "research", writes: false }))] });
    await m.manager.start(m.say("Go ahead"), { op: "start", task: "how does it work" });
    assert.ok(m.calls[0].context.project?.files_total >= 1, "context.project reaches the assessment request");
    assert.equal(m.calls[0].mode, "model");
  }
  console.log("all classification tests passed");
} finally {
  for (const manager of managers) await manager.dispose();
  rmSync(root, { recursive: true, force: true });
}
