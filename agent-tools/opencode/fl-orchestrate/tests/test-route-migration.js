// fl-orchestrate tests: one-time migration of the removed routing keys into generation.roleRoutes. Offline.
import assert from "node:assert/strict";
import { drainConfigNotes, normalizeLegacyConfig, validateConfig } from "../contracts.js";
import { directLaneName, migrateLegacyRoutes, routeLabel, routeLaneNames } from "../route-migration.js";
import { mergeSettingsProfile } from "../settings.js";

const j = JSON.stringify;
const M = (generation, bandOf) => migrateLegacyRoutes(generation, bandOf ? { bandOf } : {});
const priced = () => "priced";

// roleLanes -> free list
{
  const out = M({ roleLanes: { planner: "plan", reviewer: "review" } }).generation;
  assert.deepEqual(out.roleRoutes.planner.free, [{ lane: "plan" }]);
  assert.deepEqual(out.roleRoutes.reviewer.free, [{ lane: "review" }]);
  assert.ok(!("roleLanes" in out), "the legacy key is gone from the result");
}

// roleModels: free -> first entry of the free list (before roleLanes); premium -> column of providerBands, default priced
{
  const out = M({
    roleModels: { planner: { free: { providerID: "p", modelID: "f" }, premium: { providerID: "p", modelID: "x", variant: "high" } },
      reviewer: { premium: { providerID: "sub", modelID: "y" } } },
    roleLanes: { planner: "plan" },
    providerBands: { sub: "included" },
  }).generation;
  assert.deepEqual(out.roleRoutes.planner.free, [{ providerID: "p", modelID: "f" }, { lane: "plan" }]);
  assert.deepEqual(out.roleRoutes.planner.priced, { providerID: "p", modelID: "x", variant: "high" }, "premium without a provider band is priced");
  assert.deepEqual(out.roleRoutes.reviewer.included, { providerID: "sub", modelID: "y" }, "premium follows providerBands");
  assert.ok(!("roleModels" in out) && !("providerBands" in out));
}

// paidRoleLanes: band from the card; without the cards it stays pending (and so does the lane's variant key)
{
  const g = { paidRoleLanes: { planner: "inc", reviewer: "unknown" }, laneVariants: { inc: "high" } };
  const pending = M(g);
  assert.equal(pending.generation, g, "without card knowledge nothing changes");
  const out = M(g, (lane) => (lane === "inc" ? "included" : null)).generation;
  assert.deepEqual(out.roleRoutes.planner.included, { lane: "inc", variant: "high" }, "band from the card, laneVariants lands on the route");
  assert.deepEqual(out.roleRoutes.reviewer.priced, { lane: "unknown" }, "no card -> priced");
  assert.ok(!("paidRoleLanes" in out) && !("laneVariants" in out));
  // a loader pass first (no cards) and the card pass later give the same result as the card pass alone
  const staged = M(normalizeLegacyConfig({ schemaVersion: 1, generation: { ...g, roleLanes: { planner: "plan" } } }).generation, (lane) => (lane === "inc" ? "included" : null)).generation;
  assert.deepEqual(staged.roleRoutes.planner, { free: [{ lane: "plan" }], included: { lane: "inc", variant: "high" } });
  assert.match(drainConfigNotes().join("|"), /roleLanes was migrated/, "the loader pass leaves a one-time note per migrated key");
  assert.ok(routeLaneNames({ paidRoleLanes: { planner: "inc" } }).includes("inc"), "a pending paid lane is still a registered lane");
}

// roleAlternates: appended behind a primary free route, and the key stays as same-band fallbacks
{
  const out = M({ roleLanes: { implementer: "code" }, roleAlternates: { implementer: ["alt1", "code", "alt2"], planner: ["only-alt"] } }).generation;
  assert.deepEqual(out.roleRoutes.implementer.free, [{ lane: "code" }, { lane: "alt1" }, { lane: "alt2" }]);
  assert.deepEqual(out.roleAlternates.implementer, ["alt1", "code", "alt2"], "alternates are kept as technical fallbacks");
  assert.ok(!out.roleRoutes.planner, "a role with alternates only gets no invented free list (the recommended lane stays first)");
}

// laneVariants / variantByDifficulty -> route.variant (+ a heavy variant on paid lane routes)
{
  const out = M({
    roleRoutes: { implementer: { free: [{ lane: "a" }, { providerID: "p", modelID: "m" }], priced: { lane: "b" }, included: { default: { lane: "c" }, heavy: { lane: "d" } } } },
    laneVariants: { a: "max" }, variantByDifficulty: { light: "low", normal: "medium", heavy: "high" },
  }).generation.roleRoutes.implementer;
  assert.deepEqual(out.free, [{ lane: "a", variant: "max" }, { providerID: "p", modelID: "m" }], "explicit laneVariants beats variantByDifficulty; direct models are not touched");
  assert.deepEqual(out.priced, { default: { lane: "b", variant: "medium" }, heavy: { lane: "b", variant: "high" } }, "a paid lane route gets a heavy tier carrying the heavy variant");
  assert.deepEqual(out.included, { default: { lane: "c", variant: "medium" }, heavy: { lane: "d", variant: "high" } });
}

// removed without a route form: providerBands, coordinatorLane, smallLane, difficultyLanes
{
  const out = M({ providerBands: { p: "included" }, coordinatorLane: "plan-free", smallLane: "fast-free", difficultyLanes: { light: { implementer: ["x"] } }, providerId: "g" }).generation;
  assert.deepEqual(Object.keys(out), ["providerId"]);
}

// an explicit roleRoutes slot is never overwritten by a legacy value; an old single free route becomes a list
{
  const out = M({
    roleRoutes: { planner: { free: { lane: "explicit" }, priced: { lane: "own" } } },
    roleLanes: { planner: "legacy" }, paidRoleLanes: { planner: "paid" }, roleAlternates: { planner: ["alt"] },
  }, priced).generation;
  assert.deepEqual(out.roleRoutes.planner, { free: [{ lane: "explicit" }], priced: { lane: "own" } });
  assert.deepEqual(M({ roleRoutes: { planner: { free: { default: { lane: "a" }, heavy: { lane: "b" } } } } }).generation.roleRoutes.planner.free, [{ lane: "a" }, { lane: "b" }], "a tiered free route becomes a list");
}

// idempotent: migrating the result again changes nothing (same object, no notes)
{
  const first = M({
    roleModels: { planner: { free: { providerID: "p", modelID: "f" }, premium: { providerID: "p", modelID: "x" } } },
    roleLanes: { planner: "plan" }, paidRoleLanes: { reviewer: "inc" }, roleAlternates: { planner: ["alt"] },
    laneVariants: { plan: "low" }, providerBands: { p: "included" },
  }, () => "included");
  const again = M(first.generation, () => "included");
  assert.equal(again.generation, first.generation, "second pass returns the very same object");
  assert.deepEqual(again.notes, []);
  const viaLoader = normalizeLegacyConfig({ schemaVersion: 1, generation: first.generation });
  assert.equal(viaLoader.generation, first.generation, "the loader leaves a migrated config alone");
}

// the loader: notes once per process, merged profile + options, validation of the result
{
  drainConfigNotes();
  const base = { schemaVersion: 1, enabled: true, generation: { providerId: "free-llm", roleLanes: { planner: "plan" }, providerBands: { p: "included" }, difficultyLanes: { light: {} } } };
  const merged = mergeSettingsProfile(base, { schemaVersion: 1, generation: { roleLanes: { reviewer: "review", planner: null } } });
  assert.deepEqual(merged.generation.roleRoutes, { reviewer: { free: [{ lane: "review" }] } }, "profile null deletes the base lane before the migration");
  assert.ok(validateConfig(merged).ok, "the migrated config validates");
  const notes = drainConfigNotes().join("|");
  assert.match(notes, /providerBands is ignored/);
  assert.match(notes, /difficultyLanes was dropped/);
  mergeSettingsProfile(base, null);
  assert.deepEqual(drainConfigNotes(), [], "each note appears once per process");
}

// directLaneName / routeLabel
{
  assert.equal(directLaneName("planner", "free"), "direct-route-free-planner");
  assert.equal(directLaneName("planner", "free", "default", 2), "direct-route-free-planner-3");
  assert.equal(directLaneName("planner", "included"), "direct-route-included-planner");
  assert.equal(directLaneName("planner", "priced", "heavy"), "direct-route-priced-planner-heavy");
  assert.equal(routeLabel({ providerID: "openai", modelID: "gpt-5" }), "openai/gpt-5");
  assert.equal(routeLabel({ providerID: "openai", modelID: "gpt-5", variant: "high" }), "openai/gpt-5#high");
  assert.equal(routeLabel({ lane: "fast-free" }), "fast-free");
  assert.equal(routeLabel(null), null);
  assert.equal(j(routeLaneNames({ roleRoutes: { a: { free: [{ lane: "x" }, { providerID: "p", modelID: "m" }], priced: { default: { lane: "y" }, heavy: { lane: "z" } } } } })), j(["x", "y", "z"]));
}

// what cannot be migrated is reported, never dropped silently
{
  const res = M({
    roleModels: { planner: { premium: { providerID: "p", modelID: "lost" } } },
    roleRoutes: { planner: { priced: { providerID: "p", modelID: "kept" } } },
  });
  assert.deepEqual(res.generation.roleRoutes.planner.priced, { providerID: "p", modelID: "kept" }, "an explicit paid column wins");
  assert.ok(res.notes.some(([, text]) => text.startsWith("dropped: p/lost (column already set")), j(res.notes));
  const lane = M({ paidRoleLanes: { reviewer: "paid-lane" }, roleRoutes: { reviewer: { priced: { lane: "other" } } } }, priced);
  assert.ok(lane.notes.some(([, text]) => text.startsWith("dropped: paid-lane (column already set")), j(lane.notes));
  const light = M({ roleRoutes: { planner: { free: { default: { lane: "plan" }, heavy: { lane: "big" }, light: { lane: "tiny" } } } } });
  assert.deepEqual(light.generation.roleRoutes.planner.free, [{ lane: "plan" }, { lane: "big" }]);
  assert.ok(light.notes.some(([, text]) => text.startsWith("dropped: tiny (the free list of planner has no light tier")), j(light.notes));
  const models = M({ roleModels: { planner: { free: { default: { lane: "a" }, light: { lane: "b" } } } } });
  assert.ok(models.notes.some(([, text]) => text.startsWith("dropped: b ")), "a tiered legacy free route reports its dropped light entry");
}

console.log("all route migration tests passed");
