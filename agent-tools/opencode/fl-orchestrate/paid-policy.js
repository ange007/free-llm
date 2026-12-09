// fl-orchestrate / paid-policy.js
// Money and limits for ORCHESTRATED runs only: band choice, paid consent, paid session limits, USD caps (priced band only),
// the Start-band / fallback decision, and cost / prompt-cache accounting. Nothing here intercepts native OpenCode traffic and no
// OpenCode hook calls it: RunManager asks these functions for decisions (settings + run/stage + counters in, decision out).
// Paid models are governed by contracts.paidAllowed / effectiveEscalation (escalation.mode never / ask / auto).

import { ALLOWED, effectiveEscalation, effectiveRoleBands, mergeLimits, paidAllowed } from "./contracts.js";

export const BAND_ORDER = Object.freeze(["free", "included", "priced"]);
export const PAID_BANDS = new Set(["included", "priced"]);
export const PAID_DENY_REASON = "escalation.mode never";

export const bandOf = (stage) => stage?.band ?? (stage?.priceClass === "premium" ? "priced" : "free");
export const isPaidBand = (band) => PAID_BANDS.has(band);

export function usd(v) {
  return `$${Number(v ?? 0).toFixed(4)}`;
}

const utcDay = (nowMs) => new Date(nowMs).toISOString().slice(0, 10);

// ---- bands ---------------------------------------------------------------------------------------------------------

// roleBands[role] intersected with the bands escalation.mode permits (never -> free), in cost order.
export function allowedBands(config, stage) {
  const permitted = !paidAllowed(config) ? ["free"] : [...BAND_ORDER];
  const roleBands = effectiveRoleBands(config, stage.role);
  return BAND_ORDER.filter((band) => permitted.includes(band) && roleBands.includes(band));
}

// Start of a role: free unless its roleBands leave free out ("Start: paid straight away"). The Assessment's
// model_tier (premium_preferred / premium_required) never moves a stage to a paid band. A paid Start that cannot be
// honoured returns { band: "free", fallback: <reason> }: the stage then runs on its free route (admission checks it).
// A paid proposal is still subject to consent.
export function startBand(config, stage) {
  if (effectiveRoleBands(config, stage.role).includes("free")) return { band: "free" };
  const paid = allowedBands(config, stage).filter(isPaidBand);
  if (!paid.length) {
    return { band: "free", fallback: !paidAllowed(config) ? "paid models are never allowed (escalation.mode never)" : `role "${stage.role}" allows no paid band` };
  }
  return { band: paid[0] };
}

// ---- counters: per-UTC-day, workspace-wide (store-backed, in-memory fallback) -----------------------------------------

export class PaidCounters {
  // getStore: () => RunStore | null; getNow: () => ms
  constructor(getStore, getNow) {
    this.getStore = getStore;
    this.getNow = getNow;
    this.day = null;
  }

  paidToday() {
    const store = this.getStore();
    if (store?.paidDispatchesToday) return store.paidDispatchesToday(this.getNow());
    return this.day?.day === utcDay(this.getNow()) ? this.day.count : 0;
  }

  costToday() {
    const store = this.getStore();
    if (store?.dailyCostToday) return store.dailyCostToday(this.getNow());
    return this.day?.day === utcDay(this.getNow()) ? { costUsd: this.day.costUsd ?? 0, costUnknown: this.day.costUnknown ?? 0 } : { costUsd: 0, costUnknown: 0 };
  }

  // `settles`: this settles ONE paid session reserved by reserve() (releases its pending reservation).
  addCost(usdKnown, unknownPaid, settles = false) {
    const store = this.getStore();
    if (store?.addDailyCost) return store.addDailyCost(usdKnown, unknownPaid, this.getNow(), settles).ok === true;
    const day = utcDay(this.getNow());
    if (this.day?.day !== day) this.day = { day, count: 0 };
    if (settles) this.day.pending = Math.max(0, (this.day.pending ?? 0) - 1);
    this.day.costUsd = (this.day.costUsd ?? 0) + usdKnown;
    this.day.costUnknown = (this.day.costUnknown ?? 0) + (unknownPaid ? 1 : 0);
    return true;
  }

  // Reserve ONE paid child session against the per-day, workspace-wide counter. Atomic: the store counter is
  // lock-protected (shared by every run and process); the in-memory fallback is synchronous.
  reserve(limits, band = "priced") {
    const limit = limits.maxPaidDispatchesPerDay;
    // With a USD cap on, only one priced session may be unsettled at a time (its cost is not known yet).
    const exclusive = band === "priced" && (limits.maxRunCostUsd > 0 || limits.maxDailyCostUsd > 0);
    const store = this.getStore();
    if (store?.reservePaidDispatch) return store.reservePaidDispatch(limit, this.getNow(), exclusive);
    const day = utcDay(this.getNow());
    if (this.day?.day !== day) this.day = { day, count: 0 };
    if (!(limit > 0) || this.day.count >= limit) return { ok: false, day, count: this.day.count, limit };
    if (exclusive && (this.day.pending ?? 0) > 0) return { ok: false, day, count: this.day.count, limit, error: "a paid session is still unsettled (its cost is not known yet); cost cap is on" };
    this.day.pending = (this.day.pending ?? 0) + 1;
    this.day.count++;
    return { ok: true, day, count: this.day.count, limit };
  }
}

// True once per reservation: the stage's own pending daily reservation is released only when it still holds one, so a
// session that already settled can never free another process's reservation.
export function takeReservation(stage) {
  const held = stage.pendingReserved === true;
  stage.pendingReserved = false;
  return held;
}

// ---- limits --------------------------------------------------------------------------------------------------------

// Optional USD caps [P6-3] on PAID dispatches (limits.maxRunCostUsd / maxDailyCostUsd, 0 = off). Message when the
// known spend reached a cap, or when a cap is on and the cost of a previous paid session is unknown (fail-closed);
// else null. Free dispatches are never checked against it.
export function costProblem(limits, run, counters) {
  const runCap = limits.maxRunCostUsd;
  const dayCap = limits.maxDailyCostUsd;
  if (!(runCap > 0) && !(dayCap > 0)) return null;
  if ((run.paidCostUnknown ?? 0) > 0) return "cost cap is on but the cost of a previous paid session in this run is unknown; no further paid dispatch (fail-closed)";
  if (runCap > 0 && (run.costUsd ?? 0) >= runCap) return `cost limit reached (${usd(run.costUsd)} of ${usd(runCap)} per run)`;
  if (dayCap > 0) {
    const day = counters.costToday();
    if (day.costUnknown > 0) return "cost cap is on but the cost of a paid session today is unknown (or the daily cost counter is unreadable); no further paid dispatch (fail-closed)";
    if (day.costUsd >= dayCap) return `cost limit reached (${usd(day.costUsd)} of ${usd(dayCap)} per UTC day across all runs and workspaces)`;
  }
  return null;
}

// Message when a paid dispatch could not start right now, else null. Peeks; reserves nothing. Sessions of both paid
// bands (subscription "included" and "priced") count against the two session limits; the USD caps apply to the
// priced band only (a subscription is not metered in USD).
export function paidLimitProblem(limits, run, counters, band = "priced") {
  if (!(limits.maxPaidDispatches > 0)) return "paid dispatch limit is 0 (paid models disabled)";
  if (!(limits.maxPaidDispatchesPerDay > 0)) return "daily paid dispatch limit is 0 (paid models disabled)";
  if ((run.paidDispatches ?? 0) >= limits.maxPaidDispatches) return `paid model dispatch limit reached (${limits.maxPaidDispatches} child sessions per run)`;
  if (counters.paidToday() >= limits.maxPaidDispatchesPerDay) return `daily paid dispatch limit reached (${limits.maxPaidDispatchesPerDay} child sessions per UTC day across all runs and workspaces)`;
  return band === "priced" ? costProblem(limits, run, counters) : null;
}

// ---- consent -------------------------------------------------------------------------------------------------------

// The decision in front of a paid band (escalation.mode never / ask / auto). Returns one of
//   { action: "go" }                    dispatch may proceed (not a paid band, already approved, or mode auto)
//   { action: "blocked", message }      refused (mode never, or a limit / cap is reached)
//   { action: "dry" }                   dry run: only the consent point is reported
//   { action: "ask" }                   a consent request must be opened
// `limitProblem` is a function evaluated lazily (it reads the counters) and only when the mode is ask.
export function consentDecision(config, stage, toBand, { dry = false, limitProblem = () => null } = {}) {
  if (!isPaidBand(toBand)) return { action: "go" };
  if (!paidAllowed(config)) return { action: "blocked", message: `${PAID_DENY_REASON}: no paid band is used` };
  if (dry) return { action: "dry" };
  if ((stage.approvedBands ?? []).includes(toBand)) return { action: "go" };
  if (effectiveEscalation(config).mode === "auto") return { action: "go" };
  const problem = limitProblem();
  if (problem) return { action: "blocked", message: `${problem}; paid escalation not requested` };
  return { action: "ask" };
}

// ---- restrictive settings -------------------------------------------------------------------------------------------

// Only what makes paid use STRICTER takes effect for a running manager (see RunManager.applyRestrictive): a lower escalation
// mode (auto -> ask -> never), the wait rules turned back on, lower session limits, USD caps turned on or lowered, narrower
// paid roleBands. Returns { applied: string[], generation, limits } (generation / limits are new objects; applied empty = no change).
export function restrictiveChanges(config, limits, latest) {
  const applied = [];
  const rank = { never: 0, ask: 1, auto: 2 };
  const generation = { ...(config?.generation ?? {}) };
  const curEsc = effectiveEscalation(config);
  const newEsc = effectiveEscalation(latest);
  if ((rank[newEsc.mode] ?? 2) < (rank[curEsc.mode] ?? 2)) {
    generation.escalation = { ...(generation.escalation ?? {}), mode: newEsc.mode };
    applied.push(`Paid models ${curEsc.mode} -> ${newEsc.mode}`);
  }
  // Turning the "wait for the free/paid lane" rules back ON (subscription / next_band -> wait) is stricter too.
  for (const key of ["onFreeUnavailable", "onPaidUnavailable"]) {
    const permissive = key === "onFreeUnavailable" ? "subscription" : "next_band";
    if (curEsc[key] === permissive && newEsc[key] !== permissive) {
      generation.escalation = { ...(generation.escalation ?? {}), [key]: newEsc[key] ?? "wait" };
      applied.push(`${key} ${permissive} -> ${newEsc[key] ?? "wait"}`);
    }
  }
  const nextLimits = { ...limits };
  const wanted = mergeLimits(latest);
  for (const key of ["maxPaidDispatches", "maxPaidDispatchesPerDay"]) {
    if (wanted[key] < nextLimits[key]) { applied.push(`${key} ${nextLimits[key]} -> ${wanted[key]}`); nextLimits[key] = wanted[key]; }
  }
  for (const key of ["maxRunCostUsd", "maxDailyCostUsd"]) {
    const was = nextLimits[key];
    const now = wanted[key];
    if (now > 0 && (was === 0 || now < was)) { applied.push(`${key} ${was > 0 ? was : "off"} -> ${now}`); nextLimits[key] = now; }
  }
  const roleBands = { ...(generation.roleBands ?? {}) };
  let bandsChanged = false;
  for (const role of ALLOWED.roles) {
    const cur = effectiveRoleBands(config, role);
    const next = effectiveRoleBands(latest, role);
    const paid = cur.filter((band) => isPaidBand(band) && next.includes(band));
    if (paid.length === cur.filter(isPaidBand).length) continue;
    const kept = [...(cur.includes("free") ? ["free"] : []), ...paid];
    roleBands[role] = kept.length ? kept : ["free"];
    bandsChanged = true;
    applied.push(`roleBands.${role} -> ${roleBands[role].join("/")}`);
  }
  if (bandsChanged) generation.roleBands = roleBands;
  return { applied, generation, limits: nextLimits };
}

// ---- cost accounting -----------------------------------------------------------------------------------------------

// Cost and tokens of the assistant messages of ONE child prompt [P6-3, P8-2]. Unknown stays unknown: a message without a
// numeric cost, an unreadable or truncated message list (`messages` null), or no assistant message at all marks `unknown`
// (a paid session that did not end in a completed response is unknown too: its messages carry cost 0 until the step ends).
// A token field is null (never 0) when any message lacks it or no message was read.
export function childUsage(messages, outcome, paid) {
  let known = 0;
  let unknown = false;
  if (!messages || (!messages.length && outcome?.kind !== "cancelled")) unknown = true;
  if (paid && outcome?.kind !== "response") unknown = true;
  for (const m of messages ?? []) {
    if (typeof m.cost === "number" && Number.isFinite(m.cost) && m.cost >= 0) known += m.cost;
    else unknown = true;
  }
  const tokenSum = (pick) => {
    if (!messages?.length) return null;
    let sum = 0;
    for (const m of messages) { const v = pick(m?.tokens); if (!(typeof v === "number" && Number.isFinite(v) && v >= 0)) return null; sum += v; }
    return sum;
  };
  const tokens = {
    input: tokenSum((t) => t?.input), output: tokenSum((t) => t?.output),
    cacheRead: tokenSum((t) => t?.cache?.read), cacheWrite: tokenSum((t) => t?.cache?.write),
  };
  return { known, unknown, tokens, reasoning: tokenSum((t) => t?.reasoning) };
}

// Adds one attempt's usage to the stage and run. The USD caps meter the priced band only: a subscription session
// (included) never adds to run/day cost or marks a cost unknown (it still settles its daily reservation).
// Returns what the caller must add to the daily counter: { dailyKnown, dailyUnknownPriced }.
export function applyChildUsage(run, stage, usage, prices) {
  const { known, unknown, tokens, reasoning } = usage;
  const savedUsd = cacheSavings(prices, tokens.cacheRead);
  const priced = bandOf(stage) === "priced";
  const metered = bandOf(stage) !== "included";
  stage._usage = { costUsd: known, costUnknown: unknown, tokens: { ...tokens, reasoning }, cache: { share: cacheShare(tokens), savedUsd } };
  // Persisted per-stage totals across attempts: only the fields this attempt actually reported.
  if (tokens.input !== null || tokens.cacheRead !== null) {
    stage.usage = addUsage(stage.usage, { ...tokens, reasoning, cost: unknown ? null : known, savedUsd });
  }
  stage.costUsd = Number(((stage.costUsd ?? 0) + known).toFixed(10));
  if (metered) run.costUsd = Number(((run.costUsd ?? 0) + known).toFixed(10));
  if (unknown && metered) {
    stage.costUnknown = true;
    run.costUnknown = true;
    if (priced) run.paidCostUnknown = (run.paidCostUnknown ?? 0) + 1;
  }
  return { dailyKnown: metered ? known : 0, dailyUnknownPriced: unknown && priced };
}

// A paid stage whose session was interrupted (recover) or cancelled while unverified: the cost is unknown. Once per stage.
// Returns null when already marked, else { unknownPaid } (false for the subscription band, which is not metered in USD);
// the caller releases the stage's pending daily reservation and persists.
export function markPaidCostUnknown(run, stage) {
  if (stage.paidUnknownMarked) return null;
  stage.paidUnknownMarked = true;
  if (bandOf(stage) === "included") return { unknownPaid: false };
  stage.costUnknown = true;
  run.costUnknown = true;
  run.paidCostUnknown = (run.paidCostUnknown ?? 0) + 1;
  return { unknownPaid: true };
}

// ---- prompt-cache accounting. All pure; prices are USD per 1M tokens from the host model catalog.
const USAGE_SUMS = ["input", "output", "reasoning", "cacheRead", "cacheWrite", "cost"];
const isCount = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0;

// cacheRead share of the prompt side: cacheRead / (input + cacheRead). null without data or when the base is 0.
export function cacheShare(u) {
  if (!u || !isCount(u.input) || !isCount(u.cacheRead)) return null;
  const base = u.input + u.cacheRead;
  return base > 0 ? u.cacheRead / base : null;
}

// Estimated USD saved by cache reads: cacheRead * (inputPrice - cacheReadPrice) / 1e6. null (n/a) when either price is
// unknown, the input price is 0 (free lane) or the cache read is not cheaper. Never guessed.
export function cacheSavings(prices, cacheRead) {
  if (!isCount(cacheRead) || !prices || !isCount(prices.input) || !isCount(prices.cacheRead) || prices.input <= 0) return null;
  const saved = cacheRead * (prices.input - prices.cacheRead) / 1e6;
  return saved >= 0 ? saved : null;
}

// Adds one attempt's usage (fields present as numbers) into an accumulated usage record; returns the record.
export function addUsage(total, part) {
  const out = { ...(total ?? {}) };
  for (const k of USAGE_SUMS) if (isCount(part?.[k])) out[k] = Number(((out[k] ?? 0) + part[k]).toFixed(10));
  if (isCount(part?.savedUsd)) out.savedUsd = Number(((out.savedUsd ?? 0) + part.savedUsd).toFixed(10));
  else if (isCount(part?.cacheRead) && part.cacheRead > 0) out.savedUnknown = true;
  return out;
}

const kilo = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n));

// "cache 63% (12.4k of 19.7k input), saved ~ $0.0210" | "cache 0% (...), saved n/a" | "no usage data".
export function cacheLine(u) {
  const share = cacheShare(u);
  if (share === null) return "no usage data";
  const saved = isCount(u.savedUsd) && !u.savedUnknown ? `≈ ${usd(u.savedUsd)}` : "n/a";
  return `cache ${Math.round(share * 100)}% (${kilo(u.cacheRead)} of ${kilo(u.input + u.cacheRead)} input), saved ${saved}`;
}
