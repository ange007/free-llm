import assert from "node:assert/strict";
import { authorizedModels, gatewayModels, laneModelEntry, readGatewayAccess, resolveGatewayLanes } from "../gateway-lanes.js";
import { RunManager } from "../runner.js";
const good = { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 };
const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(), lanes: {
  work: good, extra: good, small: { ...good, contextTokens: 6000 }, unknown: { ...good, toolCall: false, outputTokens: 0 },
} };
const config = { schemaVersion: 1, generation: { providerId: "gateway", lanes: { work: "work", custom: "extra" } } };
const result = resolveGatewayLanes(config, snapshot);
assert.equal(result.config.generation.lanes.extra, "extra", "discovery adds lanes absent from the installed config");
assert.equal(result.snapshot.lanes.custom, good, "configured alias uses capabilities of its actual gateway target");
assert.equal(result.lanes.extra.usable, true);
const manager = new RunManager({ store: false, config: result.config, capabilitySnapshot: result.snapshot });
assert.equal(manager._selectLane({ role: "scout", recommended_lane: "extra" }, manager._checkedSnapshot()).model, "extra");
assert.deepEqual(result.lanes.small.reasons, ["context_insufficient"]);
assert.deepEqual(result.lanes.unknown.reasons, ["tools_unverified", "output_insufficient"]);
const stale = resolveGatewayLanes(config, { ...snapshot, generatedAt: "2000-01-01T00:00:00Z" });
assert.deepEqual(Object.keys(stale.config.generation.lanes).sort(), ["custom", "work"]);
assert.deepEqual(stale.lanes.work.reasons, ["snapshot_unavailable"]);
const template = { id: "work", modelID: "work", providerID: "gateway", settings: { baseURL: "http://127.0.0.1/v1" },
  capabilities: { tools: true }, limit: { context: 32000, output: 4096 }, variants: [] };
const discovered = gatewayModels([template], snapshot);
assert.equal(discovered.find((m) => m.id === "extra").modelID, "extra");
assert.equal(discovered.find((m) => m.id === "extra").settings, template.settings);
assert.equal(discovered.find((m) => m.id === "unknown"), undefined, "below-floor lanes are not registered for the managed path");
assert.equal(discovered.find((m) => m.id === "small"), undefined);
assert.equal(discovered.find((m) => m.id === "work"), template);
assert.equal(discovered.length, 2);
const permitted = resolveGatewayLanes(config, snapshot, Date.now(), new Set(["work"]));
assert.equal(permitted.config.generation.lanes.extra, undefined);
assert.deepEqual(permitted.lanes.extra.reasons, ["access_denied"]);
assert.equal(permitted.lanes.work.usable, true);
const unverified = resolveGatewayLanes(config, snapshot, Date.now(), null);
assert.deepEqual(unverified.lanes.work.reasons, ["access_unverified"]);
const allowed = await readGatewayAccess([{ ...template, settings: { baseURL: "http://127.0.0.1:4000/v1", apiKey: "fixture" } }], "gateway", async (url, input) => {
  assert.equal(url.pathname, "/v1/models");
  assert.equal(input.headers.Authorization, "Bearer fixture");
  assert.equal(input.redirect, "error");
  return Response.json({ data: [{ id: "work" }] });
});
assert.deepEqual([...allowed], ["work"]);
assert.equal(await readGatewayAccess([], "gateway"), null);
assert.deepEqual(authorizedModels([{ id: "allowed", providerID: "gateway" }, { id: "denied", providerID: "gateway" },
  { id: "native", providerID: "other" }], "gateway", new Set(["allowed"])).map((model) => model.id), ["allowed", "native"]);
{
  const base = { toolCall: true, contextTokens: 32000, outputTokens: 4096 };
  const snap = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(), lanes: {
    legacyPaid: { ...base, priceClass: "premium" }, inc: { ...base, band: "included" }, priced: { ...base, band: "priced", priceClass: "premium" },
    mixed: { ...base, priceClass: "mixed" }, contradict: { ...base, band: "free", priceClass: "mixed" },
  } };
  const r = resolveGatewayLanes({ schemaVersion: 1, generation: { lanes: {} } }, snap);
  assert.equal(r.lanes.legacyPaid.usable, true);
  assert.equal(r.lanes.inc.usable, true);
  assert.equal(r.lanes.priced.usable, true);
  assert.deepEqual(r.lanes.mixed.reasons, ["price_unverified"]);
  assert.deepEqual(r.lanes.contradict.reasons, ["price_unverified"]);
  const g = gatewayModels([template], snap);
  for (const id of ["legacyPaid", "inc", "priced"]) assert.deepEqual(g.find((m) => m.id === id).cost, [], id + " is not zero cost");
  for (const id of ["mixed", "contradict"]) assert.equal(g.find((m) => m.id === id), undefined, id + " has no verifiable band");
  assert.equal(gatewayModels([template], { lanes: { f: { ...base, band: "free" } } }).find((m) => m.id === "f").cost[0].input, 0);
}
{
  const base = { toolCall: true, contextTokens: 32000, outputTokens: 4096, priceClass: "free" };
  // user-declared lane without limit gets the card's guaranteed minimum; explicit user values are never overwritten
  assert.deepEqual(laneModelEntry("work", base, { name: "Mine" }).limit, { context: 32000, output: 4096 });
  assert.equal(laneModelEntry("work", base, { name: "Mine" }).name, "Mine");
  const kept = laneModelEntry("work", base, { limit: { context: 1000000 } });
  assert.deepEqual(kept.limit, { context: 1000000, output: 4096 }, "user limit.context is kept even if larger");
  assert.equal(laneModelEntry("work", base, { limit: { context: 9000, output: 100 } }).limit.context, 9000, "not lowered either");
  assert.equal(laneModelEntry("work", base, { tool_call: false }).tool_call, false, "explicit user field wins");
  // eligibility
  assert.equal(laneModelEntry("w", { ...base, contextTokens: 0 }), null);
  assert.equal(laneModelEntry("w", { ...base, contextTokens: 8191 }), null);
  assert.equal(laneModelEntry("w", { ...base, outputTokens: 2047 }), null);
  assert.equal(laneModelEntry("w", { ...base, toolCall: false }), null);
  assert.equal(laneModelEntry("w", { ...base, priceClass: "mixed" }), null);
  assert.ok(laneModelEntry("w", { ...base, contextTokens: 8192, outputTokens: 2048 }));
  assert.equal(laneModelEntry("acct:model", base), null, "public names are never registered");
  assert.equal(laneModelEntry("code-fb6", base), null, "fallback steps are never registered");
  // capabilities and cost
  assert.equal(laneModelEntry("w", { ...base, capabilities: ["advanced_reasoning"] }).reasoning, true);
  assert.equal(laneModelEntry("w", base).reasoning, undefined);
  assert.deepEqual(laneModelEntry("w", { ...base, capabilities: ["vision"] }).modalities, { input: ["text", "image"], output: ["text"] });
  assert.equal(laneModelEntry("w", base).modalities, undefined);
  assert.deepEqual(laneModelEntry("w", base).cost, { input: 0, output: 0, cache_read: 0, cache_write: 0 });
  assert.equal(laneModelEntry("w", { ...base, priceClass: "premium" }).cost, undefined);
  assert.equal(laneModelEntry("w", { ...base, band: "included", priceClass: undefined }).cost, undefined);
  // runtime (V2) registration derives from the same eligibility and limits
  const tpl = { id: "t", modelID: "t", capabilities: { tools: true }, limit: { context: 1, output: 1 }, variants: [] };
  const v2 = gatewayModels([tpl], { lanes: { a: { ...base, capabilities: ["advanced_reasoning"] }, "x:y": base, "a-fb2": base, tiny: { ...base, contextTokens: 0 } } });
  assert.deepEqual(v2.map((m) => m.id), ["t", "a"]);
  assert.deepEqual(v2[1].limit, laneModelEntry("a", base).limit);
  assert.equal(v2[1].capabilities.reasoning, true);
  const patched = gatewayModels([{ ...tpl, id: "u", limit: undefined }], { lanes: { u: base } }).find((m) => m.id === "u");
  assert.deepEqual(patched.limit, { context: 32000, output: 4096 }, "V2 user-declared lane without limit gets limit");
  const own = { ...tpl, id: "u", limit: { context: 50000, output: 5000 } };
  assert.equal(gatewayModels([own], { lanes: { u: base } })[0], own, "V2 keeps user limit untouched");
}
console.log("all discovered lanes resolve at runtime; unavailable lanes retain reasons; provider models inherit transport");
