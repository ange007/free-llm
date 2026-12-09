// fl-orchestrate tests: paid-policy.js (money and limits of orchestrated runs; pure decisions over settings + run/stage + counters).
import assert from "node:assert/strict";
import { mergeLimits } from "../contracts.js";
import {
  PaidCounters, addUsage, allowedBands, applyChildUsage, bandOf, cacheLine, cacheSavings, cacheShare, childUsage,
  consentDecision, costProblem, isPaidBand, markPaidCostUnknown, paidLimitProblem, restrictiveChanges, startBand, takeReservation, usd,
} from "../paid-policy.js";

const cfg = (generation = {}, limits = undefined) => ({ schemaVersion: 1, enabled: true, generation, ...(limits ? { limits } : {}) });
const NOW = Date.UTC(2026, 10, 19, 12);
const counters = (over = {}) => ({ paidToday: () => 0, costToday: () => ({ costUsd: 0, costUnknown: 0 }), ...over });

// --- bands ---
assert.equal(bandOf({ band: "included" }), "included");
assert.equal(bandOf({ priceClass: "premium" }), "priced");
assert.equal(bandOf({}), "free");
assert.ok(isPaidBand("included") && isPaidBand("priced") && !isPaidBand("free"));
assert.equal(usd(0.5), "$0.5000");

// allowedBands: roleBands intersected with what escalation.mode permits, in cost order
assert.deepEqual(allowedBands(cfg(), { role: "planner" }), ["free", "included", "priced"], "default: every band");
assert.deepEqual(allowedBands(cfg({ escalation: { mode: "never" } }), { role: "planner" }), ["free"], "mode never: free only");
assert.deepEqual(allowedBands(cfg({ roleBands: { planner: ["priced", "free"] } }), { role: "planner" }), ["free", "priced"], "cost order, not roleBands order");
assert.deepEqual(allowedBands(cfg({ roleBands: { planner: ["priced"] }, escalation: { mode: "never" } }), { role: "planner" }), [], "paid-only role under never: nothing");

// startBand: free unless roleBands leave free out; an impossible paid Start falls back to free with a reason
assert.deepEqual(startBand(cfg(), { role: "planner" }), { band: "free" });
assert.deepEqual(startBand(cfg({ roleBands: { planner: ["priced"] } }), { role: "planner" }), { band: "priced" });
assert.deepEqual(startBand(cfg({ roleBands: { planner: ["included", "priced"] } }), { role: "planner" }), { band: "included" }, "cheapest paid band first");
const never = startBand(cfg({ roleBands: { planner: ["priced"] }, escalation: { mode: "never" } }), { role: "planner" });
assert.equal(never.band, "free");
assert.match(never.fallback, /escalation\.mode never/);

// --- consent: never / ask / auto ---
const stage = { id: "s1", role: "planner" };
assert.deepEqual(consentDecision(cfg(), stage, "free"), { action: "go" }, "free needs no consent");
const neverDecision = consentDecision(cfg({ escalation: { mode: "never" } }), stage, "priced");
assert.equal(neverDecision.action, "blocked");
assert.match(neverDecision.message, /escalation\.mode never/);
assert.deepEqual(consentDecision(cfg({ escalation: { mode: "ask" } }), stage, "priced", { dry: true }), { action: "dry" });
assert.deepEqual(consentDecision(cfg({ escalation: { mode: "ask" } }), { ...stage, approvedBands: ["priced"] }, "priced"), { action: "go" }, "approved band");
assert.deepEqual(consentDecision(cfg({ escalation: { mode: "auto" } }), stage, "priced", { limitProblem: () => "never read" }), { action: "go" }, "auto does not read limits here");
assert.deepEqual(consentDecision(cfg({ escalation: { mode: "ask" } }), stage, "included"), { action: "ask" });
const limited = consentDecision(cfg({ escalation: { mode: "ask" } }), stage, "priced", { limitProblem: () => "limit reached" });
assert.deepEqual(limited, { action: "blocked", message: "limit reached; paid escalation not requested" });

// --- limits ---
const limits = mergeLimits(cfg({}, { maxPaidDispatches: 2, maxPaidDispatchesPerDay: 5, maxRunCostUsd: 1, maxDailyCostUsd: 0 }));
assert.equal(paidLimitProblem(limits, { paidDispatches: 0 }, counters()), null);
assert.match(paidLimitProblem(limits, { paidDispatches: 2 }, counters()), /per run/);
assert.match(paidLimitProblem(limits, { paidDispatches: 0 }, counters({ paidToday: () => 5 })), /per UTC day/);
assert.match(paidLimitProblem({ ...limits, maxPaidDispatches: 0 }, {}, counters()), /limit is 0/);
assert.match(paidLimitProblem({ ...limits, maxPaidDispatchesPerDay: 0 }, {}, counters()), /daily paid dispatch limit is 0/);
// USD caps: priced band only; unknown cost fails closed
assert.match(paidLimitProblem(limits, { costUsd: 1 }, counters(), "priced"), /cost limit reached/);
assert.equal(paidLimitProblem(limits, { costUsd: 1 }, counters(), "included"), null, "a subscription is not metered in USD");
assert.match(costProblem(limits, { paidCostUnknown: 1 }, counters()), /unknown/);
assert.equal(costProblem({ ...limits, maxRunCostUsd: 0, maxDailyCostUsd: 0 }, { paidCostUnknown: 1, costUsd: 99 }, counters()), null, "caps off: never checked");
const dayLimits = { ...limits, maxRunCostUsd: 0, maxDailyCostUsd: 2 };
assert.match(costProblem(dayLimits, {}, counters({ costToday: () => ({ costUsd: 2, costUnknown: 0 }) })), /per UTC day/);
assert.match(costProblem(dayLimits, {}, counters({ costToday: () => ({ costUsd: 0, costUnknown: 1 }) })), /unknown/);
assert.equal(costProblem(dayLimits, {}, counters({ costToday: () => ({ costUsd: 1.5, costUnknown: 0 }) })), null);

// --- restrictive settings: only stricter changes apply ---
{
  const current = cfg({ escalation: { mode: "auto" }, roleBands: { planner: ["free", "included", "priced"] } });
  const lim = mergeLimits(cfg({}, { maxPaidDispatches: 5, maxPaidDispatchesPerDay: 10 }));
  const none = restrictiveChanges(current, lim, cfg({ escalation: { mode: "auto" } }, { maxPaidDispatches: 5, maxPaidDispatchesPerDay: 10 }));
  assert.deepEqual(none.applied, [], "nothing stricter: nothing applied");
  const stricter = restrictiveChanges(current, lim, cfg({ escalation: { mode: "ask" }, roleBands: { planner: ["free", "included"] } }, { maxPaidDispatches: 3, maxPaidDispatchesPerDay: 10, maxRunCostUsd: 1 }));
  assert.equal(stricter.generation.escalation.mode, "ask");
  assert.deepEqual(stricter.generation.roleBands.planner, ["free", "included"]);
  assert.equal(stricter.limits.maxPaidDispatches, 3);
  assert.equal(stricter.limits.maxRunCostUsd, 1, "a cap turned on");
  assert.equal(lim.maxPaidDispatches, 5, "the input limits are not mutated");
  assert.ok(stricter.applied.some((line) => /Paid models auto -> ask/.test(line)));
  const looser = restrictiveChanges(cfg({ escalation: { mode: "ask" } }, { maxPaidDispatches: 3 }), mergeLimits(cfg({}, { maxPaidDispatches: 3 })), cfg({ escalation: { mode: "auto" } }, { maxPaidDispatches: 9 }));
  assert.deepEqual(looser.applied, [], "more permissive settings wait for the next run");
}

// --- per-day counters (in-memory fallback without a store) ---
{
  let now = NOW;
  const c = new PaidCounters(() => null, () => now);
  const lim = { maxPaidDispatchesPerDay: 2, maxRunCostUsd: 0, maxDailyCostUsd: 0 };
  assert.equal(c.paidToday(), 0);
  assert.equal(c.reserve(lim).ok, true);
  assert.equal(c.reserve(lim).ok, true);
  const refused = c.reserve(lim);
  assert.equal(refused.ok, false);
  assert.equal(c.paidToday(), 2);
  now += 24 * 3600 * 1000;
  assert.equal(c.paidToday(), 0, "a new UTC day starts at 0");
  assert.equal(c.reserve(lim).ok, true);
  // with a USD cap on, one priced session may be unsettled at a time; settling frees it
  const capped = { ...lim, maxRunCostUsd: 1 };
  assert.equal(c.reserve(capped, "priced").ok, false, "a priced session is unsettled");
  assert.equal(c.addCost(0.25, false, true), true);
  assert.equal(c.reserve(capped, "priced").ok, true, "settled: the next priced session can be reserved");
  assert.deepEqual(c.costToday(), { costUsd: 0.25, costUnknown: 0 });
  c.addCost(0, true, false);
  assert.equal(c.costToday().costUnknown, 1);
  assert.equal(c.reserve({ ...lim, maxPaidDispatchesPerDay: 0 }).ok, false, "limit 0: never");
}
{
  const s = { pendingReserved: true };
  assert.equal(takeReservation(s), true);
  assert.equal(takeReservation(s), false, "a reservation is released once");
}

// --- cost accounting ---
{
  const m = (cost, tokens) => ({ role: "assistant", ...(cost === undefined ? {} : { cost }), ...(tokens ? { tokens } : {}) });
  const tok = { input: 100, output: 10, reasoning: 5, cache: { read: 400, write: 20 } };
  const done = { kind: "response" };
  let u = childUsage([m(0.01, tok), m(0.02, tok)], done, true);
  assert.equal(u.unknown, false);
  assert.ok(Math.abs(u.known - 0.03) < 1e-12);
  assert.deepEqual(u.tokens, { input: 200, output: 20, cacheRead: 800, cacheWrite: 40 });
  assert.equal(u.reasoning, 10);
  assert.equal(childUsage([m(0.01)], done, true).unknown, false);
  assert.equal(childUsage([m(undefined)], done, true).unknown, true, "a message without a cost is unknown");
  assert.equal(childUsage(null, done, false).unknown, true, "unreadable list");
  assert.equal(childUsage([], done, false).unknown, true, "no assistant message");
  assert.equal(childUsage([], { kind: "cancelled" }, false).unknown, false, "cancelled with nothing: not unknown");
  assert.equal(childUsage([m(0)], { kind: "timeout" }, true).unknown, true, "a paid session that did not complete may still be running");
  assert.equal(childUsage([m(0)], { kind: "timeout" }, false).unknown, false);
  assert.equal(childUsage([m(0.01, tok), m(0.01)], done, false).tokens.input, null, "a token field is null when any message lacks it");

  // applyChildUsage: priced adds to the run and marks unknown; included never meters
  const run = { costUsd: 0 };
  const priced = { band: "priced", lane: "x" };
  let d = applyChildUsage(run, priced, childUsage([m(0.5, tok)], done, true), { input: 3, cacheRead: 0.3 });
  assert.equal(run.costUsd, 0.5);
  assert.deepEqual(d, { dailyKnown: 0.5, dailyUnknownPriced: false });
  assert.equal(priced.costUsd, 0.5);
  assert.ok(priced._usage.cache.savedUsd > 0);
  assert.equal(priced.usage.cacheRead, 400);
  d = applyChildUsage(run, priced, childUsage([m(undefined)], done, true), null);
  assert.deepEqual(d, { dailyKnown: 0, dailyUnknownPriced: true });
  assert.equal(run.paidCostUnknown, 1);
  assert.equal(priced.costUnknown, true);
  const sub = { band: "included" };
  const run2 = { costUsd: 0 };
  d = applyChildUsage(run2, sub, childUsage([m(undefined)], { kind: "timeout" }, true), null);
  assert.deepEqual(d, { dailyKnown: 0, dailyUnknownPriced: false }, "a subscription session never adds to the daily cost");
  assert.equal(run2.costUsd, 0);
  assert.equal(run2.paidCostUnknown, undefined);

  // markPaidCostUnknown: once per stage; the subscription band is not metered
  const r3 = {};
  const s3 = { band: "priced" };
  assert.deepEqual(markPaidCostUnknown(r3, s3), { unknownPaid: true });
  assert.equal(r3.paidCostUnknown, 1);
  assert.equal(markPaidCostUnknown(r3, s3), null, "once per stage");
  assert.equal(r3.paidCostUnknown, 1);
  assert.deepEqual(markPaidCostUnknown({}, { band: "included" }), { unknownPaid: false });
}

// --- prompt-cache accounting ---
assert.equal(cacheShare({ input: 100, cacheRead: 300 }), 0.75);
assert.equal(cacheShare({ input: 0, cacheRead: 0 }), null);
assert.equal(cacheShare(null), null);
assert.ok(Math.abs(cacheSavings({ input: 3, cacheRead: 0.3 }, 1_000_000) - 2.7) < 1e-9);
assert.equal(cacheSavings({ input: 0, cacheRead: 0 }, 10), null, "free lane: no savings estimate");
assert.equal(cacheSavings(null, 10), null);
const total = addUsage(addUsage(null, { input: 10, cacheRead: 5, savedUsd: 0.5 }), { input: 1, cacheRead: 2 });
assert.equal(total.input, 11);
assert.equal(total.cacheRead, 7);
assert.equal(total.savedUnknown, true, "a cache read without a price makes the saving unknown");
assert.equal(cacheLine(null), "no usage data");
assert.match(cacheLine({ input: 100, cacheRead: 300, savedUsd: 0.021 }), /cache 75% .* saved ≈ \$0\.0210/);

console.log("all paid-policy tests passed");
