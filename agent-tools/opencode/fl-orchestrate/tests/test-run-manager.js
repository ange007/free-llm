// fl-orchestrate tests: RunManager end-to-end with fake SDK clients (offline).
import { assessmentDocument } from "./assessment-fixture.js";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager } from "../runner.js";
import { RunStore } from "../run-store.js";
import { legacyConfig } from "./legacy-policy.js";
import { canonicalDirectory } from "../workspace-state.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}

const NOW = () => Date.now();
const WORKTREE = mkdtempSync(join(tmpdir(), "fl-run-manager-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));
mkdirSync(join(WORKTREE, "src"));
writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");


const CONFIG = {
  schemaVersion: 1,
  enabled: true,
  policy: "free_first",
  writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: {
    providerId: "free-llm",
    lanes: { plan: "plan", code: "code", agent: "agent", review: "review", strong: "strong", paidPlan: "paid-plan", paidReview: "paid-review", incPlan: "inc-plan", incCode: "inc-code", incReview: "inc-review" },
    roleAlternates: { implementer: ["agent"] },
    capabilityMaxAgeSec: 86400,
    planCritic: { enabled: false }, // exercised by its own block below; elsewhere it would add a reviewer child
  },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 2 },
};

const SNAPSHOT = {
  schemaVersion: 1,
  gatewayOrigin: "free-llm-gateway",
  generatedAt: new Date(NOW()).toISOString(),
  lanes: {
    review: { priceClass: "free", toolCall: true, contextTokens: 16384, outputTokens: 4096 },
    plan: { priceClass: "free", toolCall: true, contextTokens: 16384, outputTokens: 4096 },
    code: { priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192 },
    agent: { priceClass: "free", toolCall: true, contextTokens: 262144, outputTokens: 16384 },
    strong: { priceClass: "free", toolCall: true, contextTokens: 32768, outputTokens: 4096 },
    paidPlan: { priceClass: "premium", toolCall: true, contextTokens: 65536, outputTokens: 8192 },
    paidReview: { priceClass: "premium", toolCall: true, contextTokens: 65536, outputTokens: 8192 },
    // band "included" (subscription): not the dearer default of a bare priceClass "premium".
    incPlan: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 65536, outputTokens: 8192 },
    incCode: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 65536, outputTokens: 8192 },
    incReview: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 65536, outputTokens: 8192 },
  },
};

const makeDoc = (stages, strategy = "plan_execute") => assessmentDocument(stages, strategy);
const planResult = (id) =>
  JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [] });
const implResult = (id, changed = ["src/a.js"]) =>
  JSON.stringify({ stageId: id, status: "pass", summary: "implemented", evidence: [{ kind: "diff", ref: "src/a.js", observation: "verified" }], changedPaths: changed, unverified: [] });
const implChanges = (id) =>
  JSON.stringify({ stageId: id, status: "changes", summary: "needs fix", findings: [{ severity: "warning", message: "style issue" }], changedPaths: ["src/a.js"], unverified: [] });
const reviewResult = (id) =>
  JSON.stringify({ stageId: id, status: "pass", summary: "reviewed", evidence: [{ kind: "file", ref: "src/a.js", observation: "read and checked" }], findings: [], unverified: [] });

let childSeq = 0;
function makeV2(impl = {}) {
  const calls = { create: [], prompt: [], abort: [], diff: [] };
  const promptQueue = impl.promptQueue ? [...impl.promptQueue] : null;
  const v2 = {
    app: {
      agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"]
        .map((name) => ({ name, permission: [] })),
    },
    session: {
      create: async (args) => {
        calls.create.push(args);
        if (impl.beforeCreate) await impl.beforeCreate();
        return { id: `ses_child_${++childSeq}` };
      },
      prompt: async (args) => {
        calls.prompt.push(args);
        const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1];
        if (stage?.startsWith("fl-tester-") && !impl.overrideTester) {
          return { info: { parentID: "msg_child_user" }, parts: [{type:"text", text: JSON.stringify({stageId:stage,status:"pass",summary:"checked", tests:[{command:"node --test",status:"passed",exitCode:0}]})}] };
        }
        if (stage?.startsWith("fl-reviewer-") && !impl.overrideReview) {
          return { info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: reviewResult(stage) }] };
        }
        if (impl.promptFn) return impl.promptFn(args, calls, () => promptQueue && promptQueue.shift());
        const next = promptQueue && promptQueue.shift();
        return { info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: next ?? planResult("s1") }] };
      },
      messages: async ({ sessionID }) => [{
        info: { role: "assistant", sessionID },
        parts: (impl.nativeParts ?? [
          { tool: "bash", state: { status: "completed", input: {command:"node --test"}, metadata:{exit:0} } },
          { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
        ]).map((part) => ({ type: "tool", sessionID, ...part })),
      }],
      diff: async (args) => {
        calls.diff.push(args);
        if (args.messageID !== "msg_child_user") return [];
        return impl.diff ?? [{ file: "src/a.js" }];
      },
      abort: async (args) => {
        calls.abort.push(args);
        return impl.abortFn ? await impl.abortFn(args) : true;
      },
    },
    _calls: calls,
  };
  return v2;
}

function makeClient(messages) {
  return {
    session: {
      message: async ({ path }) => ({ data: messages[path.messageID] ?? null }),
    },
    app: { log: async () => ({ data: null }) },
  };
}
const RUN_ENV = (args) => `[FL-ORCHESTRATE v1\nop=run\nargs=${args}\n]`;
const RESUME_ENV = (runId, note) => `[FL-ORCHESTRATE v1\nop=resume\nrun=${runId}${note ? " " + note : ""}\n]`;
function makeMessages(envelopeText) {
  return {
    msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
    msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: envelopeText }] },
  };
}
const CTX = { sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" };

const bandOfStage = (s) => s.band ?? "free";
function makeManager({ messages = makeMessages(RUN_ENV("fix the parser")), v2 = makeV2(), doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }]), policy = "free_first", enabled = true, configOverrides = {}, store = false, now = NOW, refreshSnapshot } = {}) {
  const assessment = {
    assess: async () => ({ ok: true, doc, diagnostics: {} }),
  };
  const config = legacyConfig({ ...CONFIG, ...configOverrides, policy, enabled, generation: { ...CONFIG.generation, ...(configOverrides.generation ?? {}) } }, doc.recommendation?.stages);
  const mgr = new RunManager({
    store,
    client: makeClient(messages),
    v2client: v2,
    directory: WORKTREE,
    worktree: WORKTREE,
    config,
    assessment,
    capabilitySnapshot: SNAPSHOT,
    now,
    refreshSnapshot,
    log: () => {},
  });
  return { mgr, v2 };
}

{
  const doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }]);
  doc.missing_information.push({ question: "What is the acceptance criterion?", blocking: true });
  const { mgr, v2 } = makeManager({ doc });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "awaiting_answer", "blocking assessment waits for the user's answers (awaiting_answer) instead of ending the run");
  ok(v2._calls.create.length === 0, "blocking assessment creates no child sessions");
}

{
  const doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_required" }]);
  const { mgr, v2 } = makeManager({
    doc,
    v2: makeV2({ promptQueue: [planResult("s1")] }),
    configOverrides: { generation: { paidRoleLanes: { planner: "paidPlan" }, laneVariants: { paidPlan: "high" }, laneProviders: { paidPlan: "connected" }, escalation: { mode: "auto" } } },
  });
  // legacy paidRoleLanes + laneVariants migrate into a priced lane route { lane, variant } (variant used when the catalog lists it)
  mgr.modelVariants = { paidPlan: ["high"] };
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && v2._calls.create[0]?.model?.id === "paid-plan",
    "Assessment premium_required automatically routes to the configured, verified paid lane");
  ok(mgr.runs.values().next().value.paidDispatches === 1 && out.output.includes("paid model sessions: 1/4"),
    "paid child sessions are counted against the per-run budget");
  ok(v2._calls.create[0]?.model?.variant === "high" && v2._calls.prompt[0]?.variant === "high",
    "configured reasoning variant reaches paid session creation and prompt");
  ok(v2._calls.create[0]?.model?.providerID === "connected" && v2._calls.prompt[0]?.model?.providerID === "connected",
    "paid route uses its selected provider in both session and prompt");
}

{
  const doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" }]);
  const { mgr, v2 } = makeManager({
    doc,
    policy: "balanced",
    v2: makeV2({ promptQueue: [planResult("s1")] }),
    configOverrides: { generation: { paidRoleLanes: { planner: "paidPlan" }, escalation: { mode: "auto" } } },
  });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && v2._calls.create[0]?.model?.id === "paid-plan",
    "balanced policy follows Assessment premium_preferred for planning when escalation.mode is auto");
}

{
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_required" },
    { id: "s2", purpose: "review", role: "reviewer", depends_on: ["s1"], recommended_lane: "review", model_tier: "premium_required" },
  ]);
  const { mgr, v2 } = makeManager({
    doc,
    v2: makeV2({ promptQueue: [planResult("s1"), reviewResult("s2")] }),
    configOverrides: {
      generation: { paidRoleLanes: { planner: "paidPlan", reviewer: "paidReview" }, escalation: { mode: "auto" } },
      limits: { maxPaidDispatches: 1 },
    },
  });
  const out = await mgr.start(CTX, { op: "start" });
  const capRun = mgr.runs.values().next().value;
  const reviewer = capRun.stages.find((s) => s.id === "s2");
  ok(out.metadata.state === "done" && v2._calls.create.length === 2 && capRun.paidDispatches === 1,
    "paid dispatch cap: the second paid Start dispatches no paid child (the first used the only session)");
  ok(reviewer.band === "free" && /limit reached/.test(reviewer.startFallback ?? "") && reviewer.result.unverified.some((u) => u.startsWith("not independently reviewed (paid reviewer unavailable:")),
    "paid dispatch cap: the reviewer falls back to free and is marked not independently reviewed, naming the limit");
}

// A) happy read-only path: two dependent read-only stages
{
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
    { id: "s2", purpose: "review", role: "reviewer", depends_on: ["s1"], recommended_lane: "plan", model_tier: "free" },
  ]);
  const { mgr, v2 } = makeManager({ doc, v2: makeV2({ promptQueue: [planResult("s1"), reviewResult("s2")] }) });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done", `run: read-only plan_execute completes (state=${out.metadata.state})`);
  ok(out.output.includes("state: done"), "run: report shows terminal state");
  ok(v2._calls.create.length === 2, `run: two child sessions created (got ${v2._calls.create.length})`);
  const [c1, c2] = v2._calls.create;
  ok(c1.parentID === "ses_root" && c2.parentID === "ses_root", "run: children parented to the root session");
  ok(c1.model?.id === "plan" && c1.providerID === undefined && c1.model?.providerID === "free-llm", "run: child model is a free lane of the configured provider");
  ok(Array.isArray(c1.permission) && c1.permission.some((r) => r.permission === "edit" && r.action === "deny"), "run: child permission ruleset denies edit for read-only stage");
  const s2 = mgr.runs.get([...mgr.runs.keys()][0]);
  ok(s2.stages[1].status === "passed", "run: dependent stage ran only after its dependency passed");
  ok(!Object.hasOwn(v2._calls.prompt[0], "tools"), "run: prompt preserves the session permission rules");
  ok(v2._calls.create[0].permission.some((rule) => rule.permission === "fl_orchestrate" && rule.action === "deny"),
    "run: session denies recursive orchestration");
}

// B) scope: wrong agent is refused
{
  const { mgr, v2 } = makeManager();
  const out = await mgr.start({ ...CTX, agent: "build" }, { op: "start" });
  ok(out.metadata.code === "OUT_OF_SCOPE", "scope: non-coordinator agent refused");
  ok(v2._calls.create.length === 0, "scope: no child session created on refusal");
}

// C) duplicate run for the same message
{
  const { mgr } = makeManager();
  await mgr.start(CTX, { op: "start" });
  const out2 = await mgr.start(CTX, { op: "start" });
  ok(/already exists/.test(out2.output), "run: duplicate tool call reports existing run, no second run");
  ok([...mgr.runs.values()].filter((r) => r.parentSessionID === "ses_root").length === 1, "run: exactly one run record");
}

// D) the Assessment's premium_required never starts a paid band and never opens a premium checkpoint (removed 2026-11-19)
{
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
    { id: "s2", purpose: "deep design", role: "architect", depends_on: ["s1"], recommended_lane: "agent", model_tier: "premium_required" },
    { id: "s3", purpose: "review design", role: "reviewer", depends_on: ["s2"], recommended_lane: "agent", model_tier: "premium_required" },
  ]);
  const { mgr, v2 } = makeManager({ doc, v2: makeV2({ promptQueue: [planResult("s1"), planResult("s2"), reviewResult("s3")] }) });
  const out = await mgr.start(CTX, { op: "start" });
  const run = [...mgr.runs.values()][0];
  ok(out.metadata.state === "done" && run.paidDispatches === 0 && v2._calls.create.length === 3 && run.stages.every((s) => bandOfStage(s) === "free"),
    `premium_required without a paid Start runs every stage on the free route (state=${out.metadata.state})`);
  ok(!out.output.includes("Premium checkpoint") && out.metadata.state !== "awaiting_premium", "no premium checkpoint exists any more");
}

// E) only a read-only failure can use a verified alternate.
for (const [kind, expectedAttempts] of [["free", 2], ["paid", 1], ["write", 1]]) {
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  let calls = 0;
  const v2 = makeV2({
    promptFn: async () => {
      calls++;
      if (calls === 1) return { info: { error: { name: "ProviderError", data: { message: "lane dead" } } }, parts: [] };
      return { info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: planResult("s1") }] };
    },
  });
  const messages = makeMessages(RUN_ENV(kind === "write" ? "--write fix the parser" : "inspect the parser"));
  const { mgr } = makeManager({ v2, doc, messages });
  if (kind === "paid") {
    mgr.snapshot = { ...SNAPSHOT, lanes: { ...SNAPSHOT.lanes, agent: { ...SNAPSHOT.lanes.agent, priceClass: "paid" } } };
  }
  const out = await mgr.start(CTX, { op: "start" });
  ok(v2._calls.create.length === expectedAttempts, `fallback: ${kind} scenario dispatch count`);
  ok(out.metadata.state === (kind === "free" ? "done" : "failed"), `fallback: ${kind} scenario state`);
  if (kind === "free") ok(v2._calls.create[1]?.model?.id === "agent", "fallback: verified alternate free lane used");
}

{
  const doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }]);
  const { mgr, v2 } = makeManager({
    doc,
    v2: makeV2({ promptFn: async () => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: planResult("s1") }] }) }),
    configOverrides: { generation: { roleLanes: { planner: "strong" } } },
  });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && v2._calls.create[0]?.model?.id === "strong",
    "scenario lane overrides Assessment recommendation only after normal capability admission");
}

{
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const messages = makeMessages(RUN_ENV("--write fix the parser"));
  const { mgr, v2 } = makeManager({ doc, messages, configOverrides: { writePaths: [] } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(v2._calls.create.length > 0,
    "write: no configured scope is required before child creation");
}

// F) quality gate 'changes' -> one targeted revision -> pass
{
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  const queue = [implChanges("s1"), implResult("s1")];
  const v2 = makeV2({ promptFn: async () => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: queue.shift() }] }) });
  const { mgr } = makeManager({ v2, doc, messages: makeMessages(RUN_ENV("--write fix the parser")) });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done", `quality: revision clears the gate (state=${out.metadata.state})`);
  ok(v2._calls.create.length === 4, `quality: write, revision, tester and independent reviewer (created=${v2._calls.create.length})`);
  const run = [...mgr.runs.values()][0];
  ok(run.qualityRevisions === 1, "quality: revision budget counted");
}

// G) quality gate fails twice -> blocked (no premium checkpoint)
{
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  const v2 = makeV2({ promptFn: async () => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: implChanges("s1") }] }), diff: [] });
  const { mgr } = makeManager({ v2, doc, messages: makeMessages(RUN_ENV("--write fix the parser")), configOverrides: { generation: { roleAlternates: { implementer: [] } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked", `quality: repeated gate failure ends blocked (state=${out.metadata.state})`);
  const run = [...mgr.runs.values()][0];
  ok(run.stages[0].status === "blocked", "quality: the failing writer stage is blocked");
  ok(v2._calls.create.length <= 3, `quality: bounded children (created=${v2._calls.create.length})`);
}

// A write never completes without a separate reviewer and native file inspection.
for (const scenario of ["missing-read", "changes"]) {
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const v2 = makeV2({
    nativeParts: scenario === "missing-read" ? [] : undefined,
    overrideReview: scenario === "changes",
    promptFn: async (args) => {
      const text = args.agent === "fl-reviewer"
        ? JSON.stringify({ ...JSON.parse(reviewResult("fl-reviewer-1")), status: "changes" }) : implResult("s1");
      return { info: { parentID: "msg_child_user" }, parts: [{ type: "text", text }] };
    },
  });
  const { mgr } = makeManager({ doc, v2, messages: makeMessages(RUN_ENV("--write verify changes")) });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "failed" && v2._calls.create.length === (scenario === "missing-read" ? 2 : 3),
    "independent review: " + scenario + " prevents completion without replaying the write");
}

// OpenCode may not request permission for every PowerShell statement.
{
  const { mgr } = makeManager({ configOverrides: { testCommands: ["node --test"] } });
  const managed = { role: "tester", stopping: false };
  mgr.runs.set("fixture", { activeChildren: new Map([["managed", managed]]) });
  const shell = { tool: "bash", sessionID: "managed" };
  const accepted = (input, args) => {
    try {
      mgr.enforceManagedTool(input, args);
      return true;
    } catch {
      return false;
    }
  };
  ok(accepted(shell, { command: "node --test" }), "shell guard: exact configured check accepted");
  ok(accepted(shell, { command: "exit 0" }), "shell guard: command choice uses native permissions");
  ok(accepted(shell, { command: "node --test", workdir: ".." }), "shell guard: working directory uses native permissions");
  ok(accepted({ ...shell, sessionID: "native" }, { command: "exit 0" }),
    "shell guard: standalone OpenCode sessions unaffected");
  managed.stopping = true;
  ok(!accepted(shell, { command: "node --test" }), "shell guard: no new shell commands during cancellation");
  mgr.runs.delete("fixture");
}

// Configured validation runs after writing and before the independent review.
for (const exit of [0, 7]) {
  const command = "node --test";
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const v2 = makeV2({
    nativeParts: [
      { tool: "bash", state: { status: "completed", input: { command }, metadata: { exit } } },
      { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
    ],
    promptFn: async (args) => ({
      info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: args.agent === "fl-implementer" ? implResult("s1")
        : JSON.stringify({
            stageId: "fl-tester-1", status: "pass", summary: "checked",
            tests: [{ command, status: "passed", exitCode: 0 }],
          }) }],
    }),
  });
  const { mgr } = makeManager({
    doc, v2, messages: makeMessages(RUN_ENV("--write verify changes")),
    configOverrides: { testCommands: [command] },
  });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === (exit === 0 ? "done" : "failed") &&
    v2._calls.create.length === (exit === 0 ? 3 : 2),
    "native test evidence controls dispatch of the independent reviewer (exit " + exit + ")");
}

// Dynamic test discovery must finish its StageResult; do not stop at the first command.
{
  const {mgr}=makeManager();
  const stage={id:'t',role:'tester'};
  const parts=[{tool:'bash',state:{status:'completed',input:{command:'python check.py'},metadata:{exit:0}}}];
  ok(mgr._gate({stages:[]},stage,'tester',{status:'pass',tests:[{command:'python check.py',status:'passed',exitCode:0}]},[],false,parts).ok,
    'tester: dynamically selected command verified without configuration');
  ok(!mgr._gate({stages:[]},stage,'tester',{status:'pass',tests:[{command:'invented',status:'passed',exitCode:0}]},[],false,parts).ok,
    'tester: invented successful check is rejected');
}

// A child that is created after cancellation never receives a prompt.
{
  const abort = new AbortController();
  let started;
  let release;
  const creating = new Promise((resolve) => { started = resolve; });
  const creatingChild = new Promise((resolve) => { release = resolve; });
  const v2 = makeV2({ beforeCreate: async () => { started(); await creatingChild; } });
  const { mgr } = makeManager({ v2 });
  const running = mgr.start({ ...CTX, abort: abort.signal }, { op: "start" });
  await creating;
  abort.abort();
  release();
  const out = await running;
  ok(out.metadata.state === "cancelled", "cancel during create retains cancelled state");
  ok(v2._calls.prompt.length === 0 && v2._calls.abort.length === 1,
    "cancel during create aborts the new child without a prompt");
}

// A writer stays exclusive until the child finishes or abort is acknowledged.
{
  const abort = new AbortController();
  let started;
  let release;
  const entered = new Promise((resolve) => { started = resolve; });
  const inFlight = new Promise((resolve) => { release = resolve; });
  const v2 = makeV2({
    abortFn: async () => false,
    promptFn: async (_, calls) => {
      if (calls.prompt.length === 1) { started(); await inFlight; }
      return { info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: implResult("s1") }] };
    },
  });
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const { mgr } = makeManager({ doc, v2, messages: makeMessages(RUN_ENV("--write fix the parser")) });
  const first = mgr.start({ ...CTX, abort: abort.signal }, { op: "start" });
  await entered;
  abort.abort();
  const cancelled = await first;
  ok(cancelled.metadata.state === "cancelled", "write: cancellation returns while unconfirmed child is pending");
  const second = await mgr.start({ ...CTX, sessionID: "ses_second" }, { op: "start" });
  ok(second.metadata.state === "failed" && v2._calls.create.length === 1,
    "write: concurrent parent cannot dispatch while prior child is unconfirmed");
  release();
  await new Promise((resolve) => setImmediate(resolve));
  const third = await mgr.start({ ...CTX, sessionID: "ses_third" }, { op: "start" });
  ok(third.metadata.state === "done" && v2._calls.create.length === 4,
    "write: confirmed completion releases the workspace slot");
}

// A timed-out write returns even when both prompt and abort remain unconfirmed.
{
  const v2 = makeV2({
    promptFn: () => new Promise(() => {}),
    abortFn: async () => false,
  });
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const { mgr } = makeManager({
    doc, v2, messages: makeMessages(RUN_ENV("--write fix the parser")),
    configOverrides: { limits: { stageTimeoutMs: 20 } },
  });
  const timedOut = await mgr.start(CTX, { op: "start" });
  ok(timedOut.metadata.state === "failed" && v2._calls.abort.length === 1,
    "write: stage deadline returns and requests abort");
  const second = await mgr.start({ ...CTX, sessionID: "ses_timeout_second" }, { op: "start" });
  ok(second.metadata.state === "failed" && v2._calls.create.length === 1,
    "write: timeout cannot release an unconfirmed writer");
}

// H) cancellation aborts the child
{
  const doc = makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }]);
  const ac = new AbortController();
  const v2 = makeV2({
    promptFn: (args, calls) =>
      new Promise((resolve) => {
        const onAbort = () => resolve({ info: { error: { name: "MessageAbortedError" } }, parts: [] });
        if (ac.signal.aborted) return onAbort();
        ac.signal.addEventListener("abort", onAbort, { once: true });
      }),
  });
  const { mgr } = makeManager({ v2, doc });
  const p = mgr.start({ ...CTX, abort: ac.signal }, { op: "start" });
  setTimeout(() => ac.abort(), 60);
  const out = await p;
  ok(out.metadata.state === "cancelled", `cancel: run state cancelled (got ${out.metadata.state})`);
  ok(v2._calls.abort.length >= 1, `cancel: child abort requested (abort calls=${v2._calls.abort.length})`);
}

// I) resume with unknown run id
{
  const { mgr } = makeManager();
  const messages = makeMessages(RESUME_ENV("fl-nosuch", "hi"));
  const { mgr: mgrB } = makeManager({ messages });
  const out = await mgrB.resume({ sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" }, { op: "resume", runId: "fl-nosuch" });
  ok(out.metadata.code === "OUT_OF_SCOPE" && /unknown run id/.test(out.output), "resume: unknown run id refused with explanation");
}

// J) disabled config refuses
{
  const { mgr } = makeManager({ enabled: false });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.code === "DISABLED", "config: enabled=false refuses the managed path");
}

// K) read-mode implementer runs read-only and cannot claim writes
{
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  const v2 = makeV2({ promptFn: async () => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: implResult("s1") }] }) });
  const { mgr } = makeManager({ v2, doc }); // no --write
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state !== "done" || [...mgr.runs.values()][0].stages[0].status === "failed", `read-only: implementer without --write cannot report changes (state=${out.metadata.state})`);
  const run = [...mgr.runs.values()][0];
  ok(run.stages[0].readOnlySubstitute === true, "read-only: implementer substituted by fl-planner");
}

// L) missing capability snapshot: no dispatch, honest block
{
  const mgr = new RunManager({
    store: false, // without this the RunManager falls back to the default state base and the test writes into the real state dir
    client: makeClient(makeMessages(RUN_ENV("fix"))),
    v2client: makeV2(),
    directory: WORKTREE,
    worktree: WORKTREE,
    config: CONFIG,
    assessment: { assess: async () => ({ ok: true, doc: makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }]), diagnostics: {} }) },
    capabilitySnapshot: null,
    now: NOW,
    log: () => {},
  });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && /capability snapshot/.test(out.output), "capabilities: without verified free data nothing is dispatched");
}

// M) the user's conversation language reaches the child handoff
{
  const { mgr, v2 } = makeManager({
    messages: makeMessages(RUN_ENV("проаналізуй проєкт і виправ парсер")),
    v2: makeV2({ promptQueue: [planResult("s1")] }),
    configOverrides: { language: "ukrainian" },
  });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done", "language: explicit setting runs as usual");
  ok(v2._calls.prompt[0]?.parts[0].text.includes("conversation language is Ukrainian"),
    "language: explicit conversation language reaches the child handoff");
}
{
  const { mgr, v2 } = makeManager();
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done", "language: default run completes");
  ok(v2._calls.prompt[0]?.parts[0].text.includes("mirror its dominant language"),
    "language: default handoff mirrors the user's task language");
}

// N) unfulfilled command template: fast fail before assessment and dispatch
{
  const { mgr, v2 } = makeManager({ messages: makeMessages(RUN_ENV("{{args}}")) });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.code === "TEMPLATE_UNFILLED", "template: unfulfilled {{args}} run template refused (fast fail)");
  ok(v2._calls.create.length === 0, "template: no child session created");
  ok(/not substituted/.test(out.output), "template: refusal explains the cause");
}
{
  const { mgr, v2 } = makeManager({ messages: makeMessages(RESUME_ENV("{{args}}")) });
  const out = await mgr.resume(CTX, { op: "resume", runId: "{{args}}" });
  ok(out.metadata.code === "TEMPLATE_UNFILLED", "template: unfulfilled resume template refused");
  ok(v2._calls.create.length === 0, "template: resume creates no child session");
}

// ---------------------------------------------------------------------------
// Paid-escalation path [P1-5, P1-6, P1-7]: band cascade, consent, pause, daily limit.
// ---------------------------------------------------------------------------
const PAID_PLANNER = { paidRoleLanes: { planner: "incPlan" } };
const lastRun = (mgr) => [...mgr.runs.values()].at(-1);
const textReply = (text) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text }] });
const errReply = (name, data = {}) => ({ info: { parentID: "msg_child_user", error: { name, data } }, parts: [] });
// One attempt consumes two prompt replies on an invalid StageResult: the turn that failed, then the one same-session
// re-ask (child-run.js `_reaskStageResult`). A cascade fixture therefore spends 2 * qualityFailures entries per route.
const invalidTwice = (tail) => ["no json here", "still no json", ...(tail ? [tail] : [])];
const approveEnv = (runId, action, nonce) => RESUME_ENV(runId, `${action} ${nonce}`);
const plannerDoc = (tier = "free", id = "s1") => makeDoc([{ id, purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: tier }]);
const laneIds = (v2) => v2._calls.create.map((call) => call.model?.id);

// 1) balanced + premium_preferred + ask: pause for consent, nothing paid before it.
{
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "balanced",
    v2: makeV2({ promptQueue: [planResult("s1")] }), configOverrides: { generation: PAID_PLANNER } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const esc = run.stages[0].escalation;
  ok(out.metadata.state === "awaiting_escalation" && v2._calls.create.length === 0 && run.paidDispatches === 0,
    "escalation 1: balanced + premium_preferred + ask pauses with zero paid dispatches before consent");
  ok(esc?.toBand === "included" && esc.fromBand === null && /^[a-f0-9]{16}$/.test(esc.nonce) && esc.route?.model === "inc-plan" && esc.openedAt > 0,
    "escalation 1: the request records the band transition, a random nonce and the route");
  ok(out.output.includes(`approve: /fl-resume ${run.runId} approve ${esc.nonce}`) && out.output.includes(`deny:    /fl-resume ${run.runId} deny ${esc.nonce}`),
    "escalation 1: the report tells the user the exact approve/deny commands");
  ok(run.pausedSince > 0, "escalation 1: the run clock is paused while waiting");
}
{
  // L1 free stage under balanced stays free and is not asked about.
  const { mgr, v2 } = makeManager({ doc: plannerDoc("free"), policy: "balanced",
    v2: makeV2({ promptQueue: [planResult("s1")] }), configOverrides: { generation: PAID_PLANNER } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && laneIds(v2)[0] === "plan", "escalation 1: balanced keeps an ordinary L1 free stage in the free band without asking");
}

// 2) two quality failures in the free band -> next band through escalation.mode
for (const mode of ["auto", "ask"]) {
  const v2 = makeV2({ promptQueue: ["no json here", "still no json", "no json here", "still no json", planResult("s1")] });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(run.stages[0].qualityFailures.free === 2, `escalation 2 (${mode}): two invalid results are two quality failures in band free`);
  ok(v2._calls.prompt[2].parts[0].text.includes("a previous attempt at this stage was rejected"),
    `escalation 2 (${mode}): the re-attempt in the same band carries the rejection reason`);
  if (mode === "auto") {
    ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "plan", "inc-plan"]) && run.paidDispatches === 1,
      "escalation 2: mode auto dispatches in band included without a pause");
    ok(!run.stages[0].escalation && !run.pausedSince, "escalation 2: mode auto opened no consent request");
  } else {
    const esc = run.stages[0].escalation;
    ok(out.metadata.state === "awaiting_escalation" && v2._calls.create.length === 2 && run.paidDispatches === 0 &&
      esc?.fromBand === "free" && esc?.toBand === "included",
      "escalation 2: mode ask requests consent for band included and dispatches nothing paid");
  }
}

// 3) 429 / unavailability is never a quality failure and never a paid band
{
  const v2 = makeV2({ promptFn: async () => errReply("APIError", { message: "Too Many Requests", statusCode: 429, isRetryable: true }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && run.stages[0].status === "blocked" && v2._calls.create.length === 1 && run.paidDispatches === 0 &&
    !laneIds(v2).includes("inc-plan") && !run.stages[0].escalation && !(run.stages[0].qualityFailures.free > 0),
    "unavailable 3: a 429 without Retry-After blocks the stage, even in mode auto, and never reaches a paid band");
  ok(/dearer band/.test(run.stages[0].errors.join(" ")), "unavailable 3: the diagnostic says why");
}
{
  let calls = 0;
  const v2 = makeV2({ promptFn: async () => ++calls === 1
    ? errReply("APIError", { message: "rate limit", statusCode: 429, responseHeaders: { "Retry-After": "0" } }) : textReply(planResult("s1")) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "plan"]) && lastRun(mgr).paidDispatches === 0,
    "unavailable 3: a Retry-After that fits the deadline waits and retries in the SAME band");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("APIError", { message: "quota", statusCode: 429, responseHeaders: { "retry-after": "99999" } }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 1 && /does not fit/.test(lastRun(mgr).stages[0].errors.join(" ")),
    "unavailable 3: a Retry-After beyond the run deadline blocks instead of waiting or escalating");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("APIError", { message: "unauthorized", statusCode: 401 }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 1 && lastRun(mgr).paidDispatches === 0, "unavailable 3: an auth error blocks without retry or another band");
}

// 4) invalid StageResult twice = two quality failures
{
  const { mgr, v2 } = makeManager({ doc: plannerDoc(), v2: makeV2({ promptQueue: ["garbage", "garbage", "garbage", "garbage"] }) });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(run.stages[0].qualityFailures.free === 2 && v2._calls.create.length === 2 && out.metadata.state === "blocked",
    "quality 4: an invalid StageResult twice counts as two quality failures; with no further band the stage is blocked");
  ok(/bands exhausted/.test(run.stages[0].errors.join(" ")), "quality 4: the block names the exhausted bands");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("StructuredOutputError", { message: "bad schema" }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2 });
  await mgr.start(CTX, { op: "start" });
  ok(lastRun(mgr).stages[0].qualityFailures.free === 2, "quality 4: StructuredOutputError is a quality failure, not a technical one");
}

// 4b) quality failures are counted per route: two on a free route move the stage to the NEXT free route, and only a spent
// list (or the per-stage route cap) moves it to the next band through the normal gate
{
  const routes = { planner: { free: [{ lane: "plan" }, { lane: "code" }, { lane: "agent" }, { lane: "strong" }], included: { lane: "incPlan" } } };
  const v2 = makeV2({ promptQueue: ["bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", planResult("s1")] });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { roleRoutes: routes, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "plan", "code", "code", "agent", "agent", "inc-plan"]),
    `route quality: 3 free routes with 2 failures each, then the subscription (the 4th free route is cut off by the cap) (${JSON.stringify(laneIds(v2))}, prompts ${v2._calls.prompt.length})`);
  ok(run.stages[0].routeFailures?.length === 3 && run.stages[0].routeFailures[0].route === "plan" && /invalid StageResult/.test(run.stages[0].routeFailures[0].reason),
    "route quality: the stage records which route failed and why");
  ok(run.paidDispatches === 1 && /route cap reached \(3 of 3 routes tried in band free: plan, code, agent\)/.test(JSON.stringify(run)),
    "route quality: the move up to the subscription names the cap and the routes tried");
  ok(run.diagnostics.some((line) => /route "plan" failed quality in band free/.test(line)) && run.stages[0].errors.some((line) => /trying route "code"/.test(line)),
    "route quality: diagnostics and stage errors name the failed route and the next one");
}
{
  // limits.maxFreeRoutesPerStage = 2 cuts the list earlier; a short list is exhausted before the cap
  const routes = { planner: { free: [{ lane: "plan" }, { lane: "code" }, { lane: "agent" }], included: { lane: "incPlan" } } };
  const v2 = makeV2({ promptQueue: ["bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", planResult("s1")] });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { limits: { stageTimeoutMs: 4000, parallelReadStages: 2, maxFreeRoutesPerStage: 2 }, generation: { roleRoutes: routes, escalation: { mode: "auto" } } } });
  await mgr.start(CTX, { op: "start" });
  ok(JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "plan", "code", "code", "inc-plan"]), `route quality: limits.maxFreeRoutesPerStage caps the routes tried (${JSON.stringify(laneIds(v2))})`);
}
{
  const routes = { planner: { free: [{ lane: "plan" }, { lane: "code" }], included: { lane: "incPlan" } } };
  const v2 = makeV2({ promptQueue: ["bad", "bad", "bad", "bad", "bad", "bad", "bad", "bad", planResult("s1")] });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { roleRoutes: routes, escalation: { mode: "auto" } } } });
  await mgr.start(CTX, { op: "start" });
  ok(JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "plan", "code", "code", "inc-plan"]), "route quality: a free list of 2 is exhausted before the cap, then the subscription");
}
{
  // a technical failure still goes to the next route at once (no quality failure counted)
  let calls = 0;
  const routes = { planner: { free: [{ lane: "plan" }, { lane: "code" }] } };
  const v2 = makeV2({ promptFn: async () => ++calls === 1 ? errReply("UnknownError", { message: "boom" }) : textReply(planResult("s1")) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { roleRoutes: routes } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "code"]) && !(lastRun(mgr).stages[0].qualityFailures.free > 0),
    "route quality: a technical failure still moves to the next free route without a quality failure");
}

// 5) reviewer critical finding = failure of the author: revise the implementer, then re-review the new diff
{
  let reviews = 0;
  const critical = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "found a problem", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }],
    findings: [{ severity: "critical", message: "data loss on retry" }], unverified: [] });
  const v2 = makeV2({
    overrideReview: true,
    promptFn: async (args) => {
      const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1];
      if (args.agent === "fl-reviewer") return textReply(++reviews === 1 ? critical(stage) : reviewResult(stage));
      return textReply(implResult("s1"));
    },
  });
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const { mgr } = makeManager({ doc, v2, messages: makeMessages(RUN_ENV("--write fix the parser")) });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "done" && reviews === 2, `review 5: the new diff is reviewed again (state=${out.metadata.state}, reviews=${reviews})`);
  ok(JSON.stringify(v2._calls.create.map((c) => c.agent)) === JSON.stringify(["fl-implementer", "fl-reviewer", "fl-reviewer", "fl-implementer", "fl-reviewer", "fl-reviewer"]) &&
    v2._calls.create[3].title.endsWith("(revision)"), "review 5: implementer revision runs between the two reviews, and the checks run again");
  ok(v2._calls.prompt[3].parts[0].text.includes("data loss on retry"), "review 5: the revision prompt carries the reviewer's finding");
  ok(run.stages[0].qualityFailures.free === 1 && run.qualityRevisions === 1, "review 5: the finding is counted as a quality failure of the author stage");
}

// 6a) escalation.mode never: no paid band, no consent request, whatever the policy prefers
{
  const v2 = makeV2({ promptQueue: ["garbage", "garbage", "garbage", "garbage"] });
  const { mgr } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "quality_first", v2,
    configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "never" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && laneIds(v2).every((id) => id === "plan") && run.paidDispatches === 0 &&
    !run.stages[0].escalation, "never 6a: a preferred-paid stage and quality failures never open a paid band, consent or a checkpoint");
}
{
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_required"), policy: "balanced", configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "never" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && laneIds(v2).every((id) => id === "plan") && lastRun(mgr).paidDispatches === 0 && !lastRun(mgr).stages[0].escalation,
    "never 6a: premium_required starts no paid band and asks nothing (it runs on the free route)");
}

// 6) free_only never reaches a paid band
{
  const v2 = makeV2({ promptQueue: ["garbage", "garbage", "garbage", "garbage"] });
  const { mgr } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "free_only", v2,
    configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && laneIds(v2).every((id) => id === "plan") && run.paidDispatches === 0 &&
    !run.stages[0].escalation, "free_only 6: quality failures never open a paid band, consent or a checkpoint");
}
{
  const v2 = makeV2({ promptFn: async () => textReply(implChanges("s1")), diff: [] });
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  const { mgr } = makeManager({ doc, v2, policy: "free_only", messages: makeMessages(RUN_ENV("--write fix the parser")),
    configOverrides: { generation: { paidRoleLanes: { implementer: "incCode" }, roleAlternates: { implementer: [] }, escalation: { mode: "manual" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && v2._calls.create.filter((c) => !/-recut/.test(c.title)).every((c) => c.model?.id === "code"),
    "free_only 6: a failing writer is blocked (policy free_only migrates to never, which wins over a stored manual)");
}
{
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_required"), policy: "free_only", configOverrides: { generation: PAID_PLANNER } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && laneIds(v2).every((id) => id === "plan"), "free_only 6: premium_required is not paid, the stage runs on its free route");
}
{
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "balanced", v2: makeV2({ promptQueue: [planResult("s1")] }),
    configOverrides: { generation: { ...PAID_PLANNER, roleBands: { planner: ["free"] }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && laneIds(v2)[0] === "plan", "roleBands 6: a role limited to band free never starts paid, whatever the policy proposes");
}

// 7) technical error -> alternate lane of the SAME band
{
  let calls = 0;
  const v2 = makeV2({ promptFn: async () => ++calls === 1 ? errReply("UnknownError", { message: "boom" }) : textReply(planResult("s1")) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleAlternates: { planner: ["agent"] }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "agent"]) && lastRun(mgr).paidDispatches === 0,
    "technical 7: a technical error moves to the alternate free lane, not to a dearer band");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("UnknownError", { message: "boom" }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleAlternates: { planner: ["agent"] }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "failed" && laneIds(v2).length === 2 && run.paidDispatches === 0 && !(run.stages[0].qualityFailures.free > 0),
    "technical 7: repeated technical errors fail the stage without counting as quality failures or entering a paid band");
}

// 8) a long wait for the user does not eat the run deadline
{
  let clock = Date.now();
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "balanced", messages, now: () => clock,
    v2: makeV2({ promptQueue: [planResult("s1")] }), configOverrides: { generation: PAID_PLANNER } });
  const started = await mgr.start(CTX, { op: "start" });
  const runId = started.metadata.runId;
  const nonce = lastRun(mgr).stages[0].escalation.nonce;
  clock += 30 * 60 * 1000;
  messages.msg_user.parts[0].text = approveEnv(runId, "approve", nonce);
  const out = await mgr.resume(CTX, { op: "resume", runId });
  const run = lastRun(mgr);
  ok(out.metadata.state === "done" && v2._calls.create.length === 1 && run.pausedMs >= 30 * 60 * 1000 && run.pausedSince === undefined,
    `pause 8: a 30-minute wait does not cancel the run (state=${out.metadata.state}, pausedMs=${run.pausedMs})`);
}

// 9) consent comes only from the user's own envelope; nonces are bound and single-use
{
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" },
    { id: "s2", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" },
  ]);
  const { mgr, v2 } = makeManager({ doc, policy: "balanced", messages, v2: makeV2({ promptQueue: [planResult("s1"), planResult("s2")] }),
    configOverrides: { generation: PAID_PLANNER } });
  const started = await mgr.start(CTX, { op: "start" });
  const runId = started.metadata.runId;
  const [e1, e2] = lastRun(mgr).stages.map((s) => s.escalation);
  ok(started.metadata.state === "awaiting_escalation" && e1.nonce !== e2.nonce, "consent 9: two stages, two distinct nonces");
  messages.msg_user.parts[0].text = RESUME_ENV(runId);
  const viaTool = await mgr.resume(CTX, { op: "resume", runId, approve: e1.nonce, nonce: e1.nonce, decision: "approve", action: "approve" });
  ok(viaTool.metadata.state === "awaiting_escalation" && v2._calls.create.length === 0, "consent 9: an approval passed as tool arguments (no envelope) is ignored");
  messages.msg_user.parts[0].text = approveEnv(runId, "approve", "deadbeefdeadbeef");
  const foreign = await mgr.resume(CTX, { op: "resume", runId });
  ok(foreign.metadata.state === "awaiting_escalation" && v2._calls.create.length === 0 && /no open paid-escalation request matches/.test(foreign.output),
    "consent 9: a foreign nonce is refused and changes nothing");
  const swapped = await mgr.approveEscalation(runId, { stageId: "s1", nonce: e2.nonce });
  ok(swapped.ok === false && v2._calls.create.length === 0, "consent 9: a nonce is bound to its own stage (stage s1 with the nonce of s2 is refused)");
  messages.msg_user.parts[0].text = approveEnv(runId, "approve", e1.nonce);
  const good = await mgr.resume(CTX, { op: "resume", runId });
  const run = lastRun(mgr);
  ok(v2._calls.create.length === 1 && v2._calls.create[0].model.id === "inc-plan" && run.stages[0].status === "passed" && run.stages[1].escalation &&
    good.metadata.state === "awaiting_escalation" && run.stages[0].approvedBands.join() === "included",
    "consent 9: the user's envelope approves exactly one transition (stage s1); s2 still waits");
  const reused = await mgr.resume(CTX, { op: "resume", runId });
  ok(v2._calls.create.length === 1 && /no open paid-escalation request matches/.test(reused.output), "consent 9: a reused nonce is refused, no second paid dispatch");
  const viaGui = await mgr.denyEscalation(runId, { stageId: "s2", nonce: e2.nonce });
  ok(viaGui.ok === true && lastRun(mgr).stages[1].status === "blocked" && v2._calls.create.length === 1, "consent 9: the GUI path decides with the same nonce binding");
}

// 10) deny blocks the stage and its dependants, independent free stages still complete
{
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" },
    { id: "s2", purpose: "plan", role: "researcher", recommended_lane: "plan", model_tier: "free" },
    { id: "s3", purpose: "follow-up", role: "analyst", depends_on: ["s1"], recommended_lane: "plan", model_tier: "free" },
  ]);
  const { mgr, v2 } = makeManager({ doc, policy: "balanced", messages, v2: makeV2({ promptQueue: [planResult("s2")] }), configOverrides: { generation: PAID_PLANNER } });
  const started = await mgr.start(CTX, { op: "start" });
  const runId = started.metadata.runId;
  let run = lastRun(mgr);
  ok(started.metadata.state === "awaiting_escalation" && run.stages[1].status === "passed" && run.stages[2].status === "pending" && v2._calls.create.length === 1,
    "deny 10: the independent free stage completes while the paid one waits, and the dependant is held, not skipped");
  messages.msg_user.parts[0].text = approveEnv(runId, "deny", run.stages[0].escalation.nonce);
  const out = await mgr.resume(CTX, { op: "resume", runId });
  run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && run.stages[0].status === "blocked" && /declined paid escalation/.test(run.stages[0].errors.join(" ")) &&
    run.stages[2].status === "skipped" && run.stages[1].status === "passed" && v2._calls.create.length === 1 && run.paidDispatches === 0,
    "deny 10: denial blocks the stage with the reason, skips its dependants, keeps the finished free stage, dispatches nothing");
}

// 12) approval re-reads the capability snapshot
{
  const noInc = { ...SNAPSHOT, lanes: Object.fromEntries(Object.entries(SNAPSHOT.lanes).filter(([name]) => name !== "incPlan")) };
  const base = { doc: plannerDoc("premium_preferred"), policy: "balanced", configOverrides: { generation: PAID_PLANNER } };
  // refreshed cards no longer offer the lane -> blocked, nothing paid
  {
    let refreshed = 0;
    const messages = makeMessages(RUN_ENV("fix the parser"));
    const { mgr, v2 } = makeManager({ ...base, messages, v2: makeV2({ promptQueue: [planResult("s1")] }), refreshSnapshot: async () => { refreshed++; return { snapshot: noInc }; } });
    const runId = (await mgr.start(CTX, { op: "start" })).metadata.runId;
    messages.msg_user.parts[0].text = approveEnv(runId, "approve", lastRun(mgr).stages[0].escalation.nonce);
    const out = await mgr.resume(CTX, { op: "resume", runId });
    ok(refreshed === 1 && mgr.snapshot === noInc && v2._calls.create.length === 0 && lastRun(mgr).stages[0].status === "blocked" && lastRun(mgr).paidDispatches === 0 &&
      /refreshed capability snapshot/.test(lastRun(mgr).stages[0].errors.join(" ")), `snapshot 12: approval dispatches against the refreshed snapshot (state=${out.metadata.state})`);
  }
  // refreshed cards still offer it -> dispatch uses them
  {
    const fresh = { ...SNAPSHOT, generatedAt: new Date(NOW()).toISOString() };
    const messages = makeMessages(RUN_ENV("fix the parser"));
    const { mgr, v2 } = makeManager({ ...base, messages, v2: makeV2({ promptQueue: [planResult("s1")] }), refreshSnapshot: async () => ({ snapshot: fresh }) });
    const runId = (await mgr.start(CTX, { op: "start" })).metadata.runId;
    messages.msg_user.parts[0].text = approveEnv(runId, "approve", lastRun(mgr).stages[0].escalation.nonce);
    const out = await mgr.resume(CTX, { op: "resume", runId });
    ok(mgr.snapshot === fresh && out.metadata.state === "done" && laneIds(v2)[0] === "inc-plan", "snapshot 12: the refreshed snapshot replaces the old one and the paid stage runs");
  }
  // refresh fails -> fail closed, the request stays open
  {
    const messages = makeMessages(RUN_ENV("fix the parser"));
    const { mgr, v2 } = makeManager({ ...base, messages, refreshSnapshot: async () => { throw new Error("gateway down"); } });
    const runId = (await mgr.start(CTX, { op: "start" })).metadata.runId;
    messages.msg_user.parts[0].text = approveEnv(runId, "approve", lastRun(mgr).stages[0].escalation.nonce);
    const out = await mgr.resume(CTX, { op: "resume", runId });
    ok(out.metadata.state === "awaiting_escalation" && v2._calls.create.length === 0 && !!lastRun(mgr).stages[0].escalation,
      "snapshot 12: when the snapshot cannot be refreshed the approval is not applied and the request stays open");
  }
}

// 13) daily limit: concurrent runs together never exceed it
{
  const root = mkdtempSync(join(tmpdir(), "fl-paid-day-"));
  try {
    const mk = (extra = {}) => makeManager({ doc: plannerDoc("premium_required"), v2: makeV2({ promptQueue: [planResult("s1")] }),
      configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } }, limits: { stageTimeoutMs: 4000, parallelReadStages: 2, maxPaidDispatchesPerDay: 1 } },
      ...extra });
    const store = () => new RunStore({ root, workspace: canonicalDirectory(WORKTREE), directory: WORKTREE });
    const a = mk({ store: store() });
    const b = mk({ store: store() });
    const [ra, rb] = await Promise.all([a.mgr.start({ ...CTX, sessionID: "ses_a" }, { op: "start" }), b.mgr.start({ ...CTX, sessionID: "ses_b" }, { op: "start" })]);
    const paid = [...laneIds(a.v2), ...laneIds(b.v2)].filter((id) => id === "inc-plan").length;
    ok(paid === 1 && [ra.metadata.state, rb.metadata.state].sort().join() === "done,done" && a.mgr.store.paidDispatchesToday(NOW()) === 1,
      `daily 13: two runs on a shared store together dispatch exactly the daily limit (paid=${paid}, states=${ra.metadata.state}/${rb.metadata.state})`);
    const loser = [lastRun(a.mgr), lastRun(b.mgr)].find((run) => run.stages[0].band === "free");
    ok(/daily paid dispatch limit/.test(loser?.stages[0].startFallback ?? ""), "daily 13: the stage that lost the race falls back to free and states the daily limit as its reason");
  } finally { rmSync(root, { recursive: true, force: true }); }
  // without a store the counter is per manager; concurrent runs of one manager still share it
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_required"), v2: makeV2({ promptQueue: [planResult("s1")] }),
    configOverrides: { generation: { ...PAID_PLANNER, escalation: { mode: "auto" } }, limits: { stageTimeoutMs: 4000, parallelReadStages: 2, maxPaidDispatchesPerDay: 1 } } });
  const outs = await Promise.all([mgr.start({ ...CTX, sessionID: "ses_a" }, { op: "start" }), mgr.start({ ...CTX, sessionID: "ses_b" }, { op: "start" })]);
  ok(laneIds(v2).filter((id) => id === "inc-plan").length === 1 && outs.map((o) => o.metadata.state).sort().join() === "done,done",
    "daily 13: concurrent runs of one manager share the in-memory daily counter");
  // limit 0 = paid disabled: no request for consent
  const zero = makeManager({ doc: plannerDoc("premium_preferred"), policy: "balanced",
    configOverrides: { generation: PAID_PLANNER, limits: { stageTimeoutMs: 4000, parallelReadStages: 2, maxPaidDispatchesPerDay: 0 } },
    v2: makeV2({ promptQueue: [planResult("s1")] }) });
  const out = await zero.mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && laneIds(zero.v2)[0] === "plan" && !lastRun(zero.mgr).stages[0].escalation,
    "daily 13: with the daily limit at 0 a paid proposal is not asked about and the stage runs free");
}

// 14) (removed) manual mode and its premium checkpoint no longer exist; see the premium_required test D and test-tiers.

// context overflow: a larger-context route of the same band, else blocked
{
  let calls = 0;
  const v2 = makeV2({ promptFn: async () => ++calls === 1 ? errReply("ContextOverflowError", { message: "too long" }) : textReply(planResult("s1")) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleAlternates: { planner: ["strong"] }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(laneIds(v2)) === JSON.stringify(["plan", "strong"]) && lastRun(mgr).paidDispatches === 0,
    "context overflow: retried on a larger-context lane of the same band");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("ContextOverflowError", { message: "too long" }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, roleAlternates: { planner: ["strong"] }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 2 && lastRun(mgr).paidDispatches === 0,
    "context overflow: with no larger lane in the band the stage retries once compressed, then is blocked, never a dearer band");
}
// P6-4: the compressed retry keeps the plan/refs/last failure, drops the older narrative, and happens once
{
  let calls = 0;
  const v2 = makeV2({ promptFn: async () => ++calls === 1 ? errReply("ContextOverflowError", { message: "too long" }) : textReply(planResult("s1")) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && v2._calls.create.length === 2 && /compressed after an overflow/.test(v2._calls.prompt[1].parts[0].text) && !/compressed after an overflow/.test(v2._calls.prompt[0].parts[0].text),
    "P6-4: one overflow with no larger lane -> one retry with the compressed handoff that then passes");
}
{
  const v2 = makeV2({ promptFn: async () => errReply("ContextOverflowError", { message: "too long" }) });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, compressHandoff: false, escalation: { mode: "auto" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 1, "P6-4: generation.compressHandoff=false keeps the old immediate block");
}

// writer escalation = revision on the current tree, in the next band, after consent
{
  const messages = makeMessages(RUN_ENV("--write fix the parser"));
  const changes = (message) => JSON.stringify({ stageId: "s1", status: "changes", summary: "needs fix", findings: [{ severity: "warning", message }], changedPaths: ["src/a.js"], unverified: [] });
  const queue = [changes("style issue"), changes("naming issue"), implResult("s1")];
  const v2 = makeV2({ promptFn: async (args) => args.agent === "fl-implementer" ? textReply(queue.shift()) : textReply(reviewResult("fl-reviewer-1")) });
  const doc = makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }], "implement_validate");
  const { mgr } = makeManager({ doc, v2, messages, configOverrides: { generation: { paidRoleLanes: { implementer: "incCode" }, roleAlternates: { implementer: [] } } } });
  const started = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(started.metadata.state === "awaiting_escalation" && laneIds(v2).join() === "code,code" && run.stages[0].escalation?.toBand === "included" && run.paidDispatches === 0,
    "writer escalation: after the revision fails in the free band the paid band is requested, nothing paid yet");
  messages.msg_user.parts[0].text = approveEnv(run.runId, "approve", run.stages[0].escalation.nonce);
  const out = await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(out.metadata.state === "done" && v2._calls.create[2].model.id === "inc-code" && v2._calls.create[2].title.endsWith("(revision)") && run.paidDispatches === 1,
    `writer escalation: after approval a revision of the current tree runs in band included (state=${out.metadata.state})`);
  const prompt = v2._calls.prompt[2].parts[0].text;
  ok(prompt.includes("escalated to band included") && prompt.includes("rewrite") && prompt.includes("src/a.js") && prompt.includes("naming issue"),
    "writer escalation: the prompt carries the changed files and findings and permits rewriting them");
}

// ---------------------------------------------------------------------------
// Review independence [P2-8]
// ---------------------------------------------------------------------------
{
  const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 65536, outputTokens: 8192, ...extra });
  const famSnap = (lanesPatch) => ({ ...SNAPSHOT, lanes: { ...SNAPSHOT.lanes, ...lanesPatch } });
  const impl = () => makeDoc([{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free" }]);
  const run1 = async ({ patch, escalation, generation = {}, risk, snapshot, v2 }) => {
    const doc = impl();
    if (risk !== undefined) doc.analysis.risk = risk;
    const theV2 = v2 ?? makeV2({ promptFn: async (args) => textReply(args.agent === "fl-implementer" ? implResult("s1") : args.agent === "fl-reviewer" ? reviewResult(args.parts[0].text.match(/stage: ([^ ]+)/)?.[1]) : planResult("s1")), overrideReview: true });
    const { mgr } = makeManager({ doc, v2: theV2, messages: makeMessages(RUN_ENV("--write fix the parser")),
      configOverrides: { generation: { difficultyLanes: { heavy: { implementer: [] } }, ...generation, ...(escalation ? { escalation } : {}) } } });
    mgr.snapshot = snapshot ?? famSnap(patch ?? {});
    const out = await mgr.start(CTX, { op: "start" });
    const run = lastRun(mgr);
    return { out, run, v2: theV2, reviewer: run.stages.find((s) => s.role === "reviewer") };
  };
  const reviewModels = (v2) => v2._calls.create.filter((c) => c.agent === "fl-reviewer" && c.title.includes("fl-reviewer-")).map((c) => c.model.id);
  const SAME = { code: card({ families: ["famA", "x"] }), review: card({ families: ["famA"] }), agent: card({ families: ["famB"] }) };

  {
    const { out, run, v2, reviewer } = await run1({ patch: SAME, generation: { roleAlternates: { implementer: ["agent"], reviewer: ["agent"] } } });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "agent" && run.stages.find((s) => s.id === "s1").routeFamilies?.[0] === "fama",
      `independence heads: same head family + alternative -> alternative used (state=${out.metadata.state}, models=${reviewModels(v2)})`);
    ok(reviewer.independence?.outcome === "alternate_route" && out.output.includes("## Review independence"), "independence heads: outcome shown in the report");
  }
  {
    const { out, v2, reviewer } = await run1({ patch: SAME });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "review" && reviewer.result?.unverified?.includes("same_model_fresh_context"),
      "independence heads: no alternative -> review runs, unverified has same_model_fresh_context");
  }
  {
    const { out, v2, reviewer } = await run1({ patch: { code: card({ families: ["famA", "x"] }), review: card({ families: ["famB", "famA"] }) } });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "review" && reviewer.independence?.outcome === "independent" && !reviewer.result?.unverified?.length,
      "independence heads: different head families -> no change, no note (shared tail family is fine in heads)");
  }
  {
    const { out, v2, reviewer } = await run1({ patch: SAME, escalation: { independence: "context" }, generation: { roleAlternates: { implementer: ["agent"], reviewer: ["agent"] } } });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "review" && !reviewer.independence, "independence context: no checks beyond a fresh session");
  }
  {
    const { out, run, v2, reviewer } = await run1({ patch: SAME, escalation: { independence: "heads" } });
    ok(reviewer.independence?.unverified?.[0] === "same_model_fresh_context" && run.diagnostics.some((d) => d.includes("review independence")),
      "independence heads: diagnostics carry the outcome");
    void out; void v2;
  }
  {
    // old snapshot: no families/band -> unknown families, review unchanged, never blocked
    const { out, v2, reviewer } = await run1({ patch: {} });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "review" && /not verified/.test(reviewer.result?.unverified?.[0] ?? ""),
      "independence: old snapshot without families -> same lanes as before, unverified note only");
  }
  {
    // direct OpenCode model families come from the normalized model id
    const { mgr } = makeManager({});
    mgr.lanes = { ...mgr.lanes, "direct-free-x": "Prov/Qwen3-Coder:free" };
    mgr.directCapabilities = { "direct-free-x": card() };
    ok(JSON.stringify(mgr._routeFamilies("direct-free-x")) === JSON.stringify(["qwen3-coder"]) && mgr._routeFamilies("nope") === null, "independence: direct model family is the normalized model id");
  }
  const STRICT = { independence: "strict", strictRiskAtLeast: 4, mode: "ask" };
  {
    const { out, v2, reviewer } = await run1({ patch: SAME, escalation: STRICT, risk: 4, generation: { roleAlternates: { implementer: ["agent"], reviewer: ["agent"] } } });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "agent" && reviewer.independence?.outcome === "alternate_route", "independence strict + risk 4: alternative route in the band");
  }
  {
    const { out, v2 } = await run1({ patch: { ...SAME, incReview: card({ priceClass: "premium", band: "included", families: ["famC"] }) }, escalation: STRICT, risk: 4,
      generation: { paidRoleLanes: { reviewer: "incReview" } } });
    ok(out.metadata.state === "awaiting_escalation" && reviewModels(v2).length === 0 && out.output.includes("approve:"),
      `independence strict + risk 4: no independent route in band -> consent request for the next band (state=${out.metadata.state})`);
  }
  {
    const { out, v2, reviewer } = await run1({ patch: { ...SAME, incReview: card({ priceClass: "premium", band: "included", families: ["famC"] }) }, escalation: { ...STRICT, mode: "auto" }, risk: 4,
      generation: { paidRoleLanes: { reviewer: "incReview" } } });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "inc-review" && reviewer.band === "included", "independence strict + mode auto: next band without asking");
  }
  {
    const { out, run, v2, reviewer } = await run1({ patch: SAME, escalation: STRICT, risk: 4 });
    ok(reviewer.status === "blocked" && reviewModels(v2).length === 0 && run.state !== "done", `independence strict: nothing independent anywhere -> blocked (state=${out.metadata.state})`);
  }
  {
    // risk below strictRiskAtLeast: strict behaves like heads
    const { out, v2, reviewer } = await run1({ patch: SAME, escalation: STRICT, risk: 2 });
    ok(out.metadata.state === "done" && reviewModels(v2)[0] === "review" && reviewer.independence?.mode === "heads", "independence strict below the risk threshold: heads rules");
  }
}

// ---------------------------------------------------------------------------
// Review fixes: M1 (band re-check at dispatch), L3 (consent only from the user's own message text).
// ---------------------------------------------------------------------------

// M1: a lane whose card turns paid while a stage waits is never dispatched under the stage's old (free) band.
{
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" },
    { id: "s2", purpose: "plan more", role: "researcher", recommended_lane: "plan", model_tier: "free", depends_on: ["s1"] },
  ]);
  const { mgr, v2 } = makeManager({ doc, policy: "balanced", messages, v2: makeV2({ promptQueue: [planResult("s1"), planResult("s2")] }), configOverrides: { generation: PAID_PLANNER } });
  const started = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(started.metadata.state === "awaiting_escalation" && run.stages[0].escalation && run.stages[1].status === "pending" && run.stages[1].lane === "plan" && (run.stages[1].band ?? "free") === "free",
    "M1: s2 is admitted on lane plan in the free band and waits behind s1's consent request");
  // While waiting, the gateway starts charging for lane plan: the card now says priced.
  mgr.snapshot = { ...SNAPSHOT, generatedAt: new Date(NOW()).toISOString(), lanes: { ...SNAPSHOT.lanes, plan: { ...SNAPSHOT.lanes.plan, priceClass: "premium" } } };
  messages.msg_user.parts[0].text = approveEnv(run.runId, "approve", run.stages[0].escalation.nonce);
  await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(laneIds(v2)[0] === "inc-plan" && !laneIds(v2).includes("plan"),
    "M1: card flips free->priced while awaiting consent: the stage is never dispatched to the now-paid lane (" + laneIds(v2).join() + ")");
  ok(run.paidDispatches === 1 && run.stages[1].paidDispatches === undefined,
    "M1: no paid dispatch was counted or made for the free-band stage s2 without _requestBand");
  ok(run.stages[1].status === "blocked" || (run.stages[1].lane !== "plan" && v2._calls.create.length === 2),
    "M1: s2 is blocked or re-selected inside the free band (status=" + run.stages[1].status + ", lane=" + run.stages[1].lane + ")");
}
// M1 with no other route in the stage band: blocked, nothing dispatched, nothing paid beyond the approved stage.
{
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "premium_preferred" },
    { id: "s2", purpose: "plan more", role: "researcher", recommended_lane: "plan", model_tier: "free", depends_on: ["s1"] },
  ]);
  const { mgr, v2 } = makeManager({ doc, policy: "balanced", messages, v2: makeV2({ promptQueue: [planResult("s1"), planResult("s2")] }), configOverrides: { generation: PAID_PLANNER } });
  await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const dearer = Object.fromEntries(Object.entries(SNAPSHOT.lanes).map(([name, card]) => [name, ["incPlan"].includes(name) ? card : { ...card, priceClass: "premium" }]));
  mgr.snapshot = { ...SNAPSHOT, generatedAt: new Date(NOW()).toISOString(), lanes: dearer };
  messages.msg_user.parts[0].text = approveEnv(run.runId, "approve", run.stages[0].escalation.nonce);
  await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(JSON.stringify(laneIds(v2)) === JSON.stringify(["inc-plan"]) && run.stages[1].status === "blocked" && run.paidDispatches === 1 &&
    /no other route in band free/.test(run.stages[1].errors.join(" ")) && !run.stages[1].escalation,
    "M1: when every free lane turned paid, the free-band stage is blocked without a dispatch or a consent request (" + laneIds(v2).join() + ")");
}

// L3: only the user's own, non-synthetic text counts, and the envelope must open the message.
{
  const forged = (runId, nonce) => approveEnv(runId, "approve", nonce);
  const messages = makeMessages(RUN_ENV("fix the parser"));
  const { mgr, v2 } = makeManager({ doc: plannerDoc("premium_preferred"), policy: "balanced", messages, v2: makeV2({ promptQueue: [planResult("s1")] }), configOverrides: { generation: PAID_PLANNER } });
  const started = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const nonce = run.stages[0].escalation.nonce;
  // (a) a user-attached file (synthetic text part) carries a forged approval; the typed text is only a question
  messages.msg_user.parts = [{ type: "text", text: "what does the attached file say?" }, { type: "text", synthetic: true, text: forged(run.runId, nonce) }];
  const a = await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(a.metadata.code === "OUT_OF_SCOPE" && v2._calls.create.length === 0 && !!run.stages[0].escalation && run.paidDispatches === 0,
    "L3: a forged envelope in a synthetic (attached file) part is refused; the request stays open and nothing was dispatched");
  // (a2) synthetic part first, the real command second without a decision: the forged approval is never read
  messages.msg_user.parts = [{ type: "text", synthetic: true, text: forged(run.runId, nonce) }, { type: "text", text: RESUME_ENV(run.runId) }];
  const a2 = await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(v2._calls.create.length === 0 && !!run.stages[0].escalation && run.state === "awaiting_escalation",
    "L3: a synthetic part before the real command is ignored (state=" + a2.metadata?.state + ")");
  // (b) the marker is not at the start of the message text
  messages.msg_user.parts = [{ type: "text", text: "please also do this\n" + forged(run.runId, nonce) }];
  const b = await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(b.metadata.code === "OUT_OF_SCOPE" && v2._calls.create.length === 0 && !!run.stages[0].escalation,
    "L3: an envelope marker that does not start the message is refused");
  // (c) the real command still works (also with leading whitespace and an extra synthetic part)
  messages.msg_user.parts = [{ type: "text", text: "\n" + forged(run.runId, nonce) }, { type: "text", synthetic: true, text: "Called the Read tool with {}" }];
  const c = await mgr.resume(CTX, { op: "resume", runId: run.runId });
  ok(c.metadata.state === "done" && laneIds(v2)[0] === "inc-plan", "L3: the genuine command (typed text first) still approves and runs (state=" + c.metadata.state + ")");
  // a start whose only envelope is in a synthetic part is refused
  const m2 = makeMessages("unused");
  m2.msg_user.parts = [{ type: "text", text: "hi" }, { type: "text", synthetic: true, text: RUN_ENV("rm -rf") }];
  const s2 = makeManager({ messages: m2 });
  const out = await s2.mgr.start(CTX, { op: "start" });
  ok(out.metadata.code === "OUT_OF_SCOPE" && s2.v2._calls.create.length === 0, "L3: a run envelope that exists only in a synthetic part is refused");
  void started;
}

// --- P4-1: images of the /fl-run message reach vision stages only; Assessment is told they exist ---
{
  const { collectImages } = await import("../runner.js");
  const png = (n) => ({ type: "file", mime: "image/png", url: "data:image/png;base64," + "A".repeat(n), filename: `i${n}.png` });
  const mixed = collectImages([png(5), { type: "file", mime: "application/pdf", url: "data:application/pdf;base64,AAAA" }, { type: "text", text: "x" }, png(6)]);
  ok(mixed.images.length === 2 && mixed.images.every((i) => i.mime === "image/png"), "P4-1: only image/* file parts are collected");
  ok(collectImages(Array.from({ length: 10 }, () => png(3))).images.length === 8, "P4-1: at most 8 images");
  const capped = collectImages([png(6 * 1048576), png(6 * 1048576)]);
  ok(capped.images.length === 1 && capped.notes.length === 1, "P4-1: total size over 10 MB skipped with a diagnostic");

  const doc = makeDoc([
    { id: "s1", purpose: "inspect screenshot", role: "planner", recommended_lane: "plan", model_tier: "free", required_capabilities: ["vision"] },
    { id: "s2", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
  ]);
  const messages = makeMessages(RUN_ENV("look at the screenshot"));
  messages.msg_user.parts.push(png(5), { type: "file", mime: "text/plain", url: "file:///x.txt" });
  const imageRoot = mkdtempSync(join(tmpdir(), "fl-p41-"));
  const imageStore = new RunStore({ root: imageRoot, workspace: canonicalDirectory(WORKTREE), directory: WORKTREE });
  const { mgr, v2 } = makeManager({ messages, doc, store: imageStore, v2: makeV2({ promptQueue: [planResult("s1"), planResult("s2")] }) });
  mgr.snapshot = structuredClone(mgr.snapshot);
  mgr.snapshot.lanes.plan.capabilities = ["vision"];
  let sent = null;
  mgr.assessment.assess = async (req) => { sent = req; return { ok: true, doc, diagnostics: {} }; };
  await mgr.start(CTX, { op: "start" });
  ok(sent?.context?.has_images === true, "P4-1: Assessment request carries context.has_images");
  const run = mgr.runs.values().next().value;
  const visionPrompt = v2._calls.prompt.find((c) => /stage: s1/.test(c.parts[0].text));
  const plainPrompt = v2._calls.prompt.find((c) => /stage: s2/.test(c.parts[0].text));
  ok(visionPrompt?.parts.length === 2 && visionPrompt.parts[1].type === "file" && visionPrompt.parts[1].mime === "image/png", "P4-1: vision stage prompt carries the image file part");
  ok(plainPrompt && plainPrompt.parts.length === 1, "P4-1: non-vision stage prompt carries no images");
  ok(run.imageCount === 1, "P4-1: record notes how many images existed");
  const recordFiles = readdirSync(imageStore.records).filter((n) => n.endsWith(".json"));
  const saved = recordFiles.map((n) => readFileSync(join(imageStore.records, n), "utf8")).join("\n");
  ok(recordFiles.length > 0 && saved.includes(run.runId), "P4-1: the run record file was saved");
  ok(!saved.includes("base64") && !saved.includes("AAAAA") && !saved.includes("data:image"), "P4-1: image bytes are not in the saved store record");
  rmSync(imageRoot, { recursive: true, force: true });
  delete run._images; // restart: memory is gone, the record keeps imageCount
  const lost = mgr._imageParts(run, { required_capabilities: ["vision"] });
  ok(lost.error === "images not available after restart", "P4-1: after restart a vision stage reports images unavailable");
  ok(!mgr._imageParts(run, { required_capabilities: [] }).error, "P4-1: after restart a non-vision stage is unaffected");
}

// --- plain message to the fl-coordinator agent starts a run (no envelope) ---
{
  const plainMessages = (text, agent = "fl-coordinator", where = "user") => {
    // Short fixture tasks below are supplied by the coordinator from context.
    const confirmation = /^(?:(--read|--dry|--write) )?(?:fix the parser|Inspect the parser\.|inspect the code|plan the change|change it|explain why --read is a flag|approve 0123456789abcdef|deny fl-x 0123456789abcdef|first task|look at this)$/.exec(text);
    const m = makeMessages(confirmation ? [confirmation[1], "Go ahead"].filter(Boolean).join(" ") : text);
    if (where === "user") m.msg_user.info.agent = agent;
    else if (where === "assistant-agent") m.msg_asst.info.agent = agent;
    else if (where === "assistant-mode") m.msg_asst.info.mode = agent;
    return m;
  };
  const runOf = (mgr) => [...mgr.runs.values()][0];
  // default READ (write only with --write or when the assessment says task.writes); text is the task; created through user info.agent
  {
    const { mgr, v2 } = makeManager({ messages: plainMessages("fix the parser") });
    const out = await mgr.start(CTX, { op: "start", task: "fix the parser" });
    ok(out.metadata.code !== "OUT_OF_SCOPE" && runOf(mgr)?.task === "fix the parser" && runOf(mgr).mode === "read" && /--write/.test(out.output), `plain: a message to fl-coordinator starts a READ run and the report says how to rerun with --write (mode=${runOf(mgr)?.mode}, code=${out.metadata.code})`);
    ok(v2._calls.create.length >= 1, "plain: the run dispatched its stages");
  }
  // the agent can also come from the assistant message (agent, then mode)
  for (const where of ["assistant-agent", "assistant-mode"]) {
    const { mgr } = makeManager({ messages: plainMessages("Inspect the parser.", "fl-coordinator", where) });
    await mgr.start(CTX, { op: "start", task: "Inspect the parser." });
    ok(runOf(mgr)?.task === "Inspect the parser.", `plain: agent read from ${where}`);
  }
  // undeterminable agent or another agent stays OUT_OF_SCOPE
  for (const [label, messages] of [["no agent info", plainMessages("hi", undefined, "none")], ["other agent", plainMessages("hi", "build")]]) {
    const { mgr, v2 } = makeManager({ messages });
    const out = await mgr.start(CTX, { op: "start" });
    ok(out.metadata.code === "OUT_OF_SCOPE" && mgr.runs.size === 0 && v2._calls.create.length === 0, `plain: ${label} -> OUT_OF_SCOPE, no run`);
  }
  // flags: --read, --dry, --write, only at the start
  {
    const { mgr } = makeManager({ messages: plainMessages("--read inspect the code") });
    await mgr.start(CTX, { op: "start", task: "inspect the code" });
    ok(runOf(mgr).mode === "read" && runOf(mgr).task === "inspect the code", "plain: --read makes the run read-only and is stripped");
  }
  {
    const { mgr } = makeManager({ messages: plainMessages("--dry plan the change") });
    const out = await mgr.start(CTX, { op: "start", task: "plan the change" });
    ok(runOf(mgr).dry === true && runOf(mgr).task === "plan the change" && runOf(mgr).mode === "read", `plain: --dry plans only (dry=${runOf(mgr).dry})`);
    void out;
  }
  {
    const { mgr } = makeManager({ messages: plainMessages("--write change it") });
    await mgr.start(CTX, { op: "start", task: "change it" });
    ok(runOf(mgr).mode === "write" && runOf(mgr).task === "change it", "plain: --write is accepted (no-op)");
  }
  {
    const { mgr } = makeManager({ messages: plainMessages("explain why --read is a flag") });
    await mgr.start(CTX, { op: "start", task: "explain why --read is a flag" });
    ok(runOf(mgr).mode === "read" && runOf(mgr).task === "explain why --read is a flag", "plain: a flag inside the text is not a flag");
  }
  // /fl-run keeps read-only default; --read is a no-op there
  {
    const { mgr } = makeManager({ messages: makeMessages(RUN_ENV("--read look")) });
    await mgr.start(CTX, { op: "start" });
    ok(runOf(mgr).mode === "read" && runOf(mgr).task === "look", "/fl-run --read accepted, read-only");
    const w = makeManager({ messages: makeMessages(RUN_ENV("look")) });
    await w.mgr.start(CTX, { op: "start" });
    ok(runOf(w.mgr).mode === "read", "/fl-run without flags stays read-only");
  }
  // approvals never come from a plain message
  {
    const { mgr, v2 } = makeManager({ messages: plainMessages("approve 0123456789abcdef") });
    const resumed = await mgr.resume(CTX, { op: "resume", runId: "fl-whatever" });
    ok(resumed.metadata.code === "OUT_OF_SCOPE" && v2._calls.create.length === 0, "plain: op=resume from a plain message is refused");
    const started = await mgr.start(CTX, { op: "start", task: "approve 0123456789abcdef" });
    ok(runOf(mgr)?.task === "approve 0123456789abcdef" && !runOf(mgr).stages.some((s) => s.escalation) && runOf(mgr).paidDispatches === 0 && started.metadata.code !== "OUT_OF_SCOPE",
      "plain: 'approve <nonce>' is only task text, no decision is derived");
    const m2 = plainMessages("deny fl-x 0123456789abcdef");
    const s2 = makeManager({ messages: m2 });
    await s2.mgr.start(CTX, { op: "start", task: "deny fl-x 0123456789abcdef" });
    ok(runOf(s2.mgr).task === "deny fl-x 0123456789abcdef", "plain: 'deny ...' is only task text");
  }
  // an active run in the session refuses the plain message
  {
    const messages = plainMessages("first task");
    const { mgr, v2 } = makeManager({ messages });
    await mgr.start(CTX, { op: "start", task: "first task" });
    const first = runOf(mgr);
    first.state = "running";
    messages.msg_asst2 = { info: { id: "msg_asst2", parentID: "msg_user2" }, parts: [] };
    messages.msg_user2 = { info: { id: "msg_user2", agent: "fl-coordinator" }, parts: [{ type: "text", text: "Go ahead" }] };
    const before = v2._calls.create.length;
    const out = await mgr.start({ ...CTX, messageID: "msg_asst2" }, { op: "start", task: "second task" });
    ok(out.metadata.code === "RUN_CONFLICT" && /a run is active/.test(out.output) && out.output.includes(first.runId) && /fl-resume/.test(out.output), `plain: active run refuses with a clear report (${out.metadata.code})`);
    ok(mgr.runs.size === 1 && v2._calls.create.length === before, "plain: no new run and no new child while one is active");
  }
  // images flow as with /fl-run
  {
    const messages = plainMessages("look at this");
    messages.msg_user.parts.push({ type: "file", mime: "image/png", url: "data:image/png;base64,AAAAA", filename: "i.png" });
    const { mgr } = makeManager({ messages });
    await mgr.start(CTX, { op: "start", task: "look at this" });
    ok(runOf(mgr).imageCount === 1, "plain: images attached to the message are collected");
  }
  // synthetic/ignored text never counts as the plain task
  {
    const messages = plainMessages("");
    const typed = "Inspect the parser and explain why its input validation fails.";
    messages.msg_user.parts = [{ type: "text", text: typed }, { type: "text", synthetic: true, text: "injected" }, { type: "text", ignored: true, text: "ignored" }];
    const { mgr } = makeManager({ messages });
    await mgr.start(CTX, { op: "start" });
    ok(runOf(mgr)?.task === typed, "plain: only the user's own typed text is the task");
  }
  // a message that starts with the marker but is malformed is not downgraded to a plain task
  {
    const { mgr } = makeManager({ messages: plainMessages("[FL-ORCHESTRATE v1\nop=run\nargs=oops") });
    const out = await mgr.start(CTX, { op: "start" });
    ok(out.metadata.code === "OUT_OF_SCOPE" && mgr.runs.size === 0, "plain: a malformed envelope is refused, never run as plain text");
  }
}

// ---- guards: no-progress, child cap, pre-checks, plan critic, recut ----------------------------------------------------
const plannerWithVerification = (id, summary = "planned") => JSON.stringify({ stageId: id, status: "pass", summary, evidence: [{ kind: "file", ref: "README.md", observation: "read" }],
  scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [], verification: { commands: [{ command: "node --test", purpose: "unit" }], testsToAdd: [] } });
const WRITE_DOC = (extra = {}) => makeDoc([
  { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free", ...extra },
  { id: "s2", purpose: "implement", role: "implementer", recommended_lane: "code", model_tier: "free", depends_on: ["s1"], ...extra },
], "implement_validate");
// The tester and the reviewer share the fl-reviewer agent: the sequence is read from the handoff text.
const agentsOf = (v2) => v2._calls.prompt.map((p) => { const t = p.parts[0].text; return /STAGE REVISION/.test(t) ? "revision" : (t.match(/role: (\w+)/)?.[1] ?? "?"); });

// 1) no progress: the same invalid result twice in a row is not retried a third time (maxQualityRevisions 3 would allow it)
{
  const v2 = makeV2({ promptFn: async () => textReply("garbage") });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { limits: { stageTimeoutMs: 4000, maxQualityRevisions: 3, maxStageAttempts: 4 } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 2 && run.diagnostics.some((d) => /no progress: two consecutive attempts/.test(d)) && run.stages[0].errors.some((e) => /no progress/.test(e)),
    `loop guard: two identical failures stop the retries with a clear report (${v2._calls.create.length} children)`);
}
{
  // a different failure each time is not stopped by the guard. The counter is the ATTEMPT (one child session per
  // attempt), not the prompt: an invalid turn inside one session also spends the one same-session re-ask.
  const seen = new Set();
  const v2 = makeV2({ promptFn: async (args) => {
    seen.add(args.sessionID);
    const attempt = seen.size;
    return textReply(attempt === 1 ? "garbage" : attempt === 2 ? JSON.stringify({ stageId: "zzz", status: "pass", summary: "x" }) : "yet another invalid answer");
  } });
  const { mgr } = makeManager({ doc: plannerDoc(), v2, configOverrides: { limits: { stageTimeoutMs: 4000, maxQualityRevisions: 2, maxStageAttempts: 4 } } });
  await mgr.start(CTX, { op: "start" });
  ok(v2._calls.create.length === 3, `loop guard: failures that differ are retried within the quality budget (${v2._calls.create.length} children)`);
}

// 2) per-run child-session cap
{
  const doc = makeDoc([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
    { id: "s2", purpose: "plan more", role: "planner", recommended_lane: "plan", model_tier: "free", depends_on: ["s1"] },
  ]);
  const v2 = makeV2({ promptFn: async (_a, _c, next) => textReply(planResult("s1").replace('"s1"', `"${_a.parts[0].text.match(/stage: ([^ ]+)/)[1]}"`)) });
  const { mgr } = makeManager({ doc, v2, configOverrides: { limits: { stageTimeoutMs: 4000, maxChildSessionsPerRun: 1 } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state === "blocked" && v2._calls.create.length === 1 && run.childSessions === 1 && run.stages.some((s) => (s.errors ?? []).some((e) => /child session cap reached/.test(e))),
    "child cap: limits.maxChildSessionsPerRun stops the run with a report instead of another child");
}

// 3) pre-checks: a failing plan command (in testCommands) sends the stage back to the implementer; the reviewer is not dispatched
for (const mode of ["fails-then-passes", "fails-twice-same"]) {
  let testerCalls = 0;
  const v2 = makeV2({
    overrideTester: true,
    promptFn: async (args) => {
      const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
      if (args.agent === "fl-planner") return textReply(plannerWithVerification(stage));
      if (args.agent === "fl-implementer") return textReply(implResult("s2"));
      if (stage.startsWith("fl-tester-")) {
        testerCalls++;
        const bad = mode === "fails-twice-same" || testerCalls === 1;
        return textReply(JSON.stringify({ stageId: stage, status: "pass", summary: "checked", tests: [{ command: "node --test", status: bad ? "failed" : "passed", exitCode: bad ? 1 : 0 }] }));
      }
      return textReply(reviewResult(stage));
    },
  });
  v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [
    { tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: mode === "fails-twice-same" || testerCalls === 1 ? 1 : 0 }, output: "FAIL src/a.test.js\n  expected 1 got 2" } },
    { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
  ].map((part) => ({ type: "tool", sessionID, ...part })) }];
  const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write fix it")), configOverrides: { testCommands: ["node --test"] } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const order = agentsOf(v2);
  if (mode === "fails-then-passes") {
    ok(out.metadata.state === "done" && testerCalls === 2 && order.join() === "planner,implementer,tester,revision,tester,reviewer",
      `pre-check: a failing plan command goes back to the implementer (revision) before any reviewer (${order.join(",")})`);
    ok(v2._calls.prompt.some((p) => /pre-check failed \(exit 1\)/.test(p.parts[0].text) && /expected 1 got 2/.test(p.parts[0].text)), "pre-check: the revision handoff carries the failing command and the output tail");
    ok(!order.slice(0, order.indexOf("revision")).includes("reviewer"), "pre-check: no reviewer call is spent while the pre-check fails");
  } else {
    ok(out.metadata.state === "failed" && testerCalls === 2 && !order.includes("reviewer") && run.diagnostics.some((d) => /pre-check .* failed twice the same way/.test(d)),
      `pre-check: the same failure twice is not sent back again and the reviewer is never dispatched (${order.join(",")})`);
  }
}
{
  // preChecks=false: a failing tester stays a failed stage (old behaviour)
  const v2 = makeV2({ overrideTester: true, promptFn: async (args) => {
    const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
    if (args.agent === "fl-planner") return textReply(plannerWithVerification(stage));
    if (args.agent === "fl-implementer") return textReply(implResult("s2"));
    return textReply(JSON.stringify({ stageId: stage, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "failed", exitCode: 1 }] }));
  } });
  v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [{ type: "tool", sessionID, tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 1 } } }] }];
  const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write fix it")), configOverrides: { testCommands: ["node --test"], generation: { preChecks: false } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "failed" && agentsOf(v2).filter((a) => a === "revision").length === 0, "pre-check: generation.preChecks=false keeps the old failed tester stage");
}
{
  // lintCommands: a failing lint command is a pre-check too, a passing one is required evidence
  let testerCalls = 0;
  const run = async (lintExit) => {
    const v2 = makeV2({ overrideTester: true, promptFn: async (args) => {
      const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
      if (args.agent === "fl-planner") return textReply(plannerWithVerification(stage));
      if (args.agent === "fl-implementer") return textReply(implResult("s2"));
      if (stage.startsWith("fl-tester-")) {
        testerCalls++;
        const lintOk = lintExit(testerCalls) === 0;
        return textReply(JSON.stringify({ stageId: stage, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "passed", exitCode: 0 }, { command: "npm run lint", status: lintOk ? "passed" : "failed", exitCode: lintOk ? 0 : 2 }] }));
      }
      return textReply(reviewResult(stage));
    } });
    v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [
      { tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 0 } } },
      { tool: "bash", state: { status: "completed", input: { command: "npm run lint" }, metadata: { exit: lintExit(testerCalls), }, output: "lint: no-unused-vars" } },
      { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
    ].map((part) => ({ type: "tool", sessionID, ...part })) }];
    const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write fix it")), configOverrides: { testCommands: ["node --test"], lintCommands: ["npm run lint"] } });
    const out = await mgr.start(CTX, { op: "start" });
    return { out, v2, mgr };
  };
  testerCalls = 0;
  const bad = await run((n) => (n === 1 ? 2 : 0));
  ok(bad.out.metadata.state === "done" && agentsOf(bad.v2).filter((a) => a === "revision").length === 1, "lintCommands: a failing lint command sends the stage back to the implementer, then the run completes");
  ok(rulesetOfTester(bad.mgr), "lintCommands: the tester gets an exact allow rule for the lint command");
}
function rulesetOfTester(mgr) { return mgr.lintCommands.length === 1 && mgr.testCommands.length === 1; }

// fail-to-pass wiring: a new test that also passes on the commit the run started from goes back to the implementer as a revision
// item (the pre-check send-back path), then the run completes once the test needs the change; an implementer that never fixes it
// is not sent back again and the stage fails. The workspace here is a real git repository (removed again after the block).
for (const mode of ["fixed-by-revision", "never-fixed"]) {
  const git = (...args) => execFileSync("git", ["-C", WORKTREE, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", ...args], { stdio: "ignore" });
  git("init", "-q");
  git("add", "-A");
  git("commit", "-q", "-m", "base");
  const TEST = "tests/t.cjs";
  const trivial = "process.exit(0);\n";
  const needsChange = "if (require('node:fs').readFileSync('src/a.js', 'utf8') !== 'fixed') process.exit(1);\n";
  let implCalls = 0;
  const plan = (stage) => JSON.stringify({ stageId: stage, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }],
    scope: ["src/", "tests/"], steps: ["s"], acceptance: ["tests pass"], unverified: [], verification: { commands: [{ command: `node ${TEST}`, purpose: "new test" }], testsToAdd: [TEST] } });
  const v2 = makeV2({ overrideTester: true, diff: [{ file: "src/a.js" }, { file: TEST }], promptFn: async (args) => {
    const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
    if (args.agent === "fl-planner") return textReply(plan(stage));
    if (args.agent === "fl-implementer") {
      implCalls++;
      mkdirSync(join(WORKTREE, "tests"), { recursive: true });
      const fix = mode === "fixed-by-revision" && implCalls >= 2;
      writeFileSync(join(WORKTREE, "src", "a.js"), fix ? "fixed" : "fixture");
      writeFileSync(join(WORKTREE, TEST), fix ? needsChange : trivial);
      return textReply(implResult("s2", ["src/a.js", TEST]));
    }
    if (stage.startsWith("fl-tester-")) return textReply(JSON.stringify({ stageId: stage, status: "pass", summary: "checked", tests: [{ command: `node ${TEST}`, status: "passed", exitCode: 0 }] }));
    return textReply(reviewResult(stage));
  } });
  v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [
    { tool: "bash", state: { status: "completed", input: { command: `node ${TEST}` }, metadata: { exit: 0 } } },
    { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
    { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, TEST) } } },
  ].map((part) => ({ type: "tool", sessionID, ...part })) }];
  try {
    const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write add a test")), configOverrides: { testCommands: [`node ${TEST}`], writePaths: ["src/a.js", TEST] } });
    const out = await mgr.start(CTX, { op: "start" });
    const run = lastRun(mgr);
    const order = agentsOf(v2);
    const revisionText = v2._calls.prompt.filter((p) => /STAGE REVISION/.test(p.parts[0].text)).map((p) => p.parts[0].text).join("\n");
    ok(run.baseCommit?.length === 40 && run.baseClean === true, "fail-to-pass wiring: the run records its base commit and a clean start tree");
    ok(/test does not fail without the change: tests\/t\.cjs/.test(revisionText), "fail-to-pass wiring: the implementer revision carries the finding text");
    if (mode === "fixed-by-revision") {
      ok(out.metadata.state === "done" && order.join() === "planner,implementer,tester,revision,tester,reviewer",
        `fail-to-pass wiring: a test that passes on the base is sent back to the implementer, and the revised test is accepted (${order.join(",")})`);
    } else {
      ok(out.metadata.state === "failed" && !order.includes("reviewer") && order.filter((a) => a === "revision").length === 1,
        `fail-to-pass wiring: an unfixed test is sent back once, then the stage fails and no reviewer runs (${order.join(",")})`);
    }
  } finally {
    rmSync(join(WORKTREE, ".git"), { recursive: true, force: true });
    rmSync(join(WORKTREE, "tests"), { recursive: true, force: true });
    writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");
  }
}

// 4) plan critic for heavy tasks: one critic pass, one planner revision; off for normal difficulty
{
  const critReply = (id) => textReply(JSON.stringify({ stageId: id, status: "changes", summary: "gaps", evidence: [], findings: [{ severity: "warning", message: "step order wrong: tests before code", proposedFix: "reorder" }], unverified: [] }));
  const mk = (difficulty, generation = {}) => {
    const v2 = makeV2({ promptFn: async (args) => {
      const text = args.parts[0].text;
      const stage = text.match(/stage: ([^ ]+)/)?.[1] ?? "";
      if (stage.endsWith("-critic")) return critReply(stage);
      return textReply(/plan critic reviewed your previous plan/.test(text) ? planResult(stage).replace("planned", "planned v2") : planResult(stage));
    } });
    return { v2, ...makeManager({ doc: makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free", difficulty }]), v2, configOverrides: { generation: { researchers: { enabled: false }, planCritic: { enabled: true }, ...generation } } }) };
  };
  const heavy = mk("heavy");
  const out = await heavy.mgr.start(CTX, { op: "start" });
  const run = lastRun(heavy.mgr);
  ok(out.metadata.state === "done" && heavy.v2._calls.create.length === 3 && run.stages[0].result.summary === "planned v2" && run.diagnostics.some((d) => /plan revised once after the critic/.test(d)),
    `plan critic: heavy plan -> critic child -> one planner revision (${heavy.v2._calls.create.length} children)`);
  ok(heavy.v2._calls.create[1].title.endsWith("s1-critic") && heavy.v2._calls.create[1].agent === "fl-reviewer" && /plan critic/.test(heavy.v2._calls.prompt[1].parts[0].text), "plan critic: the critic is a read-only reviewer child");
  ok(run.stages.length === 1, "plan critic: the critic is not a stage of the plan");
  ok(run.diagnostics.some((d) => /plan critic \[difficulty heavy\]/.test(d)), "plan critic: the diagnostics name the difficulty that triggered it");
  const normal = mk("normal");
  await normal.mgr.start(CTX, { op: "start" });
  ok(normal.v2._calls.create.length === 3, "plan critic: on for normal (medium) difficulty by default");
  const light = mk("light");
  await light.mgr.start(CTX, { op: "start" });
  ok(light.v2._calls.create.length === 1, "plan critic: off for light difficulty by default");
  const many = mk("light", { planCritic: { minStages: 1 } });
  await many.mgr.start(CTX, { op: "start" });
  ok(many.v2._calls.create.length === 3, "plan critic: planCritic.minStages triggers it by stage count");
  const off = mk("heavy", { planCritic: { enabled: false } });
  await off.mgr.start(CTX, { op: "start" });
  ok(off.v2._calls.create.length === 1, "plan critic: planCritic.enabled=false turns it off");
}
{
  // a critic with no findings costs one child and no revision
  const v2 = makeV2({ promptFn: async (args) => {
    const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
    return textReply(stage.endsWith("-critic") ? JSON.stringify({ stageId: stage, status: "pass", summary: "sound", evidence: [], findings: [], unverified: [] }) : planResult(stage));
  } });
  const { mgr } = makeManager({ doc: makeDoc([{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free", difficulty: "heavy" }]), v2, configOverrides: { generation: { researchers: { enabled: false }, planCritic: { enabled: true } } } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && v2._calls.create.length === 2, "plan critic: no findings -> no planner revision");
}

// 4b) read-only research scouts [parallel, narrow, free]: up to generation.researchers.max children before a planning stage
{
  const scoutReply = (id) => textReply(JSON.stringify({ stageId: id, status: "pass", summary: `found for ${id}`, evidence: [{ kind: "file", ref: "src/a.js", observation: "the function lives here" }], scope: ["src/"], steps: ["finding one", "finding two"], acceptance: ["answered: where"], unverified: [] }));
  const classified = (stages, kind = "research", difficulty = "normal") => {
    const doc = makeDoc(stages);
    doc.task = { kind, writes: false, difficulty, classified_by: "model", confidence: "high", reason: "r" };
    return doc;
  };
  const mk = ({ generation = {}, kind = "research", difficulty = "normal", fail = false, extraLimits = {} } = {}) => {
    SNAPSHOT.lanes["fast-free"] = { priceClass: "free", toolCall: true, contextTokens: 32768, outputTokens: 4096 };
    const v2 = makeV2({ promptFn: async (args) => {
      const text = args.parts[0].text;
      const stage = text.match(/stage: ([^ ]+)/)?.[1] ?? "";
      if (stage.includes("-scout")) return fail ? { info: { parentID: "msg_child_user", error: { name: "UnknownError", data: { message: "boom" } } }, parts: [] } : scoutReply(stage);
      return textReply(planResult(stage));
    } });
    const made = makeManager({ messages: makeMessages(RUN_ENV("add a guard to src/a.js")), doc: classified([{ id: "s1", purpose: "plan the change to src/a.js", role: "planner", recommended_lane: "plan", model_tier: "free" }], kind, difficulty), v2,
      configOverrides: { generation: { lanes: { ...CONFIG.generation.lanes, "fast-free": "fast-free" }, ...generation }, limits: { ...CONFIG.limits, ...extraLimits } } });
    return { v2, ...made };
  };
  try {
    const on = mk();
    const out = await on.mgr.start(CTX, { op: "start" });
    const run = lastRun(on.mgr);
    const scouts = on.v2._calls.create.filter((c) => /-scout\d$/.test(c.title));
    ok(out.metadata.state === "done" && scouts.length === 2 && on.v2._calls.create.length === 3, `research scouts: 2 scouts + the planner (${on.v2._calls.create.length} children)`);
    ok(scouts.every((c) => c.model.id === "fast-free" && c.agent === "fl-planner"), "research scouts: they run on the fast-free lane through the read-only planner agent");
    ok(scouts.every((c) => c.permission.some((p) => p.permission === "edit" && p.action === "deny") && c.permission.some((p) => p.permission === "bash" && p.action === "deny") && c.permission.some((p) => p.permission === "task" && p.action === "deny") && c.permission.some((p) => p.permission === "execute" && p.action === "deny")),
      "research scouts: edit, shell, execute and subagent are denied (rulesetFor)");
    ok(run.stages.length === 1 && run.childSessions === 3, "research scouts: not stages of the plan, counted as child sessions");
    ok(run.stages[0].research?.length === 2 && run.diagnostics.some((d) => /research fan-out: 2\/2/.test(d)), "research scouts: the compact findings are stored on the planning stage");
    const plannerHandoff = on.v2._calls.prompt.find((p) => /stage: s1 /.test(p.parts[0].text))?.parts[0].text ?? "";
    ok(/research findings from read-only scouts/.test(plannerHandoff) && /\[locate\] found for s1-scout1/.test(plannerHandoff) && /src\/a\.js: the function lives here/.test(plannerHandoff), "research scouts: the planner handoff carries the findings block");
    const scoutHandoff = on.v2._calls.prompt.find((p) => /-scout1 /.test(p.parts[0].text))?.parts[0].text ?? "";
    ok(/question \(locate\)/.test(scoutHandoff) && /start from .*src\/a\.js/.test(scoutHandoff), "research scouts: each scout gets one narrow question and the path hints of the task");
    const off = mk({ generation: { researchers: { enabled: false } } });
    await off.mgr.start(CTX, { op: "start" });
    ok(off.v2._calls.create.length === 1, "research scouts: researchers.enabled=false turns them off");
    const three = mk({ generation: { researchers: { max: 3 } } });
    await three.mgr.start(CTX, { op: "start" });
    ok(three.v2._calls.create.length === 4, "research scouts: researchers.max=3 runs three scouts");
    const light = mk({ difficulty: "light" });
    await light.mgr.start(CTX, { op: "start" });
    ok(light.v2._calls.create.length === 1, "research scouts: a light task gets none");
    const capped = mk({ extraLimits: { maxChildSessionsPerRun: 2 } });
    const cappedOut = await capped.mgr.start(CTX, { op: "start" });
    ok(capped.v2._calls.create.length === 2 && cappedOut.metadata.state === "done", "research scouts: they count against maxChildSessionsPerRun and leave one session for the planner");
    const failing = mk({ fail: true });
    const failOut = await failing.mgr.start(CTX, { op: "start" });
    ok(failOut.metadata.state === "done" && !lastRun(failing.mgr).stages[0].research && lastRun(failing.mgr).diagnostics.some((d) => /did not deliver/.test(d)), "research scouts: a scout that fails never fails the stage");
  } finally {
    delete SNAPSHOT.lanes["fast-free"];
  }
}

// 5) recut (P6-5): a write stage that failed every band is cut once into <= 3 smaller stages; a recut stage is never recut
let changeSeq = 0;
for (const mode of ["separable", "not-separable", "sub-stages-fail"]) {
  const v2 = makeV2({ promptFn: async (args) => {
    const text = args.parts[0].text;
    const stage = text.match(/stage: ([^ ]+)/)?.[1] ?? "";
    if (stage === "s1") return textReply(planResult("s1"));
    if (stage === "s2-recut") {
      return textReply(mode === "not-separable"
        ? JSON.stringify({ stageId: stage, status: "blocked", summary: "one change touches the same files everywhere", evidence: [], findings: [], unverified: [], scope: ["n/a"], steps: ["n/a"], acceptance: ["n/a"] })
        : JSON.stringify({ stageId: stage, status: "pass", summary: "split", evidence: [], findings: [], unverified: [], scope: ["src/a.js", "src/b.js"], steps: ["src/a.js :: part a", "src/b.js :: part b"], acceptance: ["both parts"] }));
    }
    if (/^s2-r\d$/.test(stage) && mode === "separable") return textReply(implResult(stage));
    return textReply(implChanges(stage || "s2").replace("style issue", `style issue ${++changeSeq}`));
  } });
  const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write fix it")), configOverrides: { generation: { escalation: { mode: "never" } } } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  if (mode === "separable") {
    ok(out.metadata.state === "done" && run.recuts?.length === 1 && run.recuts[0].into.join() === "s2-r1,s2-r2" && !run.stages.some((s) => s.id === "s2") && run.stages.filter((s) => s.recutOf === "s2").length === 2,
      `recut: a stage that failed every band is cut into 2 smaller stages and the run completes (${out.metadata.state})`);
    const rev = run.stages.find((s) => s.role === "reviewer" || s.role === "tester");
    ok(rev && rev.depends_on.includes("s2-r1") && rev.depends_on.includes("s2-r2"), "recut: dependants wait for every sub-stage");
  } else if (mode === "not-separable") {
    ok(out.metadata.state === "blocked" && !run.recuts?.length && run.diagnostics.some((d) => /recut refused/.test(d)) && run.stages.find((s) => s.id === "s2").status === "blocked", "recut: files not separable -> the stage blocks with the planner's reason");
  } else {
    const subs = v2._calls.create.filter((c) => /s2-r\d/.test(c.title) && !/-recut/.test(c.title));
    ok(out.metadata.state !== "done" && run.recuts?.length === 1 && !v2._calls.create.some((c) => /-r\d-recut/.test(c.title)) && subs.length > 0,
      "recut: a failing recut stage is never recut again (depth 1)");
  }
}

// 6) the run report carries what the passed stages found (## Result), so the coordinator can answer the question
{
  const found = (id, extra = {}) => JSON.stringify({ stageId: id, status: "pass", summary: "the parser splits on commas first", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }],
    findings: [{ severity: "warning", message: "no handling of quoted commas", file: "src/a.js" }, { severity: "info", message: "covered by one test" }],
    scope: ["src/"], steps: ["read it"], acceptance: ["answered"], unverified: ["the CLI wrapper"], ...extra });
  const v2 = makeV2({ promptFn: async (args) => textReply(found(args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "s1")) });
  const { mgr } = makeManager({ v2, messages: makeMessages(RUN_ENV("what does the parser do?")) });
  const out = await mgr.start(CTX, { op: "start" });
  const text = out.output;
  const at = text.indexOf("## Result");
  ok(out.metadata.state === "done" && at > text.indexOf("stages:"), "result: a passed read run has a ## Result section after the stage list");
  ok(/### s1 \[planner\]\nthe parser splits on commas first/.test(text), "result: the stage heading and its summary");
  ok(text.includes("- [warning] no handling of quoted commas (src/a.js)") && text.includes("- [info] covered by one test") && text.includes("unverified: the CLI wrapper"), "result: findings as - [severity] message (file), and the unverified list");
}
{
  const long = "x".repeat(900);
  const many = Array.from({ length: 10 }, (_, i) => ({ severity: "info", message: `${i}-${long}` }));
  const v2 = makeV2({ promptFn: async (args) => textReply(JSON.stringify({ stageId: args.parts[0].text.match(/stage: ([^ ]+)/)?.[1], status: "pass", summary: "big", findings: many, scope: ["a"], steps: ["a"], acceptance: ["a"], unverified: [] })) });
  const { mgr } = makeManager({ v2 });
  const out = await mgr.start(CTX, { op: "start" });
  const section = out.output.slice(out.output.indexOf("## Result"), out.output.indexOf("paid model sessions:"));
  ok(section.length < 6200 && /\[result cut at 6000 characters\]/.test(section), `result: the section is capped near 6000 characters and the cut is marked (${section.length})`);
}
{
  // a write run lists the changed paths
  const v2 = makeV2({ promptFn: async (args) => {
    const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
    return textReply(args.agent === "fl-planner" ? planResult(stage) : implResult(stage));
  } });
  const { mgr } = makeManager({ doc: WRITE_DOC(), v2, messages: makeMessages(RUN_ENV("--write fix it")), configOverrides: { testCommands: ["node --test"] } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(/### s2 \[implementer\]\nimplemented\nchanged: src\/a\.js/.test(out.output), "result: an implementer stage lists its changed paths");
}
{
  // nothing passed: no Result section
  const blocked = (id) => JSON.stringify({ stageId: id, status: "blocked", summary: "cannot tell", evidence: [], findings: [], unverified: [], scope: ["n/a"], steps: ["n/a"], acceptance: ["n/a"] });
  const v2 = makeV2({ promptFn: async (args) => textReply(blocked(args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "s1")) });
  const { mgr } = makeManager({ v2 });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state !== "done" && !out.output.includes("## Result"), `result: a run with no passed stage has no Result section (${out.metadata.state})`);
  ok(!/explore \/ fl-planner|fl-planner, fl-implementer/.test(out.output) && !/use the free agents/.test(out.output), "texts: the report no longer sends the user to the hidden stage agents");
  const refusal = mgr._refusal("X", "m", {});
  ok(/build or plan agent/.test(refusal.output) && !/fl-planner/.test(refusal.output), "texts: the refusal names the build or plan agent");
}

// 7) --direct: one stage, no assessment, no questions, no scouts; the write gates stay
{
  SNAPSHOT.lanes["fast-free"] = { priceClass: "free", toolCall: true, contextTokens: 32768, outputTokens: 4096 };
  try {
    const mk = (args, { flags = {}, v2 = null, config = {} } = {}) => {
      const made = makeManager({ messages: makeMessages(RUN_ENV(args)), v2: v2 ?? makeV2({ promptFn: async (a) => {
        const stage = a.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? "";
        return textReply(a.agent === "fl-implementer" ? implResult(stage) : planResult(stage));
      } }), configOverrides: { generation: { lanes: { ...CONFIG.generation.lanes, "fast-free": "fast-free" } }, ...config } });
      let assessCalls = 0;
      made.mgr.assessment = { assess: async () => { assessCalls++; return { ok: false, code: "X", message: "must not be asked" }; } };
      return { ...made, assessCalls: () => assessCalls };
    };
    const read = mk("--direct what does src/a.js do?");
    const out = await read.mgr.start(CTX, { op: "start" });
    const run = lastRun(read.mgr);
    ok(read.assessCalls() === 0, "direct: the door is never called");
    ok(out.metadata.state === "done" && run.stages.length === 1 && run.stages[0].role === "researcher" && read.v2._calls.create.length === 1, `direct: one researcher stage, no scouts, no planner (${run.stages.map((s) => s.role)}, ${read.v2._calls.create.length} children)`);
    ok(/strategy: direct \(forced, no assessment\)/.test(out.output) && out.output.includes("## Result"), "direct: the report states the strategy and carries the result");
    ok(run.mode === "read" && !run.questions?.length && run.state === "done", "direct: read mode, no questions");
    const dry = mk("--direct --dry what does src/a.js do?");
    const dryOut = await dry.mgr.start(CTX, { op: "start" });
    ok(dry.assessCalls() === 0 && dry.v2._calls.create.length === 0 && /DRY RUN/.test(dryOut.output) && /strategy: direct \(forced, no assessment\)/.test(dryOut.output), "direct: --dry shows the one-stage plan without any call");
    const write = mk("--direct --write add a guard to src/a.js", { config: { testCommands: ["node --test"] } });
    const wOut = await write.mgr.start(CTX, { op: "start" });
    const wRun = lastRun(write.mgr);
    ok(write.assessCalls() === 0 && wOut.metadata.state === "done" && agentsOf(write.v2).join() === "implementer,tester,reviewer" && wRun.stages.map((s) => s.role).join() === "implementer,tester,reviewer",
      `direct --write: an implementer, then the tester and reviewer gates (${agentsOf(write.v2).join()}; ${wRun.stages.map((s) => s.role).join()})`);
    ok(wRun.stages.some((s) => s.role === "reviewer" && s.requiredReview) && wRun.stages.some((s) => s.role === "tester" && s.requiredVerification), "direct --write: the review and verification gates are required");
  } finally {
    delete SNAPSHOT.lanes["fast-free"];
  }
}

// 8) scouts need a plan to feed: a single non-planner stage gets none, two stages do
{
  SNAPSHOT.lanes["fast-free"] = { priceClass: "free", toolCall: true, contextTokens: 32768, outputTokens: 4096 };
  try {
    const scoutReply = (id) => textReply(JSON.stringify({ stageId: id, status: "pass", summary: "found", evidence: [{ kind: "file", ref: "src/a.js", observation: "here" }], scope: ["src/"], steps: ["one"], acceptance: ["answered"], unverified: [] }));
    const mk = (stages) => {
      const doc = makeDoc(stages);
      doc.task = { kind: "research", writes: false, difficulty: "normal", classified_by: "model", confidence: "high", reason: "r" };
      const v2 = makeV2({ promptFn: async (a) => { const stage = a.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? ""; return stage.includes("-scout") ? scoutReply(stage) : textReply(planResult(stage)); } });
      return { v2, ...makeManager({ doc, v2, configOverrides: { generation: { lanes: { ...CONFIG.generation.lanes, "fast-free": "fast-free" } } } }) };
    };
    const researcher = { id: "s1", purpose: "answer", role: "researcher", recommended_lane: "plan", model_tier: "free" };
    const single = mk([researcher]);
    await single.mgr.start(CTX, { op: "start" });
    ok(single.v2._calls.create.length === 1, `scouts: a single research stage gets none (${single.v2._calls.create.length} children)`);
    const two = mk([researcher, { ...researcher, id: "s2", depends_on: ["s1"] }]);
    await two.mgr.start(CTX, { op: "start" });
    ok(two.v2._calls.create.filter((c) => /-scout\d$/.test(c.title)).length === 4, "scouts: a run of two stages still gets them (2 per research stage)");
  } finally {
    delete SNAPSHOT.lanes["fast-free"];
  }
}

if (failed) {
  console.error(`\n${failed} run-manager test(s) FAILED`);
  process.exit(1);
}
console.log("\nall run-manager tests passed");
