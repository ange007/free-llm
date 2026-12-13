// fl-orchestrate tests: the problems journal (problems.js): fingerprint folding, scrubbing, bounds, the StageResult
// environment_issues contract, the run report section, /fl-problems, and the best-effort central send.
import { appendFileSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { homedir, hostname, tmpdir, userInfo } from "node:os";
import { join } from "node:path";
import { assessmentDocument } from "./assessment-fixture.js";
import { legacyConfig } from "./legacy-policy.js";
import { RunManager } from "../runner.js";
import { MANAGED_AGENTS, MANAGED_COMMANDS, expandCommandTemplate } from "../default-config.js";
import { parseEnvelope, validateConfig, validateStageResult } from "../contracts.js";
import { ERR } from "../contracts.js";
import { ProblemJournal, ProblemRecorder, ProblemSender, centralText, fingerprintOf, foldEvents, machineId, normalizeMessage, sanitizeEnvironmentIssues, scrubText, selectKept, suggestFor } from "../problems.js";
// Built at runtime: the public tree carries no uuid- or e-mail-shaped literal (CI greps).
const AT = String.fromCharCode(64);
const FAKE_RUN_A = ["0a1b2c3d", "1111", "2222", "3333", "444455556666"].join("-");
const FAKE_RUN_B = ["99999999", "1111", "2222", "3333", "444455556666"].join("-");

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

const TEMP = mkdtempSync(join(tmpdir(), "tmp-problems-test-"));
process.on("exit", () => rmSync(TEMP, { recursive: true, force: true }));
let dirSeq = 0;
const freshDir = () => join(TEMP, `j${++dirSeq}`);
const SECRET = `sk-${"a1B2c3D4".repeat(4)}`;

// 1) scrubbing -------------------------------------------------------------------------------------------------------
{
  ok(scrubText(`token ${SECRET} leaked`) === "[redacted: credential-shaped text]", "scrub: a credential-shaped text is replaced as a whole");
  ok(scrubText("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123") === "[redacted: credential-shaped text]", "scrub: a bearer header is replaced");
  const home = homedir();
  const withHome = scrubText(`cannot read ${home}/project/file.js`);
  ok(withHome.startsWith("cannot read ~/") && !withHome.includes(home), `scrub: the home path becomes ~ (${withHome})`);
  ok(scrubText("open /home/someone/work/x.txt failed") === "open ~/work/x.txt failed", "scrub: any /home/<user> becomes ~");
  ok(scrubText("open C:\\Users\\someone\\work\\x.txt failed") === "open ~\\work\\x.txt failed", "scrub: any C:\\Users\\<user> becomes ~");
  ok(scrubText("x".repeat(1000)).length === 300 && scrubText("a\u0000b\nc") === "a b c", "scrub: bounded, control characters out");
  ok(!/[\\/]/.test(centralText("failed in ~/work/x.txt and /srv/app/data/y.json and C:\\a\\b\\c")), "central text: no path at all");
}

// 2) fingerprints ------------------------------------------------------------------------------------------------------
{
  const a = fingerprintOf("gateway", "RATE_LIMITED", "assessment error (HTTP 429) for run fl-" + FAKE_RUN_A + " after 35000 ms");
  const b = fingerprintOf("gateway", "RATE_LIMITED", "assessment error (HTTP 429) for run fl-" + FAKE_RUN_B + " after 6000 ms");
  ok(a === b, "fingerprint: numbers and ids are stripped, so repeats fold");
  ok(a !== fingerprintOf("gateway", "RATE_LIMITED", "assessment error (HTTP 500) for run fl-" + FAKE_RUN_B + " after 6000 ms"), "fingerprint: the HTTP status is part of it (429 and 500 do not fold)");
  for (const word of ["stage_timeout", "rate_limited", "fl_orchestrate", "max_tokens"]) ok(normalizeMessage(`hit ${word} here`) === `hit ${word} here`, `normalize: the word ${word} is kept`);
  ok(fingerprintOf("limits", "X", "stage_timeout on lane a") !== fingerprintOf("limits", "X", "rate_limited on lane a"), "fingerprint: stage_timeout and rate_limited stay apart");
  ok(normalizeMessage("call ses_abc12345 and msg_01HZZZZZZZ and req_a1b2c3d4e5 and 0a1b2c3d4e5f") === "call <id> and <id> and <id> and <id>", "normalize: session/message/request ids and hex ids still go");
  ok(fingerprintOf("gateway", "RATE_LIMITED", "x ~/a/b/c.js y") === fingerprintOf("gateway", "RATE_LIMITED", "x /srv/other/place/d.js y"), "fingerprint: paths are stripped");
  ok(fingerprintOf("gateway", "RATE_LIMITED", "m") !== fingerprintOf("gateway", "UNAVAILABLE", "m") && fingerprintOf("gateway", "A", "m") !== fingerprintOf("child", "A", "m"), "fingerprint: kind and code are part of it");
  ok(normalizeMessage("Lane plan-free timed out after 40 ms in ses_abc12345") === "lane plan-free timed out after # ms in <id>", "normalize: lane names stay, numbers and session ids go");
}

// 3) journal: folding, order, bounds -----------------------------------------------------------------------------------
{
  let t = Date.parse("2026-11-25T10:00:00Z");
  const dir = freshDir();
  const j = new ProblemJournal({ dir, now: () => t });
  const mk = (n, run) => ({ kind: "limits", code: "RATE_LIMITED", message: `provider is rate limiting after ${n} ms`, runId: run, role: "planner", lane: "plan-free", source: "runner" });
  const first = j.record(mk(10, "fl-1"));
  t += 60_000;
  const second = j.record(mk(20, "fl-2"));
  t += 60_000;
  j.record(mk(30, "fl-3"));
  t += 60_000;
  j.record(mk(40, "fl-4"));
  j.record({ kind: "child", code: "CHILD_ERROR", message: "other problem", suggestion: "do the thing" });
  ok(first.isNew === true && second.isNew === false, "journal: the first record is new, a repeat is not");
  const [top, other] = j.list({ limit: 10 });
  ok(top.count === 4 && top.kind === "limits", `journal: repeats fold into one entry with count ${top.count}`);
  ok(top.firstSeen === "2026-11-25T10:00:00.000Z" && top.lastSeen === "2026-11-25T10:03:00.000Z", "journal: firstSeen and lastSeen");
  ok(JSON.stringify(top.examples) === JSON.stringify(["fl-2", "fl-3", "fl-4"]), `journal: up to 3 example run ids, newest kept (${JSON.stringify(top.examples)})`);
  ok(other.suggestion === "do the thing" && j.totals().distinct === 2 && j.totals().occurrences === 5, "journal: suggestion kept, totals");
  ok(j.record({ kind: "child", code: "X", message: `leak ${SECRET}` }).entry.message === "[redacted: credential-shaped text]", "journal: a credential-shaped message is stored redacted");
  ok(!readFileSync(j.path, "utf8").includes(SECRET), "journal: the secret never reaches the file");
  ok(j.record({ kind: "child", code: "X", message: "" }) === null, "journal: an empty message is not recorded");
  if (process.platform !== "win32") ok((statSync(j.path).mode & 0o777) === 0o600 && (statSync(dir).mode & 0o777) === 0o700, "journal: file 0600, folder 0700");

  // bound: 5 fingerprints kept, the newest; the file is compacted when it passes the byte limit
  const small = new ProblemJournal({ dir: freshDir(), now: () => t, maxFingerprints: 5, compactBytes: 1500 });
  for (let i = 0; i < 40; i++) { t += 1000; small.record({ kind: "child", code: `C${i}`, message: `distinct problem number ${"x".repeat(i)}`, runId: `fl-${i}` }); }
  const size = statSync(small.path).size;
  ok(size < 1500 + 600, `journal: the file stays bounded by compaction (${size} bytes)`);
  small.compact();
  const kept = small.list({ limit: 50, by: "recent" });
  ok(kept.length === 5 && kept[0].code === "C39" && kept[4].code === "C35", `journal: compaction keeps the newest 5 fingerprints (${kept.map((k) => k.code).join(",")})`);
  // a torn / foreign line does not break reading
  const torn = new ProblemJournal({ dir: freshDir(), now: () => t });
  torn.record({ kind: "child", code: "A", message: "one" });
  (await import("node:fs")).appendFileSync(torn.path, "{not json\n");
  ok(torn.list().length === 1, "journal: a torn line is skipped");
}

// 4) StageResult.environment_issues -------------------------------------------------------------------------------------
{
  const base = { stageId: "s1", status: "pass", summary: "done", evidence: [], findings: [], unverified: [], scope: ["a"], steps: ["b"], acceptance: ["c"] };
  const good = validateStageResult({ ...base, environment_issues: [{ what: "bash denied", tried: "ran pytest", impact: "tests not run", suggestion: "allow pytest" }] }, "s1", "planner");
  ok(good.ok && good.warnings.length === 0, "environment_issues: a valid list passes with no warning");
  ok(validateStageResult(base, "s1", "planner").ok, "environment_issues: it is optional");
  const notArray = validateStageResult({ ...base, environment_issues: "none" }, "s1", "planner");
  ok(notArray.ok && notArray.warnings.length === 1, "environment_issues: a wrong shape is a warning, never a failed stage");
  const bad = validateStageResult({ ...base, environment_issues: [{ tried: "x" }, 7, { what: "w", impact: 3 }] }, "s1", "planner");
  ok(bad.ok && bad.warnings.length === 3, `environment_issues: bad items are warnings (${bad.warnings.length})`);
  const many = validateStageResult({ ...base, environment_issues: Array.from({ length: 7 }, (_, i) => ({ what: `w${i}`, tried: "", impact: "" })) }, "s1", "planner");
  ok(many.ok && many.warnings.some((w) => /max 5/.test(w)), "environment_issues: more than 5 items is a warning");
  const needs = validateStageResult({ stageId: "s1", status: "needs_input", summary: "asks", questions: [{ question: "Q?", options: [{ label: "a" }, { label: "b" }] }], environment_issues: "x" }, "s1", "planner");
  ok(needs.ok && needs.warnings.length === 1, "environment_issues: also reported on a needs_input result");
  const clean = sanitizeEnvironmentIssues([{ what: "w".repeat(500), tried: `try ${SECRET}`, impact: "i", suggestion: "s" }, { tried: "no what" }, "x", ...Array.from({ length: 9 }, () => ({ what: "more" }))]);
  ok(clean.length === 3 && clean[0].what.length === 300 && clean[0].tried === "[redacted: credential-shaped text]" && clean[0].suggestion === "s", "environment_issues: sanitized (bounded, scrubbed, only the first 5 items looked at, wrong items dropped)");
}

// 5) config and /fl-problems parsing ------------------------------------------------------------------------------------
{
  const base = { schemaVersion: 1, enabled: true };
  ok(validateConfig({ ...base, problems: { enabled: true, central: false } }).ok, "config: problems {enabled, central} is valid");
  ok(!validateConfig({ ...base, problems: { enabled: "yes" } }).ok && !validateConfig({ ...base, problems: { other: true } }).ok && !validateConfig({ ...base, problems: [] }).ok, "config: wrong problems values and unknown keys are refused");
  ok(MANAGED_COMMANDS["fl-problems"]?.agent === "fl-coordinator", "command: /fl-problems is a managed command");
  const text = expandCommandTemplate("fl-problems", "/fl-problems 5");
  const parsed = parseEnvelope(text);
  ok(parsed?.op === "problems" && parsed.limit === 5, `command: the envelope parses (op problems, limit ${parsed?.limit})`);
  ok(parseEnvelope(expandCommandTemplate("fl-problems", ""))?.limit === 10 && parseEnvelope(expandCommandTemplate("fl-problems", "999"))?.limit === 50, "command: default limit 10, at most 50");
  ok(/op=problems/.test(MANAGED_AGENTS["fl-coordinator"].prompt) && /Problems noticed/.test(MANAGED_AGENTS["fl-coordinator"].prompt), "coordinator prompt: names op=problems and the Problems noticed section");
  ok(/lane "plan-free"/.test(suggestFor({ kind: "child", code: "CHILD_ERROR", message: "session.create returned no id", lane: "plan-free" })) && suggestFor({ kind: "child", code: "X", message: "odd" }) === undefined, "suggestions: a known cause gets a proposal, an unknown one none");
  // Measured 2026-12-12: a run report listed an invalid StageResult and a provider 400 with no proposal at all.
  ok(/re-ask/.test(suggestFor({ kind: "stage_result", code: "INVALID_STAGE_OUTPUT", message: 'invalid StageResult after 2 attempt(s): no valid final JSON object in output (lane code)' })), "suggestions: an invalid StageResult proposes the re-ask and a smaller scope");
  ok(/lane/.test(suggestFor({ kind: "child", code: "CHILD_ERROR", message: "child error: provider.invalid-request", lane: "code-free" })), "suggestions: a rejected provider request proposes another lane");
}

// 6) the manager: hooks, report section, /fl-problems -------------------------------------------------------------------
const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 65536, outputTokens: 8192, ...extra });
const SNAPSHOT = { schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(), lanes: { plan: lane({ families: ["alpha"] }) } };
const CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: { providerId: "free-llm", lanes: { plan: "plan" }, capabilityMaxAgeSec: 86400, escalation: { mode: "auto" } },
  limits: { stageTimeoutMs: 40, parallelReadStages: 1 },
};
const planResult = (id, extra = {}) => JSON.stringify({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["s"], acceptance: ["tests pass"], unverified: [], ...extra });
const CTX = { sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" };
const envelope = (text) => ({
  msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
  msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text }] },
});
const PLANNER = [{ id: "s1", purpose: "plan", role: "planner", recommended_lane: "plan", model_tier: "free" }];
let seq = 0;
function harness({ reply, recorder, assessResult, text = "[FL-ORCHESTRATE v1\nop=run\nargs=fix the parser\n]", sessionID = "ses_root" }) {
  const messages = envelope(text);
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async () => ({ id: `ses_pr_${++seq}` }),
      prompt: async (args) => reply(args.parts[0].text.match(/stage: ([^ ]+)/)?.[1]),
      messages: async ({ sessionID: id }) => [{ info: { role: "assistant", sessionID: id }, parts: [] }],
      diff: async () => [],
      abort: async () => true,
    },
  };
  const d = assessmentDocument(PLANNER, "plan_execute");
  const mgr = new RunManager({
    store: false, problems: recorder,
    client: { session: { message: async ({ path }) => ({ data: messages[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: TEMP, worktree: TEMP, config: legacyConfig(CONFIG, d.recommendation?.stages),
    assessment: { assess: async () => assessResult ?? { ok: true, doc: d, diagnostics: {} } },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  return { mgr, ctx: { ...CTX, sessionID } };
}
const text = (value) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: value }] });
{
  // a stage that times out on every attempt: orchestrator-side problems are recorded, the report has the section
  const recorder = new ProblemRecorder({ dir: freshDir() });
  const { mgr, ctx } = harness({ recorder, reply: () => new Promise(() => {}) });
  const out = await mgr.start(ctx, { op: "start" });
  ok(out.metadata.state === "failed", "manager: the run fails on a stage timeout with no alternate route (as before)");
  const list = recorder.list({ limit: 20 });
  const timeout = list.find((e) => e.kind === "timeout");
  ok(timeout && timeout.count === 1 && timeout.code === "STAGE_TIMEOUT" && timeout.role === "planner" && timeout.lane === "plan" && timeout.model === "plan", `manager: the stage timeout is recorded with role, lane and model (${JSON.stringify(timeout)})`);
  ok(typeof timeout?.suggestion === "string" && /native tool activity/.test(timeout.suggestion), "manager: the timeout carries a proposal");
  ok(/## Problems noticed/.test(out.output) && /\[new\] timeout\/STAGE_TIMEOUT/.test(out.output) && /proposal: check retry and native tool activity/.test(out.output), `manager: the report has a Problems noticed section (new)\n${out.output.split("\n").filter((l) => /Problems|timeout|proposal/.test(l)).join("\n")}`);
  // the same problem in the next run is a repeat
  const second = harness({ recorder, reply: () => new Promise(() => {}), sessionID: "ses_root2" });
  second.mgr.problems = recorder;
  const out2 = await second.mgr.start(second.ctx, { op: "start" });
  ok(/\[seen before, \d+x in total\] timeout\/STAGE_TIMEOUT/.test(out2.output), "manager: a repeat in another run reads as seen before, with the journal count");
  // /fl-problems
  const cmd = harness({ recorder, reply: () => null, text: "[FL-ORCHESTRATE v1\nop=problems\nargs=3\n]" });
  const shown = await cmd.mgr.problemsOp(cmd.ctx, { op: "problems" });
  ok(/problems journal - \d+ distinct/.test(shown.output) && /\[2x\] timeout\/STAGE_TIMEOUT/.test(shown.output) && /proposal: check retry and native tool activity/.test(shown.output), `/fl-problems: shows the top problems with counts and proposals\n${shown.output}`);
  const wrongAgent = await cmd.mgr.problemsOp({ ...cmd.ctx, agent: "build" }, { op: "problems" });
  ok(/OUT_OF_SCOPE/.test(wrongAgent.output), "/fl-problems: only the fl-coordinator agent may call it");
  ok(recorder.list({ limit: 50 }).some((e) => e.kind === "refused" && e.code === "OUT_OF_SCOPE"), "manager: a refused command is itself a problem");
  const gui = cmd.mgr.problemsList(5);
  ok(gui.ok && gui.enabled && gui.problems[0].count >= 2 && !("examples" in gui.problems[0]), "GUI list: read-only summary of the journal");
}
{
  // assessment unavailable: a gateway problem with the HTTP status; the run still ends as before
  const recorder = new ProblemRecorder({ dir: freshDir() });
  const { mgr, ctx } = harness({ recorder, reply: () => text(planResult("s1")),
    assessResult: { ok: false, degraded: true, code: "RATE_LIMITED", message: "assessment error (HTTP 429)", diagnostics: { status: 429, retryAfter: "30" } } });
  const out = await mgr.start(ctx, { op: "start" });
  ok(out.metadata.state === "blocked" || /blocked|unavailable/.test(out.output), `manager: the run is blocked as before (${out.metadata.state})`);
  const e = recorder.list({ limit: 5 })[0];
  ok(e?.kind === "gateway" && e.code === "RATE_LIMITED" && /429/.test(e.message) && /rate limiting/.test(e.suggestion ?? ""), `manager: a gateway 429 is recorded with a proposal (${JSON.stringify(e)})`);
}
{
  // a stage reports environment issues: recorded with source "stage", the status stays pass; invalid items change nothing
  const recorder = new ProblemRecorder({ dir: freshDir() });
  const { mgr, ctx } = harness({ recorder, reply: (id) => text(planResult(id, { environment_issues: [
    { what: "bash tool is denied", tried: "ran npm test", impact: "tests were not run", suggestion: "allow npm test for the tester" }, { tried: "no what" }, `leak ${SECRET}`] })) });
  const out = await mgr.start(ctx, { op: "start" });
  ok(out.metadata.state === "done" && mgr.runs.values().next().value.stages[0].status === "passed", "stage report: environment_issues never change the status");
  const e = recorder.list({ limit: 5 }).find((x) => x.source === "stage");
  ok(e?.kind === "environment" && /bash tool is denied \| tried: ran npm test \| impact: tests were not run/.test(e.message) && e.suggestion === "allow npm test for the tester" && e.role === "planner", `stage report: recorded as a problem with source stage (${JSON.stringify(e)})`);
  ok(/\(reported by a stage\)/.test(out.output) && /## Problems noticed/.test(out.output), "stage report: the run report lists it");
  ok(!readFileSync(recorder.path, "utf8").includes(SECRET), "stage report: nothing credential-shaped is stored");
  const brief = mgr._handoff(mgr.runs.values().next().value, mgr.runs.values().next().value.stages[0], "planner", false);
  ok(/environment_issues/.test(brief) && /even when you cannot fix it/.test(brief), "stage brief: one line tells the stage agent to report such problems");
}
{
  // problems.enabled = false: no journal, no section, nothing breaks
  const { mgr, ctx } = harness({ recorder: null, reply: () => text(planResult("s1")) });
  const out = await mgr.start(ctx, { op: "start" });
  ok(out.metadata.state === "done" && !/Problems noticed/.test(out.output), "off: without a journal the run is unchanged");
  ok(/journal is off/.test(mgr.problemsText()) && mgr.problemsList().enabled === false, "off: /fl-problems says the journal is off");
}

// 7) central sending: best effort, rate limited -------------------------------------------------------------------------
{
  let t = Date.parse("2026-11-25T10:00:00Z");
  const calls = [];
  const fetchOk = async (url, init) => { calls.push({ url, init }); return { ok: true, status: 200 }; };
  const assessment = { url: "http://gateway.example:4100/v1/task-assessment", getToken: () => "tok-for-the-test-1234567890" };
  const dir = freshDir();
  const rec = new ProblemRecorder({ dir, assessment, central: true, fetchImpl: fetchOk, now: () => t, debounceMs: 0, version: "9.9.9", platform: "testos", machine: "m".repeat(16) });
  ok(rec.central === true, "central: on with a configured assessment URL");
  const problem = (n) => ({ kind: "gateway", code: "RATE_LIMITED", message: `assessment error (HTTP 429) after ${n} ms in ${homedir()}/proj/file.js`, runId: "fl-aaa", role: "planner", lane: "plan" });
  rec.record(problem(1));
  rec.record(problem(2)); // same fingerprint, same tick: one entry in the batch
  await rec.flush();
  ok(calls.length === 1 && calls[0].url === "http://gateway.example:4100/v1/orchestrate-problems", `central: one POST to the door on the assessment origin (${calls[0]?.url})`);
  const body = JSON.parse(calls[0].init.body);
  ok(calls[0].init.method === "POST" && calls[0].init.headers.Authorization === "Bearer tok-for-the-test-1234567890" && calls[0].init.redirect === "manual", "central: same bearer token, POST, no redirects");
  ok(body.schema === 1 && body.client.version === "9.9.9" && body.client.platform === "testos" && body.client.machine === "m".repeat(16) && body.problems.length === 1 && body.problems[0].count === 2, `central: client info, one folded problem (count ${body.problems[0]?.count})`);
  // `source` is an enum ("runner", "stage", "setup"); a user named like one of them is not a leak
  const raw = calls[0].init.body.replace(/"source":"(?:runner|stage|setup)"/g, "");
  let user = ""; try { user = userInfo().username; } catch { /* none */ }
  ok(!raw.includes(homedir()) && !raw.includes(hostname()) && (!user || user.length < 3 || !raw.includes(user)) && !/[\\/]proj/.test(raw), "central: no user name, host name or path in the payload");
  rec.record(problem(3));
  await rec.flush();
  ok(calls.length === 1, "central: at most one send per fingerprint per hour");
  t += 61 * 60 * 1000;
  rec.record(problem(4));
  await rec.flush();
  ok(calls.length === 2 && JSON.parse(calls[1].init.body).problems[0].count === 2, `central: after an hour it sends again, with the new occurrences only (count ${JSON.parse(calls[1].init.body).problems[0]?.count})`);
  ok(existsSync(join(dir, "problems-sent.json")), "central: the last-send state is kept, so a restart does not re-flood");
  const reborn = new ProblemRecorder({ dir, assessment, central: true, fetchImpl: fetchOk, now: () => t, debounceMs: 0 });
  reborn.record(problem(5));
  await reborn.flush();
  ok(calls.length === 2, "central: the rate limit survives a restart");
}
{
  // failures never fail anything: a rejecting fetch, an HTTP 500, no token, no URL, central off
  let t = Date.parse("2026-11-25T10:00:00Z");
  const assessment = { url: "http://gateway.example:4100/v1/task-assessment", getToken: () => "tok-for-the-test-1234567890" };
  for (const [label, fetchImpl, a, central] of [
    ["fetch rejects", async () => { throw new Error("connect ECONNREFUSED"); }, assessment, true],
    ["HTTP 500", async () => ({ ok: false, status: 500 }), assessment, true],
    ["no token", async () => { throw new Error("must not be called"); }, { ...assessment, getToken: () => null }, true],
    ["no assessment url", async () => { throw new Error("must not be called"); }, { getToken: () => "x" }, true],
    ["central off", async () => { throw new Error("must not be called"); }, assessment, false],
  ]) {
    const logs = [];
    const rec = new ProblemRecorder({ dir: freshDir(), assessment: a, central, fetchImpl, now: () => t, debounceMs: 0, log: (m) => logs.push(m) });
    let threw = false;
    try { rec.record({ kind: "child", code: "CHILD_ERROR", message: "boom" }); await rec.flush(); } catch { threw = true; }
    ok(!threw && rec.list().length === 1, `central: ${label}: recording still works and nothing throws`);
  }
  // a run is not slowed or failed by a hanging central endpoint: record() returns at once
  const slow = new ProblemRecorder({ dir: freshDir(), assessment, central: true, fetchImpl: () => new Promise(() => {}), now: () => t, debounceMs: 0 });
  const started = Date.now();
  slow.record({ kind: "child", code: "CHILD_ERROR", message: "boom" });
  ok(Date.now() - started < 200, "central: record() never waits for the network");
  const { mgr, ctx } = harness({ recorder: new ProblemRecorder({ dir: freshDir(), assessment, central: true, fetchImpl: async () => { throw new Error("down"); }, debounceMs: 0 }), reply: () => new Promise(() => {}) });
  const out = await mgr.start(ctx, { op: "start" });
  ok(out.metadata.state === "failed" && /Problems noticed/.test(out.output), "central: a failing central endpoint does not change the run's outcome");
  const sender = new ProblemSender({ url: "http://gateway.example:4100/v1/task-assessment", getToken: () => "t", fetchImpl: async () => ({ ok: true }), now: () => t });
  ok(sender.url === "http://gateway.example:4100/v1/orchestrate-problems", "central: the URL is derived from the assessment origin");
}

// 8) review fixes --------------------------------------------------------------------------------------------------------
{
  // central and local scrubbing: the reviewer's probes
  const probes = [
    ["http://gw.corp.example.com:4100/v1/x?token=abcdef123456", (t) => t === "http://<host>/v1/x"],
    ["https://john:hunter2pass" + AT + "git.example.com/repo", (t) => t === "https://<host>/repo" && !/john|hunter2|example/.test(t)],
    ["password=hunter2 token=abc123", (t) => !/hunter2|abc123/.test(t) && /password=<redacted> token=<redacted>/.test(t)],
    ["cookie: sessionid9 and session: abcdef", (t) => !/sessionid9|abcdef/.test(t)],
    ["Bearer abcdefghijklmnopqrstuvwxyz012345", (t) => !/abcdefghij/.test(t) && /Bearer <redacted>/.test(t)],
    ["someuser" + AT + "build-box.lan", (t) => !/someuser|build-box/.test(t)],
    ["a.b" + AT + "example.com", (t) => !/a\.b|example/.test(t)],
    ["C:\\\\Users\\\\John Smith\\\\x", (t) => !/John|Smith/.test(t) && t.startsWith("~")],
    ["C:\\Users\\John Smith\\x", (t) => !/John|Smith/.test(t) && t.startsWith("~")],
    [`could not reach gw.corp.example.com or ${["10", "1", "2", "3"].join(".")}:8080`, (t) => !/corp|[0-9]\.1\.2\.3/.test(t) && (t.match(/<host>/g) ?? []).length === 2],
    ["use localhost:4000 and http://127.0.0.1:4000/v1/x?a=b", (t) => t === "use localhost:4000 and http://127.0.0.1:4000/v1/x"],
  ];
  for (const [input, good] of probes) {
    const local = scrubText(input);
    const central = centralText(local);
    ok(good(local), `scrub (journal): ${input} -> ${local}`);
    ok(!/(?:abcdef123456|hunter2|john:|someuser|build-box|a\.b@|John Smith|corp\.example)/.test(central), `scrub (central): ${input} -> ${central}`);
  }
  ok(scrubText("max_tokens=4096 in src/problems.test.js (v1.2)") === "max_tokens=4096 in src/problems.test.js (v1.2)", "scrub: file names, versions and token counts are not treated as hosts or secrets");
  ok(scrubText("runner error: boom\nat Object.<anonymous> (/srv/app/x.js:1)\nsecond") === "runner error: boom", "scrub: a raw runner error keeps only its first line");
  const j = new ProblemJournal({ dir: freshDir() });
  ok(j.record({ kind: "child", code: "X", message: "see https://u:p" + AT + "gw.example.com/a?token=zz9 and someuser" + AT + "build-box.lan" }).entry.message === "see https://<host>/a and <email>", "journal: the stored text is scrubbed the same way");
}
{
  // fold: the suggestion is the newest one of THIS fingerprint, never another's
  const ev = (fp, ts, suggestion, message = "m") => ({ fp, ts, kind: "child", code: "X", message, ...(suggestion ? { suggestion } : {}) });
  const map = foldEvents([ev("aaa", "2026-01-01T00:00:03Z", "new advice"), ev("aaa", "2026-01-01T00:00:01Z", "old advice"), ev("bbb", "2026-01-01T00:00:05Z", "other advice"), ev("aaa", "2026-01-01T00:00:04Z", undefined, "newer without")]);
  ok(map.get("aaa").suggestion === "new advice" && map.get("bbb").suggestion === "other advice" && !("_suggestionAt" in map.get("aaa")), "fold: the suggestion of the newest event that has one, per fingerprint");
  ok(foldEvents([ev("ccc", "2026-01-01T00:00:01Z", undefined)]).get("ccc").suggestion === undefined, "fold: no suggestion is carried in from another message");
}
{
  // eviction: stage-reported entries are capped apart and evicted by (count, age); real problems stay
  let t = Date.parse("2026-11-25T10:00:00Z");
  const j = new ProblemJournal({ dir: freshDir(), now: () => t, maxFingerprints: 10, compactBytes: 1e9, maxStageFingerprints: 3 });
  for (let i = 0; i < 6; i++) { t += 1000; j.record({ kind: "child", code: `REAL${i}`, message: `real problem ${"y".repeat(i)}` }); }
  for (let i = 0; i < 30; i++) { t += 1000; j.record({ kind: "environment", code: "STAGE_REPORTED", source: "stage", message: `stage text ${"z".repeat(i)}` }); }
  j.record({ kind: "environment", code: "STAGE_REPORTED", source: "stage", message: `stage text ${"z".repeat(2)}` });
  j.compact();
  const all = j.list({ limit: 50 });
  const stage = all.filter((e) => e.source === "stage");
  ok(all.length === 9 && stage.length === 3 && all.filter((e) => e.source !== "stage").length === 6, `eviction: 6 real kept, stage capped at 3 (${all.length} entries, ${stage.length} stage)`);
  ok(stage.some((e) => e.count === 2), "eviction: a repeated stage entry (higher count) outlives a newer one-off");
  const kept = selectKept([{ source: "stage", count: 9, lastSeen: "b" }, { source: "runner", count: 1, lastSeen: "a" }, { source: "runner", count: 1, lastSeen: "c" }], 2, 5);
  ok(kept.length === 2 && kept.every((e) => e.source === "runner"), "eviction: stage entries never push a real problem out");
  // multi-byte text over the byte bound but nothing to fold: no rewrite on every record
  const multi = new ProblemJournal({ dir: freshDir(), now: () => t, maxFingerprints: 100, compactBytes: 2000 });
  for (let i = 0; i < 12; i++) { t += 1000; multi.record({ kind: "child", code: `C${i}`, message: `${String.fromCodePoint(0x4e2d).repeat(120)} ${i}` }); }
  const inode = statSync(multi.path).ino;
  for (let i = 12; i < 24; i++) { t += 1000; multi.record({ kind: "child", code: `C${i}`, message: `${String.fromCodePoint(0x4e2d).repeat(120)} ${i}` }); }
  ok(statSync(multi.path).size > 2000 && statSync(multi.path).ino === inode && multi.totals().distinct === 24, "compaction: a file over the byte bound only through multi-byte text is not rewritten per record");
  // repeated rows of one problem do get folded (row count over the entries to keep)
  const rep = new ProblemJournal({ dir: freshDir(), now: () => t, maxFingerprints: 50, compactBytes: 300 });
  for (let i = 0; i < 40; i++) { t += 1000; rep.record({ kind: "child", code: "SAME", message: "the same long problem text ".repeat(8), runId: `fl-${i}` }); }
  ok(readFileSync(rep.path, "utf8").trim().split("\n").length <= 7 && rep.totals().occurrences === 40, "compaction: repeats are folded once the row count says so, counts intact");
}
{
  // lock: a stale lockfile is broken, the append still lands; the lock is gone afterwards
  const dir = freshDir();
  const j = new ProblemJournal({ dir });
  j.record({ kind: "child", code: "A", message: "first" });
  writeFileSync(j.lockPath, "99999");
  const old = new Date(Date.now() - 60_000);
  utimesSync(j.lockPath, old, old);
  j.record({ kind: "child", code: "B", message: "second" });
  ok(j.totals().distinct === 2 && !existsSync(j.lockPath), "lock: a stale lockfile does not block, and the lock is released");
  // two processes appending (and compacting) at once lose nothing
  const modulePath = fileURLToPath(new URL("../problems.js", import.meta.url));
  const code = `import { ProblemJournal } from ${JSON.stringify(modulePath)};
    const j = new ProblemJournal({ dir: ${JSON.stringify(dir)}, compactBytes: 400, maxFingerprints: 50 });
    for (let i = 0; i < 40; i++) j.record({ kind: "child", code: "CONC", message: "concurrent writer message that is long enough to pass the byte bound quickly" });`;
  const child = spawn(process.execPath, ["--input-type=module", "-e", code], { stdio: "ignore" });
  const exited = new Promise((resolve) => child.on("exit", resolve));
  const mine = new ProblemJournal({ dir, compactBytes: 400, maxFingerprints: 50 });
  for (let i = 0; i < 40; i++) mine.record({ kind: "child", code: "CONC", message: "concurrent writer message that is long enough to pass the byte bound quickly" });
  await exited;
  const conc = mine.list({ limit: 50 }).find((e) => e.code === "CONC");
  ok(conc?.count === 80 && !existsSync(mine.lockPath), `lock: two processes recording and compacting lose nothing (${conc?.count} of 80)`);
}
{
  // machine id: random, kept once in the state root (0600), never derived from host or user
  const dir = freshDir();
  const id = machineId(dir);
  let user = ""; try { user = userInfo().username; } catch { /* none */ }
  ok(/^[0-9a-f]{16}$/.test(id) && machineId(dir) === id && readFileSync(join(dir, "machine-id"), "utf8").trim() === id, "machine id: random, stored once, stable");
  if (process.platform !== "win32") ok((statSync(join(dir, "machine-id")).mode & 0o777) === 0o600, "machine id: file 0600");
  ok(machineId(freshDir()) !== id && !id.includes(hostname().toLowerCase()) && (!user || !id.includes(user.toLowerCase())), "machine id: another install has another id, nothing derived from host or user");
  const sender = new ProblemSender({ url: "http://gateway.example:4100/v1/task-assessment", getToken: () => "t", statePath: join(freshDir(), "problems-sent.json") });
  ok(/^[0-9a-f]{16}$/.test(sender.machine), "machine id: the sender uses it");
}
{
  // central: a stage's free text never leaves; a failed send is not marked as sent and keeps its delta; state is written atomically
  let t = Date.parse("2026-11-25T10:00:00Z");
  const bodies = [];
  let mode = "fail";
  const fetchImpl = async (url, init) => { bodies.push(JSON.parse(init.body)); if (mode === "fail") return { ok: false, status: 500 }; return { ok: true, status: 200 }; };
  const assessment = { url: "http://gateway.example:4100/v1/task-assessment", getToken: () => "tok-for-the-test-1234567890" };
  const dir = freshDir();
  const rec = new ProblemRecorder({ dir, assessment, central: true, fetchImpl, now: () => t, debounceMs: 0, machine: "a".repeat(16) });
  const stageText = "bash tool denied for john.smith" + AT + "corp.example.com at /srv/secret/path";
  rec.record({ kind: "environment", code: "STAGE_REPORTED", source: "stage", message: `${stageText} | tried: npm test`, suggestion: "ask admin at it.corp.example.com", role: "tester", lane: "plan-free", runId: "fl-run-9" });
  rec.record({ kind: "gateway", code: "RATE_LIMITED", message: "assessment error (HTTP 429) at http://gw.corp.example.com:4100/v1/x?token=abcdef123456", runId: "fl-run-9" });
  await rec.flush();
  const first = bodies[0].problems;
  const stageOut = first.find((x) => x.source === "stage");
  ok(stageOut && stageOut.message === "stage reported an environment issue" && !("suggestion" in stageOut) && stageOut.role === "tester" && stageOut.lane === "plan-free" && stageOut.kind === "environment" && stageOut.code === "STAGE_REPORTED", `central: a stage entry carries only kind/code/count/role/lane and a generic line (${JSON.stringify(stageOut)})`);
  ok(!JSON.stringify(first).match(/john|corp|srv|secret|abcdef123456|npm test/), "central: nothing of the stage text or the URL's host/query is in the payload");
  ok(existsSync(join(dir, "problems-sent.json")) === false, "central: a failed send (HTTP 500) writes no sent-state");
  rec.record({ kind: "gateway", code: "RATE_LIMITED", message: "assessment error (HTTP 429) at http://gw.corp.example.com:4100/v1/x?token=abcdef123456", runId: "fl-run-9" });
  await rec.flush();
  ok(bodies.length === 1, "central: after a failure the sender backs off for a while");
  t += 5 * 60 * 1000;
  mode = "ok";
  rec.record({ kind: "gateway", code: "RATE_LIMITED", message: "assessment error (HTTP 429) at http://gw.corp.example.com:4100/v1/x?token=abcdef123456", runId: "fl-run-9" });
  await rec.flush();
  const retry = bodies[1].problems.find((x) => x.code === "RATE_LIMITED");
  ok(bodies.length === 2 && retry.count === 3, `central: the retry carries the whole delta since the last 2xx (count ${retry?.count})`);
  const saved = JSON.parse(readFileSync(join(dir, "problems-sent.json"), "utf8"));
  ok(Object.keys(saved).length === 1 && readdirSync(dir).filter((f) => f.endsWith(".tmp")).length === 0, "central: after a 2xx the sent-state is written (temp + rename, no temp left)");
  if (process.platform !== "win32") ok((statSync(join(dir, "problems-sent.json")).mode & 0o777) === 0o600, "central: the sent-state file is 0600");
  t += 61 * 60 * 1000;
  rec.record({ kind: "gateway", code: "RATE_LIMITED", message: "assessment error (HTTP 429) at http://gw.corp.example.com:4100/v1/x?token=abcdef123456", runId: "fl-run-9" });
  await rec.flush();
  ok(bodies[2].problems[0].count === 1, "central: the next hour sends only the new occurrence");
  // a rejected (4xx) or redirected answer is not a success either
  for (const status of [400, 302]) {
    const out = [];
    const r = new ProblemRecorder({ dir: freshDir(), assessment, central: true, fetchImpl: async () => { out.push(1); return { ok: status < 300, status }; }, now: () => t, debounceMs: 0, machine: "b".repeat(16) });
    r.record({ kind: "child", code: "CHILD_ERROR", message: "boom" });
    await r.flush();
    r.record({ kind: "child", code: "CHILD_ERROR", message: "boom" });
    ok(r.sender.lastSent.size === 0, `central: HTTP ${status} is not marked as sent`);
  }
}
{
  // a plain message typed during an active run is a choice, not a problem; other refusals still are
  const recorder = new ProblemRecorder({ dir: freshDir() });
  const { mgr } = harness({ recorder, reply: () => null });
  mgr._refusal(ERR.RUN_CONFLICT, "a run is active in this chat", {}, { record: false });
  ok(recorder.list({ limit: 20 }).length === 0, "refusal: a plain message during an active run records no problem");
  mgr._refusal(ERR.RUN_CONFLICT, "one active run per parent session; finish or cancel it first", {});
  ok(recorder.list({ limit: 20 }).some((e) => e.kind === "lock" && e.code === "RUN_CONFLICT"), "refusal: an explicit command in conflict is still recorded");
  const src = readFileSync(new URL("../runner.js", import.meta.url), "utf8");
  ok((src.match(/record: !(?:scope\.parsed\?|envelope)\.plain/g) ?? []).length === 2, "refusal: both plain RUN_CONFLICT paths pass record: false");
}

if (failed) {
  console.error(`\n${failed} problems test(s) FAILED`);
  process.exit(1);
}
console.log("\nall problems tests passed");
