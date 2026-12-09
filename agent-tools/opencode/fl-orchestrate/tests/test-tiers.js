// fl-orchestrate tests: difficulty tiers of paid routes (default / heavy) and plan detail by difficulty. Offline.
import assert from "node:assert/strict";
import { validateConfig } from "../contracts.js";
import { normalizeRoutes, stageCandidates, tierDifficulty } from "../routes.js";
import { resolveModelRoutes } from "../model-routes.js";
import { RunManager, planDetailInstruction } from "../runner.js";
import { applyRoutingEdits, loadRoleColumns } from "../gui-profile.js";

const lanes = (list) => list.map((r) => r.lane);
const R = (modelID, variant) => ({ providerID: "p", modelID, ...(variant ? { variant } : {}) });
const model = (id) => ({ id, providerID: "p", enabled: true, variants: [{ id: "high" }], cost: [{ input: 1, output: 2 }],
  capabilities: { tools: true }, limit: { context: 32000, output: 4096 } });

// ---- validation ----
const cfg = (roleRoutes) => ({ schemaVersion: 1, generation: { providerId: "g", roleRoutes } });
{
  assert.ok(validateConfig(cfg({ implementer: { priced: R("m") } })).ok, "single route unchanged");
  assert.ok(validateConfig(cfg({ implementer: { priced: { default: R("m"), heavy: R("big", "high") } } })).ok, "{default, heavy} accepted");
  assert.ok(validateConfig(cfg({ implementer: { priced: { default: { lane: "x" }, heavy: { lane: "y" } } } })).ok, "lane routes inside tiers accepted");
  for (const role of ["implementer", "planner"]) {
    const r = validateConfig(cfg({ [role]: { priced: { default: R("m"), light: R("small") } } }));
    assert.ok(!r.ok && r.errors.some((e) => /no light tier/.test(e)), `light rejected for ${role}`);
  }
  assert.ok(!validateConfig(cfg({ planner: { priced: { heavy: R("big") } } })).ok, "default is required");
  assert.ok(!validateConfig(cfg({ planner: { priced: { default: R("m"), heavy: { providerID: "p" } } } })).ok, "bad inner route rejected");
  assert.ok(!validateConfig(cfg({ planner: { priced: { default: R("m"), extra: R("m") } } })).ok, "unknown key rejected");
  assert.ok(validateConfig({ schemaVersion: 1, generation: { providerId: "g", planDetailByDifficulty: false } }).ok, "planDetailByDifficulty boolean");
  assert.ok(!validateConfig({ schemaVersion: 1, generation: { providerId: "g", planDetailByDifficulty: "no" } }).ok, "planDetailByDifficulty must be boolean");
}

// ---- tierDifficulty ----
assert.equal(tierDifficulty({ role: "tester", difficulty: "heavy" }, null), "heavy");
assert.equal(tierDifficulty({ role: "tester", difficulty: "light" }, null), "normal", "light has no paid tier");
assert.equal(tierDifficulty({ role: "debugger" }, { complexity: 4, scope: 2, risk: 1 }), "normal", "no local analysis fallback: a missing stage.difficulty is normal");
assert.equal(tierDifficulty({ role: "debugger" }, { complexity: 1, scope: 1, risk: 5 }), "normal", "high risk alone no longer makes a stage heavy here");
assert.equal(tierDifficulty({ role: "implementer" }), "normal");
assert.equal(tierDifficulty({ role: "implementer", difficulty: "bogus" }), "normal");

// ---- candidates ----
{
  const config = cfg({ implementer: { priced: { default: R("m"), heavy: R("big") }, included: R("inc") } });
  const resolved = resolveModelRoutes(config, [model("m"), model("big"), model("inc")]);
  assert.equal(resolved.config.generation.lanes["direct-route-priced-implementer-heavy"], "big");
  assert.equal(resolved.directCapabilities["direct-route-priced-implementer-heavy"].band, "priced");
  const routes = normalizeRoutes(resolved.config, { cards: resolved.directCapabilities });
  const D = "direct-route-priced-implementer", H = `${D}-heavy`;
  const pick = (stage, band = "priced", analysis = null) => lanes(stageCandidates(routes, { role: "implementer", ...stage }, band, resolved.directCapabilities, { analysis }));
  assert.deepEqual(pick({ difficulty: "heavy" }), [H, D], "heavy: heavy first, default as same-band alternate");
  assert.deepEqual(pick({ difficulty: "normal" }), [D, H], "normal: default first, heavy after");
  assert.deepEqual(pick({ difficulty: "light" }), [D, H], "light uses default");
  assert.deepEqual(pick({}), [D, H], "no difficulty: default");
  assert.deepEqual(pick({ difficulty: "heavy" }, "included"), ["direct-route-included-implementer"], "the other band is not affected by tiers");
  assert.deepEqual(pick({ difficulty: "heavy" }, "premium"), ["direct-route-included-implementer", H, D], "legacy premium: included band first, then priced with its tier order");
  // a tier given as a gateway lane
  const lr = normalizeRoutes(cfg({ implementer: { priced: { default: { lane: "a" }, heavy: { lane: "b" } } } }), {});
  assert.deepEqual(lanes(stageCandidates(lr, { role: "implementer", difficulty: "heavy" }, "priced", {})), ["b", "a"]);
  assert.deepEqual(lanes(stageCandidates(lr, { role: "implementer", difficulty: "normal" }, "priced", {})), ["a", "b"]);
  // single route: shape and result unchanged, no tiers
  const single = normalizeRoutes(cfg({ implementer: { priced: { lane: "a" } } }), {});
  assert.deepEqual(single.implementer.tiers, {});
  assert.deepEqual(lanes(stageCandidates(single, { role: "implementer", difficulty: "heavy" }, "priced", {})), ["a"]);
}

// ---- GUI profile ----
{
  const base = { generation: { roleRoutes: { implementer: { priced: R("m") } } } };
  const effective = { roleRoutes: { implementer: { priced: { default: R("m"), heavy: R("big") } }, planner: { included: R("inc") } } };
  const loaded = loadRoleColumns(effective, ["implementer", "planner"]);
  assert.deepEqual(loaded.columns.implementer.priced, R("m"));
  assert.deepEqual(loaded.columns.implementer["priced:heavy"], R("big"));
  assert.deepEqual(loaded.columns.planner.included, R("inc"));
  const edit = (role, columns) => applyRoutingEdits(structuredClone(base), { columns: { [role]: columns } }, { columns: loaded.columns, legacy: {}, start: {}, roleBands: {}, escalation: {} });
  // unchanged: nothing written
  assert.equal(JSON.stringify(applyRoutingEdits(base, { columns: loaded.columns }, loaded)), JSON.stringify(base));
  // heavy cleared: back to the single-route shape
  assert.deepEqual(edit("implementer", { priced: R("m"), "priced:heavy": null }).generation.roleRoutes.implementer.priced, R("m"));
  // heavy changed
  assert.deepEqual(edit("implementer", { priced: R("m"), "priced:heavy": R("other") }).generation.roleRoutes.implementer.priced, { default: R("m"), heavy: R("other") });
  // only Default on a role that had no tiers: single shape
  const fresh = loadRoleColumns({}, ["tester"]);
  const out = applyRoutingEdits({}, { columns: { tester: { priced: R("m") } } }, { columns: fresh.columns, legacy: {}, start: {}, roleBands: {}, escalation: {} });
  assert.deepEqual(out.generation.roleRoutes.tester.priced, R("m"));
  const out2 = applyRoutingEdits({}, { columns: { tester: { priced: R("m"), "priced:heavy": R("big") } } }, { columns: fresh.columns, legacy: {}, start: {}, roleBands: {}, escalation: {} });
  assert.deepEqual(out2.generation.roleRoutes.tester.priced, { default: R("m"), heavy: R("big") });
  assert.ok(validateConfig({ schemaVersion: 1, generation: { providerId: "g", ...out2.generation } }).ok, "written tiered route validates");
}

// ---- plan detail in the handoff ----
{
  const make = (generation = {}) => new RunManager({ store: false, config: { schemaVersion: 1, generation: { providerId: "g", ...generation } } });
  const run = { runId: "r1", task: "do it", mode: "read", stages: [], answers: [], premium: { checkpoints: [] }, state: "running" };
  const handoff = (m, role, difficulty) => m._handoff(run, { id: "s1", role, purpose: "plan", difficulty }, role, false);
  const m = make();
  for (const role of ["planner", "architect"]) {
    assert.match(handoff(m, role, "normal"), /Plan detail \(normal task\).*affected files.*tests/s);
    assert.match(handoff(m, role, "heavy"), /Plan detail \(heavy task\).*risks.*alternatives.*rollback/s);
    assert.match(handoff(m, role, "light"), /Plan detail \(normal task\)/, "a planner is never light: normal text");
    assert.match(handoff(m, role, undefined), /Plan detail \(normal task\)/);
  }
  assert.doesNotMatch(handoff(m, "implementer", "heavy"), /Plan detail/, "other roles get no plan detail");
  const off = make({ planDetailByDifficulty: false });
  assert.doesNotMatch(handoff(off, "planner", "heavy"), /Plan detail/, "switch off");
  // StageResult schema text unchanged: no new required fields
  assert.match(handoff(m, "planner", "heavy"), /plus "scope": \[\.\.\.\], "steps": \[\.\.\.\], "acceptance": \[\.\.\.\] \(non-empty arrays\)/);
  assert.notEqual(planDetailInstruction("heavy"), planDetailInstruction("normal"));
}
console.log("all tier tests passed");
