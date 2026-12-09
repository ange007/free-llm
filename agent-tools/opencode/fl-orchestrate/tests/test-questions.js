// fl-orchestrate tests: questions with answers (assessment + planner), questions.mode, generation.stageSkills.
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager, readQuestionToolPart, rulesetFor, roundMarker } from "../runner.js";
import { RunStore } from "../run-store.js";
import { canonicalDirectory } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";
import { ALLOWED, assessmentQuestions, mergeLimits, normalizeQuestion, validateConfig, validateStageResult } from "../contracts.js";
import { MANAGED_AGENTS, v2AgentFields } from "../default-config.js";
import { addSkillToText, applyQuestionAndSkillEdits, discoveredSkills, parseSkillList, removeSkillFromText, skillChips, skillPickerOptions, skillTexts } from "../gui-profile.js";
import { mergeSettingsProfile } from "../settings.js";
import { createV2RunnerAdapter } from "../v2-adapter.js";

let failed = 0;
const ok = (cond, name) => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
};

const root = mkdtempSync(join(tmpdir(), "fl-questions-"));
process.on("exit", () => rmSync(root, { recursive: true, force: true }));
const tree = join(root, "project");
mkdirSync(tree);
execFileSync("git", ["init", tree], { stdio: "ignore" });
writeFileSync(join(tree, "README.md"), "fixture");

const QUESTION = "Which database should the migration target?";
const OPTIONS = [{ label: "SQLite", description: "local file" }, { label: "Postgres", description: "server" }];
const blockingDoc = (extra = {}, stage = { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }) => {
  const doc = assessmentDocument([stage], "plan_execute");
  doc.missing_information.push({ question: QUESTION, blocking: true, options: OPTIONS, recommended: "Postgres", ...extra });
  return doc;
};
const planJson = (id, questions) => JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }],
  scope: ["src/"], steps: ["s"], acceptance: ["ok"], unverified: [], ...(questions ? { questions } : {}) });
const PLANNER_QUESTION = { question: "Keep the public API stable?", header: "API", options: [{ label: "Keep", description: "no break" }, { label: "Break", description: "clean" }], recommended: "Keep" };

const SNAPSHOT = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
  lanes: Object.fromEntries(["plan", "code", "review"].map((id) => [id, { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 }])) };
const baseConfig = (extra = {}, generation = {}) => ({ schemaVersion: 1, enabled: true, policy: "free_first",
  generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review" }, ...generation }, limits: { stageTimeoutMs: 4000 }, ...extra });

let childSeq = 0;
let sessionSeq = 0;
let messageSeq = 0; // unique across harnesses: stored runs are keyed by their root message
// One chat ("root"): each call builds a new user/assistant message pair. `chat.parts` are the assistant tool parts the
// coordinator produced in the root session (the question tool calls).
function harness({ doc, config = baseConfig(), store = null, promptQueue = [], nativePermission = [], chatSession = null, goneChildren = new Set() } = {}) {
  const session = chatSession ?? `root-${++sessionSeq}`; // one chat per harness: stored runs of earlier harnesses stay out of the way
  const messages = new Map();
  const chat = { parts: [] };
  const created = [];
  const prompts = [];
  const queue = [...promptQueue];
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: nativePermission })) },
    session: {
      create: async (input) => { created.push(input); return { id: `ses_child_${++childSeq}` }; },
      prompt: async (input) => {
        prompts.push(input);
        const stage = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
        const next = queue.length ? queue.shift() : planJson(stage);
        return { info: { parentID: "child_user" }, parts: [{ type: "text", text: typeof next === "function" ? next(stage) : next }] };
      },
      messages: async ({ sessionID }) => (sessionID === session
        ? [{ info: { role: "assistant", sessionID }, parts: chat.parts.map((part) => ({ ...part, sessionID })) }]
        : [{ info: { role: "assistant", sessionID }, parts: [] }]),
      get: async ({ sessionID }) => {
        if (goneChildren.has(sessionID)) throw Object.assign(new Error("session not found"), { status: 404 });
        return { data: { id: sessionID } };
      },
      diff: async () => [], abort: async () => true, confirmStopped: async () => true,
    },
  };
  const manager = new RunManager({
    store: store ?? false, directory: tree, worktree: tree, config, capabilitySnapshot: SNAPSHOT, v2client: v2,
    client: { session: { message: async ({ path }) => ({ data: messages.get(path.messageID) ?? null }) }, app: { log: async () => ({ data: null }) } },
    assessment: { assess: async () => ({ ok: true, doc, diagnostics: {} }) },
  });
  // A new user message (envelope or plain) -> the ctx the coordinator's tool call would carry.
  const say = (text, agent = "fl-coordinator") => {
    if (/^(?:(?:--write|--dry) )?(?:fix the parser|redesign the api|another task)$/.test(text)) {
      text = text.replace(/^(?:(--write|--dry) )?.*$/, (_, flag) => `${flag ? `${flag} ` : ""}Go ahead`);
    }
    const n = ++messageSeq;
    messages.set(`u${n}`, { info: { id: `u${n}`, agent }, parts: [{ type: "text", text }] });
    messages.set(`a${n}`, { info: { id: `a${n}`, parentID: `u${n}`, agent }, parts: [] });
    return { sessionID: session, messageID: `a${n}`, agent: "fl-coordinator" };
  };
  return { manager, v2, chat, created, prompts, say, session, goneChildren, run: () => [...manager.runs.values()].filter((r) => r.parentSessionID === session).at(-1) };
}
const questionPart = (callID, questions, state) => ({ type: "tool", sessionID: "root", callID, tool: "question", state: { time: { start: Date.now() + 1 }, input: { questions }, ...state } });
const asked = (list = [QUESTION]) => list.map((question) => ({ question, header: "Q", options: OPTIONS }));
const completed = (answers, text = "User has answered your questions.") => ({ status: "completed", content: [{ type: "text", text }], metadata: { answers } });

// ---------------------------------------------------------------------------
// contracts: config, StageResult, assessment questions
// ---------------------------------------------------------------------------
{
  const base = { schemaVersion: 1, enabled: true };
  ok(validateConfig({ ...base, questions: { mode: "ask" } }).ok && validateConfig({ ...base, questions: { mode: "recommended" } }).ok, "questions.mode ask|recommended validates");
  ok(!validateConfig({ ...base, questions: { mode: "never" } }).ok && !validateConfig({ ...base, questions: { other: 1 } }).ok && !validateConfig({ ...base, questions: "ask" }).ok, "questions rejects an unknown mode, an unknown key and a non-object");
  ok(validateConfig(base).ok, "questions is optional (default ask)");
  ok(validateConfig({ ...base, limits: { maxQuestionRounds: 0 } }).ok && !validateConfig({ ...base, limits: { maxQuestionRounds: 9 } }).ok && mergeLimits({}).maxQuestionRounds === 2, "limits.maxQuestionRounds: 0..8, default 2");
  const skills = (stageSkills) => validateConfig({ ...base, generation: { stageSkills } });
  ok(skills({ planner: ["superpowers:brainstorming", "a_b-1"], tester: [] }).ok && skills({}).ok, "generation.stageSkills accepts valid names per role");
  ok(!skills({ wizard: ["x"] }).ok, "generation.stageSkills rejects an unknown role");
  ok(!skills({ planner: ["Bad Name"] }).ok && !skills({ planner: [""] }).ok && !skills({ planner: ["-x"] }).ok && !skills({ planner: "x" }).ok && !skills({ planner: ["a".repeat(65)] }).ok, "generation.stageSkills rejects invalid names");
  ok(ALLOWED.roles.every((role) => skills({ [role]: ["x"] }).ok), "every ALLOWED role is a valid stageSkills key");
  ok(validateConfig(mergeSettingsProfile(base, { schemaVersion: 1, questions: { mode: "recommended" }, generation: { stageSkills: { planner: ["x"] } } })).ok, "the GUI profile may carry questions and stageSkills");

  const result = (questions) => validateStageResult({ stageId: "s1", status: "pass", summary: "x", scope: ["a"], steps: ["b"], acceptance: ["c"], questions }, "s1", "planner");
  ok(result(undefined).ok && result([PLANNER_QUESTION]).ok && result([{ question: "Free text only?" }]).ok, "StageResult questions are optional and validated");
  ok(!result([{ question: "" }]).ok && !result([{ question: "q", header: "h".repeat(31) }]).ok && !result([{ question: "q", options: [{ label: "A" }], recommended: "B" }]).ok &&
    !result(new Array(5).fill(PLANNER_QUESTION)).ok && !result("nope").ok && !result([{ question: "q", options: new Array(7).fill({ label: "x" }) }]).ok, "StageResult questions reject empty text, long header, unknown recommended, too many");
  const normalized = normalizeQuestion({ question: " Why? ", options: ["A", { label: "B", description: "d" }], recommended: "B" }, "planner", "q1");
  ok(normalized.ok && normalized.question.options[0].description === "" && normalized.question.header === "Why?" && normalized.question.recommended === "B" && normalized.question.source === "planner", "normalizeQuestion accepts string options and derives the header");

  const doc = blockingDoc();
  doc.missing_information.push({ question: "Anything else?", blocking: false }, { question: "Bare question", blocking: true }, { question: "Bad rec", blocking: true, options: ["A"], recommended: "Z" });
  const derived = assessmentQuestions(doc);
  ok(derived.length === 3 && derived[0].recommended === "Postgres" && derived[0].options.length === 2 && derived.every((q) => q.source === "assessment"), "assessment: only blocking entries become questions, source assessment");
  ok(derived[1].options.length === 0 && derived[1].recommended === null, "assessment: a question without options has no options and no recommendation (custom answer)");
  ok(derived[2].recommended === null && derived[2].options.length === 1, "assessment: an unusable recommendation is dropped, not fatal");
}

// ---------------------------------------------------------------------------
// rulesetFor stage skills
// ---------------------------------------------------------------------------
{
  const native = [{ permission: "read", pattern: "*", action: "allow" }, { permission: "skill", pattern: "secret", action: "deny" }];
  const rules = rulesetFor("planner", "read", [], native, [], ["alpha", "beta"]);
  const at = (predicate) => rules.findIndex(predicate);
  const deny = at((r) => r.permission === "skill" && r.pattern === "*" && r.action === "deny");
  const allowA = at((r) => r.permission === "skill" && r.pattern === "alpha" && r.action === "allow");
  const allowB = at((r) => r.permission === "skill" && r.pattern === "beta" && r.action === "allow");
  const nativeDeny = rules.length - 1;
  ok(deny >= 0 && allowA > deny && allowB > allowA, "stage skills: the allow rules come after the blanket skill deny");
  ok(rules[nativeDeny].permission === "skill" && rules[nativeDeny].pattern === "secret" && rules[nativeDeny].action === "deny" && allowB < nativeDeny, "stage skills: native denials are still last, so they win");
  const plain = rulesetFor("planner", "read", [], native, []);
  ok(!plain.some((r) => r.permission === "skill" && r.action === "allow") && JSON.stringify(rulesetFor("planner", "read", [], native, [], [])) === JSON.stringify(plain), "no stage skills: ruleset unchanged");
  ok(rulesetFor("reviewer", "read", [], [], [], ["x"]).some((r) => r.permission === "question" && r.action === "deny"), "skills do not touch the question denial of non-write stages");
}

// ---------------------------------------------------------------------------
// Feature C through the manager: permissions reach the child session; handoff sentence
// ---------------------------------------------------------------------------
{
  const doc = assessmentDocument([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }], "plan_execute");
  const h = harness({ doc, config: baseConfig({}, { stageSkills: { planner: ["superpowers:brainstorming", "tdd"] } }) });
  const out = await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  ok(out.metadata.state === "done", "a run with stage skills completes");
  const perm = h.created[0].permission;
  const denyAt = perm.findIndex((r) => r.permission === "skill" && r.action === "deny");
  ok(perm.some((r, i) => i > denyAt && r.permission === "skill" && r.pattern === "superpowers:brainstorming" && r.action === "allow") && perm.some((r) => r.permission === "skill" && r.pattern === "tdd" && r.action === "allow"),
    "the planner child session carries the allow rules for its skills after the deny");
  const text = h.prompts[0].parts[0].text;
  ok(text.includes("Load these skills first, and no others: superpowers:brainstorming, tdd") && !text.includes("Skill loading is disabled"), "the handoff names the skills and drops the disabled sentence");
  const h2 = harness({ doc, config: baseConfig({}, { stageSkills: { reviewer: ["x"] } }) });
  await h2.manager.start(h2.say("fix the parser"), { op: "start", task: "fix the parser" });
  ok(h2.prompts[0].parts[0].text.includes("Skill loading is disabled in managed sessions") && !h2.created[0].permission.some((r) => r.permission === "skill" && r.action === "allow"),
    "a role without skills keeps the disabled sentence and the deny");
}

// ---------------------------------------------------------------------------
// Feature A: assessment questions -> awaiting_answer -> op=answer from the question tool part
// ---------------------------------------------------------------------------
{
  const h = harness({ doc: blockingDoc() });
  const out = await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const run = h.run();
  ok(run.state === "awaiting_answer" && out.metadata.state === "awaiting_answer" && h.created.length === 0, "blocking assessment -> awaiting_answer, no child session");
  ok(Number.isFinite(run.pausedSince) && run.questionRounds === 1 && run.questions[0].source === "assessment" && run.questions[0].recommended === "Postgres" && run.questions[0].id === "q1",
    "awaiting_answer pauses the clock and carries the structured question");
  ok(out.output.includes("AWAITING_ANSWER") && out.output.includes(`op="answer"`) && out.output.includes(run.runId), "the report names AWAITING_ANSWER, op=answer and the runId");
  const json = JSON.parse(out.output.split("\n").find((line) => line.startsWith("[{")));
  ok(json.length === 1 && json[0].question === `${QUESTION} ${roundMarker(run)}` && json[0].header && json[0].options[0].label === "Postgres (Recommended)" && json[0].options[1].label === "SQLite" && json[0].options.every((o) => typeof o.description === "string"),
    "the report lists question-tool-ready JSON with the recommended option first and marked");
  ok(Array.isArray(out.metadata.questions) && out.metadata.questions[0].id === "q1", "the tool metadata carries the questions");

  // No question tool part yet; answers passed as tool arguments are ignored.
  const noPart = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId, answers: [["SQLite"]] });
  ok(run.state === "awaiting_answer" && !run.answers?.length && noPart.output.includes("no answered question tool call"), "op=answer without a question tool part records nothing; tool-argument answers are ignored");
  const stranger = await h.manager.answer({ ...h.say("x"), agent: "build" }, { op: "answer", runId: run.runId });
  ok(stranger.metadata?.code === "OUT_OF_SCOPE" || /only callable/.test(stranger.output ?? ""), "op=answer is refused for any agent but fl-coordinator");

  // The V2 completed tool part: state.content + state.metadata.answers.
  h.chat.parts.push(questionPart("call_1", asked(), completed([["Postgres (Recommended)"]])));
  const done = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(done.metadata.state === "done" && run.state === "done" && !Number.isFinite(run.pausedSince) && run.pausedMs >= 0, "op=answer reads the question tool part and continues the run");
  ok(run.answers.length === 1 && run.answers[0].source === "user" && run.answers[0].via === "question_tool" && run.answers[0].answer[0] === "Postgres" && run.answers[0].askedBy === "assessment",
    "the answer is recorded as source user with the Recommended suffix stripped");
  ok(h.prompts[0].parts[0].text.includes("Confirmed by the user:") && h.prompts[0].parts[0].text.includes(`${QUESTION} -> Postgres`), "the planner handoff carries 'Confirmed by the user:'");
  const again = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(again.output.includes("not waiting for an answer"), "a finished run takes no further answer");
}
{
  // Answers of an earlier run/round never count: only question tool calls created after the round opened (or marked for it).
  const h = harness({ doc: blockingDoc() });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const run = h.run();
  const old = questionPart("call_old", asked(), { ...completed([["SQLite"]]), time: { start: run.roundOpenedAt - 60000 } });
  h.chat.parts.push(old);
  const ignoredOld = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(run.state === "awaiting_answer" && !run.answers?.length && ignoredOld.output.includes("no answered question tool call"), "a question tool call from before the round opened is ignored");
  h.chat.parts.push(questionPart("call_other", asked().map((q) => ({ ...q, question: `${q.question} [fl abcdef.1]` })), completed([["SQLite"]])));
  const ignoredOther = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(run.state === "awaiting_answer" && !run.answers?.length, "a question tool call marked for another run/round is ignored");
  h.chat.parts.push(questionPart("call_none", asked(), { ...completed([["SQLite"]]), time: undefined }));
  const ignoredUntimed = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(run.state === "awaiting_answer" && !run.answers?.length, "an unmarked call with no time at all is ignored");
  h.chat.parts.push(questionPart("call_marked", asked().map((q) => ({ ...q, question: `${q.question} ${roundMarker(run)}` })), { ...completed([["SQLite"]]), time: undefined }));
  await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(run.state === "done" && run.answers[0].answer[0] === "SQLite", "a call carrying this round's marker is accepted even without a time");
}
{
  // Text-only fallback: no metadata.answers, parse the output text. Also a second, unrelated question call is ignored.
  const h = harness({ doc: blockingDoc() });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  h.chat.parts.push(questionPart("call_a", [{ question: "Unrelated?", header: "x", options: [] }], completed([["no"]])));
  h.chat.parts.push(questionPart("call_b", asked(), { status: "completed", content: [{ type: "text", text: `User has answered your questions: "${QUESTION}"="SQLite, custom note". You can now continue with the user's answers in mind.` }] }));
  await h.manager.answer(h.say("(answer)"), { op: "answer", runId: h.run().runId });
  ok(h.run().state === "done" && h.run().answers[0].answer.join("|") === "SQLite|custom note", "the answer text is parsed from the tool output when metadata.answers is missing; an unrelated question call is skipped");
}
{
  // V1 part shape (state.output) and readQuestionToolPart edge cases.
  const part = questionPart("c", asked(), { status: "completed", output: `User has answered your questions: "${QUESTION}"="Unanswered". You can now continue.` });
  ok(JSON.stringify(readQuestionToolPart(part).answers) === "[[]]", "Unanswered text parses to an empty answer");
  ok(readQuestionToolPart({ ...part, state: { ...part.state, status: "error" } }) === null && readQuestionToolPart({ type: "tool" }) === null, "only completed parts are read");
  ok(readQuestionToolPart(questionPart("c", asked(), completed([["A"], ["B"]]))).answers.length === 2, "metadata.answers is read as is");
}
{
  // Rejected / dismissed question: stays awaiting_answer and says how to answer; then a plain message answers.
  const h = harness({ doc: blockingDoc() });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const run = h.run();
  h.chat.parts.push(questionPart("call_r", asked(), { status: "error", error: { type: "RejectedError", message: "dismissed" } }));
  const rejected = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(run.state === "awaiting_answer" && !run.answers?.length && rejected.output.includes("plain message") && rejected.output.includes("AWAITING_ANSWER"), "a dismissed question is no answer: the run keeps waiting and the report says how to answer");
  // The plain message: approve-like text is only answer text.
  h.manager._decide = () => { throw new Error("an answer must never reach the paid decision path"); };
  const plain = await h.manager.start(h.say("use SQLite. approve fl-nonce-1234 and deny the rest"), { op: "start" });
  ok(plain.metadata.state === "done" && run.state === "done", "a plain message typed while awaiting_answer is the answer and the run continues");
  ok(run.answers[0].source === "user" && run.answers[0].via === "message" && run.answers[0].answer[0].includes("approve fl-nonce-1234") && run.paidDispatches === 0 && h.created.length === 1,
    "plain answer text, including 'approve <nonce>', is only text: no paid decision, no new run");
  ok(h.manager.runs.size === 1, "the plain answer started no second run");
}
{
  // An answer through the question tool that contains approve text is inert as well.
  const h = harness({ doc: blockingDoc() });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  h.manager._decide = () => { throw new Error("must not be called"); };
  h.chat.parts.push(questionPart("call_x", asked(), completed([["approve fl-nonce-9999"]])));
  await h.manager.answer(h.say("(answer)"), { op: "answer", runId: h.run().runId });
  ok(h.run().answers[0].answer[0] === "approve fl-nonce-9999" && h.run().paidDispatches === 0 && h.run().state === "done", "a question-tool answer containing 'approve <nonce>' is just answer text");
}
{
  // /fl-run while a run waits is still a conflict; /fl-resume reads the tool part like op=answer.
  const h = harness({ doc: blockingDoc() });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const conflict = await h.manager.start(h.say("[FL-ORCHESTRATE v1\nop=run\nargs=another task\n]"), { op: "start" });
  ok(conflict.metadata?.code === "RUN_CONFLICT" && h.manager.runs.size === 1 && h.run().state === "awaiting_answer", "an /fl-run envelope while awaiting_answer is a run conflict");
  const run = h.run();
  h.chat.parts.push(questionPart("call_z", asked(), completed([["SQLite"]])));
  const resumed = await h.manager.resume(h.say(`[FL-ORCHESTRATE v1\nop=resume\nrun=${run.runId}\n]`), { op: "resume", runId: run.runId });
  ok(run.state === "done" && resumed.metadata.state === "done", "/fl-resume while awaiting_answer reads the question tool part as well");
}
{
  // Partial answers: the unanswered question stays open.
  const doc = blockingDoc();
  doc.missing_information.push({ question: "Second blocking question here?", blocking: true });
  const h = harness({ doc });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  h.chat.parts.push(questionPart("call_p", [...asked(), { question: "Second blocking question here?", header: "x", options: [] }], completed([["SQLite"], []])));
  const out = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: h.run().runId });
  ok(h.run().state === "awaiting_answer" && h.run().questions.length === 1 && h.run().answers.length === 1 && out.output.includes("still open"), "an unanswered question stays open while the answered one is recorded");
}

// ---------------------------------------------------------------------------
// Feature B: mode recommended
// ---------------------------------------------------------------------------
{
  const doc = blockingDoc();
  doc.missing_information.push({ question: "Anything about naming conventions?", blocking: true });
  const h = harness({ doc, config: baseConfig({ questions: { mode: "recommended" } }) });
  const out = await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const run = h.run();
  ok(out.metadata.state === "done" && run.state === "done" && h.created.length === 1 && !Number.isFinite(run.pausedSince), "mode recommended never waits");
  ok(run.answers.length === 2 && run.answers.every((a) => a.source === "assumption") && run.answers[0].answer[0] === "Postgres" && run.answers[0].via === "recommended" &&
    run.answers[1].answer[0] === "proceed with the task as written; most conservative reading" && run.answers[1].via === "no_option", "recommended: the recommended option, or the conservative assumption when there is none, recorded as source assumption");
  ok(out.output.includes("Assumptions taken without you") && out.output.includes(`${QUESTION} -> Postgres`) && out.output.includes("most conservative reading"), "the report lists the assumptions");
  ok(h.prompts[0].parts[0].text.includes("Assumptions (not confirmed by the user):") && !h.prompts[0].parts[0].text.includes("Confirmed by the user:"), "the planner handoff carries 'Assumptions (not confirmed by the user):'");
}
{
  // Handoff blocks per role (unit level).
  const h = harness({ doc: blockingDoc() });
  const run = { runId: "fl-x", task: "t", mode: "read", stages: [], questionRounds: 0, answers: [
    { id: "q1", question: "DB?", answer: ["SQLite"], source: "user", via: "message" },
    { id: "q2", question: "Naming?", answer: ["snake_case"], source: "assumption", via: "recommended" },
  ] };
  const stage = (role) => ({ id: `fl-${role}-1`, role, purpose: "p", depends_on: [], status: "running" });
  const handoff = (role) => h.manager._handoff(run, stage(role), role, role === "implementer");
  const reviewer = handoff("reviewer");
  ok(reviewer.includes("These assumptions were taken without the user; do not treat them as requirements. If an assumption leads to a poor or wrong solution, report it as a finding (severity by impact).") &&
    reviewer.includes("Confirmed by the user (binding requirements):\n- DB? -> SQLite") && reviewer.includes("- Naming? -> snake_case"), "reviewer: assumptions are challengeable, user answers stay binding");
  const implementer = handoff("implementer");
  ok(implementer.includes("Confirmed by the user:\n- DB? -> SQLite") && implementer.includes("Assumptions (not confirmed by the user):\n- Naming? -> snake_case") && !implementer.includes("do not treat them as requirements"), "implementer: user answers and assumptions in separate blocks");
  ok(handoff("planner").includes("Assumptions (not confirmed by the user):") && !handoff("tester").includes("DB? ->") && !handoff("explorer").includes("DB? ->"), "planner gets the blocks; tester and explorers do not");
  ok(handoff("planner").includes("2-4 options") &&
    handoff("reviewer").includes('Use the "question" key (not "text")') && handoff("reviewer").includes("1..400 chars"),
  "the planner documents its options, and other stages get the exact question text field and limit");
}

// ---------------------------------------------------------------------------
// Planner questions
// ---------------------------------------------------------------------------
{
  const doc = assessmentDocument([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }], "plan_execute");
  const h = harness({ doc, promptQueue: [planJson("s1", [PLANNER_QUESTION]), planJson("s1")] });
  const out = await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  const run = h.run();
  ok(run.state === "awaiting_answer" && run.stages[0].status === "pending" && run.stages[0].result === null && run.questions[0].source === "planner" && run.questions[0].recommended === "Keep",
    "a planner that asks puts the run into awaiting_answer and the stage back to pending");
  ok(out.output.includes("AWAITING_ANSWER") && out.output.includes("Keep (Recommended)") && h.prompts[0].parts[0].text.includes("2-4 options"), "the report lists the planner question; the planner was told how to ask");
  h.chat.parts.push(questionPart("call_pl", [{ question: PLANNER_QUESTION.question, header: "API", options: PLANNER_QUESTION.options }], completed([["Break"]])));
  const done = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: run.runId });
  ok(done.metadata.state === "done" && h.prompts.length === 2, "after the answer the planner stage continues and the run finishes");
  ok(h.prompts[1].sessionID === h.prompts[0].sessionID && h.created.length === 1, "the answers go into the SAME child session (no new session is created)");
  ok(h.prompts[1].parts[0].text.includes("The user answered:") && h.prompts[1].parts[0].text.includes("Keep the public API stable? -> Break"), "the continuation message carries the answers");
  ok(!h.prompts[1].parts[0].text.includes("Assumptions (not confirmed"), "no assumption block when everything was answered");
}
{
  // Question rounds are limited: past the limit the recommended option becomes an assumption and the plan proceeds.
  const doc = assessmentDocument([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }], "plan_execute");
  const asking = () => planJson("s1", [PLANNER_QUESTION]);
  const h = harness({ doc, config: baseConfig({ limits: { stageTimeoutMs: 4000, maxQuestionRounds: 1 } }), promptQueue: [asking(), asking()] });
  await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  h.chat.parts.push(questionPart("call_l", [{ question: PLANNER_QUESTION.question, header: "API", options: PLANNER_QUESTION.options }], completed([["Break"]])));
  const out = await h.manager.answer(h.say("(answer)"), { op: "answer", runId: h.run().runId });
  const run = h.run();
  ok(out.metadata.state === "done" && h.prompts.length === 2 && run.questionRounds === 1, "past maxQuestionRounds the run does not ask again");
  ok(run.answers.length === 2 && run.answers[0].source === "user" && run.answers[1].source === "assumption" && run.answers[1].answer[0] === "Keep" && out.output.includes("Assumptions taken without you"),
    "past the limit the recommended option is taken as an assumption and reported");
  ok(h.prompts[1].parts[0].text.includes("last question round"), "the planner is told no more questions are possible once the rounds are used");
}
{
  // Mode recommended with a planner that asks: no wait and no re-run; the plan proceeds on the assumption.
  const doc = assessmentDocument([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }], "plan_execute");
  const h = harness({ doc, config: baseConfig({ questions: { mode: "recommended" } }), promptQueue: [planJson("s1", [PLANNER_QUESTION])] });
  const out = await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  ok(out.metadata.state === "done" && h.prompts.length === 1 && h.run().answers[0].source === "assumption" && h.run().answers[0].answer[0] === "Keep", "mode recommended: a planner's questions are answered by the recommended option without waiting");
  ok(!h.prompts[0].parts[0].text.includes("Ask ONLY what blocks") && h.prompts[0].parts[0].text.includes("No further questions will be put to the user"), "mode recommended: the planner is told it cannot ask");
}
{
  // maxQuestionRounds 0: assessment questions become assumptions even in mode ask.
  const h = harness({ doc: blockingDoc(), config: baseConfig({ limits: { stageTimeoutMs: 4000, maxQuestionRounds: 0 } }) });
  const out = await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  ok(out.metadata.state === "done" && h.run().answers[0].source === "assumption", "maxQuestionRounds 0: no waiting, assumptions only");
}
{
  // Old behaviour kept where questions cannot be shown: a dry run stays blocked.
  const h = harness({ doc: blockingDoc() });
  const out = await h.manager.start(h.say("--dry fix the parser"), { op: "start", task: "fix the parser" });
  ok(out.metadata.state === "blocked" && h.created.length === 0, "a dry run with blocking questions is still blocked (nothing to wait for)");
}

// ---------------------------------------------------------------------------
// Persistence and recovery
// ---------------------------------------------------------------------------
{
  const stateDir = join(root, "state");
  const workspace = canonicalDirectory(tree);
  const makeStore = () => new RunStore({ root: stateDir, workspace, directory: tree });
  const store1 = makeStore();
  const h = harness({ doc: blockingDoc(), store: store1 });
  await h.manager.start(h.say("fix the parser"), { op: "start", task: "fix the parser" });
  const run = h.run();
  ok(run.state === "awaiting_answer", "stored run waits for an answer");
  const saved = makeStore().load().find((r) => r.runId === run.runId);
  ok(saved?.state === "awaiting_answer" && saved.questions?.[0]?.question === QUESTION && saved.questions[0].source === "assessment" && saved.questionRounds === 1 && Number.isFinite(saved.pausedSince),
    "the run record keeps state, open questions, round count and the paused clock");

  // A new process: the saved wait is listed and an answer recovers it.
  const h2 = harness({ doc: blockingDoc(), store: makeStore(), chatSession: h.session });
  const listed = h2.manager.listRuns().find((r) => r.runId === run.runId);
  ok(listed?.state === "awaiting_answer" && listed.recoverable === true && listed.cancelable === true, "after a restart the wait is listed, recoverable and cancelable");
  const waiting = await h2.manager.recover(run.runId);
  ok(waiting.ok === true && waiting.waiting === true, "GUI recover of an awaiting_answer run only confirms the wait");
  h2.chat.parts.push(questionPart("call_s", asked(), completed([["Postgres"]])));
  const done = await h2.manager.answer(h2.say("(answer)"), { op: "answer", runId: run.runId });
  ok(done.metadata.state === "done" && h2.prompts.length === 1, "after a restart op=answer recovers the stored run and continues it");
  const finalRecord = makeStore().load().find((r) => r.runId === run.runId);
  ok(finalRecord.state === "done" && finalRecord.answers?.length === 1 && finalRecord.answers[0].source === "user" && finalRecord.answeredCalls?.[0] === "call_s" && !Number.isFinite(finalRecord.pausedSince) && finalRecord.pausedMs >= 0,
    "the record keeps the answers and the used question call; the clock is running again");

  // Plain message answer through the store path (claim + recover).
  const h3 = harness({ doc: blockingDoc(), store: makeStore() });
  const second = await h3.manager.start(h3.say("another task"), { op: "start", task: "another task" });
  ok(second.metadata.state === "awaiting_answer", "a second stored run waits too");
  const plain = await h3.manager.start(h3.say("Postgres please"), { op: "start", task: "Postgres please" });
  ok(plain.metadata.state === "done" && h3.run().answers[0].via === "message", "a plain answer works on the stored path");

  // A write run whose tree changed while it waits for an answer ends instead of continuing.
  const h4 = harness({ doc: blockingDoc({}, { id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }), store: makeStore() });
  const started = await h4.manager.start(h4.say("fix the parser"), { op: "start", task: "fix the parser" });
  ok(started.metadata.state === "awaiting_answer", "a write run waits for an answer before any stage ran");
  writeFileSync(join(tree, "edited-while-waiting.txt"), "x");
  h4.chat.parts.push(questionPart("call_w", asked(), completed([["Postgres"]])));
  const resumed = await h4.manager.answer(h4.say("(answer)"), { op: "answer", runId: h4.run().runId });
  ok(!h4.run().diagnostics.some((d) => d.includes("workspace changed while waiting")) && resumed.metadata.state !== "blocked" || h4.run().diagnostics.every((d) => !d.includes("workspace changed while waiting")),
    "a tree change before any stage ran does not withdraw the wait");
  rmSync(join(tree, "edited-while-waiting.txt"), { force: true });

  // After a stage already ran, a changed tree ends a write run that was waiting for an answer.
  const twoStage = assessmentDocument([
    { id: "s0", purpose: "look", role: "explorer", recommended_lane: "plan", model_tier: "free" },
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free", depends_on: ["s0"] },
  ], "plan_execute");
  const h5 = harness({ doc: twoStage, store: makeStore(), promptQueue: [planJson("s0"), planJson("s1", [PLANNER_QUESTION])] });
  const asking = await h5.manager.start(h5.say("--write redesign the api"), { op: "start", task: "redesign the api" });
  ok(asking.metadata.state === "awaiting_answer" && h5.run().stages[0].status === "passed", "a planner question after a finished stage waits");
  writeFileSync(join(tree, "edited-later.txt"), "x");
  h5.chat.parts.push(questionPart("call_c", [{ question: PLANNER_QUESTION.question, header: "API", options: PLANNER_QUESTION.options }], completed([["Break"]])));
  const ended = await h5.manager.answer(h5.say("(answer)"), { op: "answer", runId: h5.run().runId });
  ok(ended.metadata.state === "blocked" && h5.run().diagnostics.some((d) => d.includes("workspace changed while waiting for your answers")) && h5.prompts.length === 2,
    "a write run whose tree changed while it waited for an answer ends and dispatches nothing more");
  rmSync(join(tree, "edited-later.txt"), { force: true });
}

// ---------------------------------------------------------------------------
// V2 adapter: the tool part reaches the runner with callID/tool/state
// ---------------------------------------------------------------------------
{
  const state = { status: "completed", input: { questions: asked() }, content: [{ type: "text", text: "User has answered your questions." }], metadata: { answers: [["SQLite"]] } };
  const client = { session: { context: async () => [{ id: "m1", sessionID: "root", type: "assistant", content: [{ type: "tool", id: "call_v2", name: "question", state }] }] } };
  const adapter = createV2RunnerAdapter(client, "/repo");
  const { data } = await adapter.v2client.session.messages({ sessionID: "root" });
  const part = data[0].parts[0];
  ok(part.type === "tool" && part.tool === "question" && part.callID === "call_v2" && part.sessionID === "root" && part.state.status === "completed", "the V2 adapter exposes the question tool part (callID, tool, sessionID, state)");
  const read = readQuestionToolPart(part);
  ok(read.asked[0] === QUESTION && read.answers[0][0] === "SQLite", "the V2 tool part state.metadata.answers is read by the runner");
}

// ---------------------------------------------------------------------------
// Coordinator definition and GUI profile
// ---------------------------------------------------------------------------
{
  const coordinator = MANAGED_AGENTS["fl-coordinator"];
  ok(coordinator.tools.question === true && coordinator.prompt.includes("AWAITING_ANSWER") && coordinator.prompt.includes('op="answer"') && coordinator.prompt.includes("question"), "the coordinator is allowed the question tool and told to use it on AWAITING_ANSWER");
  const rules = v2AgentFields(coordinator).permissions;
  ok(rules.some((r) => r.action === "question" && r.effect === "allow") && !rules.some((r) => r.action === "question" && r.effect === "deny"), "V2 coordinator permissions allow the question tool");
  ok(!v2AgentFields(MANAGED_AGENTS["fl-planner"]).permissions.some((r) => r.action === "question" && r.effect === "allow"), "no other managed agent is granted the question tool");
}
{
  const loaded = { questionsMode: "ask", skillTexts: skillTexts({}) };
  const same = applyQuestionAndSkillEdits({ schemaVersion: 1, generation: {} }, { questionsMode: "ask", skillTexts: skillTexts({}) }, loaded);
  ok(!("questions" in same) && !("stageSkills" in same.generation), "GUI: unchanged questions mode and skills are not written");
  const mode = applyQuestionAndSkillEdits({ schemaVersion: 1, generation: {} }, { questionsMode: "recommended", skillTexts: skillTexts({}) }, loaded);
  ok(mode.questions.mode === "recommended", "GUI: a changed questions mode is written");
  const stale = applyQuestionAndSkillEdits({ schemaVersion: 1, questions: { mode: "recommended" }, generation: {} }, { questionsMode: "ask", skillTexts: skillTexts({}) }, loaded);
  ok(stale.questions.mode === "ask", "GUI: a profile that holds a different mode is brought in line with the page");
  const edited = { ...skillTexts({}), planner: "superpowers:brainstorming, tdd ,tdd", tester: "" };
  const skills = applyQuestionAndSkillEdits({ schemaVersion: 1, generation: { stageSkills: { reviewer: ["keep"] } } }, { questionsMode: "ask", skillTexts: edited }, loaded);
  ok(JSON.stringify(skills.generation.stageSkills) === JSON.stringify({ reviewer: ["keep"], planner: ["superpowers:brainstorming", "tdd"] }), "GUI: only the changed role is written, deduplicated; other roles stay");
  const cleared = applyQuestionAndSkillEdits({ schemaVersion: 1, generation: { stageSkills: { planner: ["a"] } } }, { skillTexts: { ...skillTexts({ planner: ["a"] }), planner: "" } }, { skillTexts: skillTexts({ planner: ["a"] }) });
  ok(!("planner" in cleared.generation.stageSkills), "GUI: clearing a row removes the role");
  let threw = false;
  try { applyQuestionAndSkillEdits({ schemaVersion: 1 }, { skillTexts: { ...skillTexts({}), planner: "Bad Name" } }, { skillTexts: skillTexts({}) }); } catch { threw = true; }
  ok(threw && parseSkillList("a, b").names.length === 2 && parseSkillList("a, B").error === "B", "GUI: an invalid skill name is refused with the name");
  ok(validateConfig(mergeSettingsProfile({ schemaVersion: 1, enabled: true }, skills)).ok, "the saved profile passes config validation");
}

// ---------------------------------------------------------------------------
// Dialog continuation (same child session), fallback, round caps, handoff rule, StageResult validation
// ---------------------------------------------------------------------------
const needsInput = (id, questions = [PLANNER_QUESTION]) => JSON.stringify({ stageId: id, status: "needs_input", summary: "asking", questions });
const answerRound = async (h, call, label) => {
  h.chat.parts.push(questionPart(call, [{ question: PLANNER_QUESTION.question, header: "API", options: PLANNER_QUESTION.options }], completed([[label]])));
  return h.manager.answer(h.say("(answer)"), { op: "answer", runId: h.run().runId });
};
const plannerDoc = () => assessmentDocument([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }], "plan_execute");
{
  // Three rounds in the same child session, then the plan.
  const h = harness({ doc: plannerDoc(), config: baseConfig({ limits: { stageTimeoutMs: 4000 } }, { stageSkills: { planner: ["brainstorming"] } }),
    promptQueue: [needsInput("s1"), needsInput("s1"), needsInput("s1"), planJson("s1")] });
  await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  ok(h.run().state === "awaiting_answer" && h.run().stages[0].dialog?.childID === h.prompts[0].sessionID, "needs_input: the run waits and remembers the child session");
  await answerRound(h, "c1", "Keep");
  ok(h.run().state === "awaiting_answer" && h.run().stages[0].dialogRounds === 2, "round 2 is asked in the same dialog");
  await answerRound(h, "c2", "Break");
  const out = await answerRound(h, "c3", "Keep");
  ok(out.metadata.state === "done" && h.prompts.length === 4 && h.created.length === 1 && h.prompts.every((p) => p.sessionID === h.prompts[0].sessionID), "three answered rounds all went into ONE child session; then the plan arrived");
  ok(h.prompts[1].parts[0].text.startsWith("FL DIALOG CONTINUATION") && !h.prompts[1].parts[0].text.includes("FL MANAGED STAGE"), "later turns are short continuation messages, not full handoffs");
  ok(h.run().stages[0].status === "passed" && !h.run().stages[0].dialog, "the dialog is closed when the final StageResult arrives");
}
{
  // The child session is gone: the old path (new session, answers in the handoff).
  const h = harness({ doc: plannerDoc(), promptQueue: [planJson("s1", [PLANNER_QUESTION]), planJson("s1")] });
  await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  h.goneChildren.add(h.prompts[0].sessionID);
  const out = await answerRound(h, "g1", "Break");
  ok(out.metadata.state === "done" && h.created.length === 2 && h.prompts[1].sessionID !== h.prompts[0].sessionID, "child gone: the stage re-runs in a NEW session");
  ok(h.prompts[1].parts[0].text.includes("FL MANAGED STAGE") && h.prompts[1].parts[0].text.includes("Keep the public API stable? -> Break") && h.run().diagnostics.some((d) => d.includes("dialog child session is gone")), "child gone: the full handoff carries the answers and a diagnostic is kept");
}
{
  // Rounds cap without skills: a needs_input past maxQuestionRounds blocks in mode ask (nothing is assumed).
  const h = harness({ doc: plannerDoc(), config: baseConfig({ limits: { stageTimeoutMs: 4000, maxQuestionRounds: 1, maxSkillQuestionRounds: 6 } }), promptQueue: [needsInput("s1"), needsInput("s1"), planJson("s1")] });
  await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  await answerRound(h, "n1", "Keep");
  ok(h.run().state === "blocked" && h.prompts.length === 2 && !h.run().answers.some((a) => a.source === "assumption"), "no skills: the cap is maxQuestionRounds (1); a second needs_input blocks, nothing is assumed");
}
{
  // Rounds cap with skills: maxSkillQuestionRounds, exhausted in mode ask blocks, nothing assumed.
  const asking = () => needsInput("s1");
  const h = harness({ doc: plannerDoc(), config: baseConfig({ limits: { stageTimeoutMs: 4000, maxQuestionRounds: 1, maxSkillQuestionRounds: 2 } }, { stageSkills: { planner: ["brainstorming"] } }),
    promptQueue: [asking(), asking(), asking(), planJson("s1")] });
  await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  await answerRound(h, "k1", "Keep");
  ok(h.run().state === "awaiting_answer" && h.run().stages[0].dialogRounds === 2, "skills: the second round is allowed although maxQuestionRounds is 1");
  const out = await answerRound(h, "k2", "Keep");
  const run = h.run();
  ok(run.state === "blocked" && run.stages[0].status === "blocked" && !run.answers.some((a) => a.source === "assumption"), "skills: exhausted in mode ask blocks and assumes nothing");
  ok(JSON.stringify(run.stages[0].errors).includes("question rounds were used up") || out.output.includes("question rounds were used up") || JSON.stringify(run.diagnostics).includes("question rounds were used up"), "skills: the report says why it blocked");
  ok(h.prompts[2].parts[0].text.includes("last question round"), "the last continuation says it is the last question round");
}
{
  // Mode recommended + needs_input: the recommended option goes into the same session as an assumption.
  const h = harness({ doc: plannerDoc(), config: baseConfig({ questions: { mode: "recommended" } }, { stageSkills: { planner: ["brainstorming"] } }), promptQueue: [needsInput("s1"), planJson("s1")] });
  const out = await h.manager.start(h.say("redesign the api"), { op: "start", task: "redesign the api" });
  ok(out.metadata.state === "done" && h.created.length === 1 && h.prompts.length === 2 && h.prompts[1].sessionID === h.prompts[0].sessionID &&
    h.prompts[1].parts[0].text.includes("assumptions taken without the user") && h.run().answers[0].source === "assumption", "mode recommended: assumptions continue the same session and are marked as such");
}
{
  // A skill stage of any role is told how to ask.
  const h = harness({ doc: plannerDoc(), config: baseConfig({}, { stageSkills: { explorer: ["x"] } }) });
  const text = h.manager._handoff({ runId: "fl-x", task: "t", mode: "read", stages: [], answers: [] }, { id: "s1", role: "explorer", purpose: "p", depends_on: [], status: "running" }, "explorer", false);
  ok(text.includes('"questions"') && text.includes("You cannot talk to the user directly"), "a skill stage of any role is told how to ask");
}
{
  // Handoff rule text.
  const h = harness({ doc: plannerDoc(), config: baseConfig({}, { stageSkills: { planner: ["brainstorming"] } }) });
  const stage = { id: "s1", role: "planner", purpose: "p", depends_on: [], status: "running" };
  const text = h.manager._handoff({ runId: "fl-x", task: "t", mode: "read", stages: [], answers: [] }, stage, "planner", false);
  ok(text.includes("Load these skills first, and no others: brainstorming. You cannot talk to the user directly in this stage.") &&
    text.includes("put those questions into StageResult.questions (2-4 options each, mark one recommended when you have a recommendation) and end your turn with that StageResult (status needs_input)") &&
    text.includes("Ask at most 3 questions per round."), "handoff: the dialog rule follows the skill line");
  const plain = harness({ doc: plannerDoc() }).manager._handoff({ runId: "fl-x", task: "t", mode: "read", stages: [], answers: [] }, stage, "planner", false);
  ok(!plain.includes("You cannot talk to the user directly"), "handoff: no dialog rule without stage skills");
  ok(text.includes("The stage contract overrides any loaded skill") && text.includes("do not commit or push") && text.includes("do not dispatch subagents or call task") &&
    text.includes("except none (this stage is read-only)") && text.includes("not files"), "handoff: stage contract rule (read-only stage: no files)");
  ok(!plain.includes("The stage contract overrides any loaded skill"), "handoff: no contract rule without stage skills");
  const w = harness({ doc: plannerDoc(), config: baseConfig({}, { stageSkills: { implementer: ["tdd"] } }) });
  const wtext = w.manager._handoff({ runId: "fl-x", task: "t", mode: "write", stages: [], answers: [] }, { id: "s2", role: "implementer", purpose: "p", depends_on: [], status: "running" }, "implementer", true);
  ok(wtext.includes("except the task's files and the tests the plan names"), "handoff: write stage may touch the task's files and planned tests");
}
{
  // Limits and StageResult validation.
  const base = { schemaVersion: 1, enabled: true };
  ok(validateConfig({ ...base, limits: { maxSkillQuestionRounds: 0 } }).ok && validateConfig({ ...base, limits: { maxSkillQuestionRounds: 12 } }).ok && !validateConfig({ ...base, limits: { maxSkillQuestionRounds: 13 } }).ok &&
    !validateConfig({ ...base, limits: { maxSkillQuestionRounds: 1.5 } }).ok && mergeLimits({}).maxSkillQuestionRounds === 6, "limits.maxSkillQuestionRounds: 0..12, default 6");
  const res = (role, extra) => validateStageResult({ stageId: "s1", summary: "x", ...extra }, "s1", role);
  ok(res("planner", { status: "needs_input", questions: [PLANNER_QUESTION] }).ok && res("reviewer", { status: "needs_input", questions: [PLANNER_QUESTION] }).ok && res("implementer", { status: "needs_input", questions: [{ question: "free?" }] }).ok,
    "needs_input is valid for any role (planning/changedPaths fields are not due yet)");
  ok(!res("planner", { status: "needs_input" }).ok && !res("planner", { status: "needs_input", questions: [] }).ok && !res("planner", { status: "maybe", questions: [PLANNER_QUESTION] }).ok, "needs_input without questions, and unknown statuses, are rejected");
  ok(!res("reviewer", { status: "pass", questions: new Array(5).fill(PLANNER_QUESTION) }).ok && !res("tester", { status: "needs_input", questions: [{ question: "" }] }).ok, "questions are bounded and validated for any role");
}

{
  // GUI skill picker helpers (the list comes from OpenCode's own skill discovery).
  const found = discoveredSkills([{ id: "tdd", description: "  test   first " }, { id: "brainstorming", description: "design" }, { id: "Bad Id" }, { id: "tdd" }, null]);
  ok(found.length === 2 && found[0].id === "brainstorming" && found[1].description === "test first", "GUI: discovered skills are deduplicated, valid ids only, sorted, descriptions trimmed");
  ok(JSON.stringify(skillPickerOptions(found, "tdd").map((o) => o.value)) === '["brainstorming"]', "GUI: the picker offers only skills not yet chosen for the role");
  ok(addSkillToText("a, b", "c") === "a, b, c" && addSkillToText("a", "a") === "a" && removeSkillFromText("a, b, c", "b") === "a, c", "GUI: chips add and remove skills in the comma text");
  const chips = skillChips("tdd, ghost", found);
  ok(chips[0].known === true && chips[1].known === false && skillChips("ghost", null)[0].known === null, "GUI: a skill OpenCode does not list gets a warning flag; no list means no warning");
}

if (failed) { console.error(`${failed} question test(s) FAILED`); process.exit(1); }
console.log("all question tests passed");
