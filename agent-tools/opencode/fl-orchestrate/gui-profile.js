// The profile the Settings page saves. Pure and browser-safe: the GUI bundle imports it, so no node: modules here.
import { migrateLegacyRoutes } from "./route-migration.js";
import { isTestCommand } from "./contracts.js";

// What the page shows for the effective `escalation.mode` ("Paid models": never | ask | auto). The removed routing
// policy no longer exists: a stored policy free_only has already been migrated to mode never when the config was loaded.
export function shownPaidSettings(mode) {
  return { paid: mode === "never" ? "never" : mode === "auto" ? "auto" : "ask" };
}

// `profile` is the saved profile as loaded, `edits` what the page holds now, `loadedPaid` the paid-models value it
// showed. The profile's own legacy routing keys (roleLanes, roleModels, paidRoleLanes, ...) are migrated into roleRoutes
// here (`edits.laneBands`: lane -> card band, for paidRoleLanes) and never written back. The paid mode decides whether paid models may run, so it is written only when the user changed it on this
// page; otherwise the saved profile keeps whatever it had (or nothing, and the default holds). `edits.paid` is
// optional (never | ask | auto). The removed `policy` key never survives a save: a stored policy free_only is written
// as mode never first.
export function buildSavedProfile(profile, edits, loadedPaid) {
  const base = profile && typeof profile === "object" && !Array.isArray(profile) ? profile : {};
  const next = {
    ...base,
    schemaVersion: 1,
    generation: {
      ...migrateLegacyRoutes(base.generation ?? {}, { bandOf: (lane) => edits.laneBands?.[lane] ?? null }).generation,
    },
    limits: { ...(base.limits ?? {}), maxPaidDispatches: edits.maxPaidDispatches },
  };
  delete next.writePaths;
  delete next.testCommands;
  delete next.lintCommands;
  // The test commands the user added on this page (edits.testCommands) are the one allowlist the page writes; none given: not saved.
  if (Array.isArray(edits.testCommands) && edits.testCommands.length && edits.testCommands.length <= MAX_TEST_COMMANDS && edits.testCommands.every(isTestCommand)) {
    next.testCommands = [...new Set(edits.testCommands)];
  }
  delete next.policy;
  if (edits.paid !== undefined) {
    const stored = base.generation?.escalation?.mode;
    const changed = edits.paid !== loadedPaid;
    // Any stored mode that differs from the shown one is replaced (a removed "manual" included).
    const differs = stored !== undefined && stored !== edits.paid;
    // Never must reach the profile even when it came only from a stored policy free_only (dropped above).
    const needsNever = edits.paid === "never" && stored !== "never";
    if (changed || differs || needsNever) {
      next.generation = { ...next.generation, escalation: { ...(base.generation?.escalation ?? {}), mode: edits.paid } };
    }
  }
  return next;
}

// Test commands: an exact allowlist for the tester (no wildcards). The page offers the commands the project itself
// declares (project-facts discoverTestHints) as a one-click add; a suggestion is never enabled on its own.
export const MAX_TEST_COMMANDS = 16;

// Suggestions that are not enabled yet: [{ command, source }].
export function testCommandOffers(enabled, hints) {
  const have = new Set(Array.isArray(enabled) ? enabled : []);
  return (Array.isArray(hints) ? hints : []).filter((h) => h && isTestCommand(h.command) && !have.has(h.command));
}

// The enabled list after adding one command: { commands } or { error }.
export function addTestCommand(enabled, command) {
  const list = Array.isArray(enabled) ? enabled.filter(isTestCommand) : [];
  if (!isTestCommand(command)) return { error: "not an exact command (no wildcards, no line breaks, at most 512 characters)" };
  if (list.includes(command)) return { commands: list };
  if (list.length >= MAX_TEST_COMMANDS) return { error: `at most ${MAX_TEST_COMMANDS} test commands` };
  return { commands: [...list, command] };
}

// Questions mode shown by the page (ask | recommended); the default is ask.
export const DEFAULT_QUESTIONS_MODE = "ask";
export const STAGE_SKILL_ROLES = Object.freeze(["planner", "implementer", "reviewer", "tester"]);
const SKILL_NAME = /^[a-z0-9][a-z0-9:_-]{0,63}$/;

// "a, b ,c" -> ["a","b","c"]; a text with a name that is not a valid skill name gives { error }.
export function parseSkillList(text) {
  const names = String(text ?? "").split(",").map((name) => name.trim()).filter(Boolean);
  const bad = names.find((name) => !SKILL_NAME.test(name));
  if (bad !== undefined) return { error: bad };
  return { names: [...new Set(names)] };
}

// The skills row of the page: the saved role -> names map as a comma-separated text per page role.
export function skillTexts(stageSkills) {
  return Object.fromEntries(STAGE_SKILL_ROLES.map((role) => [role, (Array.isArray(stageSkills?.[role]) ? stageSkills[role] : []).join(", ")]));
}

// Skills OpenCode itself discovers (client.skill.list): [{ id, name, description }] -> sorted picker entries
// [{ id, description }] (valid skill ids only; the folder-name id is what the skill tool and stageSkills use).
export function discoveredSkills(list) {
  const seen = new Set();
  const out = [];
  for (const item of Array.isArray(list) ? list : []) {
    const id = String(item?.id ?? "").trim();
    if (!SKILL_NAME.test(id) || seen.has(id)) continue;
    seen.add(id);
    out.push({ id, description: String(item?.description ?? "").replace(/\s+/g, " ").trim().slice(0, 240) });
  }
  return out.sort((x, y) => x.id.localeCompare(y.id));
}

// Picker options for one role: the discovered skills not yet chosen for it.
export function skillPickerOptions(discovered, text) {
  const chosen = new Set(parseSkillList(text).names ?? []);
  return discovered.filter((skill) => !chosen.has(skill.id)).map((skill) => ({ title: skill.id, value: skill.id, description: skill.description || undefined }));
}

// Chips of a role's comma-separated text; known = OpenCode lists the skill (null when the list is unavailable: no warning).
export function skillChips(text, discovered) {
  const parsed = parseSkillList(text);
  const names = parsed.names ?? String(text ?? "").split(",").map((name) => name.trim()).filter(Boolean);
  const known = Array.isArray(discovered) && discovered.length ? new Set(discovered.map((skill) => skill.id)) : null;
  return names.map((name) => ({ name, known: known ? known.has(name) : null }));
}

export function addSkillToText(text, id) {
  const names = String(text ?? "").split(",").map((name) => name.trim()).filter(Boolean);
  return names.includes(id) ? names.join(", ") : [...names, id].join(", ");
}

export function removeSkillFromText(text, id) {
  return String(text ?? "").split(",").map((name) => name.trim()).filter((name) => name && name !== id).join(", ");
}

// Page edits for the two new settings -> profile. Both follow the "write only if changed" rule: `loaded` holds what the
// page showed after loading ({ questionsMode, skillTexts }), `edits` what it holds now ({ questionsMode, skillTexts }).
// A saved profile that already holds a different value is brought in line with the page, never left stale.
export function applyQuestionAndSkillEdits(profile, edits, loaded = {}) {
  const base = profile && typeof profile === "object" && !Array.isArray(profile) ? profile : {};
  const next = { ...base };
  if (edits.questionsMode !== undefined) {
    const stored = base.questions?.mode;
    if (edits.questionsMode !== loaded.questionsMode || (stored !== undefined && stored !== edits.questionsMode)) {
      next.questions = { ...(base.questions ?? {}), mode: edits.questionsMode };
    }
  }
  if (edits.skillTexts !== undefined) {
    const changedRoles = STAGE_SKILL_ROLES.filter((role) => (edits.skillTexts[role] ?? "") !== (loaded.skillTexts?.[role] ?? ""));
    if (changedRoles.length) {
      const stageSkills = { ...(base.generation?.stageSkills ?? {}) };
      for (const role of changedRoles) {
        const parsed = parseSkillList(edits.skillTexts[role]);
        if (parsed.error !== undefined) throw new Error(`${role}: "${parsed.error}" is not a valid skill name (lowercase letters, digits, : _ -)`);
        if (parsed.names?.length) stageSkills[role] = parsed.names; else delete stageSkills[role];
      }
      next.generation = { ...(next.generation ?? {}), stageSkills };
    }
  }
  return next;
}

// ---------------------------------------------------------------------------
// Two paid columns per role (Subscription = band included, Balance = band priced), the per-role "Start" select,
// the Limits section and escalation.onPaidUnavailable. All pure; gui.tsx only holds the signals.
// ---------------------------------------------------------------------------

const clone = (value) => JSON.parse(JSON.stringify(value));

export const PAID_COLUMNS = Object.freeze(["included", "priced"]);
// Difficulty tier of one paid column: the column key of the heavy select is `${band}:heavy` (the plain band is the
// Default / "Normal tasks" route). There is no light tier for paid routes.
export const TIER_KEYS = Object.freeze(["heavy"]);
const isTiered = (route) => route && typeof route === "object" && route.lane === undefined && route.providerID === undefined && route.modelID === undefined &&
  (Object.hasOwn(route, "default") || Object.hasOwn(route, "heavy"));
export const START_FREE_FIRST = "free_first";
export const START_PAID = "paid_first";
export const DEFAULT_ON_PAID_UNAVAILABLE = "wait";
export const DEFAULT_ON_FREE_UNAVAILABLE = "wait";
// The roleBands list the page writes for "paid straight away".
export const PAID_START_BANDS = Object.freeze(["included", "priced"]);

// A stored roleBands[role] -> what the Start select shows. Absent, or any list that still contains free, starts with
// the free band; a list without free (["included"], ["included","priced"]) starts on a paid one.
export function shownStart(bands) {
  return Array.isArray(bands) && bands.length > 0 && !bands.includes("free") ? START_PAID : START_FREE_FIRST;
}

// A column value: { lane, variant? } (gateway lane) | { providerID, modelID, variant? } (direct model) | null.
export function normalizeChoice(route) {
  if (!route || typeof route !== "object") return null;
  if (typeof route.lane === "string" && route.lane) {
    const choice = { lane: route.lane };
    if (typeof route.variant === "string" && route.variant) choice.variant = route.variant;
    return choice;
  }
  if (typeof route.providerID === "string" && typeof route.modelID === "string" && route.providerID && route.modelID) {
    const choice = { providerID: route.providerID, modelID: route.modelID };
    if (typeof route.variant === "string" && route.variant) choice.variant = route.variant;
    return choice;
  }
  return null;
}
export const sameChoice = (a, b) => JSON.stringify(normalizeChoice(a)) === JSON.stringify(normalizeChoice(b));

// The roles the core (analyzer) emits, in the order the page lists them. Other roles are shown only when the user
// already has routes for them (then with a "not emitted by the analyzer" note).
export const EMITTED_ROLES = Object.freeze(["researcher", "planner", "test-designer", "implementer", "tester", "reviewer", "security-reviewer", "qa-explorer", "debugger"]);
export function shownRoles(effective) {
  const stored = effective && typeof effective === "object" && effective.roleRoutes && typeof effective.roleRoutes === "object" ? effective.roleRoutes : {};
  const extra = Object.keys(stored).filter((role) => !EMITTED_ROLES.includes(role) && stored[role] && typeof stored[role] === "object" &&
    ((Array.isArray(stored[role].free) && stored[role].free.length > 0) || stored[role].included || stored[role].priced)).sort();
  return [...EMITTED_ROLES.map((role) => ({ role, emitted: true })), ...extra.map((role) => ({ role, emitted: false }))];
}

// Ordered free list editing (pure; the page holds the list in a signal).
const choiceKeyOf = (c) => JSON.stringify(normalizeChoice(c));
export const freeListAdd = (list, choice) => {
  const c = normalizeChoice(choice);
  return !c || list.some((x) => choiceKeyOf(x) === choiceKeyOf(c)) ? [...list] : [...list, c];
};
export const freeListRemove = (list, index) => list.filter((_, i) => i !== index);
export const freeListMove = (list, index, delta) => {
  const to = index + delta;
  if (index < 0 || index >= list.length || to < 0 || to >= list.length) return [...list];
  const next = [...list];
  [next[index], next[to]] = [next[to], next[index]];
  return next;
};
export const freeListReplace = (list, index, choice) => {
  const c = normalizeChoice(choice);
  return c ? list.map((x, i) => (i === index ? c : x)) : freeListRemove(list, index);
};

// What the page shows per role after loading, from the effective settings (roleRoutes only; the server has already
// migrated the legacy keys into it):
//   columns[role].free              the ordered free list of choices
//   columns[role][included|priced]  the choice shown in the paid column ([band:heavy] the heavy tier)
//   start[role]                     START_FREE_FIRST | START_PAID
export function loadRoleColumns(effective, roles) {
  const e = effective && typeof effective === "object" ? effective : {};
  const columns = {};
  const start = {};
  for (const role of roles) {
    const cols = { free: [], included: null, priced: null };
    const storedFree = e.roleRoutes?.[role]?.free;
    cols.free = (Array.isArray(storedFree) ? storedFree : storedFree ? [storedFree] : []).map(normalizeChoice).filter(Boolean);
    for (const band of PAID_COLUMNS) {
      const stored = e.roleRoutes?.[role]?.[band];
      if (isTiered(stored)) {
        cols[band] = normalizeChoice(stored.default);
        for (const tier of TIER_KEYS) cols[`${band}:${tier}`] = normalizeChoice(stored[tier]);
      } else cols[band] = normalizeChoice(stored);
    }
    columns[role] = cols;
    start[role] = shownStart(e.roleBands?.[role]);
  }
  return { columns, start, roleBands: clone(e.roleBands ?? {}), escalation: clone(e.escalation ?? {}) };
}

// Applies the page's routing edits to the profile built by buildSavedProfile. Write-only-if-changed: a role's
// free list or paid column is written when it changed (an emptied free list is written as [] so a legacy route in the
// project options cannot come back); roleBands only when the user touched the role; onPaidUnavailable only when
// changed or stale.
//   edits  { columns, start, onPaidUnavailable }          the page now
//   loaded { columns, start, onPaidUnavailable, roleBands, escalation }  what the page showed after loading
//          (roleBands / escalation: the effective objects, the baseline for the whole-object replacement)
export function applyRoutingEdits(profile, edits, loaded) {
  const base = profile && typeof profile === "object" && !Array.isArray(profile) ? profile : {};
  const next = { ...base, generation: { ...(base.generation ?? {}) } };
  const gen = next.generation;
  for (const role of Object.keys(edits.columns ?? {})) {
    const startChanged = edits.start?.[role] !== loaded.start?.[role];
    let touched = startChanged;
    const curFree = (edits.columns[role]?.free ?? []).map(normalizeChoice).filter(Boolean);
    const wasFree = (loaded.columns?.[role]?.free ?? []).map(normalizeChoice).filter(Boolean);
    if (JSON.stringify(curFree) !== JSON.stringify(wasFree)) {
      gen.roleRoutes = { ...(gen.roleRoutes ?? {}), [role]: { ...(gen.roleRoutes?.[role] ?? {}), free: clone(curFree) } };
    }
    for (const band of PAID_COLUMNS) {
      const cur = normalizeChoice(edits.columns[role]?.[band]);
      const was = normalizeChoice(loaded.columns?.[role]?.[band]);
      // The heavy select only counts together with a Default route; empty = Default's model.
      const tiers = {};
      let tiersChanged = false;
      for (const tier of TIER_KEYS) {
        const key = `${band}:${tier}`;
        const tcur = normalizeChoice(edits.columns[role]?.[key]);
        if (!sameChoice(tcur, loaded.columns?.[role]?.[key])) tiersChanged = true;
        if (tcur) tiers[tier] = tcur;
      }
      const changed = !sameChoice(cur, was) || tiersChanged;
      if (!changed) continue;
      touched = true;
      if (cur) {
        // Only Default: the single-route shape (backward compatible); with a heavy route: { default, heavy }.
        const route = Object.keys(tiers).length ? { default: clone(cur), ...clone(tiers) } : clone(cur);
        gen.roleRoutes = { ...(gen.roleRoutes ?? {}), [role]: { ...(gen.roleRoutes?.[role] ?? {}), [band]: route } };
      } else {
        gen.roleRoutes = { ...(gen.roleRoutes ?? {}), [role]: { ...(gen.roleRoutes?.[role] ?? {}), [band]: null } };
      }
    }
    // A profile's roleBands replaces the project's as a whole (settings.js), so the effective map is the baseline.
    const current = gen.roleBands ?? loaded.roleBands ?? {};
    if (edits.start?.[role] === START_PAID && touched) {
      if (JSON.stringify(current[role]) !== JSON.stringify(PAID_START_BANDS)) gen.roleBands = { ...current, [role]: [...PAID_START_BANDS] };
    } else if (edits.start?.[role] === START_FREE_FIRST && startChanged) {
      const { [role]: _dropped, ...rest } = current;
      gen.roleBands = rest;
    }
  }
  for (const key of ["onPaidUnavailable", "onFreeUnavailable"]) {
    if (edits[key] === undefined) continue;
    const stored = base.generation?.escalation?.[key];
    if (edits[key] !== loaded[key] || (stored !== undefined && stored !== edits[key])) {
      // escalation is replaced as a whole too: keep the effective keys (mode, independence, ...) next to the new one.
      gen.escalation = { ...(loaded.escalation ?? {}), ...(gen.escalation ?? {}), [key]: edits[key] };
    }
  }
  return next;
}

// The Limits section: key -> how the page validates a typed value (matches contracts.js validateConfig).
// The two dispatch counts: 0 disables paid models; the two USD caps: 0 = no cap.
export const LIMIT_SPECS = Object.freeze({
  maxPaidDispatches: { kind: "int", max: 8 },
  maxPaidDispatchesPerDay: { kind: "int", max: 100 },
  maxRunCostUsd: { kind: "usd", max: 100000 },
  maxDailyCostUsd: { kind: "usd", max: 100000 },
});

// "3" -> { value: 3 }; "" -> { value: 0 }; out of range / not a number -> { error }.
export function parseLimitText(key, text) {
  const spec = LIMIT_SPECS[key];
  const raw = String(text ?? "").trim().replace(",", ".");
  if (!spec) return { error: "unknown limit" };
  if (raw === "") return { value: 0 };
  const pattern = spec.kind === "int" ? /^\d+$/ : /^\d+(\.\d{1,4})?$/;
  const value = Number(raw);
  if (!pattern.test(raw) || !Number.isFinite(value) || value < 0 || value > spec.max) {
    return { error: spec.kind === "int" ? `integer 0..${spec.max}` : `number 0..${spec.max}` };
  }
  return { value };
}

// Limit edits -> profile.limits, only for values the user changed (or that disagree with a stored value).
//   edits / loaded  { maxPaidDispatchesPerDay, maxRunCostUsd, maxDailyCostUsd } (numbers)
// The per-run session limit is written by buildSavedProfile.
export function applyLimitEdits(profile, edits, loaded) {
  const base = profile && typeof profile === "object" && !Array.isArray(profile) ? profile : {};
  const limits = { ...(base.limits ?? {}) };
  for (const key of ["maxPaidDispatchesPerDay", "maxRunCostUsd", "maxDailyCostUsd"]) {
    if (edits[key] === undefined) continue;
    const stored = base.limits?.[key];
    if (edits[key] !== loaded[key] || (stored !== undefined && stored !== edits[key])) limits[key] = edits[key];
  }
  return { ...base, limits };
}
