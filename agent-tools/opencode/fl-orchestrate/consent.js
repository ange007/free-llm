// fl-orchestrate / consent.js
// Paid-escalation consent: the GUI approve/deny entry points, the recovery of a stored run, the workspace-changed decisions and the decision itself.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { TERMINAL } from "./run-store.js";
import { sameExecutionConfig } from "./contracts.js";
import { bandOf, isPaidBand } from "./paid-policy.js";
import { workspaceFingerprint } from "./workspace-state.js";
import { EXEC_ROLES } from "./roles.js";
import { briefFileError, readBriefFile } from "./brief-file.js";

export const consentMethods = {
  // GUI consent entry points [P1-6]: the Approve/Deny buttons of the runs panel. A GUI click is the user's own
  // action, so it is as authoritative as the `/fl-resume` envelope; the nonce still has to match one open
  // escalation of this run and stage.
  approveEscalation(runId, { stageId, nonce } = {}) { return this._guiDecision(runId, "approve", stageId, nonce); },

  denyEscalation(runId, { stageId, nonce } = {}) { return this._guiDecision(runId, "deny", stageId, nonce); },

  async _guiDecision(runId, action, stageId, nonce) {
    if (typeof runId !== "string" || typeof stageId !== "string" || typeof nonce !== "string") return { ok: false, error: "runId, stageId and nonce are required" };
    const decision = { action, nonce, stageId };
    if (this.store) return this.recover(runId, undefined, false, decision);
    this._loadStored();
    const run = [...this.runs.values()].find((r) => r.runId === runId);
    if (!run) return { ok: false, error: "Run not found in this workspace" };
    return this._decideAndRun(run, decision);
  },

  async _decideAndRun(run, decision) {
    this.activeRuns++;
    try {
      const out = await this._decide(run, decision);
      return { ok: out.ok, state: run.state, note: out.note, error: out.ok ? undefined : out.note };
    } finally { this.activeRuns--; this._releaseWriter(run); }
  },

  // `consent` is the decision parsed from the user's envelope: recover() only uses it to judge a changed workspace
  // (the decision itself is applied later by resume()); `decision` (GUI) is applied here.
  // A recovery that cannot proceed is a problem worth keeping; the work itself is _recoverRun.
  async recover(runId, ctx, cancel = false, decision = null, consent = null, answer = null) {
    const result = await this._recoverRun(runId, ctx, cancel, decision, consent, answer);
    // A run another process (or this one) already executes is not a failure: the loser of a race just stops.
    if (result && result.ok === false && typeof result.error === "string" && !cancel && result.code !== "LOCK_HELD") {
      const run = [...this.runs.values()].find((r) => r.runId === runId) ?? null;
      this._problem(run, null, { kind: "recover", code: "RECOVER_FAILED", message: result.error });
    }
    return result;
  },

  async _recoverRun(runId, ctx, cancel = false, decision = null, consent = null, answer = null) {
    this._loadStored();
    const run = [...this.runs.values()].find((r) => r.runId === runId);
    if (!run || (ctx && ctx.sessionID !== run.parentSessionID)) return { ok: false, error: "Run not found in this chat/workspace" };
    if (!this.store || this._executing.has(run.parentSessionID)) return { ok: false, code: "LOCK_HELD", error: "Run is already executing" };
    const key = `${this.workspace}|${run.parentSessionID}`;
    const owner = this.store.owner("run", key);
    if (owner && (!owner.alive && this.store.reclaim("run", key, owner.nonce))) {
      // A dead coordinator is not evidence that its native children stopped.
    }
    const claim = this.store.acquire("run", key, run.runId);
    if (!claim) return { ok: false, code: "LOCK_HELD", error: "Another process owns this chat; finish/cancel it there" };
    this._executing.add(run.parentSessionID);
    this.activeRuns++;
    try {
      const ids = [...new Set([...(run._unconfirmed ?? []), ...run.activeChildren.keys(),
        ...run.stages.filter((s) => s.status === "running").map((s) => s.childID).filter(Boolean)])];
      for (const id of ids) {
        const confirmed = this.v2.session.confirmStopped
          ? await this.v2.session.confirmStopped({ sessionID: id }) : await this._abortChild(id);
        if (!confirmed) return { ok: false, error: "Child termination is unconfirmed; workspace lock retained" };
      }
      run.activeChildren.clear();
      run._unconfirmed = [];
      run.activeChildIds = [];
      // A paid session that was running or unverified when the coordinator died (or is cancelled here) was never
      // settled: its cost is unknown, not 0, so a cap fails closed for later paid dispatches.
      for (const s of run.stages) if ((s.uncertainDispatch || s.status === "running") && isPaidBand(bandOf(s))) this._markPaidCostUnknown(run, s);
      const mutationOwner = this.store.owner("mutation", this.workspace);
      // Cancel is the user's way out of an unverified creation: it repeats nothing and releases the lock below.
      if (!cancel && run.stages.some((s) => s.uncertainDispatch)) return { ok: false, error: "A session creation response was lost; inspect native sessions before releasing the workspace lock. No dispatch was repeated. Cancel the run to release the workspace lock." };
      if (mutationOwner?.owner === run.runId && !this._mutationTokens.has(run.runId)) {
        // Holding the parent claim excludes the previous coordinator. Every
        // recorded child was confirmed stopped above, including orphaned ones.
        if (!this.store.reclaim("mutation", this.workspace, mutationOwner.nonce, { reconciled: true })) return { ok: false, error: "Could not reconcile workspace lock" };
      }
      if (cancel) {
        if (run.stages.some((s) => s.uncertainDispatch)) {
          for (const s of run.stages) s.uncertainDispatch = false;
          run.diagnostics.push("cancelled with an unverified session creation: a native child session may exist; inspect the native sessions. Nothing was repeated.");
        }
        run.state = "cancelled"; run._cancelRequested = true; run.updatedAt = this.now();
        this._persist(run); this._releaseWriter(run);
        return { ok: true };
      }
      if (run.briefFile) {
        // The @spec fingerprint is bound to the specification the plan was built from: a changed (or missing) file is a
        // different task, so the saved plan is refused instead of replayed. Waiting does not change the refusal, so the
        // auto-resume treats it as permanent (resume-locks.js); a /fl-resume re-checks the file on every try.
        try {
          readBriefFile(this.workspace, run.briefFile.path, run.briefFile.sha256);
        } catch (error) {
          const detail = briefFileError(error);
          const message = `the @spec file no longer matches the run's fingerprint (${detail}): the saved plan was built on the old specification, so nothing was replayed. Start a new /fl-run.`;
          run.diagnostics.push(message);
          run.updatedAt = this.now();
          return ctx ? this._report(run, message) : { ok: false, code: "SPEC_CHANGED", state: run.state, error: message };
        }
      }
      if (!sameExecutionConfig(run.executionConfig, this._executionConfig())) {
        // A run that waits for the user (consent, answers) is never stranded by a settings change: a denial, answers and a
        // plain resume continue under the CURRENT settings. Only an APPROVAL given under other settings is refused (the
        // consent was bound to the old band rules); the user can still deny it.
        const waiting = run.state === "awaiting_escalation" || run.state === "awaiting_answer";
        const approving = (decision ?? consent)?.action === "approve";
        if (!waiting || approving) {
          return { ok: false, code: "SETTINGS_CHANGED", error: "Routing/settings changed; start a new explicit run instead of replaying the saved plan" + (waiting ? " (a paid approval given under other settings is not applied; deny it or cancel the run)" : "") };
        }
        run.diagnostics.push("settings changed while the run was waiting: it continues under the current settings");
        run.executionConfig = this._executionConfig();
      }
      if (run.stages.some((s) => s.uncertainDispatch || s.status === "running")) {
        run.state = "blocked";
        run.diagnostics.push("Interrupted dispatch was stopped but its final result is unverified. Inspect the child session and changes, then start a new explicit task; it was not replayed.");
        run.updatedAt = this.now(); this._persist(run); this._releaseWriter(run);
        return { ok: false, code: "UNVERIFIED_DISPATCH", error: run.diagnostics.at(-1) };
      }
      const fingerprint = workspaceFingerprint(this.worktree);
      if (run.workspaceBusy && fingerprint && fingerprint !== run.checkpointFingerprint) {
        if (run.stages.every((s) => s.status === "pending")) {
          // The run never started a stage (it only waited for the write lock): there is no saved result that depends on the old tree, and
          // the lock wait itself takes the checkpoint of a run that has not started (see _executePlan). Another run changed the tree.
          run.checkpointFingerprint = fingerprint;
          run.diagnostics.push("workspace changed while this run waited for the write lock; no stage had started, so the run continues on the current tree");
        } else if (run.lockWaitTreeChanged && ctx) {
          // The run was stopped before it wrote anything more because the tree changed during the lock wait; the user typed /fl-resume
          // after reading that, which is the decision to go on from the current tree.
          run.checkpointFingerprint = fingerprint;
          run.diagnostics.push("workspace changes made during the lock wait were accepted by /fl-resume; the run continues on the current tree");
        }
      }
      if (!fingerprint || fingerprint !== run.checkpointFingerprint) {
        // A consent wait must stay answerable after an edit: deny dispatches nothing, an approve is safe for a
        // read-only stage; an approve of a write stage is withdrawn so the run ends instead of hanging.
        const verdict = run.state === "awaiting_answer" ? this._changedWorkspaceAnswer(run) : this._changedWorkspaceDecision(run, decision ?? consent);
        if (verdict === "withdrawn") {
          const message = run.diagnostics.at(-1);
          return ctx ? this._report(run, message) : { ok: false, code: "WITHDRAWN", state: run.state, error: message };
        }
        if (verdict !== "apply") return { ok: false, code: "WORKSPACE_CHANGED", error: "Workspace changed or cannot be verified; saved results cannot be resumed automatically" };
      }
      run._restored = false;
      if (run.state === "awaiting_answer") {
        // The wait survives a restart; answers come from the question tool part or a plain message in the original chat.
        if (!ctx) return { ok: true, state: run.state, waiting: true };
        return await this._answerRun(ctx, run, answer?.text ?? null);
      }
      if (decision && run.stages.some((s) => s.escalation)) return await this._decideAndRun(run, decision);
      if (run.state === "awaiting_escalation") {
        // A restart restores the wait; nothing is dispatched until the user decides (GUI or /fl-resume).
        if (!ctx) return { ok: true, state: run.state, waiting: true };
        return await this.resume(ctx, { op: "resume", runId, resolvedRunId: runId });
      }
      if (TERMINAL.has(run.state) && !run.workspaceBusy) return { ok: false, code: "TERMINAL", error: "Run is terminal; no actions replayed" };
      // The lock wait ends here: it was a pause of the run clock, and the run is no longer waiting for a tree it must re-verify.
      this._endPause(run);
      run.workspaceBusy = false;
      run.lockWaitTreeChanged = false;
      run.state = "running";
      run.updatedAt = this.now();
      try {
        await this._executePlan(run);
      } catch (e) {
        // A thrown error must end the run: a run left in `running` would keep the workspace write lock for ever.
        run.state = "failed";
        run.diagnostics.push(`runner error: ${String(e?.message ?? e).slice(0, 300)}`);
        this._problem(run, null, { kind: "runner_error", code: "RUNNER_ERROR", message: `runner error: ${String(e?.message ?? e)}` });
      }
      return ctx ? this._report(run, "recovered from a verified checkpoint") : { ok: true, state: run.state };
    } finally {
      this._persist(run); this._releaseWriter(run);
      this.activeRuns--; this._executing.delete(run.parentSessionID); this.store.release(claim);
    }
  },

  // Consent decision while the workspace fingerprint no longer matches. Returns "apply" (go on and let the normal
  // decision path handle it), "withdrawn" (write-stage approve: request withdrawn, stage and run blocked) or null.
  _changedWorkspaceDecision(run, decision) {
    if (!decision || run.state !== "awaiting_escalation") return null;
    const stage = run.stages.find((s) => s.escalation && s.escalation.nonce === decision.nonce && (decision.stageId === undefined || s.id === decision.stageId));
    if (!stage) return "apply"; // no match: the decision path refuses it and changes nothing
    if (decision.action !== "approve" && decision.action !== "deny") return null;
    // A run that writes or runs checks must not continue on a tree that changed under it (the fingerprint rule that
    // guards every resume): the decision is recorded and the run ends. A read-only run continues - it changes nothing.
    const touchesTree = run.mode === "write" || run.stages.some((s) => EXEC_ROLES.has(s.role));
    if (!touchesTree) return "apply";
    const escalation = stage.escalation;
    delete stage.escalation;
    const denied = decision.action === "deny";
    (stage.escalationHistory ??= []).push({ ...escalation, decision: denied ? "denied_workspace_changed" : "withdrawn_workspace_changed", decidedAt: this.now() });
    this._blockStage(run, stage, denied
      ? "user declined paid escalation; the workspace changed while waiting, so the run ends here. Start a new run (/fl-run) for the rest"
      : "workspace changed while waiting for consent; the approval was not applied. Start a new run (/fl-run) for this task");
    this._endPause(run);
    run.state = "blocked";
    run.updatedAt = this.now();
    return "withdrawn";
  },

  // A question wait on a tree that changed meanwhile: harmless before any stage ran or for a read-only run; a run that
  // writes or runs checks ends (same rule as a paid-consent wait).
  _changedWorkspaceAnswer(run) {
    const touchesTree = run.mode === "write" || run.stages.some((s) => EXEC_ROLES.has(s.role));
    if (!touchesTree || run.stages.every((s) => s.status === "pending")) return "apply";
    run.diagnostics.push("workspace changed while waiting for your answers; the run ends here. Start a new run (/fl-run) for this task");
    this._endPause(run);
    run.questions = [];
    run.state = "blocked";
    run.updatedAt = this.now();
    return "withdrawn";
  },

  // Applies ONE consent decision to the open escalation whose nonce matches. The caller has established that the
  // decision is the user's own (the /fl-resume envelope or a GUI click). One approval = one transition: the nonce
  // is consumed here, so a reused or foreign nonce finds nothing and is refused. Everything up to the consumption
  // is synchronous, so two simultaneous decisions cannot both win.
  async _decide(run, { action, nonce, stageId }) {
    const refuse = (note) => ({ ok: false, note });
    if (action !== "approve" && action !== "deny") return refuse("unknown decision; use approve <nonce> or deny <nonce>");
    if (typeof nonce !== "string" || !nonce) return refuse("a nonce is required");
    const find = () => run.stages.find((s) => s.escalation && s.escalation.nonce === nonce && (stageId === undefined || s.id === stageId));
    const NO_MATCH = "no open paid-escalation request matches this nonce (already used, withdrawn, or from another run); nothing was changed";
    if (!find()) return refuse(NO_MATCH);
    if (action === "approve" && this.refreshSnapshot) {
      // NEW-13: the capability cards are re-read before any paid dispatch. Fail closed: the request stays open.
      let fresh = null;
      try { fresh = await this.refreshSnapshot(); } catch { fresh = null; }
      if (!fresh?.snapshot) return refuse("the capability snapshot could not be refreshed; the approval was not applied and the request stays open - retry");
      this.snapshot = fresh.snapshot;
      if (fresh.lanes) this.lanes = { ...this.lanes, ...fresh.lanes };
    }
    const stage = find();
    if (!stage) return refuse(NO_MATCH);
    if (TERMINAL.has(run.state)) return refuse(`run is terminal (${run.state}); nothing was changed`);
    if (run.state === "running" || run.activeChildren.size) return refuse("run is still executing other stages or stopping a child; decide once it pauses");
    const escalation = stage.escalation;
    delete stage.escalation;
    const record = (decision) => (stage.escalationHistory ??= []).push({ ...escalation, decision, decidedAt: this.now() });
    let note;
    if (action === "deny") {
      record("denied");
      this._blockStage(run, stage, "user declined paid escalation");
      note = `declined: stage ${stage.id} is blocked, its dependants will not start; independent stages continue`;
    } else {
      // Re-validate at decision time: settings or the capability snapshot may have changed while waiting.
      const allowed = this._allowedBands(stage).includes(escalation.toBand);
      const plan = this._independencePlan(run, stage);
      let route = allowed ? this._selectLane(stage, this._checkedSnapshot(), null, escalation.toBand, plan ? { accept: this._independenceAccept(plan) } : {}) : null;
      if (!route && allowed && plan && plan.mode !== "strict") route = this._selectLane(stage, this._checkedSnapshot(), null, escalation.toBand);
      if (!route) {
        record("approved_but_unroutable");
        this._blockStage(run, stage, allowed
          ? `approved, but band ${escalation.toBand} has no admissible route in the refreshed capability snapshot` : `approved, but band ${escalation.toBand} is no longer allowed by role bands or Paid models`);
        note = `approved, but stage ${stage.id} is blocked: ${stage.errors.at(-1)}`;
      } else {
        record("approved");
        stage.approvedBands = [...(stage.approvedBands ?? []), escalation.toBand];
        stage.band = escalation.toBand;
        stage.priceClass = "premium";
        stage.lane = route.lane;
        stage.status = "pending";
        run.diagnostics.push(`stage ${stage.id}: paid escalation to ${escalation.toBand} approved by the user`);
        note = `approved: stage ${stage.id} continues in band ${escalation.toBand}`;
      }
    }
    await this._continueRun(run);
    return { ok: true, note };
  },
};
