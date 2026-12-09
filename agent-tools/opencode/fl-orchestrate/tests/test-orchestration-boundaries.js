import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { readBriefFile } from "../brief-file.js";
import { extractFinalJson, normalizeQuestion, ERR } from "../contracts.js";
import { createV2RunnerAdapter } from "../v2-adapter.js";
import { RunManager, applyTaskArg } from "../runner.js";

const proto = RunManager.prototype;
const result = { stageId: "s1", status: "pass", summary: "diagnosed", findings: [{ severity: "critical", message: "data loss" }],
  evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }], unverified: [] };
const reply = { info: {}, parts: [{ type: "text", text: JSON.stringify(result) }] };

test("main and side prompts retain the whole actionable brief", () => {
  const task = "background ".repeat(150) + "\nFix the parser. Do not write outside tests.";
  const mgr = { _languageLine: () => "", _skillsFor: () => [], _verificationLines: () => [],
    _answersBlock: () => "", _refsBlock: () => "", _testLogBlock: () => "" };
  const run = { task, stages: [], runId: "fixture" };
  assert.ok(proto._handoff.call(mgr, run, { id: "s1" }, "debugger", false).includes(task));
  assert.ok(proto._sideHandoff.call(mgr, run, { id: "s1", side: { text: "check the plan" } }, "reviewer").includes(task));
});

test("main and side stages receive the whole verified spec and refuse a changed file", () => {
  const workspace = mkdtempSync(join(tmpdir(), "tmp-fl-brief-"));
  try {
    const path = join(workspace, "brief.md");
    const text = "Requirement: keep every constraint.\n".repeat(300) + "Unique final requirement.";
    writeFileSync(path, text);
    const { sha256 } = readBriefFile(workspace, "brief.md");
    const run = { workspace, task: "Read the specification.", briefFile: { path: "brief.md", sha256 }, stages: [], runId: "fixture" };
    const mgr = { _languageLine: () => "", _skillsFor: () => "", _verificationLines: () => [],
      _answersBlock: () => "", _refsBlock: () => "", _testLogBlock: () => "" };
    const main = () => proto._handoff.call(mgr, run, { id: "s1" }, "debugger", false);
    const side = () => proto._sideHandoff.call(mgr, run, { id: "s2", side: { text: "Review." } }, "reviewer");
    assert.ok(main().includes(text));
    assert.ok(side().includes(text));
    assert.throws(() => readBriefFile(workspace, "../brief.md"), /workspace-relative/);
    writeFileSync(path, "Replacement");
    assert.throws(main, /file changed/);
    assert.throws(side, /file changed/);
  } finally {
    rmSync(workspace, { recursive: true, force: true });
  }
});

test("a bare message without a task is refused; with context the coordinator decides", async () => {
  const refuse = (task, waiting = false) => ({
    workspace: "/fixture", runs: new Map(), store: {}, _seenChats: new Set(),
    _enabled: () => true, _checkScope: async () => ({ ok: true, parsed: { task, plain: true }, rootMessageID: "root" }),
    _coordinatorStatus: () => ({ free: true }), _hasActiveRunInParent: () => false,
    _awaitingAnswerRun: () => (waiting ? {} : null), _answerEntry: (ctx, waitingRun, answer) => `answered:${answer}`,
    _loadStored: () => {},
    _executionConfig: () => assert.fail("must not start a new run"), now: () => 0,
    _refusal: (_code, message) => message,
  });
  // A bare confirmation or follow-up, in any language, with no task in context: nothing is dispatched.
  assert.match(await proto.start.call(refuse("Роби"), { sessionID: "chat" }, {}), /no task to run/i);
  assert.match(await proto._start.call(refuse("Ти що далі?"), { sessionID: "chat" }, {}), /no task to run/i);
  // With an active run, the refusal points at it and at its /fl-resume command.
  const active = refuse("Роби");
  active.runs.set("fl-a", { runId: "fl-a1234567890", parentSessionID: "chat", state: "assessing" });
  assert.match(await proto.start.call(active, { sessionID: "chat" }, {}), /no task to run.*\/fl-resume fl-a1234567890/s);
  // A bare message typed while a run waits for answers IS the answer (question-round design).
  assert.equal(await proto.start.call(refuse("Так", true), { sessionID: "chat" }, {}), "answered:Так");
  // A task argument never rewrites an answer: the answer is the user's own message text.
  assert.equal(await proto.start.call(refuse("Так", true), { sessionID: "chat" }, { task: "Do something else" }), "answered:Так");
  // Oversized input is still refused before dispatch, whatever its shape.
  assert.match(await proto.start.call(refuse("x".repeat(8001)), { sessionID: "chat" }, {}),
    /8000.*16 KiB.*exact paths.*\/fl-run --dry.*does not read/s);
  assert.match(await proto.start.call(refuse("☀".repeat(6000)), { sessionID: "chat" }, {}), /8000/);
});

test("the task argument rephrases only a bare confirmation (fidelity)", () => {
  const duplicate = { op: "run", task: "Роби", plain: true };
  assert.equal(applyTaskArg(duplicate, { task: "Роби" }), null);
  assert.equal(duplicate.taskConfirmed, undefined);
  const brief = "Fix the parser and keep all existing regression tests passing.";
  const dry = { op: "run", task: brief, plain: true, dry: true, direct: true, write: false };
  assert.equal(applyTaskArg(dry, { task: `--dry --direct ${brief}` }), null);
  assert.deepEqual(dry, { op: "run", task: brief, plain: true, dry: true, direct: true, write: false });
  const unapproved = { op: "run", task: "Роби", plain: true, write: false };
  assert.equal(applyTaskArg(unapproved, { task: `--write ${brief}` }).code, ERR.INVALID_REQUEST);
  assert.equal(unapproved.write, false);
  const bare = { op: "run", task: "Так", plain: true };
  assert.equal(applyTaskArg(bare, { task: "Fix the parser, keep the tests passing" }), null);
  assert.equal(bare.task, "Fix the parser, keep the tests passing");
  assert.equal(bare.rawTask, "Так");
  assert.equal(bare.taskFromContext, true);
  const long = { op: "run", task: "Fix the parser and keep the tests passing. Do not touch the docs.", plain: true };
  assert.match(applyTaskArg(long, { task: "Something else" }).message, /own words/i);
  assert.equal(long.task, "Fix the parser and keep the tests passing. Do not touch the docs.", "the user's words are not rewritten");
  assert.equal(applyTaskArg(long, { task: long.task }), null, "repeating the message verbatim is a no-op");
  assert.equal(long.taskFromContext, undefined);
  const envelope = { op: "run", task: "Так", plain: false };
  assert.equal(applyTaskArg(envelope, { task: "Something else" }), null, "an explicit envelope is never rephrased");
  assert.equal(envelope.task, "Так");
  assert.equal(applyTaskArg({ op: "run", task: "Так", plain: true }, { task: "x".repeat(8001) }).code, ERR.PAYLOAD_TOO_LARGE);
});

test("truncated outer JSON is not rescued from its nested objects or an earlier result", () => {
  const partial = '{"stageId":"s1","evidence":[{"kind":"file","ref":"a"}]';
  assert.equal(extractFinalJson(partial).ok, false);
  assert.equal(extractFinalJson(`${JSON.stringify(result)}\n${partial}`).ok, false);
  // A complete array after the result is prose ("[1]", "[1, 2]", "[1]: footnote", "(see [appendix])"): the
  // last top-level OBJECT is still the result, so a valid turn is not turned into an invalid StageResult.
  for (const tail of ["[1]", "[1, 2]", "[1]: footnote", "(see [appendix])"]) {
    const parsed = extractFinalJson(`${JSON.stringify(result)}\n\n${tail}`);
    assert.equal(parsed.ok, true, `a trailing ${tail} does not replace the result`);
    assert.deepEqual(parsed.value, result);
  }
  // An array-wrapped object is not a StageResult: the schema names an object, so no nested rescue here either.
  assert.equal(extractFinalJson(JSON.stringify([result])).ok, false);
  assert.deepEqual(extractFinalJson("```json\n" + JSON.stringify(result) + "\n```").value, result);
});

test("critical diagnosis passes but mandatory review requests revision", () => {
  const run = { stages: [{ verifiedChangedPaths: ["src/a.js"] }] };
  const mgr = { _worktreePath: (path) => path };
  assert.equal(proto._gate.call(mgr, run, {}, "debugger", result, [], false).ok, true);
  const review = proto._gate.call(mgr, run, { requiredReview: true }, "reviewer", result, [], false,
    [{ tool: "read", state: { status: "completed", input: { path: "src/a.js" } } }]);
  assert.equal(review.ok, false);
  assert.equal(review.revisable, true);
});

test("feedback for a question with the wrong field names the required field", () => {
  assert.match(normalizeQuestion({ text: "Що саме сталося?" }, "stage", "q1").error, /question field.*"question"/);
  assert.equal(normalizeQuestion({ question: "x".repeat(401) }, "stage", "q1").ok, false);
});

test("adapter refuses interim, truncated and superseded results, and preserves terminal errors", async () => {
  const user = { id: "user", type: "user" };
  const assistant = (finish, extra = {}) => ({ id: "answer", type: "assistant", finish, time: { completed: 1 }, content: reply.parts, ...extra });
  let messages = [user, assistant("tool-calls")];
  let prompt;
  const adapter = createV2RunnerAdapter({ session: {
    prompt: async (input) => { prompt = input; return user; },
    wait: async () => {},
    context: async () => messages,
  } }, "/fixture");
  const send = () => adapter.v2client.session.prompt({ sessionID: "child", parts: [{ type: "text", text: "task" }] });
  await assert.rejects(send(), /completion unconfirmed/i);
  messages = [user, assistant("stop"), { id: "next", type: "user" }, assistant("stop", { id: "late" })];
  await assert.rejects(send(), /completion unconfirmed/i);
  messages = [user, assistant("length")];
  await assert.rejects(send(), /completion unconfirmed/i);
  // finish and time.completed are optional in the schema: either one confirms the step.
  messages = [user, assistant("stop", { time: { created: 1 } })];
  assert.equal((await send()).data.info.id, "answer", 'finish "stop" alone confirms the step');
  messages = [user, assistant(undefined, { time: { created: 1 } })];
  await assert.rejects(send(), /completion unconfirmed.*finish=absent, completed=false/i);
  messages = [user, assistant("tool-calls"), assistant("stop", { id: "final" })];
  assert.equal((await send()).data.info.id, "final");
  assert.equal(prompt.delivery, "queue", "a managed handoff is a fresh user turn, not steering");
  const error = { type: "provider.invalid-request", status: 400, message: "Requests ending with a model turn are not supported.",
    response: { body: "opaque response must not appear in the report" } };
  messages = [user, assistant(undefined, { error })];
  const response = await send();
  assert.deepEqual(response.data.info.error, error);
  const failure = await proto._processTurn.call({ _recordChildUsage: async () => {} }, {}, { id: "s1" }, "debugger", false,
    "child", { kind: "response", response });
  assert.deepEqual(failure, { kind: "error", code: "CHILD_ERROR", message: "child error: provider HTTP 400 rejected a request ending in a model turn" });
});

test("fake deadline distinguishes progress, stalls and provider retries; late results cannot settle a replacement", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 });
  let resolvePrompt;
  let watch;
  const childID = "child";
  const mgr = {
    ...Object.fromEntries(["_promptChild", "_onChildStatus", "observeNativeTool"].map((name) => [name, proto[name]])),
    limits: { stageTimeoutMs: 100 }, now: Date.now,
    _persist() {}, _abortChild: async () => false,
    _settleChild: (run, id) => run.activeChildren.delete(id),
    v2: { session: {
      prompt: () => new Promise((resolve) => { resolvePrompt = resolve; }),
      watchStatus: (_id, cb) => { watch = cb; },
    } },
  };
  const run = { activeChildren: new Map() };
  mgr.runs = new Map([["run", run]]);
  const start = async () => {
    const pending = mgr._promptChild(run, { sessionID: childID }, "debugger");
    await Promise.resolve();
    return { pending };
  };
  const active = await start();
  t.mock.timers.tick(90);
  mgr.observeNativeTool({ sessionID: childID, tool: "read", callID: "1", result: { status: "completed" } });
  t.mock.timers.tick(10);
  assert.match((await active.pending).message, /attempt deadline.*native tool.*10 ms/i);
  const late = resolvePrompt;
  const stalled = await start();
  late(reply);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(run.activeChildren.size, 1);
  t.mock.timers.tick(100);
  assert.match((await stalled.pending).message, /attempt deadline.*no native tool/i);
  const retrying = await start();
  watch({ type: "retry", attempt: 2, next: 250, message: "temporary network error" });
  t.mock.timers.tick(100);
  assert.match((await retrying.pending).message, /attempt deadline.*provider retry.*2/i);
});
