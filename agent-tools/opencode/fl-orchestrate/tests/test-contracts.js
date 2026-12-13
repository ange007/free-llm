// fl-orchestrate tests: contracts (envelope, config, snapshot, stage result, JSON, limits).
import { assessmentDocument } from "./assessment-fixture.js";
// Offline. Exits non-zero on first failure.
import {
  ALLOWED,
  parseEnvelope,
  findSecretShapes,
  validateConfig,
  paidAllowed,
  mergeLimits,
  validateCapabilitySnapshot,
  laneCapability,
  laneBand,
  laneMatchesBand,
  validateAssessmentDocument,
  validateStageResult,
  extractFinalJson,
  workspaceIdentity,
  topoSort,
  LIMITS_DEFAULT,
  GENERATION_KEYS,
  PROFILE_GENERATION_KEYS,
  effectiveEscalation,
  effectiveRoleBands,
} from "../contracts.js";

let failed = 0;
function ok(cond, name) {
  if (cond) {
    console.log(`ok - ${name}`);
  } else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}
function eq(a, b, name) {
  ok(JSON.stringify(a) === JSON.stringify(b), `${name} (${JSON.stringify(a)} === ${JSON.stringify(b)})`);
}

// --- parseEnvelope ---
{
  const text = "please do it\n[FL-ORCHESTRATE v1\nop=run\nargs=--write fix the\nsecond line of the task\n]";
  const e = parseEnvelope(text);
  ok(e && e.op === "run", "envelope: op parsed");
  ok(e?.write === true, "envelope: --write detected");
  eq(e?.task, "fix the\nsecond line of the task", "envelope: task text (multi-line, --write stripped)");
}
{
  const e = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 premium result provided\n]");
  ok(e && e.op === "resume" && e.runId === "fl-abc123", "envelope: resume run id");
  eq(e?.args, "premium result provided", "envelope: resume note after the run id");
}
{
  const approve = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 approve 0123456789abcdef\n]");
  eq(approve?.decision, { action: "approve", nonce: "0123456789abcdef" }, "envelope: approve <nonce> parsed as a decision");
  eq(parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 deny 0123456789abcdef\n]")?.decision, { action: "deny", nonce: "0123456789abcdef" }, "envelope: deny <nonce> parsed as a decision");
  ok(parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 approve\n]")?.decision === undefined, "envelope: approve without a nonce is no decision");
  ok(parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 approve 0123456789abcdef and more\n]")?.decision === undefined, "envelope: trailing text is no decision");
  ok(parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-abc123 {\"stageId\":\"s1\"}\n]")?.decision === undefined, "envelope: a StageResult note stays a plain note");
}
{
  ok(parseEnvelope("no envelope here") === null, "envelope: missing marker -> null");
  ok(parseEnvelope("[FL-ORCHESTRATE v1\nop=run\nargs=\n]") === null, "envelope: empty task -> null");
  { const r = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=\n]"); ok(r && r.op === "resume" && r.runId === "" && r.noRunId === true && !r.decision, "envelope: resume without run -> parsed with no id (the manager picks the run)"); }
  const unfilled = parseEnvelope("[FL-ORCHESTRATE v1\nop=run\nargs={{args}}\n]");
  ok(unfilled && unfilled.templateUnfilled === true && unfilled.task === "{{args}}", "envelope: unfulfilled {{args}} template detected");
  ok(parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun={{args}}\n]")?.templateUnfilled === true, "envelope: unfulfilled resume template detected");
  ok(!parseEnvelope("[FL-ORCHESTRATE v1\nop=run\nargs=fix the {{args}} handling\n]")?.templateUnfilled, "envelope: task mentioning a placeholder is not an unfilled template");
}

// --- secret shapes ---
{
  ok(findSecretShapes("hello world").length === 0, "secrets: clean text");
  ok(findSecretShapes("key " + "sk-" + "abcdefghijklmnopqrstuvwx1234 end").length > 0, "secrets: sk- shape");
  ok(findSecretShapes("token ghp_abcdefghijklmnopqrstuv end").length > 0, "secrets: github shape");
  ok(findSecretShapes("-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE...\n-----END RSA " + "PRIVATE KEY-----").length > 0, "secrets: PEM shape");
}

// --- validateConfig ---
{
  const good = {
    schemaVersion: 1,
    enabled: true,
    assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", mode: "heuristic", timeoutMs: 8000 },
    generation: {
      providerId: "free-llm",
      lanes: { plan: "plan", code: "code" },
      roleAlternates: { implementer: ["agent"] },
      capabilityMaxAgeSec: 86400,
      capabilitySnapshotFile: "~/.config/opencode/capability-snapshot.json",
    },
    limits: { parallelReadStages: 2, maxQualityRevisions: 1 },
  };
  const r = validateConfig(good);
  ok(r.ok, `config: valid config accepted (${r.errors.join("; ")})`);

  const bad = { ...good, schemaVersion: 2, unknownKey: 1, policy: "free_first" };
  const r2 = validateConfig(bad);
  ok(!r2.ok && r2.errors.some((x) => x.includes("schemaVersion")), "config: wrong schemaVersion rejected");
  ok(r2.errors.some((x) => x.includes("unknownKey")), "config: unknown property rejected");
  ok(r2.errors.some((x) => x.includes("policy")), "config: the removed policy property is rejected");

  const r3 = validateConfig(null);
  ok(!r3.ok, "config: null rejected");

  const r4 = validateConfig({ schemaVersion: 1, limits: { parallelReadStages: 9 } });
  ok(!r4.ok && r4.errors.some((x) => x.includes("parallelReadStages")), "config: limits range enforced");
  ok(validateConfig({ schemaVersion: 1, generation: { paidRoleLanes: { planner: "strong" }, laneVariants: { strong: "high" } }, limits: { maxPaidDispatches: 4 } }).ok,
    "config: paid role routes and bounded paid dispatch count are accepted");
  ok(validateConfig({ schemaVersion: 1, generation: { capabilityGatewayOrigin: "free-llm-gateway" } }).ok,
    "config: capabilityGatewayOrigin string is accepted");
  ok(!validateConfig({ schemaVersion: 1, generation: { capabilityGatewayOrigin: 5 } }).ok &&
    !validateConfig({ schemaVersion: 1, generation: { capabilityGatewayOrigin: "" } }).ok,
    "config: capabilityGatewayOrigin must be a non-empty string");
  ok(!validateConfig({ schemaVersion: 1, limits: { maxPaidDispatches: 9 } }).ok,
    "config: paid dispatch count is capped at eight child sessions");
  ok(validateConfig({ ...good, language: "ukrainian" }).ok, "config: conversation language accepted");
  ok(!validateConfig({ ...good, language: "uk rainian" }).ok, "config: language must be a single token");
  ok(!validateConfig({ ...good, language: 5 }).ok, "config: non-string language rejected");
}

// --- mergeLimits ---
{
  const m = mergeLimits({ limits: { parallelReadStages: 1 } });
  eq(m.parallelReadStages, 1, "limits: override applied");
  eq(m.stageTimeoutMs, LIMITS_DEFAULT.stageTimeoutMs, "limits: default kept");
}

// --- lane band ---
{
  const now = Date.parse("2026-11-16T12:00:00Z");
  const base = { toolCall: true, contextTokens: 131072, outputTokens: 16384 };
  eq(laneBand({ priceClass: "free" }), "free", "band: legacy free");
  eq(laneBand({ priceClass: "premium" }), "priced", "band: legacy premium is priced");
  eq(laneBand({ priceClass: "mixed" }), null, "band: mixed is null");
  eq(laneBand({ priceClass: "unknown" }), null, "band: unknown is null");
  eq(laneBand({}), null, "band: missing is null");
  eq(laneBand({ band: "mixed" }), null, "band: unrecognised band is null");
  eq(laneBand({ band: "included" }), "included", "band: included");
  eq(laneBand({ band: "included", priceClass: "premium" }), "included", "band: included with premium priceClass");
  eq(laneBand({ band: "free", priceClass: "mixed" }), null, "band: free contradicted by mixed is not free");
  eq(laneBand({ band: "free", priceClass: "premium" }), "priced", "band: free contradicted by premium is priced");
  eq(laneBand({ band: "priced", priceClass: "free" }), "priced", "band: dearer band wins over free priceClass");
  ok(Object.isFrozen(ALLOWED.bands) && ALLOWED.bands.join() === "free,included,priced", "band: ALLOWED.bands frozen");
  const snap = { schemaVersion: 1, gatewayOrigin: "g", generatedAt: "2026-11-16T11:00:00Z", lanes: {
    legacyFree: { priceClass: "free", ...base }, legacyPaid: { priceClass: "premium", ...base },
    mixed: { priceClass: "mixed", ...base }, inc: { band: "included", priceClass: "premium", ...base },
    all: { priceClass: "free", band: "free", variantOf: "x", headContextTokens: 0, limitsComplete: true,
      families: ["a"], basis: { k: "v" }, checkedAt: "2026-11-16", extraUnknown: 1, ...base },
  }, publicModels: [{ id: "m" }], futureField: true };
  const v = validateCapabilitySnapshot(snap, { maxAgeSec: 86400, nowMs: now });
  ok(v.ok, `band: snapshot with all optional fields validates (${v.reason ?? ""})`);
  ok(laneCapability(v, "legacyFree").ok && !laneCapability(v, "legacyFree", "premium").ok, "band: legacy free lane unchanged");
  ok(!laneCapability(v, "legacyPaid").ok && laneCapability(v, "legacyPaid", "premium").ok, "band: legacy premium lane unchanged");
  ok(!laneCapability(v, "mixed").ok && !laneCapability(v, "mixed", "premium").ok, "band: mixed matches nothing");
  ok(laneCapability(v, "inc", "premium").ok && !laneCapability(v, "inc").ok, "band: included accepted as premium, rejected as free");
  ok(laneMatchesBand(snap.lanes.inc, "included") && !laneMatchesBand(snap.lanes.inc, "priced"), "band: laneMatchesBand exact bands");
  for (const bad of [{ families: "x" }, { band: 1 }, { headContextTokens: -1 }, { limitsComplete: "yes" }, { basis: { k: 1 } }, { variantOf: 2 }, { checkedAt: 2 }])
    ok(!validateCapabilitySnapshot({ ...snap, lanes: { a: { ...base, ...bad } } }, { maxAgeSec: 86400, nowMs: now }).ok,
      `band: wrong type rejected ${Object.keys(bad)[0]}`);
  ok(!validateCapabilitySnapshot({ ...snap, publicModels: "x" }, { maxAgeSec: 86400, nowMs: now }).ok, "band: publicModels must be array of objects");
}

// --- capability snapshot ---
{
  const now = Date.parse("2026-11-16T12:00:00Z");
  const snap = {
    schemaVersion: 1,
    gatewayOrigin: "free-llm-gateway",
    generatedAt: "2026-11-16T11:00:00Z",
    lanes: {
      plan: { priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 16384 },
      code: { priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192 },
      strong: { priceClass: "premium", toolCall: true, contextTokens: 200000, outputTokens: 32000 },
    },
  };
  const v = validateCapabilitySnapshot(snap, { gatewayOrigin: "free-llm-gateway", maxAgeSec: 86400, nowMs: now });
  ok(v.ok, `snapshot: fresh snapshot valid (${v.reason ?? ""})`);
  const lv = laneCapability(v, "plan");
  ok(lv.ok && lv.lane.priceClass === "free", "snapshot: free lane capability");
  ok(!laneCapability(v, "strong").ok, "snapshot: premium lane rejected");
  ok(laneCapability(v, "strong", "premium").ok, "snapshot: paid lane requires an explicit premium-class request");
  ok(!laneCapability(v, "ghost").ok, "snapshot: unknown lane rejected");
  ok(
    !validateCapabilitySnapshot(snap, { gatewayOrigin: "other", maxAgeSec: 86400, nowMs: now }).ok,
    "snapshot: origin mismatch rejected",
  );
  ok(
    !validateCapabilitySnapshot(snap, { gatewayOrigin: "free-llm-gateway", maxAgeSec: 3600, nowMs: now + 2 * 3600 * 1000 }).ok,
    "snapshot: stale rejected",
  );
}

// --- assessment document ---
{
  const doc = assessmentDocument([
    { id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
    { id: "s2", purpose: "implement", role: "implementer", depends_on: ["s1"], recommended_lane: "code", model_tier: "free" },
  ], "plan_execute");
  const r = validateAssessmentDocument(doc);
  ok(r.ok, `assessment doc: valid DAG accepted (${r.errors.join("; ")})`);
  eq(r.order, ["s1", "s2"], "assessment doc: topological order");

  const engineDoc = {
    ...doc,
    recommendation: {
      ...doc.recommendation,
      stages: [
        {
          id: "engine-stage",
          purpose: "engine output",
          role: "implementer",
          recommended_lane: "code",
          model_tier: "free",
          required_capabilities: [],
          depends_on: [],
          validation: "check the resulting change",
          escalation_conditions: ["scope expands"],
        },
      ],
    },
  };
  ok(validateAssessmentDocument(engineDoc).ok, "assessment doc: core v1.1 escalation array accepted");
  const badEscalation = structuredClone(engineDoc);
  badEscalation.recommendation.stages[0].escalation_conditions = "scope expands";
  ok(!validateAssessmentDocument(badEscalation).ok, "assessment doc: non-array escalation rejected");

  const cyclic = {
    ...doc,
    recommendation: {
      ...doc.recommendation,
      stages: [
        { ...doc.recommendation.stages[0], id: "a", depends_on: ["b"] },
        { ...doc.recommendation.stages[0], id: "b", depends_on: ["a"] },
      ],
    },
  };
  ok(!validateAssessmentDocument(cyclic).ok, "assessment doc: cycle rejected");

  const openaiStyle = { ...doc, model: "gpt-x" };
  ok(!validateAssessmentDocument(openaiStyle).ok, "assessment doc: OpenAI-style body rejected");

  const badVersion = { ...doc, schema_version: "2.0" };
  ok(!validateAssessmentDocument(badVersion).ok, "assessment doc: version allowlist enforced");
}

// --- stage result ---
{
  const good = {
    stageId: "s2",
    status: "pass",
    summary: "done",
    evidence: [{ kind: "file", ref: "src/a.js", observation: "read and checked" }],
    changedPaths: ["src/a.js"],
    unverified: [],
  };
  const r = validateStageResult(good, "s2", "implementer");
  ok(r.ok, `stage result: implementer pass accepted (${r.errors.join("; ")})`);

  const noPaths = { ...good };
  delete noPaths.changedPaths;
  ok(!validateStageResult(noPaths, "s2", "implementer").ok, "stage result: implementer requires changedPaths");

  const plan = { stageId: "s1", status: "pass", summary: "planned", scope: ["src/"], steps: ["a"], acceptance: ["tests pass"] };
  ok(validateStageResult(plan, "s1", "planner").ok, "stage result: planning fields accepted");
  ok(!validateStageResult({ ...plan, scope: [] }, "s1", "planner").ok, "stage result: empty scope rejected");
  // measured 2026-12-12: run fl-43025bf3 was cancelled on `steps` written as objects
  const objectSteps = { ...plan, steps: [{ step: "read the config", file: "a.js" }, { description: "write the test" }, "plain"] };
  const objectResult = validateStageResult(objectSteps, "s1", "planner");
  ok(objectResult.ok && JSON.stringify(objectSteps.steps) === JSON.stringify(["read the config", "write the test", "plain"]),
    `stage result: steps given as objects with a text key are read as that text (${objectResult.errors.join("; ")}; ${JSON.stringify(objectSteps.steps)})`);
  ok(!validateStageResult({ ...plan, steps: [{ file: "a.js" }] }, "s1", "planner").ok && !validateStageResult({ ...plan, steps: [1, 2] }, "s1", "planner").ok,
    "stage result: an object with no text and bare numbers are still rejected");

  const tester = { stageId: "s3", status: "pass", summary: "tested", tests: [{ command: "npm test", exitCode: 0, status: "passed" }] };
  ok(validateStageResult(tester, "s3", "tester").ok, "stage result: tester evidence accepted");
  ok(!validateStageResult({ ...tester, tests: [] }, "s3", "tester").ok, "stage result: tester requires tests array");
}

// --- extractFinalJson ---
{
  const text = 'thinking...\n```json\n{"stageId":"s1","status":"pass"}\n```\nafter';
  const r = extractFinalJson(text);
  ok(r.ok && r.value.stageId === "s1", "json: final object extracted");
  ok(extractFinalJson("no json at all").ok === false, "json: no object -> fail");
  ok(extractFinalJson("text { broken").ok === false, "json: unbalanced -> fail");
  const esc = extractFinalJson('note: {"a": "he said \\"{\\" end"}');
  ok(esc.ok && esc.value.a === 'he said "{" end', "json: escaped quotes handled");
}

// --- workspaceIdentity ---
{
  eq(workspaceIdentity("C:\\repo\\", "/work/dir/"), "C:/repo|/work/dir", "workspace: normalized identity");
}

// --- topoSort stability ---
{
  const stages = [
    { id: "b", depends_on: ["a"] },
    { id: "a" },
    { id: "c", depends_on: ["a"] },
  ];
  eq(topoSort(stages).order, ["a", "b", "c"], "topo: stable order");
}

// --- P1-3 routing keys ---
{
  const gen = (g, limits) => validateConfig({ schemaVersion: 1, generation: g, ...(limits ? { limits } : {}) });
  const good = {
    roleBands: { implementer: ["free", "priced"], reviewer: ["free"] },
    roleRoutes: { implementer: { free: [{ lane: "code-free", variant: "low" }, { providerID: "p", modelID: "free-m" }], included: { providerID: "p", modelID: "m", variant: "high" } } },
    escalation: { mode: "auto", independence: "strict", strictRiskAtLeast: 5 },
  };
  ok(gen(good, { maxPaidDispatchesPerDay: 100 }).ok, "new generation keys and daily limit validate");
  ok(["never", "ask", "auto"].every((mode) => gen({ escalation: { mode } }).ok) && !gen({ escalation: { mode: "manual" } }).ok, "escalation modes never/ask/auto are accepted, manual is gone");
  ok(gen({ escalation: { onPaidUnavailable: "wait" } }).ok && gen({ escalation: { onPaidUnavailable: "next_band" } }).ok, "escalation.onPaidUnavailable wait/next_band accepted");
  ok(!gen({ escalation: { onPaidUnavailable: "retry" } }).ok && !gen({ escalation: { onPaidUnavailable: true } }).ok, "escalation.onPaidUnavailable: other values rejected");
  ok(gen({ escalation: { onFreeUnavailable: "wait" } }).ok && gen({ escalation: { onFreeUnavailable: "subscription" } }).ok, "escalation.onFreeUnavailable wait/subscription accepted");
  ok(!gen({ escalation: { onFreeUnavailable: "next_band" } }).ok && !gen({ escalation: { onFreeUnavailable: true } }).ok, "escalation.onFreeUnavailable: other values rejected");
  ok(paidAllowed({}) && paidAllowed({ generation: { escalation: { mode: "auto" } } }) && paidAllowed({ policy: "free_only" }) &&
    !paidAllowed({ generation: { escalation: { mode: "never" } } }), "paidAllowed: false only for mode never (the removed policy is ignored)");
  ok(GENERATION_KEYS.includes("roleRoutes") && PROFILE_GENERATION_KEYS.includes("escalation") &&
    PROFILE_GENERATION_KEYS.includes("roleBands") && PROFILE_GENERATION_KEYS.includes("providerBands"), "new keys are in both allowlists (providerBands only as a legacy key, accepted and ignored)");
  eq(LIMITS_DEFAULT.maxPaidDispatchesPerDay, 8, "daily paid limit default");
  const bad = [
    [{ roleBands: { implementer: [] } }, "empty roleBands"],
    [{ roleBands: { implementer: ["cheap"] } }, "unknown band in roleBands"],
    [{ roleBands: { nobody: ["free"] } }, "unknown role in roleBands"],
    [{ roleRoutes: { implementer: { free: [{ lane: "a", providerID: "p" }] } } }, "lane + model in one route"],
    [{ roleRoutes: { implementer: { free: [{ providerID: "p" }] } } }, "route without modelID"],
    [{ roleRoutes: { implementer: { free: { lane: "a" } } } }, "free must be a list of routes"],
    [{ roleRoutes: { implementer: { free: [{ lane: "a", variant: 5 }] } } }, "lane route with a non-string variant"],
    [{ roleRoutes: { implementer: { free: [{ lane: "a", extra: 1 }] } } }, "lane route with an unknown key"],
    [{ roleRoutes: { implementer: { gold: { lane: "a" } } } }, "unknown band in roleRoutes"],
    [{ roleRoutes: { implementer: { free: [{ lane: "bad lane!" }] } } }, "bad lane name"],
    [{ escalation: { mode: "sometimes" } }, "bad escalation mode"],
    [{ escalation: { mode: "always" } }, "unknown escalation mode (never is valid, always is not)"],
    [{ escalation: { independence: "x" } }, "bad independence"],
    [{ escalation: { strictRiskAtLeast: 6 } }, "strictRiskAtLeast above 5"],
    [{ escalation: { strictRiskAtLeast: 0 } }, "strictRiskAtLeast below 1"],
    [{ escalation: { mystery: 1 } }, "unknown escalation key"],
  ];
  for (const [g, name] of bad) ok(!gen(g).ok, `rejected: ${name}`);
  ok(!gen({}, { maxPaidDispatchesPerDay: 101 }).ok && !gen({}, { maxPaidDispatchesPerDay: -1 }).ok &&
    !gen({}, { maxPaidDispatchesPerDay: 1.5 }).ok, "daily paid limit must be integer 0..100");
  ok(gen({}, { maxPaidDispatchesPerDay: 0 }).ok, "daily paid limit 0 is valid");
  eq(effectiveEscalation({}), { mode: "ask", independence: "heads", strictRiskAtLeast: 4 }, "escalation defaults");
  eq(effectiveEscalation({ generation: { escalation: { mode: "auto" } } }), { mode: "auto", independence: "heads", strictRiskAtLeast: 4 }, "escalation partial override");
  eq(effectiveRoleBands({}, "implementer"), ["free", "included", "priced"], "roleBands default is all three");
  eq(effectiveRoleBands({ generation: { roleBands: { implementer: ["free"] } } }, "implementer"), ["free"], "roleBands override");
  eq(effectiveRoleBands({ generation: { roleBands: { implementer: ["free"] } } }, "reviewer"), ["free", "included", "priced"], "roleBands other role default");
}

// P8-5 / P8-7 generation keys
{
  const gen = (g) => validateConfig({ schemaVersion: 1, generation: g });
  ok(gen({ trivialReview: { skip: true, maxChangedFiles: 2, maxChangedLines: 30 }, variantByDifficulty: { light: "low", normal: "medium", heavy: "high" } }).ok, "trivialReview validates (variantByDifficulty is a legacy key kept for migration)");
  ok(gen({ trivialReview: {} }).ok && gen({ trivialReview: { skip: false } }).ok, "trivialReview keys are optional");
  ok(GENERATION_KEYS.includes("trivialReview") && PROFILE_GENERATION_KEYS.includes("variantByDifficulty"), "new keys are in both allowlists");
  for (const [g, name] of [
    [{ trivialReview: { skip: "yes" } }, "trivialReview.skip not boolean"],
    [{ trivialReview: { maxChangedFiles: -1 } }, "negative maxChangedFiles"],
    [{ trivialReview: { maxChangedLines: 1.5 } }, "fractional maxChangedLines"],
    [{ trivialReview: { mystery: 1 } }, "unknown trivialReview key"],
    [{ trivialReview: [] }, "trivialReview array"],
  ]) ok(!gen(g).ok, `rejected: ${name}`);
}

// quality guards: lintCommands, preChecks / planCritic / compressHandoff / recutStages, limits.maxChildSessionsPerRun
{
  const cfg = (c) => validateConfig({ schemaVersion: 1, ...c });
  ok(cfg({ lintCommands: ["npm run lint"], generation: { preChecks: true, compressHandoff: false, recutStages: true, planCritic: { enabled: true, minStages: 5, minDifficulty: "heavy" } }, limits: { maxChildSessionsPerRun: 20 } }).ok, "guards: the new keys validate");
  ok(mergeLimits({}).maxChildSessionsPerRun === 30 && mergeLimits({ limits: { maxChildSessionsPerRun: 12 } }).maxChildSessionsPerRun === 12, "guards: child cap default 30, overridable");
  for (const [c, name] of [
    [{ lintCommands: ["npm *"] }, "lint command with a wildcard"],
    [{ lintCommands: "npm run lint" }, "lintCommands not a list"],
    [{ lintCommands: Array(17).fill("a") }, "more than 16 lint commands"],
    [{ generation: { preChecks: "yes" } }, "preChecks not boolean"],
    [{ generation: { recutStages: 1 } }, "recutStages not boolean"],
    [{ generation: { planCritic: { minStages: -1 } } }, "planCritic.minStages negative"],
    [{ generation: { planCritic: { mystery: 1 } } }, "unknown planCritic key"],
    [{ generation: { planCritic: { minDifficulty: "trivial" } } }, "planCritic.minDifficulty not a difficulty level"],
    [{ limits: { maxChildSessionsPerRun: 0 } }, "child cap 0"],
    [{ limits: { maxChildSessionsPerRun: 201 } }, "child cap above 200"],
  ]) ok(!cfg(c).ok, "guards: rejected: " + name);
}

// generation.researchers {enabled, max 0..3}
{
  const cfg = (c) => validateConfig({ schemaVersion: 1, ...c });
  ok(cfg({ generation: { researchers: { enabled: true, max: 3 } } }).ok && cfg({ generation: { researchers: { max: 0 } } }).ok, "researchers: valid forms");
  for (const [c, name] of [
    [{ generation: { researchers: { max: 4 } } }, "max above 3"],
    [{ generation: { researchers: { max: -1 } } }, "max negative"],
    [{ generation: { researchers: { enabled: "yes" } } }, "enabled not boolean"],
    [{ generation: { researchers: { mystery: 1 } } }, "unknown key"],
    [{ generation: { researchers: 2 } }, "not an object"],
  ]) ok(!cfg(c).ok, "researchers: rejected: " + name);
}

if (failed) {
  console.error(`\n${failed} contract test(s) FAILED`);
  process.exit(1);
}
console.log("\nall contract tests passed");
