// fl-orchestrate / admission.js
// Admission: the settings that may tighten a running manager, the write-plan completion, the capability snapshot and the lane selection with its independence rules.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { TERMINAL } from "./run-store.js";
import { normalizeModelFamily, searchLanes, stageCandidates } from "./routes.js";
import { restrictiveChanges } from "./paid-policy.js";
import { validateCapabilitySnapshot, laneCapability, effectiveEscalation } from "./contracts.js";
import { REVIEWER_ROLES, WRITE_ROLES } from "./roles.js";

// Conservative capability floor (spec 8.1): managed children are tool-using.
export const CAP_FLOOR = Object.freeze({ contextTokens: 8192, outputTokens: 2048, toolCall: true });
// Roles whose children need no tools (P2-10): the toolCall floor is dropped, context/output floors stay.
const TEXT_ONLY_ROLES = new Set(["reporter"]);
export const capFloorFor = (stage) => ({ ...CAP_FLOOR, toolCall: !TEXT_ONLY_ROLES.has(stage?.role) });

const PROBE_WRITE_KINDS = new Set(["research", "review", "plan"]);
const PROBE_WRITE_PURPOSE = Object.freeze({
  research: "Write only what confirms the research findings: tests or probe scripts that check the hypotheses, and the report file the task asks for. Do not change the project's production code. Writing nothing is fine when nothing needs confirming",
  review: "Write only what confirms the review findings: tests or probe scripts that show a defect, and the review report file when the task asks for one. Do not change the project's production code. Writing nothing is fine when nothing needs confirming",
  plan: "Write the plan file the task asks for and nothing else; do not change the project's production code. Writing nothing is fine when the plan was asked for in the answer only",
});

export const admissionMethods = {
  // -------------------------------------------------------------------------
  // Settings saved while this manager lives. Only what makes paid use STRICTER takes effect for the running manager,
  // before the next child dispatch: Paid models -> a lower mode (auto -> ask -> never), lower session limits
  // (maxPaidDispatches / maxPaidDispatchesPerDay), USD caps turned on or lowered, narrower paid roleBands (a paid band
  // left out of a role). Anything more permissive waits for the next run (the manager is re-created when idle).
  // In-flight children are never aborted. Returns the list of applied changes (also logged and noted on active runs).
  applyRestrictive(latest) {
    if (!latest || typeof latest !== "object") return [];
    const { applied, generation, limits } = restrictiveChanges(this.config, this.limits, latest);
    if (!applied.length) return applied;
    this.config = { ...this.config, generation };
    this.limits = limits;
    const note = `stricter settings applied before the next dispatch: ${applied.join("; ")}`;
    this.log(note);
    for (const run of this.runs.values()) {
      if (TERMINAL.has(run.state)) continue;
      run.diagnostics.push(note.slice(0, 400));
      // Tightening must not make a waiting run un-resumable: it continues (and can be denied or cancelled) under the new, stricter settings.
      run.executionConfig = this._executionConfig();
      this._persist(run);
    }
    return applied;
  },

  _syncRestrictive() {
    if (!this.liveSettings) return;
    try { this.applyRestrictive(this.liveSettings()); } catch { /* an unreadable profile changes nothing */ }
  },

  // A research, review or plan task the user said may change files (task.writes true, write mode) but whose plan has only
  // read-only stages gets one implementer stage after them. It writes only what confirms the findings: tests, probe
  // scripts, the report (research, review) or the plan file; it may also write nothing (optionalWrites). The read-only
  // stages stay read-only; the tester and the reviewer are added for it below like for any writing stage.
  _withProbeWriter(run, docCheck) {
    const kind = run.taskInfo?.kind;
    if (run.mode !== "write" || run.taskInfo?.writes !== true || !PROBE_WRITE_KINDS.has(kind)) return docCheck;
    if (docCheck.stages.some((stage) => WRITE_ROLES.has(stage.role))) return docCheck;
    const used = new Set(docCheck.stages.map((stage) => stage.id));
    let id = "fl-write-1";
    for (let n = 2; used.has(id); n++) id = `fl-write-${n}`;
    const wanted = new Set(docCheck.stages.flatMap((stage) => stage.depends_on ?? []));
    const leaves = docCheck.order.filter((sid) => !wanted.has(sid));
    const purpose = PROBE_WRITE_PURPOSE[kind];
    const writer = {
      id, role: "implementer", depends_on: leaves, recommended_lane: "code", model_tier: "free", required_capabilities: [],
      purpose, validation: "every file written is a test, a probe script or the requested report/plan file, and says what it confirms",
      escalation_conditions: [], autoAdded: true, optionalWrites: true,
    };
    return { ...docCheck, stages: [...docCheck.stages.map((stage) => ({ ...stage })), writer], order: [...docCheck.order, id] };
  },

  _completeWritePlan(run, assessed) {
    const { planned, late } = this._takeLateRoles(assessed);
    const docCheck = this._withProbeWriter(run, planned);
    const writes = docCheck.stages.filter((stage) => WRITE_ROLES.has(stage.role));
    if (run.mode !== "write" || !writes.length) { this._dropLateRoles(run, late); return docCheck; }

    const stages = docCheck.stages.map((stage) => ({ ...stage }));
    const order = [...docCheck.order];
    const byId = new Map(stages.map((stage) => [stage.id, stage]));
    const dependencies = new Map();
    for (const id of order) {
      const direct = byId.get(id).depends_on;
      dependencies.set(id, new Set(direct.flatMap((dep) => [dep, ...dependencies.get(dep)])));
    }

    const addVerification = (role, dependsOn, purpose) => {
      const existing = stages.find((stage) => stage.role === role &&
        dependsOn.every((id) => dependencies.get(stage.id).has(id)));
      if (existing) return existing;
      let index = 1;
      while (byId.has("fl-" + role + "-" + index)) index++;
      const stage = {
        id: "fl-" + role + "-" + index, role, depends_on: dependsOn,
        recommended_lane: "review", model_tier: "free", required_capabilities: [],
        purpose, validation: purpose, escalation_conditions: [], autoAdded: true,
      };
      stages.push(stage);
      byId.set(stage.id, stage);
      dependencies.set(stage.id, new Set(dependsOn.flatMap((id) => [id, ...dependencies.get(id)])));
      order.push(stage.id);
      return stage;
    };

    const finalWrites = writes.map((stage) => stage.id);
    const requiredBeforeReview = [...finalWrites];
    {
      // A tester the assessment already carries keeps its own validation. A write run whose assessment named none gets
      // one that takes its commands from the plan's verification at run time (planner, else implementer): the plan's
      // commands, or - when neither the assessment nor the plan said anything - discover and run, or report a reason.
      const tester = addVerification("tester", finalWrites, "Run the plan's verification commands for the final changes; if the plan names none, discover the project's checks or report why there are none");
      tester.requiredVerification = true;
      requiredBeforeReview.push(tester.id);
    }
    const reviewer = addVerification("reviewer", requiredBeforeReview, "Independently review the final changes");
    reviewer.requiredReview = true;
    // The roles of roles[] that judge the finished change come after the general reviewer, one after the other (a finding of one
    // sends the author a revision and everything after it runs again, so none runs beside another).
    const plan = { stages, order, byId, dependencies };
    let after = [...requiredBeforeReview, reviewer.id];
    for (const stage of late) {
      const placed = this._placeLate(stage, after, plan);
      after = [...after, placed.id];
    }
    return { order, stages };
  },

  _checkedSnapshot() {
    return validateCapabilitySnapshot(this.snapshot, {
      gatewayOrigin: this.config?.generation?.capabilityGatewayOrigin,
      maxAgeSec: this.capMaxAgeSec,
      nowMs: this.now(),
    });
  },

  // Admissible route for a stage in one band: free | included | priced (legacy "premium" = any paid band).
  // opts.skip: lane names to pass over; opts.minContext: only lanes with a larger guaranteed context.
  _selectLane(stage, snap, exclude = null, band = "free", opts = {}) {
    const cards = { ...(snap?.ok ? snap.lanes : {}), ...this.directCapabilities };
    const floor = capFloorFor(stage);
    const required = Array.isArray(stage.required_capabilities) ? stage.required_capabilities : [];
    const admit = (name) => {
      const model = Object.hasOwn(this.lanes, name) && this.lanes[name];
      if (!model) return null;
      const cap = laneCapability(Object.hasOwn(this.directCapabilities, name)
        ? { ok: true, lanes: this.directCapabilities } : snap, name, band);
      if (!cap.ok) return null;
      if (floor.toolCall && cap.lane.toolCall !== true) return null;
      if (!Number.isFinite(cap.lane.contextTokens) || cap.lane.contextTokens < floor.contextTokens) return null;
      if (!Number.isFinite(cap.lane.outputTokens) || cap.lane.outputTokens < floor.outputTokens) return null;
      if (opts.minContext !== undefined && !(cap.lane.contextTokens > opts.minContext)) return null;
      const capabilities = Array.isArray(cap.lane.capabilities) ? cap.lane.capabilities : [];
      if (!required.every((need) => capabilities.includes(need))) return null;
      if (opts.accept && !opts.accept({ lane: name, families: this._routeFamilies(name), served: this._routeServed(name) })) return null;
      return { lane: name, model };
    };
    for (const { lane: name } of stageCandidates(this.routes, stage, band, cards)) {
      if (typeof name !== "string" || name === exclude || opts.skip?.includes(name)) continue;
      if (opts.only !== undefined && name !== opts.only) continue; // dry-run probe of one candidate
      const route = admit(name);
      if (route) return route;
    }
    // P2-7: the named candidates did not satisfy the capabilities or the context asked for -> search the cards of
    // the SAME band among lanes the plugin knows (registered/accessible), deterministically.
    if (exclude === null && opts.only === undefined && snap?.ok && (required.length || opts.minContext !== undefined || opts.search === true)) {
      const known = (name) => Object.hasOwn(this.lanes, name) && Boolean(this.lanes[name]);
      for (const name of searchLanes(snap.lanes, known, band)) {
        if (opts.skip?.includes(name)) continue;
        const route = admit(name);
        if (route) return { ...route, source: "capability_search" };
      }
    }
    return null;
  },

  // What a route is called in reports and messages: provider/model for a direct model (never the internal alias such as
  // direct-route-included-planner), the lane name for a gateway lane.
  _routeName(lane) {
    if (typeof lane !== "string" || !lane) return "?";
    if (Object.hasOwn(this.directCapabilities, lane) && this.lanes[lane]) {
      const provider = this.laneProviders[lane];
      return provider ? `${provider}/${this.lanes[lane]}` : String(this.lanes[lane]);
    }
    return lane;
  },

  // Why one candidate lane cannot run a stage in a band, in words; null when it can. Mirrors the checks of _selectLane.
  _laneProblem(stage, snap, name, band) {
    if (!(Object.hasOwn(this.lanes, name) && this.lanes[name])) return "not registered (no model is configured for it)";
    const cap = laneCapability(Object.hasOwn(this.directCapabilities, name) ? { ok: true, lanes: this.directCapabilities } : snap, name, band);
    if (!cap.ok) return String(cap.reason).replace(`lane "${name}"`, "it").slice(0, 160);
    const floor = capFloorFor(stage);
    if (floor.toolCall && cap.lane.toolCall !== true) return "no verified tool support";
    if (!Number.isFinite(cap.lane.contextTokens) || cap.lane.contextTokens < floor.contextTokens) return `context ${cap.lane.contextTokens ?? "unknown"} is below the ${floor.contextTokens} minimum`;
    if (!Number.isFinite(cap.lane.outputTokens) || cap.lane.outputTokens < floor.outputTokens) return `output limit ${cap.lane.outputTokens ?? "unknown"} is below the ${floor.outputTokens} minimum`;
    const have = Array.isArray(cap.lane.capabilities) ? cap.lane.capabilities : [];
    const missing = (Array.isArray(stage.required_capabilities) ? stage.required_capabilities : []).filter((need) => !have.includes(need));
    return missing.length ? `lacks the required capability ${missing.join(", ")}` : null;
  },

  // Identity families of a lane's head-first chain [P2-8]: from the snapshot card, or for a direct OpenCode model
  // the normalized model id. null = unknown (old snapshot without `families`).
  _routeFamilies(lane) {
    const card = this.snapshot?.lanes && Object.hasOwn(this.snapshot.lanes, lane) ? this.snapshot.lanes[lane] : null;
    if (Array.isArray(card?.families) && card.families.length) return card.families.map((f) => String(f).trim().toLowerCase()).filter(Boolean);
    if (Object.hasOwn(this.directCapabilities, lane)) {
      const family = normalizeModelFamily(this.lanes[lane]);
      return family ? [family] : null;
    }
    return null;
  },

  // Concrete served-model key of a DIRECT route [P6-1] (the normalized model id actually sent); null for gateway lanes,
  // where the OpenCode modelID is only the lane alias.
  _routeServed(lane) {
    return Object.hasOwn(this.directCapabilities, lane) ? normalizeModelFamily(this.lanes[lane]) : null;
  },

  // Review independence plan [P2-8] for a reviewer stage after authoring stages, or null when nothing is checked.
  _independencePlan(run, stage) {
    if (!REVIEWER_ROLES.has(stage.role)) return null;
    const esc = effectiveEscalation(this.config);
    if (esc.independence === "context") return null;
    const byId = new Map(run.stages.map((s) => [s.id, s]));
    const ancestors = new Set();
    const walk = (s) => { for (const d of s.depends_on ?? []) if (!ancestors.has(d) && byId.has(d)) { ancestors.add(d); walk(byId.get(d)); } };
    walk(stage);
    const authors = run.stages.filter((s) => ancestors.has(s.id) && WRITE_ROLES.has(s.role) && s.routeFamilies !== undefined);
    if (!authors.length) return null;
    const strict = esc.independence === "strict" && (run.analysis?.risk ?? 0) >= esc.strictRiskAtLeast;
    // [P6-1] an author's served model counts only for a direct route that reported one; else its card families.
    const served = authors.map((s) => (s.routeDirect === true && s.servedModel?.modelID ? normalizeModelFamily(s.servedModel.modelID) : null));
    return { mode: strict ? "strict" : "heads", authors: authors.map((s) => s.routeFamilies), served };
  },

  // "ok" (known and independent) | "conflict" (shared head / family) | "unknown" (a family is not known).
  // With a concrete served model on both sides (direct routes) the served models are compared; otherwise the families.
  _independenceVerdict(plan, families, served = null) {
    const haveFamilies = Array.isArray(families) && families.length;
    let hit = false;
    let unknown = false;
    plan.authors.forEach((a, i) => {
      const sv = plan.served?.[i] ?? null;
      if (served && sv) { if (served === sv) hit = true; return; }
      if (!(Array.isArray(a) && a.length) || !haveFamilies) { unknown = true; return; }
      if (plan.mode === "strict" ? a.some((f) => families.includes(f)) : a[0] === families[0]) hit = true;
    });
    return hit ? "conflict" : unknown ? "unknown" : "ok";
  },

  _independenceAccept(plan) {
    return plan ? (info) => this._independenceVerdict(plan, info.families, info.served) === "ok" : null;
  },

  // Before a reviewer dispatch. Returns { action: "go", laneChoice } or { action: "escalate", reason } (strict:
  // no independent route in this band -> next band through the consent path -> blocked).
  _checkIndependence(run, stage, band, laneChoice) {
    const plan = this._independencePlan(run, stage);
    if (!plan) return { action: "go", laneChoice };
    const record = (outcome, lane, text, unverified = []) => {
      if (stage.independence?.outcome !== outcome || stage.independence?.lane !== lane) run.diagnostics.push(`stage ${stage.id}: review independence (${plan.mode}) - ${text}`.slice(0, 400));
      stage.independence = { mode: plan.mode, outcome, lane, unverified };
    };
    const verdict = this._independenceVerdict(plan, this._routeFamilies(laneChoice.lane), this._routeServed(laneChoice.lane));
    if (verdict === "ok") {
      record("independent", laneChoice.lane, `"${this._routeName(laneChoice.lane)}" shares no model family with the author`);
      return { action: "go", laneChoice };
    }
    if (verdict === "unknown" && plan.mode === "heads") {
      record("unknown_families", laneChoice.lane, "model families unknown, independence not verified", ["review independence not verified: model families unknown"]);
      return { action: "go", laneChoice };
    }
    const alt = this._selectLane(stage, this._checkedSnapshot(), null, band, { skip: [laneChoice.lane], accept: this._independenceAccept(plan) });
    if (alt) {
      stage.lane = alt.lane;
      record("alternate_route", alt.lane, `switched from "${this._routeName(laneChoice.lane)}" to "${this._routeName(alt.lane)}" (different model family, same band)`);
      return { action: "go", laneChoice: { ...alt, selectOpts: { skip: [laneChoice.lane] } } };
    }
    if (plan.mode === "strict") {
      stage.independence = { mode: plan.mode, outcome: "needs_other_band", lane: laneChoice.lane, unverified: [] };
      return { action: "escalate", reason: `strict review independence: no route in band ${band} without a shared model family` };
    }
    record("same_model_fresh_context", laneChoice.lane, "no alternative with a different head family; reviewing in a fresh session", ["same_model_fresh_context"]);
    return { action: "go", laneChoice };
  },

  // Guaranteed context of a lane from the verified snapshot or direct-model cards, or null.
  _laneContext(snap, lane) {
    const card = Object.hasOwn(this.directCapabilities, lane) ? this.directCapabilities[lane] : snap?.ok ? snap.lanes?.[lane] : null;
    return Number.isFinite(card?.contextTokens) ? card.contextTokens : null;
  },
};
