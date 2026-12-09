import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { GENERATION_KEYS, PROFILE_GENERATION_KEYS, drainConfigNotes, validateConfig } from "../contracts.js";
import { mergeSettingsProfile, readSettingsProfile, settingsProfilePath, writeSettingsProfile } from "../settings.js";

let failed = 0;
function ok(value, name) {
  if (value) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

const dir = mkdtempSync(join(tmpdir(), "fl-settings-"));
try {
  const base = {
    schemaVersion: 1,
    enabled: true,
    generation: {
      providerId: "free-llm", lanes: { plan: "planner" }, roleAlternates: { planner: ["strong"] },
      roleLanes: { planner: "strong", reviewer: "review" }, paidRoleLanes: { planner: "paidPlan" },
    },
    limits: { maxStages: 8, runTimeoutMs: 300000 },
  };
  const profile = {
    schemaVersion: 1,
    writePaths: ["src/parser.js"],
    testCommands: ["npm test"],
    language: "ukrainian",
    generation: { lanes: { plan: "google:gemini-3.1-flash-lite" }, roleLanes: { planner: "plan", reviewer: null }, paidRoleLanes: { planner: "premiumPlan" } },
    limits: { maxStages: 4 },
  };
  const merged = mergeSettingsProfile(base, profile);
  ok(merged.enabled === true && merged.generation.providerId === "free-llm" &&
    merged.generation.lanes.plan === "google:gemini-3.1-flash-lite" && merged.generation.roleAlternates.planner[0] === "strong" &&
    JSON.stringify(merged.generation.roleRoutes.planner.free) === JSON.stringify([{ lane: "plan" }, { lane: "strong" }]) &&
    !Object.hasOwn(merged.generation.roleRoutes, "reviewer") && !Object.hasOwn(merged.generation, "roleLanes") &&
    merged.generation.roleAlternates.planner[0] === "strong" && merged.generation.paidRoleLanes.planner === "premiumPlan" &&
    merged.limits.maxStages === 4 && merged.limits.runTimeoutMs === 300000,
  "private profile overrides selected settings (legacy roleLanes migrate into the roleRoutes free list; a pending paidRoleLanes waits for the cards) and preserves unrelated base values");
  ok(merged.writePaths[0] === "src/parser.js" && merged.testCommands[0] === "npm test",
    "GUI profile retains the declared write scope and check commands");
  ok(merged.language === "ukrainian", "conversation language is part of the shared profile");
  const clean = { schemaVersion: 1, enabled: true, generation: { providerId: "free-llm", roleRoutes: { planner: { free: [{ lane: "plan" }] } } } };
  ok(mergeSettingsProfile(clean, null) === clean, "missing profile preserves global OpenCode options");
  let invalid = false;
  try { mergeSettingsProfile(base, { schemaVersion: 1, assessment: { tokenEnv: "SECRET" } }); } catch { invalid = true; }
  ok(invalid, "private profile cannot override Assessment credentials or connection");
  invalid = false;
  try { mergeSettingsProfile(base, { schemaVersion: 1, generation: { mystery: true } }); } catch { invalid = true; }
  ok(invalid, "unknown profile settings fail closed");
  ok(PROFILE_GENERATION_KEYS.every((k) => GENERATION_KEYS.includes(k)) && PROFILE_GENERATION_KEYS.includes("roleAlternates"),
    "profile generation allowlist is derived from contracts.js");
  for (const key of ["capabilitySnapshotFile", "capabilitySnapshotEnv", "capabilityGatewayOrigin"]) {
    invalid = false;
    try { mergeSettingsProfile(base, { schemaVersion: 1, generation: { [key]: "x" } }); } catch { invalid = true; }
    ok(invalid, `profile cannot set ${key}`);
  }
  ok(mergeSettingsProfile(base, { schemaVersion: 1, generation: { capabilityMaxAgeSec: 60 } }).generation.capabilityMaxAgeSec === 60,
    "profile still accepts capabilityMaxAgeSec");

  const path = join(dir, "profile.json");
  ok(readSettingsProfile(path) === null, "missing profile is optional");
  writeFileSync(path, JSON.stringify(profile));
  ok(readSettingsProfile(path).generation.roleLanes.planner === "plan" &&
    readSettingsProfile(path).generation.paidRoleLanes.planner === "premiumPlan",
  "an old settings profile file is still read (its legacy keys are migrated when merged)");
  writeSettingsProfile(profile, path);
  ok(readSettingsProfile(path).generation.lanes.plan === "google:gemini-3.1-flash-lite", "GUI settings save atomically to the shared cross-platform profile");
  writeFileSync(path, "{");
  invalid = false;
  try { readSettingsProfile(path); } catch (error) { invalid = error.message.includes("not valid JSON"); }
  ok(invalid, "corrupt profile is reported without silently ignoring it");
  ok(settingsProfilePath("C:/Users/tester").replaceAll("\\", "/").endsWith(".config/opencode/fl-orchestrate-settings.json"),
    "profile uses a stable path under the user's OpenCode config directory");
  // P1-3 keys
  const base2 = { schemaVersion: 1, generation: {
    providerBands: { a: "included", b: "priced" }, roleBands: { implementer: ["free"] },
    roleRoutes: { implementer: { free: [{ lane: "x" }], priced: { lane: "y" } }, reviewer: { free: [{ lane: "r" }] } },
    escalation: { mode: "ask" } } };
  const m2 = mergeSettingsProfile(base2, { schemaVersion: 1, generation: {
    providerBands: { a: null, c: "included" }, roleBands: { reviewer: ["free", "priced"] },
    roleRoutes: { implementer: { priced: null, included: { providerID: "p", modelID: "m" } }, reviewer: null },
    escalation: { independence: "strict" } } });
  ok(!Object.hasOwn(m2.generation, "providerBands") && /providerBands is ignored/.test(drainConfigNotes().join("|")),
    "providerBands is accepted and ignored, with a one-time note");
  ok(m2.generation.roleRoutes.implementer.free[0].lane === "x" && !Object.hasOwn(m2.generation.roleRoutes.implementer, "priced") &&
    m2.generation.roleRoutes.implementer.included.modelID === "m" && !Object.hasOwn(m2.generation.roleRoutes, "reviewer"),
    "roleRoutes merge per role and band, null deletes");
  ok(JSON.stringify(m2.generation.roleBands) === JSON.stringify({ reviewer: ["free", "priced"] }), "roleBands replaced as a whole");
  ok(JSON.stringify(m2.generation.escalation) === JSON.stringify({ independence: "strict" }), "escalation replaced as a whole");
  ok(["roleBands", "providerBands", "roleRoutes", "escalation"].every((k) => PROFILE_GENERATION_KEYS.includes(k)), "profile accepts the new keys");
  ok(mergeSettingsProfile({}, { schemaVersion: 1, generation: { roleRoutes: { planner: { free: [{ lane: "z" }] } } } }).generation.roleRoutes.planner.free[0].lane === "z",
    "roleRoutes merge into an empty base");
  ok(JSON.stringify(mergeSettingsProfile({}, { schemaVersion: 1, generation: { roleRoutes: { planner: { free: { lane: "z" } } } } }).generation.roleRoutes.planner.free) === JSON.stringify([{ lane: "z" }]),
    "an old single free route becomes a one-entry list");
  // ---- removed settings are migrated on load (policy, escalation.mode manual, limits.maxPremiumCheckpoints)
  drainConfigNotes();
  const fo = mergeSettingsProfile({ schemaVersion: 1, enabled: true, policy: "free_only" }, null);
  ok(!("policy" in fo) && fo.generation.escalation.mode === "never" && validateConfig(fo).ok, "policy free_only migrates to escalation.mode never and the policy key is gone");
  const fromProfile = mergeSettingsProfile({ schemaVersion: 1, enabled: true, generation: { escalation: { mode: "auto", independence: "strict" } } }, { schemaVersion: 1, policy: "free_only" });
  ok(fromProfile.generation.escalation.mode === "never" && fromProfile.generation.escalation.independence === "strict" && !("policy" in fromProfile), "a stored profile policy free_only becomes mode never and keeps the other escalation keys");
  ok(drainConfigNotes().length === 1, "the free_only migration is noted once per process (second load adds no note)");
  const other = mergeSettingsProfile({ schemaVersion: 1, enabled: true, policy: "quality_first", generation: { escalation: { mode: "auto" } } }, null);
  ok(!("policy" in other) && other.generation.escalation.mode === "auto" && validateConfig(other).ok, "any other policy value is ignored (mode untouched)");
  ok(/ignored/.test(drainConfigNotes()[0] ?? ""), "an ignored policy value leaves a one-time note");
  const mn = mergeSettingsProfile({ schemaVersion: 1, enabled: true, generation: { escalation: { mode: "manual" } } }, null);
  ok(mn.generation.escalation.mode === "ask" && validateConfig(mn).ok, "escalation.mode manual migrates to ask");
  const both = mergeSettingsProfile({ schemaVersion: 1, enabled: true, policy: "free_only", generation: { escalation: { mode: "manual" } } }, null);
  ok(both.generation.escalation.mode === "never", "free_only wins over a stored manual (never)");
  const lim = mergeSettingsProfile({ schemaVersion: 1, enabled: true, limits: { maxPremiumCheckpoints: 2, maxStages: 5 } }, null);
  ok(!("maxPremiumCheckpoints" in lim.limits) && lim.limits.maxStages === 5 && validateConfig(lim).ok, "limits.maxPremiumCheckpoints is dropped");
  ok(mergeSettingsProfile({ schemaVersion: 1, enabled: true }, null).enabled === true, "a clean config passes through unchanged");
} finally {
  rmSync(dir, { recursive: true, force: true });
}

if (failed) process.exit(1);
console.log("all settings tests passed");
