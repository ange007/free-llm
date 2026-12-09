// fl-orchestrate / plan-exec.js
// Plan-level execution: admission of every stage, the topological loop with its read-only pool and the single writer, one stage with its quality and fallback routing.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { TERMINAL, WAITING } from "./run-store.js";
import { stageCandidates } from "./routes.js";
import { BAND_ORDER, bandOf, isPaidBand } from "./paid-policy.js";
import { workspaceFingerprint } from "./workspace-state.js";
import { EXEC_ROLES, ROLE_AGENTS, TEST_WRITE_ROLES, WRITE_ROLES } from "./roles.js";
import { commandCovers } from "./verification.js";
import { ERR } from "./contracts.js";
import { sleep } from "./runner.js";

export const planExecMethods = {
  _admitAll(run) {
    this._syncRestrictive();
    const problems = [];
    const snap = this._checkedSnapshot();
    if (!snap.ok && run.stages.length > 0 && !Object.keys(this.directCapabilities).length) {
      // No verified free capability data: do not dispatch anything managed.
      run.diagnostics.push(`capability snapshot unusable: ${snap.reason}`);
      this._problem(run, null, { kind: "capability", code: ERR.CAPABILITY_UNVERIFIED, message: `capability snapshot unusable: ${snap.reason}` });
    }
    for (const s of run.stages) {
      const agent = ROLE_AGENTS[s.role];
      s.agent = agent ?? null;
      s.qualityFailures ??= {};
      s.approvedBands ??= [];
      if (!agent) {
        problems.push(`stage ${s.id}: unknown role "${s.role}"`);
        s.status = "skipped";
        continue;
      }
      const start = this._startBand(s);
      if (start.fallback) this._fallBackToFree(run, s, start.fallback);
      if (isPaidBand(start.band)) {
        s.startedPaid = true;
        const limitProblem = this._paidLimitProblem(run, start.band);
        const paid = limitProblem === null ? this._selectPaid(s, snap, this._allowedBands(s)) : null;
        let fallback = null;
        if (paid) {
          s.band = paid.band;
          s.lane = paid.lane;
          s.priceClass = "premium";
          const gate = this._requestBand(run, s, paid.band, null, `Start of role ${s.role} is paid`, paid);
          if (gate !== "blocked") continue;
          // The gate refused (limit or cap reached): undo its block and take the free route.
          fallback = s.errors.pop() ?? "the paid gate refused the stage";
          run.diagnostics.pop();
          s.status = "pending";
          delete s.band;
          s.priceClass = "free";
        } else fallback = this._paidStartProblem(run, s, limitProblem);
        s.startedPaid = false;
        this._fallBackToFree(run, s, fallback);
      }
      // Free is the default for ordinary stages and the fallback of a paid Start.
      const sel = this._selectLane(s, snap, null, "free", s.startFallback ? { search: true } : {}); // a paid Start that fell back may use any admissible free lane
      if (!sel) {
        s.status = "skipped";
        s.lane = null;
        const cards = { ...(snap?.ok ? snap.lanes : {}), ...this.directCapabilities };
        const tried = stageCandidates(this.routes, s, "free", cards).map((c) => `${this._routeName(c.lane)}: ${snap?.ok || Object.hasOwn(this.directCapabilities, c.lane) ? (this._laneProblem(s, snap, c.lane, "free") ?? "not admitted") : `capability snapshot unusable (${snap?.reason ?? "unknown"})`}`);
        const cause = tried.length ? `no free route can run it - ${tried.join("; ")}` : `no free route is configured for the role and the analyzer recommended no lane`;
        this._problem(run, s, { kind: "admission", code: "NO_ROUTE", message: `role "${s.role}": ${cause}` });
        problems.push(`stage ${s.id}: role "${s.role}": ${cause} - rejected, not silently substituted${s.startFallback ? `; its paid Start also failed: ${s.startFallback}` : ""}`);
        continue;
      }
      s.lane = sel.lane;
      s.band = "free";
      s.priceClass = "free";
    }
    return { ok: problems.length === 0, problems };
  },

  async _executePlan(run) {
    if (this.store && (run.mode === "write" || run.stages.some((s) => EXEC_ROLES.has(s.role)))) {
      if (!this._mutationTokens.has(run.runId)) {
        let token = await this._takeMutationLock(run);
        const waitingSince = this.now();
        const waited = !token;
        // Time spent waiting for the workspace write lock is paused time, like waiting for the user: it does not count against
        // runTimeoutMs (a run resumed after a long wait behind another run must not be cancelled at once).
        if (waited) this._startPause(run);
        while (!token && !run._cancelRequested && this.now() - waitingSince < this.limits.stageTimeoutMs) {
          if (run.state !== "queued") {
            run.state = "queued";
            run.diagnostics.push("Waiting for another managed write/check run in this workspace; other projects remain independent.");
            this._persist(run);
          }
          await sleep(250);
          token = await this._takeMutationLock(run);
        }
        if (run._cancelRequested) { if (token) this.store.release(token); return; }
        if (!token) {
          const stoppedAt = this.now();
          run.state = "blocked";
          run.updatedAt = stoppedAt; // the transition is a real update: a copy loaded while the run was "queued" must not mask it on the next load (the updatedAt tie-break in _loadStored)
          run.workspaceBusy = true;
          run.workspaceBusySince ??= stoppedAt; // the pause started above goes on until the run is resumed (see recover)
          run.diagnostics.push("Workspace is used by another managed write/check run; recover this pending run after it finishes.");
          this._problem(run, null, { kind: "lock", code: "WORKSPACE_BUSY", message: "Workspace is used by another managed write/check run: the write slot was not free within the stage timeout" });
          return;
        }
        if (waited) this._endPause(run);
        run.workspaceBusySince = undefined;
        // A run that already passed stages must not write on after another writer changed the tree while it queued for the lock: the
        // saved results were made on the old tree. It stops here; going on is the user's decision (/fl-resume accepts the new tree).
        if (waited && this.store && run.stages.some((stage) => stage.status !== "pending")) {
          const now = workspaceFingerprint(this.worktree);
          if (!now || now !== run.checkpointFingerprint) {
            this.store.release(token);
            const stoppedAt = this.now();
            run.state = "blocked";
            run.updatedAt = stoppedAt; // see the plain lock-timeout branch above: a loaded "queued" copy must not mask this state
            run.workspaceBusy = true;
            run.workspaceBusySince = stoppedAt;
            run.lockWaitTreeChanged = true;
            this._startPause(run);
            run.diagnostics.push("The workspace changed while this run waited for the write lock, after some stages had already passed; nothing more was written. Check the changes, then type /fl-resume " + run.runId + " to go on from the current tree, or start a new /fl-run.");
            this._problem(run, null, { kind: "lock", code: "TREE_CHANGED_DURING_LOCK_WAIT", message: "the workspace changed while the run waited for the write lock after stages had passed; the run was stopped before it wrote more" });
            return;
          }
        }
        this._mutationTokens.set(run.runId, token);
        run.state = "running";
        if (run.stages.every((stage) => stage.status === "pending")) run.checkpointFingerprint = workspaceFingerprint(this.worktree);
        this._persist(run);
      }
    }
    let byId = new Map(run.stages.map((s) => [s.id, s]));
    let order = run.order.filter((id) => byId.has(id));
    const isReadOnly = (s) => !WRITE_ROLES.has(s.role) && !EXEC_ROLES.has(s.role) && !(run.mode === "write" && TEST_WRITE_ROLES.has(s.role));
    const depFailed = (s) => (s.depends_on ?? []).find((d) => byId.get(d)?.status !== "passed");
    // A stage waiting for paid-escalation consent holds back its dependants (they are not skipped).
    const waitingOnConsent = (s, seen = new Set()) => (s.depends_on ?? []).some((d) => {
      const dep = byId.get(d);
      if (!dep || seen.has(d)) return false;
      seen.add(d);
      return dep.status === "pending" && (!!dep.escalation || waitingOnConsent(dep, seen));
    });
    let i = 0;
    while (i < order.length || run._rewind) {
      // Time spent waiting for the user (awaiting_escalation / awaiting_answer) does not count.
      if (this.now() - run.startedAt - (Number.isFinite(run.pausedMs) ? run.pausedMs : 0) > this.limits.runTimeoutMs) {
        await this._cancel(run, "run deadline exceeded"); return;
      }
      if (run._cancelRequested || TERMINAL.has(run.state) || run.state === "awaiting_answer") return;
      if (run._rewind) {
        // A reviewer finding sent an author stage (and its checks) back to pending: rescan from the start.
        run._rewind = false;
        byId = new Map(run.stages.map((s) => [s.id, s])); // a recut replaced a stage by smaller ones
        order = run.order.filter((id) => byId.has(id));
        i = 0;
        continue;
      }
      const s = byId.get(order[i]);
      if (!s || s.status !== "pending") {
        i++;
        continue;
      }
      if (s.escalation) {
        // Open consent request: this stage and (below) its dependents wait.
        i++;
        continue;
      }
      if (waitingOnConsent(s)) {
        i++;
        continue;
      }
      // Cascade: a dependency that never passed blocks the stage.
      const failedDep = depFailed(s);
      if (failedDep) {
        s.status = "skipped";
        run.diagnostics.push(`stage ${s.id}: skipped (dependency ${failedDep} did not pass)`);
        i++;
        continue;
      }
      // Batch consecutive ready read-only stages (all dependencies come earlier
      // in topological order, so anything not yet passed here is a skip case).
      const batch = [];
      while (i < order.length && batch.length < this.limits.parallelReadStages) {
        const s2 = byId.get(order[i]);
        if (!s2 || s2.status !== "pending" || s2.escalation || waitingOnConsent(s2)) {
          i++;
          continue;
        }
        if (depFailed(s2)) break; // handled next iteration (cascade)
        if (!isReadOnly(s2)) break;
        batch.push(s2);
        i++;
      }
      if (batch.length) {
        await this._pool(run, batch);
        continue;
      }
      // Write/exec stage: strictly sequential (one managed writer per workspace).
      await this._runStage(run, s);
      i++;
    }
    // Terminal state after the plan.
    if (!TERMINAL.has(run.state) && !run._cancelRequested && run.state !== "awaiting_answer") {
      const failed = run.stages.some((s) => s.status === "failed");
      const consent = run.stages.some((s) => s.escalation && s.status === "pending");
      const incomplete = run.stages.some((s) => s.status !== "passed");
      run.state = failed ? "failed" : consent ? "awaiting_escalation" : incomplete ? "blocked" : "done";
      if (WAITING.has(run.state)) this._startPause(run);
    }
    run.updatedAt = this.now();
  },

  async _pool(run, batch) {
    // At most parallelReadStages concurrent children.
    const active = new Set();
    let idx = 0;
    while (idx < batch.length || active.size) {
      while (idx < batch.length && active.size < this.limits.parallelReadStages) {
        const s = batch[idx++];
        const p = this._runStage(run, s).finally(() => active.delete(p));
        active.add(p);
      }
      if (active.size) await Promise.race([...active]);
      if (run._cancelRequested || TERMINAL.has(run.state) || run.state === "awaiting_answer") break;
    }
  },

  async _runStage(run, stage) {
    try { return await this._runStageInner(run, stage); }
    finally {
      if (this.store) run.checkpointFingerprint = workspaceFingerprint(this.worktree);
      this._persist(run);
    }
  },

  // P8-5: reason text when the model review of a trivial change may be skipped, else null. Conservative: every
  // condition must be proven from native evidence; anything unknown keeps the reviewer.
  _trivialReviewReason(run, stage) {
    if (!stage.requiredReview || stage.role !== "reviewer" || run.mode !== "write") return null;
    const cfg = { skip: true, maxChangedFiles: 2, maxChangedLines: 30, ...(this.config?.generation?.trivialReview ?? {}) };
    if (cfg.skip !== true) return null;
    const risk = run.analysis?.risk;
    if (run.strategy !== "direct" || !Number.isFinite(risk) || risk > 2 || run.recuts?.length) return null;
    // The plan's own commands are the proof: none (docs-only / no harness) or no plan verification keeps the reviewer.
    // The commands must come from the PLANNER: the implementer's own commands (self-named verification) never prove a trivial change.
    if (this._planVerification(run)?.source !== "planner") return null;
    const planCommands = this._planCommands(run);
    if (!planCommands.length || run.stages.some((s) => s.role === "tester" && s.verificationSkipped)) return null;
    const writes = run.stages.filter((s) => WRITE_ROLES.has(s.role));
    if (!writes.length || writes.some((s) => s.status !== "passed" || s.difficulty !== "light")) return null;
    const testers = run.stages.filter((s) => s.role === "tester" && s.status === "passed");
    const clean = (s) => (s.errors?.length ?? 0) === 0 && !s.revised && !s.carry && (s.attempt ?? 1) <= 1 &&
      Object.values(s.qualityFailures ?? {}).every((n) => !n) &&
      (s.result?.findings ?? []).every((f) => f?.severity !== "warning" && f?.severity !== "critical") &&
      (s.result?.unverified ?? []).length === 0;
    if (!testers.length || ![...writes, ...testers].every(clean)) return null;
    let files = 0;
    let lines = 0;
    const paths = new Set();
    for (const s of writes) {
      if (!s.diffStats || !Number.isFinite(s.diffStats.lines)) return null;
      lines += s.diffStats.lines;
      for (const p of s.verifiedChangedPaths ?? []) paths.add(p);
    }
    files = paths.size;
    if (!files || files > cfg.maxChangedFiles || lines > cfg.maxChangedLines) return null;
    // every configured test command has native exit-0 evidence, and no logged command failed
    const logs = testers.flatMap((s) => s.testLogs ?? []);
    // The skip needs the exact planned command (commandCovers); pipes, ;, &&, ||, and extra arguments never count.
    const covers = commandCovers;
    if (!logs.length || logs.some((l) => l.exit !== 0) || !planCommands.every((cmd) => logs.some((l) => l.exit === 0 && covers(cmd, String(l.command))))) return null;
    return `review skipped: trivial change (direct strategy, risk ${risk}, light stage, ${files} file${files === 1 ? "" : "s"} <= ${cfg.maxChangedFiles}, ${lines} changed lines <= ${cfg.maxChangedLines}, ${planCommands.length} plan test command${planCommands.length === 1 ? "" : "s"} passed with exit 0)`;
  },

  async _runStageInner(run, stage) {
    stage.updatedAt = this.now();
    const skipReason = this._trivialReviewReason(run, stage);
    if (skipReason) {
      stage.status = "passed";
      stage.reviewSkipped = skipReason;
      stage.result = { stageId: stage.id, status: "pass", summary: skipReason, evidence: [], findings: [], unverified: [] };
      run.diagnostics.push(`stage ${stage.id}: ${skipReason}`);
      this._persist(run);
      return;
    }
    const verificationSkip = this._verificationSkipReason(run, stage);
    if (verificationSkip) {
      stage.status = "passed";
      stage.verificationSkipped = verificationSkip;
      stage.result = { stageId: stage.id, status: "pass", summary: verificationSkip.slice(0, 300), evidence: [], findings: [], unverified: [] };
      run.diagnostics.push(`stage ${stage.id}: ${verificationSkip}`.slice(0, 400));
      this._persist(run);
      return;
    }
    const isWrite = (WRITE_ROLES.has(stage.role) || TEST_WRITE_ROLES.has(stage.role)) && run.mode === "write";
    if (isWrite) {
      let holder = this.writers.get(this.workspace);
      if (holder && holder !== run.runId && this._clearStaleWriter(holder)) holder = undefined;
      if (holder && holder !== run.runId) {
        stage.status = "failed";
        stage.errors.push(`write slot held by another run (${holder})`);
        run.diagnostics.push(`stage ${stage.id}: workspace write slot busy - no parallel managed writers`);
        return;
      }
      this.writers.set(this.workspace, run.runId);
    }
    stage.status = "running";
    run.updatedAt = this.now();
    this._persist(run);

    // implementer stages without write permission run read-only via fl-planner (spec 11 step 3).
    let effectiveRole = stage.role;
    let effectiveAgent = stage.agent;
    if (stage.role === "implementer" && !isWrite) {
      effectiveRole = "planner";
      effectiveAgent = ROLE_AGENTS.planner;
      stage.readOnlySubstitute = true;
    }

    stage.qualityFailures ??= {};
    stage.approvedBands ??= [];
    const ctx = { role: effectiveRole, agent: effectiveAgent, isWrite };
    // Read-only research scouts (parallel, free, narrow questions) feed the planning stage's handoff.
    if (this._researchApplies(run, stage)) await this._researchFanout(run, stage);
    if (run._cancelRequested) { stage.status = "skipped"; return; }
    // Band cascade (00-architecture 6): work in the current band; two quality failures there move to the next
    // allowed band, and any paid band is entered only through _requestBand (escalation.mode).
    let band = bandOf(stage);
    for (let hops = 0; hops <= BAND_ORDER.length; hops++) {
      const res = await this._runInBand(run, stage, band, ctx);
      if (res.fallbackBand) { band = res.fallbackBand; stage.status = "running"; continue; }
      if (!res.escalate) return;
      if (res.quality) {
        // Two quality failures on one route: the NEXT route of the same band (counter per route) while routes remain and
        // the per-stage cap allows; only then the next band through the normal gate.
        const step = this._nextQualityRoute(run, stage, band, res.reason);
        if (step.alt) { stage.status = "running"; hops--; continue; }
        if (step.note) {
          res.reason = `${res.reason}; ${step.note}`;
          run.diagnostics.push(`stage ${stage.id}: ${step.note}; moving up to the next band through the normal gate`.slice(0, 400));
        }
      }
      const plan = this._independencePlan(run, stage);
      const accept = res.independence || plan?.mode === "strict" ? this._independenceAccept(plan) : null;
      const next = this._nextBand(stage, band, accept, res.onlyBand ?? null);
      if (!next) {
        // P6-5: every allowed band is spent - the planner may recut the stage once into smaller ones (depth 1), else it blocks.
        if (res.quality && await this._recutStage(run, stage, res.reason)) return;
        this._blockStage(run, stage, `${res.reason}; no further allowed band with an admissible route (bands exhausted)`);
        return;
      }
      if (this._requestBand(run, stage, next.band, band, res.reason, next.route) !== "go") return;
      stage.band = next.band;
      stage.priceClass = isPaidBand(next.band) ? "premium" : "free";
      if (next.route) stage.lane = next.route.lane;
      band = next.band;
      stage.status = "running";
    }
    this._blockStage(run, stage, "band cascade did not settle");
  },

  // A route spent its quality budget (maxQualityRevisions + 1 failures). Records which route failed and why, and moves the
  // stage to the next admissible route of the same band when fewer than limits.maxFreeRoutesPerStage routes were tried in
  // it. Returns { alt } (stage.lane switched, the band's failure counter reset for the new route) or { note } (why the
  // band is left: no route left, or the cap reached).
  _nextQualityRoute(run, stage, band, reason) {
    const failed = stage.lane;
    const tried = ((stage.routesTried ??= {})[band] ??= []);
    if (failed && !tried.includes(failed)) tried.push(failed);
    const cap = this.limits.maxFreeRoutesPerStage;
    (stage.routeFailures ??= []).push({ band, route: this._routeName(failed), reason: String(reason ?? "").slice(0, 200) });
    run.diagnostics.push(`stage ${stage.id}: route "${this._routeName(failed)}" failed quality in band ${band}: ${String(reason ?? "").slice(0, 200)}`.slice(0, 400));
    const names = tried.map((lane) => this._routeName(lane)).join(", ");
    if (tried.length >= cap) return { note: `route cap reached (${tried.length} of ${cap} routes tried in band ${band}: ${names})` };
    const alt = this._selectLane(stage, this._checkedSnapshot(), null, band, { skip: tried });
    if (!alt) return { note: `no further route in band ${band} (tried: ${names})` };
    tried.push(alt.lane);
    stage.errors.push(`route "${this._routeName(failed)}" failed quality twice in band ${band}; trying route "${this._routeName(alt.lane)}" (${tried.length} of at most ${cap} in this band)`);
    run.diagnostics.push(`stage ${stage.id}: quality failed on "${this._routeName(failed)}"; next route of band ${band}: "${this._routeName(alt.lane)}"`.slice(0, 400));
    stage.lane = alt.lane;
    stage.qualityFailures[band] = 0;
    return { alt };
  },

  // The paid Start of a stage could not dispatch before any paid session was created: take its free route instead.
  // Returns { fallbackBand: "free" } (stage band and lane already switched) or null (no free route: the stage blocks).
  _dispatchFallback(run, stage, band, reason) {
    if (!stage.startedPaid || !isPaidBand(band) || (stage.paidDispatches ?? 0) > 0) return null;
    const sel = this._selectLane(stage, this._checkedSnapshot(), null, "free", { search: true });
    if (!sel) return null;
    stage.startedPaid = false;
    this._fallBackToFree(run, stage, reason, "dispatch");
    stage.band = "free";
    stage.priceClass = "free";
    stage.lane = sel.lane;
    return { fallbackBand: "free" };
  },
};
