// fl-orchestrate / guards.js
// Quality guards of a run: the no-progress guard and the child-session cap, the deterministic pre-checks before the reviewer,
// the plan critic for medium and heavy tasks, the handoff compression on context overflow and the one-time recut of a stage that failed
// every allowed band. The methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.
// Nothing here runs a shell: commands are run by the tester child, and these guards read its native results.

import { createHash } from "node:crypto";
import { existsSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { ROLE_AGENTS, WRITE_ROLES } from "./roles.js";
import { commandCovers } from "./verification.js";
import { tailUtf8, taskBriefLine } from "./handoffs.js";

// Task difficulty levels in order (contracts.js TASK_DIFFICULTIES); the project's own rules documents the critic is pointed at.
const CRITIC_LEVELS = ["light", "normal", "heavy"];
const CRITIC_RULE_FILES = ["AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "ARCHITECTURE.md", "docs/ARCHITECTURE.md", "docs/architecture.md", "docs/architecture", "docs/adr", "docs/decisions"];
const CRITIC_RULE_MAX = 6;

const hash = (text) => createHash("sha1").update(String(text)).digest("hex").slice(0, 12);

// Output tails differ between two identical failures only by durations and timestamps: those are masked before hashing.
export function normalizeTail(text) {
  return String(text ?? "").slice(-600)
    .replace(/\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?/g, "#ts")
    .replace(/\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds)\b/gi, "#t")
    .replace(/\s+/g, " ").trim();
}

// Outcome signature of one attempt: status + changed paths + failing command / output tail. Two equal signatures in a row
// mean the next attempt would end the same way.
export function attemptSignature({ status, paths = [], command = "", tail = "" }) {
  return hash([status, [...new Set(paths.map(String))].sort().join(","), command, normalizeTail(tail)].join("|"));
}

export const CHILD_CAP_DEFAULT = 30;
const SIG_KEEP = 4;
const FAILURE_KINDS = new Set(["gate", "invalid", "failed", "error", "technical", "timeout"]);
const clip = (value, n) => String(value ?? "").replace(/\s+/g, " ").trim().slice(0, n);
const safePath = (p) => typeof p === "string" && p.length > 0 && p.length <= 240 && !p.startsWith("/") && !/(^|[\\/])\.\.([\\/]|$)/.test(p) && !/[\x00-\x1f*?]/.test(p) && !/^[A-Za-z]:/.test(p);

export const guardMethods = {
  // ---- no-progress guard and child cap ------------------------------------------------------------------------------

  _recordAttempt(run, stage, outcome) {
    if (!FAILURE_KINDS.has(outcome?.kind)) return;
    const result = outcome.result ?? stage.result ?? null;
    const diffFiles = (Array.isArray(outcome.diff) ? outcome.diff : []).map((entry) => this._worktreePath(entry?.file));
    const paths = [...(Array.isArray(result?.changedPaths) ? result.changedPaths : []), ...diffFiles];
    const fail = (stage.testLogs ?? []).filter((l) => Number.isInteger(l?.exit) && l.exit !== 0).at(-1);
    const tail = fail?.tail ?? [...(outcome.problems ?? []), outcome.message ?? "", ...(result?.findings ?? []).map((f) => f?.message ?? "")].join(";");
    const sig = attemptSignature({ status: `rejected:${result?.status ?? ""}`, paths, command: fail?.command ?? "", tail });
    const list = (stage.attemptSigs ??= []);
    list.push(sig);
    if (list.length > SIG_KEEP) list.splice(0, list.length - SIG_KEEP);
  },

  _stalled(stage) {
    const list = stage.attemptSigs ?? [];
    return list.length >= 2 && list.at(-1) === list.at(-2);
  },

  // The stage stops being retried the same way: the caller moves it to the next route/band (quality fallback) or blocks it.
  _stallReason(run, stage, band) {
    stage.attemptSigs = [];
    const reason = `no progress: two consecutive attempts in band ${band} ended with the same outcome (same status, changed files and failure output)`;
    run.diagnostics.push(`stage ${stage.id}: ${reason}; not retrying the same way`.slice(0, 400));
    stage.errors.push(reason);
    return reason;
  },

  _childCap() {
    const cap = this.limits?.maxChildSessionsPerRun;
    return Number.isInteger(cap) && cap > 0 ? cap : CHILD_CAP_DEFAULT;
  },

  _childCapProblem(run) {
    const cap = this._childCap();
    return (run.childSessions ?? 0) >= cap
      ? `child session cap reached (${cap} child sessions per run, limits.maxChildSessionsPerRun); nothing more is dispatched - the run stops instead of looping`
      : null;
  },

  // ---- deterministic pre-checks ---------------------------------------------------------------------------------------

  // The commands a failing result sends back to the implementer: the plan's commands that are in testCommands (exact
  // allowlist, commandCovers) plus the configured lintCommands (exact). Nothing wider: the narrow-tests rule stands.
  _precheckCommands(run) {
    const planned = this._planCommands(run).filter((c) => this.testCommands.some((t) => commandCovers(t, c)));
    return [...new Set([...planned, ...this.lintCommands])];
  },

  // The tester (which runs before the reviewer) failed a pre-check: the authors are revised with the failing output and the
  // tester re-runs; the reviewer is never dispatched on a tree that fails its own checks. Returns { done: true } when the
  // stage was sent back, null when the normal failure path applies.
  _precheckSendBack(run, tester) {
    if (this.config?.generation?.preChecks === false || run.mode !== "write") return null;
    const commands = this._precheckCommands(run);
    const failing = (tester.testLogs ?? []).filter((l) => Number.isInteger(l?.exit) && l.exit !== 0 && commands.some((c) => commandCovers(c, l.command)));
    // A new test that also passes on the run's base commit is a revision item like a failing check (same bounds).
    const baseFindings = Array.isArray(tester.baseFindings) ? tester.baseFindings : [];
    if (!failing.length && !baseFindings.length) return null;
    const authors = run.stages.filter((s) => WRITE_ROLES.has(s.role) && s.status === "passed" && s.verifiedChangedPaths?.length);
    const paths = authors.flatMap((s) => s.verifiedChangedPaths);
    const sig = attemptSignature({ status: "precheck", paths, command: failing.map((l) => l.command).join("&"), tail: [...failing.map((l) => l.tail ?? ""), ...baseFindings].join("\n") });
    const sigs = (tester.precheckSigs ??= []);
    sigs.push(sig);
    const maxBack = this.limits.maxQualityRevisions + 1;
    const first = failing[0] ?? { command: baseFindings[0], exit: "base" };
    if (sigs.length >= 2 && sigs.at(-1) === sigs.at(-2)) {
      tester.errors.push("no progress: the pre-check failed again with the same output and the same changed files; not sent back again");
      run.diagnostics.push(`stage ${tester.id}: no progress - pre-check "${clip(first.command, 100)}" failed twice the same way; not sent back to the implementer again`.slice(0, 400));
      return null;
    }
    if ((tester.precheckBacks ?? 0) >= maxBack) {
      run.diagnostics.push(`stage ${tester.id}: pre-check still failing after ${tester.precheckBacks} send-back(s); stage failed`.slice(0, 400));
      return null;
    }
    tester.precheckBacks = (tester.precheckBacks ?? 0) + 1;
    const problems = [...failing.slice(0, 6).map((l) => `pre-check failed (exit ${l.exit}): ${clip(l.command, 80)}; output tail: ${clip(tailUtf8(l.tail ?? "", 400), 150)}`), ...baseFindings.slice(0, 6)];
    run.diagnostics.push(`stage ${tester.id}: pre-check failed (${clip(first.command, 100)}, exit ${first.exit}); implementer revises, the reviewer is not dispatched`.slice(0, 400));
    return this._failAuthor(run, tester, { problems, result: null });
  },

  // ---- handoff compression on context overflow (P6-4) -----------------------------------------------------------------

  // Once per stage, when no larger lane exists: the handoff keeps the plan, the references and the last failure tail and
  // drops the older narrative. Returns true when the stage may retry with the compact handoff.
  _compressHandoff(run, stage) {
    if (this.config?.generation?.compressHandoff === false || stage.compressHandoff === true) return false;
    stage.compressHandoff = true;
    run.diagnostics.push(`stage ${stage.id}: context overflow with no larger route; retrying once with a compressed handoff (plan, references and last failure tail only)`.slice(0, 400));
    stage.errors.push("context overflow: retrying once with a compressed handoff");
    return true;
  },

  // Last failing (else last) check result of the run, shortened: the only log a compressed handoff keeps.
  _compactLogBlock(run) {
    const logs = run.stages.filter((s) => s.role === "tester" && Array.isArray(s.testLogs)).flatMap((s) => s.testLogs.map((l) => ({ ...l, stageId: s.id })));
    if (!logs.length) return "";
    const last = logs.filter((l) => Number.isInteger(l.exit) && l.exit !== 0).at(-1) ?? logs.at(-1);
    return `last check result: [${last.stageId}] ${clip(last.command, 200)} | exit code: ${last.exit ?? "unknown"}${last.tail ? `\n  output (last bytes):\n${tailUtf8(last.tail, 1200)}` : ""}`;
  },

  // ---- side children (plan critic, recut planner) ---------------------------------------------------------------------

  // A child that is not a stage of the plan: free band only, read-only, counted in the child cap, journalled like any attempt.
  // opts.prefer: lane names tried first (each through the normal free-band route search, so a base lane may become its `-free`
  // variant); then the role's own routes.
  async _sideChild(run, base, { id, role, purpose, text }, accepts, opts = {}) {
    const side = {
      id: id.slice(0, 48), role, agent: ROLE_AGENTS[role], depends_on: [base.id], status: "running", childID: null, attempt: 1,
      lane: null, result: null, errors: [], qualityFailures: {}, approvedBands: [], band: "free", priceClass: "free",
      required_capabilities: [], difficulty: base.difficulty, purpose, side: { text }, recommended_lane: role === "planner" ? "plan" : "review", model_tier: "free",
    };
    const snap = this._checkedSnapshot();
    let sel = null;
    for (const name of Array.isArray(opts.prefer) ? opts.prefer : []) {
      sel = this._selectLane({ ...side, role: "__side", recommended_lane: name }, snap, null, "free", {});
      if (sel) break;
    }
    for (const accept of sel ? [] : [...accepts, null]) {
      sel = this._selectLane(side, snap, null, "free", accept ? { accept } : {});
      if (sel) break;
    }
    if (!sel) return { skipped: "no admissible free route" };
    side.lane = sel.lane;
    const outcome = await this._attemptChild(run, side, role, side.agent, { lane: sel.lane, model: sel.model }, false);
    return { side, outcome };
  },

  _sideHandoff(run, stage, role) {
    const shape = [
      "Return EXACTLY ONE final JSON object as your last message (StageResult). Do not write it to a file.",
      `{ "stageId": "${stage.id}", "status": "pass|changes|blocked", "summary": "One short sentence (max 300 characters).",`,
      `  "evidence": [{"kind":"file|test|source|diff","ref":"<relative path or source>","observation":"..."}] (max 12),`,
      `  "findings": [{"severity":"info|warning|critical","message":"...","file":"...","proposedFix":"..."}] (max 10),`,
      `  "unverified": ["..."] }`,
      role === "planner" || role === "researcher" ? 'plus "scope": [...], "steps": [...], "acceptance": [...] (non-empty arrays of strings)' : "",
    ].filter(Boolean);
    return [
      "FL MANAGED STAGE - read-only mode. Do not use tools other than the ones enabled for you.",
      "This handoff supplies the complete stage contract. Skill loading is disabled in managed sessions.",
      `run: ${run.runId} | stage: ${stage.id} | role: ${role}`,
      this._languageLine(),
      taskBriefLine(run),
      stage.side.text,
      "",
      ...shape,
      "Rules: relative paths only; never invent evidence - list what you did not verify in \"unverified\".",
    ].join("\n");
  },

  // ---- plan critic (heavy tasks) ----------------------------------------------------------------------------------------

  // What triggers the critic: "difficulty <level>", "stages <n>" or null. The run's difficulty is the higher of the stage's and the
  // assessment's; a missing one counts as normal.
  _criticTrigger(run, stage) {
    const cfg = { enabled: true, minStages: 0, minDifficulty: "normal", ...(this.config?.generation?.planCritic ?? {}) };
    if (!cfg.enabled || run._dry || stage.criticDone || (stage.role !== "planner" && stage.role !== "architect")) return null;
    const rank = (d) => CRITIC_LEVELS.indexOf(d);
    const known = [stage.difficulty, run.taskInfo?.difficulty].filter((d) => rank(d) >= 0);
    const level = known.length ? known.reduce((a, b) => (rank(b) > rank(a) ? b : a)) : "normal";
    if (rank(level) >= Math.max(0, rank(cfg.minDifficulty))) return `difficulty ${level}`;
    if (cfg.minStages > 0 && run.stages.length >= cfg.minStages) return `stages ${run.stages.length}`;
    return null;
  },

  _criticApplies(run, stage) {
    return this._criticTrigger(run, stage) !== null;
  },

  // The project's own rules and architecture documents as relative paths: the first existing ones of a fixed list, at most 6.
  _projectRuleDocs() {
    const root = this.workspace;
    if (!root) return [];
    const out = [];
    for (const rel of CRITIC_RULE_FILES) {
      if (out.length >= CRITIC_RULE_MAX) break;
      const abs = join(root, rel);
      try {
        if (!existsSync(abs)) continue;
        if (statSync(abs).isDirectory()) {
          for (const name of readdirSync(abs).filter((n) => /\.md$/i.test(n)).sort().slice(0, 2)) if (out.length < CRITIC_RULE_MAX) out.push(`${rel}/${name}`);
        } else out.push(rel);
      } catch { /* unreadable: skip */ }
    }
    return out;
  },

  _criticText(run, stage) {
    const r = stage.result ?? {};
    const list = (label, items, max, n) => (Array.isArray(items) && items.length ? [`${label}:`, ...items.slice(0, max).map((x) => `- ${clip(x, n)}`)] : []);
    const commands = (this._planVerification(run)?.commands ?? []).map((c) => `${clip(c.command, 160)} (${clip(c.purpose, 80)})`);
    // Architecture questions: an architect stage, or a plan whose scope spans more than one top-level directory.
    const top = (x) => { const p = x.replace(/^\.?\//, ""); return p.includes("/") ? p.split("/")[0] : "."; };
    const tops = new Set((Array.isArray(r.scope) ? r.scope : []).filter((x) => typeof x === "string" && x).map(top));
    const architectural = stage.role === "architect" || tops.size > 1;
    const rules = this._projectRuleDocs();
    return [
      "You are the plan critic. Review the plan below read-only (you may read the files it names). Judge only: missing steps, wrong order, untestable acceptance criteria, scope creep, and tests that do not match the change. Reserve broad suites for release or explicit project requirements.",
      "Report each real problem as a finding: severity \"critical\" when the plan would fail or break the task, \"warning\" for a real gap, with a proposedFix. Do NOT rewrite the plan, do not nitpick style. A sound plan: status \"pass\" and findings [].",
      rules.length ? "Project rules (read them first; flag a plan that contradicts them):" : "No project rules or architecture documents found.",
      ...rules.map((p) => `- ${p}`),
      "Which existing module does the same kind of thing, and does the plan follow it? If the plan does it differently from how the project already does, name that module in a finding.",
      ...(architectural ? ["Architecture: module boundaries and ownership; data and contract changes (API, schema, config) and their callers; migration and compatibility; a simpler alternative with fewer files; failure modes."] : []),
      `plan summary: ${clip(r.summary, 300)}`,
      ...list("scope", r.scope, 12, 160),
      ...list("steps", r.steps, 14, 240),
      ...list("acceptance", r.acceptance, 10, 200),
      ...list("verification commands", commands, 8, 260),
      ...list("stages of the run", run.stages.map((s) => `${s.id} [${s.role}] ${clip(s.purpose, 120)}`), 12, 200),
    ].join("\n");
  },

  // One critic pass over a freshly passed plan, then at most one planner revision with its findings. Never fails the stage:
  // a missing route, a failed critic or a failed revision leaves the original plan standing.
  async _planCritic(run, stage, ctx, laneChoice) {
    const trigger = this._criticTrigger(run, stage) ?? "n/a";
    stage.criticDone = true;
    const prev = stage.result;
    const families = this._routeFamilies(stage.lane);
    const differentFamily = (info) => info.lane !== stage.lane && !(families?.length && info.families?.length && families[0] === info.families[0]);
    const another = (info) => info.lane !== stage.lane;
    const crit = await this._sideChild(run, stage, { id: `${stage.id}-critic`, role: "reviewer", purpose: "Critique the plan", text: this._criticText(run, stage) }, [differentFamily, another]);
    if (crit.skipped) { run.diagnostics.push(`stage ${stage.id}: plan critic skipped (${crit.skipped})`); return; }
    const result = crit.side.result;
    if (!["pass", "gate"].includes(crit.outcome.kind) || !result || !Array.isArray(result.findings)) {
      run.diagnostics.push(`stage ${stage.id}: plan critic did not deliver (${crit.outcome.kind}${crit.outcome.message ? `: ${clip(crit.outcome.message, 100)}` : ""}); the plan proceeds unreviewed`.slice(0, 400));
      return;
    }
    const findings = result.findings.filter((f) => f?.severity === "warning" || f?.severity === "critical").slice(0, 8);
    run.diagnostics.push(`stage ${stage.id}: plan critic [${trigger}] (${this._routeName(crit.side.lane)}): ${findings.length ? `${findings.length} finding(s); one planner revision` : "no findings"}`.slice(0, 400));
    if (!findings.length || run._cancelRequested) return;
    stage.criticFindings = findings.map((f) => `- [${f.severity}] ${clip(f.message, 300)}${f.proposedFix ? ` (fix: ${clip(f.proposedFix, 200)})` : ""}`);
    stage.dialog = null;
    stage.status = "running";
    const outcome = await this._attemptChild(run, stage, ctx.role, ctx.agent, laneChoice, false);
    if (outcome.kind === "questions") { stage.status = "pending"; stage.result = null; return; }
    delete stage.criticFindings;
    if (outcome.kind === "pass") {
      stage.status = "passed";
      run.diagnostics.push(`stage ${stage.id}: plan revised once after the critic's findings`);
    } else {
      stage.status = "passed";
      stage.result = prev;
      run.diagnostics.push(`stage ${stage.id}: plan revision after the critic did not pass (${outcome.kind}); the original plan is kept`.slice(0, 400));
    }
  },

  // ---- recut (P6-5) ------------------------------------------------------------------------------------------------------

  // A write stage failed every allowed band: the planner may cut it ONCE into at most 3 smaller stages with separable files.
  // A recut stage is never recut again (depth 1, as in the orchestrator). Returns true when the plan was rewritten (run._rewind set).
  async _recutStage(run, stage, reason) {
    if (this.config?.generation?.recutStages === false || run._dry || run._cancelRequested) return false;
    if (stage.recutOf) { run.diagnostics.push(`stage ${stage.id}: a recut stage is never recut again`); return false; }
    if (!WRITE_ROLES.has(stage.role) || run.mode !== "write" || stage.recutTried) return false;
    stage.recutTried = true;
    const scope = run.stages.filter((s) => s.role === "planner" && s.status === "passed" && Array.isArray(s.result?.scope)).flatMap((s) => s.result.scope.filter((x) => typeof x === "string" && x));
    const known = [...new Set([...(stage.verifiedChangedPaths ?? []), ...(stage.carry?.files ?? [])])];
    const text = [
      `The stage "${stage.id}" failed in every allowed band (${clip(reason, 200)}). Decide whether it can be cut into 2 or 3 smaller sequential stages whose FILES DO NOT OVERLAP (each sub-stage owns its own files).`,
      `stage purpose: ${clip(stage.purpose, 600)}`,
      stage.validation ? `required validation: ${clip(stage.validation, 300)}` : "",
      scope.length ? `planned scope: ${scope.slice(0, 16).join(", ")}` : "",
      known.length ? `files already changed by the failed attempts (they stay on the tree): ${known.slice(0, 16).join(", ")}` : "",
      "If the work is separable: status \"pass\", \"steps\" = one entry per sub-stage, each as `<comma-separated relative files> :: <what that sub-stage does>` (at most 3 entries, no file in two entries), \"scope\" = all those files, \"acceptance\" = what must hold afterwards.",
      "If the files are not separable (one change touches the same files everywhere) or one stage is already the smallest sensible unit: status \"blocked\" and say why in summary. Do not invent a split. Even when blocked, fill scope, steps and acceptance with [\"n/a\"].",
    ].filter(Boolean).join("\n");
    const cut = await this._sideChild(run, stage, { id: `${stage.id}-recut`, role: "planner", purpose: "Cut the failed stage into smaller stages", text }, [() => true]);
    if (cut.skipped) { run.diagnostics.push(`stage ${stage.id}: recut skipped (${cut.skipped})`); return false; }
    const result = cut.side.result;
    if (cut.outcome.kind !== "pass" || result?.status !== "pass") {
      run.diagnostics.push(`stage ${stage.id}: recut refused - ${clip(result?.status === "blocked" ? result.summary : (cut.outcome.message ?? cut.outcome.kind), 160)}; stage blocked`.slice(0, 400));
      return false;
    }
    const parts = [];
    for (const step of Array.isArray(result.steps) ? result.steps : []) {
      const [files, ...rest] = String(step).split("::");
      const list = files.split(",").map((f) => f.trim()).filter(Boolean);
      const purpose = rest.join("::").trim();
      if (!list.length || !purpose || !list.every(safePath)) { parts.length = 0; break; }
      parts.push({ files: list, purpose: purpose.slice(0, 600) });
    }
    const inScope = (path) => !scope.length || scope.some((s) => path === s || path.startsWith(s.endsWith("/") ? s : `${s}/`));
    const seen = new Set();
    const overlapping = parts.some((p) => p.files.some((f) => (seen.has(f) ? true : (seen.add(f), false))));
    if (parts.length < 2 || parts.length > 3 || overlapping || parts.some((p) => !p.files.every(inScope))) {
      run.diagnostics.push(`stage ${stage.id}: recut refused - the planner's split is not valid (2..3 sub-stages, separable files inside the planned scope); stage blocked`);
      return false;
    }
    if (run.stages.length - 1 + parts.length > this.limits.maxStages) {
      run.diagnostics.push(`stage ${stage.id}: recut refused - the plan would exceed limits.maxStages (${this.limits.maxStages}); stage blocked`);
      return false;
    }
    const snap = this._checkedSnapshot();
    const keep = ["role", "recommended_lane", "model_tier", "required_capabilities", "validation", "escalation_conditions", "difficulty", "writePaths", "autoAdded"];
    const fresh = [];
    for (let i = 0; i < parts.length; i++) {
      const s = { id: `${stage.id.slice(0, 44)}-r${i + 1}`, depends_on: i === 0 ? [...(stage.depends_on ?? [])] : [fresh[i - 1].id] };
      for (const k of keep) if (stage[k] !== undefined) s[k] = stage[k];
      Object.assign(s, {
        purpose: `${parts[i].purpose} (files: ${parts[i].files.join(", ")}; part ${i + 1} of ${parts.length} of "${clip(stage.purpose, 200)}"; earlier attempts may have left partial changes on the tree: inspect them, keep what is right, touch only these files)`.slice(0, 900),
        status: "pending", childID: null, attempt: 0, agent: ROLE_AGENTS[stage.role], result: null, errors: [], qualityFailures: {}, approvedBands: [], recutOf: stage.id,
      });
      const sel = this._selectLane(s, snap, null, "free", { search: true });
      if (!sel) { run.diagnostics.push(`stage ${stage.id}: recut refused - no free route for sub-stage ${s.id}; stage blocked`); return false; }
      Object.assign(s, { lane: sel.lane, band: "free", priceClass: "free" });
      fresh.push(s);
    }
    const ids = fresh.map((s) => s.id);
    for (const s of run.stages) if ((s.depends_on ?? []).includes(stage.id)) s.depends_on = s.depends_on.flatMap((d) => (d === stage.id ? ids : [d]));
    run.stages = run.stages.flatMap((s) => (s.id === stage.id ? fresh : [s]));
    run.order = run.order.flatMap((id) => (id === stage.id ? ids : [id]));
    (run.recuts ??= []).push({ stageId: stage.id, into: ids, reason: clip(reason, 200) });
    run.diagnostics.push(`stage ${stage.id}: failed every allowed band; recut once into ${ids.length} smaller stages (${ids.join(", ")}) with separable files`.slice(0, 400));
    run._rewind = true;
    return true;
  },
};
