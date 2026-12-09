// fl-orchestrate / bands.js
// Bands: the one precedence table (role bands x escalation mode), paid-use limits and usage, band fallback, and the pause clock of a run that waits.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { stageCandidates } from "./routes.js";
import { BAND_ORDER, applyChildUsage, bandOf, childUsage, isPaidBand, markPaidCostUnknown, paidLimitProblem, takeReservation, PAID_DENY_REASON, allowedBands, consentDecision, costProblem, startBand } from "./paid-policy.js";
import { effectiveEscalation, paidAllowed, laneBand } from "./contracts.js";
import { randomUUID } from "node:crypto";

// onFreeUnavailable = subscription: when every free route reports a Retry-After shorter than this, the stage waits
// instead of moving to the subscription.
export const FREE_SHORT_RETRY_AFTER_MS = 20_000;

export const bandMethods = {
  // The one rule for paid models (contracts.paidAllowed): false for escalation.mode never.
  _paidAllowed() { return paidAllowed(this.config); },

  // Paid limits and USD caps live in paid-policy.js; the per-day counters in this.counters.
  _paidLimitProblem(run, band = "priced") { return paidLimitProblem(this.limits, run, this.counters, band); },

  // After a child prompt settled [P6-1, P6-3]: record the served model and add the cost of ALL the child's assistant
  // messages (one prompt can span several) to stage/run/day. Unknown stays unknown: a message without a numeric
  // cost, an unreadable or truncated message list, or no assistant message at all marks costUnknown (for a PAID
  // session it also blocks further paid dispatch under a cap).
  async _recordChildUsage(run, stage, childID, outcome, paid, skip = 0) {
    const info = outcome?.kind === "response" ? (outcome.response?.data?.info ?? outcome.response?.info) : null;
    stage.servedModel = this._servedModel(info);
    let messages = null;
    try {
      const response = await this.v2.session.messages({ sessionID: childID, directory: this.directory, limit: 64 });
      const list = response?.data ?? response;
      if (Array.isArray(list) && list.length < 64) {
        messages = list.map((m) => m?.info).filter((i) => i?.role === "assistant" && (i.sessionID === undefined || i.sessionID === childID));
        // A dialog child is prompted again: earlier rounds were counted already, only the new messages are added.
        const all = messages.length;
        if (skip > 0) messages = messages.slice(skip);
        stage.messagesSeen = all;
      }
    } catch { /* unreadable: unknown */ }
    if (!stage.servedModel && messages?.length) stage.servedModel = this._servedModel(messages[messages.length - 1]);
    const usage = childUsage(messages, outcome, paid);
    const daily = applyChildUsage(run, stage, usage, this.lanePrices?.[stage.lane]);
    if (!this._addDailyCost(daily.dailyKnown, daily.dailyUnknownPriced, paid && takeReservation(stage)) && bandOf(stage) === "priced") run.paidCostUnknown = (run.paidCostUnknown ?? 0) + 1;
    this._persist(run);
  },

  // A paid stage whose session was interrupted (recover) or cancelled while unverified: the cost is unknown (once per stage);
  // also releases the stage's pending daily reservation.
  _markPaidCostUnknown(run, stage) {
    const effect = markPaidCostUnknown(run, stage);
    if (!effect) return;
    this._addDailyCost(0, effect.unknownPaid, takeReservation(stage));
    this._persist(run);
  },

  _paidToday() { return this.counters.paidToday(); },

  // Host notification [P8-4] when a request for the user opens. Fire-and-forget: an absent API or a failing
  // call never blocks or fails the run.
  _toast(message) {
    if (!this.notify) return;
    try {
      const pending = this.notify({ title: "fl-orchestrate", message: String(message).slice(0, 400), variant: "warning" });
      if (pending && typeof pending.catch === "function") pending.catch(() => {});
    } catch { /* no host toast */ }
  },

  _blockStage(run, stage, message) {
    stage.status = "blocked";
    stage.errors.push(message.slice(0, 300));
    run.diagnostics.push(`stage ${stage.id}: ${message}`.slice(0, 400));
  },

  // Next allowed band after `band` for a quality escalation; the band must have an admissible route.
  // `only` restricts the result to one band (the free -> subscription fallback never lands in priced).
  _nextBand(stage, band, accept = null, only = null) {
    const allowed = this._allowedBands(stage);
    const snap = this._checkedSnapshot();
    for (const next of allowed.filter((b) => BAND_ORDER.indexOf(b) > BAND_ORDER.indexOf(band) && (only === null || b === only))) {
      const route = this._selectLane(stage, snap, null, next, accept ? { accept } : {});
      if (route) return { band: next, route };
    }
    return null;
  },

  // True only when `band` is the subscription (included), escalation.onPaidUnavailable is next_band and the next
  // allowed band (priced) has an admissible route. A free band never qualifies; the caller still passes the result
  // through _requestBand (escalation.mode, paid limits, caps), so this never bypasses a gate.
  _subscriptionFallback(stage, band) {
    if (band !== "included" || effectiveEscalation(this.config).onPaidUnavailable !== "next_band") return false;
    return this._nextBand(stage, band) !== null;
  },

  // Opt-in escalation.onFreeUnavailable = subscription, current band free. `unavailable` maps each free lane that
  // answered "unavailable" to its Retry-After (ms or null). Returns { alt } (another free route is admissible: use
  // it, no subscription), { move: true } (no free route left, not a short Retry-After, and an included route
  // exists: the caller escalates to included through _requestBand) or null (old wait-or-block behaviour).
  // `waited`: free lanes that already had their one short wait; a repeated "unavailable" there is not short any more.
  _freeUnavailablePlan(stage, band, unavailable, canRetry, waited = new Set(), run = null) {
    if (band !== "free") return null;
    // Another free route costs nothing and is no escalation: it is tried first in every mode (also onFreeUnavailable=wait),
    // so a rate-limited free lane does not hold the stage while an idle one exists.
    // A reviewer stage keeps its review independence: the other route must pass the filter _checkIndependence applies, else wait or block as before.
    const plan = run ? this._independencePlan(run, stage) : null;
    const alt = canRetry ? this._selectLane(stage, this._checkedSnapshot(), null, "free", { skip: [...unavailable.keys()], ...(plan ? { accept: this._independenceAccept(plan) } : {}) }) : null;
    if (alt) return { alt };
    if (effectiveEscalation(this.config).onFreeUnavailable !== "subscription") return null;
    if (unavailable.size && [...unavailable].every(([lane, w]) => Number.isFinite(w) && w < FREE_SHORT_RETRY_AFTER_MS && !waited.has(lane))) return null;
    return this._nextBand(stage, "free", null, "included") ? { move: true } : null;
  },

  _startPause(run) {
    if (!Number.isFinite(run.pausedSince)) run.pausedSince = this.now();
  },

  // Waiting for the user does not count against runTimeoutMs.
  _endPause(run) {
    if (Number.isFinite(run.pausedSince)) {
      run.pausedMs = (Number.isFinite(run.pausedMs) ? run.pausedMs : 0) + Math.max(0, this.now() - run.pausedSince);
      delete run.pausedSince;
    }
  },

  // Why a paid Start has no admissible route right now, naming the real cause (never / limit or cap / no route).
  _paidStartProblem(run, stage, limitProblem) {
    if (!this._paidAllowed()) return "paid models are never allowed (escalation.mode never)";
    if (limitProblem) return limitProblem;
    const paidBands = this._allowedBands(stage).filter(isPaidBand);
    if (!paidBands.length) return `role "${stage.role}" allows no paid band`;
    const snap = this._checkedSnapshot();
    const cards = { ...(snap?.ok ? snap.lanes : {}), ...this.directCapabilities };
    const configured = paidBands.filter((band) => stageCandidates(this.routes, stage, band, cards).length > 0);
    if (!configured.length) return `no route is configured for role "${stage.role}" in band ${paidBands.join("/")}`;
    return `the configured ${configured.join("/")} route(s) are not usable right now (capability card missing or unverified, subscription or model unavailable, or the context/capability floor is not met)`;
  },

  // A stage whose paid Start cannot be honoured runs on its free route instead; the reason is kept for the report.
  _fallBackToFree(run, stage, reason, where = "admission") {
    stage.startFallback = String(reason).slice(0, 300);
    run.diagnostics.push(`stage ${stage.id}: Start is paid but ${stage.startFallback} (${where}); falling back to the free route`.slice(0, 400));
  },

  _paidDenyReason() { return PAID_DENY_REASON; },

  // roleBands[role] intersected with the bands escalation.mode permits (never -> free), in cost order (paid-policy.js).
  _allowedBands(stage) { return allowedBands(this.config, stage); },

  // Start of a role (paid-policy.js startBand): a paid Start that cannot be honoured returns { band: "free", fallback }.
  _startBand(stage) { return startBand(this.config, stage); },

  // First admissible route in one of the allowed paid bands (cheapest band first), or null.
  _selectPaid(stage, snap, allowed) {
    for (const band of allowed.filter(isPaidBand)) {
      const route = this._selectLane(stage, snap, null, band);
      if (route) return { ...route, band };
    }
    // Legacy: a stage-level recommended lane that the snapshot verifies as paid.
    const legacy = this._selectLane(stage, snap, null, "premium");
    if (legacy) {
      const cards = { ...(snap?.ok ? snap.lanes : {}), ...this.directCapabilities };
      const band = laneBand(cards[legacy.lane]);
      if (isPaidBand(band) && allowed.includes(band)) return { ...legacy, band };
    }
    return null;
  },

  _costProblem(run) { return costProblem(this.limits, run, this.counters); },

  _costToday() { return this.counters.costToday(); },

  _addDailyCost(usdKnown, unknownPaid, settles = false) { return this.counters.addCost(usdKnown, unknownPaid, settles); },

  // Identity the OpenCode answer reports [P6-1]: 1.x providerID/modelID, 2.x model: { id, providerID }; null when absent.
  // For a gateway lane the modelID is the LANE alias, not the deployment: it names a model only for direct routes.
  _servedModel(info) {
    const providerID = info?.providerID ?? info?.model?.providerID;
    const modelID = info?.modelID ?? info?.model?.id;
    return typeof providerID === "string" && providerID && typeof modelID === "string" && modelID ? { providerID, modelID } : null;
  },

  // Reserve ONE paid child session against the per-day, workspace-wide counter (PaidCounters.reserve).
  _reserveDaily(band = "priced") { return this.counters.reserve(this.limits, band); },

  // The single gate in front of a paid band. Returns "go" (dispatch may proceed), "wait" (a consent request is open,
  // stage state already set) or "blocked" (stage already marked blocked with the reason).
  // `route` is the admissible route in `toBand` (the caller selected it); `fromBand` is null for the starting band.
  _requestBand(run, stage, toBand, fromBand, reason, route) {
    if (!isPaidBand(toBand)) return "go";
    this._syncRestrictive();
    const decision = consentDecision(this.config, stage, toBand, { dry: !!run._dry, limitProblem: () => this._paidLimitProblem(run, toBand) });
    if (decision.action === "blocked") {
      this._blockStage(run, stage, decision.message);
      return "blocked";
    }
    if (decision.action === "dry") {
      // Dry run: no request, nonce or toast; the consent point is only reported.
      (run._dryConsent ??= []).push({ stageId: stage.id, fromBand: fromBand ?? null, toBand, reason: String(reason ?? "").slice(0, 200), route: route?.lane ?? null });
      return "go";
    }
    if (decision.action === "go") return "go";
    stage.escalation = {
      nonce: randomUUID().replaceAll("-", "").slice(0, 16),
      fromBand: fromBand ?? null,
      toBand,
      reason: String(reason ?? "").slice(0, 300),
      route: {
        lane: route?.lane ?? null,
        providerID: route ? (this.laneProviders[route.lane] ?? this.providerId) : null,
        model: route?.model ?? null,
        variant: route ? (this._variantFor(stage, route.lane) ?? null) : null,
      },
      openedAt: this.now(),
    };
    stage.status = "pending";
    run.diagnostics.push(`stage ${stage.id}: paid escalation ${fromBand ?? "start"} -> ${toBand} needs your consent (${stage.escalation.reason})`);
    this._toast(`${run.runId} stage ${stage.id}: ${fromBand ?? "start"} -> ${toBand} needs your consent. Approve with /fl-resume ${run.runId} approve ${stage.escalation.nonce} or in Settings`);
    return "wait";
  },
};
