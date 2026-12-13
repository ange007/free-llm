// fl-orchestrate tests: OpenCode retries a throttled request INSIDE the child session (session.status { type: "retry" })
// and the prompt call does not return meanwhile. The runner watches the child's status: a rate-limit retry that is far away,
// has reached the attempt limit, or has used up the summed wait stops the child (aborted) and the stage outcome is
// "unavailable" with the next retry time as Retry-After, so the existing route switch / wait logic runs. Other retries stay
// with OpenCode until the stage timeout.
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { assessmentDocument } from "./assessment-fixture.js";
import { RunManager } from "../runner.js";
import { legacyConfig } from "./legacy-policy.js";
import { isRateLimitRetry } from "../errors.js";
import { createStatusWatcher } from "../v2-adapter.js";
import { validateConfig, mergeLimits } from "../contracts.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-child-retry-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));

const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 65536, outputTokens: 8192, ...extra });
const SNAPSHOT = {
  schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(),
  lanes: { plan: lane({ families: ["alpha"] }), sameFam: lane({ families: ["alpha"] }), otherFam: lane({ families: ["beta"] }), review: lane({ families: ["alpha"] }) },
};
const CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: { planCritic: { enabled: false }, providerId: "free-llm", lanes: { plan: "plan", sameFam: "same-fam", otherFam: "other-fam", review: "review" }, capabilityMaxAgeSec: 86400, escalation: { mode: "auto", onFreeUnavailable: "subscription" } },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 1 },
};
const planResult = (id) => JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [] });
const textReply = (text) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text }] });
const hang = () => new Promise(() => {});
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const CTX = { sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" };
const messages = {
  msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
  msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: "[FL-ORCHESTRATE v1\nop=run\nargs=fix the parser\n]" }] },
};
const CTX_W = { ...CTX, messageID: "msg_asst_w" };
messages.msg_asst_w = { info: { id: "msg_asst_w", parentID: "msg_user_w" }, parts: [] };
messages.msg_user_w = { info: { id: "msg_user_w" }, parts: [{ type: "text", text: "[FL-ORCHESTRATE v1\nop=run\nargs=--write fix the parser\n]" }] };
const PLANNER = [{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }];

let seq = 0;
// `script(model, stage, n, emit)` -> "hang" | { settleAfterMs }: called on every prompt; `emit(status)` feeds this session's status stream.
function harness({ script, alternates, limits = {}, runTimeoutMs, escalation, stages = PLANNER, abortResult = true }) {
  const events = [];
  const models = new Map();
  const watchers = new Map();
  const seen = new Map();
  const rounds = new Map();
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => {
        const id = `ses_cr_${++seq}`;
        models.set(id, args.model?.id);
        events.push({ type: "create", id, model: args.model?.id });
        return { id };
      },
      watchStatus: (sessionID, handler) => {
        watchers.set(sessionID, handler);
        return () => { if (watchers.get(sessionID) === handler) watchers.delete(sessionID); };
      },
      prompt: async (args) => {
        const text = args.parts[0].text;
        const stage = text.match(/stageId "([^"]+)"/)?.[1] ?? text.match(/stage: ([^ ]+)/)?.[1];
        const model = models.get(args.sessionID);
        const key = `${model}/${stage}`;
        const n = (seen.get(key) ?? 0) + 1;
        seen.set(key, n);
        const round = (rounds.get(args.sessionID) ?? 0) + 1;
        rounds.set(args.sessionID, round);
        const emit = (status) => watchers.get(args.sessionID)?.(status);
        const verdict = script(model, stage, n, emit, round);
        events.push({ type: "prompt", id: args.sessionID, model, round, reply: verdict?.reply !== undefined || verdict?.error !== undefined ? "custom" : "plan" });
        if (verdict === "hang") return hang();
        if (verdict?.settleAfterMs !== undefined) await sleep(verdict.settleAfterMs);
        if (verdict?.error !== undefined) return { info: { parentID: "msg_child_user", error: verdict.error }, parts: [] };
        if (verdict?.reply !== undefined) return textReply(verdict.reply);
        return textReply(planResult(stage));
      },
      messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [] }],
      diff: async () => [],
      abort: async (args) => {
        await sleep(20);
        events.push({ type: "abort", id: args.sessionID, model: models.get(args.sessionID) });
        return abortResult;
      },
    },
  };
  const d = assessmentDocument(stages, "plan_execute");
  const config = legacyConfig({ ...CONFIG, limits: { ...CONFIG.limits, ...limits, ...(runTimeoutMs ? { runTimeoutMs } : {}) }, generation: { ...CONFIG.generation, roleAlternates: alternates, ...(escalation ? { escalation } : {}) } }, d.recommendation?.stages);
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: messages[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config,
    assessment: { assess: async () => ({ ok: true, doc: d, diagnostics: {} }) },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  const problems = [];
  const original = mgr._problem.bind(mgr);
  mgr._problem = (run, stage, problem) => { problems.push(problem); return original(run, stage, problem); };
  return { mgr, events, problems };
}
const lastRun = (mgr) => [...mgr.runs.values()].at(-1);
const creates = (events) => events.filter((e) => e.type === "create").map((e) => e.model);
const aborts = (events) => events.filter((e) => e.type === "abort").length;
const prompts = (events) => events.filter((e) => e.type === "prompt");
const rounds = (events) => prompts(events).map((e) => e.round);
const retry = (attempt, nextInMs, message = "Rate limit exceeded (429): too many requests") => ({ type: "retry", attempt, message, next: Date.now() + nextInMs });

// Classification of a retry status.
ok(isRateLimitRetry(retry(1, 1000)), "classify: a 429 / rate-limit message is a rate-limit retry");
ok(isRateLimitRetry({ type: "retry", attempt: 1, message: "Provider returned error", next: 0, action: { reason: "quota exceeded", provider: "p", title: "t", message: "m", label: "l" } }), "classify: the action text counts");
ok(isRateLimitRetry({ type: "retry", attempt: 1, message: "Overloaded", next: 0 }), "classify: overloaded");
ok(!isRateLimitRetry({ type: "retry", attempt: 1, message: "fetch failed: ECONNRESET", next: 0 }), "classify: a network drop is not a rate limit");
ok(!isRateLimitRetry({ type: "busy" }) && !isRateLimitRetry(null), "classify: busy / null are not retries");
ok(!isRateLimitRetry({ type: "retry", attempt: 1, message: "503 internal server error", next: 0 }), "classify: a bare 503 is not a rate limit");
ok(isRateLimitRetry({ type: "retry", attempt: 1, message: "503 Service Unavailable", next: 0 }) && isRateLimitRetry({ type: "retry", attempt: 1, message: "HTTP 503: model is overloaded", next: 0 }), "classify: 503 with unavailable / overloaded wording is a throttle");
ok(isRateLimitRetry({ type: "retry", attempt: 1, message: "429 Too Many Requests", next: 0 }) && isRateLimitRetry({ type: "retry", attempt: 1, message: "529", next: 0 }) && isRateLimitRetry({ type: "retry", attempt: 1, message: "daily quota reached", next: 0 }), "classify: 429 / 529 / quota stay throttles");
ok(!isRateLimitRetry({ type: "retry", attempt: 1, message: "context caching limit exceeded", next: 0 })
  && !isRateLimitRetry({ type: "retry", attempt: 1, message: "context length limit: quota of 128k tokens", next: 0 })
  && !isRateLimitRetry({ type: "retry", attempt: 1, message: "output token limit reached", next: 0 }), "classify: context-caching / context-length / output limits are not throttles");

// Limits: defaults and validation.
{
  const l = mergeLimits({});
  ok(l.childRetryMaxWaitMs === 45000 && l.childRetryMaxAttempts === 3, "limits: defaults 45000 ms / 3 attempts");
  const v = (limits) => validateConfig({ schemaVersion: 1, enabled: true, limits }).ok;
  ok(v({ childRetryMaxWaitMs: 30000, childRetryMaxAttempts: 2 }), "limits: valid values accepted");
  ok(!v({ childRetryMaxWaitMs: 10 }) && !v({ childRetryMaxWaitMs: 1.5 }) && !v({ childRetryMaxAttempts: 0 }) && !v({ childRetryMaxAttempts: "3" }), "limits: invalid values rejected");
}

// The status watcher of the adapter: one shared subscription, per-session routing, closed with the last watcher.
{
  let subscribed = 0; let aborted = false; let push;
  const client = { event: { subscribe: ({ signal }) => {
    subscribed++;
    signal.addEventListener("abort", () => { aborted = true; });
    return { async *[Symbol.asyncIterator]() {
      for (;;) { const e = await new Promise((r) => { push = r; }); if (e === null) return; yield e; }
    } };
  } } };
  const watch = createStatusWatcher(client);
  const got = [];
  const stopA = watch("ses_a", (s) => got.push(["a", s.type]));
  const stopB = watch("ses_b", (s) => got.push(["b", s.type]));
  await sleep(5);
  push({ type: "session.status", data: { sessionID: "ses_a", status: { type: "retry" } } });
  await sleep(5);
  push({ type: "session.status", data: { sessionID: "ses_c", status: { type: "busy" } } });
  await sleep(5);
  ok(subscribed === 1 && JSON.stringify(got) === JSON.stringify([["a", "retry"]]), `watcher: one subscription, routed by session (got ${JSON.stringify(got)})`);
  stopA(); stopB();
  ok(aborted, "watcher: the stream is closed with the last watcher");
  ok(typeof createStatusWatcher({})("ses_x", () => {}) === "function", "watcher: without an event API it is a no-op");
}

// (a2) the default onFreeUnavailable=wait also tries another free route first (free costs nothing and is no escalation).
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] }, escalation: { mode: "auto", onFreeUnavailable: "wait" },
    script: (model, stage, n, emit) => { if (model === "plan") { setTimeout(() => emit(retry(1, 120000)), 10); return "hang"; } return { settleAfterMs: 0 }; } });
  const out = await mgr.start(CTX, { op: "start" });
  const s1 = lastRun(mgr).stages[0];
  ok(out.metadata.state === "done" && s1.status === "passed" && JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]),
    `wait mode: a throttled free route switches to the other free route (got ${JSON.stringify(creates(events))}, state ${out.metadata.state})`);
}

// (a) next retry far away -> unavailable at once (no stage timeout), child aborted before the next start, (e) the free route switch.
{
  const { mgr, events, problems } = harness({ alternates: { planner: ["otherFam"] },
    script: (model, stage, n, emit) => { if (model === "plan") { setTimeout(() => emit(retry(1, 120000)), 10); return "hang"; } return { settleAfterMs: 0 }; } });
  const t0 = Date.now();
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const s1 = run.stages[0];
  ok(Date.now() - t0 < 2500, `far retry: well inside the stage timeout (took ${Date.now() - t0} ms)`);
  ok(out.metadata.state === "done" && s1.status === "passed" && JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]), `far retry: the stage passes on the other free route (got ${JSON.stringify(creates(events))}, state ${out.metadata.state})`);
  const lifecycle = events.filter((e) => e.type === "create" || e.type === "abort");
  ok(JSON.stringify(lifecycle.map((e) => e.type)) === JSON.stringify(["create", "abort", "create"]) && lifecycle[1].model === "plan", `far retry: the throttled child is aborted before the next session starts (got ${JSON.stringify(lifecycle.map((e) => e.type))})`);
  ok(s1.errors.some((e) => /rate-limited on free route "plan"; retrying on free route "otherFam"/.test(e)), `far retry: the stage record names the switch (${JSON.stringify(s1.errors)})`);
  ok(!s1.errors.some((e) => /timed out/.test(e)) && !(s1.qualityFailures?.free > 0), "far retry: not a timeout and not a quality failure");
  const p = problems.find((x) => x.kind === "provider");
  ok(p && p.code === "RATE_LIMITED" && p.lane === "plan" && /attempt 1/.test(p.message) && /switched to/.test(p.suggestion) && problems.filter((x) => x.kind === "provider").length === 1, `far retry: one provider/RATE_LIMITED problem with a switch suggestion (${JSON.stringify(p)})`);
  ok(!problems.some((x) => x.kind === "limits"), "far retry: no duplicate limits problem from the outcome note");
  ok(run.activeChildren.size === 0, "far retry: no child is left active");
}

// (a2) no other free route: Retry-After (from `next`) reaches the wait logic; too long for the run deadline -> blocked, no overlap.
{
  const { mgr, events, problems } = harness({ runTimeoutMs: 5000, alternates: {},
    script: (model, stage, n, emit) => { setTimeout(() => emit(retry(1, 120000)), 10); return "hang"; } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const text = JSON.stringify([run.stages[0].errors, run.diagnostics, out.output]);
  ok(out.metadata.state !== "done" && creates(events).length === 1 && aborts(events) === 1, `no alternate: the child is aborted and no second child starts (state ${out.metadata.state}, creates ${creates(events).length})`);
  ok(/Retry-After does not fit the run deadline/.test(text), `no alternate: retryAfterMs (about 120 s) reached the wait logic (${text.slice(0, 300)})`);
  ok(problems.some((x) => x.kind === "provider" && /no other free route/.test(x.suggestion)), "no alternate: the problem suggestion says there is no other route");
}

// (b) the attempt limit is reached while each single wait is short.
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] },
    script: (model, stage, n, emit) => {
      if (model !== "plan") return { settleAfterMs: 0 };
      setTimeout(() => emit(retry(1, 1000)), 5); setTimeout(() => emit(retry(2, 1000)), 15); setTimeout(() => emit(retry(3, 1000)), 25);
      return "hang";
    } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]) && aborts(events) === 1, `attempts: the third rate-limit retry stops the child (got ${JSON.stringify(creates(events))})`);
}
{
  // below the limit and short waits: OpenCode's own retry is left alone and the prompt settles (d).
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] },
    script: (model, stage, n, emit) => { setTimeout(() => emit(retry(1, 1000)), 5); setTimeout(() => emit(retry(2, 1000)), 15); return { settleAfterMs: 60 }; } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && creates(events).length === 1 && aborts(events) === 0, "attempts: two short retries then success -> normal result, no abort");
}

// summed wait: three 40 s retries (limit 10 attempts, single wait limit 45 s) exceed 90 s in total.
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] }, limits: { childRetryMaxAttempts: 10 },
    script: (model, stage, n, emit) => {
      if (model !== "plan") return { settleAfterMs: 0 };
      for (let i = 1; i <= 3; i++) setTimeout(() => emit(retry(i, 40000)), 5 * i);
      return "hang";
    } });
  await mgr.start(CTX, { op: "start" });
  ok(JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam"]), `summed wait: 3 x 40 s stops the child (got ${JSON.stringify(creates(events))})`);
}
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] }, limits: { childRetryMaxAttempts: 10 },
    script: (model, stage, n, emit) => { setTimeout(() => emit(retry(1, 40000)), 5); setTimeout(() => emit(retry(2, 40000)), 15); return { settleAfterMs: 60 }; } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && creates(events).length === 1, "summed wait: 2 x 40 s stays under the limit");
}

// (c) a retry that is not a rate limit never stops the child early, however far or often.
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] },
    script: (model, stage, n, emit) => {
      for (let i = 1; i <= 5; i++) setTimeout(() => emit(retry(i, 300000, "fetch failed: ECONNRESET")), 5 * i);
      return { settleAfterMs: 80 };
    } });
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && creates(events).length === 1 && aborts(events) === 0, `non-rate-limit: no early stop (creates ${creates(events).length}, aborts ${aborts(events)})`);
}

// (1) An abort the host did not acknowledge leaves the child running: no other child starts next to it.
const IMPLEMENTER = [{ id: "s1", purpose: "implement", role: "implementer", recommended_lane: "plan", model_tier: "free" }];
{
  // read stage: the stage fails like the timeout path, a second session is never created
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] }, abortResult: false,
    script: (model, stage, n, emit) => { setTimeout(() => emit(retry(1, 120000)), 10); return "hang"; } });
  const out = await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  ok(out.metadata.state !== "done" && creates(events).length === 1 && run.activeChildren.size === 1 && run.stages[0].status !== "passed",
    `unacknowledged abort (read): no second child while the first is active (state ${out.metadata.state}, creates ${JSON.stringify(creates(events))}, active ${run.activeChildren.size})`);
}
{
  // write stage: blocked with a clear reason
  const { mgr, events } = harness({ stages: IMPLEMENTER, alternates: { implementer: ["otherFam"] }, abortResult: false,
    script: (model, stage, n, emit) => { setTimeout(() => emit(retry(1, 120000)), 10); return "hang"; } });
  const out = await mgr.start(CTX_W, { op: "start" });
  const run = lastRun(mgr);
  const s1 = run.stages[0];
  ok(out.metadata.state !== "done" && creates(events).length === 1 && run.activeChildren.size === 1 && s1.status === "blocked" && s1.errors.some((e) => /could not stop the rate-limited child; not starting another writer on the same tree/.test(e)),
    `unacknowledged abort (write): blocked, one session, child still active (state ${out.metadata.state}, status ${s1.status}, creates ${JSON.stringify(creates(events))}, ${JSON.stringify(s1.errors)})`);
}
{
  // wait branch: no other route, a Retry-After wait follows; acknowledged -> retried on the same route, unacknowledged -> not started
  const limits = { childRetryMaxWaitMs: 1000 };
  const script = (model, stage, n, emit) => { if (n === 1) { setTimeout(() => emit(retry(1, 1500)), 10); return "hang"; } return { settleAfterMs: 0 }; };
  const good = harness({ alternates: {}, limits, script });
  const goodOut = await good.mgr.start(CTX, { op: "start" });
  ok(goodOut.metadata.state === "done" && JSON.stringify(creates(good.events)) === JSON.stringify(["plan", "plan"]), `wait branch: an acknowledged abort then the wait, the same route retries (got ${JSON.stringify(creates(good.events))})`);
  const stuck = harness({ alternates: {}, limits, abortResult: false, script });
  const stuckOut = await stuck.mgr.start(CTX, { op: "start" });
  ok(stuckOut.metadata.state !== "done" && creates(stuck.events).length === 1 && lastRun(stuck.mgr).activeChildren.size === 1, `wait branch: an unacknowledged abort starts nothing (state ${stuckOut.metadata.state}, creates ${creates(stuck.events).length})`);
}

// (2) A free-route switch does not use up the attempt a Retry-After wait needs: both free routes throttled for 300 ms, default wait mode.
{
  const { mgr, events } = harness({ alternates: { planner: ["otherFam"] }, escalation: { mode: "auto", onFreeUnavailable: "wait" },
    script: (model, stage, n, emit) => {
      if (n > 1) return { settleAfterMs: 0 };
      for (let i = 1; i <= 3; i++) setTimeout(() => emit(retry(i, 300)), 5 * i);
      return "hang";
    } });
  const out = await mgr.start(CTX, { op: "start" });
  const s1 = lastRun(mgr).stages[0];
  ok(out.metadata.state === "done" && s1.status === "passed" && s1.attempt === 2 && !s1.errors.some((e) => /no attempt is left/.test(e)) && JSON.stringify(creates(events)) === JSON.stringify(["plan", "other-fam", "other-fam"]),
    `route switch keeps the attempt: both routes throttled, the short Retry-After wait passes (got ${JSON.stringify(creates(events))}, state ${out.metadata.state}, attempt ${s1.attempt}, ${JSON.stringify(s1.errors)})`);
}

// (3) The other free route of a reviewer must pass the independence filter and skip throttled routes; none -> wait / block, never paid.
{
  const REVIEWER = [
    { id: "w", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" },
    { id: "r", purpose: "review", role: "reviewer", depends_on: ["w"], recommended_lane: "review", model_tier: "free" },
  ];
  const { mgr } = harness({ stages: REVIEWER, alternates: { reviewer: ["sameFam", "otherFam"] }, script: () => ({ settleAfterMs: 0 }) });
  await mgr.start(CTX, { op: "start" });
  const run = lastRun(mgr);
  const [author, reviewer] = run.stages;
  const laneOf = (plan) => plan?.alt?.lane ?? null;
  ok(laneOf(mgr._freeUnavailablePlan(reviewer, "free", new Map([["review", null]]), true, new Set(), run)) === "sameFam", "reviewer: without an author in the tree the first other free route is taken");
  author.role = "implementer";
  author.routeFamilies = ["alpha"];
  ok(laneOf(mgr._freeUnavailablePlan(reviewer, "free", new Map([["review", null]]), true, new Set(), run)) === "otherFam", "reviewer: the alternate shares no family with the author (sameFam skipped)");
  ok(mgr._freeUnavailablePlan(reviewer, "free", new Map([["review", null], ["otherFam", 120000]]), true, new Set(), run) === null, "reviewer: no independent route left (the throttled one is skipped) -> wait / block as before, no alternate");
  ok(mgr._freeUnavailablePlan(reviewer, "free", new Map([["review", null], ["otherFam", 120000]]), true, new Set(), run)?.move !== true, "reviewer: wait mode never moves to a paid band");
}

// (4) Early stop only where it is safe: a free read stage on the count / sum, a paid-band or writing stage only on a far next retry.
{
  const spy = (extra) => ({ stopping: false, retryAttempt: 0, retryWaitMs: 0, stopped: null, stop(kind, outcome) { this.stopping = true; this.stopped = outcome; }, ...extra });
  const mgr = harness({ script: () => "hang" }).mgr;
  const feed = (child, statuses) => { for (const s of statuses) mgr._onChildStatus(child, s); return child; };
  const three = [retry(1, 1000), retry(2, 1000), retry(3, 1000)];
  ok(feed(spy({ farOnly: false }), three).stopped !== null, "early stop: a free read stage stops on the attempt count");
  ok(feed(spy({ farOnly: true }), three).stopped === null, "early stop: a paid-band / writing stage is not stopped on the attempt count");
  const sum = [retry(1, 40000), retry(2, 40000), retry(3, 40000)];
  mgr.limits.childRetryMaxAttempts = 10;
  ok(feed(spy({ farOnly: false }), sum).stopped !== null && feed(spy({ farOnly: true }), sum).stopped === null, "early stop: the summed waits stop a free stage only");
  const far = feed(spy({ farOnly: true }), [retry(1, 120000)]);
  ok(far.stopped?.providerRetry && far.stopped.retryAfterMs > 100000, "early stop: a paid-band / writing stage is stopped when the next retry is far");
  // where the flag comes from
  const farOnlyOf = async (role, stage, isWrite) => {
    const m = harness({ script: () => "hang" }).mgr;
    let flag;
    m.v2.session.watchStatus = () => () => {};
    m.v2.session.prompt = async () => { flag = [...run.activeChildren.values()][0].farOnly; return textReply(planResult("s1")); };
    const run = { activeChildren: new Map(), diagnostics: [], stages: [], state: "running" };
    await m._promptChild(run, { sessionID: "ses_x" }, role, { stage, isWrite });
    return flag;
  };
  ok(await farOnlyOf("planner", { band: "free" }, false) === false, "early stop flag: a free read stage");
  ok(await farOnlyOf("planner", { band: "included" }, false) === true && await farOnlyOf("planner", { band: "priced" }, false) === true, "early stop flag: a paid band");
  ok(await farOnlyOf("implementer", { band: "free" }, true) === true, "early stop flag: a writing stage");
}
{
  // end to end: a writing stage on the free band with short throttles is left to OpenCode (it settles, no abort)
  const { mgr, events } = harness({ stages: IMPLEMENTER, alternates: { implementer: ["otherFam"] },
    script: (model, stage, n, emit) => { for (let i = 1; i <= 3; i++) setTimeout(() => emit(retry(i, 1000)), 5 * i); return { settleAfterMs: 80 }; } });
  await mgr.start(CTX_W, { op: "start" });
  ok(aborts(events) === 0, `writing stage: three short throttles do not stop the child (aborts ${aborts(events)})`);
}

// (5) The counters restart when the child leaves the retry state; (6) retryAfterMs comes only from a real `next`.
{
  const mgr = harness({ script: () => "hang" }).mgr;
  mgr.limits.childRetryMaxAttempts = 3;
  const child = { stopping: false, retryAttempt: 0, retryWaitMs: 0, farOnly: false, stopped: null, stop(kind, outcome) { this.stopping = true; this.stopped = outcome; } };
  mgr._onChildStatus(child, retry(1, 1000));
  mgr._onChildStatus(child, retry(2, 1000));
  mgr._onChildStatus(child, { type: "busy" });
  ok(child.retryAttempt === 0 && child.retryWaitMs === 0, "counters: busy resets the attempt and the summed wait");
  mgr._onChildStatus(child, retry(1, 1000));
  mgr._onChildStatus(child, retry(2, 1000));
  ok(child.stopped === null, "counters: two throttles separated by a busy status do not add up to the limit");
  const bare = { stopping: false, retryAttempt: 0, retryWaitMs: 0, farOnly: false, stopped: null, stop(kind, outcome) { this.stopping = true; this.stopped = outcome; } };
  for (let i = 1; i <= 3; i++) mgr._onChildStatus(bare, { type: "retry", attempt: i, message: "429 too many requests" });
  ok(bare.stopped && bare.stopped.retryAfterMs === null, `retryAfterMs: no \`next\` -> null, not a made-up backoff (got ${bare.stopped?.retryAfterMs})`);
  const real = { ...bare, stopping: false, retryAttempt: 0, retryWaitMs: 0, stopped: null };
  real.stop = function (kind, outcome) { this.stopping = true; this.stopped = outcome; };
  for (let i = 1; i <= 3; i++) mgr._onChildStatus(real, retry(i, 2000));
  ok(real.stopped && real.stopped.retryAfterMs > 1000 && real.stopped.retryAfterMs <= 2000, `retryAfterMs: a real \`next\` is passed (got ${real.stopped?.retryAfterMs})`);
}

// (8) The status pump: a stream that delivered events resets the tries; when it gives up the watchers are told and a later watcher restarts it.
{
  let subscribed = 0; let mode = "work";
  const client = { event: { subscribe: ({ signal }) => {
    subscribed++;
    if (mode === "fail") return { async *[Symbol.asyncIterator]() { throw new Error("stream down"); } };
    let sent = false;
    return { async *[Symbol.asyncIterator]() {
      if (!sent) { sent = true; yield { type: "session.status", data: { sessionID: "ses_a", status: { type: "busy" } } }; }
    } };
  } } };
  const watch = createStatusWatcher(client, { retryDelayMs: 2, maxTries: 3 });
  const got = []; let lost = 0;
  const stop = watch("ses_a", (s) => got.push(s.type), { onLost: () => { lost++; } });
  await sleep(60);
  ok(subscribed > 3 && lost === 0, `pump: streams that delivered events keep reconnecting past the try limit (subscriptions ${subscribed}, lost ${lost})`);
  mode = "fail";
  await sleep(80);
  ok(lost === 1, `pump: when it gives up the watcher is told once (lost ${lost})`);
  const before = subscribed;
  mode = "work";
  const stop2 = watch("ses_a", (s) => got.push(s.type));
  await sleep(40);
  ok(subscribed > before, "pump: a later watcher restarts the stream");
  stop(); stop2();
}
{
  // the lifecycle records one problem for the lost stream
  const { mgr, problems } = harness({ alternates: {}, script: () => ({ settleAfterMs: 30 }) });
  mgr.v2.session.watchStatus = (id, handler, opts) => { setTimeout(() => opts.onLost(), 5); return () => {}; };
  await mgr.start(CTX, { op: "start" });
  ok(problems.filter((p) => p.code === "STATUS_STREAM_LOST").length === 1 && lastRun(mgr).diagnostics.some((d) => /rate-limit early stop disabled until restart/.test(d)),
    "pump: the lost stream becomes one problem and a run diagnostic");
}

// A host without a status stream keeps the old behaviour (the prompt just settles).
{
  const { mgr, events } = harness({ alternates: {}, script: () => ({ settleAfterMs: 10 }) });
  mgr.v2.session.watchStatus = undefined;
  const out = await mgr.start(CTX, { op: "start" });
  ok(out.metadata.state === "done" && creates(events).length === 1, "no status stream: a normal prompt still works");
}

// (9) A child whose turn ends without a StageResult gets ONE re-ask in the SAME session. Measured 2026-12-12: a read
// stage took two free lanes whose models answered in prose, both routes failed "quality" on an invalid StageResult and
// the run fell back to an included model - while the child had everything it needed in its own context.
{
  const prose = { reply: "I read README.md and AGENTS.md; my findings follow in this paragraph and no JSON object." };
  const { mgr, events } = harness({ alternates: {}, script: (model, stage, n, emit, round) => (round === 1 ? prose : { settleAfterMs: 0 }) });
  const out = await mgr.start(CTX, { op: "start" });
  const stage0 = lastRun(mgr).stages[0];
  ok(out.metadata.state === "done" && stage0.status === "passed" && creates(events).length === 1 && JSON.stringify(rounds(events)) === JSON.stringify([1, 2])
     && (stage0.qualityFailures?.free ?? 0) === 0 && !stage0.errors.some((e) => /invalid StageResult/.test(e)),
    `re-ask: a turn that ends in prose is re-asked once in the same session and passes (creates ${JSON.stringify(creates(events))}, rounds ${JSON.stringify(rounds(events))}, errors ${JSON.stringify(stage0.errors)})`);
  ok(lastRun(mgr).diagnostics.some((d) => /re-ask/.test(d)), `re-ask: the recovery is in the diagnostics (${lastRun(mgr).diagnostics.filter((d) => /re-ask/.test(d))[0] ?? "none"})`);
}
{
  // a result the plugin's own validator rejects (steps as bare numbers) is re-asked once in the same session, with the reason
  const bad = { reply: JSON.stringify({ stageId: "s1", status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: [1, 2], acceptance: ["tests pass"], unverified: [] }) };
  const { mgr, events } = harness({ alternates: {}, script: (model, stage, n, emit, round) => (round === 1 ? bad : { settleAfterMs: 0 }) });
  const out = await mgr.start(CTX, { op: "start" });
  const stage0 = lastRun(mgr).stages[0];
  ok(out.metadata.state === "done" && stage0.status === "passed" && creates(events).length === 1 && JSON.stringify(rounds(events)) === JSON.stringify([1, 2]),
    `re-ask: a StageResult with invalid steps is re-asked once in the same session (rounds ${JSON.stringify(rounds(events))}, errors ${JSON.stringify(stage0.errors)})`);
}
{
  // the re-ask is bounded: when it fails too, the attempt still counts ONE quality failure and the next attempt is a new session
  const { mgr, events } = harness({ alternates: {}, script: (model, stage, n, emit, round) => ({ reply: `prose only, round ${round}` }) });
  const out = await mgr.start(CTX, { op: "start" });
  const stage0 = lastRun(mgr).stages[0];
  ok(out.metadata.state !== "done" && stage0.qualityFailures?.free === 2 && prompts(events).length === 4 && creates(events).length === 2
     && JSON.stringify(rounds(events)) === JSON.stringify([1, 2, 1, 2]),
    `re-ask: bounded - every session is re-asked at most once, so a prose-only model spends one quality failure per attempt (prompts ${prompts(events).length}, creates ${JSON.stringify(creates(events))}, quality ${JSON.stringify(stage0.qualityFailures)})`);
}
{
  // a provider-side structured-output failure is NOT re-asked: the host rejected the shape, another turn changes nothing
  const { mgr, events } = harness({ alternates: {}, script: () => ({ error: { name: "StructuredOutputError", data: { message: "bad schema" } } }) });
  await mgr.start(CTX, { op: "start" });
  ok(prompts(events).every((p) => p.round === 1), `re-ask: a StructuredOutputError is a technical failure and is never re-asked (rounds ${JSON.stringify(rounds(events))})`);
}

if (failed) {
  console.error(`\n${failed} child-retry test(s) FAILED`);
  process.exit(1);
}
console.log("\nall child-retry tests passed");
