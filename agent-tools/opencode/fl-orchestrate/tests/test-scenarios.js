// fl-orchestrate tests: table-driven orchestration scenarios (offline, fake SDK clients).
// Every row scripts the child outcome of each attempt and asserts the exact dispatch sequence
// (stageId, band, lane, outcome), the final run state and the number of paid dispatches.
import { assessmentDocument } from "./assessment-fixture.js";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager } from "../runner.js";
import { legacyConfig, legacyStages } from "./legacy-policy.js";

const DUMP = process.env.DUMP === "1";
let failed = 0;
const ok = (cond, name, extra = "") => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}${extra ? `\n  ${extra}` : ""}`); }
};

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-scenarios-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));
mkdirSync(join(WORKTREE, "src"));
writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");

// ---- fixtures (copied from test-run-manager.js, plus -free variants for difficulty ordering) ----
const BASE_CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: {
    planCritic: { enabled: false },
    providerId: "free-llm",
    lanes: { plan: "plan", code: "code", agent: "agent", review: "review", strong: "strong", "strong-free": "strong-free", "fast-free": "fast-free", "reasoning-free": "reasoning-free",
      paidPlan: "paid-plan", paidReview: "paid-review", incPlan: "inc-plan", incCode: "inc-code", incReview: "inc-review" },
    roleAlternates: { implementer: ["agent"] },
    capabilityMaxAgeSec: 86400,
  },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 2 },
};
const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192, ...extra });
const SNAPSHOT = {
  schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(),
  lanes: {
    review: card({ contextTokens: 16384, outputTokens: 4096 }),
    plan: card({ contextTokens: 16384, outputTokens: 4096 }),
    code: card(),
    agent: card({ contextTokens: 262144, outputTokens: 16384 }),
    strong: card({ contextTokens: 32768, outputTokens: 4096 }),
    "strong-free": card({ contextTokens: 65536 }),
    "fast-free": card({ contextTokens: 65536 }),
    "reasoning-free": card({ contextTokens: 65536 }),
    paidPlan: card({ priceClass: "premium", contextTokens: 65536, outputTokens: 8192 }),
    paidReview: card({ priceClass: "premium", contextTokens: 65536, outputTokens: 8192 }),
    incPlan: card({ priceClass: "premium", band: "included", contextTokens: 65536, outputTokens: 8192 }),
    incCode: card({ priceClass: "premium", band: "included", contextTokens: 65536, outputTokens: 8192 }),
    incReview: card({ priceClass: "premium", band: "included", contextTokens: 65536, outputTokens: 8192 }),
  },
};
const bandOfModel = (modelID) => {
  const key = Object.entries(BASE_CONFIG.generation.lanes).find(([, id]) => id === modelID)?.[0];
  const c = key ? SNAPSHOT.lanes[key] : null;
  return c ? (c.band ?? (c.priceClass === "free" ? "free" : "priced")) : "?";
};

const planOk = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [] });
const implOk = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "implemented", evidence: [{ kind: "diff", ref: "src/a.js", observation: "verified" }], changedPaths: ["src/a.js"], unverified: [] });
const reviewOk = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "reviewed", evidence: [{ kind: "file", ref: "src/a.js", observation: "read and checked" }], findings: [], unverified: [] });
const reviewCritical = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "found a problem", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }], findings: [{ severity: "critical", message: "data loss on retry" }], unverified: [] });
const testerOk = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "passed", exitCode: 0 }] });

const textReply = (text) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text }] });
const errReply = (name, data = {}) => ({ info: { parentID: "msg_child_user", error: { name, data } }, parts: [] });

// Scripted child outcome of one attempt. The label is what the dispatch log records as its outcome.
const OUTCOMES = {
  pass: (stage, role) => textReply(role === "implementer" ? implOk(stage) : role === "reviewer" ? reviewOk(stage) : role === "tester" ? testerOk(stage) : planOk(stage)),
  passUnverified: (stage) => textReply(JSON.stringify({ ...JSON.parse(implOk(stage)), unverified: ["edge case not exercised"] })),
  invalid: () => textReply("no json here"),
  critical: (stage) => textReply(reviewCritical(stage)),
  "429": () => errReply("APIError", { message: "Too Many Requests", statusCode: 429, isRetryable: true }),
  "429r0": () => errReply("APIError", { message: "Too Many Requests", statusCode: 429, isRetryable: true, responseHeaders: { "retry-after": "0" } }),
  "429r600": () => errReply("APIError", { message: "Too Many Requests", statusCode: 429, isRetryable: true, responseHeaders: { "retry-after": "600" } }),
  "401": () => errReply("APIError", { message: "unauthorized", statusCode: 401 }),
  overflow: () => errReply("ContextOverflowError", { message: "too long" }),
  tech: () => errReply("UnknownError", { message: "boom" }),
};

let childSeq = 0;
// Fake v2 client. Every prompt is one dispatch: stageId, lane model, band and the scripted outcome are logged.
// `script` feeds planners/writers in dispatch order; `reviews` feeds reviewer stages (default pass); testers pass.
function makeScriptedV2(script, reviews, diffEntry = { file: "src/a.js" }, nativeCommand = "node --test", implVerification = undefined, planVerification = undefined) {
  const lastStage = new Map(); // a revision prompt carries no stage id: it belongs to the agent's previous stage
  const queue = [...script];
  const reviewQueue = [...(reviews ?? [])];
  const log = [];
  const calls = { create: [], prompt: [] };
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => { calls.create.push(args); return { id: `ses_child_${++childSeq}` }; },
      prompt: async (args) => {
        calls.prompt.push(args);
        // A revision prompt is the one with the STAGE REVISION header; a same-session re-ask carries the stage id only in
// the StageResult nudge, so "no stage marker" alone would mislabel it.
const revision = /STAGE REVISION/.test(args.parts[0].text);
        const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1] ?? lastStage.get(args.agent) ?? "s1";
        lastStage.set(args.agent, stage);
        const role = args.agent === "fl-implementer" ? "implementer" : args.agent === "fl-reviewer" ? (stage?.startsWith("fl-tester-") ? "tester" : "reviewer") : "planner";
        const outcome = role === "tester" ? "pass" : role === "reviewer" ? (reviewQueue.shift() ?? "pass") : (queue.shift() ?? "pass");
        log.push({ stage: revision ? `${stage}(revision)` : stage, band: bandOfModel(args.model?.modelID), lane: args.model?.modelID, outcome });
        const reply = OUTCOMES[outcome](stage, role);
        if (role === "planner" && planVerification) {
          let body = null;
          try { body = JSON.parse(reply.parts[0].text); } catch { /* invalid stays invalid */ }
          if (body?.stageId) reply.parts[0].text = JSON.stringify({ ...body, verification: planVerification });
        }
        if (role === "implementer" && implVerification) {
          let body = null;
          try { body = JSON.parse(reply.parts[0].text); } catch { /* an invalid answer stays invalid */ }
          if (body?.stageId) reply.parts[0].text = JSON.stringify({ ...body, verification: implVerification });
        }
        return reply;
      },
      messages: async ({ sessionID }) => [{
        info: { role: "assistant", sessionID },
        parts: [
          { tool: "bash", state: { status: "completed", input: { command: nativeCommand }, metadata: { exit: 0 } } },
          { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
        ].map((part) => ({ type: "tool", sessionID, ...part })),
      }],
      diff: async (args) => (args.messageID === "msg_child_user" ? [diffEntry] : []),
      abort: async () => true,
    },
    _calls: calls,
  };
  return { v2, log };
}

const RUN_ENV = (args) => `[FL-ORCHESTRATE v1\nop=run\nargs=${args}\n]`;
const envelope = (text) => ({
  msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
  msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text }] },
});
const CTX = { sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" };

const stage = (id, role, tier = "free", extra = {}) => ({
  id, purpose: role === "implementer" ? "implement" : role === "reviewer" ? "review" : "plan", role,
  recommended_lane: role === "implementer" ? "code" : "plan", model_tier: tier, ...extra,
});
const planner = (tier = "free") => [stage("s1", "planner", tier)];
const writer = (tier = "free") => [stage("s1", "implementer", tier)];
const PAID_PLANNER = { paidRoleLanes: { planner: "incPlan" } };

async function runRow(row) {
  const legacyEscalation = row.escalationMode ? { generation: { escalation: { mode: row.escalationMode } } } : {};
  const doc = assessmentDocument(row.noLegacy ? row.stages : legacyStages({ policy: row.policy ?? "free_first", ...legacyEscalation }, row.stages), row.strategy ?? "plan_execute");
  Object.assign(doc.analysis, row.analysis ?? {});
  const { v2, log } = makeScriptedV2(row.script ?? [], row.reviews, row.diff, row.nativeCommand, row.implVerification, row.planVerification);
  const config = {
    ...BASE_CONFIG, policy: row.policy ?? "free_first", ...(row.testCommands ? { testCommands: row.testCommands } : {}),
    generation: { ...BASE_CONFIG.generation, ...(row.generation ?? {}), ...(row.escalationMode ? { escalation: { mode: row.escalationMode, ...(row.onPaidUnavailable ? { onPaidUnavailable: row.onPaidUnavailable } : {}), ...(row.onFreeUnavailable ? { onFreeUnavailable: row.onFreeUnavailable } : {}) } } : {}) },
    limits: { ...BASE_CONFIG.limits, ...(row.limits ?? {}) },
  };
  const snapshot = { ...SNAPSHOT, lanes: { ...SNAPSHOT.lanes, ...(row.cards ?? {}) } };
  const msgs = envelope(RUN_ENV(row.write ? "--write fix the parser" : "fix the parser"));
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: msgs[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config: row.noLegacy ? config : legacyConfig(config, row.stages),
    assessment: { assess: async () => ({ ok: true, doc, diagnostics: {} }) },
    capabilitySnapshot: snapshot, now: () => Date.now(), log: () => {},
    ...(row.modelVariants ? { modelVariants: row.modelVariants } : {}),
  });
  const out = await mgr.start(CTX, { op: "start" });
  const run = [...mgr.runs.values()].at(-1);
  return { out, run, log, calls: v2._calls, mgr };
}

const fmt = (log) => log.map((x) => `${x.stage}|${x.band}|${x.lane}|${x.outcome}`);
const d = (s, band, lane, outcome) => `${s}|${band}|${lane}|${outcome}`;

const ROWS = [
  { name: "1 free_first: simple fix passes in the free band",
    stages: writer(), write: true, script: ["pass"], strategy: "implement_validate",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "2 free_first, ask: two quality failures in free -> awaiting_escalation, zero paid",
    stages: planner(), script: ["invalid", "invalid", "invalid", "invalid"], generation: PAID_PLANNER, escalationMode: "ask",
    expect: { state: "awaiting_escalation", paid: 0, rows: [d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid")] } },
  { name: "3 free_first, auto: two quality failures in free -> included band dispatched",
    stages: planner(), script: ["invalid", "invalid", "invalid", "invalid"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "done", paid: 1, rows: [d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "included", "inc-plan", "pass")] } },
  { name: "4 429 in free -> blocked, never paid (mode auto)",
    stages: planner(), script: ["429"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
  { name: "5 401 in free -> blocked, no retry, never paid",
    stages: planner(), script: ["401"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "401")] } },
  { name: "6a context overflow -> larger-context free lane",
    stages: planner(), script: ["overflow", "pass"], generation: { ...PAID_PLANNER, roleAlternates: { planner: ["strong"] } }, escalationMode: "auto",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "overflow"), d("s1", "free", "strong", "pass")] } },
  { name: "6b context overflow, no larger free lane -> one retry with a compressed handoff (P6-4)",
    stages: planner(), script: ["overflow", "pass"], generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, roleAlternates: { planner: ["strong"] } }, escalationMode: "auto",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "agent", "overflow"), d("s1", "free", "agent", "pass")] } },
  { name: "6c context overflow twice, no larger free lane -> blocked after the one compressed retry",
    stages: planner(), script: ["overflow", "overflow", "pass"], generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, roleAlternates: { planner: ["strong"] } }, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "agent", "overflow"), d("s1", "free", "agent", "overflow")] } },
  { name: "6d context overflow, compressHandoff=false -> blocked at once",
    stages: planner(), script: ["overflow", "pass"], generation: { ...PAID_PLANNER, roleLanes: { planner: "agent" }, roleAlternates: { planner: ["strong"] }, compressHandoff: false }, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "agent", "overflow")] } },
  { name: "7a technical failure -> one same-band alternate",
    stages: planner(), script: ["tech", "pass"], generation: { ...PAID_PLANNER, roleAlternates: { planner: ["agent"] } }, escalationMode: "auto",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "tech"), d("s1", "free", "agent", "pass")] } },
  { name: "7b technical failure on the alternate too -> failed, never paid",
    stages: planner(), script: ["tech", "tech", "pass"], generation: { ...PAID_PLANNER, roleAlternates: { planner: ["agent"] } }, escalationMode: "auto",
    expect: { state: "failed", paid: 0, rows: [d("s1", "free", "plan", "tech"), d("s1", "free", "agent", "tech")] } },
  { name: "8a free_only (migrated to never): premium_required stage runs free, never paid",
    stages: planner("premium_required"), policy: "free_only", generation: PAID_PLANNER, escalationMode: "auto", script: ["pass"],
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass")] } },
  { name: "8b free_only: premium_preferred + quality failures stay free, never paid",
    stages: planner("premium_preferred"), policy: "free_only", script: ["invalid", "invalid", "invalid", "invalid"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid")] } },
  { name: "8c free_only: 429 never leads to a paid band",
    stages: planner(), policy: "free_only", script: ["429"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
  { name: "8d free_only: premium_preferred that passes stays free",
    stages: planner("premium_preferred"), policy: "free_only", script: ["pass"], generation: PAID_PLANNER, escalationMode: "auto",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass")] } },
  { name: "8e never: premium_required stage runs free, never paid",
    stages: planner("premium_required"), policy: "quality_first", generation: PAID_PLANNER, escalationMode: "never", script: ["pass"],
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass")] } },
  { name: "8i the Assessment's premium_required / premium_preferred never start paid (no Start paid, mode auto)",
    stages: [stage("s1", "planner", "premium_required"), stage("s2", "reviewer", "premium_preferred", { depends_on: ["s1"] })], script: ["pass"], reviews: ["pass"],
    generation: { paidRoleLanes: { planner: "incPlan", reviewer: "incReview" } }, escalationMode: "auto", noLegacy: true,
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "plan", "pass")] } },
  { name: "8f never: premium_preferred + quality failures stay free, never paid",
    stages: planner("premium_preferred"), policy: "balanced", script: ["invalid", "invalid", "invalid", "invalid"], generation: PAID_PLANNER, escalationMode: "never",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid")] } },
  { name: "8g never: 429 never leads to a paid band",
    stages: planner(), policy: "quality_first", script: ["429"], generation: PAID_PLANNER, escalationMode: "never",
    expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
  { name: "8h never: premium_preferred that passes stays free",
    stages: planner("premium_preferred"), policy: "balanced", script: ["pass"], generation: PAID_PLANNER, escalationMode: "never",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass")] } },
  { name: "9 Start paid + ask: waits before the first dispatch",
    stages: planner("premium_preferred"), policy: "balanced", script: ["pass"], generation: PAID_PLANNER,
    expect: { state: "awaiting_escalation", paid: 0, rows: [] } },
  { name: "10 reviewer critical finding -> implementer revision, then re-review",
    stages: writer(), write: true, script: ["pass", "pass"], reviews: ["critical", "pass"], strategy: "implement_validate",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "critical"), d("s1(revision)", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "11 heavy stage (risk 4): the free band is exactly the free list / recommended lane (no difficulty lane table), band unchanged",
    stages: writer(), write: true, script: ["pass"], analysis: { risk: 4 }, strategy: "implement_validate",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "12a light stage: no light-lane preference either (fast-free is not pulled in)",
    stages: writer(), write: true, script: ["pass"], analysis: { complexity: 1, scope: 1, risk: 2 }, strategy: "implement_validate",
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "12b a configured free list is used in order: the first admissible entry wins",
    stages: writer(), write: true, script: ["pass"], strategy: "implement_validate",
    generation: { roleRoutes: { implementer: { free: [{ lane: "fast-free" }, { lane: "code" }] } } }, cards: { "fast-free": card({ contextTokens: 4096 }) },
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "12c the same list: the first entry is admissible -> it runs, the second is only a technical fallback",
    stages: writer(), write: true, script: ["pass"], strategy: "implement_validate",
    generation: { roleRoutes: { implementer: { free: [{ lane: "fast-free" }, { lane: "code" }] } } },
    expect: { state: "done", paid: 0, rows: [d("s1", "free", "fast-free", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
  { name: "13 daily paid limit reached -> the next paid Start falls back to free (reason recorded)",
    stages: [stage("s1", "planner", "premium_required"), stage("s2", "reviewer", "premium_required", { depends_on: ["s1"] })],
    script: ["pass"], reviews: ["pass"], generation: { paidRoleLanes: { planner: "incPlan", reviewer: "incReview" } }, escalationMode: "auto",
    limits: { maxPaidDispatchesPerDay: 1 },
    check: (res) => /daily paid dispatch limit/.test(res.run.stages[1].startFallback ?? "") && res.run.stages[1].result.unverified.some((u) => u.startsWith("not independently reviewed (paid reviewer unavailable:")),
    expect: { state: "done", paid: 1, rows: [d("s1", "included", "inc-plan", "pass"), d("s2", "free", "plan", "pass")] } },
  { name: "14 USD cap with an unknown priced cost -> the next paid Start falls back to free",
    stages: [stage("s1", "planner", "premium_required"), stage("s2", "reviewer", "premium_required", { depends_on: ["s1"] })],
    script: ["pass"], reviews: ["pass"], generation: { paidRoleLanes: { planner: "paidPlan", reviewer: "paidReview" } }, escalationMode: "auto",
    limits: { maxRunCostUsd: 1 },
    check: (res) => /unknown/.test(res.run.stages[1].startFallback ?? ""),
    expect: { state: "done", paid: 1, rows: [d("s1", "priced", "paid-plan", "pass"), d("s2", "free", "plan", "pass")] } },
  { name: "14b USD caps apply to the priced band only: subscription (included) sessions are not capped, but still count as paid sessions",
    stages: [stage("s1", "planner", "premium_required"), stage("s2", "reviewer", "premium_required", { depends_on: ["s1"] })],
    script: ["pass"], reviews: ["pass"], generation: { paidRoleLanes: { planner: "incPlan", reviewer: "incReview" } }, escalationMode: "auto",
    limits: { maxRunCostUsd: 1 },
    expect: { state: "done", paid: 2, rows: [d("s1", "included", "inc-plan", "pass"), d("s2", "included", "inc-review", "pass")] } },
  { name: "14c subscription sessions count against maxPaidDispatches (limit 1 -> the second Start falls back to free)",
    stages: [stage("s1", "planner", "premium_required"), stage("s2", "reviewer", "premium_required", { depends_on: ["s1"] })],
    script: ["pass"], reviews: ["pass"], generation: { paidRoleLanes: { planner: "incPlan", reviewer: "incReview" } }, escalationMode: "auto",
    limits: { maxPaidDispatches: 1 },
    check: (res) => /dispatch limit reached/.test(res.run.stages[1].startFallback ?? ""),
    expect: { state: "done", paid: 1, rows: [d("s1", "included", "inc-plan", "pass"), d("s2", "free", "plan", "pass")] } },

  // ---- escalation.onPaidUnavailable: an unavailable subscription (included) may move to the balance (priced); free never does
  ...(() => {
    const ROUTES = { roleRoutes: { planner: { included: { lane: "incPlan" }, priced: { lane: "paidPlan" } } }, roleBands: { planner: ["included", "priced"] } };
    const nb = (mode, extra = {}) => ({ stages: planner(), script: ["429", "pass"], generation: ROUTES, escalationMode: mode, onPaidUnavailable: "next_band", ...extra });
    const REASON = /subscription unavailable → balance/;
    return [
      { name: "17a included 429 + next_band, mode auto -> priced dispatched",
        ...nb("auto"), check: (res) => REASON.test(res.run.diagnostics.join("\n")),
        expect: { state: "done", paid: 2, rows: [d("s1", "included", "inc-plan", "429"), d("s1", "priced", "paid-plan", "pass")] } },
      { name: "17b included 429 + next_band, mode ask -> after the start consent, a consent request for priced with the reason",
        ...nb("ask"),
        after: async (res) => {
          const first = res.run.stages[0].escalation;
          await res.mgr.approveEscalation(res.run.runId, { stageId: "s1", nonce: first.nonce });
          return res.run.state;
        },
        check: (res) => res.run.stages[0].escalation?.toBand === "priced" && res.run.stages[0].escalation?.fromBand === "included" && REASON.test(res.run.stages[0].escalation.reason),
        expect: { state: "awaiting_escalation", paid: 1, rows: [d("s1", "included", "inc-plan", "429")] } },
      { name: "17c included 429 + next_band, mode never -> Start paid falls back to free, never reaches a paid band",
        ...nb("never"), check: (res) => /escalation\.mode never/.test(res.run.stages[0].startFallback ?? ""),
        expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
      { name: "17d included 429 + next_band, per-run paid limit spent -> blocked, priced not dispatched",
        ...nb("auto", { limits: { maxPaidDispatches: 1 } }), expect: { state: "blocked", paid: 1, rows: [d("s1", "included", "inc-plan", "429")] } },
      { name: "17e included 429 + wait (default) -> unchanged: blocked, no priced dispatch",
        ...nb("auto", { onPaidUnavailable: "wait" }), expect: { state: "blocked", paid: 1, rows: [d("s1", "included", "inc-plan", "429")] } },
      { name: "17f included 429 + next_band but no priced route -> unchanged (blocked)",
        ...nb("auto", { generation: { roleRoutes: { planner: { included: { lane: "incPlan" } } }, roleBands: { planner: ["included", "priced"] } } }),
        expect: { state: "blocked", paid: 1, rows: [d("s1", "included", "inc-plan", "429")] } },
      { name: "17g free 429 + next_band -> never a paid band",
        stages: planner(), script: ["429"], generation: { roleRoutes: { planner: { included: { lane: "incPlan" }, priced: { lane: "paidPlan" } } } }, escalationMode: "auto", onPaidUnavailable: "next_band",
        expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
    ];
  })(),

  // ---- escalation.onFreeUnavailable = subscription: unavailable free lanes may move to included (never to priced)
  ...(() => {
    const ROUTES = { roleRoutes: { planner: { included: { lane: "incPlan" }, priced: { lane: "paidPlan" } } } };
    const fs = (mode, extra = {}) => ({ stages: planner(), script: ["429", "pass"], generation: ROUTES, escalationMode: mode, onFreeUnavailable: "subscription", ...extra });
    const REASON = /free lanes unavailable → subscription/;
    return [
      { name: "18a free 429 + subscription, mode auto -> included dispatched with the role's route",
        ...fs("auto"), check: (res) => REASON.test(res.run.diagnostics.join("\n")),
        expect: { state: "done", paid: 1, rows: [d("s1", "free", "plan", "429"), d("s1", "included", "inc-plan", "pass")] } },
      { name: "18b free 429 + subscription, mode ask -> consent request free -> included with the reason",
        ...fs("ask"),
        check: (res) => res.run.stages[0].escalation?.fromBand === "free" && res.run.stages[0].escalation?.toBand === "included" && REASON.test(res.run.stages[0].escalation.reason),
        expect: { state: "awaiting_escalation", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
      { name: "18c free 429 + subscription, mode never -> blocked, nothing paid",
        ...fs("never"), expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
      { name: "18d free 429 + subscription, paid dispatch cap 0 -> blocked, included not dispatched",
        ...fs("auto", { limits: { maxPaidDispatches: 0 } }), expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
      { name: "18e free 429 + subscription but no included route (priced only) -> unchanged: blocked, never priced",
        ...fs("auto", { generation: { roleRoutes: { planner: { priced: { lane: "paidPlan" } } } } }), expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
      { name: "18f free 429 with another free alternate -> the alternate is used, no subscription",
        ...fs("auto", { generation: { ...ROUTES, roleAlternates: { planner: ["review"] } } }), expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "429"), d("s1", "free", "review", "pass")] } },
      { name: "18g free 429 with a short Retry-After -> waits on the same lane, no subscription",
        ...fs("auto", { script: ["429r0", "pass"] }), expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "429r0"), d("s1", "free", "plan", "pass")] } },
      { name: "18h free 429 with a long Retry-After -> moves to included",
        ...fs("auto", { script: ["429r600", "pass"] }), expect: { state: "done", paid: 1, rows: [d("s1", "free", "plan", "429r600"), d("s1", "included", "inc-plan", "pass")] } },
      { name: "18i quality failures in free are unchanged by the option (two invalid -> included, quality reason)",
        ...fs("auto", { script: ["invalid", "invalid", "invalid", "invalid"] }), check: (res) => !REASON.test(res.run.diagnostics.join("\n")),
        expect: { state: "done", paid: 1, rows: [d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "free", "plan", "invalid"), d("s1", "included", "inc-plan", "pass")] } },
      { name: "18j auth failure (401) in free is unchanged: blocked, nothing paid",
        ...fs("auto", { script: ["401"] }), expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "401")] } },
      { name: "18k free 429 -> included 429 stays blocked (onPaidUnavailable wait), never priced",
        ...fs("auto", { script: ["429", "429", "pass"] }), expect: { state: "blocked", paid: 1, rows: [d("s1", "free", "plan", "429"), d("s1", "included", "inc-plan", "429")] } },
      { name: "18l default (absent) onFreeUnavailable = wait: free 429 blocks, nothing paid",
        ...fs("auto", { onFreeUnavailable: undefined }), expect: { state: "blocked", paid: 0, rows: [d("s1", "free", "plan", "429")] } },
    ];
  })(),

  // ---- P8-5: no model review for a trivial change. Fixture: direct, risk 2, light writer, 1 file / 7 lines, node --test exit 0.
  ...(() => {
    const TRIVIAL = { stages: [stage("s1", "planner"), ...writer("free").map((s) => ({ ...s, id: "s2", depends_on: ["s1"], difficulty: "light" }))], write: true, strategy: "direct", analysis: { complexity: 1, scope: 1, risk: 2 },
      planVerification: { commands: [{ command: "node --test", purpose: "unit tests" }], testsToAdd: ["src/a.test.js"] }, diff: { file: "src/a.js", additions: 5, deletions: 2 } };
    const FAST = [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass")];
    const KEPT = [...FAST, d("fl-reviewer-1", "free", "review", "pass")];
    return [
      { name: "15a trivial change: reviewer skipped, reported",
        ...TRIVIAL, script: ["pass", "pass"],
        expect: { state: "done", paid: 0, rows: FAST, output: /review skipped: trivial change \(direct strategy, risk 2, light stage, 1 file <= 2, 7 changed lines <= 30, 1 plan test command passed with exit 0\)/ } },
      { name: "15b no plan verification (implementer named none): reviewer kept",
        ...TRIVIAL, planVerification: undefined, script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
      { name: "15c diff over the line limit: reviewer kept",
        ...TRIVIAL, diff: { file: "src/a.js", additions: 30, deletions: 1 }, script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
      { name: "15d line counts unknown in the diff: reviewer kept",
        ...TRIVIAL, diff: { file: "src/a.js" }, script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
      { name: "15e risk 3: reviewer kept",
        ...TRIVIAL, analysis: { complexity: 1, scope: 1, risk: 3 }, script: ["pass", "pass"],
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "15f strategy plan_execute: reviewer kept",
        ...TRIVIAL, strategy: "plan_execute", script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
      { name: "15g stage difficulty normal: reviewer kept",
        ...TRIVIAL, stages: [stage("s1", "planner"), ...writer("free").map((s) => ({ ...s, id: "s2", depends_on: ["s1"], difficulty: "normal" }))], script: ["pass", "pass"],
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "15h writer needed a retry (invalid first answer): reviewer kept",
        ...TRIVIAL, script: ["pass", "invalid", "invalid", "pass"], expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "invalid"), d("s2", "free", "code", "invalid"), d("s2(revision)", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "15i writer reported unverified points: reviewer kept",
        ...TRIVIAL, script: ["pass", "passUnverified"],
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "passUnverified"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "15j generation.trivialReview.skip=false: reviewer kept",
        ...TRIVIAL, generation: { trivialReview: { skip: false } }, script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
      { name: "15l test command piped through tail: not evidence, the tester gate fails the run",
        ...TRIVIAL, nativeCommand: "node --test 2>&1 | tail -20", script: ["pass", "pass"], expect: { state: "failed", paid: 0, rows: FAST } },
      { name: "15m test command followed by || true: not evidence, the tester gate fails the run",
        ...TRIVIAL, nativeCommand: "node --test || true", script: ["pass", "pass"], expect: { state: "failed", paid: 0, rows: FAST } },
      { name: "15n test command with extra arguments: not evidence, the tester gate fails the run",
        ...TRIVIAL, nativeCommand: "node --test -- -t one", script: ["pass", "pass"], expect: { state: "failed", paid: 0, rows: FAST } },
      { name: "15o test command with only a 2>&1 redirection: reviewer skipped",
        ...TRIVIAL, nativeCommand: "node --test 2>&1", script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: FAST } },
      { name: "15k maxChangedLines lowered to 6 (diff has 7): reviewer kept",
        ...TRIVIAL, generation: { trivialReview: { maxChangedLines: 6 } }, script: ["pass", "pass"], expect: { state: "done", paid: 0, rows: KEPT } },
    ];
  })(),

  // ---- verification by plan: the planner's commands drive the tester; verification.none skips it (recorded) and keeps the reviewer.
  ...(() => {
    const PLANNED = { stages: [stage("s1", "planner"), stage("s2", "implementer", "free", { depends_on: ["s1"] })], write: true, strategy: "plan_execute", script: ["pass", "pass"] };
    const CMD = { commands: [{ command: "node --test", purpose: "unit tests" }], testsToAdd: ["src/a.test.js"] };
    const NONE = { none: { reason: "docs-only change" } };
    const skipped = (res) => res.run.stages.filter((x) => x.role === "tester").every((x) => x.status === "passed" && /^tests skipped: .*docs-only change/.test(x.verificationSkipped ?? ""));
    return [
      { name: "V1a plan commands: the tester runs them with native exit-0 evidence, reviewer stays",
        ...PLANNED, planVerification: CMD,
        check: (res) => !res.run.stages.some((x) => x.verificationSkipped),
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "V1b plan command without native evidence: the tester gate fails the run",
        ...PLANNED, planVerification: CMD, nativeCommand: "node --check src/a.js",
        expect: { state: "failed", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass")] } },
      { name: "V1c verification.none: tester skipped with the recorded reason (report line), run does not fail, reviewer mandatory",
        ...PLANNED, planVerification: NONE, check: skipped,
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-reviewer-1", "free", "review", "pass")], output: /tests skipped: the planner's verification says none - docs-only change/ } },
      { name: "V1d implementer-named verification.none (no planner): tester skipped, reviewer kept even for a trivial change",
        stages: writer("free").map((x) => ({ ...x, difficulty: "light" })), write: true, strategy: "direct", analysis: { complexity: 1, scope: 1, risk: 2 },
        implVerification: NONE, diff: { file: "src/a.js", additions: 5, deletions: 2 }, script: ["pass"], check: skipped,
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
      { name: "V1e plan commands + trivial change: skip keys on the plan command, not on testCommands",
        stages: [stage("s1", "planner"), ...writer("free").map((x) => ({ ...x, id: "s2", depends_on: ["s1"], difficulty: "light" }))], write: true, strategy: "direct", analysis: { complexity: 1, scope: 1, risk: 2 },
        planVerification: CMD, testCommands: ["something else"], diff: { file: "src/a.js", additions: 5, deletions: 2 }, script: ["pass", "pass"],
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "plan", "pass"), d("s2", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass")], output: /review skipped: trivial change/ } },
      { name: "V1f the implementer's own commands never skip the review of a trivial change (planner only)",
        stages: writer("free").map((x) => ({ ...x, difficulty: "light" })), write: true, strategy: "direct", analysis: { complexity: 1, scope: 1, risk: 2 },
        implVerification: CMD, diff: { file: "src/a.js", additions: 5, deletions: 2 }, script: ["pass"],
        expect: { state: "done", paid: 0, rows: [d("s1", "free", "code", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")] } },
    ];
  })(),

  // ---- Reasoning effort is the route's own variant (route.variant); a gateway lane's variant needs the catalog to list it.
  // The legacy laneVariants / variantByDifficulty keys migrate into route.variant when the config loads.
  ...(() => {
    const ROUTED = (variant) => ({ stages: writer("free").map((s) => ({ ...s, difficulty: "heavy" })), write: true, strategy: "implement_validate",
      generation: { roleRoutes: { implementer: { free: [{ lane: "strong-free", ...(variant ? { variant } : {}) }] } } }, script: ["pass"], testCommands: undefined });
    const variantsOf = (res) => res.calls.create.filter((c) => /fl \S+ s1$/.test(c.title)).map((c) => c.model.variant ?? null);
    const promptVariants = (res) => res.calls.prompt.filter((c) => /stage: s1 /.test(c.parts[0].text)).map((c) => c.variant ?? null);
    const rows = () => [d("s1", "free", "strong-free", "pass"), d("fl-tester-1", "free", "review", "pass"), d("fl-reviewer-1", "free", "review", "pass")];
    return [
      { name: "16a the route's variant reaches session + prompt when the model lists it",
        ...ROUTED("high"), modelVariants: { "strong-free": ["low", "high"] },
        check: (res) => JSON.stringify([variantsOf(res), promptVariants(res), res.run.stages[0].variant]) === JSON.stringify([["high"], ["high"], "high"]),
        expect: { state: "done", paid: 0, rows: rows() } },
      { name: "16b variant missing for the model: ignored, default kept",
        ...ROUTED("high"), modelVariants: { "strong-free": ["low"] },
        check: (res) => JSON.stringify([variantsOf(res), promptVariants(res), res.run.stages[0].variant]) === JSON.stringify([[null], [null], null]),
        expect: { state: "done", paid: 0, rows: rows() } },
      { name: "16c no catalog variants known for the lane: ignored",
        ...ROUTED("high"),
        check: (res) => JSON.stringify(variantsOf(res)) === JSON.stringify([null]),
        expect: { state: "done", paid: 0, rows: rows() } },
      { name: "16d legacy laneVariants wins over variantByDifficulty.normal when migrated into route.variant",
        ...ROUTED(null), generation: { roleLanes: { implementer: "strong-free" }, laneVariants: { "strong-free": "max" }, variantByDifficulty: { normal: "medium" } },
        modelVariants: { "strong-free": ["max", "medium"] },
        check: (res) => JSON.stringify([variantsOf(res), promptVariants(res), res.run.stages[0].variant]) === JSON.stringify([["max"], ["max"], "max"]),
        expect: { state: "done", paid: 0, rows: rows() } },
      { name: "16e route without a variant: nothing applied",
        ...ROUTED(null), modelVariants: { "strong-free": ["low", "high"] },
        check: (res) => JSON.stringify(variantsOf(res)) === JSON.stringify([null]),
        expect: { state: "done", paid: 0, rows: rows() } },
      { name: "16f legacy variantByDifficulty.normal migrates onto the lane route",
        ...ROUTED(null), generation: { roleLanes: { implementer: "strong-free" }, variantByDifficulty: { normal: "medium", heavy: "high" } },
        modelVariants: { "strong-free": ["medium", "high"] },
        check: (res) => JSON.stringify(variantsOf(res)) === JSON.stringify(["medium"]),
        expect: { state: "done", paid: 0, rows: rows() } },
    ];
  })(),
];

for (const row of ROWS) {
  let res;
  try { res = await runRow(row); } catch (e) { ok(false, row.name, `threw: ${e?.stack ?? e}`); continue; }
  // row.after(res): drives the run further (e.g. approves a consent request) and returns the final run state.
  const finalState = row.after ? await row.after(res) : res.out.metadata.state;
  const got = { state: finalState, paid: res.run.paidDispatches ?? 0, rows: fmt(res.log) };
  if (DUMP) { console.log(row.name, JSON.stringify(got)); continue; }
  const want = row.expect;
  const rowsOk = JSON.stringify(got.rows) === JSON.stringify(want.rows);
  const outputOk = !want.output || want.output.test(res.out.output);
  const checkOk = !row.check || row.check(res);
  ok(rowsOk && got.state === want.state && got.paid === want.paid && outputOk && checkOk, row.name,
    `want ${JSON.stringify(want)}${want.output ? ` output~${want.output}` : ""}\n  got  ${JSON.stringify(got)}${outputOk ? "" : `\n  output: ${res.out.output}`}${checkOk ? "" : "\n  row.check failed"}`);
}

if (failed) { console.error(`${failed} scenario test(s) failed`); process.exit(1); }
console.log("all scenario tests passed");
