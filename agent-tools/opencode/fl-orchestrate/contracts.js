// fl-orchestrate / contracts.js
// Data contracts for the free-llm OpenCode integration (spec 01, sections 7.1, 7.3, 11.1, 11.2).
// Pure logic: version allowlists, validation, DAG order, config validation, secret-shape
// redaction. No I/O, no credentials, no execution. Everything here is testable offline.

import { migrateLegacyRoutes } from "./route-migration.js";

export const ERR = Object.freeze({
  // Assessment transport codes (spec 7.1)
  INVALID_REQUEST: "INVALID_REQUEST",
  RECURSION_REFUSED: "RECURSION_REFUSED",
  UNAUTHENTICATED: "UNAUTHENTICATED",
  FORBIDDEN: "FORBIDDEN",
  PAYLOAD_TOO_LARGE: "PAYLOAD_TOO_LARGE",
  UNSUPPORTED_MEDIA_TYPE: "UNSUPPORTED_MEDIA_TYPE",
  RATE_LIMITED: "RATE_LIMITED",
  ASSESSMENT_UNAVAILABLE: "ASSESSMENT_UNAVAILABLE",
  CLASSIFIER_UNAVAILABLE: "CLASSIFIER_UNAVAILABLE",
  DEADLINE_EXCEEDED: "DEADLINE_EXCEEDED",
  // plugin-internal diagnostics
  INVALID_ASSESSMENT: "INVALID_ASSESSMENT",
  CAPABILITY_UNVERIFIED: "CAPABILITY_UNVERIFIED",
  INVALID_STAGE_OUTPUT: "INVALID_STAGE_OUTPUT",
  OUT_OF_SCOPE: "OUT_OF_SCOPE",
  REDACTION_REFUSED: "REDACTION_REFUSED",
  DISABLED: "DISABLED",
  CONFIG_INVALID: "CONFIG_INVALID",
  RUN_CONFLICT: "RUN_CONFLICT",
  STAGE_TIMEOUT: "STAGE_TIMEOUT",
  CHILD_ERROR: "CHILD_ERROR",
  GATE_FAILED: "GATE_FAILED",
  TEMPLATE_UNFILLED: "TEMPLATE_UNFILLED",
  COORDINATOR_NOT_FREE: "COORDINATOR_NOT_FREE",
  AGENTS_MISSING: "AGENTS_MISSING",
});

export const ALLOWED = Object.freeze({
  schemaVersions: Object.freeze(["1.1"]),
  policyVersions: Object.freeze(["1.1", "1.2"]),
  strategies: Object.freeze([
    "direct",
    "plan_execute",
    "research_synthesis",
    "implement_validate",
    "review_escalate",
    "adaptive",
  ]),
  modelTiers: Object.freeze(["free", "premium_preferred", "premium_required"]),
  // Known stage roles (spec 10). Every assessment role must map to an agent here.
  roles: Object.freeze([
    "scout",
    "explorer",
    "planner",
    "architect",
    "researcher",
    "analyst",
    "reporter",
    "implementer",
    "debugger",
    "reviewer",
    "tester",
    "test-designer",
    "security-reviewer",
    "qa-explorer",
  ]),
  evidenceKinds: Object.freeze(["file", "test", "source", "diff"]),
  testStatuses: Object.freeze(["passed", "failed", "skipped"]),
  severities: Object.freeze(["info", "warning", "critical"]),
  assessmentModes: Object.freeze(["heuristic", "auto", "model"]),
  // Price classes (architecture 1): free / included (subscription) / priced (pay-as-you-go).
  bands: Object.freeze(["free", "included", "priced"]),
});

// Routes one stage may try in one band after quality failures (2 per route) before the next band (limits.maxFreeRoutesPerStage).
export const MAX_FREE_ROUTES_PER_STAGE = 3;

export const LIMITS_DEFAULT = Object.freeze({
  parallelReadStages: 2,
  maxStages: 8,
  maxStageAttempts: 2,
  maxQualityRevisions: 1,
  maxReassessments: 1,
  // Routes one stage may try inside one band after quality failures (two per route) before moving to the next band.
  maxFreeRoutesPerStage: MAX_FREE_ROUTES_PER_STAGE,
  maxPaidDispatches: 4,
  maxPaidDispatchesPerDay: 8,
  // Child sessions one run may create in total (attempts, revisions, critic and recut passes); a hard stop against loops.
  maxChildSessionsPerRun: 30,
  // Question rounds per run (assessment + planner questions together); past the limit the recommended options are
  // taken as assumptions instead of asking again.
  maxQuestionRounds: 2,
  // Question rounds of ONE stage whose role has generation.stageSkills (a dialog-style skill asks several rounds in the same
  // child session). Past it a run in questions.mode ask blocks with a report; nothing is assumed.
  maxSkillQuestionRounds: 6,
  // Optional USD caps on PAID child sessions [P6-3]; 0 = disabled.
  maxRunCostUsd: 0,
  maxDailyCostUsd: 0,
  runTimeoutMs: 1200000,
  stageTimeoutMs: 300000,
  // A child session that OpenCode keeps retrying because of a rate limit / quota is stopped (and the stage moves to another
  // route or waits) once the next retry is more than childRetryMaxWaitMs away, the retry count reaches childRetryMaxAttempts,
  // or the retry waits add up to twice childRetryMaxWaitMs. Other retry reasons are left to OpenCode until the stage timeout.
  childRetryMaxWaitMs: 45000,
  childRetryMaxAttempts: 3,
  // A run blocked only because another run held the workspace write lock is resumed by the plugin when that lock is free again
  // (same process; after a restart at start). false = only the user's /fl-resume resumes it.
  autoResumeOnFreeLock: true,
  // A run that waited for the workspace write lock longer than this is no longer resumed automatically (the report says so; the
  // user can still type /fl-resume <id>). The wait does not count against runTimeoutMs.
  lockWaitMaxMs: 7200000,
});

// Limits that do not change how an already planned run executes (a saved run is bound to the settings it was planned under; these
// keys are left out of that binding, so adding or tuning one never strands stored runs).
export const EXECUTION_NEUTRAL_LIMITS = Object.freeze(["autoResumeOnFreeLock", "lockWaitMaxMs", "childRetryMaxWaitMs", "childRetryMaxAttempts"]);

// The limits part of the saved-run binding: only the keys that affect execution, with defaults filled in for keys an older
// record did not have, in a fixed key order.
export function executionLimits(limits) {
  const out = {};
  for (const k of Object.keys(LIMITS_DEFAULT)) {
    if (EXECUTION_NEUTRAL_LIMITS.includes(k)) continue;
    out[k] = limits && limits[k] !== undefined ? limits[k] : LIMITS_DEFAULT[k];
  }
  return out;
}

// The saved-run binding in its canonical form (older shapes are normalised the same way as the current one).
export function normalizeExecutionConfig(cfg) {
  if (!cfg || typeof cfg !== "object") return cfg;
  return { ...cfg, limits: executionLimits(cfg.limits) };
}

export function sameExecutionConfig(saved, current) {
  return JSON.stringify(normalizeExecutionConfig(saved)) === JSON.stringify(normalizeExecutionConfig(current));
}

// ---------------------------------------------------------------------------
// Command envelope (fl-run / fl-resume). The native command prompt must carry it
// without shell expansion; the plugin re-reads it from the parent user message
// and refuses anything missing, ambiguous or not generated by the coordinator.
//
//   [FL-ORCHESTRATE v1
//   op=run
//   args=<task text, may be multi-line>]
//
//   [FL-ORCHESTRATE v1
//   op=resume
//   run=<run-id>
//   args=<note or result>]
// ---------------------------------------------------------------------------

export const ENVELOPE_MARKER = "[FL-ORCHESTRATE v1";

// Unfilled command template: /fl-run ships "args={{args}}" and /fl-resume ships
// "run={{args}}". A parent message that still carries it was never substituted,
// so there is no task to run. The placeholder is matched as the whole value so
// a task that merely mentions "{{args}}" in a sentence still runs.
const UNFILLED_TEMPLATE = /^\{\{[A-Za-z_][A-Za-z0-9_-]*\}\}$/;

// The same cap applies at admission, assessment and handoff. Never drop part of an admitted brief.
export const MAX_TASK_CHARS = 8000;
export const MAX_ASSESSMENT_REQUEST_BYTES = 16 * 1024;
export const taskFitsBrief = (task) => task.length <= MAX_TASK_CHARS &&
  Buffer.byteLength(JSON.stringify({ task, mode: "heuristic" }), "utf8") <= MAX_ASSESSMENT_REQUEST_BYTES;
// A plain message shorter than this (after flag stripping) is a bare confirmation or follow-up in ANY language ("yes",
// "go ahead", a question to the assistant) unless the coordinator passes an explicit task: what such a message means is
// a context judgment for the coordinator, not a word list the plugin could maintain.
export const BARE_TASK_MAX_CHARS = 48;

// Leading flags only (never inside the text): --write, --read, --dry, --direct in any order; the last of --read/--write wins.
// --direct runs the task as one stage with no assessment, no questions and no plan.
function leadingFlags(text, defaultWrite) {
  let rest = text;
  let write = defaultWrite;
  let dry = false;
  let direct = false;
  for (;;) {
    const flag = /^--(write|read|dry|direct)\b\s*/.exec(rest);
    if (!flag) break;
    if (flag[1] === "dry") dry = true;
    else if (flag[1] === "direct") direct = true;
    else write = flag[1] === "write" ? true : (defaultWrite ? false : write);
    rest = rest.slice(flag[0].length);
  }
  return { write, dry, direct, rest };
}

// A plain message typed to the fl-coordinator agent (no envelope): the whole text is the run args. Write mode only when
// the user typed --write; otherwise the run reads, and the plugin turns write mode on only when the assessment says
// task.writes === true (RunManager). --dry plans only. It is always a start: a plain message
// never yields op=resume, an approval, a denial or a nonce.
export function parsePlainMessage(text) {
  if (typeof text !== "string") return null;
  const normalized = text.trimStart().replace(/^[–—―]/, "--");
  const flags = leadingFlags(normalized, false);
  const task = flags.rest.trim();
  if (!task) return null;
  return { op: "run", args: task, task, write: flags.write, dry: flags.dry, direct: flags.direct, plain: true };
}

export function parseEnvelope(text) {
  if (typeof text !== "string") return null;
  const lines = text.split(/\r?\n/);
  const start = lines.findIndex((l) => l.trim() === ENVELOPE_MARKER);
  if (start === -1) return null;
  const fields = {};
  let close = -1;
  for (let i = start + 1; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim() === "]") {
      close = i;
      break;
    }
    const eq = line.indexOf("=");
    if (eq > 0 && !line.startsWith(" ")) {
      const key = line.slice(0, eq).trim();
      if (["op", "run"].includes(key)) {
        fields[key] = line.slice(eq + 1);
        if (key === "op") fields._argStart = i + 1;
      }
    }
  }
  if (close === -1 || !fields.op) return null;
  let argText = "";
  if (fields._argStart !== undefined) {
    argText = lines
      .slice(fields._argStart, close)
      .join("\n")
      .trim();
    // The command template carries the task as an "args=" field; the closing
    // "]" is always on its own line, so any continuation lines are part of it.
    if (argText.startsWith("args=")) argText = argText.slice(5);
  }
  const out = { op: fields.op, args: argText };
  if (fields.run !== undefined) out.run = fields.run;
  // /fl-problems [N]: the journal's top N problems (default 10, at most 50).
  if (out.op === "problems") {
    const n = /^\d{1,3}$/.exec(argText.trim());
    out.limit = n ? Math.max(1, Math.min(50, Number(n[0]))) : 10;
  }
  if (out.op === "run") {
    // Normalize common dash variants (en-dash, em-dash) to ASCII for --write
    // detection, so a pasted "–write" is treated the same as "--write".
    const normalized = String(out.args ?? "").replace(/^[\u2013\u2014\u2015]/, "--");
    // Leading flags in any order: --write, --dry [P8-3]; --read is an accepted no-op (/fl-run is read-only anyway).
    const flags = leadingFlags(normalized, false);
    out.write = flags.write;
    out.dry = flags.dry;
    out.direct = flags.direct;
    out.task = flags.rest.trim();
    if (!out.task) return null; // empty task -> OUT_OF_SCOPE
    if (UNFILLED_TEMPLATE.test(out.task)) out.templateUnfilled = true;
  }
  if (out.op === "resume") {
    // The command template puts everything after "run=" in one field:
    // "<run-id>" alone, or "<run-id> <note>" (the user-provided result).
    const runRaw = (fields.run || "").trim();
    const sp = runRaw.search(/\s/);
    out.runId = sp === -1 ? runRaw : runRaw.slice(0, sp);
    out.args = sp === -1 ? "" : runRaw.slice(sp + 1).trim();
    // `/fl-resume` alone (no run id): the manager picks the only resumable run or lists them. `/fl-resume approve <nonce>` /
    // `deny <nonce>` without the id is NOT a decision: consent always names the run, so it is parsed as "decision without id".
    if (!out.runId) out.noRunId = true;
    else if (/^(approve|deny)$/.test(out.runId) && /^[A-Za-z0-9_-]{8,64}$/.test(out.args)) { out.noRunId = true; out.decisionWithoutId = out.runId; out.runId = ""; out.args = ""; }
    if (UNFILLED_TEMPLATE.test(out.runId)) out.templateUnfilled = true;
    // Paid-escalation consent [P1-6]: `run=<runId> approve <nonce>` / `deny <nonce>`. Only the user's own
    // command message reaches this parser; the nonce is bound to one open escalation (runner.js).
    const decision = /^(approve|deny)\s+([A-Za-z0-9_-]{8,64})$/.exec(out.args);
    if (decision) out.decision = { action: decision[1], nonce: decision[2] };
  }
  return out;
}

// ---------------------------------------------------------------------------
// Secret-shape guard (spec 12). High-confidence token shapes: refusal to send
// the assessment payload, not silent redaction, because an uncertain send is
// worse than a degraded one.
// ---------------------------------------------------------------------------

export const SECRET_PATTERNS = [
  /\bBEGIN [A-Z ]*PRIVATE KEY\b/, // PEM blocks
  /\bsk-[A-Za-z0-9_-]{20,}\b/, // OpenAI-style keys
  /\bgh[pousr]_[A-Za-z0-9]{16,}\b/, // GitHub tokens
  /\bAKIA[0-9A-Z]{16}\b/, // AWS access key ids
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/, // Slack tokens
  /\bAIza[0-9A-Za-z_-]{30,}\b/, // Google API keys
  /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b/, // JWTs
  /Authorization:\s*Bearer\s+\S{16,}/i,
  /api[_-]?key\s*[:=]\s*\S{16,}/i,
];

export function findSecretShapes(text) {
  if (typeof text !== "string" || !text) return [];
  const hits = [];
  for (const re of SECRET_PATTERNS) {
    if (re.test(text)) hits.push(re.source.slice(0, 40));
  }
  return hits;
}

// ---------------------------------------------------------------------------
// Plugin config (spec 11.1, schemaVersion 1). Unknown properties are an error:
// the managed tool must fail closed on configuration drift.
// ---------------------------------------------------------------------------

export function isWritePath(value) {
  return typeof value === "string" && value.length <= 240 &&
    value.split("/").every((part) =>
      /^[A-Za-z0-9_-][A-Za-z0-9._-]*$/.test(part) &&
      !part.endsWith(".") &&
      !/^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)/i.test(part)
    );
}

export function isTestCommand(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 512 &&
    value === value.trim() && !/[*?\r\n\x00]/.test(value);
}

// Single source for the generation block. settings.js derives the GUI profile
// allowlist from this list, so the two cannot drift.
export const GENERATION_KEYS = Object.freeze([
  "providerId",
  "coordinatorLane",
  "smallLane",
  "lanes",
  "roleLanes",
  "paidRoleLanes",
  "difficultyLanes",
  "laneVariants",
  "variantByDifficulty",
  "trivialReview",
  "planDetailByDifficulty",
  "preChecks",
  "planCritic",
  "researchers",
  "compressHandoff",
  "recutStages",
  "roleModels",
  "roleAlternates",
  "roleBands",
  "providerBands",
  "roleRoutes",
  "stageSkills",
  "escalation",
  "capabilityMaxAgeSec",
  "capabilitySnapshotFile",
  "capabilitySnapshotEnv",
  "capabilityGatewayOrigin",
]);

// Keys the user-private GUI profile may not set: the snapshot source and the trusted
// gateway origin are project/operator trust decisions, not per-user preferences.
export const PROFILE_GENERATION_EXCLUDED = Object.freeze([
  "capabilitySnapshotFile",
  "capabilitySnapshotEnv",
  "capabilityGatewayOrigin",
]);

export const PROFILE_GENERATION_KEYS = Object.freeze(
  GENERATION_KEYS.filter((k) => !PROFILE_GENERATION_EXCLUDED.includes(k)),
);

const CONFIG_SHAPE = {
  writePaths: null,
  testCommands: null,
  lintCommands: null,
  testAssertionHelpers: null,
  schemaVersion: "number",
  enabled: "boolean",
  language: "string",
  questions: ["mode"],
  assessment: ["url", "urlEnv", "tokenEnv", "tokenFile", "mode", "timeoutMs", "cacheTtlSec"],
  problems: ["enabled", "central"],
  generation: GENERATION_KEYS,
  limits: Object.keys(LIMITS_DEFAULT),
};

function checkShape(obj, allowed, path, errors) {
  if (obj === null || typeof obj !== "object" || Array.isArray(obj)) {
    errors.push(`${path}: expected an object`);
    return;
  }
  for (const key of Object.keys(obj)) {
    if (!allowed.includes(key)) errors.push(`${path}: unknown property "${key}"`);
  }
}

const LANE_NAME = /^[a-z0-9][a-z0-9._-]*$/i;
const ESCALATION_MODES = Object.freeze(["never", "ask", "auto"]);
const ESCALATION_ON_PAID_UNAVAILABLE = Object.freeze(["wait", "next_band"]);
const ESCALATION_ON_FREE_UNAVAILABLE = Object.freeze(["wait", "subscription"]);
const ESCALATION_INDEPENDENCE = Object.freeze(["context", "heads", "strict"]);
const isPlainObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

// A paid route is one route (applies to every difficulty) or { default, heavy? }: heavy stages use "heavy", every other
// stage (light included) uses "default". There is no light tier for paid routes; light tiering lives in the free lanes
// (the free list is ordered; difficulty comes from the Assessment only).
export const ROUTE_TIERS = Object.freeze(["default", "heavy"]);
export const isTieredRoute = (route) => isPlainObject(route) && route.lane === undefined && route.providerID === undefined && route.modelID === undefined &&
  [...ROUTE_TIERS, "light"].some((tier) => Object.hasOwn(route, tier));

function checkSingleRoute(route, at, errors) {
  if (!isPlainObject(route)) { errors.push(`${at}: expected a route`); return; }
  const keys = Object.keys(route);
  if (route.lane !== undefined) {
    if (keys.some((k) => k !== "lane" && k !== "variant") || typeof route.lane !== "string" || !LANE_NAME.test(route.lane) ||
        (route.variant !== undefined && (typeof route.variant !== "string" || !route.variant.trim())))
      errors.push(`${at}: lane route must be { lane: "<name>", variant? }`);
  } else if (keys.some((k) => !["providerID", "modelID", "variant"].includes(k)) ||
      typeof route.providerID !== "string" || !route.providerID.trim() ||
      typeof route.modelID !== "string" || !route.modelID.trim() ||
      (route.variant !== undefined && (typeof route.variant !== "string" || !route.variant.trim())))
    errors.push(`${at}: route must be { lane } or { providerID, modelID, variant? }`);
}

// Validation of generation.roleBands / roleRoutes / escalation.
function validateRoutingKeys(g, errors) {
  if (g.roleBands !== undefined) {
    if (!isPlainObject(g.roleBands)) errors.push("generation.roleBands: must be an object of role -> band list");
    else for (const [role, bands] of Object.entries(g.roleBands)) {
      if (!ALLOWED.roles.includes(role)) errors.push(`generation.roleBands.${role}: unknown role`);
      if (!Array.isArray(bands) || bands.length === 0 || bands.some((b) => !ALLOWED.bands.includes(b)) || new Set(bands).size !== bands.length)
        errors.push(`generation.roleBands.${role}: non-empty list of distinct bands (${ALLOWED.bands.join(", ")})`);
    }
  }
  if (g.roleRoutes !== undefined) {
    if (!isPlainObject(g.roleRoutes)) errors.push("generation.roleRoutes: must be an object of role -> band -> route");
    else for (const [role, bands] of Object.entries(g.roleRoutes)) {
      if (!ALLOWED.roles.includes(role)) errors.push(`generation.roleRoutes.${role}: unknown role`);
      if (!isPlainObject(bands)) { errors.push(`generation.roleRoutes.${role}: expected band routes`); continue; }
      for (const [band, route] of Object.entries(bands)) {
        const at = `generation.roleRoutes.${role}.${band}`;
        if (!ALLOWED.bands.includes(band)) { errors.push(`${at}: unknown band`); continue; }
        if (band === "free") {
          // the free band is an ordered list of routes (lanes or direct models); the loader turns an old single route into a list
          if (!Array.isArray(route)) { errors.push(`${at}: expected a list of routes`); continue; }
          route.forEach((r, i) => checkSingleRoute(r, `${at}[${i}]`, errors));
          continue;
        }
        if (!isPlainObject(route)) { errors.push(`${at}: expected a route`); continue; }
        if (isTieredRoute(route)) {
          // { default, heavy? }: each entry is a route; default is required.
          for (const key of Object.keys(route)) {
            if (key === "light") { errors.push(`${at}.light: paid routes have no light tier (a light stage uses "default"); remove it`); continue; }
            if (!ROUTE_TIERS.includes(key)) { errors.push(`${at}: unknown tier "${key}" (default, heavy)`); continue; }
            checkSingleRoute(route[key], `${at}.${key}`, errors);
          }
          if (route.default === undefined) errors.push(`${at}.default: required when a heavy route is given`);
        } else checkSingleRoute(route, at, errors);
      }
    }
  }
  if (g.escalation !== undefined) {
    const e = g.escalation;
    if (!isPlainObject(e)) errors.push("generation.escalation: expected an object");
    else {
      for (const key of Object.keys(e)) {
        if (!["mode", "independence", "strictRiskAtLeast", "onPaidUnavailable", "onFreeUnavailable"].includes(key)) errors.push(`generation.escalation: unknown property "${key}"`);
      }
      if (e.mode !== undefined && !ESCALATION_MODES.includes(e.mode)) errors.push(`generation.escalation.mode: must be one of ${ESCALATION_MODES.join(", ")}`);
      if (e.independence !== undefined && !ESCALATION_INDEPENDENCE.includes(e.independence))
        errors.push(`generation.escalation.independence: must be one of ${ESCALATION_INDEPENDENCE.join(", ")}`);
      if (e.onPaidUnavailable !== undefined && !ESCALATION_ON_PAID_UNAVAILABLE.includes(e.onPaidUnavailable))
        errors.push(`generation.escalation.onPaidUnavailable: must be one of ${ESCALATION_ON_PAID_UNAVAILABLE.join(", ")}`);
      if (e.onFreeUnavailable !== undefined && !ESCALATION_ON_FREE_UNAVAILABLE.includes(e.onFreeUnavailable))
        errors.push(`generation.escalation.onFreeUnavailable: must be one of ${ESCALATION_ON_FREE_UNAVAILABLE.join(", ")}`);
      if (e.strictRiskAtLeast !== undefined && !(Number.isInteger(e.strictRiskAtLeast) && e.strictRiskAtLeast >= 1 && e.strictRiskAtLeast <= 5))
        errors.push("generation.escalation.strictRiskAtLeast: integer 1..5");
    }
  }
}

export const ESCALATION_DEFAULT = Object.freeze({ mode: "ask", independence: "heads", strictRiskAtLeast: 4 });

// Escalation settings with defaults filled in (config is assumed validated).
export function effectiveEscalation(config) {
  const e = config?.generation?.escalation;
  return { ...ESCALATION_DEFAULT, ...(isPlainObject(e) ? e : {}) };
}

// The single rule behind "Paid models: Never": no paid band is ever started or escalated to when escalation.mode is
// never, whatever roleBands say.
export function paidAllowed(config) {
  return effectiveEscalation(config).mode !== "never";
}

// Removed settings of older versions, migrated when a config is loaded (never written back):
//   roleLanes/roleModels/paidRoleLanes/roleAlternates/laneVariants/variantByDifficulty -> generation.roleRoutes;
//   providerBands, coordinatorLane, smallLane, difficultyLanes -> dropped (see route-migration.js)
//   policy free_only        -> generation.escalation.mode "never" (the one paid switch); other policy values are ignored
//   escalation.mode manual  -> "ask" (the manual premium checkpoint no longer exists)
//   limits.maxPremiumCheckpoints -> dropped
// Returns the config unchanged when nothing legacy is present. One note per kind per process, via drainConfigNotes().
const CONFIG_NOTES = [];
const notedLegacy = new Set();
const noteLegacy = (key, text) => { if (!notedLegacy.has(key)) { notedLegacy.add(key); CONFIG_NOTES.push(text); } };
export function drainConfigNotes() { return CONFIG_NOTES.splice(0); }
export function normalizeLegacyConfig(config) {
  if (!isPlainObject(config)) return config;
  // Removed routing keys (roleLanes, roleModels, paidRoleLanes, providerBands, ...) -> generation.roleRoutes (route-migration.js).
  // paidRoleLanes needs the lane cards to pick its column, so it stays until normalizeRoutes migrates it.
  if (isPlainObject(config.generation)) {
    const migrated = migrateLegacyRoutes(config.generation);
    if (migrated.generation !== config.generation) {
      for (const [key, text] of migrated.notes) noteLegacy(key, text);
      config = { ...config, generation: migrated.generation };
    }
  }
  const hasPolicy = Object.hasOwn(config, "policy");
  const manual = config.generation?.escalation?.mode === "manual";
  // manual first, then policy: a stored policy free_only with mode manual ends as never.
  const hasCheckpoints = isPlainObject(config.limits) && Object.hasOwn(config.limits, "maxPremiumCheckpoints");
  if (!hasPolicy && !manual && !hasCheckpoints) return config;
  const { policy, ...rest } = config;
  const next = { ...rest };
  if (manual) {
    next.generation = { ...(next.generation ?? {}), escalation: { ...(next.generation?.escalation ?? {}), mode: "ask" } };
    noteLegacy("manual", "the removed escalation.mode=manual was migrated to ask (paid stages start only after your approval)");
  }
  if (hasPolicy) {
    if (policy === "free_only") {
      next.generation = { ...(next.generation ?? {}), escalation: { ...(next.generation?.escalation ?? {}), mode: "never" } };
      noteLegacy("policy-free-only", "the removed setting policy=free_only was migrated to Paid models: Never");
    } else noteLegacy("policy-ignored", `the removed setting policy=${JSON.stringify(policy)} is ignored (only Start, the unavailability options and Paid models decide where a stage runs)`);
  }
  if (hasCheckpoints) {
    const { maxPremiumCheckpoints, ...limits } = next.limits;
    next.limits = limits;
  }
  return next;
}

// Bands a role may use; every band when unset.
export function effectiveRoleBands(config, role) {
  const bands = config?.generation?.roleBands?.[role];
  return Array.isArray(bands) && bands.length ? [...bands] : [...ALLOWED.bands];
}

export function validateConfig(cfg) {
  const errors = [];
  if (!cfg || typeof cfg !== "object" || Array.isArray(cfg)) {
    return { ok: false, errors: ["config: missing (pass a plugin options object)"] };
  }
  checkShape(cfg, Object.keys(CONFIG_SHAPE), "config", errors);
  if (cfg.schemaVersion !== 1) errors.push('config.schemaVersion: must be exactly 1');
  if (cfg.enabled !== undefined && typeof cfg.enabled !== "boolean")
    errors.push("config.enabled: must be a boolean");
  if (cfg.language !== undefined && (typeof cfg.language !== "string" || cfg.language.length === 0 ||
      cfg.language.length > 64 || /\s/.test(cfg.language) || /[\u0000-\u001f\u007f]/.test(cfg.language))) {
    errors.push("config.language: one token, 1..64 characters, naming the user's conversation language");
  }

  if (cfg.questions !== undefined) {
    if (!isPlainObject(cfg.questions)) errors.push("config.questions: must be an object {mode}");
    else {
      checkShape(cfg.questions, CONFIG_SHAPE.questions, "questions", errors);
      if (cfg.questions.mode !== undefined && !QUESTION_MODES.includes(cfg.questions.mode)) errors.push(`config.questions.mode: must be one of ${QUESTION_MODES.join(", ")}`);
    }
  }

  if (cfg.writePaths !== undefined && (!Array.isArray(cfg.writePaths) ||
      cfg.writePaths.length > 64 || !cfg.writePaths.every(isWritePath))) {
    errors.push("config.writePaths: up to 64 exact workspace-relative file paths");
  }

  if (cfg.testCommands !== undefined && (!Array.isArray(cfg.testCommands) ||
      cfg.testCommands.length > 16 || !cfg.testCommands.every(isTestCommand))) {
    errors.push("config.testCommands: up to 16 exact shell commands");
  }
  if (cfg.lintCommands !== undefined && (!Array.isArray(cfg.lintCommands) ||
      cfg.lintCommands.length > 16 || !cfg.lintCommands.every(isTestCommand))) {
    errors.push("config.lintCommands: up to 16 exact shell commands");
  }
  if (cfg.testAssertionHelpers !== undefined && (!Array.isArray(cfg.testAssertionHelpers) || cfg.testAssertionHelpers.length > 32 ||
      !cfg.testAssertionHelpers.every((name) => typeof name === "string" && /^[A-Za-z_$][\w$]{0,63}\*?$/.test(name)))) {
    errors.push("config.testAssertionHelpers: up to 32 plain function names, an optional trailing * for a prefix");
  }

  const a = cfg.assessment;
  if (a !== undefined) {
    checkShape(a, CONFIG_SHAPE.assessment, "assessment", errors);
    if (a.url !== undefined) {
      let u;
      try {
        u = new URL(a.url);
      } catch {
        u = null;
      }
      if (!u || !["http:", "https:"].includes(u.protocol))
        errors.push("assessment.url: must be an http(s) URL");
      if (u && u.protocol === "https:" && /[\s]/.test(a.url))
        errors.push("assessment.url: invalid URL");
    }
    if (a.mode !== undefined && !ALLOWED.assessmentModes.includes(a.mode))
      errors.push(`assessment.mode: must be one of ${ALLOWED.assessmentModes.join(", ")}`);
    if (a.timeoutMs !== undefined && !(Number.isInteger(a.timeoutMs) && a.timeoutMs > 0 && a.timeoutMs <= 60000))
      errors.push("assessment.timeoutMs: integer 1..60000");
    if (a.cacheTtlSec !== undefined && !(Number.isInteger(a.cacheTtlSec) && a.cacheTtlSec >= 0 && a.cacheTtlSec <= 3600))
      errors.push("assessment.cacheTtlSec: integer 0..3600");
  }

  if (cfg.problems !== undefined) {
    if (!isPlainObject(cfg.problems)) errors.push("config.problems: must be an object {enabled, central}");
    else {
      checkShape(cfg.problems, CONFIG_SHAPE.problems, "problems", errors);
      for (const key of CONFIG_SHAPE.problems) {
        if (cfg.problems[key] !== undefined && typeof cfg.problems[key] !== "boolean") errors.push(`config.problems.${key}: must be a boolean`);
      }
    }
  }

  const g = cfg.generation;
  if (g !== undefined) {
    checkShape(g, CONFIG_SHAPE.generation, "generation", errors);
    if (g.providerId !== undefined && !/^[a-z0-9][a-z0-9_-]*$/i.test(g.providerId))
      errors.push("generation.providerId: invalid provider id");
    if (g.lanes !== undefined) {
      if (typeof g.lanes !== "object" || g.lanes === null || Array.isArray(g.lanes)) {
        errors.push("generation.lanes: must be an object of lane name -> logical model id");
      } else {
        for (const [k, v] of Object.entries(g.lanes)) {
          if (typeof v !== "string" || !/^[a-z0-9][a-z0-9._-]*(?::[a-z0-9][a-z0-9._/@-]*)?$/i.test(v))
            errors.push(`generation.lanes.${k}: must be a logical or account-qualified model id string`);
        }
      }
    }
    if (g.planDetailByDifficulty !== undefined && typeof g.planDetailByDifficulty !== "boolean")
      errors.push("generation.planDetailByDifficulty: must be a boolean");
    if (g.trivialReview !== undefined) {
      const t = g.trivialReview;
      if (!isPlainObject(t)) errors.push("generation.trivialReview: must be an object {skip, maxChangedFiles, maxChangedLines}");
      else for (const [key, value] of Object.entries(t)) {
        if (key === "skip") { if (typeof value !== "boolean") errors.push("generation.trivialReview.skip: must be a boolean"); }
        else if (key === "maxChangedFiles" || key === "maxChangedLines") {
          if (!Number.isInteger(value) || value < 0 || value > 10000) errors.push(`generation.trivialReview.${key}: must be an integer 0..10000`);
        } else errors.push(`generation.trivialReview.${key}: unknown key (skip, maxChangedFiles, maxChangedLines)`);
      }
    }
    for (const key of ["preChecks", "compressHandoff", "recutStages"]) {
      if (g[key] !== undefined && typeof g[key] !== "boolean") errors.push(`generation.${key}: must be a boolean`);
    }
    if (g.planCritic !== undefined) {
      const c = g.planCritic;
      if (!isPlainObject(c)) errors.push("generation.planCritic: must be an object {enabled, minStages, minDifficulty}");
      else for (const [key, value] of Object.entries(c)) {
        if (key === "enabled") { if (typeof value !== "boolean") errors.push("generation.planCritic.enabled: must be a boolean"); }
        else if (key === "minStages") {
          if (!Number.isInteger(value) || value < 0 || value > 16) errors.push("generation.planCritic.minStages: must be an integer 0..16 (0 = off by stage count)");
        } else if (key === "minDifficulty") {
          if (!TASK_DIFFICULTIES.includes(value)) errors.push(`generation.planCritic.minDifficulty: must be one of ${TASK_DIFFICULTIES.join(", ")}`);
        } else errors.push(`generation.planCritic.${key}: unknown key (enabled, minStages, minDifficulty)`);
      }
    }
    if (g.researchers !== undefined) {
      const c = g.researchers;
      if (!isPlainObject(c)) errors.push("generation.researchers: must be an object {enabled, max}");
      else for (const [key, value] of Object.entries(c)) {
        if (key === "enabled") { if (typeof value !== "boolean") errors.push("generation.researchers.enabled: must be a boolean"); }
        else if (key === "max") {
          if (!Number.isInteger(value) || value < 0 || value > 3) errors.push("generation.researchers.max: must be an integer 0..3 (0 = off)");
        } else errors.push(`generation.researchers.${key}: unknown key (enabled, max)`);
      }
    }
    validateRoutingKeys(g, errors);
    validateStageSkills(g.stageSkills, errors);
    if (g.roleAlternates !== undefined && (typeof g.roleAlternates !== "object" || g.roleAlternates === null))
      errors.push("generation.roleAlternates: must be an object of role -> lane list");
    if (g.capabilityMaxAgeSec !== undefined && !(Number.isInteger(g.capabilityMaxAgeSec) && g.capabilityMaxAgeSec > 0))
      errors.push("generation.capabilityMaxAgeSec: positive integer");
    if (g.capabilityGatewayOrigin !== undefined && !(typeof g.capabilityGatewayOrigin === "string" && g.capabilityGatewayOrigin.length > 0))
      errors.push("generation.capabilityGatewayOrigin: non-empty string");
  }

  const l = cfg.limits;
  if (l !== undefined) {
    checkShape(l, CONFIG_SHAPE.limits, "limits", errors);
    for (const [k, v] of Object.entries(l)) {
      if (k === "parallelReadStages" && !(Number.isInteger(v) && v >= 1 && v <= 4))
        errors.push("limits.parallelReadStages: integer 1..4");
      if (k === "maxStages" && !(Number.isInteger(v) && v >= 1 && v <= 16))
        errors.push("limits.maxStages: integer 1..16");
      if (k === "maxStageAttempts" && !(Number.isInteger(v) && v >= 1 && v <= 4))
        errors.push("limits.maxStageAttempts: integer 1..4");
      if ((k === "maxQualityRevisions" || k === "maxQuestionRounds" || k === "maxReassessments" || k === "maxPaidDispatches") &&
        !(Number.isInteger(v) && v >= 0 && v <= 8))
        errors.push(`limits.${k}: integer 0..8`);
      if (k === "maxSkillQuestionRounds" && !(Number.isInteger(v) && v >= 0 && v <= 12))
        errors.push("limits.maxSkillQuestionRounds: integer 0..12");
      if (k === "maxChildSessionsPerRun" && !(Number.isInteger(v) && v >= 1 && v <= 200))
        errors.push("limits.maxChildSessionsPerRun: integer 1..200");
      if (k === "maxFreeRoutesPerStage" && !(Number.isInteger(v) && v >= 1 && v <= 8))
        errors.push("limits.maxFreeRoutesPerStage: integer 1..8");
      if (k === "maxPaidDispatchesPerDay" && !(Number.isInteger(v) && v >= 0 && v <= 100))
        errors.push("limits.maxPaidDispatchesPerDay: integer 0..100");
      if ((k === "maxRunCostUsd" || k === "maxDailyCostUsd") && !(typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 100000))
        errors.push(`limits.${k}: number 0..100000 (USD, 0 = disabled)`);
      if ((k === "runTimeoutMs" || k === "stageTimeoutMs") && !(Number.isInteger(v) && v > 0))
        errors.push(`limits.${k}: positive integer`);
      if (k === "childRetryMaxWaitMs" && !(Number.isInteger(v) && v >= 1000 && v <= 600000))
        errors.push("limits.childRetryMaxWaitMs: integer 1000..600000 (ms)");
      if (k === "childRetryMaxAttempts" && !(Number.isInteger(v) && v >= 1 && v <= 10))
        errors.push("limits.childRetryMaxAttempts: integer 1..10");
      if (k === "autoResumeOnFreeLock" && typeof v !== "boolean")
        errors.push("limits.autoResumeOnFreeLock: must be a boolean");
      if (k === "lockWaitMaxMs" && !(Number.isInteger(v) && v >= 60000 && v <= 604800000))
        errors.push("limits.lockWaitMaxMs: integer 60000..604800000 (ms)");
    }
  }

  return { ok: errors.length === 0, errors };
}

export function mergeLimits(cfg) {
  const out = { ...LIMITS_DEFAULT };
  if (cfg && cfg.limits && typeof cfg.limits === "object") {
    for (const k of Object.keys(LIMITS_DEFAULT)) {
      if (typeof cfg.limits[k] === "number" || (typeof LIMITS_DEFAULT[k] === "boolean" && typeof cfg.limits[k] === "boolean")) out[k] = cfg.limits[k];
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// Capability snapshot (spec 11.1): operator-produced, trusted-profile data.
// {schemaVersion:1, gatewayOrigin, generatedAt, lanes:{[name]:{priceClass,toolCall,contextTokens,outputTokens,capabilities}}}
// ---------------------------------------------------------------------------

export function validateCapabilitySnapshot(snap, { gatewayOrigin, maxAgeSec, nowMs }) {
  const fail = (reason) => ({ ok: false, reason });
  if (!snap || typeof snap !== "object") return fail("snapshot missing");
  if (snap.schemaVersion !== 1) return fail("snapshot schemaVersion must be 1");
  if (typeof snap.gatewayOrigin !== "string" || typeof snap.generatedAt !== "string")
    return fail("snapshot requires gatewayOrigin and generatedAt");
  if (gatewayOrigin && snap.gatewayOrigin !== gatewayOrigin)
    return fail("snapshot gatewayOrigin does not match the configured provider origin");
  const ts = Date.parse(snap.generatedAt);
  if (Number.isNaN(ts)) return fail("snapshot generatedAt is not UTC ISO 8601");
  if (nowMs - ts > maxAgeSec * 1000) return fail("snapshot is stale (older than capabilityMaxAgeSec)");
  if (nowMs - ts < -15 * 60 * 1000) return fail("snapshot generatedAt is in the future");
  if (!snap.lanes || typeof snap.lanes !== "object") return fail("snapshot lanes missing");
  // Optional additive card fields (schemaVersion stays 1); type-checked when present, unknown fields ignored.
  const isStr = (v) => typeof v === "string";
  const LANE_OPTIONAL = {
    band: isStr, variantOf: isStr, checkedAt: isStr,
    headContextTokens: (v) => typeof v === "number" && Number.isFinite(v) && v >= 0,
    limitsComplete: (v) => typeof v === "boolean",
    families: (v) => Array.isArray(v) && v.every(isStr),
    basis: (v) => v !== null && typeof v === "object" && !Array.isArray(v) && Object.values(v).every(isStr),
  };
  for (const [name, lane] of Object.entries(snap.lanes)) {
    if (!lane || typeof lane !== "object") continue;
    for (const [k, check] of Object.entries(LANE_OPTIONAL)) {
      if (lane[k] !== undefined && !check(lane[k])) return fail(`snapshot lane "${name}": invalid ${k}`);
    }
  }
  if (snap.publicModels !== undefined &&
    !(Array.isArray(snap.publicModels) && snap.publicModels.every((m) => m !== null && typeof m === "object" && !Array.isArray(m))))
    return fail("snapshot publicModels must be an array of objects");
  return { ok: true, lanes: snap.lanes };
}

const BAND_RANK = { free: 0, included: 1, priced: 2 };

// Effective band of a lane card, or null (not usable for any band).
// Conservative: band wins only when it is not cheaper than what legacy priceClass implies (the dearer of the two applies).
export function laneBand(lane) {
  if (!lane || typeof lane !== "object") return null;
  const legacy = lane.priceClass === "free" ? "free" : lane.priceClass === "premium" ? "priced" : null;
  if (lane.band === undefined) return legacy;
  if (!ALLOWED.bands.includes(lane.band)) return null;
  if (lane.priceClass === undefined) return lane.band;
  if (legacy === null) return null; // priceClass mixed/unknown/unrecognised: not verifiably any band
  // legacy premium only says "paid": any paid band satisfies it, a free band contradicts it (then legacy priced applies)
  const floor = legacy === "priced" ? 1 : 0;
  return BAND_RANK[lane.band] >= floor ? lane.band : legacy;
}

// Requested "premium" (legacy) means any paid band: included or priced.
export function laneMatchesBand(lane, band) {
  const b = laneBand(lane);
  if (b === null) return false;
  if (band === "premium") return b === "included" || b === "priced";
  return b === band;
}

export function laneCapability(snapOk, laneName, priceClass = "free") {
  if (!snapOk.ok) return snapOk;
  const lane = snapOk.lanes[laneName];
  if (!lane || typeof lane !== "object") return { ok: false, reason: `lane "${laneName}" missing from snapshot` };
  if (!laneMatchesBand(lane, priceClass)) return { ok: false, reason: `lane "${laneName}" is not price_class=${priceClass} in snapshot` };
  return { ok: true, lane };
}

// ---------------------------------------------------------------------------
// Assessment workflow document (spec 7.1 / 7.3).
// ---------------------------------------------------------------------------

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isText = (value) => typeof value === "string" && value.trim().length > 0;
const isTextList = (value) => Array.isArray(value) && value.every(isText);

const STAGE_FIELDS = {
  id: (v) => isText(v) && v.length <= 48,
  purpose: isText,
  role: (v) => ALLOWED.roles.includes(v),
  depends_on: isTextList,
  recommended_lane: isText,
  model_tier: (v) => ALLOWED.modelTiers.includes(v),
  required_capabilities: isTextList,
  validation: isText,
  escalation_conditions: isTextList,
};

export function validateAssessmentDocument(doc) {
  const errors = [];
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    return { ok: false, errors: ["document is not an object"] };
  }
  // OpenAI-model-style bodies are not assessment documents (spec 7.1: no choices/messages/model/detail).
  for (const forbidden of ["choices", "messages", "model", "detail"]) {
    if (forbidden in doc) errors.push(`document has OpenAI-style field "${forbidden}"`);
  }
  if (!ALLOWED.schemaVersions.includes(doc.schema_version))
    errors.push(`schema_version "${doc.schema_version}" not in allowlist ${ALLOWED.schemaVersions.join(",")}`);
  if (!ALLOWED.policyVersions.includes(doc.policy_version))
    errors.push(`policy_version "${doc.policy_version}" not in allowlist ${ALLOWED.policyVersions.join(",")}`);

  const analysis = doc.analysis;
  if (!isObject(analysis)) {
    errors.push("analysis: must be an object");
  } else {
    for (const key of ["complexity", "risk", "scope", "uncertainty", "verifiability"]) {
      if (!Number.isInteger(analysis[key]) || analysis[key] < 1 || analysis[key] > 5)
        errors.push(`analysis.${key}: must be an integer 1..5`);
    }
    if (!Number.isFinite(analysis.confidence) || analysis.confidence < 0 || analysis.confidence > 1)
      errors.push("analysis.confidence: must be a number 0..1");
    if (!isText(analysis.task_type) || !["none", "recommended", "required"].includes(analysis.decomposition))
      errors.push("analysis: invalid task type or decomposition");
    if ("premium_tier_constraint" in analysis && analysis.premium_tier_constraint !== "premium_required")
      errors.push("analysis: invalid premium tier constraint");
  }

  const metadata = doc.metadata;
  if (!isObject(metadata) || !ALLOWED.assessmentModes.includes(metadata.analysis_mode) ||
      typeof metadata.llm_used !== "boolean" || typeof metadata.fallback_used !== "boolean" ||
      !["classifier_selection", "classifier_lane", "classifier_model"].every((key) => metadata[key] === null || isText(metadata[key])) ||
      !(metadata.classifier_seconds === null || (Number.isFinite(metadata.classifier_seconds) && metadata.classifier_seconds >= 0))) {
    errors.push("metadata: invalid or missing assessment metadata");
  }
  for (const key of ["reassessment_triggers", "signals", "limitations"]) {
    if (!isTextList(doc[key])) errors.push(`${key}: must be an array of strings`);
  }
  if (!isObject(doc.explanations) ||
      !["decomposition", "strategy", "premium_checkpoint"].every((key) => isText(doc.explanations[key]))) {
    errors.push("explanations: invalid or missing assessment explanations");
  }

  const findings = doc.findings;
  if (!Array.isArray(findings) || findings.some((finding) =>
    !isObject(finding) || !["observed", "inferred", "unknown"].includes(finding.basis) ||
    !isText(finding.type) ||
    !["info", "low", "medium", "high", "critical"].includes(finding.severity) ||
    !isText(finding.message) ||
    ("evidence" in finding && !isText(finding.evidence)) ||
    ("suggested_action" in finding && !isText(finding.suggested_action))
  )) {
    errors.push("findings: invalid or missing findings");
  }

  const questions = doc.missing_information;
  if (!Array.isArray(questions) || questions.some((entry) =>
    !isObject(entry) || typeof entry.blocking !== "boolean" ||
    !isText(entry.question)
  )) {
    errors.push("missing_information: invalid or missing questions");
  }

  const rec = doc.recommendation;
  if (!isObject(rec)) {
    errors.push("recommendation: missing");
    return { ok: false, errors };
  }
  if (!ALLOWED.strategies.includes(rec.strategy))
    errors.push(`recommendation.strategy "${rec.strategy}" unknown`);

  if (!["none", "recommended", "required"].includes(rec.premium_checkpoint))
    errors.push("recommendation.premium_checkpoint: invalid or missing");

  const stages = rec.stages;
  if (!Array.isArray(stages) || stages.length < 1 || stages.length > 8) {
    errors.push("recommendation.stages: must contain 1..8 stages");
    return { ok: false, errors };
  }
  const seen = new Set();
  for (const s of stages) {
    if (!isObject(s)) {
      errors.push("stage: not an object");
      continue;
    }
    for (const [field, check] of Object.entries(STAGE_FIELDS)) {
      if (!check(s[field])) errors.push(`stage "${s.id ?? "?"}.${field}" invalid`);
    }
    if (s.difficulty !== undefined && s.difficulty !== null && !["light", "normal", "heavy"].includes(s.difficulty)) {
      errors.push(`stage "${s.id ?? "?"}.difficulty" invalid (light, normal, heavy)`);
    }
    if (!STAGE_FIELDS.id(s.id)) continue;
    if (seen.has(s.id)) errors.push(`stage id "${s.id}" duplicated`);
    seen.add(s.id);
  }
  for (const s of stages) {
    if (!s || typeof s !== "object" || !Array.isArray(s.depends_on)) continue;
    for (const dep of s.depends_on) {
      if (!seen.has(dep)) errors.push(`stage "${s.id}" depends on unknown stage "${dep}"`);
    }
  }

  if (errors.length) return { ok: false, errors };
  // Cycle check + stable topological order.
  const order = topoSort(stages);
  if (!order.ok) {
    return { ok: false, errors: [...errors, `DAG: ${order.reason}`] };
  }
  return {
    ok: true, errors: [], order: order.order, stages, strategy: rec.strategy,
    blocked: questions.some((entry) => entry.blocking),
  };
}

// Stable Kahn topological sort: for equal priority the document list order wins.
export function topoSort(stages) {
  const ids = stages.map((s) => s.id);
  const byId = new Map(ids.map((id) => [id, id]));
  const indeg = new Map(ids.map((id) => [id, 0]));
  const deps = new Map(ids.map((id) => [id, []]));
  for (const s of stages) {
    for (const d of s.depends_on || []) {
      deps.get(s.id).push(d);
      indeg.set(s.id, indeg.get(s.id) + 1);
    }
  }
  const ready = ids.filter((id) => indeg.get(id) === 0);
  const order = [];
  while (ready.length) {
    const id = ready.shift();
    order.push(id);
    for (const other of ids) {
      if (deps.get(other).includes(id)) {
        indeg.set(other, indeg.get(other) - 1);
        if (indeg.get(other) === 0) ready.push(other);
      }
    }
  }
  if (order.length !== ids.length) return { ok: false, reason: "cycle in stage dependencies" };
  return { ok: true, order };
}

// ---------------------------------------------------------------------------
// StageResult (spec 11.2): what a managed child session must return as its
// final JSON object.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Questions (analysis/planning). Shape mirrors OpenCode's native `question` tool: {question, header (<=30
// chars), options:[{label, description}]}; plus `recommended` (an option label or null) and `source`.
// ---------------------------------------------------------------------------

// questions.mode: the set of modes is frozen by owner decision (2026-11-19); a new mode needs an explicit decision.
export const QUESTION_MODES = Object.freeze(["ask", "recommended"]);
export const QUESTION_LIMITS = Object.freeze({ maxQuestions: 4, maxOptions: 6, maxQuestionChars: 400, maxLabelChars: 60, maxDescriptionChars: 200 });
export const SKILL_NAME = /^[a-z0-9][a-z0-9:_-]{0,63}$/;

const oneLine = (value) => String(value ?? "").replace(/\s+/g, " ").trim();

// One question from a document / StageResult entry -> { ok, question } | { ok: false, error }.
// Options may be strings or {label, description}; `recommended` must name one of the options.
export function normalizeQuestion(raw, source, id) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return { ok: false, error: "question: object required" };
  if (typeof raw.question !== "string") return { ok: false, error: 'question field: required string named "question", not "text"' };
  const text = oneLine(raw.question);
  if (!text || text.length > QUESTION_LIMITS.maxQuestionChars) return { ok: false, error: `question text: 1..${QUESTION_LIMITS.maxQuestionChars} chars` };
  if (raw.header !== undefined && raw.header !== null && (typeof raw.header !== "string" || oneLine(raw.header).length > 30)) {
    return { ok: false, error: "question header: string, at most 30 chars" };
  }
  const header = oneLine(raw.header) || text.slice(0, 30).trim();
  const rawOptions = raw.options === undefined || raw.options === null ? [] : raw.options;
  if (!Array.isArray(rawOptions) || rawOptions.length > QUESTION_LIMITS.maxOptions) return { ok: false, error: `question options: array, max ${QUESTION_LIMITS.maxOptions}` };
  const options = [];
  for (const entry of rawOptions) {
    const label = oneLine(typeof entry === "string" ? entry : entry?.label);
    const description = oneLine(typeof entry === "string" ? "" : entry?.description);
    if (!label || label.length > QUESTION_LIMITS.maxLabelChars || description.length > QUESTION_LIMITS.maxDescriptionChars) {
      return { ok: false, error: `question option: label 1..${QUESTION_LIMITS.maxLabelChars} chars, description at most ${QUESTION_LIMITS.maxDescriptionChars}` };
    }
    const value = typeof entry === "object" && isFieldValue(raw.field, entry?.value) ? { value: entry.value } : {};
    options.push({ label, ...value, description });
    if (entry?.recommended === true && raw.recommended == null) {
      return { ok: false, error: 'question recommended: use the option label in "recommended" on the question, not a flag on the option' };
    }
  }
  let recommended = null;
  if (raw.recommended !== undefined && raw.recommended !== null) {
    const label = oneLine(raw.recommended);
    if (typeof raw.recommended !== "string" || !options.some((option) => option.label === label)) return { ok: false, error: "question recommended: must be the label of one of its options" };
    recommended = label;
  }
  return { ok: true, question: { id, question: text, header, ...(CLASSIFICATION_FIELDS.includes(raw.field) ? { field: raw.field } : {}), options, recommended, source } };
}

// Blocking assessment questions -> run questions. Optional document fields: `options` (strings or
// {label, description}) and `recommended` / `default` (an option label). Unusable extras are dropped, never fatal.
export function assessmentQuestions(doc, idPrefix = "q1") {
  const out = [];
  for (const entry of Array.isArray(doc?.missing_information) ? doc.missing_information : []) {
    if (!entry || entry.blocking !== true) continue;
    const base = { question: String(entry.question ?? "").slice(0, QUESTION_LIMITS.maxQuestionChars), header: entry.header, field: entry.id };
    const id = `${idPrefix}.${out.length + 1}`;
    const rec = entry.recommended ?? entry.default;
    let normalized = normalizeQuestion({ ...base, options: entry.options, recommended: rec }, "assessment", id);
    if (!normalized.ok) normalized = normalizeQuestion({ ...base, options: entry.options }, "assessment", id);
    if (!normalized.ok) normalized = normalizeQuestion({ question: base.question, field: base.field }, "assessment", id);
    if (normalized.ok) out.push(normalized.question);
  }
  return out.slice(0, QUESTION_LIMITS.maxQuestions);
}

// Skill names per role -> pushes validation errors.
export function validateStageSkills(value, errors) {
  if (value === undefined) return;
  if (!isPlainObject(value)) { errors.push("generation.stageSkills: must be an object of role -> skill name list"); return; }
  for (const [role, list] of Object.entries(value)) {
    if (!ALLOWED.roles.includes(role)) errors.push(`generation.stageSkills.${role}: unknown role`);
    if (!Array.isArray(list) || list.length > 16 || list.some((name) => typeof name !== "string" || !SKILL_NAME.test(name))) {
      errors.push(`generation.stageSkills.${role}: up to 16 skill names matching ${SKILL_NAME}`);
    }
  }
}

// Verification-by-plan: the planner (or the implementer when there is no planner) names how the change is verified.
// { commands: [{command, purpose}], testsToAdd: [relative paths], none?: {reason} }. Bounded; paths are relative.
export const VERIFICATION_LIMITS = Object.freeze({ maxCommands: 8, maxTests: 12, commandChars: 512, purposeChars: 200, reasonChars: 300 });

export function validateVerification(value, errors, at = "verification") {
  if (!value || typeof value !== "object" || Array.isArray(value)) { errors.push(`${at}: object`); return; }
  for (const key of Object.keys(value)) if (!["commands", "testsToAdd", "none"].includes(key)) errors.push(`${at}.${key}: unknown key`);
  const L = VERIFICATION_LIMITS;
  const commands = value.commands ?? [];
  if (!Array.isArray(commands) || commands.length > L.maxCommands) errors.push(`${at}.commands: array, max ${L.maxCommands}`);
  else for (const entry of commands) {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) { errors.push(`${at}.commands item: object`); continue; }
    const cmd = entry.command;
    if (typeof cmd !== "string" || !cmd.trim() || cmd !== cmd.trim() || cmd.length > L.commandChars || /[\r\n\x00]/.test(cmd)) errors.push(`${at}.commands[].command: one trimmed line, 1..${L.commandChars} chars`);
    if (typeof entry.purpose !== "string" || !entry.purpose.trim() || entry.purpose.length > L.purposeChars) errors.push(`${at}.commands[].purpose: string, 1..${L.purposeChars} chars`);
  }
  const tests = value.testsToAdd ?? [];
  if (!Array.isArray(tests) || tests.length > L.maxTests) errors.push(`${at}.testsToAdd: array, max ${L.maxTests}`);
  else if (!tests.every((p) => isWritePath(p))) errors.push(`${at}.testsToAdd: relative project paths`);
  if (value.none !== undefined) {
    const reason = value.none?.reason;
    if (!value.none || typeof value.none !== "object" || Array.isArray(value.none) || typeof reason !== "string" || !reason.trim() || reason.length > L.reasonChars) {
      errors.push(`${at}.none: { reason: string, 1..${L.reasonChars} chars }`);
    } else if (Array.isArray(commands) && commands.length) errors.push(`${at}: "none" and commands are exclusive`);
  } else if (Array.isArray(commands) && !commands.length) errors.push(`${at}: name at least one command, or give none.reason`);
}

// StageResult.environment_issues: [{what, tried, impact, suggestion?}], at most 5, strings of at most 300 characters. The
// problems journal records them; they never change the stage status, so a wrong shape is a WARNING (the item is ignored
// or cut), never an error that would fail an otherwise good stage.
export const ENV_ISSUE_LIMITS = Object.freeze({ maxItems: 5, maxText: 300 });
export function environmentIssueWarnings(value) {
  if (value === undefined) return [];
  if (!Array.isArray(value)) return ["environment_issues: array of {what, tried, impact, suggestion?} expected; ignored"];
  const warnings = [];
  if (value.length > ENV_ISSUE_LIMITS.maxItems) warnings.push(`environment_issues: max ${ENV_ISSUE_LIMITS.maxItems} items; the rest is ignored`);
  value.slice(0, ENV_ISSUE_LIMITS.maxItems).forEach((item, index) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) { warnings.push(`environment_issues[${index}]: object expected; ignored`); return; }
    if (typeof item.what !== "string" || !item.what.trim()) { warnings.push(`environment_issues[${index}].what: required string; ignored`); return; }
    for (const key of ["tried", "impact", "suggestion"]) {
      if (item[key] !== undefined && typeof item[key] !== "string") warnings.push(`environment_issues[${index}].${key}: string expected; dropped`);
      else if (typeof item[key] === "string" && item[key].length > ENV_ISSUE_LIMITS.maxText) warnings.push(`environment_issues[${index}].${key}: cut at ${ENV_ISSUE_LIMITS.maxText} characters`);
    }
  });
  return warnings;
}

const LIST_TEXT_KEYS = ["text", "step", "description", "title", "action", "summary", "what", "name"];
function listEntryText(entry) {
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) return entry;
  const key = LIST_TEXT_KEYS.find((k) => typeof entry[k] === "string" && entry[k].trim());
  return key === undefined ? entry : entry[key].trim();
}

export function validateStageResult(result, stageId, role) {
  const errors = [];
  if (!result || typeof result !== "object" || Array.isArray(result)) {
    return { ok: false, errors: ["result is not a JSON object"] };
  }
  const warnings = environmentIssueWarnings(result.environment_issues);
  if (result.stageId !== stageId) errors.push(`stageId must equal "${stageId}"`);
  // "skipped" is the qa-explorer's alone: the application could not be reached, so nothing was walked (a skipReason says what was tried).
  const skipped = role === "qa-explorer" && result.status === "skipped";
  if (!skipped && !["pass", "changes", "blocked", "needs_input"].includes(result.status))
    errors.push('status must be pass|changes|blocked|needs_input');
  if (skipped) {
    if (typeof result.skipReason !== "string" || !result.skipReason.trim() || result.skipReason.length > 400) errors.push('status skipped requires "skipReason": what was tried, 1..400 chars');
    if ((result.findings ?? []).some((f) => f?.severity === "critical")) errors.push("a skipped walk-through has nothing walked: no critical finding");
  }
  if (typeof result.summary !== "string" || result.summary.length === 0 || result.summary.length > 1200)
    errors.push("summary: required string, 1..1200 chars");

  const evidence = result.evidence ?? [];
  if (!Array.isArray(evidence) || evidence.length > 12) errors.push("evidence: array, max 12");
  else for (const e of evidence) {
    if (!e || typeof e !== "object") errors.push("evidence item: object");
    else if (!ALLOWED.evidenceKinds.includes(e.kind)) errors.push(`evidence kind "${e.kind}" invalid`);
    else if (typeof e.ref !== "string" || !e.ref) errors.push("evidence ref: required string");
    else if (typeof e.observation !== "string") errors.push("evidence observation: required string");
  }

  const findings = result.findings ?? [];
  if (!Array.isArray(findings) || findings.length > 10) errors.push("findings: array, max 10");
  else for (const f of findings) {
    if (!f || typeof f !== "object") errors.push("finding: object");
    else if (!ALLOWED.severities.includes(f.severity)) errors.push(`finding severity "${f.severity}" invalid`);
    else if (typeof f.message !== "string") errors.push("finding message: required string");
    else if (f.file !== undefined && typeof f.file !== "string") errors.push("finding file: string");
    else if (f.source !== undefined && typeof f.source !== "string") errors.push("finding source: string");
    else if (f.proposedFix !== undefined && typeof f.proposedFix !== "string") errors.push("finding proposedFix: string");
  }

  const unverified = result.unverified ?? [];
  if (!Array.isArray(unverified) || !unverified.every((x) => typeof x === "string"))
    errors.push("unverified: array of strings");

  if (result.questions !== undefined) {
    if (!Array.isArray(result.questions) || result.questions.length > QUESTION_LIMITS.maxQuestions) errors.push(`questions: array, max ${QUESTION_LIMITS.maxQuestions}`);
    else result.questions.forEach((entry, index) => {
      const normalized = normalizeQuestion(entry, "planner", `q${index + 1}`);
      if (!normalized.ok) errors.push(`questions[${index}]: ${normalized.error}`);
    });
  }

  // needs_input = the stage stops to ask the user (dialog-style skills): meaningless without questions, and the
  // role-specific result fields are not due yet (they come with the final StageResult after the answers).
  if (result.status === "needs_input") {
    if (!(Array.isArray(result.questions) && result.questions.length)) errors.push('status needs_input requires a non-empty "questions" array');
    return { ok: errors.length === 0, errors, warnings };
  }

  // Role-specific extras.
  const isPlanning =["planner", "architect", "researcher", "analyst", "reporter", "scout", "explorer"].includes(role);
  if (isPlanning) {
    for (const field of ["scope", "steps", "acceptance"]) {
      // Measured 2026-12-12: a model wrote `steps` as objects ({"step": "...", "file": "..."}) and the run was cancelled on
      // a list that said the right thing. An object that carries its text under one obvious key is read as that text.
      if (Array.isArray(result[field])) result[field] = result[field].map(listEntryText);
      if (!Array.isArray(result[field]) || result[field].length === 0)
        errors.push(`planning field "${field}": non-empty array required`);
      else if (!result[field].every((x) => typeof x === "string")) errors.push(`planning field "${field}": strings`);
    }
  }
  if (role === "implementer") {
    if (!Array.isArray(result.changedPaths) || !result.changedPaths.every((x) => typeof x === "string"))
      errors.push("implementer field \"changedPaths\": array of relative path strings");
  }
  if (result.verification !== undefined && (role === "implementer" || isPlanning)) validateVerification(result.verification, errors);
  if (role === "tester") {
    const tests = result.tests;
    const reason = result.noTestsReason;
    if (reason !== undefined && (typeof reason !== "string" || !reason.trim() || reason.length > VERIFICATION_LIMITS.reasonChars)) errors.push(`tester field "noTestsReason": string, 1..${VERIFICATION_LIMITS.reasonChars} chars`);
    if (Array.isArray(tests) && tests.length === 0 && typeof reason === "string" && reason.trim()) { /* no checks exist: an explicit reason stands in for the list */ }
    else if (!Array.isArray(tests) || tests.length === 0) errors.push('tester field "tests": non-empty array required (or "noTestsReason" when no checks exist)');
    else for (const t of tests) {
      if (!t || typeof t !== "object") errors.push("tests item: object");
      else if (typeof t.command !== "string" || !t.command) errors.push("tests[].command: string");
      else if (!Number.isInteger(t.exitCode)) errors.push("tests[].exitCode: integer");
      else if (!ALLOWED.testStatuses.includes(t.status)) errors.push(`tests[].status "${t.status}" invalid`);
    }
  }
  return { ok: errors.length === 0, errors, warnings };
}

// Extract the final JSON object from a stage's concatenated text output.
// Skip an entire top-level candidate, including strings and nested values.
// An unterminated outer value must never expose a nested object as a result.
function matchContainer(text, start) {
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') inStr = true;
    else if (ch === "{" || ch === "[") depth++;
    else if (ch === "}" || ch === "]") {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

export function extractFinalJson(text) {
  if (typeof text !== "string" || !text) return { ok: false, reason: "empty text" };
  const invalid = { ok: false, reason: "no valid final JSON object in output" };
  const candidates = /[[{]/g;
  // A StageResult is the last complete top-level OBJECT; a later complete array (prose "[1]", "[appendix]")
  // is not the result. An unterminated candidate still fails the whole scan: taking a nested or an earlier
  // object out of it would be the rescue the task forbids.
  let last = "";
  for (let hit; (hit = candidates.exec(text));) {
    const end = matchContainer(text, hit.index);
    if (end === -1) return invalid;
    const span = text.slice(hit.index, end + 1);
    if (span.startsWith("{")) last = span;
    candidates.lastIndex = end + 1;
  }
  if (!last) return invalid;
  try { return { ok: true, value: JSON.parse(last) }; } catch { return invalid; }
}

// ---------------------------------------------------------------------------
// Workspace identity for the run record key (spec 7.3).
// ---------------------------------------------------------------------------

export function workspaceIdentity(worktree, directory) {
  // Normalize to a stable string; no secrets, no volatile parts.
  return [String(worktree || "").replace(/[\\]+/g, "/").replace(/\/+$/, ""), String(directory || "").replace(/[\\]+/g, "/").replace(/\/+$/, "")].join("|");
}

// ---------------------------------------------------------------------------
// Task classification (assessment mode "model"): the document's additive `task` block, and the user's answers to its
// three blocking questions mapped back to context.classification.
// ---------------------------------------------------------------------------

export const TASK_KINDS = Object.freeze(["research", "review", "plan", "debug", "change"]);
export const TASK_DIFFICULTIES = Object.freeze(["light", "normal", "heavy"]);
export const CLASSIFIED_BY = Object.freeze(["model", "user", "heuristic"]);
// The placeholder stage the door sends while it waits for the user's classification: it is never run.
export const CLASSIFICATION_PLACEHOLDER_STAGE = "await-classification";

// null when the document has no `task` block (heuristic / auto modes, or an older door).
export function taskInfoOf(doc) {
  const task = doc?.task;
  if (!isPlainObject(task)) return null;
  const text = (value, max) => (typeof value === "string" && value.trim() ? value.trim().slice(0, max) : null);
  return {
    kind: TASK_KINDS.includes(task.kind) ? task.kind : null,
    writes: typeof task.writes === "boolean" ? task.writes : null,
    difficulty: TASK_DIFFICULTIES.includes(task.difficulty) ? task.difficulty : null,
    classifiedBy: CLASSIFIED_BY.includes(task.classified_by) ? task.classified_by : null,
    confidence: typeof task.confidence === "string" || Number.isFinite(task.confidence) ? task.confidence : null,
    reason: text(task.reason, 240),
    needsInput: task.needs_input === true,
  };
}

const lower = (value) => String(value ?? "").replace(RECOMMENDED_LABEL_SUFFIX, "").toLowerCase();
const RECOMMENDED_LABEL_SUFFIX = /\s*\(recommended\)\s*$/i;

export const CLASSIFICATION_FIELDS = Object.freeze(["kind", "writes", "difficulty"]);
export const CLASSIFICATION_NOTE_MAX_CHARS = 500;
export const CLASSIFICATION_NOTES_MAX = 3;

// The classification field a question asks, from the door's stable question id (`kind`, `writes`, `difficulty`) that
// normalizeQuestion keeps as `field`. Never from the question's text: header, question and labels are for display and may be
// in any language. A question without a valid id is not a classification question.
export function questionField(question) {
  return CLASSIFICATION_FIELDS.includes(question?.field) ? question.field : null;
}

// Is `value` a canonical value of the field: a task kind, a real boolean, a difficulty.
export function isFieldValue(field, value) {
  if (field === "kind") return TASK_KINDS.includes(value);
  if (field === "writes") return typeof value === "boolean";
  if (field === "difficulty") return TASK_DIFFICULTIES.includes(value);
  return false;
}

// An answer that is exactly a canonical value (the token itself), or undefined. No other word is read.
function canonicalToken(field, text) {
  const t = lower(text).trim();
  if (field === "writes") return t === "true" ? true : t === "false" ? false : undefined;
  return isFieldValue(field, t) ? t : undefined;
}

// One field from one answer string: { value } when the answer is an offered option's label (-> that option's machine value) or
// a canonical token; { note } when it is anything else (free text, in any language): it is NOT parsed, it goes to the
// classifier model as context.classification_notes. `{}` for an empty answer.
function readField(question, field, text) {
  const t = lower(text).trim();
  if (!t) return {};
  const option = (question.options ?? []).find((o) => lower(o.label).trim() === t);
  if (option && isFieldValue(field, option.value)) return { value: option.value };
  const token = canonicalToken(field, t);
  if (token !== undefined) return { value: token };
  return { note: String(text).replace(/\s+/g, " ").trim().slice(0, CLASSIFICATION_NOTE_MAX_CHARS) };
}

// kind and writes: a change needs writes (that is the only contradiction). research, review and plan may write what they
// need (a test that confirms a finding, a probe script, the report or plan file), debug may be either.
export function classificationConflict(values) {
  const { kind, writes } = values ?? {};
  if (kind === "change" && writes === false) return `task kind "change" contradicts "change files: no"`;
  return null;
}

// questions: the normalized assessment questions that were asked ({ question, header, field, options: [{label, value, description}] });
// answers: [{ question: <text>, answer: [<label or free text>] }]. NEVER reads a question's `recommended` option: that is
// only for a recorded assumption (whose own answer is the recommended label). Each field is read from the user's own
// answer by the question's id and the option's value; free text is not read here, it is returned in `notes`.
// Returns { values: {kind?, writes?, difficulty?}, notes: {field: <free text>}, unresolved: [field], conflict: string|null, classification }.
export function readClassificationAnswers(questions, answers) {
  const values = {};
  const notes = {};
  const seen = new Set();
  for (const question of Array.isArray(questions) ? questions : []) {
    const field = questionField(question);
    if (!field || seen.has(field)) continue;
    seen.add(field);
    const entry = [...(Array.isArray(answers) ? answers : [])].reverse().find((a) => lower(a?.question).trim() === lower(question.question).trim());
    for (const text of Array.isArray(entry?.answer) ? entry.answer : []) {
      const read = readField(question, field, text);
      if (read.value !== undefined) { values[field] = read.value; delete notes[field]; break; }
      if (read.note && notes[field] === undefined) notes[field] = read.note;
    }
  }
  const unresolved = CLASSIFICATION_FIELDS.filter((field) => values[field] === undefined);
  const conflict = classificationConflict(values);
  const classification = !unresolved.length && !conflict ? { kind: values.kind, writes: values.writes, difficulty: values.difficulty } : null;
  return { values, notes, unresolved, conflict, classification };
}

// The door's context.classification_notes for a partly free-text classification: every field the user answered, the offered
// options and canonical tokens with their value (the user's own decision), free text with value null.
export function classificationNotesFor(partial, freeNotes) {
  const out = [];
  for (const field of CLASSIFICATION_FIELDS) {
    if (typeof freeNotes?.[field] === "string" && freeNotes[field]) out.push({ field, answer: freeNotes[field], value: null });
    else if (isFieldValue(field, partial?.[field])) out.push({ field, answer: String(partial[field]), value: partial[field] });
  }
  return out;
}

// The classification when all three can be read from the answers and agree, else null (never guessed).
export function classificationFromAnswers(questions, answers) {
  return readClassificationAnswers(questions, answers).classification;
}
