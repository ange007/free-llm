// Stricter settings saved while a run is in flight take effect before the next child dispatch (2026-11-19).
// RunManager.applyRestrictive + the liveSettings hook; permissive changes are not applied to a live manager.
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { RunStore } from "../run-store.js";
import { canonicalDirectory } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";

const root = mkdtempSync(join(tmpdir(), "fl-restrictive-"));
const managers = [];
let child = 0;
let stateN = 0;
const mkTree = (name) => { const t = join(root, name); mkdirSync(t); execFileSync("git", ["init", t], { stdio: "ignore" }); writeFileSync(join(t, "README.md"), "fixture"); return t; };
const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096, ...extra });
const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
  lanes: { plan: lane(), paid: lane({ priceClass: "premium", band: "included" }) } };
const baseConfig = (extra = {}) => ({ schemaVersion: 1, enabled: true,
  generation: { providerId: "gateway", lanes: { plan: "plan", paid: "paid" }, paidRoleLanes: { planner: "paid" }, roleBands: { planner: ["included", "priced"] }, escalation: { mode: "auto" } },
  ...extra });
const stages = [1, 2].map((i) => ({ id: `s${i}`, role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "free", depends_on: i > 1 ? ["s1"] : [] }));

function make({ cfg = baseConfig(), live = null, onPrompt = () => {}, tree, coordinator = null, doc = null }) {
  const created = [];
  const store = new RunStore({ root: join(root, `state${++stateN}`), workspace: canonicalDirectory(tree), directory: tree });
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async (input) => { created.push(input); return { id: `r-child-${++child}` }; },
    prompt: async (input) => {
      onPrompt(input);
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["project"], steps: ["inspect"], acceptance: ["verified"] };
      return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID, cost: 0 }, parts: [] }],
    diff: async () => [], abort: async () => true, confirmStopped: async () => true,
  } };
  const manager = new RunManager({ store, directory: tree, worktree: tree, config: cfg, capabilitySnapshot: snapshot, liveSettings: live ? () => live.value : undefined,
    client: { session: { message: async ({ path }) => path.messageID === "assistant" ? { info: { parentID: "user", ...(coordinator ?? {}) } } : { parts: [{ type: "text", text: "[FL-ORCHESTRATE v1\nop=run\nargs=inspect project\n]" }] } } },
    v2client: v2, assessment: { assess: async () => ({ ok: true, doc: doc ?? assessmentDocument(stages) }) } });
  managers.push(manager);
  return { manager, created };
}
const ctx = (suffix) => ({ sessionID: `r-${suffix}`, messageID: "assistant", agent: "fl-coordinator" });
const run0 = (m) => [...m.manager.runs.values()].at(-1);
const paidCreated = (m) => m.created.filter((c) => c.model.id === "paid").length;

try {
  // ---- applyRestrictive: stricter applies, more permissive does not
  {
    const m = make({ tree: mkTree("unit"), cfg: baseConfig({ limits: { maxPaidDispatches: 3, maxPaidDispatchesPerDay: 5, maxRunCostUsd: 2 } }) });
    const mgr = m.manager;
    assert.deepEqual(mgr.applyRestrictive(baseConfig({ limits: { maxPaidDispatches: 6, maxPaidDispatchesPerDay: 9, maxRunCostUsd: 0 } })), [], "raising limits / removing a cap is permissive: nothing applied");
    assert.equal(mgr.limits.maxPaidDispatches, 3); assert.equal(mgr.limits.maxRunCostUsd, 2);
    const applied = mgr.applyRestrictive(baseConfig({ limits: { maxPaidDispatches: 2, maxPaidDispatchesPerDay: 5, maxRunCostUsd: 1, maxDailyCostUsd: 5 } }));
    assert.equal(mgr.limits.maxPaidDispatches, 2, "a lower session limit applies");
    assert.equal(mgr.limits.maxRunCostUsd, 1, "a lower USD cap applies");
    assert.equal(mgr.limits.maxDailyCostUsd, 5, "a USD cap turned on applies");
    assert.equal(mgr.limits.maxPaidDispatchesPerDay, 5);
    assert.equal(applied.length, 3);
    // modes: only a lower rank applies
    assert.deepEqual(mgr.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, escalation: { mode: "auto" } } }), []);
    assert.equal(mgr.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, escalation: { mode: "ask" } } }).length >= 0, true);
    assert.equal(mgr.config.generation.escalation.mode, "ask", "auto -> ask applies");
    assert.deepEqual(mgr.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, escalation: { mode: "auto" } } }), [], "ask -> auto is permissive");
    assert.equal(mgr.config.generation.escalation.mode, "ask");
    mgr.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, escalation: { mode: "never" } } });
    assert.equal(mgr.config.generation.escalation.mode, "never", "-> never applies");
    // role bands: a paid band removed applies; free is left alone
    const b = make({ tree: mkTree("bands") }).manager;
    b.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, roleBands: { planner: ["included"] } } });
    assert.deepEqual(b.config.generation.roleBands.planner, ["included"], "priced removed from the role");
    b.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, roleBands: { planner: ["included", "priced"] } } });
    assert.deepEqual(b.config.generation.roleBands.planner, ["included"], "adding a band back is permissive: not applied");
    b.applyRestrictive({ ...baseConfig(), generation: { ...baseConfig().generation, roleBands: { planner: ["free"] } } });
    assert.deepEqual(b.config.generation.roleBands.planner, ["free"], "all paid bands removed -> free only");
    assert.equal(b.applyRestrictive(null).length, 0);
  }

  // ---- turning "subscription" / "next_band" off is stricter too
  {
    const cfg = baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "auto", onFreeUnavailable: "subscription", onPaidUnavailable: "next_band" } } });
    const mgr = make({ tree: mkTree("unavail"), cfg }).manager;
    const applied = mgr.applyRestrictive(baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "auto" } } }));
    assert.equal(applied.length, 2, applied.join("; "));
    assert.equal(mgr.config.generation.escalation.onFreeUnavailable, "wait");
    assert.equal(mgr.config.generation.escalation.onPaidUnavailable, "wait");
    assert.deepEqual(mgr.applyRestrictive(cfg), [], "switching them back on is permissive: not applied");
  }
  // ---- tightening never strands a waiting run: it resumes under the stricter settings, and can always be cancelled
  {
    const doc = assessmentDocument(stages);
    doc.missing_information.push({ question: "Which database should the migration target?", blocking: true, options: [{ label: "SQLite", description: "local file" }, { label: "Postgres", description: "server" }], recommended: "Postgres" });
    const m = make({ tree: mkTree("waiting"), doc });
    const out = await m.manager.start(ctx("waiting"), { op: "start" });
    const run = run0(m);
    assert.equal(out.metadata.state, "awaiting_answer", out.output);
    assert.equal(m.manager.applyRestrictive(baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "never" } } })).length, 1);
    assert.equal(JSON.stringify(run.executionConfig), JSON.stringify(m.manager._executionConfig()), "the waiting run is bound to the new, stricter settings");
    const resumed = await m.manager.recover(run.runId, ctx("waiting"), false, null, null, { text: "Postgres" });
    assert.ok(!/Routing.settings changed/.test(JSON.stringify(resumed)), "a waiting run is not refused on 'settings changed'");
    assert.equal(run.state, "done", JSON.stringify(resumed).slice(0, 400));
    // a plain settings drift (not applyRestrictive) on a waiting run: answers and denial go through, a paid approval does not
    const w2 = make({ tree: mkTree("waiting2"), doc });
    await w2.manager.start(ctx("waiting2"), { op: "start" });
    const r2 = run0(w2);
    r2.executionConfig = { ...r2.executionConfig, drift: true };
    const approve = await w2.manager.recover(r2.runId, ctx("waiting2"), false, { action: "approve", nonce: "x" }, null, null);
    assert.match(String(approve.error), /settings changed/, "an approval under other settings is refused");
    const cancelled = await w2.manager.recover(r2.runId, ctx("waiting2"), true);
    assert.equal(cancelled.ok, true, "cancel always works");
    assert.equal(r2.state, "cancelled");
    const w3 = make({ tree: mkTree("waiting3"), doc });
    await w3.manager.start(ctx("waiting3"), { op: "start" });
    const r3 = run0(w3);
    r3.executionConfig = { ...r3.executionConfig, drift: true };
    await w3.manager.recover(r3.runId, ctx("waiting3"), false, null, null, { text: "SQLite" });
    assert.equal(r3.state, "done", "answers continue the run under the current settings");
    assert.ok(r3.diagnostics.some((d) => /settings changed while the run was waiting/.test(d)));
  }

  // ---- in flight: Paid models -> never after the first paid stage, before the second dispatch
  {
    const live = { value: null };
    const m = make({ tree: mkTree("never"), live, onPrompt: () => { live.value = baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "never" } } }); } });
    const out = await m.manager.start(ctx("never"), { op: "start" });
    const run = run0(m);
    assert.equal(out.metadata.state, "done", out.output);
    assert.equal(paidCreated(m), 1, "only the first stage reached the paid band");
    assert.equal(run.stages[1].band, "free", "the second stage (paid Start) falls back to free after Never was saved");
    assert.match(run.stages[1].startFallback, /escalation\.mode never/);
    assert.ok(run.diagnostics.some((d) => /stricter settings applied/.test(d)), "the report notes the applied change");
  }
  // ---- in flight: a lower session limit
  {
    const live = { value: null };
    const m = make({ tree: mkTree("limit"), live, onPrompt: () => { live.value = baseConfig({ limits: { maxPaidDispatches: 1 } }); } });
    const out = await m.manager.start(ctx("limit"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    assert.equal(paidCreated(m), 1);
    assert.match(run0(m).stages[1].startFallback, /dispatch limit reached/);
  }
  // ---- in flight: narrower roleBands (paid bands left out of the role)
  {
    const live = { value: null };
    const m = make({ tree: mkTree("bands2"), live, onPrompt: () => { live.value = baseConfig({ generation: { ...baseConfig().generation, roleBands: { planner: ["free"] } } }); } });
    await m.manager.start(ctx("bands2"), { op: "start" });
    assert.equal(paidCreated(m), 1);
    assert.equal(run0(m).stages[1].band, "free");
  }
  // ---- permissive saves do not widen a live manager
  {
    const live = { value: null };
    const m = make({ tree: mkTree("permissive"), cfg: baseConfig({ limits: { maxPaidDispatches: 1 } }), live,
      onPrompt: () => { live.value = baseConfig({ limits: { maxPaidDispatches: 8 }, generation: { ...baseConfig().generation, escalation: { mode: "auto" } } }); } });
    await m.manager.start(ctx("permissive"), { op: "start" });
    assert.equal(paidCreated(m), 1, "a raised limit saved mid-run is not used by the running manager");
    assert.equal(m.manager.limits.maxPaidDispatches, 1);
  }
  // ---- an invalid / unreadable settings file changes nothing
  {
    const m = make({ tree: mkTree("broken"), live: { get value() { throw new Error("unreadable"); } } });
    const out = await m.manager.start(ctx("broken"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    assert.equal(paidCreated(m), 2);
  }
  // ---- the coordinator must run on a guaranteed-free lane
  {
    const free = make({ tree: mkTree("coord-free"), coordinator: { providerID: "gateway", modelID: "plan" } });
    const out = await free.manager.start(ctx("coord-free"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    assert.ok(!/WARNING: the fl-coordinator/.test(out.output), "a free coordinator lane: no warning");
    const unknown = make({ tree: mkTree("coord-none") });
    assert.ok(!/WARNING: the fl-coordinator/.test((await unknown.manager.start(ctx("coord-none"), { op: "start" })).output), "no model information: nothing is claimed");
    // included lane, mode auto: the run starts, the report warns loudly
    const paidCoordinator = make({ tree: mkTree("coord-paid"), coordinator: { providerID: "gateway", modelID: "paid" } });
    const warned = await paidCoordinator.manager.start(ctx("coord-paid"), { op: "start" });
    assert.ok(warned.output.includes("WARNING: the fl-coordinator agent runs on gateway/paid, which is not a guaranteed-free lane (included)"), warned.output);
    assert.match(warned.output, /Set the fl-coordinator agent's model to a free lane/);
    assert.equal(warned.metadata.state, "done");
    // a model with no capability card at all (other provider) is not free either
    const other = make({ tree: mkTree("coord-other"), coordinator: { providerID: "anthropic", modelID: "claude-x" } });
    assert.match((await other.manager.start(ctx("coord-other"), { op: "start" })).output, /no capability card/);
    // Paid models: Never -> refused, nothing created
    const never = make({ tree: mkTree("coord-never"), cfg: baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "never" } } }), coordinator: { providerID: "gateway", modelID: "paid" } });
    const refused = await never.manager.start(ctx("coord-never"), { op: "start" });
    assert.equal(refused.metadata.code, "COORDINATOR_NOT_FREE", refused.output);
    assert.equal(never.created.length, 0, "no child session was created");
    assert.match(refused.output, /Paid models is Never/);
    // Never with a free coordinator still runs
    const neverFree = make({ tree: mkTree("coord-never-free"), cfg: baseConfig({ generation: { ...baseConfig().generation, escalation: { mode: "never" } } }), coordinator: { providerID: "gateway", modelID: "plan" } });
    assert.equal((await neverFree.manager.start(ctx("coord-never-free"), { op: "start" })).metadata.state, "done");
  }
  console.log("all restrictive-settings tests passed");
} finally {
  for (const manager of managers) await manager.dispose();
  rmSync(root, { recursive: true, force: true });
}
