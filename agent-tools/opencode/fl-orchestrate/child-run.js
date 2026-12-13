// fl-orchestrate / child-run.js
// Child run: one stage in one child session (the band loop with technical fallback, quality revisions, session creation and the settled turn), the stage journal, and the permission ruleset a child session gets.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { tierDifficulty } from "./routes.js";
import { classifyChildError, childErrorDetail } from "./errors.js";
import { bandOf, costProblem, isPaidBand, takeReservation } from "./paid-policy.js";
import { ERR, validateStageResult, extractFinalJson, isTestCommand, laneBand, effectiveEscalation } from "./contracts.js";
import { EXEC_ROLES, FINDING_ROLES, PERMISSION_ALIASES, REVIEWER_ROLES, TEST_PATH_PATTERNS, TEST_WRITE_ROLES, WRITE_ROLES } from "./roles.js";
import { HANDOFF_MAX_CHARS, stageContractRule, stageRules, taskBriefLine } from "./handoffs.js";
import { sleep } from "./runner.js";
import { prompt as promptText, fill as fillPrompt } from "./prompts.generated.js";

const CARRY_PATCH_MAX = 6000;
const CARRY_FILES_MAX = 50;
// Seconds or HTTP-date `retry-after` header of a child error, in ms, or null when unknown.
function retryAfterMs(error, nowMs) {
  const headers = error?.data?.responseHeaders;
  if (!headers || typeof headers !== "object") return null;
  const key = Object.keys(headers).find((name) => name.toLowerCase() === "retry-after");
  const raw = key === undefined ? undefined : String(headers[key]).trim();
  if (!raw) return null;
  if (/^\d+(\.\d+)?$/.test(raw)) return Math.round(Number(raw) * 1000);
  const at = Date.parse(raw);
  return Number.isNaN(at) ? null : Math.max(0, at - nowMs);
}
// ---------------------------------------------------------------------------
// Permission rulesets (session-level, v2 PermissionRuleset = array of
// {permission, pattern, action}). Last matching rule wins. These are the
// restrictive defaults; native user permissions are never weakened.
// ---------------------------------------------------------------------------

const rule = (permission, action, pattern = "*") => ({ permission, pattern, action });
// Each plugin rule is emitted under both the 1.x and the 2.x permission name (PERMISSION_ALIASES), the new one right
// after the old one, so the rule order (last match wins) is the same on 1.x and 2.x; a name the running version does not
// know never matches anything.
const withAliases = (rules) => rules.flatMap((entry) => (Object.hasOwn(PERMISSION_ALIASES, entry.permission)
  ? [entry, { ...entry, permission: PERMISSION_ALIASES[entry.permission] }]
  : [entry]));
export function rulesetFor(role, mode, writePaths = [], nativePermission = [], testCommands = [], skills = []) {
  const testWrite = mode === "write" && TEST_WRITE_ROLES.has(role);
  const write = (mode === "write" && WRITE_ROLES.has(role)) || testWrite;
  const exec = EXEC_ROLES.has(role);
  // OpenCode evaluates native agent rules first. Do not add grants here:
  // doing so would override native path-specific asks/denials. Only narrow
  // permissions for the stage's role; file/command choice is project-specific.
  const rs = [...nativePermission];
  if (!write) rs.push(rule("edit", "deny"));
  if (!exec && (!write || testWrite)) rs.push(rule("bash", "deny"));
  // A test-writing role may edit test paths only: every edit is denied, then the test patterns are allowed after it (the
  // last matching rule wins); the native denials re-appended at the end still win over these grants.
  if (testWrite) {
    rs.push(rule("edit", "deny"));
    for (const pattern of TEST_PATH_PATTERNS) rs.push(rule("edit", "allow", pattern));
  }
  // OpenCode 2.x "execute" (code mode) runs model-written code that calls other tools; a stage that does not write has
  // read/grep/glob for everything it needs, so it gets no second way to reach tools it is denied.
  if (!write) rs.push(rule("execute", "deny"));
  rs.push(rule("task", "deny"));
  rs.push(rule("todowrite", "deny"));
  rs.push(rule("skill", "deny"));
  // generation.stageSkills: the listed skills of this role are allowed AFTER the deny (last matching rule wins) and
  // BEFORE the native denials re-appended below, so a native deny of a skill still wins.
  for (const name of Array.isArray(skills) ? skills : []) rs.push(rule("skill", "allow", name));
  rs.push(rule("fl_orchestrate", "deny"));
  // testCommands is an exact-match allowlist for the tester only: no wildcard can be in the list (isTestCommand), so each
  // rule matches exactly one command string. Placed before the native denials re-appended below, so those still win.
  // Every other command (plan-provided or not) keeps the native decision, normally "ask". The write implementer gets no
  // bash grant at all.
  if (role === "tester") {
    for (const command of Array.isArray(testCommands) ? testCommands : []) if (isTestCommand(command)) rs.push(rule("bash", "allow", command));
  }
  // Questions go through the coordinator (planner questions arrive in the StageResult), never through the native tool.
  rs.push(rule("question", "deny"));
  // Session rules come after agent rules in OpenCode. Keep native denials
  // last so a narrowed session grant cannot override them.
  rs.push(...nativePermission.filter((entry) => entry.action === "deny"));
  // The leading copy of the native rules stays as OpenCode gave it; everything the plugin adds gets the 2.x aliases.
  return [...rs.slice(0, nativePermission.length), ...withAliases(rs.slice(nativePermission.length))];
}

const STUCK_WRITER_REASON = "could not stop the rate-limited child; not starting another writer on the same tree";
const STUCK_READER_NOTE = "could not stop the rate-limited child; not starting another child for this stage";

export const childRunMethods = {
  // After a rate-limited child was stopped: wait for its abort. True when that child is still active (the abort was not
  // acknowledged), so nothing may start next to it.
  async _awaitStoppedChild(run, stage) {
    const childID = stage.childID;
    if (!childID) return false;
    await run.activeChildren.get(childID)?.abort;
    return run.activeChildren.has(childID);
  },

  // One band's worth of work for a stage. Returns { done: true } when the stage reached a final or waiting
  // state, or { escalate: true, reason } when the band's quality budget is spent.
  async _runInBand(run, stage, band, ctx) {
    const { role, agent, isWrite } = ctx;
    const maxQF = this.limits.maxQualityRevisions + 1;
    const qualityFailures = () => stage.qualityFailures[band] ?? 0;
    let laneChoice = { lane: stage.lane, model: this.lanes[stage.lane] };
    // A revision owed on the current tree: a reviewer's critical finding (same band) or a writer escalation.
    if (isWrite && stage.carry?.kind === "revision") return this._reviseLoop(run, stage, band, ctx, laneChoice);
    if (qualityFailures() >= maxQF) return { escalate: true, quality: true, reason: `quality failed ${maxQF} times in band ${band}` };

    let attempt = 0;
    const unavailable = new Map(); // free lanes that answered "unavailable" (onFreeUnavailable = subscription)
    const waited = new Set(); // free lanes that already had their one short Retry-After wait
    attemptLoop: while (attempt < this.limits.maxStageAttempts) {
      attempt++;
      stage.attempt = attempt;
      if (run._cancelRequested) {
        stage.status = "skipped";
        return { done: true };
      }
      const independence = this._checkIndependence(run, stage, band, laneChoice);
      if (independence.action === "escalate") return { escalate: true, reason: independence.reason, independence: true };
      laneChoice = independence.laneChoice;
      const outcome = await this._attemptChild(run, stage, role, agent, laneChoice, isWrite);
      switch (outcome.kind) {
        case "pass":
          for (const note of stage.independence?.unverified ?? []) {
            if (stage.result && !(stage.result.unverified ??= []).includes(note)) stage.result.unverified.push(note);
          }
          if (REVIEWER_ROLES.has(stage.role) && stage.startFallback && stage.result) {
            const note = `not independently reviewed (paid reviewer unavailable: ${stage.startFallback})`;
            if (!(stage.result.unverified ??= []).includes(note)) stage.result.unverified.push(note);
          }
          stage.status = "passed";
          delete stage.carry;
          if (this._criticApplies(run, stage)) await this._planCritic(run, stage, ctx, laneChoice);
          return { done: true };
        case "cancelled":
          stage.status = "skipped";
          return { done: true };
        case "questions":
          // The run is awaiting_answer; the stage continues in the same child session once answered (stage.dialog).
          stage.status = "pending";
          stage.result = null;
          return { done: true };
        case "dialog_assumed":
          // Mode recommended: the assumptions go into the same session at once; the attempt is not used up.
          stage.result = null;
          attempt--;
          continue attemptLoop;
        case "dialog_blocked":
          stage.result = null;
          this._blockStage(run, stage, outcome.message);
          return { done: true };
        case "budget": {
          // A paid Start that cannot dispatch (limit, cap, Never, no usable lane) falls back to the free route.
          const back = this._dispatchFallback(run, stage, band, outcome.message);
          if (back) return back;
          this._blockStage(run, stage, outcome.message);
          return { done: true };
        }
        case "auth":
          // Rejected credentials never become a reason to try another band, and are not retried.
          this._blockStage(run, stage, `provider rejected the credentials in band ${band} (${outcome.message}); not retried, no other band tried`);
          return { done: true };
        case "unavailable": {
          // 429 / quota / overload is unavailability, not poor quality: wait inside the deadline if the provider
          // said how long, otherwise block. NEVER a dearer band, except the opt-in escalation.onPaidUnavailable
          // = next_band for an unavailable SUBSCRIPTION (included -> priced through the normal gate).
          if (this._subscriptionFallback(stage, band)) {
            const reason = `subscription unavailable → balance (${outcome.message})`.slice(0, 280);
            stage.errors.push(`provider unavailable in band ${band}; moving to the next paid band (escalation.onPaidUnavailable=next_band)`);
            run.diagnostics.push(`stage ${stage.id}: ${reason}`.slice(0, 400));
            return { escalate: true, reason };
          }
          if (band === "free") unavailable.set(laneChoice.lane, outcome.retryAfterMs);
          // Another free route is bounded by the routes themselves (each throttled lane is skipped), so a switch does not use up
          // an attempt: the attempts stay for a Retry-After wait on the last route.
          const freePlan = this._freeUnavailablePlan(stage, band, unavailable, true, waited, run);
          if (outcome.providerRetry) {
            // OpenCode was retrying a rate limit inside the child; the child was stopped. Wait for its abort so the next
            // attempt never overlaps it, and note the problem with what happens next.
            const stuck = await this._awaitStoppedChild(run, stage);
            this._noteProviderRetry(run, stage, laneChoice.lane, outcome, stuck ? null : freePlan?.alt?.lane);
            if (stuck) {
              // The abort was not acknowledged: the child may still run. No other child starts (never two on one stage / tree).
              if (isWrite || EXEC_ROLES.has(role)) {
                this._blockStage(run, stage, STUCK_WRITER_REASON);
                return { done: true };
              }
              run.diagnostics.push(`stage ${stage.id}: ${STUCK_READER_NOTE}`.slice(0, 400));
              stage.errors.push(STUCK_READER_NOTE);
              break attemptLoop;
            }
          }
          if (freePlan?.alt) {
            attempt--;
            stage.errors.push(`provider ${outcome.providerRetry ? "rate-limited" : "unavailable"} on free route "${this._routeName(laneChoice.lane)}"; retrying on free route "${this._routeName(freePlan.alt.lane)}" (same band)`);
            laneChoice = { ...freePlan.alt, selectOpts: { skip: [...unavailable.keys()] } };
            continue attemptLoop;
          }
          if (freePlan?.move) {
            const reason = `free lanes unavailable → subscription (${outcome.message})`.slice(0, 280);
            stage.errors.push(`provider unavailable in band free; moving to the subscription (escalation.onFreeUnavailable=subscription)`);
            run.diagnostics.push(`stage ${stage.id}: ${reason}`.slice(0, 400));
            return { escalate: true, reason, onlyBand: "included" };
          }
          unavailable.clear();
          const remaining = this.limits.runTimeoutMs - (this.now() - run.startedAt - (Number.isFinite(run.pausedMs) ? run.pausedMs : 0));
          const wait = outcome.retryAfterMs;
          if (!(Number.isFinite(wait) && wait >= 0 && wait < remaining && attempt < this.limits.maxStageAttempts)) {
            this._blockStage(run, stage, `provider unavailable in band ${band} (${outcome.message}); ${Number.isFinite(wait) ? "Retry-After does not fit the run deadline or no attempt is left" : "no Retry-After given"}; not escalating to a dearer band`);
            return { done: true };
          }
          stage.errors.push(`provider unavailable in band ${band}; waiting ${wait} ms (Retry-After)`);
          if (band === "free") waited.add(laneChoice.lane);
          await sleep(wait);
          continue attemptLoop;
        }
        case "context_overflow": {
          const snap = this._checkedSnapshot();
          const current = this._laneContext(snap, laneChoice.lane);
          const bigger = current === null || attempt >= this.limits.maxStageAttempts ? null
            : this._selectLane(stage, snap, null, band, { skip: [laneChoice.lane], minContext: current });
          if (!bigger && this._compressHandoff(run, stage)) {
            // P6-4: no larger route - one retry on the same route with the compressed handoff before the block.
            attempt--;
            continue attemptLoop;
          }
          if (!bigger) {
            this._blockStage(run, stage, `context overflow in band ${band} and no route in this band with a larger guaranteed context${stage.compressHandoff ? " (also after one retry with a compressed handoff)" : ""}`);
            return { done: true };
          }
          stage.errors.push(`context overflow on "${this._routeName(laneChoice.lane)}"; retrying on "${this._routeName(bigger.lane)}" (larger context, same band)`);
          laneChoice = { ...bigger, selectOpts: { skip: [laneChoice.lane], minContext: current } };
          continue attemptLoop;
        }
        case "invalid": {
          // An invalid StageResult (or StructuredOutputError) is a quality failure, not a technical one.
          stage.errors.push(`invalid StageResult: ${outcome.message}`);
          const r = await this._qualityFailure(run, stage, band, ctx, laneChoice,
            { reason: `invalid StageResult: ${outcome.message}`, problems: [outcome.message], revisable: false, diff: outcome.diff });
          if (r.final) return r.final;
          continue attemptLoop;
        }
        case "gate": {
          stage.errors.push(...outcome.problems);
          const critical = (outcome.result?.findings ?? []).some((f) => f?.severity === "critical");
          if (role === "tester") {
            // A failing pre-check (plan command in testCommands, or a lintCommand) goes back to the implementer, not to the reviewer.
            const back = this._precheckSendBack(run, stage);
            if (back) return back;
            stage.status = "failed";
            return { done: true };
          }
          if (FINDING_ROLES.has(role) || stage.requiredReview) {
            // A reviewer's critical finding is a quality failure of the AUTHOR stage (00-architecture 6). The qa-explorer's
            // too, but only when its walk-through is real: a report the gate refused (no browser call) is not sent to the author.
            if (critical && (role !== "qa-explorer" || outcome.revisable)) return this._failAuthor(run, stage, outcome);
            stage.status = "failed";
            return { done: true };
          }
          if (outcome.result?.status === "blocked") {
            // The stage could not do the task; a dearer model would not change that.
            run.diagnostics.push(`stage ${stage.id}: ${outcome.problems[0] ?? "stage reported blocked"} - blocked by the stage, run blocked`);
            stage.status = "failed";
            run.state = "blocked";
            return { done: true };
          }
          if (outcome.revisable && !isWrite) {
            // Read-only stage reported changes: report findings, no writes. The first finding stays in the
            // diagnostic so a critical read-only diagnosis is not only a bare "changes" note.
            const first = String(outcome.problems[0] ?? "").slice(0, 120);
            stage.status = "passed";
            stage.result = outcome.result;
            run.diagnostics.push(`stage ${stage.id}: gate 'changes' in read-only mode - findings reported, no edits made${first ? `; first finding: ${first}` : ""}`);
            return { done: true };
          }
          const r = await this._qualityFailure(run, stage, band, ctx, laneChoice, {
            reason: `quality gate failed: ${outcome.problems.slice(0, 2).join("; ")}`,
            problems: outcome.problems, revisable: outcome.revisable, result: outcome.result, diff: outcome.diff,
          });
          if (r.final) return r.final;
          continue attemptLoop;
        }
        default: {
          // Technical failure: at most one confirmed other route IN THE SAME BAND (the next entry of the band's routes), then stop (spec 8).
          run.diagnostics.push(`stage ${stage.id} attempt ${attempt}: ${outcome.code} ${outcome.message ?? ""}`.slice(0, 400));
          // A stage timeout is a technical failure: the timed-out child is aborted and settled BEFORE any other route
          // starts (never two children of one stage), the run record names the timeout, and the alternate follows the
          // same rules as any technical fallback (same band, read-only stage, one alternate) and the run deadline.
          let timedOutOn = null;
          if (outcome.kind === "timeout") {
            timedOutOn = this._routeName(laneChoice.lane);
            stage.errors.push(`stage timed out on route "${timedOutOn}" after ${this.limits.stageTimeoutMs} ms`);
            await Promise.all([...run.activeChildren.values()].map((child) => child.abort).filter(Boolean));
          }
          // No-progress detection: if the same failure repeats, stop retrying instead
          // of burning another attempt/lane on an identical error (spec P2.7).
          const techFp = `${outcome.code}:${(outcome.message ?? "").slice(0, 200)}`;
          if (stage._lastTechFailureFp === techFp && attempt > 1) {
            run.diagnostics.push(`stage ${stage.id}: no progress (repeated ${outcome.code}) - stopping retries`);
            stage.errors.push("no progress: repeated failure without new evidence");
            break attemptLoop;
          }
          stage._lastTechFailureFp = techFp;
          const runLeft = this.limits.runTimeoutMs - (this.now() - run.startedAt - (Number.isFinite(run.pausedMs) ? run.pausedMs : 0));
          if (!run.activeChildren.size && runLeft > 0 &&
              !isWrite && !EXEC_ROLES.has(role) && attempt === 1 && attempt < this.limits.maxStageAttempts) {
            // After a timeout prefer a route of another model family when families are known; else the next route.
            const failedFamilies = this._routeFamilies(laneChoice.lane);
            const otherFamily = timedOutOn && failedFamilies
              ? (info) => Array.isArray(info.families) && info.families.length > 0 && !info.families.some((f) => failedFamilies.includes(f)) : null;
            const snap = this._checkedSnapshot();
            const alternate = (otherFamily && this._selectLane(stage, snap, laneChoice.lane, band, { accept: otherFamily }))
              || this._selectLane(stage, snap, laneChoice.lane, band);
            if (alternate) {
              stage.errors.push(`technical fallback to "${this._routeName(alternate.lane)}" (next route of the same band ${band})`);
              if (timedOutOn) run.diagnostics.push(`stage ${stage.id}: timeout on "${timedOutOn}", child aborted; switched to "${this._routeName(alternate.lane)}" (same band ${band})`.slice(0, 400));
              laneChoice = alternate;
              continue attemptLoop;
            }
          }
          break attemptLoop;
        }
      }
    }
    stage.status = "failed";
    run.diagnostics.push(`stage ${stage.id}: failed after ${stage.attempt} attempt(s)`);
    return { done: true };
  },

  // Counts one quality failure of `stage` in `band`. Returns { final } when the band loop must stop (a revision
  // finished, or the band escalates) or { retry: true } when the caller attempts the stage again in the band.
  async _qualityFailure(run, stage, band, ctx, laneChoice, { reason, problems, revisable, result, diff }) {
    const maxQF = this.limits.maxQualityRevisions + 1;
    stage.qualityFailures[band] = (stage.qualityFailures[band] ?? 0) + 1;
    const failures = stage.qualityFailures[band];
    if (this._stalled(stage)) {
      // The same outcome twice in a row: not the same way again - next route/band through the cascade, or a block with the report.
      stage.qualityFailures[band] = Math.max(failures, maxQF);
      reason = `${this._stallReason(run, stage, band)}; ${reason}`;
      this._setCarry(stage, ctx.isWrite ? { kind: "revision", escalate: true, problems, result, diff } : { kind: "retry", escalate: false, problems, result });
      return { final: { escalate: true, quality: true, reason } };
    }
    if (ctx.isWrite) {
      this._setCarry(stage, { kind: "revision", escalate: false, problems, result, diff });
      if (failures < maxQF) {
        // First failure in the band: one targeted revision of the current tree. Nothing on the tree yet (the
        // child changed no file): a fresh attempt in the same band, with the rejection reason in the handoff.
        if (stage.carry.kind === "revision") {
          run.diagnostics.push(`stage ${stage.id}: ${revisable ? "quality gate changes" : "result rejected"} -> one targeted revision`);
          return { final: await this._reviseLoop(run, stage, band, ctx, laneChoice) };
        }
        return { retry: true };
      }
      // The band's quality budget is spent: the next band gets the writer escalation (revision on the current tree).
      this._setCarry(stage, { kind: "revision", escalate: true, problems, result, diff });
      return { final: { escalate: true, quality: true, reason } };
    }
    this._setCarry(stage, { kind: "retry", escalate: false, problems, result });
    if (failures >= maxQF) return { final: { escalate: true, quality: true, reason } };
    return { retry: true };
  },

  // What the next child must know: bounded rejection reasons, findings, changed files and the actual diff.
  // Persisted with the stage (so a restart while awaiting_escalation keeps it); never carries secrets.
  _setCarry(stage, { kind, escalate, problems = [], result, diff }) {
    const entries = Array.isArray(diff) ? diff : [];
    const diffFiles = entries.map((entry) => this._worktreePath(entry?.file)).filter((path) => this._projectPath(path));
    const files = [...new Set([...(stage.verifiedChangedPaths ?? []), ...(stage.carry?.files ?? []), ...diffFiles])].slice(0, CARRY_FILES_MAX);
    const patch = entries.map((entry) => [entry?.patch, entry?.diff].find((text) => typeof text === "string") ?? "")
      .filter(Boolean).join("\n").slice(0, CARRY_PATCH_MAX);
    const findings = Array.isArray(result?.findings) ? result.findings : [];
    stage.carry = {
      kind: kind === "revision" && !files.length ? "retry" : kind,
      escalate,
      problems: problems.slice(0, 6).map((problem) => String(problem).slice(0, 300)),
      findings: findings.slice(0, 10).map((f) => `- [${f?.severity}] ${String(f?.message ?? "").slice(0, 300)}${f?.proposedFix ? ` (fix: ${String(f.proposedFix).slice(0, 200)})` : ""}`),
      messages: findings.map((f) => String(f?.message ?? "")).sort(),
      files,
      patch,
    };
  },

  // The targeted revision(s) of a writer on the current tree, within one band. The first failure in a band gets
  // one revision; a revision that fails is the second failure and escalates (0 failures after an escalation
  // allow the same pair again in the new band).
  async _reviseLoop(run, stage, band, ctx, laneChoice) {
    const maxQF = this.limits.maxQualityRevisions + 1;
    let waits = 0;
    const unavailable = new Map();
    const waited = new Set();
    stage.revised = true; // P8-5: a revised stage never qualifies for a skipped review
    for (;;) {
      if ((stage.qualityFailures[band] ?? 0) >= maxQF) {
        // The next band takes over the current tree and may rewrite the changed files.
        if (stage.carry) stage.carry.escalate = true;
        return { escalate: true, quality: true, reason: `quality failed ${maxQF} times in band ${band}` };
      }
      run.qualityRevisions = (run.qualityRevisions ?? 0) + 1;
      stage.status = "pending";
      const carry = stage.carry;
      const rev = await this._revisionChild(run, stage, ctx.agent, laneChoice, carry);
      if (rev.kind === "cancelled") {
        stage.status = "skipped";
        return { done: true };
      }
      if (rev.kind === "budget") {
        this._blockStage(run, stage, rev.message);
        return { done: true };
      }
      if (rev.kind === "pass") {
        stage.status = "passed";
        stage.result = rev.result;
        delete stage.carry;
        return { done: true };
      }
      if (rev.kind === "unavailable") {
        // Unavailability is not a quality failure and never a reason for a dearer band (except included -> priced
        // with escalation.onPaidUnavailable = next_band; the next band takes over the current tree).
        if (this._subscriptionFallback(stage, band)) {
          if (stage.carry) stage.carry.escalate = true;
          stage.errors.push(`provider unavailable in band ${band}; moving to the next paid band (escalation.onPaidUnavailable=next_band)`);
          return { escalate: true, reason: `subscription unavailable → balance (${rev.message})`.slice(0, 280) };
        }
        if (band === "free") unavailable.set(laneChoice.lane, rev.retryAfterMs);
        const freePlan = this._freeUnavailablePlan(stage, band, unavailable, true, waited, run);
        if (rev.providerRetry) {
          const stuck = await this._awaitStoppedChild(run, stage);
          this._noteProviderRetry(run, stage, laneChoice.lane, rev, stuck ? null : freePlan?.alt?.lane);
          if (stuck) {
            this._blockStage(run, stage, STUCK_WRITER_REASON); // a revision always writes
            return { done: true };
          }
        }
        if (freePlan?.alt) {
          stage.errors.push(`provider ${rev.providerRetry ? "rate-limited" : "unavailable"} on free route "${this._routeName(laneChoice.lane)}"; retrying on free route "${this._routeName(freePlan.alt.lane)}" (same band)`);
          laneChoice = { ...freePlan.alt, selectOpts: { skip: [...unavailable.keys()] } };
          continue;
        }
        if (freePlan?.move) {
          if (stage.carry) stage.carry.escalate = true;
          const reason = `free lanes unavailable → subscription (${rev.message})`.slice(0, 280);
          stage.errors.push(`provider unavailable in band free; moving to the subscription (escalation.onFreeUnavailable=subscription)`);
          run.diagnostics.push(`stage ${stage.id}: ${reason}`.slice(0, 400));
          return { escalate: true, reason, onlyBand: "included" };
        }
        unavailable.clear();
        const remaining = this.limits.runTimeoutMs - (this.now() - run.startedAt - (Number.isFinite(run.pausedMs) ? run.pausedMs : 0));
        const wait = rev.retryAfterMs;
        if (Number.isFinite(wait) && wait >= 0 && wait < remaining && waits++ < this.limits.maxStageAttempts) {
          stage.errors.push(`provider unavailable in band ${band}; waiting ${wait} ms (Retry-After)`);
          if (band === "free") waited.add(laneChoice.lane);
          await sleep(wait);
          continue;
        }
        this._blockStage(run, stage, `provider unavailable in band ${band} during revision (${rev.message}); not escalating to a dearer band`);
        return { done: true };
      }
      if (rev.kind === "technical" || rev.kind === "timeout" || rev.kind === "error") {
        // Transport/provider fault: like any writer, not retried automatically and not a quality failure.
        stage.status = "failed";
        stage.errors.push(`revision child failed technically: ${rev.message ?? rev.code ?? rev.kind}`);
        run.diagnostics.push(`stage ${stage.id}: revision failed technically (${rev.message ?? rev.kind}); writer not retried`);
        return { done: true };
      }
      // No-progress: if the revision produced the same findings as the original, a dearer band cannot help.
      const origFindings = JSON.stringify(carry?.messages ?? []);
      const revFindings = JSON.stringify((stage.result?.findings ?? []).map((f) => f.message).sort());
      if (origFindings === revFindings && origFindings !== "[]") {
        run.diagnostics.push(`stage ${stage.id}: no progress (revision produced same findings) - stopping`);
        stage.status = "failed";
        stage.errors.push("no progress: revision did not change findings");
        run.state = "blocked";
        return { done: true };
      }
      stage.status = "running";
      stage.errors.push("revision did not clear the gate");
      stage.qualityFailures[band] = (stage.qualityFailures[band] ?? 0) + 1;
      if (this._stalled(stage)) {
        stage.qualityFailures[band] = Math.max(stage.qualityFailures[band], maxQF);
        const reason = this._stallReason(run, stage, band);
        this._setCarry(stage, { kind: "revision", escalate: true, problems: ["the previous revision did not clear the gate"], result: stage.result });
        return { escalate: true, quality: true, reason };
      }
      // An escalated revision keeps its permission to rewrite the changed files on the next try.
      this._setCarry(stage, { kind: "revision", escalate: carry?.escalate === true, problems: ["the previous revision did not clear the gate"], result: stage.result });
    }
  },

  // A reviewer's critical finding fails the AUTHOR stage(s) it reviewed: each is revised in its own band (or
  // escalated once that band's quality budget is spent) and the checks/review then run again on the new diff.
  _failAuthor(run, reviewer, outcome) {
    const byId = new Map(run.stages.map((s) => [s.id, s]));
    const ancestors = new Set();
    const walk = (s) => { for (const d of s.depends_on ?? []) if (!ancestors.has(d) && byId.has(d)) { ancestors.add(d); walk(byId.get(d)); } };
    walk(reviewer);
    const authors = run.stages.filter((s) => ancestors.has(s.id) && WRITE_ROLES.has(s.role) && s.status === "passed" && s.verifiedChangedPaths?.length);
    if (!authors.length || run.mode !== "write") {
      reviewer.status = "failed";
      run.diagnostics.push(`stage ${reviewer.id}: critical review finding, but no managed implementer stage to revise - reported, not retried`);
      return { done: true };
    }
    const authorIds = new Set(authors.map((s) => s.id));
    for (const author of authors) {
      const authorBand = bandOf(author);
      author.qualityFailures ??= {};
      author.qualityFailures[authorBand] = (author.qualityFailures[authorBand] ?? 0) + 1;
      this._setCarry(author, { kind: "revision", escalate: false, problems: outcome.problems, result: outcome.result });
      author.status = "pending";
      run.diagnostics.push(`stage ${author.id}: reviewer ${reviewer.id} found a critical problem -> revision in band ${authorBand}, then re-review`);
    }
    // Everything that verified or reviewed the old diff must run again on the new one.
    const reaches = (s, seen = new Set()) => (s.depends_on ?? []).some((d) => {
      if (authorIds.has(d)) return true;
      if (seen.has(d) || !byId.has(d)) return false;
      seen.add(d);
      return reaches(byId.get(d), seen);
    });
    const redo = (s) => s.id === reviewer.id || ((["tester", "debugger"].includes(s.role) || FINDING_ROLES.has(s.role)) && s.status === "passed" && reaches(s));
    for (const s of run.stages.filter(redo)) {
      s.status = "pending";
      s.result = null;
      s.errors = [];
      s.childID = null;
      s.attempt = 0;
    }
    run._rewind = true;
    return { done: true };
  },

  async _childRules(agent, role, mode, paths) {
    try {
      const response = await this.v2.app.agents({ directory: this.directory });
      const agents = response?.data ?? response;
      const permission = Array.isArray(agents) && agents.find((entry) => entry.name === agent)?.permission;
      if (!Array.isArray(permission) || !permission.every((entry) => entry &&
          typeof entry.permission === "string" && typeof entry.pattern === "string" &&
          ["allow", "ask", "deny"].includes(entry.action))) return null;
      return rulesetFor(role, mode, paths, permission, [...new Set([...this.testCommands, ...this.lintCommands])], this._skillsFor(role));
    } catch {
      return null;
    }
  },

  // Reserved only when a child session is about to be created (after consent in mode ask), and for EVERY paid
  // child session: first attempts, retries, revisions. Both limits must hold: per run and per UTC day across all
  // runs of the workspace. Returns null on success, otherwise the reason the dispatch must not start.
  // The lane in `laneChoice` is first checked against the CURRENT cards (it may have changed band since the stage was
  // admitted or approved): see _confirmLaneBand. `laneChoice` is updated in place when another route in the band is used.
  _reservePaidDispatch(run, stage, laneChoice) {
    const capProblem = this._childCapProblem(run);
    if (capProblem) return capProblem;
    this._syncRestrictive();
    const verified = this._confirmLaneBand(run, stage, laneChoice);
    if (verified) return verified;
    if (isPaidBand(bandOf(stage))) {
      if (!this._paidAllowed()) return `${this._paidDenyReason()}: no paid band is dispatched`;
      // Last line of defence behind _requestBand: the band must still be allowed for the role, and (unless the mode
      // is auto) still approved for this stage. Approvals do not outlive a settings change.
      const band = bandOf(stage);
      const mode = effectiveEscalation(this.config).mode;
      if (!this._allowedBands(stage).includes(band)) {
        return `paid band ${band} is no longer allowed for role "${stage.role}" (role bands changed); nothing was dispatched`;
      }
      if (mode !== "auto" && !(stage.approvedBands ?? []).includes(band)) {
        return `paid band ${band} was not approved for this stage (escalation.mode ${mode}); nothing was dispatched`;
      }
      if (!(run.paidDispatches < this.limits.maxPaidDispatches)) {
        return `paid model dispatch limit reached (${this.limits.maxPaidDispatches} child sessions per run)`;
      }
      const costProblem = band === "priced" ? this._costProblem(run) : null;
      if (costProblem) return costProblem;
      const day = this._reserveDaily(band);
      if (!day.ok) {
        return `daily paid dispatch limit reached (${this.limits.maxPaidDispatchesPerDay} child sessions per UTC day across all runs and workspaces)${day.error ? `: ${day.error}` : ""}`;
      }
      stage.pendingReserved = true;
      run.paidDispatches++;
      stage.paidDispatches = (stage.paidDispatches ?? 0) + 1;
    }
    stage.uncertainDispatch = true;
    this._persist(run);
    return null;
  },

  // Band of a lane from the CURRENT verified snapshot (or its direct-route card), null when it cannot be verified.
  _currentLaneBand(snap, lane) {
    const card = Object.hasOwn(this.directCapabilities, lane) ? this.directCapabilities[lane] : snap?.ok ? snap.lanes?.[lane] : null;
    return laneBand(card);
  },

  // A stage's band is fixed at admission/approval, but the cards move (the snapshot is replaced on every tool call, on
  // approval and on recover). Before any child session is created the chosen lane must still be in the stage's band
  // by today's cards; otherwise another route in the SAME band is used, and when there is none the stage is not
  // dispatched. A dearer band is never accepted here: it can only be entered through _requestBand.
  // Returns null when the (possibly re-selected) lane is in the band, else the reason nothing was dispatched.
  // The re-selection keeps what the original selection demanded: the reviewer independence filter, the larger-context
  // floor and the skipped lanes (`laneChoice.selectOpts`, set where those were applied).
  _confirmLaneBand(run, stage, laneChoice) {
    const band = bandOf(stage);
    const snap = this._checkedSnapshot();
    const current = this._currentLaneBand(snap, laneChoice.lane);
    if (current === band) return null;
    const plan = this._independencePlan(run, stage);
    const base = { ...(laneChoice.selectOpts ?? {}) };
    let alt = this._selectLane(stage, snap, null, band, plan ? { ...base, accept: this._independenceAccept(plan) } : base);
    // Same fallback as the escalation path: only a non-strict plan may settle for a same-family reviewer.
    if (!alt && plan && plan.mode !== "strict") alt = this._selectLane(stage, snap, null, band, base);
    if (alt && this._currentLaneBand(snap, alt.lane) === band) {
      stage.errors.push(`"${this._routeName(laneChoice.lane)}" is no longer in band ${band} by the current capability cards; using "${this._routeName(alt.lane)}" (same band)`);
      stage.lane = alt.lane;
      laneChoice.lane = alt.lane;
      laneChoice.model = alt.model;
      // stage.independence described the old lane: recompute it for the new one.
      if (plan) this._checkIndependence(run, stage, band, laneChoice);
      return null;
    }
    return `"${this._routeName(laneChoice.lane)}" is ${current ?? "not verifiable"} by the current capability cards, not band ${band}, and no other route in band ${band} exists; nothing was dispatched (a dearer band needs consent)`;
  },

  // True when the answer to session.create is a definite refusal (an HTTP error status or an SDK error object):
  // the server said no, so no session exists and nothing needs inspecting. Timeouts, aborts and dropped
  // connections carry no status and stay unknown.
  _definiteCreateRefusal(value) {
    if (!value || typeof value !== "object") return false;
    const status = [value.status, value.statusCode, value.response?.status, value.cause?.status, value.data?.status]
      .find((v) => Number.isInteger(v));
    if (status !== undefined) return status >= 400 && status <= 599;
    return value.error !== undefined && value.error !== null && value.error !== false && !(value.data?.id ?? value.id);
  },

  // session.create with the uncertainty flag handled: it was set by _reservePaidDispatch before the call; it is cleared
  // here when the answer is a definite refusal, and kept for a lost/unknown answer (a session may exist).
  async _createSession(run, stage, input) {
    let created;
    // A definite refusal means no session exists: the paid reservation made for it is released (no cost to settle).
    const refused = () => { stage.uncertainDispatch = false; if (isPaidBand(bandOf(stage))) this._addDailyCost(0, false, takeReservation(stage)); this._persist(run); };
    try {
      created = await this.v2.session.create(input);
    } catch (error) {
      if (this._definiteCreateRefusal(error)) refused();
      throw error;
    }
    if (!(created?.data?.id ?? created?.id)) {
      if (this._definiteCreateRefusal(created)) refused();
      throw new Error("session.create returned no id");
    }
    run.childSessions = (run.childSessions ?? 0) + 1;
    return created;
  },

  // Stage journal wrappers [P8-2]: one journal line per finished attempt (and per revision child).
  async _attemptChild(run, stage, role, agent, laneChoice, isWrite) {
    const started = this.now();
    stage._usage = null;
    const outcome = await this._attemptChildInner(run, stage, role, agent, laneChoice, isWrite);
    this._noteOutcome(run, stage, laneChoice, outcome, false);
    this._recordAttempt(run, stage, outcome);
    this._journalAttempt(run, stage, laneChoice, outcome, started, false);
    return outcome;
  },

  async _revisionChild(run, stage, agent, laneChoice, carry) {
    const started = this.now();
    stage._usage = null;
    const outcome = await this._revisionChildInner(run, stage, agent, laneChoice, carry);
    this._noteOutcome(run, stage, laneChoice, outcome, true);
    this._recordAttempt(run, stage, outcome);
    this._journalAttempt(run, stage, laneChoice, outcome, started, true);
    return outcome;
  },

  // Numbers and lane names only: no task text, paths, findings or outputs. qualityFailures is the band's count
  // before this attempt. Never fails the run; a write problem is logged once.
  _journalAttempt(run, stage, laneChoice, outcome, started, revision) {
    try {
      if (!this.store?.appendJournal) return;
      const usage = stage._usage ?? null;
      if (!usage && (outcome?.kind === "cancelled" || outcome?.kind === "budget")) return; // nothing was dispatched
      const kind = outcome?.kind;
      const result = kind === "pass" || kind === "questions" || kind === "dialog_assumed" ? "pass"
        : kind === "gate" ? (outcome.result?.status === "blocked" ? "blocked" : "changes")
        : kind === "failed" ? "changes"
        : kind === "error" || kind === "timeout" || kind === "technical" ? "technical"
        : String(kind ?? "technical");
      const band = bandOf(stage);
      const a = run.analysis ?? {};
      const num = (v) => (Number.isFinite(v) ? v : null);
      const costUnknown = !usage || usage.costUnknown === true;
      const entry = {
        runId: run.runId,
        stageId: stage.id,
        role: stage.role,
        band,
        lane: String(laneChoice?.lane ?? stage.lane ?? ""),
        attempt: num(stage.attempt) ?? 0,
        revision,
        outcome: result,
        qualityFailures: (stage.qualityFailures?.[band] ?? 0),
        costUsd: costUnknown ? null : usage.costUsd,
        costUnknown,
        tokens: usage?.tokens ? { ...usage.tokens, reasoning: usage.tokens.reasoning ?? null } : { input: null, output: null, reasoning: null, cacheRead: null, cacheWrite: null },
        cache: { share: usage?.cache?.share ?? null, savedUsd: usage?.cache?.savedUsd ?? null },
        durationMs: Math.max(0, this.now() - started),
        assessment: { complexity: num(a.complexity), scope: num(a.scope), risk: num(a.risk), strategy: typeof run.strategy === "string" ? run.strategy : null },
        difficulty: stage.difficulty === "light" || stage.difficulty === "heavy" ? stage.difficulty : "normal",
        variant: typeof stage.variant === "string" ? stage.variant : null,
      };
      this.store.appendJournal(entry, this.now(), (e) => {
        if (!this._journalWarned) { this._journalWarned = true; this.log(`stage journal write failed (further failures not logged): ${String(e?.message ?? e).slice(0, 200)}`); }
      });
    } catch (e) {
      if (!this._journalWarned) { this._journalWarned = true; this.log(`stage journal failed: ${String(e?.message ?? e).slice(0, 200)}`); }
    }
  },

  // Reasoning effort: the variant of the route that produced this lane for the stage's role (route.variant; a heavy
  // stage prefers the heavy tier's). A gateway lane's variant is used only when the host catalog lists it for the
  // lane's model; a direct model's variant was validated when the route was registered. No route variant -> default.
  _variantFor(stage, lane) {
    const entry = this.routes?.[stage?.role];
    if (!entry) return undefined;
    const heavy = tierDifficulty(stage) === "heavy";
    const pool = [...(heavy ? Object.values(entry.tiers ?? {}).map((t) => t?.heavy) : []), ...entry.free, ...entry.included, ...entry.priced,
      ...(heavy ? [] : Object.values(entry.tiers ?? {}).map((t) => t?.heavy))];
    const variant = pool.find((r) => r?.lane === lane)?.variant;
    if (typeof variant !== "string" || !variant) return undefined;
    return Object.hasOwn(this.directCapabilities, lane) || (this.modelVariants[lane] ?? []).includes(variant) ? variant : undefined;
  },

  // Session-creation variant; the choice is recorded on the stage for the journal.
  _applyVariant(stage, lane) {
    const variant = this._variantFor(stage, lane);
    stage.variant = variant ?? null;
    return variant;
  },

  // P4-1: only stages that require `vision` get the run's images. Images lost with a restart are reported, not skipped.
  _imageParts(run, stage) {
    const needs = Array.isArray(stage.required_capabilities) && stage.required_capabilities.includes("vision");
    if (!needs || !(run.imageCount > 0)) return { parts: [] };
    if (!run._images?.length) return { parts: [], error: "images not available after restart" };
    return { parts: run._images.map((p) => ({ ...p })) };
  },

  async _attemptChildInner(run, stage, role, agent, laneChoice, isWrite) {
    let handoff;
    try {
      if (run.briefFile) {
        if (stage.dialog?.childID && !run._dry) taskBriefLine(run);
        else handoff = this._handoff(run, stage, role, isWrite);
      }
    } catch (error) {
      const detail = error?.code ?? error.message;
      return { kind: "blocked", code: ERR.INVALID_REQUEST, message: `Cannot read required @spec: ${detail}` };
    }
    if (stage.dialog?.childID && !run._dry) {
      // The stage asked and was answered: the answers go into the SAME child session as the next user message.
      const continued = await this._continueDialog(run, stage, role, agent, laneChoice, isWrite);
      if (continued) return continued;
    }
    stage.childID = null;
    let childID = null;
    try {
      const permission = await this._childRules(agent, role, run.mode, stage.writePaths);
      if (run._cancelRequested) return { kind: "cancelled" };
      if (!permission) return { kind: "error", code: ERR.OUT_OF_SCOPE, message: "native agent permissions unavailable" };
      const imageParts = this._imageParts(run, stage);
      if (imageParts.error) return { kind: "error", code: ERR.OUT_OF_SCOPE, message: imageParts.error };
      const limitReason = this._reservePaidDispatch(run, stage, laneChoice);
      if (limitReason) return { kind: "budget", message: limitReason };
      const created = await this._createSession(run, stage, {
        directory: this.directory,
        parentID: run.parentSessionID,
        title: `fl ${run.runId} ${stage.id}`,
        agent,
        model: { id: laneChoice.model, providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, variant: this._applyVariant(stage, laneChoice.lane) },
        permission,
        metadata: { fl_run: run.runId, fl_stage: stage.id, fl_role: role },
      });
      childID = created?.data?.id ?? created?.id;
      stage.childID = childID;
      stage.messagesSeen = 0;
      stage._reasked = false;                       // one re-ask per child session, never per stage
      stage.routeFamilies = this._routeFamilies(laneChoice.lane);
      stage.routeDirect = Object.hasOwn(this.directCapabilities, laneChoice.lane);
      const paidSession = isPaidBand(bandOf(stage));
      stage.uncertainDispatch = false;
      this._persist(run);
      if (run._cancelRequested) {
        await this._abortChild(childID);
        if (paidSession) this._addDailyCost(0, false, takeReservation(stage)); // nothing was prompted: settle the reservation
        return { kind: "cancelled", code: ERR.OUT_OF_SCOPE, message: "cancelled before prompting child" };
      }

      // Passing prompt.tools would replace the session's rules in OpenCode 1.19.5.
      handoff ??= this._handoff(run, stage, role, isWrite);
      const outcome = await this._promptChild(run, {
        sessionID: childID,
        directory: this.directory,
        agent,
        model: { providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, modelID: laneChoice.model },
        variant: this._variantFor(stage, laneChoice.lane),
        parts: [{ type: "text", text: handoff }, ...imageParts.parts],
      }, role, { stage, isWrite });
      let settled = await this._processTurn(run, stage, role, isWrite, childID, outcome, paidSession);
      if (settled.kind === "invalid" && !settled.structured && !stage._reasked) {
        // The turn ended without a usable StageResult and the host did not reject the shape itself: the child still holds
        // everything it needs (its own reads, its own diff), so one short re-ask in the SAME session is asked before a
        // route's quality budget is spent on a new session. Bounded by _reaskStageResult: once per child session.
        stage._reasked = true;
        const again = await this._reaskStageResult(run, stage, role, agent, laneChoice, isWrite, childID, paidSession, settled);
        if (again) settled = again;
      }
      return settled;
    } catch (e) {
      const msg = String(e?.message ?? e).slice(0, 300);
      if (run._cancelRequested) return { kind: "cancelled", code: ERR.OUT_OF_SCOPE, message: "cancelled" };
      return { kind: "error", code: ERR.CHILD_ERROR, message: msg };
    }
  },

  // One short re-ask in the SAME child session when its turn ended without a usable StageResult. Measured 2026-12-12:
  // a read-only stage took two free lanes whose models answered in prose (and one that spent its steps reading), so both
  // routes of the band failed "quality" and the run fell back to an included model - although the child had all it
  // needed in its own context. Bounded: once per child session (stage._reasked), never after a provider-side
  // structured-output rejection, inside the run deadline like any other prompt, and it never uses up a stage attempt
  // (the re-asked turn shares the attempt's single quality verdict).
  async _reaskStageResult(run, stage, role, agent, laneChoice, isWrite, childID, paidSession, invalid) {
    const why = String(invalid?.message ?? "").replace(/\s+/g, " ").slice(0, 160);
    try {
      if (run._cancelRequested) return null;
      if (await this._dialogChildGone(childID)) {
        run.diagnostics.push(`stage ${stage.id}: the child session is gone; the invalid turn retries in a new session`.slice(0, 400));
        return null;
      }
      // A paid continuation is a model dispatch like any other: reserved, counted and priced; no session is created.
      const limitReason = this._reservePaidDispatch(run, stage, laneChoice);
      if (limitReason) return { kind: "budget", message: limitReason };
      stage.childID = childID;
      stage.uncertainDispatch = false;
      this._persist(run);
      const outcome = await this._promptChild(run, {
        sessionID: childID,
        directory: this.directory,
        agent,
        model: { providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, modelID: laneChoice.model },
        variant: this._variantFor(stage, laneChoice.lane),
        parts: [{ type: "text", text: fillPrompt("stage-rules.result-nudge", { reason: why, stageId: stage.id }) }],
      }, role, { stage, isWrite });
      const settled = await this._processTurn(run, stage, role, isWrite, childID, outcome, paidSession, stage.messagesSeen ?? 0);
      const line = settled.kind === "invalid"
        ? `stage ${stage.id}: the re-ask did not produce a StageResult either (${String(settled.message ?? "").replace(/\s+/g, " ").slice(0, 120)})`
        : `stage ${stage.id}: one re-ask in the same session delivered the StageResult (first turn: ${why})`;
      run.diagnostics.push(line.slice(0, 400));
      return settled;
    } catch (e) {
      const msg = String(e?.message ?? e).slice(0, 300);
      if (run._cancelRequested) return null;
      run.diagnostics.push(`stage ${stage.id}: the StageResult re-ask failed: ${msg}`.slice(0, 400));
      return null;
    }
  },

  // True only when the host definitely says the child session no longer exists (404 / not found). A host without
  // session.get, or any other failure, counts as "still there": a failed prompt then ends in the normal retry path.
  async _dialogChildGone(childID) {
    const get = this.v2?.session?.get;
    if (typeof get !== "function") return false;
    try {
      const response = await get.call(this.v2.session, { sessionID: childID, directory: this.directory });
      if (response && typeof response === "object" && "error" in response && response.error) {
        const status = [response.status, response.response?.status, response.error?.status, response.error?.statusCode].find((v) => Number.isInteger(v));
        return status === 404 || /not.?found/i.test(String(response.error?.name ?? response.error?.message ?? ""));
      }
      const data = response?.data ?? response;
      return data === null || data === undefined || data === false;
    } catch (error) {
      const status = [error?.status, error?.statusCode, error?.response?.status].find((v) => Number.isInteger(v));
      return status === 404 || /not.?found/i.test(String(error?.name ?? "") + " " + String(error?.message ?? ""));
    }
  },

  // Continues a dialog stage in its existing child session. Returns the stage outcome, or null when the child session is
  // gone (the stage then re-runs in a new session with the answers in its handoff - the old path).
  async _continueDialog(run, stage, role, agent, laneChoice, isWrite) {
    const childID = stage.dialog.childID;
    if (await this._dialogChildGone(childID)) {
      run.diagnostics.push(`stage ${stage.id}: the dialog child session is gone; the stage re-runs in a new session with the answers in its handoff`);
      stage.dialog = null;
      return null;
    }
    // Cleared now: any failure from here on retries in a fresh session with the full handoff (answers included).
    stage.dialog = null;
    try {
      if (run._cancelRequested) return { kind: "cancelled" };
      // A paid continuation is a model dispatch like any other: reserved, counted and priced; no session is created.
      const limitReason = this._reservePaidDispatch(run, stage, laneChoice);
      if (limitReason) return { kind: "budget", message: limitReason };
      stage.childID = childID;
      const paidSession = isPaidBand(bandOf(stage));
      stage.uncertainDispatch = false;
      this._persist(run);
      const text = this._dialogMessage(run, stage, role);
      stage.dialogAssumed = false;
      const outcome = await this._promptChild(run, {
        sessionID: childID,
        directory: this.directory,
        agent,
        model: { providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, modelID: laneChoice.model },
        variant: this._variantFor(stage, laneChoice.lane),
        parts: [{ type: "text", text }],
      }, role, { stage, isWrite });
      return await this._processTurn(run, stage, role, isWrite, childID, outcome, paidSession, stage.messagesSeen ?? 0);
    } catch (e) {
      const msg = String(e?.message ?? e).slice(0, 300);
      if (run._cancelRequested) return { kind: "cancelled", code: ERR.OUT_OF_SCOPE, message: "cancelled" };
      return { kind: "error", code: ERR.CHILD_ERROR, message: msg };
    }
  },

  // The settled child turn -> the stage outcome (usage, errors, StageResult validation, questions, gate). `skip`: assistant
  // messages of earlier rounds of the same child session that are already counted.
  async _processTurn(run, stage, role, isWrite, childID, outcome, paidSession, skip = 0) {
    await this._recordChildUsage(run, stage, childID, outcome, paidSession, skip);
    if (run._cancelRequested) return { kind: "cancelled" };
    if (outcome.kind !== "response") return outcome;
    const res = outcome.response;
    const info = res?.data?.info ?? res?.info;
    const parts = res?.data?.parts ?? res?.parts ?? [];
    if (outcome.kind === "response" && info?.error) {
      const name = String(info.error?.name ?? "Error");
      const detail = childErrorDetail(info.error);
      // A structured-output failure means the model did not deliver a usable StageResult: quality, not transport.
      // `structured`: the host rejected the turn's shape itself, so another turn on the same session is not asked for.
      if (name === "StructuredOutputError") {
        return { kind: "invalid", code: ERR.INVALID_STAGE_OUTPUT, message: detail, structured: true, diff: isWrite ? await this._childDiff(childID, info?.parentID) : [] };
      }
      switch (classifyChildError(info.error)) {
        case "aborted":
          return { kind: "timeout", code: ERR.STAGE_TIMEOUT, message: "stage aborted (timeout or cancel)" };
        case "auth":
          return { kind: "auth", code: ERR.CHILD_ERROR, message: detail };
        case "unavailable":
          return { kind: "unavailable", code: ERR.CHILD_ERROR, message: detail, retryAfterMs: retryAfterMs(info.error, this.now()) };
        case "context_overflow":
          return { kind: "context_overflow", code: ERR.CHILD_ERROR, message: detail };
        default:
          // technical (and output_limit): transport/provider fault, one alternate in the same band.
          return { kind: "error", code: ERR.CHILD_ERROR, message: detail };
      }
    }
    const text = parts.filter((p) => p?.type === "text" && !p.synthetic && !p.ignored && typeof p.text === "string").map((p) => p.text).join("\n");
    const json = extractFinalJson(text);
    const bad = json.ok ? validateStageResult(json.value, stage.id, role) : null;
    if (!json.ok || !bad.ok) {
      // Invalid output is a quality failure; a writer's partial changes are carried to the next attempt.
      return { kind: "invalid", code: ERR.INVALID_STAGE_OUTPUT, message: json.ok ? bad.errors.slice(0, 3).join("; ") : json.reason,
        diff: isWrite ? await this._childDiff(childID, info?.parentID) : [] };
    }
    // A stage that asks (any role: questions, or status needs_input): the run waits for the answers and the stage
    // continues in the SAME child session (or proceeds on assumptions when questions.mode is recommended).
    const asked = Array.isArray(json.value.questions) ? json.value.questions : [];
    const needsInput = json.value.status === "needs_input";
    if (needsInput && run._dry) return { kind: "invalid", code: ERR.INVALID_STAGE_OUTPUT, message: "needs_input in a dry run: nothing can be asked" };
    if (!run._dry && !stage.side && (asked.length || needsInput)) {
      stage.result = json.value;
      this._recordEnvironmentIssues(run, stage, json.value);
      const verdict = this._stageQuestions(run, stage, role, asked, needsInput);
      if (verdict === "wait") {
        stage.dialog = { childID };
        return { kind: "questions" };
      }
      if (verdict === "exhausted") return { kind: "dialog_blocked", message: `the stage asked for more input after the question rounds were used up (${stage.dialogRounds ?? 0} round(s) for this stage); nothing was assumed - start a new run with a clearer brief or raise limits.maxSkillQuestionRounds` };
      if (needsInput) {
        stage.dialog = { childID };
        stage.dialogAssumed = true;
        return { kind: "dialog_assumed" };
      }
    }
    // Diff evidence for write stages (spec 11 step 5): read the actual diff.
    const diff = isWrite ? await this._childDiff(childID, info?.parentID) : [];
    const nativeParts = role === "tester" || role === "qa-explorer" || stage.requiredReview ? await this._childToolParts(childID) : [];
    if (run._cancelRequested) return { kind: "cancelled" };
    if (stage.result !== json.value) {
      stage.result = json.value;
      this._recordEnvironmentIssues(run, stage, json.value);
    }
    let gate = this._gateStage(run, stage, role, json.value, diff, isWrite, nativeParts);
    // Q4: the tester's own report is not trusted for "the new tests fail without the change"; the plugin runs them on the base.
    if (gate.ok && role === "tester" && run.mode === "write") {
      const problems = await this._baseFailToPassProblems(run);
      stage.baseFindings = problems;
      if (problems.length) gate = { ...gate, ok: false, problems };
    }
    if (gate.ok) return { kind: "pass" };
    return { kind: "gate", problems: gate.problems, revisable: gate.revisable, result: json.value, diff };
  },

  // One revision child on the CURRENT working tree. `carry` holds what the child must know (findings, changed files,
  // the actual diff). With carry.escalate the child is a higher-band model that may rewrite the changed files.
  // Returns { kind: pass | failed | cancelled | budget | unavailable | technical }: only "failed" (no usable or
  // gate-passing result) is a quality failure.
  async _revisionChildInner(run, stage, agent, laneChoice, carry) {
    const revisionPaths = [...new Set([...(stage.verifiedChangedPaths ?? []), ...(carry?.files ?? [])])];
    if (!revisionPaths.length) return { kind: "failed" };
    let childID = null;
    try {
      const permission = await this._childRules(agent, stage.role, run.mode, revisionPaths);
      if (run._cancelRequested) return { kind: "cancelled" };
      if (!permission) return { kind: "technical", message: "native agent permissions unavailable" };
      const limitReason = this._reservePaidDispatch(run, stage, laneChoice);
      if (limitReason) return { kind: "budget", message: limitReason };
      const created = await this._createSession(run, stage, {
        directory: this.directory,
        parentID: run.parentSessionID,
        title: `fl ${run.runId} ${stage.id} (revision)`,
        agent,
        model: { id: laneChoice.model, providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, variant: this._applyVariant(stage, laneChoice.lane) },
        permission,
        metadata: { fl_run: run.runId, fl_stage: stage.id, fl_revision: true },
      });
      childID = created?.data?.id ?? created?.id;
      stage.childID = childID;
      stage.routeFamilies = this._routeFamilies(laneChoice.lane);
      stage.routeDirect = Object.hasOwn(this.directCapabilities, laneChoice.lane);
      stage.messagesSeen = 0;
      stage._reasked = false;
      const paidSession = isPaidBand(bandOf(stage));
      stage.uncertainDispatch = false;
      this._persist(run);
      if (run._cancelRequested) {
        await this._abortChild(childID);
        if (paidSession) this._addDailyCost(0, false, takeReservation(stage)); // nothing was prompted: settle the reservation
        return { kind: "cancelled", code: ERR.OUT_OF_SCOPE, message: "cancelled before prompting child" };
      }
      const findings = [...(carry?.findings ?? []), ...(carry?.problems ?? []).map((problem) => `- [gate] ${problem}`)].join("\n").slice(0, HANDOFF_MAX_CHARS);
      const escalated = carry?.escalate === true;
      const handoff = [
        fillPrompt("revision.header", { escalation: escalated ? fillPrompt("revision.header-escalated", { band: bandOf(stage) }) : "", runId: run.runId, stageId: stage.id }),
        this._languageLine(),
        this._skillsFor(stage.role).length ? fillPrompt("revision.skills", { skills: this._skillsFor(stage.role).join(", "), contract: stageContractRule(true) }) : "",
        this._answersBlock(run, "implementer"),
        escalated
          ? promptText("revision.escalated")
          : promptText("revision.fix-only"),
        `changed files: ${JSON.stringify(revisionPaths)}`,
        escalated && carry?.patch ? `diff so far (truncated):\n${carry.patch}` : "",
        findings || promptText("revision.no-findings"),
        this._testLogBlock(run, false),
        stageRules(stage.role),
        fillPrompt("revision.result", { stageId: stage.id }),
      ].filter(Boolean).join("\n\n");
      const outcome = await this._promptChild(run, {
        sessionID: childID,
        directory: this.directory,
        agent,
        model: { providerID: this.laneProviders[laneChoice.lane] ?? this.providerId, modelID: laneChoice.model },
        variant: this._variantFor(stage, laneChoice.lane),
        parts: [{ type: "text", text: handoff }],
      }, stage.role, { stage, isWrite: true });
      await this._recordChildUsage(run, stage, childID, outcome, paidSession);
      if (run._cancelRequested) return { kind: "cancelled" };
      if (outcome.kind !== "response") return outcome.kind === "cancelled" || outcome.providerRetry ? outcome : { ...outcome, kind: "technical" };
      const res = outcome.response;
      const info = res?.data?.info ?? res?.info;
      const parts = res?.data?.parts ?? res?.parts ?? [];
      if (info?.error) {
        const name = String(info.error?.name ?? "Error");
        if (name === "StructuredOutputError") return { kind: "failed" };
        const cls = classifyChildError(info.error);
        const message = childErrorDetail(info.error);
        if (cls === "unavailable") return { kind: "unavailable", message, retryAfterMs: retryAfterMs(info.error, this.now()) };
        if (cls === "auth" || cls === "context_overflow") return { kind: "unavailable", message, retryAfterMs: null };
        return { kind: "technical", message };
      }
      const text = parts.filter((p) => p?.type === "text" && !p.synthetic && !p.ignored && typeof p.text === "string").map((p) => p.text).join("\n");
      const json = extractFinalJson(text);
      if (!json.ok) return { kind: "failed" };
      const v = validateStageResult(json.value, stage.id, stage.role);
      if (!v.ok) return { kind: "failed" };
      const diff = await this._childDiff(childID, info?.parentID);
      if (run._cancelRequested) return { kind: "cancelled" };
      stage.result = json.value;
      this._recordEnvironmentIssues(run, stage, json.value);
      if (!this._gateStage(run, stage, stage.role, json.value, diff, true).ok) return { kind: "failed" };
      // A higher-band rewrite may touch files the previous child changed without a verified diff: the review
      // must read them too (they come from a native session diff, not from a model claim).
      if (escalated) stage.verifiedChangedPaths = [...new Set([...(stage.verifiedChangedPaths ?? []), ...(carry?.files ?? [])])];
      return { kind: "pass", result: json.value };
    } catch {
      return { kind: "technical", message: "revision session could not be created or completed" };
    }
  },
};
