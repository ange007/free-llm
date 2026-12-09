// fl-orchestrate / role-stages.js
// Stages built from the Assessment's roles[] (docs/orchestration/07-roles.md 5.3, step R-2): the framework and the
// test-designer. roles[] lists roles the role catalogue chose BESIDE the stages the recommendation already has; this
// module adds the ones the plugin can run, skips the rest with a note, and writes the report lines.
// The methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { TEST_WRITE_ROLES, isTestPath } from "./roles.js";
import { detectBrowserMcp, isBrowserTool, readOpencodeMcp } from "./browser-mcp.js";

const MAX_ROLES = 12;
const clip = (value, n) => String(value ?? "").replace(/\s+/g, " ").trim().slice(0, n);

// What the plugin can run today. A role absent from this table is skipped with "role X not run by the plugin yet".
// `build` returns the stage fields; `skipWhen` returns a reason when the role has no place in this run (a string, or
// { line } for a whole report line). `late` marks a role that judges the finished change: it is placed after the checks and
// the general reviewer when the write plan is completed (admission.js), not next to the planner. `env.browser()` is the
// browser MCP server of the OpenCode config, or null.
const RUNNABLE = Object.freeze({
  "test-designer": {
    skipWhen: (run) => (run.mode === "write" ? null : "read-only run: the test-designer writes tests, so it runs only with --write"),
    build: (reason) => ({
      role: "test-designer", recommended_lane: "code", model_tier: "free", required_capabilities: [],
      purpose: "Write the tests that prove the acceptance criteria, before the code exists. Test files only; each test fails on the unchanged code for the reason the acceptance gives",
      validation: "every file written is a test file; each new test fails on the base for the reason the acceptance gives; no production code is changed",
      escalation_conditions: [], autoAdded: true, fromRole: reason,
    }),
  },
  // 07-roles 4.7: a second reviewer BESIDE the general one (which stays), with a narrow focus. It reads every changed file like
  // the general reviewer (requiredReview), so a critical finding of either sends the author a revision and both must pass.
  "security-reviewer": {
    late: true,
    skipWhen: (run) => (run.mode === "write" ? null : "read-only run: the security-reviewer reviews a change, so it runs only with --write"),
    build: (reason) => ({
      role: "security-reviewer", recommended_lane: "review", model_tier: "free", required_capabilities: [], requiredReview: true,
      purpose: "Review the final changes for security only: authorization, injection, secrets and money. Cite file:line in the diff for every finding and name its class",
      validation: "every changed file is read; each finding names its class (authz, injection, secrets, money) and cites file:line; a confirmed exploitable defect is critical",
      escalation_conditions: [], autoAdded: true, fromRole: reason,
    }),
  },
  // 07-roles 4.5. Fail-closed: no browser MCP in the OpenCode config means the stage is not started at all.
  "qa-explorer": {
    late: true,
    skipWhen: (run, env) => (!env.browser() ? { line: "qa-explorer skipped: no browser" }
      : run.mode === "write" ? null : { line: "qa-explorer skipped: read-only run, there is no change to walk" }),
    build: (reason, env) => ({
      role: "qa-explorer", recommended_lane: "review", model_tier: "free", required_capabilities: [], browserServer: env.browser().server,
      purpose: "Walk the finished change in the browser as a user, one acceptance case at a time; read code, write nothing. Report each case as passed or failed with its steps, the console errors, and every 4xx/5xx for the project's own files",
      validation: "every acceptance case is walked through the browser and reported; a failed case or a 4xx/5xx for the project's own file is a critical finding with reproduction steps",
      escalation_conditions: [], autoAdded: true, fromRole: reason,
    }),
  },
});

// Entries of roles[] the plugin reads: {role, reason, scope?}. Anything malformed is dropped. A rig-only role is not the
// plugin's at all (it is neither added nor reported).
export function readRoles(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set();
  const out = [];
  for (const entry of value.slice(0, MAX_ROLES)) {
    if (!entry || typeof entry !== "object" || typeof entry.role !== "string" || !/^[a-z][a-z0-9-]{0,40}$/.test(entry.role)) continue;
    if (entry.scope === "rig" || seen.has(entry.role)) continue;
    seen.add(entry.role);
    out.push({ role: entry.role, reason: clip(typeof entry.reason === "string" ? entry.reason : "", 300) });
  }
  return out;
}

const uniqueId = (stages, base) => {
  const used = new Set(stages.map((s) => s.id));
  let n = 1;
  while (used.has(`${base}-${n}`)) n++;
  return `${base}-${n}`;
};

// Pure. `plan` is { stages, order } of the validated recommendation; returns the plan with the runnable roles added in the
// 5.3 order (the test-designer after the planner, before the implementer) and the report lines. Without roles[] the plan
// is returned as it is.
export function applyRoleStages(plan, roles, run, env = { browser: () => null }) {
  if (!roles.length) return { plan, report: [] };
  let stages = plan.stages.map((s) => ({ ...s }));
  let order = [...plan.order];
  const report = [];
  const added = [];
  const skipped = [];
  for (const { role, reason } of roles) {
    const rule = RUNNABLE[role];
    if (stages.some((s) => s.role === role)) { skipped.push(`skipped ${role}: already a stage of the plan, not added twice`); continue; }
    if (!rule) { skipped.push(`skipped role ${role} not run by the plugin yet${reason ? ` (${reason})` : ""}`); continue; }
    const why = rule.skipWhen(run, env);
    if (why) { skipped.push(typeof why === "object" ? why.line : `skipped ${role}: ${why}`); continue; }

    const id = uniqueId(stages, `fl-${role}`);
    if (rule.late) {
      // Placed when the write plan is completed: its dependencies are the checks and the reviewer, which do not exist yet.
      stages.push({ id, depends_on: [], late: true, ...rule.build(reason, env) });
      added.push(`added ${role} (${id}): ${reason || "no reason given"}`);
      continue;
    }
    const firstWriter = order.findIndex((sid) => stages.find((s) => s.id === sid)?.role === "implementer");
    const horizon = firstWriter === -1 ? order.length : firstWriter;
    const planners = order.slice(0, horizon).filter((sid) => stages.find((s) => s.id === sid)?.role === "planner");
    const at = planners.length ? order.indexOf(planners.at(-1)) + 1 : 0;
    const stage = { id, depends_on: planners, ...rule.build(reason) };
    // The writers wait for the test-designer: it runs before them and they receive its tests.
    stages = stages.map((s) => (s.role === "implementer" && !s.depends_on.includes(id) ? { ...s, depends_on: [...s.depends_on, id] } : s));
    stages.push(stage);
    order = [...order.slice(0, at), id, ...order.slice(at)];
    added.push(`added ${role} (${id}): ${reason || "no reason given"}`);
  }
  if (added.length || skipped.length) {
    report.push("roles from the assessment:", ...added.map((line) => `  - ${line}`), ...skipped.map((line) => `  - ${line}`));
  }
  return { plan: { ...plan, stages, order }, report };
}

export const roleStageMethods = {
  // Adds the stages of roles[] to a validated plan document. A document without roles[] (older door) is returned as it is.
  _withRoleStages(run, docCheck, doc) {
    const roles = readRoles(doc?.roles);
    if (!roles.length) return docCheck;
    const { plan, report } = applyRoleStages({ stages: docCheck.stages, order: docCheck.order }, roles, run, { browser: () => this._browserMcp() });
    if (report.length) run.roleReport = report;
    return { ...docCheck, stages: plan.stages, order: plan.order };
  },

  // The browser MCP server of the OpenCode config ({ server }) or null: read once per manager from the config files, or from
  // the `mcpConfig` the caller gave. An unreadable config is "no browser".
  _browserMcp() {
    if (this._browser === undefined) {
      try { this._browser = detectBrowserMcp(this.mcpConfig ?? readOpencodeMcp({ directory: this.workspace })); } catch { this._browser = null; }
    }
    return this._browser;
  },

  // The late-role stages of a planned document (qa-explorer): taken out before the write plan is completed, so that they
  // neither count as a verification stage nor stay without dependencies when the plan has no writer.
  _takeLateRoles(planned) {
    const late = planned.stages.filter((s) => s.late);
    if (!late.length) return { planned, late };
    return { planned: { ...planned, stages: planned.stages.filter((s) => !s.late) }, late };
  },

  // Puts one late stage after `after` (ids) at the end of the plan. `plan` = { stages, order, byId, dependencies } of
  // _completeWritePlan.
  _placeLate(stage, after, plan) {
    const placed = { ...stage, depends_on: [...after] };
    delete placed.late;
    plan.stages.push(placed);
    plan.byId.set(placed.id, placed);
    plan.dependencies.set(placed.id, new Set(after.flatMap((id) => [id, ...plan.dependencies.get(id)])));
    plan.order.push(placed.id);
    return placed;
  },

  // A late role the plan had no change to judge (no writer in a write run, or a read-only run): said in the report.
  _dropLateRoles(run, late) {
    if (!late.length) return;
    const lines = late.map((s) => `  - ${s.role} skipped: the plan has no stage that changes the project`);
    run.roleReport = [...(run.roleReport ?? []).filter((line) => !late.some((s) => line.includes(`added ${s.role} (${s.id})`))), ...lines];
  },

  // The quality gate of one stage. The test-designer's own check comes on top of the common gate: its session diff holds
  // test files only, at least one, and matches what it reported (07-roles 4.3: writes only test paths).
  _gateStage(run, stage, role, result, diff, isWrite, nativeParts = []) {
    // The qa-explorer's report is not trusted without a browser call in its own session: a walk-through nobody did is not
    // a finding to send the author, nor a pass.
    // An application that cannot be reached is not a failure: nothing is claimed as walked, the stage passes as skipped and no
    // finding goes to the author. (A report that claims a walk without a browser call is a false claim: refused below.)
    if (role === "qa-explorer" && result.status === "skipped") {
      stage.walkSkipped = String(result.skipReason).replace(/\s+/g, " ").trim().slice(0, 300);
      run.diagnostics.push(`stage ${stage.id}: qa-explorer skipped: application not reachable (${stage.walkSkipped})`.slice(0, 400));
      return { ok: true, problems: [], revisable: false, unverified: [] };
    }
    if (role === "qa-explorer" && result.status !== "blocked" && !nativeParts.some((part) => part.state?.status === "completed" && isBrowserTool(part.tool, stage.browserServer))) {
      return { ok: false, problems: [`qa-explorer made no browser call through the MCP server "${stage.browserServer}" - nothing was walked`], revisable: false };
    }
    const gate = this._gate(run, stage, role, result, diff, isWrite, nativeParts);
    if (!gate.ok || !TEST_WRITE_ROLES.has(role) || !isWrite) return gate;
    const problems = [];
    if (result.status === "changes") return { ok: false, problems: ["stage reported changes"], revisable: false, unverified: gate.unverified };
    if (diff === null) return { ok: false, problems: ["diff evidence unavailable - the test files are not verified"], revisable: false, unverified: gate.unverified };
    const files = [...new Set(diff.map((entry) => this._worktreePath(entry?.file)))];
    const claimed = Array.isArray(result.changedPaths) ? result.changedPaths : [];
    if (!files.length) problems.push("no test file was written - nothing verified");
    const outside = files.filter((path) => !this._projectPath(path));
    if (outside.length) problems.push("native session diff contains a file outside the project");
    const production = files.filter((path) => this._projectPath(path) && !isTestPath(path));
    if (production.length) problems.push(`the test-designer may write only test paths; it changed: ${production.slice(0, 4).join(", ")}`);
    if (files.length && (claimed.length !== files.length || claimed.some((path) => !files.includes(path)))) problems.push("reported changes do not match native session diff");
    if (problems.length) return { ok: false, problems, revisable: false, unverified: gate.unverified };
    stage.verifiedChangedPaths = [...new Set([...(stage.verifiedChangedPaths ?? []), ...files])];
    return gate;
  },
};
