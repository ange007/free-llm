import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { legacyConfig } from "./legacy-policy.js";
import { RunStore } from "../run-store.js";
import { canonicalDirectory, workspaceFingerprint } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";
import { registerConfigText } from "../config-registration.js";
import { validateConfig } from "../contracts.js";
import { DEFAULT_OPTIONS } from "../default-config.js";

const root = mkdtempSync(join(tmpdir(), "fl-durable-runner-"));
const managers = [];
try {
  const tree = join(root, "project"); mkdirSync(tree);
  execFileSync("git", ["init", tree], { stdio: "ignore" });
  writeFileSync(join(tree, "README.md"), "fixture");
  const state = join(root, "state");
  const workspace = canonicalDirectory(tree);
  const config = { ...DEFAULT_OPTIONS, generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review" } } };
  const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(), lanes: Object.fromEntries(["plan", "code", "review"].map((id) => [id, { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 }])) };
  let child = 0;
  function make({ hold, write = false, suffix = "", directory = tree, cfg = config, snap = snapshot, tier = "free", createImpl = null } = {}) {
    let assessments = 0;
    const created = [];
    const store = new RunStore({ root: state, workspace: canonicalDirectory(directory), directory });
    const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
      create: async (input) => { created.push(input); if (createImpl) return createImpl(input); return { id: `child-${++child}` }; },
      prompt: async (input) => {
        await hold?.(input);
        const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
        const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }] };
        if (input.agent === "fl-implementer") {
          mkdirSync(join(directory, "нова папка"), { recursive: true });
          writeFileSync(join(directory, "нова папка", "тест.js"), "export const value = 1;\n");
          result.changedPaths = ["нова папка/тест.js"];
        } else if (id.startsWith("fl-tester")) result.tests = [{ command: "node --check test.js", status: "passed", exitCode: 0 }];
        else if (input.agent === "fl-planner") Object.assign(result, { scope: ["project"], steps: ["inspect"], acceptance: ["verified"] });
        return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
      },
      messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [
        { type: "tool", sessionID, tool: "bash", state: { status: "completed", input: { command: "node --check test.js" }, metadata: { exit: 0 } } },
        { type: "tool", sessionID, tool: "read", state: { status: "completed", input: { filePath: join(directory, "нова папка", "тест.js") } } },
      ] }],
      diff: async () => [{ file: "нова папка/тест.js" }], abort: async () => true, confirmStopped: async () => true,
    } };
    const manager = new RunManager({ store, directory, worktree: directory, config: legacyConfig(cfg, [{ role: write ? "implementer" : "planner", model_tier: tier }]), capabilitySnapshot: snap,
      client: { session: { message: async ({ path }) => path.messageID === "assistant" ? { info: { parentID: "user" + suffix } } : { parts: [{ type: "text", text: `[FL-ORCHESTRATE v1\nop=run\nargs=${write ? "--write " : ""}inspect project\n]` }] } } },
      v2client: v2, assessment: { assess: async () => { assessments++; return { ok: true, doc: assessmentDocument([{ id: "s1", role: write ? "implementer" : "planner", purpose: "inspect", recommended_lane: write ? "code" : "plan", model_tier: tier }]) }; } },
    });
    managers.push(manager);
    return { manager, store, created, assessments: () => assessments };
  }
  const ctx = { sessionID: "chat-one", messageID: "assistant", agent: "fl-coordinator" };
  const a = make({ write: true });
  const first = await a.manager.start(ctx, { op: "start" });
  assert.equal(first.metadata.state, "done", first.output);
  assert.equal(a.created.length, 3, "dynamic write/test/review without predeclared files or commands");
  const b = make({ write: true });
  const replay = await b.manager.start(ctx, { op: "start" });
  assert.equal(replay.metadata.runId, first.metadata.runId);
  assert.equal(b.assessments(), 0, "restart replay cannot repeat Assessment or child dispatch");
  assert.equal(b.created.length, 0);
  assert(a.store.reportPath(a.manager._runKey([...a.manager.runs.values()][0])));

  let release, entered;
  const gate = new Promise((resolve) => { release = resolve; });
  const ready = new Promise((resolve) => { entered = resolve; });
  const writer = make({ write: true, suffix: "concurrent", hold: async () => { entered(); await gate; } });
  const writing = writer.manager.start({ ...ctx, sessionID: "writer" }, { op: "start" });
  await ready;
  const competitor = make({ write: true, suffix: "second" });
  const queued = competitor.manager.start({ ...ctx, sessionID: "second" }, { op: "start" });
  await new Promise(resolve => setTimeout(resolve, 40));
  assert.equal([...competitor.manager.runs.values()].at(-1).state, "queued");
  assert.equal(competitor.created.length, 0, "different managers/chats cannot mutate one workspace concurrently");
  const reader = make({ suffix: "reader" });
  assert.equal((await reader.manager.start({ ...ctx, sessionID: "reader" }, { op: "start" })).metadata.state, "done");
  const otherTree = join(root, "other"); mkdirSync(otherTree);
  const other = make({ directory: otherTree, write: true });
  assert.equal((await other.manager.start(ctx, { op: "start" })).metadata.state, "done", "other projects are independent");
  release(); await writing;
  const completed = await queued;
  assert.equal(completed.metadata.state, "done", completed.output);

  // Recover only pending work from a verified checkpoint; completed stages stay completed.
  const recovering = make({ suffix: "resume" });
  // startedAt must stay inside runTimeoutMs of now(): the deadline check in
  // _executePlan cancels runs older than the limit (startedAt: 1 = epoch 1970
  // always tripped it, cancelling the recovered run before any stage ran).
  const saved = { runId: "saved-run", workspace, parentSessionID: "resume-chat", rootMessageID: "saved-user", task: "inspect", mode: "read", state: "running", strategy: "plan_execute",
    stages: [{ id: "complete", role: "planner", status: "passed", result: { summary: "already done" }, errors: [] },
      { id: "pending", role: "planner", agent: "fl-planner", lane: "plan", priceClass: "free", status: "pending", purpose: "inspect", depends_on: ["complete"], errors: [] }],
    order: ["complete", "pending"], premium: { checkpoints: [], used: 0 }, diagnostics: [], startedAt: Date.now() - 60000, updatedAt: Date.now() - 59000, paidDispatches: 0,
    executionConfig: recovering.manager._executionConfig(), checkpointFingerprint: workspaceFingerprint(tree), activeChildren: new Map() };
  recovering.store.save(recovering.manager._runKey(saved), saved);
  assert.equal((await recovering.manager.recover(saved.runId)).state, "done");
  assert.equal(recovering.created.length, 1);
  {
    // A v1 record on disk (no band/pausedMs) still recovers; a v3 neighbour does not block it.
    const legacy = make({ suffix: "v1" });
    const v1 = { ...saved, runId: "v1-run", rootMessageID: "v1-user", parentSessionID: "v1-chat" };
    legacy.store.save(legacy.manager._runKey(v1), v1);
    const v1Path = legacy.store._recordPath(legacy.manager._runKey(v1));
    const v1Env = JSON.parse(readFileSync(v1Path, "utf8")); v1Env.version = 1; delete v1Env.run.pausedMs;
    writeFileSync(v1Path, JSON.stringify(v1Env));
    const v3 = { ...saved, runId: "v3-run", rootMessageID: "v3-user", parentSessionID: "v3-chat" };
    legacy.store.save(legacy.manager._runKey(v3), v3);
    const v3Path = legacy.store._recordPath(legacy.manager._runKey(v3));
    const v3Env = JSON.parse(readFileSync(v3Path, "utf8")); v3Env.version = 3;
    writeFileSync(v3Path, JSON.stringify(v3Env));
    assert.equal((await legacy.manager.recover("v1-run")).state, "done");
    assert.equal(legacy.store.skipped.length, 1, "newer record is reported, not fatal");
    legacy.manager.listRuns();
    assert.equal(legacy.manager.skippedRecords.length, 1, "the runner keeps the skipped record visible");
    assert.ok(legacy.manager.listRuns().some((run) => run.runId === "v1-run"), "the readable record is still listed");
  }
  const changed = { ...saved, runId: "changed-run", rootMessageID: "changed-user", state: "running", updatedAt: 3 };
  recovering.store.save(recovering.manager._runKey(changed), changed);
  writeFileSync(join(tree, "README.md"), "changed externally");
  assert.equal((await recovering.manager.recover(changed.runId)).ok, false, "changed workspace cannot reuse old results");
  assert.equal(recovering.created.length, 1);

  {
    // awaiting_escalation survives a restart: recover restores the wait and dispatches nothing; the user then decides.
    const paidCfg = { ...config, policy: "balanced", generation: { ...config.generation, lanes: { ...config.generation.lanes, paid: "paid" }, paidRoleLanes: { planner: "paid" } } };
    const paidSnap = { ...snapshot, lanes: { ...snapshot.lanes, paid: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 32000, outputTokens: 4096 } } };
    const first = make({ suffix: "esc", cfg: paidCfg, snap: paidSnap, tier: "premium_preferred" });
    const asked = await first.manager.start({ ...ctx, sessionID: "esc-chat" }, { op: "start" });
    assert.equal(asked.metadata.state, "awaiting_escalation", asked.output);
    assert.equal(first.created.length, 0, "nothing paid before consent");
    const runId = asked.metadata.runId;
    const nonce = [...first.manager.runs.values()].find((run) => run.runId === runId).stages[0].escalation.nonce;
    const restarted = make({ suffix: "esc", cfg: paidCfg, snap: paidSnap, tier: "premium_preferred" });
    const restored = await restarted.manager.recover(runId);
    assert.deepEqual([restored.ok, restored.state, restored.waiting], [true, "awaiting_escalation", true], "recover restores the wait");
    assert.equal(restarted.created.length, 0, "recover dispatches nothing");
    const stored = restarted.manager.listRuns().find((run) => run.runId === runId);
    assert.equal(stored.stages[0].escalation.nonce, nonce, "the same request survives the restart");
    assert.equal((await restarted.manager.approveEscalation(runId, { stageId: "s1", nonce: "0000000000000000" })).ok, false, "a foreign nonce is refused after restart");
    assert.equal(restarted.created.length, 0);
    const approved = await restarted.manager.approveEscalation(runId, { stageId: "s1", nonce });
    assert.equal(approved.ok, true, JSON.stringify(approved));
    assert.equal(restarted.created.length, 1, "approval after restart dispatches exactly the approved stage");
    assert.equal(restarted.created[0].model.id, "paid");
    assert.equal(approved.state, "done");
    assert.equal(restarted.store.paidDispatchesToday(Date.now()), 1, "the paid session is counted in the shared daily counter");
    assert.equal((await restarted.manager.approveEscalation(runId, { stageId: "s1", nonce })).ok, false, "a used nonce is refused");
  }
  {
    // Review fixes M1 (restart), L2, M4, M5 on a durable store.
    const paidLane = { priceClass: "premium", band: "included", toolCall: true, contextTokens: 32000, outputTokens: 4096 };
    const mkCfg = (generation = {}) => ({ ...config, policy: "balanced", generation: { ...config.generation, lanes: { ...config.generation.lanes, paid: "paid" }, paidRoleLanes: { planner: "paid" }, ...generation } });
    const paidSnap = { ...snapshot, lanes: { ...snapshot.lanes, paid: paidLane } };
    const record = (m, id, over = {}, stage = {}) => ({ runId: id, workspace, parentSessionID: id + "-chat", rootMessageID: id + "-user", task: "inspect", mode: "read", state: "running", strategy: "plan_execute",
      stages: [{ id: "s1", role: "planner", agent: "fl-planner", lane: "paid", band: "included", priceClass: "premium", approvedBands: ["included"], status: "pending", purpose: "inspect", depends_on: [], errors: [], ...stage }],
      order: ["s1"], premium: { checkpoints: [], used: 0 }, diagnostics: [], startedAt: Date.now() - 60000, updatedAt: Date.now() - 59000, paidDispatches: 0,
      executionConfig: m.manager._executionConfig(), checkpointFingerprint: workspaceFingerprint(tree), activeChildren: new Map(), ...over });
    const save = (m, rec) => m.store.save(m.manager._runKey(rec), rec);
    const stageOf = (m, runId) => m.manager.listRuns().find((run) => run.runId === runId).stages[0];

    // M1: an approved/admitted stage whose lane card changed band while the run was down is not dispatched on restart.
    {
      const flipped = { ...snapshot, lanes: Object.fromEntries(Object.entries(snapshot.lanes).map(([id, card]) => [id, { ...card, priceClass: "premium" }])) };
      const control = make({ suffix: "m1c", snap: snapshot });
      save(control, record(control, "m1-control", {}, { lane: "plan", band: "free", priceClass: "free", approvedBands: [] }));
      assert.equal((await control.manager.recover("m1-control")).state, "done");
      assert.equal(control.created.length, 1, "M1 control: an unchanged free lane is dispatched after restart");
      const before = control.store.paidDispatchesToday(Date.now());
      const m = make({ suffix: "m1", snap: flipped });
      save(m, record(m, "m1-flip", {}, { lane: "plan", band: "free", priceClass: "free", approvedBands: [] }));
      const out = await m.manager.recover("m1-flip");
      assert.equal(m.created.length, 0, "M1: card flips free->priced across a restart: no dispatch to the now-paid lane");
      assert.equal(m.store.paidDispatchesToday(Date.now()), before, "M1: nothing was counted as a paid dispatch");
      assert.equal(stageOf(m, "m1-flip").status, "blocked", JSON.stringify(out));
      assert.match(stageOf(m, "m1-flip").errors.join(" "), /nothing was dispatched/);
      assert.equal(stageOf(m, "m1-flip").escalation, undefined, "M1: no consent request was bypassed or faked");
    }

    // L2: approvals do not survive later settings changes.
    {
      const ok = make({ suffix: "l2ok", cfg: mkCfg(), snap: paidSnap });
      save(ok, record(ok, "l2-control"));
      assert.equal((await ok.manager.recover("l2-control")).state, "done");
      assert.equal(ok.created.length, 1, "L2 control: an approved paid stage under unchanged settings is dispatched");
      assert.equal(ok.created[0].model.id, "paid");

      const approvedUnder = make({ suffix: "l2a", cfg: mkCfg(), snap: paidSnap });
      save(approvedUnder, record(approvedUnder, "l2-roleBands"));
      const stripped = make({ suffix: "l2a", cfg: mkCfg({ roleBands: { planner: ["free"] } }), snap: paidSnap });
      const refused = await stripped.manager.recover("l2-roleBands");
      assert.equal(refused.ok, false);
      assert.match(refused.error, /settings changed/);
      assert.equal(stripped.created.length, 0, "L2: the role lost its paid band after approval: the recovered run dispatches nothing");

      const askRun = make({ suffix: "l2b", cfg: mkCfg(), snap: paidSnap });
      save(askRun, record(askRun, "l2-never"));
      const neverNow = make({ suffix: "l2b", cfg: mkCfg({ escalation: { mode: "never" } }), snap: paidSnap });
      const refusedNever = await neverNow.manager.recover("l2-never");
      assert.equal(refusedNever.ok, false);
      assert.equal(neverNow.created.length, 0, "L2: mode switched to never after approval: no paid dispatch on recover");

      // Last line of defence: even when the saved run carries the new settings, the paid band is re-checked.
      const sameSettings = make({ suffix: "l2c", cfg: mkCfg({ roleBands: { planner: ["free"] } }), snap: paidSnap });
      save(sameSettings, record(sameSettings, "l2-guard-bands"));
      await sameSettings.manager.recover("l2-guard-bands");
      assert.equal(sameSettings.created.length, 0, "L2: _reservePaidDispatch re-checks the allowed bands");
      assert.match(stageOf(sameSettings, "l2-guard-bands").errors.join(" "), /no longer allowed/);
      const sameNever = make({ suffix: "l2d", cfg: mkCfg({ escalation: { mode: "never" } }), snap: paidSnap });
      save(sameNever, record(sameNever, "l2-guard-never"));
      await sameNever.manager.recover("l2-guard-never");
      assert.equal(sameNever.created.length, 0, "L2: with mode never an earlier approval no longer dispatches paid");
      assert.match(stageOf(sameNever, "l2-guard-never").errors.join(" "), /never/);
    }

    // M4: a definite HTTP error from session.create is not an unknown; a transport timeout still is.
    {
      const http500 = make({ write: true, suffix: "m4a", createImpl: async () => { throw Object.assign(new Error("Internal Server Error"), { status: 500 }); } });
      const failedRun = await http500.manager.start({ ...ctx, sessionID: "m4a-chat" }, { op: "start" });
      const run = [...http500.manager.runs.values()].find((r) => r.runId === failedRun.metadata.runId);
      assert.equal(run.stages.some((stage) => stage.uncertainDispatch), false, "M4: HTTP 500 clears the uncertainty flag");
      assert.equal(http500.store.owner("mutation", workspace), null, "M4: HTTP 500 on create: the workspace mutation lock is released");
      assert.equal((await http500.manager.cancelRun(run.runId)).ok, true, "M4: Cancel works after the HTTP error");
      const next = make({ write: true, suffix: "m4a2" });
      assert.equal((await next.manager.start({ ...ctx, sessionID: "m4a2-chat" }, { op: "start" })).metadata.state, "done", "M4: a later write run is not workspaceBusy");

      const sdkError = make({ write: true, suffix: "m4s", createImpl: async () => ({ data: undefined, error: { name: "Unauthorized" }, response: { status: 401 } }) });
      const sdkRun = await sdkError.manager.start({ ...ctx, sessionID: "m4s-chat" }, { op: "start" });
      assert.equal(sdkError.store.owner("mutation", workspace), null, "M4: an SDK error object (HTTP status) is definite too: lock released (" + sdkRun.metadata.state + ")");

      const lost = make({ write: true, suffix: "m4b", createImpl: async () => { throw new Error("The operation timed out"); } });
      const lostRun = await lost.manager.start({ ...ctx, sessionID: "m4b-chat" }, { op: "start" });
      const lostId = lostRun.metadata.runId;
      assert.equal(lost.store.owner("mutation", workspace)?.owner, lostId, "M4: a transport timeout stays uncertain: the lock is retained");
      const restarted = make({ write: true, suffix: "m4b" });
      const recovered = await restarted.manager.recover(lostId);
      assert.equal(recovered.ok, false);
      assert.match(recovered.error, /response was lost/, "M4: recover still reports the lost creation response and repeats nothing");
      assert.equal(restarted.created.length, 0);
      const cancelled = await restarted.manager.cancelRun(lostId);
      assert.equal(cancelled.ok, true, JSON.stringify(cancelled));
      assert.equal(restarted.store.owner("mutation", workspace), null, "M4: Cancel releases the workspace lock held for the unverified creation");
      assert.equal(restarted.created.length, 0, "M4: Cancel repeats no dispatch");
      assert.equal(restarted.manager.listRuns().find((r) => r.runId === lostId).state, "cancelled");
      const after = make({ write: true, suffix: "m4b2" });
      assert.equal((await after.manager.start({ ...ctx, sessionID: "m4b2-chat" }, { op: "start" })).metadata.state, "done", "M4: the workspace is usable again after Cancel");
    }

    // M5: an edit during the consent wait must not make the request unanswerable.
    {
      let edit = 0;
      const touch = () => writeFileSync(join(tree, "README.md"), "edited during consent wait " + (++edit));
      const waiting = async (suffix, { write = false } = {}) => {
        const cfg = write ? mkCfg({ paidRoleLanes: { implementer: "paid" } }) : mkCfg();
        const first = make({ suffix, cfg, snap: paidSnap, tier: "premium_preferred", write });
        const asked = await first.manager.start({ ...ctx, sessionID: suffix + "-chat" }, { op: "start" });
        assert.equal(asked.metadata.state, "awaiting_escalation", asked.output);
        const run = [...first.manager.runs.values()].find((r) => r.runId === asked.metadata.runId);
        const esc = run.stages.find((stage) => stage.escalation);
        touch();
        return { runId: run.runId, stageId: esc.id, nonce: esc.escalation.nonce, restarted: make({ suffix, cfg, snap: paidSnap, tier: "premium_preferred", write }) };
      };
      const d = await waiting("m5d");
      assert.equal((await d.restarted.manager.recover(d.runId)).ok, false, "M5 control: a plain recover after an edit is still refused");
      const denied = await d.restarted.manager.denyEscalation(d.runId, { stageId: d.stageId, nonce: d.nonce });
      assert.equal(denied.ok, true, JSON.stringify(denied));
      assert.equal(d.restarted.created.length, 0);
      assert.equal(stageOf(d.restarted, d.runId).status, "blocked", "M5: deny after a file edit is applied");
      assert.match(stageOf(d.restarted, d.runId).errors.join(" "), /declined/);

      const a = await waiting("m5a");
      const approved = await a.restarted.manager.approveEscalation(a.runId, { stageId: a.stageId, nonce: a.nonce });
      assert.equal(approved.ok, true, JSON.stringify(approved));
      assert.equal(approved.state, "done");
      assert.equal(a.restarted.created.length, 1, "M5: approve after an edit on a read-only stage is applied");
      assert.equal(a.restarted.created[0].model.id, "paid");

      const w = await waiting("m5w", { write: true });
      const refused = await w.restarted.manager.approveEscalation(w.runId, { stageId: w.stageId, nonce: w.nonce });
      assert.equal(refused.ok, false);
      assert.match(refused.error, /workspace changed while waiting for consent/);
      assert.match(refused.error, /new run/);
      assert.equal(w.restarted.created.length, 0, "M5: a write stage is not dispatched on a changed workspace");
      const stage = w.restarted.manager.listRuns().find((run) => run.runId === w.runId).stages.find((st) => st.id === w.stageId);
      assert.equal(stage.status, "blocked");
      assert.equal(stage.escalation, undefined, "M5: the request is withdrawn");
      assert.match(stage.errors.join(" "), /workspace changed while waiting for consent/);
      assert.equal(w.restarted.manager.listRuns().find((run) => run.runId === w.runId).state, "blocked", "M5: the run ends instead of hanging");
      assert.equal((await w.restarted.manager.approveEscalation(w.runId, { stageId: w.stageId, nonce: w.nonce })).ok, false, "M5: the withdrawn nonce stays dead");
    }
  }
  {
    // The plain-message provenance is part of the run record. A bare-confirmation run carries
    // taskFromContext/rawTask in memory only until they joined RUN_FIELDS, so the report's
    // "task from context" line was gone after a restart while the task itself stayed durable.
    const prov = make({ suffix: "prov" });
    const rec = { ...saved, runId: "prov-run", rootMessageID: "prov-user", parentSessionID: "prov-chat",
      taskFromContext: true, rawTask: "Go ahead and sync the workspace" };
    prov.store.save(prov.manager._runKey(rec), rec);
    const onDisk = JSON.parse(readFileSync(prov.store._recordPath(prov.manager._runKey(rec)), "utf8")).run;
    assert.equal(onDisk.taskFromContext, true, "taskFromContext is written to the run record");
    assert.equal(onDisk.rawTask, "Go ahead and sync the workspace", "rawTask is written to the run record");
    const restarted = make({ suffix: "prov" });
    await restarted.manager.recover("prov-run");
    const restored = [...restarted.manager.runs.values()].find((run) => run.runId === "prov-run");
    const report = await restarted.manager._report(restored);
    assert.match(report.output, /task from context: the user's message was "Go ahead and sync the workspace"/, "the report line survives a restart");
  }
  assert.equal(validateConfig(DEFAULT_OPTIONS).ok, true);
  const original = '{\n// user comment\n"model":"user/model", "agent":{"custom":{"steps":9}}, "plugin":[],\n}\n';
  const registered = registerConfigText(original, join(root, "plugin"));
  assert(registered.includes("// user comment")); assert(registered.includes('"custom":{"steps":9}'));
  assert.equal(registerConfigText(registered, join(root, "plugin")), registered);
  assert.throws(() => registerConfigText('{"plugin":[],"plugin":[]}', "plugin"), /Duplicate/);
  console.log("all durable runner, workspace isolation and configuration registration tests passed");
} finally {
  await Promise.all(managers.map((manager) => manager.dispose()));
  rmSync(root, { recursive: true, force: true });
}
