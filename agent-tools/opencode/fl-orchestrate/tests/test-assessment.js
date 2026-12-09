// fl-orchestrate tests: assessment client (offline, fake fetch, injectable clock).
import { assessmentDocument } from "./assessment-fixture.js";
import { mkdirSync, mkdtempSync, rmSync, rmdirSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { AssessmentClient, countAffectedFiles, makeTokenGetter, readAssessmentConnection, sanitizeContext } from "../assessment.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}

const DOC = assessmentDocument([{ id: "s1", purpose: "p", role: "planner", recommended_lane: "plan", model_tier: "free" }]);

{
  const directory = mkdtempSync(join(tmpdir(), "fl-assessment-connection-"));
  const path = join(directory, "connection.json");
  try {
    const local = "http://127.0.0.1:4100/v1/task-assessment";
    const write = (url) => writeFileSync(path, JSON.stringify({ version: 1, url, token: "fixture-token" }));
    ok(await readAssessmentConnection(path) === null, "enrollment: absent profile uses manual configuration");
    write(local);
    const connection = await readAssessmentConnection(path);
    ok(connection?.url === local && connection.getToken() === "fixture-token",
      "enrollment: endpoint and its token are loaded together");
    write("http://example.invalid/v1/task-assessment");
    ok(await readAssessmentConnection(path) === null, "enrollment: non-loopback HTTP refused");
  } finally {
    rmSync(path, { force: true });
    rmdirSync(directory);
  }
}

function fakeFetch(handler) {
  const state = { calls: 0, bodies: [], urls: [] };
  const fn = async (url, opts) => {
    state.calls++;
    state.urls.push(String(url));
    state.bodies.push(opts?.body ?? null);
    return handler(state, url, opts);
  };
  return { fn, state };
}

const jsonRes = (obj, status = 200) => new Response(
  JSON.stringify(obj), { status, headers: { "content-type": "application/json" } },
);

{
  const invalid = { ...DOC, missing_information: [{ question: "Where?", blocking: "yes" }] };
  const f = fakeFetch(({ calls }) => Promise.resolve(jsonRes(calls === 1 ? invalid : DOC)));
  const c = new AssessmentClient({ url: "http://127.0.0.1:4000/v1/task-assessment", getToken: () => "tok", fetchImpl: f.fn });
  const first = await c.assess({ task: "read the tests" });
  const second = await c.assess({ task: "read the tests" });
  ok(first.code === "INVALID_ASSESSMENT", "assessment: malformed question is rejected");
  ok(second.ok && !second.cached && f.state.calls === 2, "assessment: invalid document is never cached");
}

// --- success + TTL cache ---
{
  const f = fakeFetch(() => Promise.resolve(jsonRes(DOC)));
  let t = 1_000_000;
  const c = new AssessmentClient({ url: "http://127.0.0.1:4000/v1/task-assessment", getToken: () => "tok", fetchImpl: f.fn, now: () => t });
  const r1 = await c.assess({ task: "  do  x\n\n\ny " });
  ok(r1.ok && !r1.cached, "assessment: first call succeeds");
  ok(r1.doc.recommendation.stages.length === 1, "assessment: document passed through");
  t += 10_000;
  const r2 = await c.assess({ task: "do x\n\ny" });
  ok(r2.ok && r2.cached === true, "assessment: identical normalized task is a cache hit");
  ok(f.state.calls === 1, `assessment: single-flight/cache keeps HTTP calls at 1 (got ${f.state.calls})`);
}

// --- single-flight for concurrent identical requests ---
{
  let release;
  const gate = new Promise((r) => (release = r));
  const f = fakeFetch(async () => {
    await gate;
    return jsonRes(DOC);
  });
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0, cacheTtlSec: 0 });
  const pa = c.assess({ task: "same task" });
  const pb = c.assess({ task: "same task" });
  setTimeout(release, 20); // release the shared HTTP call while both are in flight
  const [ra, rb] = await Promise.all([pa, pb]);
  ok(ra.ok && rb.ok, "assessment: concurrent identical requests both resolve");
  ok(f.state.calls === 1, `assessment: concurrent requests share one HTTP call (got ${f.state.calls})`);
}

// --- auth errors: no retry ---
for (const [status, code] of [[401, "UNAUTHENTICATED"], [403, "FORBIDDEN"], [429, "RATE_LIMITED"], [503, "ASSESSMENT_UNAVAILABLE"]]) {
  const f = fakeFetch(() => Promise.resolve(jsonRes({ error: "x" }, status)));
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "task" });
  ok(!r.ok && r.code === code, `assessment: HTTP ${status} -> ${code}`);
  ok(f.state.calls === 1, `assessment: HTTP ${status} not retried (calls=${f.state.calls})`);
}

// --- timeout / network ---
{
  const f = fakeFetch(async () => {
    throw Object.assign(new Error("timeout"), { name: "TimeoutError" });
  });
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "task" });
  ok(!r.ok && r.code === "ASSESSMENT_UNAVAILABLE" && r.diagnostics.networkError === "timeout", "assessment: timeout -> degraded with diagnostics");
  ok(f.state.calls === 1, "assessment: timeout not retried");
}

// --- secret-shaped task is refused before any send ---
{
  const f = fakeFetch(() => Promise.resolve(jsonRes(DOC)));
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "use this key " + "sk-" + "abcdefghijklmnopqrstuvwx123456" + " to connect" });
  ok(!r.ok && r.code === "REDACTION_REFUSED", "assessment: secret-shaped task refused");
  ok(f.state.calls === 0, "assessment: refusal sends nothing");
}

// --- no token ---
{
  const f = fakeFetch(() => Promise.resolve(jsonRes(DOC)));
  const c = new AssessmentClient({ url: "http://x", getToken: () => null, fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "task" });
  ok(!r.ok && r.code === "ASSESSMENT_UNAVAILABLE", "assessment: missing token degrades");
  ok(f.state.calls === 0, "assessment: missing token sends nothing");
}

// --- redirect not followed ---
{
  const f = fakeFetch(async () => ({ status: 302, ok: false, headers: { get: () => null }, text: async () => "", body: { cancel: async () => {} } }));
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "task" });
  ok(!r.ok && /redirect/.test(r.message), "assessment: redirect refused");
}

// --- request bound 16 KiB: optional context yields to the complete task ---
{
  const task = "я".repeat(7990) + " no writes";
  const f = fakeFetch(async (state) => {
    const body = state.bodies[state.bodies.length - 1];
    ok(Buffer.byteLength(body, "utf8") <= 16 * 1024, "assessment: request body within 16 KiB bound");
    ok(JSON.parse(body).task === task && JSON.parse(body).context === undefined, "assessment: keeps the actionable tail");
    return jsonRes(DOC);
  });
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({
    task,
    context: {
      constraints: Array.from({ length: 12 }, () => "c".repeat(200)),
      repository_summary: "r".repeat(500),
    },
  });
  ok(r.ok && r.diagnostics.contextOmitted === true, "assessment: optional context omitted with flag");
  const tooLarge = await c.assess({ task: "ї".repeat(8001) });
  ok(!tooLarge.ok && tooLarge.code === "PAYLOAD_TOO_LARGE", "assessment: refuses an oversized brief instead of cutting it");
}

// --- response bound ---
{
  let cancelled = false;
  const stream = new ReadableStream({
    pull(controller) {
      controller.enqueue(new Uint8Array(64 * 1024));
    },
    cancel() {
      cancelled = true;
    },
  });
  const f = fakeFetch(async () => new Response(stream, {
    headers: { "content-type": "application/json" },
  }));
  const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
  const r = await c.assess({ task: "task" });
  ok(!r.ok && r.code === "PAYLOAD_TOO_LARGE", "assessment: oversized response rejected");
  ok(cancelled, "assessment: oversized streaming response cancelled before EOF");
}

// --- context sanitize ---
{
  const out = sanitizeContext({
    repository_summary: "r".repeat(900),
    language: "python",
    affected_files: 2,
    changed_lines: 42,
    tests_available: true,
    production_critical: false,
    constraints: ["no external deps"],
    evil_field: "drop me",
  });
  ok(out && out.repository_summary.length === 500, "context: repository_summary bounded");
  ok(!("evil_field" in (out ?? {})), "context: unknown keys dropped");
  ok(out.changed_lines === 42 && out.tests_available === true, "context: allowed scalars kept");
  ok(sanitizeContext({ has_images: true }).has_images === true && sanitizeContext({ has_images: "yes" }) === null, "context: has_images allowed only as true");
}

// --- E-18: affected_files count from the brief ---
{
  const root = mkdtempSync(join(tmpdir(), "fl-affected-"));
  const outside = mkdtempSync(join(tmpdir(), "fl-affected-out-"));
  try {
    mkdirSync(join(root, "src"));
    for (const f of ["src/a.js", "src/b.js", "README.txt"]) writeFileSync(join(root, f), "x");
    writeFileSync(join(outside, "secret.txt"), "x");
    let linked = true;
    try { symlinkSync(join(outside, "secret.txt"), join(root, "link.txt")); } catch { linked = false; }
    const brief = "Change src/a.js and src/b.js, also ./src/a.js again, update README.txt; src/missing.js is new.";
    ok(countAffectedFiles(brief, root) === 3, "affected_files: 3 existing + 1 missing path -> 3 (distinct)");
    ok(countAffectedFiles(`see ../x.js and ../../secret.txt and src/../src/a.js`, root) === 0, "affected_files: traversal ignored");
    ok(countAffectedFiles(`open ${join(root, "src/a.js")} and /etc/passwd.conf and C:\\src\\a.js`, root) === 0, "affected_files: absolute paths ignored");
    if (linked) ok(countAffectedFiles("read link.txt", root) === 0, "affected_files: symlink outside the root ignored");
    ok(countAffectedFiles("no paths here", root) === 0, "affected_files: nothing mentioned -> 0");
    const f = fakeFetch(() => Promise.resolve(jsonRes(DOC)));
    const c = new AssessmentClient({ url: "http://x", getToken: () => "tok", fetchImpl: f.fn, now: () => 0 });
    await c.assess({ task: brief, context: { affected_files: countAffectedFiles(brief, root) } });
    const sent = JSON.parse(f.state.bodies[0]).context;
    ok(JSON.stringify(sent) === JSON.stringify({ affected_files: 3 }), "affected_files: only the number is sent in context");
    ok(sanitizeContext({ affected_files: 0 }) === null && sanitizeContext({ affected_files: 10 ** 9 }).affected_files === 100000 &&
      sanitizeContext({ affected_files: ["a.js"] }) === null, "affected_files: omitted when 0, capped at 100000, names refused");
  } finally {
    rmSync(root, { recursive: true, force: true });
    rmSync(outside, { recursive: true, force: true });
  }
}

// --- token getter ---
{
  process.env["FL_TEST_TOKEN"] = " from-env ";
  const g = makeTokenGetter({ tokenEnv: "FL_TEST_TOKEN" });
  ok((await g()) === "from-env", "token: env value trimmed");
  delete process.env["FL_TEST_TOKEN"];
  const g2 = makeTokenGetter({ tokenEnv: "FL_TEST_TOKEN" });
  ok((await g2()) === null, "token: missing env -> null");
}

if (failed) {
  console.error(`\n${failed} assessment test(s) FAILED`);
  process.exit(1);
}
console.log("\nall assessment tests passed");
