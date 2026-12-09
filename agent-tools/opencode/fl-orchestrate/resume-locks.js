// fl-orchestrate / resume-locks.js
// /fl-resume target resolution (no id, id prefix, the exact command in every report), the automatic resume of a run that only
// waited for the workspace write lock, and the stale write-lock takeover. Installed on RunManager.prototype (see the end of
// runner.js), so `this` is the RunManager.

import { TERMINAL } from "./run-store.js";
import { ERR } from "./contracts.js";
import { EXEC_ROLES } from "./roles.js";
import { workspaceFingerprint } from "./workspace-state.js";

export const MIN_ID_PREFIX = 6;
// A lock whose run record says "terminal" is taken over only after this age: the holder releases it right after it saves the
// terminal state, so a younger one is not stale yet.
export const STALE_TERMINAL_OWNER_MS = 30_000;
const STALE_CHECK_EVERY_MS = 2000;
const SWEEP_AUTO_RESUME_EVERY_MS = 5000;
// An automatic resume that failed for a reason that may pass (a child not confirmed stopped yet, a busy store) is tried again after a
// growing wait, at most MAX_AUTO_RESUME_TRIES times in all; a refusal that cannot change by waiting (settings, tree, finished run) ends it at once.
export const MAX_AUTO_RESUME_TRIES = 3;
export const AUTO_RESUME_BACKOFF_MS = Object.freeze([0, 5_000, 20_000]); // wait before try n+1, indexed by the tries made so far
const PERMANENT_REFUSALS = new Set(["SETTINGS_CHANGED", "WORKSPACE_CHANGED", "WITHDRAWN", "TERMINAL", "UNVERIFIED_DISPATCH", "SPEC_CHANGED"]);

const oneLine = (text, max = 80) => String(text ?? "").replace(/\s+/g, " ").trim().slice(0, max);
const touchesTree = (run) => run.mode === "write" || run.stages.some((s) => EXEC_ROLES.has(s.role));
const hours = (ms) => (ms % 3600000 === 0 ? `${ms / 3600000} h` : `${Math.round(ms / 60000)} min`);

export const resumeLockMethods = {
  // -------------------------------------------------------------------------
  // /fl-resume: which run, and how the report tells the user to continue it
  // -------------------------------------------------------------------------

  // Can /fl-resume do something with this run? A run this process executes right now cannot be resumed.
  _resumable(run) {
    if (!run || run.workspace !== this.workspace || this._executing.has(run.parentSessionID)) return false;
    return !TERMINAL.has(run.state) || run.workspaceBusy === true || run._unconfirmed?.length > 0 || run.activeChildren?.size > 0;
  },

  // Why this run is not resumed automatically (sticky reason saved on the run), or null. A wait older than limits.lockWaitMaxMs is one.
  _autoResumeOffReason(run) {
    if (run.autoResume?.skip) return run.autoResume.skip;
    return this._lockWaitExpired(run) ? this._lockWaitExpiredText() : null;
  },

  _lockWaitExpired(run) {
    const since = run.workspaceBusySince ?? run.updatedAt;
    return Number.isFinite(since) && this.now() - since > this.limits.lockWaitMaxMs;
  },

  _lockWaitExpiredText() { return `it has waited for the workspace write lock for more than ${hours(this.limits.lockWaitMaxMs)} (limits.lockWaitMaxMs), so it is not resumed automatically`; },

  // The report's "continue" block: the exact command the user types. Null when the run is not in a state /fl-resume can continue.
  _continueLines(run) {
    const waitingLock = run.state === "blocked" && run.workspaceBusy === true;
    const states = new Set(["awaiting_answer", "awaiting_escalation", "interrupted", "queued"]);
    const recoverable = states.has(run.state) || waitingLock || (TERMINAL.has(run.state) && (run._unconfirmed?.length > 0 || run.activeChildren?.size > 0));
    if (!recoverable) return null;
    let why;
    if (waitingLock && run.lockWaitTreeChanged) {
      why = "stopped before it wrote anything more: the workspace changed while it waited for the write lock, after some of its stages had passed. Check the changes first; /fl-resume then continues from the current tree";
    } else if (waitingLock) {
      const off = this._autoResumeOffReason(run);
      why = off ? `waiting for the workspace write lock; automatic resume is off for this run: ${off}. Continue it yourself once the other run is finished`
        : `waiting for the workspace write lock${this.limits.autoResumeOnFreeLock ? "; it resumes by itself when the lock is free, or" : ";"} continue it yourself once the other run is finished`;
    } else {
      why = run.state === "awaiting_answer" ? "waiting for your answer" : run.state === "awaiting_escalation" ? "waiting for your decision (the approve and deny lines are above)"
        : "it can be continued";
    }
    return ["", "## Continue", `Run ${run.runId}: ${why}.`, "Type exactly this command:", `/fl-resume ${run.runId}`];
  },

  _workspaceRuns() { return [...this.runs.values()].filter((r) => r.workspace === this.workspace); },

  _runLine(n, run) {
    return [`${n}. ${run.runId} | state ${run.state}${run.workspaceBusy ? " (waiting for the workspace write lock)" : ""} | updated ${new Date(run.updatedAt ?? 0).toISOString()} | task: ${oneLine(run.task) || "?"}`,
      `   /fl-resume ${run.runId}`];
  },

  _resumeListReport(headline, runs, ctx, code, footer = []) {
    const lines = [`FL-ORCHESTRATE RESUME: ${headline}`, ""];
    runs.forEach((run, i) => lines.push(...this._runLine(i + 1, run, ctx)));
    lines.push("", "Type the exact command of the run you want (the id may be shortened to a unique prefix of at least 6 characters).", ...footer);
    return { title: "fl_orchestrate", output: lines.join("\n"), metadata: { code, runs: runs.map((r) => ({ runId: r.runId, state: r.state })) } };
  },

  // The run a /fl-resume envelope names. Returns { run } or { report } (a finished answer for the user: refusal, list, none).
  // An explicit id is the full id or a unique prefix of at least MIN_ID_PREFIX characters. No id: the only resumable run of THIS chat;
  // several of this chat -> a numbered list, nothing resumed; runs of other chats are only counted. With nothing resumable in this
  // chat the latest run of this chat is shown (its report). approve/deny never reach here with an id guessed for them: without an
  // id they are refused (consent names the run).
  _pickResumeTarget(ctx, envelope) {
    if (envelope.decisionWithoutId) {
      return { report: this._refusal(ERR.OUT_OF_SCOPE, `${envelope.decisionWithoutId} needs the run id: type /fl-resume <run-id> ${envelope.decisionWithoutId} <nonce> (the id and the nonce are in the run report). Nothing was changed.`, {}) };
    }
    const runs = this._workspaceRuns();
    const id = envelope.runId;
    if (id) {
      const exact = runs.find((r) => r.runId === id);
      if (exact) return { run: exact };
      if (envelope.decision && runs.some((r) => r.runId.startsWith(id))) {
        return { report: this._refusal(ERR.OUT_OF_SCOPE, `${envelope.decision.action} needs the full run id, not a prefix: type /fl-resume <full-run-id> ${envelope.decision.action} <nonce> as printed in the run report. Nothing was changed.`, {}) };
      }
      if (id.length >= MIN_ID_PREFIX) {
        const matches = runs.filter((r) => r.runId.startsWith(id));
        if (matches.length === 1) return { run: matches[0] };
        if (matches.length > 1) {
          return { report: this._resumeListReport(`the run id prefix "${id}" matches ${matches.length} runs; type the full id of one of them`, matches.slice(0, 10), ctx, "AMBIGUOUS_RUN_ID") };
        }
      } else if (runs.some((r) => r.runId.startsWith(id))) {
        return { report: this._refusal(ERR.OUT_OF_SCOPE, `the run id "${id}" is too short: give the full id or a prefix of at least ${MIN_ID_PREFIX} characters. /fl-resume alone lists the runs that can be resumed`, {}) };
      }
      return { report: this._refusal(ERR.OUT_OF_SCOPE, `unknown run id "${id}" in this workspace. /fl-resume alone lists the runs that can be resumed`, {}) };
    }
    const byUpdated = (a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0);
    const candidates = runs.filter((r) => this._resumable(r)).sort(byUpdated);
    const mine = candidates.filter((r) => r.parentSessionID === ctx.sessionID);
    const others = candidates.length - mine.length;
    const othersLine = others ? `${others} resumable run${others > 1 ? "s" : ""} of other chats in this workspace: use /fl-resume <run-id> in that chat (the id is in that chat's report).` : "";
    if (mine.length === 1) return { run: mine[0] };
    if (mine.length > 1) {
      return { report: this._resumeListReport(`${mine.length} runs of this chat can be resumed; nothing was resumed`, mine.slice(0, 10), ctx, "SEVERAL_RESUMABLE_RUNS", othersLine ? ["", othersLine] : []) };
    }
    const last = runs.filter((r) => r.parentSessionID === ctx.sessionID).sort(byUpdated)[0];
    // A finished run of this chat (for example one resumed automatically while nobody watched): its stored report is the answer.
    if (last) return { run: last, note: othersLine ? `; ${othersLine}` : "" };
    return { report: { title: "fl_orchestrate", output: [
      others ? "FL-ORCHESTRATE RESUME: no run of this chat can be resumed." : "FL-ORCHESTRATE RESUME: no run in this workspace can be resumed (nothing is waiting, blocked on the workspace lock, or interrupted).",
      ...(othersLine ? [othersLine] : []),
      "Start a new one with /fl-run <task>.",
    ].join("\n"), metadata: { code: "NO_RESUMABLE_RUN", runs: [] } } };
  },

  // -------------------------------------------------------------------------
  // Automatic resume of a run that waited only for the workspace write lock
  // -------------------------------------------------------------------------

  // Called when this process released the workspace write lock, and by the sweeper. Never throws; runs after the current call.
  _scheduleAutoResume(reason) {
    if (!this.store || this._disposed || !this.limits.autoResumeOnFreeLock || this._autoResumeTimer) return;
    this._autoResumeTimer = setTimeout(() => {
      this._autoResumeTimer = null;
      void this._autoResumeLockWaiters(reason).catch(() => {});
    }, 0);
    this._autoResumeTimer.unref?.();
  },

  // Plugin start: lock-waiting runs whose lock is free now are resumed (a stale lock of a dead process is cleared first).
  async startupRecovery() {
    try { await this._autoResumeLockWaiters("plugin start", { onStart: true }); } catch { /* recovery is best effort */ }
  },

  // May this run be tried by an automatic resume now? A run blocked ONLY because the write lock was busy (state blocked + workspaceBusy;
  // never one waiting for answers or consent, never a cancelled one, never one that stopped on a changed tree), not given up on, and
  // past the backoff of its last failed try. Synchronous: the sweeper uses it to decide whether anything is worth a look.
  _autoResumeEligible(run, t = this.now()) {
    if (!(run.state === "blocked" && run.workspaceBusy === true) || run._cancelRequested || run.lockWaitTreeChanged) return false;
    if (run.activeChildren?.size || run._unconfirmed?.length || run.stages.some((s) => s.uncertainDispatch) || this._executing.has(run.parentSessionID)) return false;
    const a = run.autoResume;
    if (a?.skip) return false;
    if (a?.tries >= MAX_AUTO_RESUME_TRIES) return false;
    if (a?.tries && t - (a.at ?? 0) < AUTO_RESUME_BACKOFF_MS[Math.min(a.tries, AUTO_RESUME_BACKOFF_MS.length - 1)]) return false;
    return true;
  },

  // The user's own retry or a stale wait: reasons not to resume this run by itself, decided without touching the tree.
  _autoSkipReason(run) {
    if (this._lockWaitExpired(run)) return this._lockWaitExpiredText();
    const newer = this._workspaceRuns().find((r) => r.runId !== run.runId && r.parentSessionID === run.parentSessionID && (r.startedAt ?? 0) > (run.startedAt ?? 0));
    if (newer) return `a newer run of the same chat (${newer.runId}) exists, so the task was probably started again`;
    return null;
  },

  // Has the tree changed since the run was planned, by anything but runs this plugin ran? A tree that equals what the run before this one
  // left behind (its endFingerprint) is not a change; an edit of the user, a different tool, or an unreadable tree is.
  _treeChangedSincePlanned(run) {
    const fp = workspaceFingerprint(this.worktree);
    if (!fp) return true;
    if (fp === run.checkpointFingerprint) return false;
    return !this._workspaceRuns().some((r) => r.runId !== run.runId && r.endFingerprint === fp && (r.updatedAt ?? 0) >= (run.startedAt ?? 0));
  },

  // Is the chat of this run known here: served by this process, or (when the host can tell) a session that exists? Without a host
  // lookup it is trusted: the run lock stays the arbiter between processes.
  async _chatKnown(sessionID) {
    if (this._seenChats?.has(sessionID)) return true;
    const session = this.v2?.session;
    if (typeof session?.get !== "function") return true;
    try {
      const res = await session.get({ sessionID });
      const data = res?.data ?? res;
      return !!data && !data.error;
    } catch { return false; }
  },

  // Remembers, once, why a run is left for the user's own /fl-resume.
  _autoSkip(run, reason) {
    run.autoResume = { tries: run.autoResume?.tries ?? 0, lastError: run.autoResume?.lastError ?? null, at: this.now(), skip: reason };
    run.diagnostics.push(`not resumed automatically: ${reason}; type /fl-resume ${run.runId} to continue it yourself`);
    this.log(`${run.runId} not resumed automatically: ${reason}`);
    this._persist(run);
  },

  // The oldest run of this workspace that is blocked ONLY because the write lock was busy is continued through the same recover() a
  // manual /fl-resume uses: it re-checks the child sessions, the saved settings and the workspace state, and takes the lock itself.
  // Not resumed by themselves: a run whose chat started the task again (a newer run), a write run whose tree changed since it was planned
  // (not by a run of this plugin), a wait older than limits.lockWaitMaxMs, a chat this host does not know.
  async _autoResumeLockWaiters(reason, { onStart = false } = {}) {
    if (!this.store || this._disposed || !this.limits.autoResumeOnFreeLock || this._autoResuming) return null;
    this._autoResuming = true;
    let run = null;
    try {
      this._loadStored();
      const t = this.now();
      let waiting = [];
      for (const r of this._workspaceRuns().filter((x) => this._autoResumeEligible(x, t)).sort((a, b) => (a.startedAt ?? 0) - (b.startedAt ?? 0))) {
        const why = this._autoSkipReason(r);
        if (why) this._autoSkip(r, why); else waiting.push(r);
      }
      if (!waiting.length) return null;
      const owner = this.store.owner("mutation", this.workspace);
      if (owner?.alive) return null; // held by a live run
      // A lock of a dead process is cleared first (recover() reconciles the run's own lock itself).
      if (owner && owner.owner !== waiting[0].runId && (!(await this._clearStaleMutation(waiting[0])) || this.store.owner("mutation", this.workspace))) return null;
      // The lock is free: now the checks that need a quiet tree.
      for (const r of waiting) {
        if (touchesTree(r) && this._treeChangedSincePlanned(r)) { this._autoSkip(r, "the workspace changed since this run was planned (not by a run of this plugin); check the changes first, /fl-resume adopts the current tree for a run that never started a stage"); continue; }
        if (!(await this._chatKnown(r.parentSessionID))) { this._autoSkip(r, "its chat is not known to this OpenCode (deleted, or another user's)"); continue; }
        run = r;
        break;
      }
    } finally { this._autoResuming = false; }
    if (!run) return null;
    const tries = (run.autoResume?.tries ?? 0) + 1;
    const stamp = this.now();
    run.autoResume = { tries, lastError: null, at: stamp };
    this._persist(run); // counted before it starts: a crash during the attempt does not give it more tries
    const result = await this.recover(run.runId, undefined, false, null, null, null);
    const cur = this._workspaceRuns().find((r) => r.runId === run.runId) ?? run;
    if (result?.code === "LOCK_HELD") { // another process or call got there first: not a failure, not a try
      cur.autoResume = { tries: tries - 1, lastError: null, at: stamp };
      this._persist(cur);
      return result;
    }
    if (result?.ok === false) {
      const permanent = PERMANENT_REFUSALS.has(result.code);
      const error = oneLine(result.error, 200);
      cur.autoResume = { tries, lastError: error, at: stamp };
      if (permanent) {
        // The refusal cannot change by waiting (a manual /fl-resume is refused for the same reason): the lock-wait flag is cleared, so
        // neither the sweeper nor the next plugin start tries again; recover() recorded the one problems entry.
        cur.workspaceBusy = false;
        cur.workspaceBusySince = undefined;
        cur.diagnostics.push(`auto-resume stopped, the run was not continued: ${error}`);
      } else if (tries >= MAX_AUTO_RESUME_TRIES) {
        cur.diagnostics.push(`auto-resume gave up after ${tries} tries (${error}); use /fl-resume ${cur.runId}`);
      } else {
        cur.diagnostics.push(`auto-resume did not continue the run (${error}); trying again later (try ${tries} of ${MAX_AUTO_RESUME_TRIES})`);
      }
      this._persist(cur);
      return result;
    }
    // recover() succeeded: only now is it "resumed automatically".
    if (cur.workspaceBusy === true) {
      cur.diagnostics.push("auto-resume: the workspace write lock was taken again before the run could start; it keeps waiting");
      this._persist(cur);
      return result;
    }
    const line = `auto-resumed: the workspace write lock is free again (${reason})`;
    cur.diagnostics.push(line);
    this._problem(cur, null, { kind: "lock", code: "AUTO_RESUMED", message: `run resumed automatically: the workspace write lock it waited for is free again (${reason}); it ended ${cur.state}` });
    this.log(`${cur.runId} ${line}`);
    this._persist(cur);
    this._toast(`Run ${cur.runId} was resumed automatically: the workspace is free again (state ${cur.state}). /fl-resume shows its report.`);
    return result;
  },

  // -------------------------------------------------------------------------
  // Stale workspace write lock (store lock `mutation`)
  // -------------------------------------------------------------------------

  // Takes the workspace write lock; a stale one is cleared first. Null when another live run really holds it.
  async _takeMutationLock(run) {
    let token = this.store.acquire("mutation", this.workspace, run.runId);
    if (token) return token;
    const t = this.now();
    if (run._staleCheckAt && t - run._staleCheckAt < STALE_CHECK_EVERY_MS) return null;
    run._staleCheckAt = t;
    if (await this._clearStaleMutation(run)) token = this.store.acquire("mutation", this.workspace, run.runId);
    return token ?? null;
  },

  _childIdsOf(run) {
    return [...new Set([...(run._unconfirmed ?? []), ...(run.activeChildIds ?? []), ...(run.activeChildren?.keys?.() ?? []),
      ...run.stages.filter((s) => s.status === "running").map((s) => s.childID)].filter(Boolean))];
  },

  // A lock is stale when (a) its owner process is gone and every child session of the owner run is confirmed stopped, or (b) the
  // owner run is terminal with no child session left (this process: released at once; another process: after
  // STALE_TERMINAL_OWNER_MS). A lock held by a live run, or by a run whose children cannot be confirmed stopped, is never touched:
  // that is the guard against two live writers on one tree. `run` (may be null) receives the diagnostic.
  async _clearStaleMutation(run) {
    const store = this.store;
    const owner = store.owner("mutation", this.workspace);
    if (!owner) return store.reapOrphan("mutation", this.workspace); // a lock folder whose holder died before it wrote the owner file
    if (run && owner.owner === run.runId) return false; // the run's own lock: recover() reconciles it
    this._loadStored();
    const holder = this._workspaceRuns().find((r) => r.runId === owner.owner) ?? null;
    let reason = null;
    if (holder && this._mutationTokens.has(holder.runId) && TERMINAL.has(holder.state)) {
      this._releaseWriter(holder);
      return !store.owner("mutation", this.workspace);
    }
    if (!owner.alive) {
      if (holder?.stages.some((s) => s.uncertainDispatch)) {
        if (run) run.diagnostics.push(`workspace write lock of ${owner.owner} (process gone) kept: a session creation of that run was never verified; cancel that run to release it`);
        return false;
      }
      for (const id of holder ? this._childIdsOf(holder) : []) {
        const confirmed = this.v2?.session?.confirmStopped ? await this.v2.session.confirmStopped({ sessionID: id }) : await this._abortChild(id);
        if (!confirmed) {
          if (run) run.diagnostics.push(`workspace write lock of ${owner.owner} (process gone) kept: its child session ${id} is not confirmed stopped`);
          return false;
        }
      }
      reason = `its process (pid ${owner.pid}) no longer exists`;
    } else if (holder && TERMINAL.has(holder.state) && !this._childIdsOf(holder).length && !holder.stages.some((s) => s.uncertainDispatch)
      && this.now() - (holder.updatedAt ?? 0) > STALE_TERMINAL_OWNER_MS) {
      reason = `its run is ${holder.state} and no child session is left`;
    }
    if (!reason) return false;
    if (!store.reclaim("mutation", this.workspace, owner.nonce, { reconciled: true })) return false;
    const message = `stale workspace write lock of run ${owner.owner} cleared: ${reason}`;
    if (run) run.diagnostics.push(message);
    this.log(message);
    this._problem(run ?? null, null, { kind: "lock", code: "STALE_LOCK_CLEARED", message });
    return true;
  },

  // The in-process writer slot of a run that is no longer a live writer (terminal / waiting, no child) is stale.
  _clearStaleWriter(holderId) {
    const holder = this._workspaceRuns().find((r) => r.runId === holderId);
    if (holder && !(TERMINAL.has(holder.state) || holder.state === "awaiting_answer" || holder.state === "awaiting_escalation")) return false;
    if (holder && (holder.activeChildren.size || holder._unconfirmed?.length)) return false;
    this.writers.delete(this.workspace);
    this._problem(holder ?? null, null, { kind: "lock", code: "STALE_LOCK_CLEARED", message: `stale in-process writer slot of run ${holderId} cleared: that run is ${holder ? holder.state : "unknown"} with no child session` });
    return true;
  },

  // Sweeper hook: lock waiters of this process whose lock is free again.
  _sweepAutoResume() {
    if (!this.limits.autoResumeOnFreeLock || !this.store) return;
    const t = this.now();
    if (this._autoResumeSweptAt && t - this._autoResumeSweptAt < SWEEP_AUTO_RESUME_EVERY_MS) return;
    this._autoResumeSweptAt = t;
    for (const r of this.runs.values()) {
      if (r.workspace === this.workspace && this._autoResumeEligible(r, t)) { this._scheduleAutoResume("lock released by another process"); return; }
    }
  },
};
