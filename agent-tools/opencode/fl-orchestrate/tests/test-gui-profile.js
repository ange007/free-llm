// The Settings page must never turn on paid models by itself: the paid mode it saves is the one the user chose.
// The routing policy no longer exists (removed 2026-11-19): a saved profile never carries one.
import { EMITTED_ROLES, addTestCommand, testCommandOffers, applyLimitEdits, applyRoutingEdits, buildSavedProfile, freeListAdd, freeListMove, freeListRemove, freeListReplace, loadRoleColumns, parseLimitText, shownPaidSettings, shownRoles, shownStart } from "../gui-profile.js";

let failures = 0;
function ok(value, name) {
  if (value) console.log(`ok - ${name}`);
  else { failures++; console.log(`FAIL - ${name}`); }
}

const edits = () => ({ maxPaidDispatches: 4 });

{
  const saved = buildSavedProfile({ schemaVersion: 1, generation: {} }, edits(), "ask");
  ok(!("policy" in saved), "a profile without a policy builds one without a policy");
}
{
  const saved = buildSavedProfile({ schemaVersion: 1, policy: "balanced", generation: {} }, edits(), "ask");
  ok(!("policy" in saved), "a stored (removed) policy is dropped on save");
}
{
  const saved = buildSavedProfile({ schemaVersion: 1, generation: { providerId: "free-llm", roleLanes: { planner: "plan" } }, writePaths: ["a"], testCommands: ["b"], limits: { maxStages: 6 } },
    edits(), "ask");
  ok(saved.generation.providerId === "free-llm" && JSON.stringify(saved.generation.roleRoutes) === JSON.stringify({ planner: { free: [{ lane: "plan" }] } }) && !("roleLanes" in saved.generation),
    "generation keeps other keys; the profile's legacy roleLanes is migrated into roleRoutes and not written back");
  ok(saved.limits.maxStages === 6 && saved.limits.maxPaidDispatches === 4, "limits keep other keys and take the page's paid-session limit");
  ok(!("writePaths" in saved) && !("testCommands" in saved), "retired allowlists are not saved back");
}
{
  const saved = buildSavedProfile(null, edits(), "ask");
  ok(saved.schemaVersion === 1 && !("policy" in saved), "a missing profile builds a valid one without a policy");
}

// Paid models: never | ask | auto.
const pe = (paid) => ({ ...edits(), paid });
const modeOf = (p) => p.generation?.escalation?.mode;
{
  const s = shownPaidSettings;
  ok(s(undefined).paid === "ask", "shown: default is ask");
  ok(s("auto").paid === "auto", "shown: auto");
  ok(s("never").paid === "never", "shown: mode never");
  ok(s("manual").paid === "ask", "shown: a stray manual is shown as With consent");
}
for (const v of ["never", "ask", "auto"]) {
  const saved = buildSavedProfile({ schemaVersion: 1, generation: {} }, pe(v), v === "ask" ? "never" : "ask");
  ok(modeOf(saved) === v, `a changed paid value is written (${v})`);
}
{
  const saved = buildSavedProfile({ schemaVersion: 1, generation: {} }, pe("ask"), "ask");
  ok(!saved.generation.escalation, "an unchanged paid value is not written into a profile that had none");
  const kept = buildSavedProfile({ schemaVersion: 1, generation: { escalation: { mode: "auto" } } }, pe("auto"), "auto");
  ok(modeOf(kept) === "auto", "an unchanged stored paid mode is kept");
  const manual = buildSavedProfile({ schemaVersion: 1, generation: { escalation: { mode: "manual" } } }, pe("ask"), "ask");
  ok(modeOf(manual) === "ask", "a stored manual mode (removed) is rewritten as ask on save");
  const changed = buildSavedProfile({ schemaVersion: 1, generation: { escalation: { mode: "manual" } } }, pe("auto"), "ask");
  ok(modeOf(changed) === "auto", "a stored manual mode is replaced when the user changes the select");
}
{
  // A stored policy free_only was migrated on load (effective mode never); the page shows never and saves mode never.
  const profile = { schemaVersion: 1, policy: "free_only", generation: {} };
  const shown = shownPaidSettings("never");
  const saved = buildSavedProfile(profile, pe(shown.paid), shown.paid);
  ok(!("policy" in saved) && modeOf(saved) === "never", "free_only becomes mode never and the policy key is gone");
  const back = buildSavedProfile(saved, pe("ask"), "never");
  ok(modeOf(back) === "ask", "switching never back to ask replaces the stored never");
}
{
  const profile = { schemaVersion: 1, generation: { escalation: { mode: "ask", independence: "strict", strictRiskAtLeast: 5 } } };
  const saved = buildSavedProfile(profile, pe("never"), "ask");
  ok(modeOf(saved) === "never" && saved.generation.escalation.independence === "strict" && saved.generation.escalation.strictRiskAtLeast === 5,
    "other generation.escalation keys survive a paid change");
}

// ---- two paid columns, Start select, limits, onPaidUnavailable
const ROLES = ["planner", "reviewer"];
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
ok(shownStart(undefined) === "free_first" && shownStart(["free", "included", "priced"]) === "free_first" && shownStart(["free", "priced"]) === "free_first", "start: absent or a list with free shows free first");
ok(shownStart(["included", "priced"]) === "paid_first" && shownStart(["included"]) === "paid_first", "start: a stored [included] shows paid straight away");
{
  // legacy keys of the profile itself migrate on save (premium -> column of providerBands, free -> the list, paid lane -> card band)
  const migrated = buildSavedProfile({ schemaVersion: 1, generation: {
    roleModels: { planner: { free: { providerID: "a", modelID: "f" }, premium: { providerID: "sub", modelID: "m", variant: "high" } }, reviewer: { premium: { providerID: "bal", modelID: "n" } } },
    providerBands: { sub: "included" }, paidRoleLanes: { tester: "inc" }, roleLanes: { planner: "plan" }, roleAlternates: { planner: ["alt"] } } },
  { ...edits(), laneBands: { inc: "included" } }, "ask").generation;
  ok(eq(migrated.roleRoutes, {
    planner: { free: [{ providerID: "a", modelID: "f" }, { lane: "plan" }, { lane: "alt" }], included: { providerID: "sub", modelID: "m", variant: "high" } },
    reviewer: { priced: { providerID: "bal", modelID: "n" } }, tester: { included: { lane: "inc" } } }),
  "save: every legacy key of the profile ends in roleRoutes");
  ok(["roleModels", "providerBands", "paidRoleLanes", "roleLanes"].every((k) => !(k in migrated)) && eq(migrated.roleAlternates, { planner: ["alt"] }), "save: legacy keys are gone, roleAlternates stay");
  const again = buildSavedProfile({ schemaVersion: 1, generation: migrated }, edits(), "ask").generation;
  ok(eq(again, migrated), "save: migrating an already migrated profile changes nothing (idempotent)");
}
{
  const eff = { roleRoutes: { planner: { free: [{ providerID: "a", modelID: "f" }, { lane: "plan" }], included: { providerID: "sub", modelID: "m", variant: "high" } },
    reviewer: { free: { lane: "single" }, priced: { providerID: "bal", modelID: "n" }, included: { lane: "inc-lane" } } }, roleBands: { reviewer: ["included"] } };
  const l = loadRoleColumns(eff, ROLES);
  ok(eq(l.columns.planner.free, [{ providerID: "a", modelID: "f" }, { lane: "plan" }]) && eq(l.columns.reviewer.free, [{ lane: "single" }]), "load: the free column is the ordered list (an old single route is a one-entry list)");
  ok(eq(l.columns.planner.included, { providerID: "sub", modelID: "m", variant: "high" }) && l.columns.planner.priced === null &&
    eq(l.columns.reviewer.priced, { providerID: "bal", modelID: "n" }) && eq(l.columns.reviewer.included, { lane: "inc-lane" }), "load: paid columns come from roleRoutes");
  ok(l.start.planner === "free_first" && l.start.reviewer === "paid_first", "start is read from the stored roleBands");
  const edits = { columns: l.columns, start: l.start, onPaidUnavailable: "wait" };
  const loaded = { ...l, onPaidUnavailable: "wait" };
  const saved = applyRoutingEdits({ schemaVersion: 1, generation: {} }, edits, loaded);
  ok(!saved.generation.roleRoutes && !("roleBands" in saved.generation) && !("escalation" in saved.generation), "save: nothing changed -> nothing written");
  // free list edits: add, reorder, remove, empty
  const withFree = (list) => ({ ...edits, columns: { ...l.columns, planner: { ...l.columns.planner, free: list } } });
  const added = applyRoutingEdits({ schemaVersion: 1, generation: {} }, withFree(freeListAdd(l.columns.planner.free, { lane: "extra" })), loaded);
  ok(eq(added.generation.roleRoutes, { planner: { free: [{ providerID: "a", modelID: "f" }, { lane: "plan" }, { lane: "extra" }] } }) && !("roleBands" in added.generation),
    "save: an added free route is written as the whole ordered list; Start is not touched");
  const moved = applyRoutingEdits({ schemaVersion: 1, generation: {} }, withFree(freeListMove(l.columns.planner.free, 0, 1)), loaded);
  ok(eq(moved.generation.roleRoutes.planner.free, [{ lane: "plan" }, { providerID: "a", modelID: "f" }]), "save: reordering writes the new order");
  const emptied = applyRoutingEdits({ schemaVersion: 1, generation: {} }, withFree([]), loaded);
  ok(eq(emptied.generation.roleRoutes.planner.free, []), "save: an emptied free list is written as [] (explicit)");
  const edited = { ...edits, columns: { ...l.columns, reviewer: { ...l.columns.reviewer, included: { providerID: "x", modelID: "y" } } } };
  const s2 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, edited, loaded);
  ok(eq(s2.generation.roleRoutes.reviewer.included, { providerID: "x", modelID: "y" }) && eq(s2.generation.roleBands.reviewer, ["included", "priced"]),
    "save: a changed column is written and a paid start in a touched role writes [included, priced]");
  const cleared = { ...edits, start: { ...l.start, reviewer: "free_first" }, columns: { ...l.columns, reviewer: { ...l.columns.reviewer, included: null } } };
  const s3 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, cleared, { ...loaded, roleBands: { reviewer: ["included"], planner: ["included", "priced"] } });
  ok(s3.generation.roleRoutes.reviewer.included === null && eq(s3.generation.roleBands, { planner: ["included", "priced"] }),
    "save: an emptied column deletes the route (null); back to free first removes only that role from roleBands");
  const s4 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, { ...edits, onPaidUnavailable: "next_band" }, { ...loaded, escalation: { mode: "auto" } });
  ok(eq(s4.generation.escalation, { mode: "auto", onPaidUnavailable: "next_band" }), "save: a changed onPaidUnavailable is written next to the effective escalation keys");
  const s5 = applyRoutingEdits({ schemaVersion: 1, generation: { escalation: { onPaidUnavailable: "next_band" } } }, edits, loaded);
  ok(s5.generation.escalation.onPaidUnavailable === "wait", "save: a stale stored onPaidUnavailable is brought in line with the page");
  const s6 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, { ...edits, onFreeUnavailable: "subscription" }, { ...loaded, onFreeUnavailable: "wait", escalation: { mode: "auto" } });
  ok(eq(s6.generation.escalation, { mode: "auto", onFreeUnavailable: "subscription" }), "save: a changed onFreeUnavailable is written next to the effective escalation keys");
  const s7 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, { ...edits, onFreeUnavailable: "wait" }, { ...loaded, onFreeUnavailable: "wait" });
  ok(!("escalation" in s7.generation), "save: an untouched onFreeUnavailable is not written");
  const s8 = applyRoutingEdits({ schemaVersion: 1, generation: {} }, { ...edits, onPaidUnavailable: "next_band", onFreeUnavailable: "subscription" }, { ...loaded, onFreeUnavailable: "wait" });
  ok(eq(s8.generation.escalation, { onPaidUnavailable: "next_band", onFreeUnavailable: "subscription" }), "save: both changed escalation keys are written together");
}
{
  // free list helpers
  const a = { lane: "a" }, b = { providerID: "p", modelID: "m" };
  ok(eq(freeListAdd([a], a), [a]) && eq(freeListAdd([a], b), [a, b]) && eq(freeListAdd([a], {}), [a]), "free list: add skips duplicates and invalid choices");
  ok(eq(freeListMove([a, b], 1, -1), [b, a]) && eq(freeListMove([a, b], 0, -1), [a, b]) && eq(freeListMove([a, b], 1, 1), [a, b]), "free list: move up/down stays inside the list");
  ok(eq(freeListRemove([a, b], 0), [b]) && eq(freeListReplace([a, b], 0, { lane: "z" }), [{ lane: "z" }, b]) && eq(freeListReplace([a, b], 1, null), [a]), "free list: remove and replace");
}
{
  // roles shown: only what the analyzer emits, others only when the user already has routes for them
  ok(eq(EMITTED_ROLES, ["researcher", "planner", "test-designer", "implementer", "tester", "reviewer", "security-reviewer", "qa-explorer", "debugger"]), "roles: the roles the core emits (the test-designer, security-reviewer and qa-explorer through roles[])");
  ok(eq(shownRoles({}).map((r) => r.role), [...EMITTED_ROLES]) && shownRoles({}).every((r) => r.emitted), "roles: nothing else without stored routes");
  const extra = shownRoles({ roleRoutes: { architect: { free: [{ lane: "x" }] }, scout: { free: [] }, reporter: { priced: { lane: "p" } } } });
  ok(eq(extra.filter((r) => !r.emitted).map((r) => r.role), ["architect", "reporter"]) && extra.filter((r) => !r.emitted).every((r) => r.emitted === false),
    "roles: architect/reporter with routes are shown as not emitted; scout with an empty list is not shown");
}
ok(parseLimitText("maxPaidDispatches", "8").value === 8 && parseLimitText("maxPaidDispatches", "9").error && parseLimitText("maxPaidDispatches", "1.5").error, "limits: per-run sessions integer 0..8");
ok(parseLimitText("maxPaidDispatchesPerDay", "100").value === 100 && parseLimitText("maxPaidDispatchesPerDay", "101").error && parseLimitText("maxPaidDispatchesPerDay", "-1").error, "limits: per-day sessions integer 0..100");
ok(parseLimitText("maxRunCostUsd", "2.5").value === 2.5 && parseLimitText("maxRunCostUsd", "").value === 0 && parseLimitText("maxDailyCostUsd", "100001").error && parseLimitText("maxDailyCostUsd", "abc").error, "limits: USD caps number 0..100000, empty = 0 (no limit)");
{
  const zero = { maxPaidDispatchesPerDay: 8, maxRunCostUsd: 0, maxDailyCostUsd: 0 };
  const same = applyLimitEdits({ schemaVersion: 1 }, zero, zero);
  ok(eq(same.limits, {}), "limits: unchanged values are not written");
  const one = applyLimitEdits({ schemaVersion: 1, limits: { maxStages: 6 } }, { ...zero, maxRunCostUsd: 5 }, zero);
  ok(eq(one.limits, { maxStages: 6, maxRunCostUsd: 5 }), "limits: only the changed value is written, other keys survive");
  const stale = applyLimitEdits({ schemaVersion: 1, limits: { maxDailyCostUsd: 3 } }, zero, zero);
  ok(stale.limits.maxDailyCostUsd === 0, "limits: a stale stored value is brought in line with the page");
}

// Test commands: detected hints are offered, never enabled by themselves; the page writes only what the user added.
{
  const hints = [{ command: "npm test", source: "package.json scripts.test" }, { command: "pytest", source: "pytest configuration" }, { command: "bad *", source: "x" }];
  ok(JSON.stringify(testCommandOffers([], hints).map((h) => h.command)) === JSON.stringify(["npm test", "pytest"]), "test hints: offered as suggestions, a wildcard command is never offered");
  ok(JSON.stringify(testCommandOffers(["npm test"], hints).map((h) => h.command)) === JSON.stringify(["pytest"]), "test hints: an enabled command is not offered again");
  ok(testCommandOffers([], undefined).length === 0, "test hints: none detected -> nothing offered");
  const added = addTestCommand(["make check"], "npm test");
  ok(JSON.stringify(added.commands) === JSON.stringify(["make check", "npm test"]), "test hints: one click adds to the enabled list, the others stay");
  ok(JSON.stringify(addTestCommand(["npm test"], "npm test").commands) === JSON.stringify(["npm test"]), "test hints: adding twice is a no-op");
  ok(addTestCommand([], "npm *").error && addTestCommand(Array.from({ length: 16 }, (_, i) => `c${i}`), "x").error, "test hints: a wildcard command and the 17th command are refused");
  const untouched = buildSavedProfile({ schemaVersion: 1, generation: {}, testCommands: ["b"] }, edits(), "ask");
  ok(!("testCommands" in untouched), "test hints: no edits.testCommands -> nothing is enabled on save");
  const saved = buildSavedProfile({ schemaVersion: 1, generation: {} }, { ...edits(), testCommands: ["npm test"] }, "ask");
  ok(JSON.stringify(saved.testCommands) === JSON.stringify(["npm test"]), "test hints: the commands the user added are saved");
  const invalid = buildSavedProfile({ schemaVersion: 1, generation: {} }, { ...edits(), testCommands: ["npm *"] }, "ask");
  ok(!("testCommands" in invalid), "test hints: an invalid list is not saved");
}

if (failures) { console.log(`${failures} gui profile check(s) failed`); process.exit(1); }
console.log("all gui profile tests passed");
