import assert from "node:assert/strict";
import { resolveModelRoutes } from "../model-routes.js";
import { modelChoiceKey, parseModelChoiceKey } from "../gui-models.js";
import { RunManager } from "../runner.js";
import { normalizeLegacyConfig } from "../contracts.js";
import { directLaneName } from "../route-migration.js";
const model = { id: "reasoner", providerID: "connected", enabled: true,
  variants: [{ id: "high", settings: { reasoningEffort: "high" } }], cost: [{ input: 1, output: 2 }],
  capabilities: { tools: true }, limit: { context: 32000, output: 4096 } };
const config = { schemaVersion: 1, generation: { providerId: "gateway", roleRoutes: {
  planner: { priced: { providerID: "connected", modelID: "reasoner", variant: "high" } },
} } };
const resolved = resolveModelRoutes(config, [model]);
const lane = directLaneName("planner", "priced");
assert.equal(resolved.config.generation.laneProviders[lane], "connected");
assert.ok(resolved.directCapabilities[lane].capabilities.includes("advanced_reasoning"));
const manager = new RunManager({ store: false, config: resolved.config, directCapabilities: resolved.directCapabilities });
assert.equal(manager._selectLane({ role: "planner", recommended_lane: "plan" }, { ok: false }, null, "premium").model, "reasoner");
assert.equal(manager._variantFor({ role: "planner" }, lane), "high", "the route's own variant is the reasoning effort");
assert.equal(manager._selectLane({ role: "planner", recommended_lane: "plan" }, { ok: false }, null, "free"), null);
assert.throws(() => resolveModelRoutes(config, []), /unavailable/);
assert.throws(() => resolveModelRoutes(config, [{ ...model, variants: [] }]), /variant/);
assert.throws(() => resolveModelRoutes(config, [{ ...model, capabilities: { tools: false } }]), /needs tools/);
const free = { ...config, generation: { roleRoutes: { planner: { free: [{ providerID: "connected", modelID: "reasoner" }] } } } };
assert.throws(() => resolveModelRoutes(free, [model]), /zero/);
assert.equal(resolveModelRoutes(free, [{ ...model, cost: [{ input: 0, output: 0 }] }]).directCapabilities[directLaneName("planner", "free")].priceClass, "free");
// A free list of several direct models: one lane per entry, in list order
{
  const free0 = { ...model, cost: [{ input: 0, output: 0 }] };
  const second = { ...free0, id: "second" };
  const list = { schemaVersion: 1, generation: { providerId: "gateway", roleRoutes: { planner: { free: [
    { providerID: "connected", modelID: "reasoner" }, { lane: "plan" }, { providerID: "connected", modelID: "second" }] } } } };
  const r = resolveModelRoutes(list, [free0, second]);
  assert.deepEqual(Object.keys(r.directCapabilities).sort(), [directLaneName("planner", "free", "default", 0), directLaneName("planner", "free", "default", 2)].sort());
  assert.equal(r.config.generation.lanes[directLaneName("planner", "free", "default", 2)], "second");
}
// A legacy roleModels config migrates (the loader) and then resolves exactly like roleRoutes
{
  const migrated = normalizeLegacyConfig({ schemaVersion: 1, generation: { providerId: "gateway", roleModels: {
    planner: { premium: { providerID: "connected", modelID: "reasoner", variant: "high" } } } } });
  assert.ok(!("roleModels" in migrated.generation));
  const r = resolveModelRoutes(migrated, [model]);
  assert.ok(r.directCapabilities[directLaneName("planner", "priced")], "premium without providerBands lands in the priced column");
}
for (const choice of [["provider", "model"], ["provider", "namespace/model:version"], ["provider", 'model"[x]\name']]) {
  const key = modelChoiceKey(...choice);
  assert.ok(!/["\s[]]/.test(key), "model key must be safe in OpenCode's quoted data-key selector");
  assert.deepEqual(parseModelChoiceKey(key), choice);
}
// The band key (column) of generation.roleRoutes is authoritative for a direct route.
{
  const paidModel = { ...model, cost: [{ input: 1, output: 2 }] };
  const cfg = { schemaVersion: 1, generation: { providerId: "gateway",
    roleRoutes: { planner: { included: { providerID: "connected", modelID: "reasoner" }, priced: { providerID: "connected", modelID: "reasoner" } } } } };
  const r = resolveModelRoutes(cfg, [paidModel]);
  const inc = directLaneName("planner", "included");
  const pri = directLaneName("planner", "priced");
  assert.equal(r.directCapabilities[inc].band, "included");
  assert.equal(r.directCapabilities[pri].band, "priced");
  const manager2 = new RunManager({ store: false, config: r.config, directCapabilities: r.directCapabilities });
  const stage = { role: "planner", recommended_lane: "plan" };
  assert.equal(manager2._selectLane(stage, { ok: false }, null, "priced").lane, pri);
  assert.equal(manager2._selectLane(stage, { ok: false }, null, "included").lane, inc);
}
console.log("all direct model route tests passed");
