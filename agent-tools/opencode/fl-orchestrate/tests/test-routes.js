// fl-orchestrate tests: route normalization (the one route table per role). Offline; exits 1 on failure.
import * as routesModule from "../routes.js";
import { normalizeModelFamily, normalizeRoutes, searchLanes, stageCandidates, tierDifficulty } from "../routes.js";
import { resolveModelRoutes } from "../model-routes.js";
import { directLaneName } from "../route-migration.js";
import { RunManager } from "../runner.js";

let failed = 0;
function ok(value, name) {
  if (value) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}
const lanes = (list) => list.map((r) => r.lane);
const j = JSON.stringify;

// route table: free list, paid columns, alternates
{
  const table = { generation: { roleRoutes: { implementer: { free: [{ lane: "code" }, { lane: "code2" }], priced: { lane: "premiumCode" } } },
    roleAlternates: { implementer: ["alt1", "alt2"] } } };
  const cards = { premiumCode: { priceClass: "premium" } };
  const routes = normalizeRoutes(table, { cards });
  const stage = { role: "implementer", recommended_lane: "rec" };
  ok(j(lanes(stageCandidates(routes, stage, "free", cards))) === j(["code", "code2", "alt1", "alt2"]),
    "free: the list in order, then alternates (recommended only when the role has no free route)");
  ok(j(lanes(stageCandidates(routes, stage, "premium", cards))) === j(["premiumCode", "alt1", "alt2"]), "premium: the paid column then alternates");
  ok(j(lanes(routes.implementer.priced)) === j(["premiumCode"]) && routes.implementer.included.length === 0, "priced column holds its route");
  const noCfg = normalizeRoutes({ generation: { roleAlternates: { implementer: ["alt1"] } } }, { cards });
  ok(j(lanes(stageCandidates(noCfg, stage, "free", cards))) === j(["rec", "alt1"]), "no free list: recommended then alternates");
  ok(j(lanes(stageCandidates(noCfg, stage, "premium", cards))) === j(["rec", "alt1"]), "no paid route: recommended is the legacy premium fallback");
  ok(j(lanes(stageCandidates({}, stage, "free", cards))) === j(["rec"]), "role without any config still yields recommended");
  ok(!lanes(stageCandidates(routes, stage, "free", cards)).includes("rec"), "a role with free routes never gets the recommended lane");
}

// recommended -> -free variant
{
  const routes = normalizeRoutes({}, {});
  const stage = { role: "implementer", recommended_lane: "code" };
  ok(j(lanes(stageCandidates(routes, stage, "free", { "code-free": {} }))) === j(["code-free"]), "recommended code becomes code-free when that card exists");
  ok(j(lanes(stageCandidates(routes, stage, "free", { code: {} }))) === j(["code"]), "recommended stays base lane without a -free card");
}

// base -> -free variant for every candidate in the free band
{
  const cfg = { generation: { roleRoutes: { implementer: { free: [{ lane: "code" }], priced: { lane: "strong" } } }, roleAlternates: { implementer: ["fast"] } } };
  const cards = { code: { band: "priced", priceClass: "premium" }, "code-free": { band: "free", priceClass: "free" },
    strong: { band: "priced", priceClass: "premium" }, fast: { band: "priced", priceClass: "premium" }, "fast-free": { band: "free", priceClass: "free" } };
  const routes = normalizeRoutes(cfg, { cards });
  const stage = { role: "implementer" };
  const free = stageCandidates(routes, stage, "free", cards);
  ok(j(lanes(free)) === j(["code-free", "fast-free"]), "free band uses code-free and fast-free instead of priced bases");
  ok(free[0].source === "roleRoutes+free_variant", "source records +free_variant");
  ok(j(lanes(stageCandidates(routes, stage, "priced", cards))) === j(["strong", "fast"]), "paid band untouched");
  const mixedCards = { code: { band: "free", priceClass: "free" }, "code-free": { band: "free", priceClass: "free" } };
  ok(j(lanes(stageCandidates(routes, stage, "free", mixedCards))) === j(["code", "code-free", "fast"]), "already-free base kept, variant follows");
  ok(j(lanes(stageCandidates(routes, stage, "free", {}))) === j(["code", "fast"]), "no variant cards -> as configured");
}

// Difficulty comes from the Assessment's stage.difficulty only: it picks the tier of a paid route, never a free lane.
{
  const card = (band) => ({ band, priceClass: band === "free" ? "free" : "premium" });
  const cards = { code: card("free"), "fast-free": card("free"), "strong-free": card("free"), strong: card("priced"), dflt: card("priced") };
  const routes = normalizeRoutes({ generation: { roleRoutes: { implementer: { free: [{ lane: "code" }], priced: { default: { lane: "dflt" }, heavy: { lane: "strong" } } } } } }, { cards });
  const get = (stage, band) => lanes(stageCandidates(routes, { role: "implementer", ...stage }, band, cards));
  ok(j(get({ difficulty: "heavy" }, "free")) === j(["code"]), "free band: exactly the free list whatever the difficulty (no light/heavy lane tables)");
  ok(j(get({ difficulty: "light" }, "free")) === j(["code"]), "free band: light changes nothing either");
  ok(j(get({ difficulty: "heavy" }, "priced")) === j(["strong", "dflt"]), "heavy stage: the heavy tier first, default as same-band fallback");
  ok(j(get({ difficulty: "normal" }, "priced")) === j(["dflt", "strong"]), "normal stage: default first");
  ok(j(get({ difficulty: "light" }, "priced")) === j(["dflt", "strong"]), "light counts as normal for the paid tier");
  ok(j(get({}, "priced")) === j(["dflt", "strong"]), "missing difficulty counts as normal (no local analysis fallback)");
  ok(j(get({ difficulty: "bogus" }, "priced")) === j(["dflt", "strong"]), "unknown difficulty counts as normal");
  ok(tierDifficulty({ difficulty: "heavy" }) === "heavy" && tierDifficulty({}) === "normal" && tierDifficulty(null) === "normal", "tierDifficulty: heavy or normal only");
  ok(!("stageDifficulty" in routesModule) && !("DEFAULT_DIFFICULTY_LANES" in routesModule), "the local difficulty rule and the default lane table are gone");
  const heavyVariant = normalizeRoutes({ generation: { roleRoutes: { implementer: { priced: { default: { lane: "dflt", variant: "low" }, heavy: { lane: "dflt", variant: "high" } } } } } }, { cards });
  const heavyList = stageCandidates(heavyVariant, { role: "implementer", difficulty: "heavy" }, "priced", cards);
  ok(heavyList.length === 1 && heavyList[0].variant === "high", "a heavy stage takes the heavy tier's variant on the same lane");
  ok(stageCandidates(heavyVariant, { role: "implementer", difficulty: "normal" }, "priced", cards)[0].variant === "low", "a normal stage takes the default route's variant");
}

// de-duplication and direct routes
{
  const config = { generation: {
    roleRoutes: { implementer: { free: [{ lane: "routed-free" }, { providerID: "p", modelID: "m" }, { lane: "routed-free" }], priced: { lane: "routed-paid" } } },
  } };
  const routes = normalizeRoutes(config, {});
  ok(j(routes.implementer.free) === j([{ lane: "routed-free", source: "roleRoutes" }, { lane: directLaneName("implementer", "free", "default", 1), source: "roleRoutes" }]),
    "free: list order kept, the same lane is not listed twice, a direct model gets its index lane");
  ok(j(routes.implementer.priced) === j([{ lane: "routed-paid", source: "roleRoutes" }]), "priced: the column's route");
  ok(j(normalizeRoutes(config, {})) === j(routes), "deterministic");
  const r3 = normalizeRoutes({ generation: { roleRoutes: { planner: { free: [{ lane: "same" }] } }, roleAlternates: { planner: ["same", "same", "b"] } } }, {});
  ok(lanes(r3.planner.free).length === 1, "no duplicate lanes within a band");
  ok(j(lanes(stageCandidates(r3, { role: "planner" }, "free", {}))) === j(["same", "b"]), "alternates de-duplicated against routes");
  const v = normalizeRoutes({ generation: { roleRoutes: { planner: { free: [{ lane: "x", variant: "high" }] } } } }, {});
  ok(v.planner.free[0].variant === "high", "route.variant is carried into the candidates");
  // legacy keys are not read at runtime: only the loader migrates them
  const legacy = normalizeRoutes({ generation: { roleLanes: { planner: "old" }, roleModels: { planner: { free: { providerID: "p", modelID: "m" } } } } }, {});
  ok(!legacy.planner, "roleLanes / roleModels are not read by the route normalization");
}

// direct routes: the column is the band, a pending paidRoleLanes takes its band from the card
{
  const models = [{ id: "m", providerID: "sub", enabled: true, cost: [{ input: 1, output: 1 }], capabilities: { tools: true }, limit: { context: 32000, output: 4096 } }];
  const config = { generation: { roleRoutes: { implementer: { included: { providerID: "sub", modelID: "m" } } } } };
  const resolved = resolveModelRoutes(config, models);
  const routes = normalizeRoutes(resolved.config, { cards: resolved.directCapabilities });
  const lane = directLaneName("implementer", "included");
  ok(j(lanes(routes.implementer.included)) === j([lane]) && routes.implementer.priced.length === 0, "a direct model in the included column is dispatched as the included lane");
  ok(resolved.directCapabilities[lane].band === "included", "direct lane card carries the included band");
  ok(resolved.config.generation.lanes[lane] === "m" && resolved.config.generation.laneProviders[lane] === "sub", "the direct lane maps to the model and its provider");
  const inc = normalizeRoutes({ generation: { paidRoleLanes: { r: "sub1", reviewer: "unknown" } } }, { cards: { sub1: { priceClass: "premium", band: "included" } } });
  ok(j(lanes(inc.r.included)) === j(["sub1"]) && j(lanes(inc.reviewer.priced)) === j(["unknown"]), "a pending paidRoleLanes: band from the card; no card -> priced");
  const free = normalizeRoutes({ generation: { paidRoleLanes: { r: "freecard" } } }, { cards: { freecard: { priceClass: "free" } } });
  ok(j(lanes(free.r.priced)) === j(["freecard"]) && free.r.free.length === 0, "paid lane whose card is free stays priced (admission rejects it)");
  const mgr = new RunManager({ store: false, config: resolved.config, directCapabilities: resolved.directCapabilities });
  ok(mgr._selectLane({ role: "implementer", recommended_lane: "x" }, { ok: false }, null, "premium")?.lane === lane, "runner selects the roleRoutes lane for premium");
  ok(mgr._selectLane({ role: "implementer", recommended_lane: "x" }, { ok: false }, null, "free") === null, "runner finds no free lane there");
}

// P2-7 capability-driven search, P2-10 text-only floor, normalizeModelFamily [P2-8]
{
  const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 16384, outputTokens: 4096, ...extra });
  const lanesMap = { plan: "plan", "vision-free": "v1", "vision-big": "v2", "vision-inc": "v3", "vision-fb2": "v4", "acct:vision": "v5" };
  const mgr = new RunManager({ store: false, config: { generation: { lanes: lanesMap, roleRoutes: { planner: { free: [{ lane: "plan" }] } } } } });
  const cards = {
    plan: card(),
    "vision-free": card({ contextTokens: 32768, capabilities: ["vision"] }),
    "vision-big": card({ contextTokens: 200000, capabilities: ["vision"] }),
    "vision-inc": card({ priceClass: "premium", band: "included", contextTokens: 400000, capabilities: ["vision"] }),
    "vision-fb2": card({ contextTokens: 900000, capabilities: ["vision"] }),
    "acct:vision": card({ contextTokens: 900000, capabilities: ["vision"] }),
    unregistered: card({ contextTokens: 900000, capabilities: ["vision"] }),
  };
  const snap = { ok: true, lanes: cards };
  const stage = { role: "planner", recommended_lane: "plan", required_capabilities: ["vision"] };
  const sel = mgr._selectLane(stage, snap, null, "free");
  ok(sel?.lane === "vision-free" && sel.source === "capability_search", "P2-7: vision stage finds registered vision-free not named in config (-free preferred, same band)");
  ok(mgr._selectLane(stage, snap, null, "included")?.lane === "vision-inc", "P2-7: search stays inside the requested band");
  ok(mgr._selectLane(stage, { ok: true, lanes: { ...cards, "vision-free": card({ capabilities: [] }), "vision-big": card({ capabilities: [] }) } }, null, "free") === null,
    "P2-7: never crosses bands, never a public name, -fbN step or unregistered lane");
  ok(mgr._selectLane({ ...stage, required_capabilities: [] }, { ok: true, lanes: { ...cards, plan: card({ toolCall: false }) } }, null, "free") === null,
    "P2-7: no search without required capabilities or a context need (behaviour as before)");
  ok(mgr._selectLane({ role: "planner", recommended_lane: "plan" }, snap, null, "free", { skip: ["plan"], minContext: 16384 })?.lane === "vision-free",
    "P2-7: a larger-context need searches the band (context desc after -free preference)");
  ok(mgr._selectLane(stage, snap, null, "free", { skip: ["vision-free"] })?.lane === "vision-big", "P2-7: skipped lane passed over, next by context");
  ok(searchLanes({ b: card({ contextTokens: 5 }), a: card({ contextTokens: 5 }), c: card({ contextTokens: 9 }) }, () => true, "free").join() === "c,a,b",
    "P2-7: order is contextTokens desc then name");
  ok(normalizeModelFamily("OpenRouter/Qwen3-Coder:free") === "qwen3-coder" && normalizeModelFamily("x/y-free") === "y" && normalizeModelFamily(5) === null,
    "P2-8: direct model family is lower-case, unprefixed, without :free / -free");

  // P2-10: text-only reporter may use a no-tools lane; implementer may not
  const fast = { "fast-free": card({ toolCall: false }) };
  const m2 = new RunManager({ store: false, config: { generation: { lanes: { "fast-free": "f" }, roleRoutes: { reporter: { free: [{ lane: "fast-free" }] }, implementer: { free: [{ lane: "fast-free" }] } } } } });
  ok(m2._selectLane({ role: "reporter", recommended_lane: "x" }, { ok: true, lanes: fast }, null, "free")?.lane === "fast-free", "P2-10: reporter may use a lane without toolCall");
  ok(m2._selectLane({ role: "implementer", recommended_lane: "x" }, { ok: true, lanes: fast }, null, "free") === null, "P2-10: implementer may not");
  ok(m2._selectLane({ role: "reporter", recommended_lane: "x" }, { ok: true, lanes: { "fast-free": card({ toolCall: false, contextTokens: 4096 }) } }, null, "free") === null,
    "P2-10: context floor still applies to text-only roles");
}

// Technical failure: the next route of the SAME band (the next free-list entry), never a dearer band
{
  const cards = { a: { priceClass: "free", toolCall: true, contextTokens: 16384, outputTokens: 4096 }, b: { priceClass: "free", toolCall: true, contextTokens: 16384, outputTokens: 4096 } };
  const mgr = new RunManager({ store: false, config: { generation: { lanes: { a: "a", b: "b" }, roleRoutes: { implementer: { free: [{ lane: "a" }, { lane: "b" }] } } } } });
  ok(mgr._selectLane({ role: "implementer" }, { ok: true, lanes: cards }, "a", "free")?.lane === "b", "technical failure of the first free route goes to the next free-list entry");
}

// Reports name the model (provider/model), never the internal direct-route alias; admission names the real cause
{
  const models = [{ id: "tiny", providerID: "openrouter", enabled: true, cost: [{ input: 0, output: 0 }], capabilities: { tools: true }, limit: { context: 32768, output: 4096 } }];
  const resolved = resolveModelRoutes({ generation: { roleRoutes: { planner: { free: [{ providerID: "openrouter", modelID: "tiny" }, { lane: "fast-free" }], priced: { providerID: "openrouter", modelID: "tiny" } } } } }, models);
  const mgr = new RunManager({ store: false, config: resolved.config, directCapabilities: resolved.directCapabilities });
  const direct = directLaneName("planner", "free");
  ok(mgr._routeName(direct) === "openrouter/tiny" && mgr._routeName(directLaneName("planner", "priced")) === "openrouter/tiny", "route name of a direct model is provider/model");
  ok(mgr._routeName("fast-free") === "fast-free" && mgr._routeName(null) === "?", "route name of a gateway lane is the lane; missing -> ?");
  const snap = { ok: true, lanes: { "fast-free": { priceClass: "free", toolCall: true, contextTokens: 4096, outputTokens: 4096 } } };
  ok(mgr._laneProblem({ role: "planner" }, snap, "fast-free", "free")?.includes("not registered"), "lane problem: an unregistered lane is named as such");
  ok(mgr._laneProblem({ role: "planner" }, snap, direct, "free") === null, "lane problem: null for an admissible direct model");
  const noDirect = new RunManager({ store: false, config: { generation: { lanes: { "fast-free": "f" }, roleRoutes: { planner: { free: [{ lane: "fast-free" }] } } } } });
  ok(/below the \d+ minimum/.test(noDirect._laneProblem({ role: "planner" }, snap, "fast-free", "free") ?? ""), "lane problem: the context floor, in words");
  const run = { stages: [{ id: "s1", role: "planner", recommended_lane: "plan", errors: [] }], diagnostics: [] };
  noDirect.snapshot = { schemaVersion: 1, gatewayOrigin: "x", generatedAt: new Date().toISOString(), lanes: snap.lanes };
  noDirect.now = () => Date.now();
  const admitted = noDirect._admitAll(run);
  ok(!admitted.ok && /no free route can run it - fast-free: context 4096 is below the \d+ minimum/.test(admitted.problems[0]), "admission message names the real cause per route, not just 'no verified free lane'");
  const none = new RunManager({ store: false, config: { generation: {} } });
  none.snapshot = noDirect.snapshot;
  const emptyRun = { stages: [{ id: "s1", role: "planner", errors: [] }], diagnostics: [] };
  ok(/no free route is configured for the role/.test(none._admitAll(emptyRun).problems[0]), "admission message when nothing is configured and nothing recommended");
}

if (failed) { console.error(`\n${failed} route test(s) FAILED`); process.exit(1); }
console.log("\nall route tests passed");
