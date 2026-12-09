// fl-orchestrate / lifecycle.js
// Lifecycle and reporting: managed-tool enforcement, native-tool observation, the child prompt, cancel and dispose, and the run report.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { TERMINAL, WAITING } from "./run-store.js";
import { stageCandidates } from "./routes.js";
import { addUsage, bandOf, cacheLine, isPaidBand, usd } from "./paid-policy.js";
import { resolve } from "node:path";
import { workspaceFingerprint } from "./workspace-state.js";
import { ERR, effectiveEscalation } from "./contracts.js";
import { EXEC_ROLES, REVIEWER_ROLES, WRITE_ROLES } from "./roles.js";
import { roundMarker } from "./questions.js";
import { sleep } from "./runner.js";
import { isRateLimitRetry } from "./errors.js";

const DISPOSE_DEADLINE_MS = 5000;
const RESULT_MAX_CHARS = 6000;
const RESULT_MAX_FINDINGS = 10;
const RESULT_MAX_PATHS = 20;

function deadlineMessage(child, now, timeoutMs) {
  const retry = child.providerRetry
    ? `provider retry ${child.providerRetry.attempt ?? "observed"} in progress`
    : child.sawProviderRetry ? "provider retry observed earlier" : "no provider retry observed";
  const tools = child.toolActivityAt === undefined ? "no native tool activity observed" :
    `native tool ${child.toolActivity} ${Math.max(0, now - child.toolActivityAt)} ms ago`;
  return `attempt deadline (${timeoutMs} ms, all work); ${retry}; ${tools}; stop requested`;
}

// What the passed stages found, so the coordinator can answer the user's question and not only list stage statuses.
// Run order first (run.order, then any stage the order misses). Research scouts and the plan critic are side children, never
// entries of run.stages, so they cannot appear here (their findings already ride in the planner's handoff). The text is cut at
// RESULT_MAX_CHARS and the cut is marked, so a long answer never floods the coordinator's context.
export function resultSection(run) {
  const byId = new Map(run.stages.map((s) => [s.id, s]));
  const ordered = [...new Set([...(run.order ?? []), ...run.stages.map((s) => s.id)])].map((id) => byId.get(id)).filter(Boolean);
  const text = [];
  for (const s of ordered) {
    const r = s.result;
    if (s.status !== "passed" || !r || typeof r !== "object" || s.side) continue;
    text.push(`### ${s.id} [${s.role}]`);
    if (typeof r.summary === "string" && r.summary) text.push(r.summary);
    const findings = (Array.isArray(r.findings) ? r.findings : []).filter((f) => f && typeof f.message === "string");
    for (const f of findings.slice(0, RESULT_MAX_FINDINGS)) text.push(`- [${f.severity ?? "info"}] ${f.message}${typeof f.file === "string" && f.file ? ` (${f.file})` : ""}`);
    const paths = (Array.isArray(r.changedPaths) ? r.changedPaths : []).filter((p) => typeof p === "string");
    if (paths.length) text.push(`changed: ${paths.slice(0, RESULT_MAX_PATHS).join(", ")}${paths.length > RESULT_MAX_PATHS ? ` (+${paths.length - RESULT_MAX_PATHS} more)` : ""}`);
    const unverified = (Array.isArray(r.unverified) ? r.unverified : []).filter((u) => typeof u === "string" && u);
    if (unverified.length) text.push(`unverified: ${unverified.join("; ")}`);
  }
  if (!text.length) return [];
  const body = text.join("\n");
  const cut = body.length > RESULT_MAX_CHARS;
  return ["## Result", cut ? `${body.slice(0, RESULT_MAX_CHARS)}\n[result cut at ${RESULT_MAX_CHARS} characters]` : body];
}

export const lifecycleMethods = {
  _planCommands(run) { return (this._planVerification(run)?.commands ?? []).map((c) => c.command); },

  _isConfiguredTest(args) {
    return typeof args?.command === "string" && args.command.trim().length > 0;
  },

  enforceManagedTool({ tool, sessionID }, args) {
    if (tool !== "bash" && tool !== "shell") return;
    for (const run of this.runs.values()) {
      const child = run.activeChildren.get(sessionID);
      if (!child) continue;
      if ((!EXEC_ROLES.has(child.role) && !(run.mode === "write" && WRITE_ROLES.has(child.role))) || child.stopping || run._cancelRequested) {
        this._problem(run, null, { kind: "permission", code: "SHELL_DENIED", message: `managed shell call refused for a ${child.role} stage (${child.stopping || run._cancelRequested ? "the stage or run is stopping" : "the role has no shell in this mode"})`,
          suggestion: child.stopping || run._cancelRequested ? undefined : "this role may not run shell commands in this mode: run with --write for implementer stages, or put the command in testCommands for the tester" });
        throw new Error("Managed shell call is unavailable for this stage or stopped run");
      }
      return;
    }
  },

  observeNativeTool({ sessionID, tool, callID, input, result }) {
    if (typeof sessionID !== "string" || typeof callID !== "string") return;
    for (const run of this.runs.values()) {
      const child = run.activeChildren.get(sessionID);
      if (!child || child.stopping) continue;
      child.toolActivity = result?.status ?? "completed";
      child.toolActivityAt = this.now();
      if (child.role !== "tester" || (tool !== "bash" && tool !== "shell") || !this._isConfiguredTest(input)) return;
      child.nativeToolParts ??= new Map();
      child.nativeToolParts.set(callID, {
        type: "tool",
        sessionID,
        callID,
        tool,
        state: {
          status: result?.status ?? "completed",
          input,
          metadata: result?.metadata ?? result?.state?.metadata ?? {},
          output: typeof result?.output === "string" ? result.output : undefined,
        },
      });
      return;
    }
  },

  async _promptChild(run, input, role, { stage = null, isWrite = false } = {}) {
    const childID = input.sessionID;
    let interrupt;
    const interrupted = new Promise((resolve) => { interrupt = resolve; });
    const child = {
      role,
      stopping: false,
      retryAttempt: 0,
      retryWaitMs: 0,
      // A paid band or a writing stage is stopped early only when the next retry is far away; OpenCode recovers the rest itself.
      farOnly: isWrite === true || EXEC_ROLES.has(role) || (stage ? isPaidBand(bandOf(stage)) : false),
      // `outcome`: a ready-made interrupt result (the provider-retry stop); otherwise it follows from `kind`.
      stop: (kind, outcome) => {
        if (child.stopping || run.activeChildren.get(childID) !== child) return;
        child.stopping = true;
        interrupt(outcome ?? {
          kind,
          code: kind === "timeout" ? ERR.STAGE_TIMEOUT : kind === "error" ? ERR.CHILD_ERROR : ERR.OUT_OF_SCOPE,
          message: kind === "timeout" ? deadlineMessage(child, this.now(), timeoutMs) :
            kind === "error" ? "child prompt completion unconfirmed" : "child cancellation requested",
        });
        child.abort ??= this._abortChild(childID).then((acknowledged) => {
          if (acknowledged && run.activeChildren.get(childID) === child) this._settleChild(run, childID);
        });
      },
    };
    run.activeChildren.set(childID, child);
    this._persist(run);
    const timeoutMs = this.limits.stageTimeoutMs;
    const timer = setTimeout(() => child.stop("timeout"), timeoutMs);
    const prompt = Promise.resolve().then(async () => {
      if (run._cancelRequested || child.stopping || run.activeChildren.get(childID) !== child) {
        if (run.activeChildren.get(childID) === child) this._settleChild(run, childID);
        return null;
      }
      return await this.v2.session.prompt(input);
    }).then((response) => {
      if (response === null || run.activeChildren.get(childID) !== child) return { kind: "cancelled" };
      if (!(response?.data?.info ?? response?.info)) throw new Error("child prompt completion unconfirmed");
      const stopped = child.stopping || run._cancelRequested;
      child.stopping = true;
      this._settleChild(run, childID);
      if (stopped) return { kind: "cancelled" };
      return { kind: "response", response };
    }).catch(() => {
      child.stop("error");
      return { kind: "error", code: ERR.CHILD_ERROR, message: "child prompt completion unconfirmed" };
    });
    // OpenCode retries a throttled request INSIDE the session and the prompt call does not return meanwhile: watch the
    // session status so a rate limit becomes "unavailable" at once instead of a stage timeout.
    const unwatch = this.v2.session?.watchStatus?.(childID, (status) => this._onChildStatus(child, status), {
      onTool: (status) => {
        if (child.stopping || run.activeChildren.get(childID) !== child) return;
        child.toolActivity = status;
        child.toolActivityAt = this.now();
      },
      onLost: () => {
        const message = "session status stream ended; rate-limit early stop disabled until restart";
        run.diagnostics.push(message);
        this._problem(run, stage, { kind: "provider", code: "STATUS_STREAM_LOST", message });
      },
    });
    try {
      return await Promise.race([interrupted, prompt]);
    } finally {
      clearTimeout(timer);
      try { unwatch?.(); } catch { /* best effort */ }
    }
  },

  // One `session.status` of a child session. Only a rate-limit retry can stop the child: a free-band read stage when the next
  // retry is far away, the attempts reach the limit, or the retry waits add up to twice the single-wait limit; a paid-band or
  // writing stage (child.farOnly) only when the next retry is far away. Other retries (a network drop, a plain 5xx) stay with
  // OpenCode's own retry until the stage timeout. A status that is not a retry resets the counters.
  _onChildStatus(child, status) {
    if (child.stopping) return;
    if (status?.type !== "retry") { // busy / idle: the throttle is over, separate throttles do not add up
      child.providerRetry = null;
      child.retryAttempt = 0;
      child.retryWaitMs = 0;
      return;
    }
    child.providerRetry = { attempt: Number.isInteger(status.attempt) ? status.attempt : null };
    child.sawProviderRetry = true;
    if (!isRateLimitRetry(status)) return;
    const attempt = Number.isInteger(status.attempt) ? status.attempt : child.retryAttempt + 1;
    const hasNext = Number.isFinite(status.next);
    const waitMs = hasNext ? Math.max(0, status.next - this.now()) : 0;
    if (attempt !== child.retryAttempt) { // a status event may repeat for one attempt
      child.retryAttempt = attempt;
      child.retryWaitMs += waitMs;
    }
    const maxWait = this.limits.childRetryMaxWaitMs;
    // A paid-band or writing stage (farOnly) is stopped only when the next retry is far away, never on the count or the sum.
    const stop = waitMs > maxWait || (!child.farOnly && (attempt >= this.limits.childRetryMaxAttempts || child.retryWaitMs > 2 * maxWait));
    if (!stop) return;
    const message = String(status.message ?? "rate limited").replace(/\s+/g, " ").slice(0, 200);
    child.stop("rate_limited", {
      kind: "unavailable", code: ERR.CHILD_ERROR, message: `provider rate-limited: ${message}`, retryAfterMs: hasNext ? waitMs : null,
      providerRetry: { attempt, message, waitMs },
    });
  },

  _settleChild(run, childID) {
    run.activeChildren.delete(childID);
    this._persist(run);
    this._releaseWriter(run);
  },

  _releaseWriter(run) {
    const idle = run.activeChildren.size === 0 && !run._unconfirmed?.length && !run.stages.some((s) => s.uncertainDispatch);
    if (idle && (TERMINAL.has(run.state) || WAITING.has(run.state))) {
      const token = this._mutationTokens.get(run.runId);
      if (token) {
        // The tree as this run leaves it: a run that waited for the lock tells the changes of the run before it from foreign edits.
        if (this.store) { run.endFingerprint = workspaceFingerprint(this.worktree); this._persist(run); }
        const released = this.store?.release(token);
        this._mutationTokens.delete(run.runId);
        // The lock is free: the oldest run that only waited for it goes on (limits.autoResumeOnFreeLock).
        if (released) this._scheduleAutoResume(`released by run ${run.runId}`);
      }
    }
    // A run waiting for the user holds no mutation lock, so it holds no writer slot either (it takes both again when it resumes).
    if ((TERMINAL.has(run.state) || (WAITING.has(run.state) && idle)) && run.activeChildren.size === 0 && this.writers.get(this.workspace) === run.runId) {
      this.writers.delete(this.workspace);
    }
  },

  async _cancel(run, reason) {
    if (TERMINAL.has(run.state)) return;
    run._cancelRequested = true;
    run.state = "cancelled";
    run.updatedAt = this.now();
    run.diagnostics.push(`cancelled: ${reason ?? "abort"}`);
    for (const child of run.activeChildren.values()) child.stop("cancelled");
    this._releaseWriter(run);
  },

  async _abortChild(childID) {
    try {
      const response = await this.v2.session.abort({ sessionID: childID, directory: this.directory });
      return (response?.data ?? response) === true;
    } catch {
      return false;
    }
  },

  async dispose() {
    if (this._disposed) return;
    this._disposed = true;
    if (this._sweeper) clearInterval(this._sweeper);
    const activeRuns = [...this.runs.values()].filter((r) => !TERMINAL.has(r.state));
    await Promise.all(
      activeRuns.map((r) => Promise.race([this._cancel(r, "plugin dispose"), sleep(DISPOSE_DEADLINE_MS)])),
    );
    for (const r of activeRuns) if (!TERMINAL.has(r.state)) { r.state = "cancelled"; r.updatedAt = this.now(); }
  },

  _refusal(code, message, extra, { record = true } = {}) {
    // Refused commands, wrong scope, missing agents and the like are problems the owner wants to see; a disabled plugin is a choice,
    // and so is a plain message typed while a run is active (record: false).
    if (code !== ERR.DISABLED && record) this._problem(null, null, { kind: code === ERR.RUN_CONFLICT ? "lock" : "refused", code, message });
    return {
      title: "fl_orchestrate",
      output: [
        `FL-ORCHESTRATE ${code}: ${message}`,
        "",
        "Native OpenCode path is unaffected: continue in this session, or use the build or plan agent directly,",
        "and use /fl-run again once the integration is enabled.",
      ].join("\n"),
      metadata: { code, ...extra },
    };
  },

  // /fl-run --dry [P8-3]: the plan after the single Assessment and admission, with no child session and no dollar
  // estimate. Candidates come from stageCandidates + the same admission check the dispatch uses.
  _dryReport(run, admission) {
    const mode = effectiveEscalation(this.config).mode;
    const snap = this._checkedSnapshot();
    const cards = { ...(snap?.ok ? snap.lanes : {}), ...this.directCapabilities };
    const byId = new Map(run.stages.map((s) => [s.id, s]));
    const ordered = [...new Set([...(run.order ?? []), ...run.stages.map((s) => s.id)])].map((id) => byId.get(id)).filter(Boolean);
    const lines = [`FL-ORCHESTRATE run ${run.runId} - DRY RUN: nothing was dispatched (no child session created, no model called)`];
    lines.push(`mode: ${run.mode} | strategy: ${run.strategy ?? "n/a"} | escalation mode: ${mode}`);
    const a = run.analysis;
    if (a) lines.push(`assessment: complexity ${a.complexity ?? "?"}, scope ${a.scope ?? "?"}, risk ${a.risk ?? "?"}`);
    lines.push("stages (dependency order):");
    for (const s of ordered) {
      lines.push(`  - ${s.id} role=${s.role} depends_on=${JSON.stringify(s.depends_on ?? [])} model_tier=${s.model_tier ?? "free"} start=${s.lane ? `${bandOf(s)}/${this._routeName(s.lane)}` : "none"} => ${s.status}`);
      for (const band of this._allowedBands(s)) {
        const list = stageCandidates(this.routes, s, band, cards);
        if (!list.length) { lines.push(`      band ${band}: no candidates`); continue; }
        for (const c of list) {
          const ok = typeof c.lane === "string" && this._selectLane(s, snap, null, band, { only: c.lane });
          lines.push(`      band ${band}: ${this._routeName(c.lane)} (${c.source}) - ${ok ? "admissible" : "not admissible now (capability, context or registration)"}`);
        }
      }
      for (const e of s.errors ?? []) lines.push(`      ! ${String(e).slice(0, 300)}`);
    }
    lines.push("consent points:");
    const consent = [];
    for (const c of run._dryConsent ?? []) consent.push(`stage ${c.stageId}: paid start ${c.fromBand ?? "start"} -> ${c.toBand}${c.route ? ` (${this._routeName(c.route)})` : ""} - ${c.reason}`);
    for (const s of ordered) {
      const paid = this._allowedBands(s).filter(isPaidBand);
      if (paid.length && this._paidAllowed()) consent.push(`stage ${s.id}: a quality failure in ${bandOf(s)} escalates to ${paid.join("/")}`);
    }
    if (!consent.length) lines.push("  none (Paid models or the role bands allow no paid band)");
    for (const c of consent) lines.push(`  - ${c}`);
    lines.push(mode === "ask" ? "  Each paid band is entered only after your /fl-resume <runId> approve <nonce> (or the Settings button)."
      : "  Escalation mode auto: a paid band starts without asking, within the limits below.");
    lines.push(`limits: stages ${this.limits.maxStages}, attempts per stage ${this.limits.maxStageAttempts}, quality revisions ${this.limits.maxQualityRevisions}, paid sessions per run ${this.limits.maxPaidDispatches}, per UTC day ${this.limits.maxPaidDispatchesPerDay} (today ${this._paidToday()}), cost caps: run ${this.limits.maxRunCostUsd > 0 ? usd(this.limits.maxRunCostUsd) : "off"}, day ${this.limits.maxDailyCostUsd > 0 ? usd(this.limits.maxDailyCostUsd) : "off"}`);
    if (admission?.problems?.length) {
      lines.push("admission problems:");
      for (const p of admission.problems.slice(0, 12)) lines.push(`  - ${p.slice(0, 300)}`);
    }
    lines.push("No dollar estimate is given. Nothing was dispatched; run /fl-run again without --dry to execute.");
    return {
      title: `fl dry run ${run.runId}`,
      output: lines.join("\n"),
      metadata: { runId: run.runId, state: run.state, dry: true, strategy: run.strategy, paidDispatches: 0, costUsd: 0, costUnknown: false },
    };
  },

  _report(run, note) {
    this._persist(run);
    this._releaseWriter(run);
    const lines = [];
    lines.push(`FL-ORCHESTRATE run ${run.runId} - state: ${run.state}${note ? ` (${note})` : ""}`);
    lines.push(`mode: ${run.mode} | strategy: ${run.strategy ?? "n/a"}`);
    if (run.taskFromContext) lines.push(`task from context: the user's message was "${String(run.rawTask ?? "").slice(0, 120)}"; the run uses the task the coordinator confirmed from the conversation`);
    if (run.coordinatorWarning) lines.push(run.coordinatorWarning);
    const t = run.taskInfo;
    if (t && (t.kind || t.writes !== null || t.difficulty)) {
      lines.push(`task: kind ${t.kind ?? "?"}, changes files ${t.writes === null ? "?" : t.writes ? "yes" : "no"}, difficulty ${t.difficulty ?? "?"}${t.classifiedBy ? ` (classified by ${t.classifiedBy}${t.confidence !== null && t.confidence !== undefined ? `, confidence ${t.confidence}` : ""})` : ""}`);
    }
    if (run.writeNote) lines.push(run.writeNote);
    if (run.roleReport?.length) lines.push(...run.roleReport);
    const a = run.assessment ?? {};
    lines.push(a.mode === "direct" ? "assessment: skipped (--direct)" : `assessment: ${a.ok ? `ok (${a.mode}${a.cached ? ", cached" : ""}${a.fallbackUsed ? ", fallback_used" : ""})` : `unavailable (${a.code})`}`);
    if (run.stages.length) {
      lines.push("stages:");
      for (const s of run.stages) {
        const tier = bandOf(s);
        const bits = [`${s.id}`, `role=${s.role}`, s.agent ? `agent=${s.agent}` : "", s.lane ? `lane=${tier}/${Object.hasOwn(this.directCapabilities, s.lane) ? this._routeName(s.lane) : `${this.laneProviders[s.lane] ?? this.providerId}/${s.lane}`}` : "", `attempt=${s.attempt ?? 0}`];
        if (s.childID) bits.push(`child=${s.childID}`);
        lines.push(`  - ${bits.filter(Boolean).join(" ")} => ${s.status}${s.readOnlySubstitute ? " [read-only substitute]" : ""}`);
        if (s.reviewSkipped) lines.push(`      ${s.reviewSkipped}`);
        if (s.walkSkipped) lines.push(`      qa-explorer skipped: application not reachable (${s.walkSkipped})`);
        if (s.verificationSkipped) lines.push(`      ${s.verificationSkipped}`);
        if (s.startFallback) lines.push(`      Start was paid, ran on the free route instead: ${s.startFallback}${REVIEWER_ROLES.has(s.role) ? " (not independently reviewed by a paid model)" : ""}`);
        if (s.usage || s.childID) lines.push(`      ${cacheLine(s.usage)}`);
        for (const e of s.errors.slice(0, 3)) lines.push(`      ! ${e.slice(0, 300)}`);
      }
    }
    const result = resultSection(run);
    if (result.length) lines.push("", ...result);
    lines.push(`paid model sessions: ${run.paidDispatches ?? 0}/${this.limits.maxPaidDispatches} (session limit)`);
    if (run.stages.some((s) => s.usage)) lines.push(`cache total: ${cacheLine(run.stages.reduce((t, s) => addUsage(t, s.usage), null))}`);
    lines.push(`cost: ${run.costUnknown ? `${usd(run.costUsd)} known, some sessions unknown` : usd(run.costUsd ?? 0)}${this.limits.maxRunCostUsd > 0 ? ` (run cap ${usd(this.limits.maxRunCostUsd)}${this.limits.maxDailyCostUsd > 0 ? `, daily cap ${usd(this.limits.maxDailyCostUsd)}` : ""})` : this.limits.maxDailyCostUsd > 0 ? ` (daily cap ${usd(this.limits.maxDailyCostUsd)})` : " (no USD cap)"}`);
    const requests = run.stages.filter((s) => s.escalation);
    if (requests.length) {
      lines.push("");
      lines.push("## Paid escalation - waiting for YOUR decision (nothing paid has been dispatched for these stages)");
      for (const s of requests) {
        const e = s.escalation;
        lines.push([
          `- stage ${s.id} (role ${s.role}): band ${e.fromBand ?? "start"} -> ${e.toBand} - ${e.reason}`,
          `  route: ${e.route?.providerID ?? "?"}/${e.route?.model ?? "?"}${e.route?.lane && !Object.hasOwn(this.directCapabilities, e.route.lane) ? ` (lane ${e.route.lane})` : ""}${e.route?.variant ? `, variant ${e.route.variant}` : ""}`,
          `  approve: /fl-resume ${run.runId} approve ${e.nonce}`,
          `  deny:    /fl-resume ${run.runId} deny ${e.nonce}`,
          "  Only your own /fl-resume command (or the Approve/Deny buttons in the runs panel) counts; the assistant cannot approve for you.",
        ].join("\n"));
      }
    }
    if (run.state === "awaiting_answer" && run.questions?.length) {
      const asked = run.questions.map((q) => ({
        question: `${q.question} ${roundMarker(run)}`, header: q.header,
        options: [...(q.recommended ? q.options.filter((o) => o.label === q.recommended).map((o) => ({ ...o, label: `${o.label} (Recommended)` })) : []),
          ...q.options.filter((o) => o.label !== q.recommended)],
      }));
      lines.push("");
      lines.push("## AWAITING_ANSWER - waiting for YOUR answer (nothing further runs until then)");
      lines.push(`Call the native question tool ONCE with exactly this JSON as its "questions" argument, then call fl_orchestrate with op="answer" and runId="${run.runId}". Do not answer for the user and do not pass answers as arguments.`);
      lines.push(JSON.stringify(asked));
      lines.push("The user can also answer by typing a plain message here (free text applies to all open questions). An answer never approves or denies anything paid.");
    }
    const assumptions = (run.answers ?? []).filter((a) => a.source === "assumption");
    if (assumptions.length) {
      lines.push("");
      lines.push("## Assumptions taken without you (not confirmed by the user)");
      for (const a of assumptions) lines.push(`- ${String(a.question).slice(0, 200)} -> ${(a.answer ?? []).join("; ").slice(0, 300)} (${a.via === "recommended" ? "recommended option" : "no option given"})`);
    }
    const reviewed = run.stages.filter((s) => s.independence);
    if (reviewed.length) {
      lines.push("");
      lines.push("## Review independence");
      for (const s of reviewed) lines.push(`- stage ${s.id}: ${s.independence.mode} -> ${s.independence.outcome} (${this._routeName(s.independence.lane)})${s.independence.unverified?.length ? ` - unverified: ${s.independence.unverified.join("; ")}` : ""}`);
    }
    lines.push(...this._problemsSection(run));
    if (run.diagnostics.length) {
      lines.push("");
      lines.push("diagnostics:");
      for (const d of run.diagnostics.slice(0, 12)) lines.push(`  - ${d.slice(0, 300)}`);
    }
    if (run.state === "blocked") {
      lines.push("");
      lines.push("Next: native manual path - use the build or plan agent directly or re-run /fl-run after the assessment endpoint is available.");
    }
    const again = this._continueLines(run);
    if (again) lines.push(...again);
    if (run.state === "cancelled") {
      lines.push("");
      lines.push("Cancelled. Stop was requested for active child sessions. An unconfirmed child keeps the workspace write slot held.");
    }
    return {
      title: `fl run ${run.runId} [${run.state}]`,
      output: lines.join("\n"),
      metadata: { runId: run.runId, state: run.state, ...(run.state === "awaiting_answer" ? { questions: run.questions ?? [] } : {}), strategy: run.strategy, paidDispatches: run.paidDispatches ?? 0, costUsd: run.costUsd ?? 0, costUnknown: run.costUnknown === true },
    };
  },
};
