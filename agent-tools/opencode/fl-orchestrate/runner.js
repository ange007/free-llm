// fl-orchestrate / runner.js
// Managed run execution (spec 7.3, 8, 9, 11, 12).
//
// Responsibilities and limits, kept minimal on purpose:
//   - one Assessment per root brief (the AssessmentClient does the HTTP)
//   - in-memory run record keyed by workspaceIdentity + parentSessionID + rootMessageID
//   - topological stage execution, <= parallelReadStages concurrent read-only children,
//     exactly one managed writer per workspace
//   - technical fallback (also a stage timeout, after the timed-out child was aborted): at most one confirmed alternate free lane per read-only stage
//   - quality escalation: at most maxQualityRevisions targeted revisions
//   - paid stages are selected only from a verified capability snapshot and a
//     bounded per-run paid child-session budget
//   - cancellation: abort every active child, terminal state, replay blocked
//   - 30-minute sweep of finished records; dispose with a bounded deadline
//
// The runner never calls permission.reply, never runs shell itself, and treats
// assessment/child output strictly as data.

import { resumeLockMethods } from "./resume-locks.js";
import { randomUUID } from "node:crypto";
import { loadTaskBriefFile } from "./brief-file.js";
import { RunStore, TERMINAL } from "./run-store.js";
import { normalizeRoutes } from "./routes.js";
import { PaidCounters } from "./paid-policy.js";
import { affectedPaths } from "./assessment.js";
import { collectProjectFacts, collectRoleFacts } from "./project-facts.js";
import { canonicalDirectory, baseFields, workspaceFingerprint } from "./workspace-state.js";

import {
  ERR,
  MAX_TASK_CHARS,
  BARE_TASK_MAX_CHARS,
  taskFitsBrief,
  parseEnvelope,
  parsePlainMessage,
  ENVELOPE_MARKER,
  validateAssessmentDocument,
  workspaceIdentity,
  mergeLimits,
  executionLimits,
  isTestCommand,
  laneBand,
  effectiveEscalation,
  assessmentQuestions,
  classificationConflict,
  taskInfoOf,
} from "./contracts.js";

import { ROLE_AGENTS } from "./roles.js";
import { roleStageMethods } from "./role-stages.js";
import { handoffMethods, stageContractRule } from "./handoffs.js";
import { questionMethods, roundMarker } from "./questions.js";
import { guardMethods } from "./guards.js";
import { researchMethods } from "./research.js";
import { commandCovers, verificationMethods } from "./verification.js";
import { consentMethods } from "./consent.js";
import { admissionMethods } from "./admission.js";
import { bandMethods } from "./bands.js";
import { planExecMethods } from "./plan-exec.js";
import { childRunMethods } from "./child-run.js";
import { lifecycleMethods } from "./lifecycle.js";
import { gateMethods } from "./stage-gates.js";
import { ProblemRecorder, problemMethods } from "./problems.js";
// Kept importable from runner.js (tests and callers use these names).
export { DIALOG_SKILL_RULE, planDetailInstruction, stageContractRule } from "./handoffs.js";
export { readQuestionToolPart, roundMarker } from "./questions.js";
export { commandCovers } from "./verification.js";
export { CAP_FLOOR, capFloorFor } from "./admission.js";
export { FREE_SHORT_RETRY_AFTER_MS } from "./bands.js";
export { rulesetFor } from "./child-run.js";
export { ROLE_AGENTS };

// Effective band of a stage; records written before bands existed only carry priceClass.

const RECORD_TTL_MS = 30 * 60 * 1000;
const COORDINATOR_FIX = "Set the fl-coordinator agent's model to a free lane (default: <providerId>/plan-free) in the OpenCode agent settings.";
const BRIEF_LIMIT = `The brief must fit within ${MAX_TASK_CHARS} characters and a 16 KiB assessment request. Nothing was dispatched. Keep the goal, constraints and acceptance checks in a shorter brief; put supporting details in workspace files and include their exact paths. Check the shorter brief with /fl-run --dry. Task Assessment does not read referenced files or verify that child stages can access them.`;

// A bare plain-message confirmation ("yes", "go ahead", a question to the assistant, in any language) carries no task
// unless the coordinator passes one: whether a short message is a task or a continuation is a context judgment, so the
// plugin only refuses the state from which no honest action exists. It never guesses a word list.
export function applyTaskArg(parsed, toolArgs, waiting = false) {
  if (!parsed || !parsed.plain || parsed.op !== "run") return null;
  const task = typeof toolArgs?.task === "string" ? toolArgs.task.trim() : "";
  if (!task) return null;
  // While a run waits for answers the message is the answer (question-round design): a task argument never rewrites it.
  if (waiting) return null;
  const candidate = parsePlainMessage(task);
  if (candidate?.task === parsed.task) return null;
  if (!candidate || candidate.task !== task) {
    return { code: ERR.INVALID_REQUEST, message: "Pass only the contextual brief, without mode flags. No run was started." };
  }
  if (!taskFitsBrief(task)) {
    return { code: ERR.PAYLOAD_TOO_LARGE, message: BRIEF_LIMIT };
  }
  if (parsed.task.length >= BARE_TASK_MAX_CHARS) {
    return { code: ERR.INVALID_REQUEST, message: "the user's message already carries the task, so the run uses the user's own words: a task argument is refused for a message that is not a bare confirmation. No run was started." };
  }
  // Only a different contextual brief can turn a short message into a task.
  parsed.taskConfirmed = true;
  parsed.rawTask = parsed.task;
  parsed.task = task;
  parsed.taskFromContext = true;
  return null;
}

function briefRefusal(manager, ctx, envelope) {
  if (!taskFitsBrief(envelope.task)) {
    return manager._refusal(ERR.PAYLOAD_TOO_LARGE, BRIEF_LIMIT, {}, { record: false });
  }
  // While a run waits for answers, any plain message is the answer (question-round design), bare ones included.
  const waiting = manager._awaitingAnswerRun?.(ctx.sessionID);
  if (envelope.plain && !envelope.taskConfirmed && !waiting && envelope.task.length < BARE_TASK_MAX_CHARS) {
    const active = [...manager.runs.values()].find((run) => run.parentSessionID === ctx.sessionID && !TERMINAL.has(run.state));
    const message = active
      ? `This message has no task to run (a bare confirmation or follow-up) and the run ${active.runId} (state ${active.state}) is still active: nothing was started or resumed. Wait for it, send /fl-resume ${active.runId}, or send the action and its constraints in one message.`
      : "This message has no task to run (a bare confirmation or follow-up): nothing was started. For a new short task, use /fl-run. If it confirms a task already discussed, pass that task; otherwise answer from the conversation context, or give the exact /fl-resume <id> command from its report.";
    return manager._refusal(ERR.INVALID_REQUEST, message, {}, { record: false });
  }
  return null;
}

// P1-8: tester log tails travel in their own bounded block; exit-code headers are never dropped.
// P4-1: images attached to the /fl-run message. At most 8, total encoded size (data URLs) <= 10 MB.
const MAX_IMAGES = 8;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

// Image file parts of the user message -> { images: [{type:"file", mime, url, filename}], notes: [string] }.
export function collectImages(parts) {
  const images = [];
  const notes = [];
  let total = 0;
  for (const p of Array.isArray(parts) ? parts : []) {
    if (!p || p.type !== "file" || typeof p.mime !== "string" || !p.mime.toLowerCase().startsWith("image/") || typeof p.url !== "string" || !p.url) continue;
    if (images.length >= MAX_IMAGES) { notes.push(`image skipped: more than ${MAX_IMAGES} images attached`); continue; }
    if (total + p.url.length > MAX_IMAGE_BYTES) { notes.push(`image skipped: total image size would exceed ${MAX_IMAGE_BYTES / 1048576} MB`); continue; }
    total += p.url.length;
    images.push({ type: "file", mime: p.mime, url: p.url, ...(typeof p.filename === "string" ? { filename: p.filename.slice(0, 200) } : {}) });
  }
  return { images, notes };
}

export class RunManager {
  /**
   * @param {object} deps
   *   client: legacy SDK client (input.client) - message lookup
   *   v2client: v2 SDK client bound to the same server (session ops with permission)
   *   directory, worktree: workspace identity
   *   config: validated plugin config
   *   assessment: AssessmentClient | null
   *   capabilitySnapshot: parsed snapshot object | null
   *   now, log: injectable for tests
   */
  constructor(deps) {
    this.client = deps.client;
    this.v2 = deps.v2client;
    this.directory = deps.directory;
    this.worktree = deps.worktree;
    this.workspace = canonicalDirectory(deps.worktree || deps.directory || process.cwd());
    this.store = deps.store === false ? null : deps.store ?? new RunStore({ workspace: this.workspace, directory: deps.directory });
    this.config = deps.config;
    // The problems journal (problems.js): off with config problems.enabled=false or without a run store. The central send needs
    // deps.problemsCentral (the plugin passes config.problems.central) and an assessment client that has a URL.
    this.problems = deps.problems !== undefined ? deps.problems
      : this.store && deps.config?.problems?.enabled !== false
        ? new ProblemRecorder({ dir: this.store.root, assessment: deps.assessment ?? null, central: deps.problemsCentral === true, fetchImpl: deps.problemsFetch, now: deps.now, log: deps.log })
        : null;
    // Optional user conversation language (plugin config or the shared GUI
    // settings profile). Empty means "mirror the task text's language".
    this.language = typeof deps.config?.language === "string" ? deps.config.language.trim() : "";
    this.limits = mergeLimits(deps.config);
    this.assessment = deps.assessment ?? null;
    this.snapshot = deps.capabilitySnapshot ?? null;
    this.now = deps.now ?? (() => Date.now());
    this.log = deps.log ?? (() => {});
    this.providerId = deps.config?.generation?.providerId ?? "free-llm";
    this.lanes = { ...(deps.config?.generation?.lanes ?? {}) };
    this.laneProviders = { ...(deps.config?.generation?.laneProviders ?? {}) };
    // Optional async () => ({ snapshot, lanes }): re-reads the capability cards when a paid escalation is approved.
    this.notify = typeof deps.notify === "function" ? deps.notify : null;
    this.refreshSnapshot = typeof deps.refreshSnapshot === "function" ? deps.refreshSnapshot : null;
    // Optional () => latest validated config (the saved settings) or null. Only its RESTRICTIVE subset is applied to this
    // manager, before every paid dispatch/consent (see applyRestrictive).
    this.liveSettings = typeof deps.liveSettings === "function" ? deps.liveSettings : null;
    this.directCapabilities = deps.directCapabilities ?? {}; this.mcpConfig = deps.mcpConfig; // mcpConfig: the `mcp` object of the OpenCode config; absent = read from its files (browser-mcp.js)
    // lane -> variant IDs the host catalog lists for that lane's model [P8-7].
    this.modelVariants = deps.modelVariants ?? {};
    // lane -> { input, cacheRead } USD per 1M tokens from the host catalog; absent = unknown (no savings estimate).
    this.lanePrices = deps.lanePrices ?? {};
    this.roleAlternates = deps.config?.generation?.roleAlternates ?? {};
    this.capMaxAgeSec = deps.config?.generation?.capabilityMaxAgeSec ?? 86400;
    this.testCommands = [...new Set((deps.config?.testCommands ?? []).filter(isTestCommand))];
    // Exact allowlist of lint/quick-check commands (same safety rules as testCommands): the tester may run them without a prompt and a
    // run's checks must pass them before the reviewer is dispatched.
    this.lintCommands = [...new Set((deps.config?.lintCommands ?? []).filter(isTestCommand))];
    this.stageSkills = deps.config?.generation?.stageSkills ?? {};

    /** @type {Map<string, object>} runKey -> run record */
    this.runs = new Map();
    /** @type {Map<string, string>} workspace -> runId holding the write slot */
    this.writers = new Map();
    this._mutationTokens = new Map();
    // Per-manager UTC-day paid counter, used only when there is no run store (the store counter is shared).
    this.counters = new PaidCounters(() => this.store, () => this.now());
    this._executing = new Set();
    this.activeRuns = 0;
    this._sweeper = null;
    this._autoResumeTimer = null;
    this._autoResuming = false;
    // Chats this process has served (a /fl-run or /fl-resume came from them): an auto-resume trusts those without asking the host.
    this._seenChats = new Set();
    this._disposed = false;
    this._sweep();
    if (typeof this._sweeper.unref === "function") this._sweeper.unref?.();
  }

  _sweep() {
    const tick = () => this._sweepOnce();
    this._sweeper = setInterval(tick, 1000);
    if (typeof this._sweeper.unref === "function") this._sweeper.unref();
  }

  _sweepOnce() {
    const t = this.now();
    for (const [key, run] of this.runs) {
      if (!TERMINAL.has(run.state) && !run._restored && this.store?.cancelRequested(key, run.runId)) {
        void this._cancel(run, "cancel requested by another chat/process").then(() => this._persist(run)).catch(() => {});
      }
      if (TERMINAL.has(run.state) && t - run.updatedAt > RECORD_TTL_MS) this.runs.delete(key);
    }
    this._sweepAutoResume();
  }

  // -------------------------------------------------------------------------
  // Tool entry points
  // -------------------------------------------------------------------------

  async start(ctx, toolArgs) {
    if (!this.store) return this._start(ctx, toolArgs);
    const scope = await this._checkScope(ctx, toolArgs, "run");
    if (!scope.ok) return this._refusal(scope.code, scope.message, {});
    this._seenChats.add(ctx.sessionID);
    if (scope.parsed?.plain) {
      // A plain message typed while the run waits for answers IS the answer (free text, applied to every open question);
      // a task argument never rewrites an answer, so it is not applied on this path.
      this._loadStored();
      const waiting = this._awaitingAnswerRun(ctx.sessionID);
      if (waiting) return this._answerEntry(ctx, waiting, scope.parsed.task);
      const taskErr = applyTaskArg(scope.parsed, toolArgs);
      if (taskErr) return this._refusal(taskErr.code, taskErr.message, {}, { record: false });
      const refusal = briefRefusal(this, ctx, scope.parsed);
      if (refusal) return refusal;
    }
    const key = `${this.workspace}|${ctx.sessionID}`;
    const claim = this.store.acquire("run", key, scope.rootMessageID);
    if (!claim) return this._refusal(ERR.RUN_CONFLICT, scope.parsed?.plain ? this._plainActiveMessage(ctx.sessionID) : "This chat has an active or interrupted run. Open the run monitor to inspect or recover it.", {}, { record: !scope.parsed?.plain });
    this._executing.add(ctx.sessionID);
    try {
      this._loadStored();
      return await this._start(ctx, toolArgs);
    } finally {
      this._executing.delete(ctx.sessionID);
      this.store.release(claim);
    }
  }

  async _start(ctx, toolArgs) {
    if (!this._enabled()) return this._refusal(ERR.DISABLED, "fl_orchestrate is disabled in the plugin config (enabled: false).", {});
    const scope = await this._checkScope(ctx, toolArgs, "run");
    if (!scope.ok) return this._refusal(scope.code, scope.message, {});
    const envelope = scope.parsed;
    if (envelope.templateUnfilled) {
      return this._refusal(ERR.TEMPLATE_UNFILLED, "the /fl-run command template was not substituted: the envelope still carries an unfilled {{...}} placeholder, so no task exists to run. Send the task as the /fl-run command argument and run /fl-run again.", {});
    }
    const taskErr = applyTaskArg(envelope, toolArgs, envelope.plain ? this._awaitingAnswerRun(ctx.sessionID) : null);
    if (taskErr) return this._refusal(taskErr.code, taskErr.message, {}, { record: false });

    const refusal = briefRefusal(this, ctx, envelope);
    if (refusal) return refusal;

    // The coordinator must run on a guaranteed-free lane: its own tokens are outside every paid limit.
    const coordinator = this._coordinatorStatus(scope.coordinator);
    if (coordinator.free === false && !envelope.dry) {
      this._syncRestrictive();
      if (!this._paidAllowed()) {
        return this._refusal(ERR.COORDINATOR_NOT_FREE, `${coordinator.text} Paid models is Never, so no run was started. ${COORDINATOR_FIX}`, {});
      }
    }

    const runKey = `${this.workspace}|${ctx.sessionID}|${scope.rootMessageID}`;
    const existing = this.runs.get(runKey);
    if (existing) {
      // Repeated tool call for the same user message: report state, no duplicate run.
      return this._report(existing, "run already exists for this message; no new run started");
    }
    if (envelope.plain) {
      const waiting = this._awaitingAnswerRun(ctx.sessionID);
      if (waiting) return this._answerEntry(ctx, waiting, envelope.task);
    }
    if (this._hasActiveRunInParent(ctx.sessionID)) {
      return this._refusal(ERR.RUN_CONFLICT, envelope.plain ? this._plainActiveMessage(ctx.sessionID) : "one active run per parent session; finish or cancel it first", {}, { record: !envelope.plain });
    }

    let briefFile;
    try {
      briefFile = loadTaskBriefFile(this.workspace, envelope.task);
    } catch (error) {
      return this._refusal(ERR.INVALID_REQUEST, error.message, {}, { record: false });
    }

    const run = {
      runId: `fl-${randomUUID()}`,
      state: "assessing",
      workspace: this.workspace,
      parentSessionID: ctx.sessionID,
      rootMessageID: scope.rootMessageID,
      task: envelope.task,
      ...(briefFile ? { briefFile } : {}),
      mode: envelope.write ? "write" : "read",
      plainMessage: envelope.plain === true,
      direct: envelope.direct === true,
      strategy: null,
      stages: [],
      order: [],
      assessment: null,
      paidDispatches: 0,
      costUsd: 0,
      costUnknown: false,
      paidCostUnknown: 0,
      pausedMs: 0,
      analysis: null,
      diagnostics: [],
      startedAt: this.now(),
      updatedAt: this.now(),
      activeChildren: new Map(),
      qualityRevisions: 0,
      _abort: null,
      _cancelRequested: false,
      executionConfig: this._executionConfig(),
      checkpointFingerprint: this.store ? workspaceFingerprint(this.worktree) : null,
      ...baseFields(this.worktree), // the commit the run starts from and whether the tree was clean (fail-to-pass)
    };
    // P4-1: the image bytes stay in memory (never in the run record); the record keeps only how many existed.
    if (scope.images?.length) { run._images = scope.images; run.imageCount = scope.images.length; }
    // A bare confirmation ran on the task the coordinator confirmed from the conversation; both stay in the record.
    if (envelope.taskFromContext) { run.taskFromContext = true; run.rawTask = envelope.rawTask; }
    if (scope.imageNotes?.length) run.diagnostics.push(...scope.imageNotes);
    if (coordinator.free === false) run.coordinatorWarning = `${coordinator.text} ${COORDINATOR_FIX}`.slice(0, 600);
    // /fl-run --dry [P8-3]: the run lives in memory only (never persisted), creates no child session and asks nothing.
    if (envelope.dry) { run._dry = true; run.dry = true; }
    this.runs.set(runKey, run);
    this._persist(run);
    this.activeRuns++;
    if (ctx.abort && typeof ctx.abort.addEventListener === "function") {
      run._abort = ctx.abort;
      if (ctx.abort.aborted) {
        await this._cancel(run, "user cancellation");
        this.activeRuns--;
        return this._report(run, "cancelled before assessment");
      }
      ctx.abort.addEventListener("abort", () => this._cancel(run, "user cancellation"), { once: true });
    }

    // Exactly one assessment per root brief (spec 7.3, 11 step 2); a classification the user answered adds one more.
    // --direct asks the door nothing: the plan is the one stage the user's flags already name (no questions, no assessment call).
    const assessRes = run.direct ? null : await this._assess(run);
    if (run._cancelRequested) {
      this.activeRuns--;
      return this._report(run, "cancelled during assessment");
    }
    const applied = run.direct ? this._applyDirect(run) : this._applyAssessment(run, assessRes);
    if (applied.report) {
      this.activeRuns--;
      return applied.report;
    }
    if (applied.reassess) {
      // Mode recommended (or the question rounds are used up): the recommended answers were taken as assumptions.
      const again = await this._reassess(run);
      if (again.report) {
        this.activeRuns--;
        return again.report;
      }
    }

    run.state = "running";
    try {
      await this._executePlan(run);
    } catch (e) {
      run.state = "failed";
      run.diagnostics.push(`runner error: ${String(e?.message ?? e).slice(0, 300)}`);
      this._problem(run, null, { kind: "runner_error", code: "RUNNER_ERROR", message: `runner error: ${String(e?.message ?? e)}` });
    }
    this.activeRuns--;
    this._releaseWriter(run);
    return this._report(run);
  }

  // The context sent with the assessment request: counts, enums, the brief's existing relative file names (paths) and the facts the workspace proves; never contents, never a guess.
  _assessContext(run, classification = null, notes = null) {
    const paths = affectedPaths(run.task, this.workspace);
    const affected = Math.min(paths.length, 100000);
    const project = collectProjectFacts(this.workspace, { filesAffected: affected });
    return {
      ...(affected > 0 ? { affected_files: affected, paths } : {}),
      ...collectRoleFacts(this.workspace),
      ...(run.imageCount > 0 ? { has_images: true } : {}),
      ...(project ? { project } : {}),
      ...(classification ? { classification } : notes?.length ? { classification_notes: notes } : {}),
    };
  }

  async _assess(run, classification = null, notes = null) {
    if (!this.assessment) {
      this._problem(run, null, { kind: "assessment", code: ERR.ASSESSMENT_UNAVAILABLE, message: "assessment client not configured: no assessment url (assessment.url / urlEnv or a saved connection)" });
      return { ok: false, degraded: true, code: ERR.ASSESSMENT_UNAVAILABLE, message: "assessment client not configured" };
    }
    const context = this._assessContext(run, classification, notes);
    const res = await this.assessment.assess({ task: run.task, mode: this.config?.assessment?.mode ?? "model", ...(Object.keys(context).length ? { context } : {}) });
    // A 400 on a classified task is the ordinary "re-ask the classification" path, not a problem.
    if (!res.ok && !((classification || notes?.length) && res.code === ERR.INVALID_REQUEST)) {
      const status = res.diagnostics?.status;
      const transport = status !== undefined || res.diagnostics?.networkError !== undefined;
      this._problem(run, null, { kind: transport ? "gateway" : "assessment", code: res.code ?? ERR.ASSESSMENT_UNAVAILABLE,
        message: `${res.message ?? "assessment failed"}${status !== undefined && !String(res.message).includes(String(status)) ? ` (HTTP ${status})` : ""}${res.diagnostics?.retryAfter ? `, retry-after ${res.diagnostics.retryAfter}` : ""}` });
    }
    return res;
  }

  // Everything between an Assessment answer and the first dispatch. Returns { report } when the run stops here (blocked,
  // failed, asking, dry report), { reassess: true } when the classification questions were answered by assumptions and
  // the door must be asked again, else {} and the caller executes the plan.
  _applyAssessment(run, assessRes) {
    run.assessment = {
      mode: this.config?.assessment?.mode ?? "model",
      ok: assessRes.ok,
      cached: assessRes.cached === true,
      fallbackUsed: assessRes.doc?.metadata?.fallback_used === true,
      code: assessRes.code,
      message: assessRes.message,
      diagnostics: assessRes.diagnostics ?? {},
    };
    if (!assessRes.ok) {
      if (assessRes.code === ERR.CLASSIFIER_UNAVAILABLE && Object.keys(run.classificationNotes ?? {}).length) return this._reaskFreeText(run);
      run.state = "blocked";
      if (assessRes.code === ERR.CLASSIFIER_UNAVAILABLE) {
        // Mode model without a configured classifier: a clear stop. No heuristic fallback is used behind the user's back.
        run.diagnostics.push(`the task classifier is not available on the assessment server (${assessRes.code})`);
        return { report: this._report(run, "the task classifier is not configured on the assessment server (CLASSIFIER_UNAVAILABLE): no heuristic fallback was used and nothing ran. Configure the classifier on the free-llm server, or change assessment.mode to heuristic in the \"assessment\" block of the fl-orchestrate plugin options in opencode.jsonc (it is not a settings-profile value) to run without it") };
      }
      if (assessRes.code === ERR.INVALID_REQUEST && run.classification) {
        // The door refused the user's classification itself (for example kind and writes contradict each other): say so and
        // ask the two questions again instead of calling it "assessment unavailable".
        return this._reaskClassification(run, ["kind", "writes"], classificationConflict(run.classification) ?? "the assessment server rejected this combination of task kind, change files and difficulty");
      }
      // Spec 12: assessment unavailable + free generation available -> manual mode.
      // No local duplicate of Task Assessment, no automatic edits.
      run.diagnostics.push(`assessment unavailable (${assessRes.code}): ${assessRes.message}`);
      return { report: this._report(run, "assessment unavailable - managed run blocked; native free path available") };
    }

    const docCheck = validateAssessmentDocument(assessRes.doc);
    if (!docCheck.ok) {
      run.state = "failed";
      run.diagnostics.push("assessment document rejected");
      return { report: this._report(run, "assessment document failed validation") };
    }
    const taskInfo = taskInfoOf(assessRes.doc);
    if (taskInfo) run.taskInfo = taskInfo;

    // The door could not decide what the task is (needs_input): it sends three blocking questions and one placeholder
    // stage. The placeholder never runs; the run waits for the user's classification and asks the door again.
    if (taskInfo?.needsInput) {
      run.stages = [];
      run.order = [];
      if (run._dry) {
        run.state = "done";
        return { report: this._report(run, "dry run: the assessment needs your classification of the task (kind / change files / difficulty); a real run would ask you") };
      }
      if ((run.assessmentRounds ?? 0) >= this.limits.maxReassessments) {
        run.state = "blocked";
        run.diagnostics.push("the assessment still could not classify the task after the user's answers");
        return { report: this._report(run, "the task could not be classified even with your answers; start a new run with a clearer brief") };
      }
      const questions = assessmentQuestions(assessRes.doc);
      if (!questions.length) {
        run.state = "blocked";
        return { report: this._report(run, "the assessment needs a classification but sent no question to ask") };
      }
      run.classificationQuestions = questions.map((q) => ({ ...q }));
      run.classificationPartial = run.classificationNotes = null;
      run.classificationReasks = 0;
      run.awaitingClassification = true;
      // Classification questions are NEVER assumed (not even with questions.mode recommended): only the user can say what the task is.
      const routed = this._routeQuestions(run, questions, { always: true });
      if (routed === "exhausted") {
        run.state = "blocked";
        run.awaitingClassification = false;
        run.diagnostics.push("the classification questions could not be asked (the question rounds of this run are used up)");
        return { report: this._report(run, "the task could not be classified: the question rounds of this run are used up and a classification is never assumed; start a new run with a clearer brief") };
      }
      if (routed === "wait") return { report: this._report(run, "the assessment needs you to classify the task before execution") };
      return { reassess: true };
    }
    run.awaitingClassification = false;

    // Blocking missing_information becomes questions (state awaiting_answer, or assumptions in mode recommended).
    // A dry run, or a document whose questions cannot be shown, keeps the old terminal "blocked".
    let docQuestions = [];
    if (docCheck.blocked) {
      docQuestions = run._dry ? [] : assessmentQuestions(assessRes.doc);
      if (!docQuestions.length) {
        run.state = "blocked";
        return { report: this._report(run, "assessment requires clarification before execution") };
      }
    }

    // A plain message to fl-coordinator reads unless the user typed --write or the assessment says the task changes files
    // (task.writes === true). /fl-run keeps its flag as typed.
    if (run.plainMessage && run.mode !== "write") {
      if (taskInfo?.writes === true) {
        run.mode = "write";
        run.writeNote = "write mode: the assessment says this task changes files";
      } else {
        run.writeNote = `read-only run${taskInfo?.kind ? ` (task kind: ${taskInfo.kind})` : ""}: the assessment did not say the task changes files. To let it edit files, send the message again starting with --write`;
      }
    }

    // L1/L2 inputs (00-architecture 4): only the two numbers the level depends on are kept.
    run.analysis = { risk: assessRes.doc.analysis.risk, complexity: assessRes.doc.analysis.complexity, scope: assessRes.doc.analysis.scope };
    return this._buildPlan(run, this._withRoleStages(run, docCheck, assessRes.doc), docQuestions);
  }

  // /fl-run --direct: no assessment, no classification questions, no planner and no research scouts - exactly one stage, a
  // researcher in read mode and an implementer with --write. The lane comes from the normal route selection for that role (the
  // recommended_lane is only the fallback there) and the band and consent rules are unchanged. The write safety gates are not
  // skipped: _buildPlan -> _completeWritePlan adds the tester and the reviewer after an implementer like for any plan.
  _applyDirect(run) {
    const write = run.mode === "write";
    const id = write ? "fl-direct-implementer" : "fl-direct-researcher";
    const stage = {
      id, role: write ? "implementer" : "researcher", depends_on: [], recommended_lane: write ? "code" : "plan", model_tier: "free",
      required_capabilities: [], escalation_conditions: [],
      purpose: write ? "Do the user's task directly: make the requested change" : "Answer the user's question or do the user's read-only task directly",
      validation: write ? "the requested change is made and says what it changed" : "the answer is grounded in files that were read",
    };
    run.assessment = { mode: "direct", ok: true, cached: false, fallbackUsed: false, diagnostics: {} };
    run.writeNote = `direct run (--direct): no assessment and no plan, one ${stage.role} stage${write ? " with the tester and reviewer gates" : ""}`;
    return this._buildPlan(run, { ok: true, stages: [stage], order: [id], strategy: "direct (forced, no assessment)", blocked: false }, []);
  }

  // From a validated plan document to run.stages and admission: shared by the assessment path and --direct.
  _buildPlan(run, docCheck, docQuestions) {
    run.strategy = docCheck.strategy;
    const plan = this._completeWritePlan(run, docCheck);
    run.order = plan.order;
    run.stages = plan.stages.map((s) => ({
      ...s,
      role: s.role,
      depends_on: s.depends_on ?? [],
      status: "pending",
      childID: null,
      attempt: 0,
      lane: null,
      agent: null,
      result: null,
      errors: [],
      qualityFailures: {},
      approvedBands: [],
    }));

    if (run.stages.length > this.limits.maxStages) {
      run.state = "blocked";
      return { report: this._report(run, "plan exceeds stage limit") };
    }

    // Admission (spec 8 order): capabilities and lane mapping first, for every stage.
    const admission = this._admitAll(run);
    if (run._dry) {
      run.state = "done";
      return { report: this._dryReport(run, admission) };
    }
    if (!admission.ok) {
      run.state = "blocked";
      run.diagnostics.push(...admission.problems);
      return { report: this._report(run, "stage admission failed") };
    }
    if (docQuestions.length && this._routeQuestions(run, docQuestions) === "wait") {
      return { report: this._report(run, "the assessment needs your answers before execution") };
    }
    return {};
  }

  // The user answered the classification questions (or the recommended options were assumed): ask the door once more with
  // context.classification. Returns { report } when the run stops, { reassess: true } when it must ask again, else {}.
  async _reassess(run) {
    run.assessmentRounds = (run.assessmentRounds ?? 0) + 1;
    run.awaitingClassification = false;
    const answers = (run.answers ?? []).filter((entry) => entry.askedBy === "assessment" && entry.source !== "assumption");
    const { classification, notes } = this._classificationRequest(run, answers);
    if (!classification && !notes.length) {
      run.state = "blocked";
      run.diagnostics.push("the answers could not be read as task kind / change files / difficulty");
      return { report: this._report(run, "your answers could not be read as task kind, change files and difficulty; answer with one of the listed options") };
    }
    run.classification = classification;
    const assessRes = await this._assess(run, classification, notes);
    if (run._cancelRequested) return { report: this._report(run, "cancelled during assessment") };
    const applied = this._applyAssessment(run, assessRes);
    if (applied.reassess) return this._reassess(run);
    return applied;
  }

  // The tail both resume paths share: the pause ends, the plan goes on, a thrown error fails the run, the writer slot is released.
  async _continueRun(run) {
    this._endPause(run);
    run.state = "running";
    run.updatedAt = this.now();
    try {
      await this._executePlan(run);
    } catch (e) {
      run.state = "failed";
      run.diagnostics.push(`runner error: ${String(e?.message ?? e).slice(0, 300)}`);
      this._problem(run, null, { kind: "runner_error", code: "RUNNER_ERROR", message: `runner error: ${String(e?.message ?? e)}` });
    }
    this._releaseWriter(run);
  }

  async resume(ctx, toolArgs) {
    if (!this._enabled()) return this._refusal(ERR.DISABLED, "fl_orchestrate is disabled in the plugin config (enabled: false).", {});
    const scope = await this._checkScope(ctx, toolArgs, "resume");
    if (!scope.ok) return this._refusal(scope.code, scope.message, {});
    const envelope = scope.parsed;
    if (envelope.templateUnfilled) {
      return this._refusal(ERR.TEMPLATE_UNFILLED, "the /fl-resume command template was not substituted: the envelope still carries an unfilled {{...}} placeholder. Run /fl-resume <run-id> [stage-result] with the values as the command arguments.", {});
    }
    this._loadStored();
    // The id comes from the user envelope: the full id, a unique prefix, or nothing (the only resumable run). recover() hands the
    // id it already resolved back through toolArgs.resolvedRunId (set by the plugin, never by the model).
    let run;
    let note = "";
    if (toolArgs.resolvedRunId) run = [...this.runs.values()].find((r) => r.runId === toolArgs.resolvedRunId);
    else {
      const pick = this._pickResumeTarget(ctx, envelope);
      if (pick.report) return pick.report;
      run = pick.run;
      note = pick.note ?? "";
    }
    if (!run) {
      return this._refusal(ERR.OUT_OF_SCOPE, `unknown run id "${envelope.runId}" in this workspace`, {});
    }
    if (run.workspace !== this.workspace || run.parentSessionID !== ctx.sessionID) {
      return this._refusal(ERR.OUT_OF_SCOPE, "run belongs to another workspace or parent session", {});
    }
    // A finished run has nothing to continue: the user gets its stored report (an auto-resumed run ends without the chat watching),
    // not the raw "terminal" refusal of recover().
    if (TERMINAL.has(run.state) && !run.workspaceBusy && !run._unconfirmed?.length && !run.activeChildren?.size) {
      return this._report(run, `run is ${run.state}; nothing to resume${note}`);
    }
    if (this.store && !this._executing.has(ctx.sessionID)) return this.recover(run.runId, ctx, false, null, envelope.decision ?? null);
    if (TERMINAL.has(run.state)) {
      return this._report(run, `run is terminal (${run.state}); no continuation`);
    }
    if (run.state === "awaiting_answer") return this._answerEntry(ctx, run, null);
    if (run.state === "running") {
      return this._report(run, "run is still running; nothing resumed");
    }
    // Paid-escalation consent [P1-6]. The decision comes ONLY from the parsed user envelope (`envelope.decision`);
    // nothing the coordinator passes as a tool argument is looked at.
    if (run.stages.some((s) => s.escalation)) {
      if (envelope.decision) {
        const decided = await this._decide(run, envelope.decision);
        return this._report(run, decided.note);
      }
      if (run.state === "awaiting_escalation") {
        return this._report(run, "waiting for your decision on a paid escalation (see the request below)");
      }
    }
    if (run.state === "awaiting_escalation") {
      // No open consent request is left (it was decided or withdrawn): continue the plan.
      if (run.activeChildren.size) return this._report(run, "waiting for child termination confirmation");
      await this._continueRun(run);
      return this._report(run, "no consent request is open; continuing");
    }
    // blocked/failed with a note: report only; no silent replay or reassessment (spec 12).
    run.diagnostics.push(`resume note (not applied automatically): ${note2(envelope.args).slice(0, 400)}`);
    run.updatedAt = this.now();
    return this._report(run, "run is not resumable automatically; start a new /fl-run with the updated brief if requirements changed");
  }

  // -------------------------------------------------------------------------
  // Scope / envelope verification (spec 11 step 1)
  // -------------------------------------------------------------------------

  _enabled() {
    return this.config?.enabled === true;
  }

  // Route candidates per role and band [P1-3]. Recomputed when the capability snapshot is replaced
  // (index.js assigns mgr.snapshot per call), so the cards behind a pending paidRoleLanes band stay current.
  get routes() {
    const snapshot = this.snapshot;
    if (!this._routesCache || this._routesCache.snapshot !== snapshot) {
      const cards = { ...(snapshot && typeof snapshot.lanes === "object" ? snapshot.lanes : {}), ...this.directCapabilities };
      this._routesCache = { snapshot, routes: normalizeRoutes(this.config, { cards }) };
    }
    return this._routesCache.routes;
  }

  _executionConfig() {
    const g = this.config?.generation ?? {};
    return { limits: executionLimits(this.limits), lanes: this.lanes,
      laneProviders: this.laneProviders,
      // Consent is bound to the band rules it was given under: a changed band/escalation/route setting is a
      // different plan, so a recovered run is refused instead of dispatching an earlier approval under new rules.
      roleBands: g.roleBands, escalation: effectiveEscalation(this.config), roleRoutes: g.roleRoutes, roleAlternates: g.roleAlternates };
  }

  _runKey(run) { return `${this.workspace}|${run.parentSessionID}|${run.rootMessageID}`; }

  _persist(run) {
    if (this.store && !run._dry) this.store.save(this._runKey(run), run);
  }

  _loadStored() {
    if (!this.store) return;
    const loaded = this.store.load();
    // A record the store or this check cannot use is skipped, not fatal: one bad or newer file must not
    // block every run of the workspace. Each skip is logged once and kept for listRuns().
    const skipped = [...(this.store.skipped ?? [])];
    for (const saved of loaded) {
      if (saved.workspace !== this.workspace || !Array.isArray(saved.stages) || !Array.isArray(saved.order) ||
          typeof saved.parentSessionID !== "string" || typeof saved.rootMessageID !== "string") {
        skipped.push({ file: String(saved.runKey ?? saved.runId ?? "unknown"), reason: "invalid saved run structure" });
        continue;
      }
      const key = this._runKey(saved);
      // A run saved by a version that had premium checkpoints: that wait no longer exists, the run is closed.
      if (saved.state === "awaiting_premium") { saved.state = "blocked"; (saved.diagnostics ??= []).push("premium checkpoints were removed; this run was closed"); }
      const current = this.runs.get(key);
      if (this._executing.has(saved.parentSessionID) && current) continue;
      if (current && current.updatedAt >= saved.updatedAt) continue;
      this.runs.set(key, { ...saved, activeChildren: new Map(), _restored: true,
        _unconfirmed: [...new Set([...(saved.activeChildIds ?? []), ...saved.stages.filter((s) => s.status === "running").map((s) => s.childID).filter(Boolean)])] });
    }
    this.skippedRecords = skipped;
    this._reportedSkips ??= new Set();
    for (const skip of skipped) {
      const line = `run record skipped: ${skip.file}: ${skip.reason}`;
      if (!this._reportedSkips.has(line)) {
        this._reportedSkips.add(line); this.log(line);
        this._problem(null, null, { kind: "recover", code: "RUN_RECORD_SKIPPED", message: `saved run record skipped: ${skip.reason}`, suggestion: "the record is newer than this plugin version or damaged; update the plugin, or remove the file from the workspace state folder (cleanup in the run monitor)" });
      }
    }
  }

  listRuns() {
    this._loadStored();
    return [...this.runs.values()].sort((a, b) => b.updatedAt - a.updatedAt).slice(0, 100).map((run) => ({
      runId: run.runId, parentSessionID: run.parentSessionID, state: run.state, mode: run.mode,
      startedAt: run.startedAt, updatedAt: run.updatedAt, stages: run.stages, diagnostics: run.diagnostics,
      reportPath: this.store?.reportPath(this._runKey(run)),
      cancelable: !TERMINAL.has(run.state) || run.workspaceBusy || run._unconfirmed?.length > 0 || run.activeChildren.size > 0,
      recoverable: !this._executing.has(run.parentSessionID) &&
        (!TERMINAL.has(run.state) || run.workspaceBusy || run._unconfirmed?.length > 0),
      reason: run._restored && !TERMINAL.has(run.state) ? "Saved run: reconcile sessions and workspace before continuing" : undefined,
    }));
  }

  async cancelRun(runId) {
    this._loadStored();
    const run = [...this.runs.values()].find((r) => r.runId === runId);
    if (!run) return { ok: false, error: "Run not found in this workspace" };
    if (run.workspaceBusy && !run.activeChildren.size) {
      run.workspaceBusy = false; run.state = "cancelled"; run.updatedAt = this.now();
      this._persist(run); return { ok: true };
    }
    if (TERMINAL.has(run.state) && run.activeChildren.size) return this.recover(runId, undefined, true);
    // An unverified session creation keeps the workspace lock; Cancel is the way to release it (repeats nothing).
    // A LIVE run holds its parent session in _executing (recover would answer "already executing" and the Cancel
    // would be lost while session.create hangs): it is cancelled in process below.
    if (this.store && !run.activeChildren.size && run.stages.some((s) => s.uncertainDispatch) && (run._restored || !this._executing.has(run.parentSessionID))) return this.recover(runId, undefined, true);
    if (!run._restored) {
      await this._cancel(run, "cancelled from run monitor");
      this._persist(run);
      return { ok: true };
    }
    const owner = this.store?.owner("run", `${this.workspace}|${run.parentSessionID}`);
    if (owner?.alive) {
      this.store.requestCancel(this._runKey(run), run.runId);
      return { ok: true, pending: true };
    }
    return this.recover(runId, undefined, true);
  }

  // -------------------------------------------------------------------------
  // Questions and answers (assessment missing_information, planner questions)
  // -------------------------------------------------------------------------

  _checkScope(ctx, toolArgs, op) {
    if (typeof ctx?.agent !== "string" || ctx.agent !== "fl-coordinator") {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: `fl_orchestrate is only callable by the fl-coordinator agent (got "${ctx?.agent}")` };
    }
    if (!toolArgs || toolArgs.op !== (op === "run" ? "start" : op)) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: "tool args must carry op start|resume|problems" };
    }
    return this._checkScopeAsync(ctx, toolArgs, op);
  }

  async _checkScopeAsync(ctx, toolArgs, op) {
    // Recover the parent user message through the current assistant message.
    let assistant;
    try {
      const res = this.client?.session?.message
        ? await this.client.session.message({ path: { id: ctx.sessionID, messageID: ctx.messageID }, query: { directory: this.directory } })
        : null;
      assistant = res?.data ?? res;
    } catch (e) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: `could not read current message (${String(e?.message ?? e).slice(0, 160)})` };
    }
    const parentID = assistant?.info?.parentID ?? assistant?.parentID;
    if (!parentID) return { ok: false, code: ERR.OUT_OF_SCOPE, message: "current message has no parent user message" };
    let user;
    try {
      const res = await this.client.session.message({ path: { id: ctx.sessionID, messageID: parentID }, query: { directory: this.directory } });
      user = res?.data ?? res;
    } catch (e) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: `could not read parent user message (${String(e?.message ?? e).slice(0, 160)})` };
    }
    const parts = user?.parts ?? [];
    // Only text the user typed counts: synthetic/ignored parts (attached file text, tool echoes) can carry a forged
    // envelope, so they are never read. The command template puts the marker first; a marker anywhere else is refused.
    const text = parts
      .filter((p) => p && p.type === "text" && typeof p.text === "string" && p.synthetic !== true && p.ignored !== true)
      .map((p) => p.text)
      .join("\n");
    let parsed = text.trimStart().startsWith(ENVELOPE_MARKER) ? parseEnvelope(text.trimStart()) : null;
    // A plain message (no envelope marker at all) typed to the fl-coordinator agent starts a run, op=start only. The
    // agent comes from the message info: the user message's `agent` (1.x UserMessage.agent; 2.x user message agent),
    // else the assistant message's `agent`/`mode`. Undeterminable -> refused. Resume/approval/denial/nonce are never
    // derived from a plain message: an "approve <nonce>" there is only task text.
    if (!parsed && op === "run" && !text.trimStart().startsWith(ENVELOPE_MARKER)) {
      const messageAgent = [user?.info?.agent, assistant?.info?.agent, assistant?.info?.mode].find((v) => typeof v === "string" && v);
      if (messageAgent === "fl-coordinator") parsed = parsePlainMessage(text);
    }
    if (!parsed) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: "parent user message does not carry a valid FL-ORCHESTRATE envelope" };
    }
    if (parsed.op !== op) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: `envelope op "${parsed.op}" does not match the requested operation` };
    }
    // The tool argument is only a hint: the run is chosen from the user envelope (full id, unique prefix, or none). It may extend a prefix.
    if (op === "resume" && toolArgs.runId && !toolArgs.resolvedRunId && parsed.runId && !toolArgs.runId.startsWith(parsed.runId)) {
      return { ok: false, code: ERR.OUT_OF_SCOPE, message: "envelope run id differs from the tool argument" };
    }
    const { images, notes } = collectImages(parts);
    return { ok: true, rootMessageID: parentID, parsed, images, imageNotes: notes, coordinator: this._servedModel(assistant?.info) };
  }

  // Is the model the fl-coordinator answered with a strict-free lane? { free: true | false | null (cannot be verified), text }.
  // Gateway model -> its lane card; a direct OpenCode model -> the card of the lane that maps to it; anything else (or a
  // card that says included/priced or is missing) is not free. No model information at all -> null (nothing is claimed).
  _coordinatorStatus(model) {
    if (!model) return { free: null };
    const snap = this.snapshot;
    const lane = model.providerID === this.providerId ? model.modelID
      : Object.keys(this.lanes).find((name) => this.lanes[name] === model.modelID && (this.laneProviders[name] ?? this.providerId) === model.providerID);
    const card = lane === undefined ? null : Object.hasOwn(this.directCapabilities, lane) ? this.directCapabilities[lane] : (snap?.lanes && Object.hasOwn(snap.lanes, lane) ? snap.lanes[lane] : null);
    const band = laneBand(card);
    if (band === "free") return { free: true };
    const name = `${model.providerID}/${model.modelID}`;
    return { free: false, band, text: `WARNING: the fl-coordinator agent runs on ${name}, which is not a guaranteed-free lane (${band ?? "no capability card"}); the coordinator's own tokens are billed outside the paid limits.` };
  }

  _plainActiveMessage(sessionID) {
    const active = [...this.runs.values()].find((run) => run.parentSessionID === sessionID && !TERMINAL.has(run.state));
    return `a run is active${active ? ` (${active.runId}, state ${active.state})` : ""}: /fl-resume ${active?.runId ?? "<id>"} or wait; this message started no new run`;
  }

  _hasActiveRunInParent(sessionID) {
    for (const run of this.runs.values()) {
      if (run.parentSessionID === sessionID && !TERMINAL.has(run.state)) return true;
    }
    return false;
  }
}

// The method groups live in their own modules (handoff text, question/answer rounds, verification by plan, guards, research scouts, consent, admission, bands, plan execution, child run, lifecycle and reporting, quality gates) and are installed here.
Object.assign(RunManager.prototype, handoffMethods, questionMethods, verificationMethods, guardMethods, researchMethods, consentMethods, admissionMethods, bandMethods, planExecMethods, childRunMethods, lifecycleMethods, gateMethods, problemMethods, resumeLockMethods, roleStageMethods);

export function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function note2(args) {
  return String(args ?? "").trim();
}
