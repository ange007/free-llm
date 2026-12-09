// P6-1 (served-model independence), P6-2 (persisted test logs), P6-3 (cost accounting and USD caps).
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { legacyConfig, legacyStages } from "./legacy-policy.js";
import { RunStore } from "../run-store.js";
import { canonicalDirectory, workspaceFingerprint } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";
import { validateConfig, mergeLimits, LIMITS_DEFAULT } from "../contracts.js";
import { DEFAULT_OPTIONS } from "../default-config.js";

const root = mkdtempSync(join(tmpdir(), "fl-p6-"));
const managers = [];
let child = 0;
let stateN = 0;
const freshState = () => join(root, `state${++stateN}`);
const mkTree = (name) => { const t = join(root, name); mkdirSync(t); execFileSync("git", ["init", t], { stdio: "ignore" }); writeFileSync(join(t, "README.md"), "fixture"); return t; };
const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096, ...extra });
const baseConfig = (extra = {}) => ({ ...DEFAULT_OPTIONS, policy: "balanced",
  generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review", paid: "paid" }, paidRoleLanes: { planner: "paid" }, escalation: { mode: "auto" } },
  ...extra });
const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
  lanes: { plan: lane(), code: lane(), review: lane(), paid: lane({ priceClass: "premium", band: "priced" }) } };

function make({ state = freshState(), tree, cfg = baseConfig(), stages, cost = () => undefined, info = () => ({}), createImpl = null, promptImpl = null }) {
  const created = [];
  const prompts = [];
  const store = new RunStore({ root: state, workspace: canonicalDirectory(tree), directory: tree });
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async (input) => { created.push(input); if (createImpl) await createImpl(input); return { id: `p6-child-${++child}` }; },
    prompt: async (input) => {
      prompts.push(input);
      if (promptImpl) await promptImpl(input);
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["project"], steps: ["inspect"], acceptance: ["verified"] };
      return { info: { parentID: "child-user", ...info(input.sessionID) }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID, ...(cost(sessionID) === undefined ? {} : { cost: cost(sessionID) }) }, parts: [] }],
    diff: async () => [], abort: async () => true, confirmStopped: async () => true,
  } };
  const manager = new RunManager({ store, directory: tree, worktree: tree, config: legacyConfig(cfg, stages ?? []), capabilitySnapshot: snapshot,
    client: { session: { message: async ({ path }) => path.messageID === "assistant" ? { info: { parentID: "user" } } : { parts: [{ type: "text", text: "[FL-ORCHESTRATE v1\nop=run\nargs=inspect project\n]" }] } } },
    v2client: v2, assessment: { assess: async () => ({ ok: true, doc: assessmentDocument(legacyStages(cfg, stages ?? [])) }) } });
  managers.push(manager);
  return { manager, store, created, prompts };
}
const chain = (n) => Array.from({ length: n }, (_, i) => ({ id: `s${i + 1}`, role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "premium_required", depends_on: i ? [`s${i}`] : [] }));
const ctx = (suffix) => ({ sessionID: `p6-${suffix}`, messageID: "assistant", agent: "fl-coordinator" });
const runOf = (m) => [...m.manager.runs.values()].at(-1);

try {
  // ---- contracts: limits validation and defaults
  assert.equal(LIMITS_DEFAULT.maxRunCostUsd, 0); assert.equal(LIMITS_DEFAULT.maxDailyCostUsd, 0);
  assert.equal(mergeLimits({}).maxRunCostUsd, 0, "caps are off by default");
  const lim = (limits) => validateConfig({ ...DEFAULT_OPTIONS, limits }).ok;
  assert.ok(lim({ maxRunCostUsd: 1.5, maxDailyCostUsd: 20 }) && lim({ maxRunCostUsd: 0 }));
  assert.ok(!lim({ maxRunCostUsd: -1 }) && !lim({ maxDailyCostUsd: "5" }) && !lim({ maxDailyCostUsd: 1e9 }) && !lim({ maxRunCostUsd: NaN }), "cost caps: number 0..100000");

  // ---- P6-3: run cap
  {
    const m = make({ tree: mkTree("cap-run"), cfg: baseConfig({ limits: { parallelReadStages: 1, maxRunCostUsd: 0.5 } }), stages: chain(3), cost: () => 0.3 });
    const out = await m.manager.start(ctx("run"), { op: "start" });
    const run = runOf(m);
    assert.equal(m.created.filter((c) => c.model.id === "paid").length, 2, "two paid sessions create; the third is not created as paid: " + out.output);
    assert.equal(run.stages[2].band, "free", "the third stage (paid Start) falls back to the free route");
    assert.match(run.stages[2].startFallback, /cost limit reached/);
    assert.equal(run.costUsd, 0.9); assert.equal(run.costUnknown, false);
    assert.equal(run.stages[0].costUsd, 0.3);
    assert.match(out.output, /cost: \$0\.9000/);
    assert.ok(Math.abs(m.store.dailyCostToday(Date.now()).costUsd - 0.9) < 1e-9, "the day's cost is in the shared counter");
    assert.equal(m.store.paidDispatchesToday(Date.now()), 2, "the paid-session count in the same file is intact (the free fallback is not counted)");
  }
  // unknown cost with a cap: fail closed
  {
    const m = make({ tree: mkTree("cap-unknown"), cfg: baseConfig({ limits: { parallelReadStages: 1, maxRunCostUsd: 100 } }), stages: chain(2) });
    const out = await m.manager.start(ctx("unk"), { op: "start" });
    const run = runOf(m);
    assert.equal(m.created.filter((c) => c.model.id === "paid").length, 1, "unknown cost + cap: the next paid session is not created");
    assert.equal(run.costUnknown, true); assert.equal(run.stages[0].costUnknown, true); assert.equal(run.paidCostUnknown, 1);
    assert.match(run.stages[1].startFallback, /unknown/);
    assert.match(out.output, /some sessions unknown/);
  }
  // no cap: unchanged
  {
    const m = make({ tree: mkTree("nocap"), cfg: baseConfig({ limits: { parallelReadStages: 1 } }), stages: chain(3) });
    const out = await m.manager.start(ctx("nocap"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    assert.equal(m.created.length, 3, "no cap: behaviour unchanged even with unknown cost");
    assert.equal(runOf(m).costUnknown, true);
  }
  // cost of free sessions does not trip the caps (free dispatches are not limited)
  {
    const m = make({ tree: mkTree("free"), cfg: baseConfig({ limits: { parallelReadStages: 1, maxRunCostUsd: 0.1 } }),
      stages: [{ id: "s1", role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "free", depends_on: [] }, { id: "s2", role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "free", depends_on: ["s1"] }], cost: () => 5 });
    assert.equal((await m.manager.start(ctx("free"), { op: "start" })).metadata.state, "done");
    assert.equal(m.created.length, 2);
  }
  // daily cost is shared across workspaces
  {
    const cfg = baseConfig({ limits: { parallelReadStages: 1, maxDailyCostUsd: 0.5 } });
    const shared = freshState();
    const a = make({ state: shared, tree: mkTree("day-a"), cfg, stages: chain(1), cost: () => 0.6 });
    assert.equal((await a.manager.start(ctx("day-a"), { op: "start" })).metadata.state, "done");
    const b = make({ state: shared, tree: mkTree("day-b"), cfg, stages: chain(1), cost: () => 0.1 });
    await b.manager.start(ctx("day-b"), { op: "start" });
    assert.equal(b.created.filter((c) => c.model.id === "paid").length, 0, "another workspace sees the day's cost and dispatches nothing paid");
    assert.match(runOf(b).stages[0].startFallback, /cost limit reached.*per UTC day/);
  }
  // Start=paid role whose paid Start is impossible falls back to ANY admissible free lane (no free route listed, the
  // stage's recommended lane is not registered): never, exhausted limits; and a possible paid Start still starts paid.
  {
    const paidStart = (escalation, limits) => baseConfig({ limits: { parallelReadStages: 1, ...limits },
      generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review", paid: "paid" }, paidRoleLanes: { planner: "paid" }, escalation, roleBands: { planner: ["included", "priced"] } } });
    const one = [{ id: "s1", role: "planner", purpose: "inspect", recommended_lane: "missing-lane", model_tier: "free", depends_on: [] }];
    for (const [name, cfg, expect] of [
      ["never", paidStart({ mode: "never" }, {}), /never/],
      ["limits", paidStart({ mode: "auto" }, { maxPaidDispatches: 0 }), /limit is 0/],
    ]) {
      const m = make({ tree: mkTree("pf-" + name), cfg, stages: one });
      const out = await m.manager.start(ctx("pf-" + name), { op: "start" });
      const run = runOf(m);
      assert.equal(run.stages[0].status, "passed", `${name}: the free fallback runs, not skipped: ${out.output}`);
      assert.equal(run.stages[0].band, "free"); assert.match(run.stages[0].startFallback, expect);
      assert.equal(m.created.filter((c) => c.model.id === "paid").length, 0, `${name}: nothing paid`);
    }
    const m = make({ tree: mkTree("pf-paid"), cfg: paidStart({ mode: "auto" }, {}), stages: one });
    await m.manager.start(ctx("pf-paid"), { op: "start" });
    assert.equal(runOf(m).stages[0].band, "priced", "paid possible: still starts paid");
    assert.equal(runOf(m).stages[0].startFallback, undefined);
  }
  // multi-message sessions are summed
  {
    const t = mkTree("multi");
    const m = make({ tree: t, stages: chain(1) });
    m.manager.v2.session.messages = async ({ sessionID }) => [0.1, 0.2, 0.05].map((cost) => ({ info: { role: "assistant", sessionID, cost }, parts: [] }));
    await m.manager.start(ctx("multi"), { op: "start" });
    assert.equal(runOf(m).costUsd, 0.35, "all assistant messages of the child are summed");
  }

  // ---- P6-1: served model recorded (1.x and 2.x shape), independence by served model
  {
    const m1 = make({ tree: mkTree("srv1"), stages: chain(1), cost: () => 0, info: () => ({ providerID: "gateway", modelID: "paid" }) });
    await m1.manager.start(ctx("srv1"), { op: "start" });
    assert.deepEqual(runOf(m1).stages[0].servedModel, { providerID: "gateway", modelID: "paid" });
    const m2 = make({ tree: mkTree("srv2"), stages: chain(1), cost: () => 0, info: () => ({ model: { providerID: "provX", id: "model-x" } }) });
    await m2.manager.start(ctx("srv2"), { op: "start" });
    assert.deepEqual(runOf(m2).stages[0].servedModel, { providerID: "provX", modelID: "model-x" }, "OpenCode 2.x model ref");
    const m3 = make({ tree: mkTree("srv3"), stages: chain(1), cost: () => 0 });
    await m3.manager.start(ctx("srv3"), { op: "start" });
    assert.equal(runOf(m3).stages[0].servedModel, null, "absent identity stays null");
  }
  {
    const m = make({ tree: mkTree("indep"), cfg: baseConfig({ generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", "direct-a": "provB/Big-Model:free" }, escalation: { independence: "heads" } } }) });
    const mgr = m.manager;
    mgr.directCapabilities = { "direct-a": lane() };
    const mkRun = (served, routeDirect = true, authorFamilies = ["alias-x"]) => ({ stages: [
      { id: "w", role: "implementer", status: "passed", routeFamilies: authorFamilies, routeDirect, servedModel: served, depends_on: [], errors: [] },
      { id: "r", role: "reviewer", status: "pending", depends_on: ["w"], errors: [] },
    ], diagnostics: [], analysis: { risk: 1 } });
    const check = (run) => mgr._checkIndependence(run, run.stages[1], "free", { lane: "direct-a", model: "provB/Big-Model:free" });
    let run = mkRun({ providerID: "provA", modelID: "provA/big-model" });
    check(run);
    assert.notEqual(run.stages[1].independence.outcome, "independent", "different providers, same normalized served model: heads sees the clash");
    run = mkRun({ providerID: "provA", modelID: "provA/other-model" });
    check(run);
    assert.equal(run.stages[1].independence.outcome, "independent", "different served model: independent");
    // a gateway-lane author: the served modelID is only the lane alias, so card families decide
    run = mkRun({ providerID: "gateway", modelID: "big-model" }, false, ["other-family"]);
    check(run);
    assert.equal(run.stages[1].independence.outcome, "independent", "gateway lane alias is not used as a served model");
    run = mkRun({ providerID: "gateway", modelID: "x" }, false, null);
    check(run);
    assert.equal(run.stages[1].independence.outcome, "unknown_families", "unknown stays unknown without a concrete served model");
    // strict: unknown = not independent
    const verdict = mgr._independenceVerdict({ mode: "strict", authors: [null], served: [null] }, ["f"], "f");
    assert.equal(verdict, "unknown");
    assert.equal(mgr._independenceVerdict({ mode: "strict", authors: [null], served: ["f"] }, null, "f"), "conflict");
  }

  // ---- P6-2: test logs survive save/load and reach the handoff after recover
  {
    const tree = mkTree("logs");
    const logState = freshState();
    const m = make({ state: logState, tree, stages: [] });
    m.manager._isConfiguredTest = () => true;
    const tail = "END-OF-OUTPUT";
    const tester = { id: "t1", role: "tester", agent: "fl-tester", status: "passed", errors: [], childID: "c1" };
    const gate = m.manager._gate({ stages: [tester], diagnostics: [], runId: "x" }, tester, "tester", { stageId: "t1", status: "pass", summary: "ok", evidence: [], tests: [{ command: "node --test", status: "passed", exitCode: 0 }] }, [], false,
      [{ tool: "bash", id: "part1", sessionID: "c1", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 0 }, output: "x".repeat(20000) + tail } }]);
    assert.equal(tester.testLogs.length, 1, JSON.stringify(gate));
    assert.ok(Buffer.byteLength(tester.testLogs[0].tail) <= 4096 && tester.testLogs[0].tail.endsWith(tail), "tail bounded to 4096 bytes");
    const saved = { runId: "p6-logs", workspace: canonicalDirectory(tree), parentSessionID: "logs-chat", rootMessageID: "logs-user", task: "inspect", mode: "read", state: "running", strategy: "plan_execute",
      stages: [tester, { id: "p1", role: "planner", agent: "fl-planner", lane: "plan", priceClass: "free", status: "pending", purpose: "inspect", depends_on: ["t1"], errors: [] }],
      order: ["t1", "p1"], premium: { checkpoints: [], used: 0 }, diagnostics: [], startedAt: Date.now() - 60000, updatedAt: Date.now() - 59000, paidDispatches: 0,
      executionConfig: m.manager._executionConfig(), checkpointFingerprint: workspaceFingerprint(tree), activeChildren: new Map() };
    m.store.save(m.manager._runKey(saved), saved);
    const restarted = make({ state: logState, tree, stages: [] });
    const rec = await restarted.manager.recover("p6-logs");
    assert.equal(rec.state, "done", JSON.stringify(rec));
    const prompt = restarted.prompts[0].parts[0].text;
    assert.ok(prompt.includes("tester check results") && prompt.includes("exit code: 0") && prompt.includes(tail), "handoff after recover carries the persisted tail and exit code");
  }
  // ---- review fixes: M2 (a paid session's cost is unknown unless it completed), M3 (reservation), M1 (cancel), M4 (re-pick opts)
  const waitFor = async (fn, what) => { for (let i = 0; i < 400; i++) { if (fn()) return; await new Promise((r) => setTimeout(r, 10)); } assert.fail(`timeout waiting for ${what}`); };
  const capCfg = () => baseConfig({ limits: { parallelReadStages: 1, maxRunCostUsd: 100 } });
  const savedPaid = (m, tree, id, stageExtra) => {
    const stage = { id: "p1", role: "planner", agent: "fl-planner", lane: "paid", priceClass: "premium", status: "pending", purpose: "inspect", depends_on: [], errors: [], ...stageExtra };
    const saved = { runId: id, workspace: canonicalDirectory(tree), parentSessionID: `${id}-chat`, rootMessageID: `${id}-user`, task: "inspect", mode: "read", state: "running", strategy: "plan_execute",
      stages: [stage], order: ["p1"], premium: { checkpoints: [], used: 0 }, diagnostics: [], startedAt: Date.now() - 60000, updatedAt: Date.now() - 59000, paidDispatches: 1,
      executionConfig: m.manager._executionConfig(), checkpointFingerprint: workspaceFingerprint(tree), activeChildren: new Map() };
    m.store.save(m.manager._runKey(saved), saved);
    return saved;
  };
  // M2(1): a paid session that errors/times out has no known cost (messages say 0 while the abort is pending)
  {
    const m = make({ tree: mkTree("m2-timeout"), cfg: capCfg(), stages: chain(2), cost: () => 0, promptImpl: async () => { throw new Error("boom"); } });
    await m.manager.start(ctx("m2t"), { op: "start" });
    const run = runOf(m);
    assert.ok(run.paidCostUnknown >= 1, "failed paid session: cost unknown, not 0");
    assert.equal(run.stages[0].costUnknown, true);
    assert.equal(m.created.length, 1, "no further paid session under the cap");
    assert.match(m.manager._costProblem(run), /unknown/);
    assert.ok(m.store.dailyCostToday(Date.now()).costUnknown >= 1, "daily counter knows");
  }
  // M2(2): crash mid-prompt, recover blocks the stage: cost unknown
  {
    const tree = mkTree("m2-recover");
    const m = make({ tree, cfg: capCfg(), stages: [] });
    savedPaid(m, tree, "p6-m2r", { status: "running", childID: "gone" });
    const rec = await m.manager.recover("p6-m2r");
    assert.equal(rec.ok, false, JSON.stringify(rec));
    const run = [...m.manager.runs.values()].find((r) => r.runId === "p6-m2r");
    assert.equal(run.paidCostUnknown, 1); assert.equal(run.stages[0].costUnknown, true);
    assert.equal(m.store.dailyCostToday(Date.now()).costUnknown, 1);
    assert.match(m.manager._costProblem(run), /unknown/);
  }
  // M2(3): cancel with an unverified creation: cost unknown, not cleared
  {
    const tree = mkTree("m2-cancel");
    const m = make({ tree, cfg: capCfg(), stages: [] });
    savedPaid(m, tree, "p6-m2c", { uncertainDispatch: true });
    const out = await m.manager.cancelRun("p6-m2c");
    assert.equal(out.ok, true, JSON.stringify(out));
    const run = [...m.manager.runs.values()].find((r) => r.runId === "p6-m2c");
    assert.equal(run.state, "cancelled"); assert.equal(run.paidCostUnknown, 1);
    assert.match(m.manager._costProblem(run), /unknown/);
  }
  // M3: with a cap, only one paid session may be unsettled; the second stage does not start until the first settles
  {
    let release; const gate = new Promise((r) => { release = r; });
    const stages = [1, 2].map((i) => ({ id: `s${i}`, role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "premium_required", depends_on: [] }));
    const m = make({ tree: mkTree("m3"), cfg: baseConfig({ limits: { parallelReadStages: 2, maxRunCostUsd: 100 } }), stages, cost: () => 0.1, promptImpl: () => gate });
    const started = m.manager.start(ctx("m3"), { op: "start" });
    await waitFor(() => m.prompts.length >= 1, "first paid prompt");
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(m.created.filter((c) => c.model.id === "paid").length, 1, "second paid stage is not created while the first is unsettled");
    assert.ok(m.store.dailyCostToday(Date.now()).pending >= 1, "reservation is pending in the shared counter");
    release(); await started;
    const run = runOf(m);
    assert.equal(m.store.dailyCostToday(Date.now()).pending, 0, "settled: reservation released");
    assert.match(run.stages.map((s) => s.startFallback ?? "").join(" "), /unsettled/);
    assert.equal(m.manager._reserveDaily().ok, true, "after settling, the next paid session can be reserved");
  }
  // M4 (final review): cancel between session creation and the prompt settles the paid reservation
  {
    let m;
    m = make({ tree: mkTree("m4-cancel"), cfg: capCfg(), stages: chain(1), createImpl: () => { runOf(m)._cancelRequested = true; } });
    await m.manager.start(ctx("m4c"), { op: "start" });
    assert.equal(m.prompts.length, 0, "cancelled before the prompt");
    assert.equal(m.store.dailyCostToday(Date.now()).pending, 0, "the paid reservation is settled, not left pending");
    assert.equal(m.manager._reserveDaily().ok, true, "later paid dispatch is not refused");
  }
  // L5: a stage that already settled never releases another process's reservation
  {
    const m = make({ tree: mkTree("l5"), cfg: capCfg(), stages: chain(1) });
    assert.equal(m.manager._reserveDaily().ok, true, "another process holds a reservation");
    const run = { costUnknown: false, paidCostUnknown: 0, stages: [], runId: "l5" };
    m.manager._persist = () => {};
    m.manager._markPaidCostUnknown(run, { id: "settled", pendingReserved: false });
    assert.equal(m.store.dailyCostToday(Date.now()).pending, 1, "a settled stage does not release the shared reservation");
    m.manager._markPaidCostUnknown(run, { id: "held", pendingReserved: true });
    assert.equal(m.store.dailyCostToday(Date.now()).pending, 0, "a stage that still holds its reservation releases it");
  }
  // L6: the journal difficulty is validated; contracts validate the stage field
  {
    const m = make({ tree: mkTree("l6"), stages: chain(1) });
    const entries = [];
    m.store.appendJournal = (entry) => entries.push(entry);
    const run = { runId: "l6", analysis: {}, strategy: "direct" };
    m.manager._journalAttempt(run, { id: "s1", role: "planner", difficulty: "<b>evil</b>", lane: "plan", priceClass: "free" }, { lane: "plan" }, { kind: "pass" }, Date.now(), 0);
    m.manager._journalAttempt(run, { id: "s2", role: "planner", difficulty: "heavy", lane: "plan", priceClass: "free" }, { lane: "plan" }, { kind: "pass" }, Date.now(), 0);
    assert.notEqual(entries[0]?.difficulty, "<b>evil</b>", "an unvalidated difficulty is never journaled");
    assert.ok([null, "light", "normal", "heavy"].includes(entries[0]?.difficulty));
    assert.equal(entries[1]?.difficulty, "heavy");
    const { validateAssessmentDocument } = await import("../contracts.js");
    const doc = assessmentDocument(chain(1));
    assert.equal(validateAssessmentDocument(doc).ok, true, "baseline document is valid");
    doc.recommendation.stages[0].difficulty = "enormous";
    assert.equal(validateAssessmentDocument(doc).ok, false, "a stage difficulty outside light/normal/heavy is rejected");
    doc.recommendation.stages[0].difficulty = "light";
    assert.equal(validateAssessmentDocument(doc).ok, true);
  }
  // M1: Cancel while session.create hangs (live run, uncertain dispatch) cancels in process
  {
    let release; const gate = new Promise((r) => { release = r; });
    const m = make({ tree: mkTree("m1"), cfg: baseConfig({ limits: { parallelReadStages: 1 } }), stages: chain(1), createImpl: () => gate });
    const started = m.manager.start(ctx("m1"), { op: "start" });
    await waitFor(() => runOf(m)?.stages.some((s) => s.uncertainDispatch), "uncertain dispatch");
    const out = await m.manager.cancelRun(runOf(m).runId);
    assert.equal(out.ok, true, JSON.stringify(out));
    assert.equal(runOf(m).state, "cancelled", "live Cancel is not lost while session.create hangs");
    release(); await started;
  }
  // M4: the band re-pick keeps the original selection's options and recomputes the independence record
  {
    const m = make({ tree: mkTree("m4"), stages: [] });
    const mgr = m.manager;
    const calls = []; let independenceChecks = 0;
    mgr._currentLaneBand = (snap, name) => (name === "old" ? "included" : "priced");
    mgr._selectLane = (stage, snap, exclude, band, opts) => { calls.push({ band, opts }); return { lane: "new", model: "m-new" }; };
    mgr._independencePlan = () => ({ mode: "strict" });
    const accept = () => true; mgr._independenceAccept = () => accept;
    mgr._checkIndependence = () => { independenceChecks++; return { action: "go" }; };
    mgr._checkedSnapshot = () => ({ ok: true, lanes: {} });
    const stage = { id: "r1", role: "reviewer", band: "priced", priceClass: "premium", errors: [] };
    const choice = { lane: "old", model: "m-old", selectOpts: { skip: ["old"], minContext: 8000 } };
    assert.equal(mgr._confirmLaneBand({ stages: [stage] }, stage, choice), null);
    assert.equal(calls[0].opts.accept, accept, "reviewer independence filter is kept");
    assert.equal(calls[0].opts.minContext, 8000, "larger-context floor is kept");
    assert.deepEqual(calls[0].opts.skip, ["old"]);
    assert.equal(independenceChecks, 1, "stage.independence recomputed for the new lane");
    assert.equal(choice.lane, "new");
  }
  console.log("all P6 tests passed");
} finally {
  await Promise.all(managers.map((manager) => manager.dispose()));
  rmSync(root, { recursive: true, force: true });
}
