// fl-orchestrate tests: a stage timeout is a technical failure. The stage moves to the next route of the SAME band (a
// different model family when the families are known), after the timed-out child was aborted; it never moves to a paid
// band, never leaves two children of one stage running, and the run record names the timeout and the route switched to.
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { mock } from "node:test";
import { assessmentDocument } from "./assessment-fixture.js";
import { RunManager } from "../runner.js";
import { legacyConfig } from "./legacy-policy.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-stage-timeout-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));

const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 65536, outputTokens: 8192, ...extra });
const SNAPSHOT = {
  schemaVersion: 1,
  gatewayOrigin: "free-llm-gateway",
  generatedAt: new Date().toISOString(),
  lanes: {
    plan: lane({ families: ["alpha"] }),
    sameFam: lane({ families: ["alpha"] }),
    otherFam: lane({ families: ["beta"] }),
    review: lane({ families: ["alpha"] }),
    paidPlan: { priceClass: "premium", toolCall: true, contextTokens: 65536, outputTokens: 8192, families: ["gamma"] },
  },
};
const CONFIG = {
  schemaVersion: 1,
  enabled: true,
  policy: "free_first",
  writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: {
    planCritic: { enabled: false },
    providerId: "free-llm",
    lanes: { plan: "plan", sameFam: "same-fam", otherFam: "other-fam", review: "review", paidPlan: "paid-plan" },
    paidRoleLanes: { planner: "paidPlan" },
    capabilityMaxAgeSec: 86400,
    escalation: { mode: "auto" },
  },
  limits: { stageTimeoutMs: 40, parallelReadStages: 1 },
};
const planResult = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [] });
const reviewResult = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "reviewed", evidence: [{ kind: "file", ref: "src/a.js", observation: "read and checked" }], findings: [], unverified: [] });
const textReply = (text) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text }] });
const hang = () => new Promise(() => {});
const CTX = { sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" };
const messages = {
  msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
  msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: "[FL-ORCHESTRATE v1\nop=run\nargs=fix the parser\n]" }] },
};
const doc = (stages) => assessmentDocument(stages, "plan_execute");
const PLANNER = [{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }];
const REVIEWER = [
  { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
  { id: "s2", purpose: "review", role: "reviewer", depends_on: ["s1"], recommended_lane: "review", model_tier: "free" },
];

let seq = 0;
// `behaviour(modelId, stageId, n)` -> "hang" | "ok" for the n-th prompt on that model. `events` is the ordered log of
// session creations and abort completions (the abort is slow on purpose: the next start must wait for it).
function harness({ stages, alternates, behaviour, abortDelayMs = 25, abortResult = true }) {
  const events = [];
  const models = new Map(); // sessionID -> model id
  const seen = new Map();
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => {
        const id = `ses_to_${++seq}`;
        models.set(id, args.model?.id);
        events.push({ type: "create", id, model: args.model?.id });
        return { id };
      },
      prompt: async (args) => {
        const stage = args.parts[0].text.match(/stage: ([^ ]+)/)?.[1];
        const model = models.get(args.sessionID);
        const key = `${model}/${stage}`;
        const n = (seen.get(key) ?? 0) + 1;
        seen.set(key, n);
        if (behaviour(model, stage, n) === "hang") return hang();
        return textReply(stage === "s2" ? reviewResult(stage) : planResult(stage));
      },
      messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [] }],
      diff: async () => [],
      abort: async (args) => {
        await new Promise((r) => setTimeout(r, abortDelayMs));
        events.push({ type: "abort", id: args.sessionID, model: models.get(args.sessionID) });
        return abortResult;
      },
    },
    _events: events,
  };
  const d = doc(stages);
  const config = legacyConfig({ ...CONFIG, generation: { ...CONFIG.generation, roleAlternates: alternates } }, d.recommendation?.stages);
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: messages[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config,
    assessment: { assess: async () => ({ ok: true, doc: d, diagnostics: {} }) },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  return { mgr, v2, events };
}
const lastRun = (mgr) => [...mgr.runs.values()].at(-1);
const creates = (events) => events.filter((e) => e.type === "create").map((e) => e.model);

// 1) timeout on route A, success on route B of the same band; B is another model family (preferred over the next route
//    "same-fam", which shares A's family); the timeout and the switch are in the run record.
{
  const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["sameFam", "otherFam"] },
    behaviour: (model, stage, n) => (model === "plan" ? "hang" : "ok") });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const s1 = run.stages[0];
  ok(out.metadata.state === "done" && s1.status === "passed", "timeout 1: the stage passes on the alternate route");
  ok(JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]), `timeout 1: the other model family was chosen over the same-family route (got ${JSON.stringify(creates(events))})`);
  ok(run.paidDispatches === 0 && !creates(events).includes("paid-plan"), "timeout 1: no paid route used");
  ok(s1.errors.some((e) => /timed out on route "plan"/.test(e)) && s1.errors.some((e) => /technical fallback to "otherFam"/.test(e)), "timeout 1: the stage record shows the timeout and the route switched to");
  ok(run.diagnostics.some((d) => /timeout on "plan".*switched to "otherFam"/.test(d)), "timeout 1: the run diagnostics show the switch");
  ok(!(s1.qualityFailures?.free > 0), "timeout 1: a timeout is not a quality failure");
}

// 1b) families unknown for the alternates -> just the next route
{
  const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["sameFam", "otherFam"] }, behaviour: (model) => (model === "plan" ? "hang" : "ok") });
  mgr.snapshot = { ...SNAPSHOT, lanes: Object.fromEntries(Object.entries(SNAPSHOT.lanes).map(([k, v]) => [k, { ...v, families: undefined }])) };
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(creates(events)) === JSON.stringify(["plan", "same-fam"]), `timeout 1b: no family info -> the next route (got ${JSON.stringify(creates(events))})`);
}

// 2) every route times out -> the stage fails with a timeout reason, bounded, no paid route
{
  const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["sameFam", "otherFam"] }, behaviour: () => "hang" });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const s1 = run.stages[0];
  ok(out.metadata.state === "failed" && s1.status === "failed", `timeout 2: the stage fails when every route times out (state ${out.metadata.state})`);
  ok(creates(events).length === 2 && run.paidDispatches === 0 && !creates(events).includes("paid-plan"), `timeout 2: bounded by maxStageAttempts, no paid route (got ${JSON.stringify(creates(events))})`);
  ok(s1.errors.filter((e) => /timed out on route/.test(e)).length === 2 && run.diagnostics.some((d) => /STAGE_TIMEOUT|stage prompt timed out/i.test(d)), "timeout 2: the failure reason is the timeout");
  ok(!(s1.qualityFailures?.free > 0) && s1.band !== "included" && s1.band !== "priced", "timeout 2: no quality failure counted, no band change");
}

// 3) the timed-out child is aborted (and the abort acknowledged) before the next start
{
  const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["otherFam"] }, behaviour: (model) => (model === "plan" ? "hang" : "ok"), abortDelayMs: 60 });
  const out = await mgr.start(CTX, { op: "start" });
  const types = events.map((e) => e.type);
  ok(out.metadata.state === "done" && JSON.stringify(types) === JSON.stringify(["create", "abort", "create"]), `timeout 3: abort completes before the next session is created (got ${JSON.stringify(types)})`);
  ok(events[1].model === "plan", "timeout 3: the aborted session is the timed-out one");
}

// 3b) an abort that is not acknowledged -> no alternate is started (never two children)
{
  const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["otherFam"] }, behaviour: () => "hang", abortResult: false });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "failed" && creates(events).length === 1, `timeout 3b: an unconfirmed abort blocks the alternate (creates ${creates(events).length})`);
}

// 4) a reviewer (read-only) follows the same rule
{
  const { mgr, events } = harness({ stages: REVIEWER, alternates: { planner: ["sameFam"], reviewer: ["otherFam"] },
    behaviour: (model, stage) => (stage === "s2" && model === "review" ? "hang" : "ok") });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const rev = run.stages.find((s) => s.id === "s2");
  ok(out.metadata.state === "done" && rev.status === "passed" && creates(events).at(-1) === "other-fam" && run.paidDispatches === 0,
    `timeout 4: a timed-out reviewer moves to the alternate route of its band (got ${JSON.stringify(creates(events))}, state ${out.metadata.state})`);
  ok(rev.errors.some((e) => /timed out on route "review"/.test(e)), "timeout 4: the reviewer's record shows the timeout");
}

// Advance the whole attempt clock (including abort settlement) without real waits.
{
  const startTime = Date.now();
  mock.timers.enable({ apis: ["setTimeout", "Date"], now: startTime });
  try {
    const { mgr, events } = harness({ stages: PLANNER, alternates: { planner: ["sameFam", "otherFam"] },
      behaviour: () => "hang", abortDelayMs: 25 });
    let toolActivity;
    mgr.v2.session.watchStatus = (_id, _status, { onTool }) => { toolActivity = onTool; };
    const turn = () => new Promise((resolve) => setImmediate(resolve));
    const run = mgr.start(CTX, { op: "start" });
    await turn();
    ok(creates(events).length === 1, "fake timeout: first attempt started");
    mock.timers.tick(30);
    toolActivity?.("progressed");
    mock.timers.tick(10);
    await turn();
    ok(creates(events).length === 1, "fake timeout: fallback waits for the first abort");
    mock.timers.tick(25);
    await turn();
    ok(JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]), "fake timeout: a single confirmed same-band fallback");
    mock.timers.tick(40);
    await turn();
    mock.timers.tick(25);
    const out = await run;
    const record = lastRun(mgr);
    ok(out.metadata.state === "failed" && creates(events).length === 2 && record.paidDispatches === 0,
      "fake timeout: stalled fallback does not start a third or paid attempt");
    ok(record.diagnostics.some((d) => /deadline.*native tool progressed 10 ms/.test(d)) &&
      record.diagnostics.some((d) => /deadline.*no native tool activity/.test(d)),
    "fake timeout: progress is visible without extending the hard deadline");
  } finally {
    mock.timers.reset();
  }
}

if (failed) {
  console.error(`\n${failed} stage-timeout test(s) FAILED`);
  process.exit(1);
}
console.log("\nall stage-timeout tests passed");
