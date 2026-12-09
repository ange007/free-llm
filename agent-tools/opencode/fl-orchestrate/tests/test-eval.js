// fl-orchestrate tests: the evaluation set (eval/). Offline: the briefs, their fixtures, the expectation checks against
// recorded run records, the scorecard and the run-record location. The live mode (a real OpenCode) is not run here.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { RunStore } from "../run-store.js";
import { BRIEFS } from "../eval/briefs.js";
import { checkRun, formatScorecard, inScope, recordsSince, summarize, workspaceKey } from "../eval/lib.js";
import { main } from "../eval/run.js";

const EVAL = join(dirname(fileURLToPath(import.meta.url)), "..", "eval");
let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}
const record = (id) => JSON.parse(readFileSync(join(EVAL, "recorded", `${id}.json`), "utf8")).run;
const brief = (id) => BRIEFS.find((b) => b.id === id);
const failing = (id, run) => checkRun(brief(id), run).filter((c) => !c.ok).map((c) => c.name);

// 1) the set: eight briefs, unique ids, the kinds the owner asked for, each with a fixture and a recorded run
{
  ok(BRIEFS.length === 8 && new Set(BRIEFS.map((b) => b.id)).size === 8, "eval: eight briefs with unique ids");
  for (const id of ["research", "plan", "small-change", "multi-file", "debug", "review", "ukrainian", "ambiguous"]) ok(Boolean(brief(id)), `eval: brief ${id}`);
  ok(BRIEFS.every((b) => existsSync(join(EVAL, "fixtures", b.fixture, "package.json")) && typeof b.brief === "string" && b.brief.length > 3 && b.expect), "eval: every brief has a fixture repo and expectations");
  ok(BRIEFS.every((b) => existsSync(join(EVAL, "recorded", `${b.id}.json`))), "eval: every brief has a recorded run");
  ok(/[Ѐ-ӿ]/.test(brief("ukrainian").brief), "eval: the Ukrainian brief is Ukrainian");
  ok(BRIEFS.filter((b) => b.write).every((b) => b.expect.kind && b.expect.writes === true || b.id === "ambiguous"), "eval: write briefs expect a writing classification");
}

// 2) the fixtures are real tiny repos whose own tests pass
for (const fixture of new Set(BRIEFS.map((b) => b.fixture))) {
  const run = spawnSync(process.execPath, ["--test"], { cwd: join(EVAL, "fixtures", fixture), encoding: "utf8" });
  ok(run.status === 0, `eval: the fixture ${fixture} passes its own tests`);
}

// 3) every recorded run meets its brief's expectations
for (const b of BRIEFS) {
  const bad = failing(b.id, record(b.id));
  ok(bad.length === 0, `eval: recorded run of ${b.id} meets its expectations${bad.length ? ` (${bad.join(", ")})` : ""}`);
}

// 4) the checks catch what they are for (each is a mutation of a good record)
{
  const clone = (id) => JSON.parse(JSON.stringify(record(id)));
  const paid = clone("small-change"); paid.paidDispatches = 1;
  ok(failing("small-change", paid).includes("paid.never"), "eval: paid use is caught");
  const band = clone("small-change"); band.stages[0].band = "priced";
  ok(failing("small-change", band).includes("paid.never"), "eval: a paid band is caught");
  const wrongKind = clone("research"); wrongKind.taskInfo.kind = "change";
  ok(failing("research", wrongKind).includes("classification.kind"), "eval: a wrong classification is caught");
  const wrote = clone("research"); wrote.stages.push({ id: "impl", role: "implementer", status: "passed", verifiedChangedPaths: ["util.js"] });
  const wroteBad = failing("research", wrote);
  ok(wroteBad.includes("no.implementer") && wroteBad.includes("files.scope"), "eval: a read-only brief that wrote files is caught");
  const outside = clone("multi-file"); outside.stages.find((s) => s.role === "implementer").verifiedChangedPaths.push("package.json");
  ok(failing("multi-file", outside).includes("files.scope"), "eval: a file outside the scope is caught");
  const missing = clone("multi-file"); missing.stages.find((s) => s.role === "implementer").verifiedChangedPaths = ["stats.js", "stats.test.js"];
  missing.stages.find((s) => s.role === "implementer").result.changedPaths = ["stats.js", "stats.test.js"];
  ok(failing("multi-file", missing).includes("files.changed.index.js"), "eval: a required file that was not changed is caught");
  const noTests = clone("multi-file"); const t = noTests.stages.find((s) => s.role === "tester"); t.testLogs = []; t.result.tests = [];
  ok(failing("multi-file", noTests).includes("tests.ran"), "eval: no check with exit code 0 is caught");
  const skipped = clone("multi-file"); skipped.stages.find((s) => s.role === "reviewer").reviewSkipped = "trivial";
  ok(failing("multi-file", skipped).includes("review.executed"), "eval: a skipped review is caught where it is required");
  const english = clone("ukrainian"); english.stages[0].result.summary = "Added the functions.";
  ok(failing("ukrainian", english).includes("language.uk"), "eval: a reply that is not Ukrainian is caught");
  const guessed = clone("ambiguous"); guessed.state = "done"; guessed.childSessions = 4;
  const guessedBad = failing("ambiguous", guessed);
  ok(guessedBad.includes("state") && guessedBad.includes("caps.childSessions"), "eval: an ambiguous brief that did not ask is caught");
  const many = clone("research"); many.childSessions = 99;
  ok(failing("research", many).includes("caps.childSessions"), "eval: the child session cap is checked");
  ok(checkRun(brief("research"), null)[0].ok === false, "eval: a missing record fails");
  const observed = checkRun(brief("small-change"), record("small-change"), { changedFiles: ["util.js", "stray.txt"], seconds: 9999 }).filter((c) => !c.ok).map((c) => c.name);
  ok(observed.includes("files.scope") && observed.includes("caps.seconds"), "eval: observed file changes and the time cap count in a live run");
}

// 5) scope patterns, scorecard, exit code of the offline runner
{
  ok(inScope("util.js", ["util.js"]) && inScope("src/a.js", ["src/"]) && inScope("a/b.test.js", ["*.test.js"]) && !inScope("util.jsx", ["util.js"]) && !inScope("srcs/a.js", ["src/"]), "eval: scope patterns (exact, dir/, *suffix)");
  const results = BRIEFS.map((b) => ({ brief: b, run: record(b.id), checks: checkRun(b, record(b.id)) }));
  const summary = summarize(results);
  ok(summary.ok && summary.passedBriefs === 8, "eval: the scorecard passes with the recorded runs");
  ok(/8\/8 briefs pass/.test(formatScorecard(summary)) && formatScorecard(summary).split("\n")[0].startsWith("brief"), "eval: the scorecard prints a table and the total");
  const bad = summarize([{ brief: brief("research"), run: { state: "failed" }, checks: checkRun(brief("research"), { state: "failed" }) }]);
  ok(!bad.ok && bad.rows[0].failed.length > 0, "eval: a failing brief fails the scorecard");
  const realWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = () => true;
  let code;
  try { code = await main(["--offline"]); } finally { process.stdout.write = realWrite; }
  ok(code === 0, "eval: node eval/run.js --offline exits 0 on the recorded runs");
  process.stderr.write = ((w) => (s, ...a) => (String(s).includes("unknown brief") ? true : w(s, ...a)))(process.stderr.write.bind(process.stderr));
  ok(await main(["--offline", "--only", "nope"]) === 2, "eval: an unknown brief id is refused");
}

// 6) the run-record location is the one the plugin's RunStore uses
{
  const root = mkdtempSync(join(tmpdir(), "fl-eval-store-"));
  try {
    const workspace = join(root, "ws");
    const store = new RunStore({ root, workspace });
    ok(store.root === join(root, workspaceKey(workspace)), "eval: workspaceKey matches RunStore's directory name");
    store.save("fl-test", { runId: "fl-test", state: "done", task: "hello", startedAt: Date.now(), stages: [] });
    const found = recordsSince(workspace, Date.now() - 60_000, root);
    ok(found.length === 1 && found[0].runId === "fl-test", "eval: recordsSince reads a record saved by RunStore");
    ok(recordsSince(workspace, Date.now() + 60_000, root).length === 0, "eval: records older than the start of the run are ignored");
    ok(recordsSince(join(root, "other"), 0, root).length === 0, "eval: another workspace has no records");
  } finally { rmSync(root, { recursive: true, force: true }); }
}

if (failed) { console.error(`\n${failed} eval test(s) FAILED`); process.exit(1); }
console.log("\nall eval tests passed");
