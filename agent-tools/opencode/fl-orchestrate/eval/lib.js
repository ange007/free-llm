// fl-orchestrate eval / lib.js
// Pure helpers of the evaluation set: the expectation checks of one run record, the scorecard, and where the plugin keeps its
// run records. No network, no OpenCode: everything here works on a run record (the `run` object of a RunStore envelope).

import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";

export const DEFAULT_MAX_CHILD_SESSIONS = 14;
export const DEFAULT_MAX_SECONDS = 600;
const PAID_BANDS = new Set(["included", "priced", "premium"]);
const stagesOf = (run) => (Array.isArray(run?.stages) ? run.stages : []);
const asList = (value) => (Array.isArray(value) ? value : value === undefined ? [] : [value]);

// "util.js" (exact), "src/" (directory prefix), "*.test.js" (extension/suffix glob).
export function inScope(path, patterns) {
  const p = String(path).replace(/\\/g, "/").replace(/^\.\//, "");
  return patterns.some((s) => {
    if (s.startsWith("*")) return p.endsWith(s.slice(1));
    if (s.endsWith("/")) return p.startsWith(s);
    return p === s;
  });
}

// Files the run changed, from the record alone: what the gate verified against the native session diff, plus what the
// implementers reported.
export function changedFilesOf(run) {
  const out = new Set();
  for (const s of stagesOf(run)) {
    for (const f of Array.isArray(s.verifiedChangedPaths) ? s.verifiedChangedPaths : []) out.add(String(f));
    for (const f of Array.isArray(s.result?.changedPaths) ? s.result.changedPaths : []) out.add(String(f));
  }
  return [...out].sort();
}

export function isPaidUse(run) {
  return (run?.paidDispatches ?? 0) > 0 || (run?.costUsd ?? 0) > 0 || stagesOf(run).some((s) => PAID_BANDS.has(s.band) || (s.paidDispatches ?? 0) > 0);
}

const testsPassedBy = (stage) => {
  const logs = (Array.isArray(stage.testLogs) ? stage.testLogs : []).filter((l) => l?.exit === 0).length;
  const reported = (Array.isArray(stage.result?.tests) ? stage.result.tests : []).filter((t) => t?.exitCode === 0 && t?.status === "passed").length;
  return Math.max(logs, reported);
};

/**
 * Expectation checks of one run. `observed` (live runs only) carries what the runner saw outside the record:
 * { changedFiles: [paths that differ from the fixture], seconds }.
 * @returns {{ name: string, ok: boolean, detail: string }[]}
 */
export function checkRun(brief, run, observed = null) {
  const e = brief.expect ?? {};
  const out = [];
  const add = (name, ok, detail = "") => out.push({ name, ok: Boolean(ok), detail: ok ? "" : String(detail).slice(0, 200) });
  if (!run || typeof run !== "object") return [{ name: "record", ok: false, detail: "no run record" }];
  const stages = stagesOf(run);
  const states = asList(e.state ?? "done");
  add("state", states.includes(run.state), `state ${run.state}, expected ${states.join("|")}`);

  const info = run.taskInfo ?? null;
  if (e.kind !== undefined) add("classification.kind", asList(e.kind).includes(info?.kind), `kind ${info?.kind ?? "none"}, expected ${asList(e.kind).join("|")}`);
  if (e.writes !== undefined) add("classification.writes", info?.writes === e.writes, `writes ${info?.writes ?? "none"}, expected ${e.writes}`);

  const roles = new Set(stages.map((s) => s.role));
  for (const role of asList(e.roles)) add(`stage.${role}`, stages.some((s) => s.role === role && s.status === "passed"), `no passed ${role} stage (roles: ${[...roles].join(",") || "none"})`);
  for (const role of asList(e.noRoles)) add(`no.${role}`, !roles.has(role), `unexpected ${role} stage`);

  if ((e.paid ?? "never") === "never") add("paid.never", !isPaidUse(run), `paid use: dispatches ${run.paidDispatches ?? 0}, cost ${run.costUsd ?? 0}`);

  if (e.tests === "ran") {
    const testers = stages.filter((s) => s.role === "tester" && s.status === "passed");
    add("tests.ran", testers.some((s) => testsPassedBy(s) > 0), testers.length ? "tester passed without a check with exit code 0" : "no passed tester stage");
  } else if (e.tests === "none") add("tests.none", !stages.some((s) => s.role === "tester"), "a tester stage ran");

  if (e.review === "executed") {
    const reviewers = stages.filter((s) => s.role === "reviewer");
    add("review.executed", reviewers.some((s) => s.status === "passed" && !s.reviewSkipped), reviewers.length ? "reviewer skipped or not passed" : "no reviewer stage");
  }

  if (e.scope !== undefined) {
    const changed = observed?.changedFiles ? [...new Set([...changedFilesOf(run), ...observed.changedFiles])].sort() : changedFilesOf(run);
    const outside = changed.filter((f) => !inScope(f, e.scope));
    add("files.scope", outside.length === 0, `outside scope: ${outside.slice(0, 5).join(", ")}`);
    for (const f of asList(e.mustChange)) add(`files.changed.${f}`, changed.includes(f), `${f} was not changed (changed: ${changed.join(",") || "none"})`);
  }

  if (e.language === "uk") {
    const text = stages.map((s) => s.result?.summary ?? "").join(" ");
    add("language.uk", new RegExp("[\\u0400-\\u04FF]").test(text), "no stage summary is written in Cyrillic");
  }

  const cap = e.maxChildSessions ?? DEFAULT_MAX_CHILD_SESSIONS;
  add("caps.childSessions", (run.childSessions ?? 0) <= cap, `${run.childSessions ?? 0} child sessions, cap ${cap}`);
  if (observed?.seconds !== undefined) {
    const max = e.maxSeconds ?? DEFAULT_MAX_SECONDS;
    add("caps.seconds", observed.seconds <= max, `${Math.round(observed.seconds)} s, cap ${max} s`);
  }
  return out;
}

// One row per brief: pass count, the failing checks, and the run's own numbers.
export function summarize(results) {
  const rows = results.map((r) => {
    const failed = r.checks.filter((c) => !c.ok);
    const run = r.run ?? {};
    return {
      id: r.brief.id, ok: failed.length === 0 && r.checks.length > 0, passed: r.checks.length - failed.length, total: r.checks.length,
      state: run.state ?? "-", children: run.childSessions ?? 0, paid: run.paidDispatches ?? 0, cost: run.costUsd ?? 0,
      seconds: r.observed?.seconds !== undefined ? Math.round(r.observed.seconds) : null,
      failed: failed.map((c) => `${c.name}${c.detail ? ` (${c.detail})` : ""}`),
    };
  });
  return { rows, ok: rows.every((r) => r.ok), passedBriefs: rows.filter((r) => r.ok).length, totalBriefs: rows.length };
}

export function formatScorecard(summary) {
  const pad = (v, n) => String(v).padEnd(n);
  const lines = [
    `${pad("brief", 14)}${pad("result", 8)}${pad("checks", 9)}${pad("state", 18)}${pad("children", 10)}${pad("paid", 6)}${pad("seconds", 8)}`,
    ...summary.rows.map((r) => `${pad(r.id, 14)}${pad(r.ok ? "PASS" : "FAIL", 8)}${pad(`${r.passed}/${r.total}`, 9)}${pad(r.state, 18)}${pad(r.children, 10)}${pad(r.paid, 6)}${pad(r.seconds ?? "-", 8)}`),
  ];
  for (const r of summary.rows) for (const f of r.failed) lines.push(`  ${r.id}: ${f}`);
  lines.push(`${summary.passedBriefs}/${summary.totalBriefs} briefs pass all expectations`);
  return lines.join("\n");
}

// ---- where the plugin keeps its run records (the same formula as run-store.js; test-eval.js compares them) -------------------

export function stateBase(env = process.env, platform = process.platform) {
  if (env.FL_EVAL_STATE_ROOT) return resolve(env.FL_EVAL_STATE_ROOT);
  return platform === "win32"
    ? join(env.LOCALAPPDATA || join(homedir(), "AppData", "Local"), "fl-orchestrate", "state")
    : join(homedir(), ".local", "state", "fl-orchestrate");
}

export const workspaceKey = (workspace) => createHash("sha256").update(String(workspace)).digest("hex");

// Fallback when the workspace key does not match (another path spelling): records of any workspace saved since `sinceMs`
// whose task text starts with `taskPrefix`. Reads only files modified since the start of the run.
export function recordsByTask(taskPrefix, sinceMs, base = stateBase()) {
  const out = [];
  if (!existsSync(base)) return out;
  for (const dirName of readdirSync(base)) {
    const dir = join(base, dirName, "runs");
    if (!existsSync(dir)) continue;
    for (const name of readdirSync(dir)) {
      if (!name.endsWith(".json")) continue;
      const file = join(dir, name);
      try {
        if (statSync(file).mtimeMs < sinceMs) continue;
        const run = JSON.parse(readFileSync(file, "utf8"))?.run;
        if (run && typeof run.task === "string" && run.task.startsWith(taskPrefix)) out.push(run);
      } catch { /* skipped */ }
    }
  }
  return out.sort((a, b) => (b.startedAt ?? 0) - (a.startedAt ?? 0));
}

// Run records saved for `workspace` since `sinceMs`, newest first. Reads only the records directory of that workspace.
export function recordsSince(workspace, sinceMs, base = stateBase()) {
  const dir = join(base, workspaceKey(workspace), "runs");
  if (!existsSync(dir)) return [];
  const out = [];
  for (const name of readdirSync(dir)) {
    if (!name.endsWith(".json")) continue;
    const file = join(dir, name);
    try {
      if (statSync(file).mtimeMs < sinceMs) continue;
      const envelope = JSON.parse(readFileSync(file, "utf8"));
      if (envelope?.run && typeof envelope.run === "object") out.push(envelope.run);
    } catch { /* unreadable record: skipped */ }
  }
  return out.sort((a, b) => (b.startedAt ?? 0) - (a.startedAt ?? 0));
}
