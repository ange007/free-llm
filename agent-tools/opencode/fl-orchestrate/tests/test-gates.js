// fl-orchestrate tests: quality gates (unit-level, offline).
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager, commandCovers } from "../runner.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}

// The gate only needs a real, existing directory (canonicalDirectory resolves it).
const worktree = mkdtempSync(join(tmpdir(), "fl-gates-"));
process.on("exit", () => rmSync(worktree, { recursive: true, force: true }));
const mgr = new RunManager({ store: false,
  client: { session: { message: async () => ({ data: null }) } },
  v2client: { session: {} },
  directory: worktree,
  worktree,
  config: { enabled: true, schemaVersion: 1, testCommands: ["npm test"], policy: "free_first", generation: { providerId: "free-llm", lanes: { plan: "free-llm/plan" } } },
  assessment: null,
  capabilitySnapshot: null,
  now: () => Date.now(),
  log: () => {},
});

const gate = (...args) => mgr._gate(...args);
const mkRun = (stages) => ({ runId: "fl-t", task: "t", state: "running", stages, premium: { checkpoints: [], used: 0 }, diagnostics: [] });
const mkStage = (id, role, extra = {}) => ({ id, role, status: "pending", ...extra });
const implRes = (changed, extra = {}) => ({ stageId: "s1", status: "pass", summary: "ok", evidence: [{ kind: "diff", ref: "src/a.js", observation: "seen" }], changedPaths: changed, unverified: [], ...extra });
const DIFF = [{ file: "src/a.js" }];

// implementer, write mode
{
  let g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes([]), [], true);
  ok(!g.ok, "gate: write stage with no changes and empty diff fails");

  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(["src/a.js"]), [], true);
  ok(!g.ok, "gate: changedPaths claimed but diff empty -> not verified");

  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes([]), DIFF, true);
  ok(!g.ok && g.problems[0].includes("did not report"), `gate: diff without claims is unverified work (problems: ${g.problems.join("; ")})`);

  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(["/abs/x.js"]), DIFF, true);
  ok(!g.ok, "gate: absolute changedPaths rejected");

  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(null, { status: "blocked", summary: "stuck" }), DIFF, true);
  ok(!g.ok && !g.revisable, "gate: blocked status fails without revision");

  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(["src/a.js"], { status: "changes" }), DIFF, true);
  ok(!g.ok && g.revisable, "gate: changes status is revisable");
}

// implementer, read mode
{
  let g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(["src/a.js"]), null, false);
  ok(!g.ok, "gate: read-only stage claiming writes fails");
  g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes([]), null, false);
  ok(g.ok, "gate: read-only analysis stage passes with no claims");
}

// diff unknown (null) in write mode -> mandatory gate not met
{
  const g = gate(mkRun([]), mkStage("s1", "implementer"), "implementer", implRes(["src/a.js"]), null, true);
  ok(!g.ok, "gate: unreadable diff blocks the write result (unverified)");
}

// tester
{
  const noTests = { stageId: "s3", status: "pass", summary: "ok", evidence: [], unverified: [] };
  let g = gate(mkRun([]), mkStage("s3", "tester"), "tester", noTests, null, false);
  ok(!g.ok, "gate: tester without test evidence fails");

  const failedTest = { ...noTests, tests: [{ command: "npm test", exitCode: 1, status: "failed" }] };
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", failedTest, null, false);
  ok(!g.ok && !g.revisable, "gate: failed test blocks completion");

  const passed = { ...noTests, tests: [{ command: "npm test", exitCode: 0, status: "passed" }] };
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false);
  ok(!g.ok, "gate: a pass claim without a shell tool record fails");
  const native = [{ tool: "bash", state: { status: "completed", input: { command: "npm test" }, metadata: { exit: 0 } } }];
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false, native);
  ok(g.ok, "gate: a matching native exit-zero tool record passes");

  const skipped = { ...noTests, tests: [{ command: "npm test", exitCode: 0, status: "skipped" }] };
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", skipped, null, false);
  ok(!g.ok, "gate: skipped tests cannot satisfy required checks");

  // 2.x renames the bash tool "shell"; only trailing redirections may follow the reported command.
  const shellWrapped = [{ tool: "shell", state: { status: "completed", input: { command: "npm test 2>&1" }, metadata: { exit: 0 } } }];
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false, shellWrapped);
  ok(g.ok, `gate: a 2.x shell record with a trailing redirection matches the reported test (problems: ${g.problems.join("; ")})`);
  for (const command of ['npm test 2>&1; "EXIT=$LASTEXITCODE"', "npm test | tee out.log", "npm test && echo ok", "npm test || true", "npm test --silent", "npm test; npm test2"]) {
    g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false, [{ tool: "shell", state: { status: "completed", input: { command }, metadata: { exit: 0 } } }]);
    ok(!g.ok, `gate: a wrapped command (${command}) is not evidence for the reported test`);
  }
  ok(commandCovers("npm test", "npm test") && commandCovers("npm test", "npm test 2>&1") && commandCovers("npm test", "npm test > out.txt") && commandCovers("npm test", "npm test >> out.txt 2>&1"), "commandCovers: the exact command with trailing redirections");
  ok(!commandCovers("npm test", "npm test | cat") && !commandCovers("npm test", "npm test; true") && !commandCovers("npm test", "npm test && x") && !commandCovers("npm test", "npm test || x") && !commandCovers("npm test", "npm test -- a") && !commandCovers("npm test", ""), "commandCovers: pipes, ;, &&, ||, extra arguments never count");
  const shellFailed = [{ tool: "shell", state: { status: "completed", input: { command: "npm test" }, metadata: { exit: 1 } } }];
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false, shellFailed);
  ok(!g.ok, "gate: a non-zero shell exit is not passing evidence");
  const prefixOther = [{ tool: "shell", state: { status: "completed", input: { command: "npm test2" }, metadata: { exit: 0 } } }];
  g = gate(mkRun([]), mkStage("s3", "tester"), "tester", passed, null, false, prefixOther);
  ok(!g.ok, "gate: a different command sharing a prefix is not evidence for the reported test");
}

// reviewer requiredReview: native read evidence for every verified changed file
{
  const run = mkRun([
    mkStage("s1", "implementer", { status: "passed", verifiedChangedPaths: ["src/a.js"] }),
    mkStage("s4", "reviewer"),
  ]);
  const review = { stageId: "s4", status: "pass", summary: "reviewed", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }], findings: [], unverified: [] };
  let g = gate(run, mkStage("s4", "reviewer", { requiredReview: true }), "reviewer", review, null, false,
    [{ tool: "read", state: { status: "completed", input: { filePath: "src/a.js" } } }]);
  ok(g.ok, `gate: reviewer with 1.x read evidence (filePath) passes (problems: ${g.problems.join("; ")})`);
  g = gate(run, mkStage("s4", "reviewer", { requiredReview: true }), "reviewer", review, null, false,
    [{ tool: "read", state: { status: "completed", input: { path: "src/a.js" } } }]);
  ok(g.ok, `gate: reviewer with 2.x read evidence (path) passes (problems: ${g.problems.join("; ")})`);
  g = gate(run, mkStage("s4", "reviewer", { requiredReview: true }), "reviewer", review, null, false,
    [{ tool: "read", state: { status: "completed", input: { path: "src/other.js" } } }]);
  ok(!g.ok, "gate: reviewer missing a read of a changed file fails");
}

// reviewer
{
  const crit = { stageId: "s4", status: "pass", summary: "reviewed", findings: [{ severity: "critical", message: "data loss" }], unverified: [] };
  let g = gate(mkRun([]), mkStage("s4", "reviewer"), "reviewer", crit, null, false);
  ok(!g.ok && g.revisable, "gate: critical review finding is revisable");
  const warn = { ...crit, findings: [{ severity: "warning", message: "style" }] };
  g = gate(mkRun([]), mkStage("s4", "reviewer"), "reviewer", warn, null, false);
  ok(g.ok, "gate: warning-only review passes");
}

// planning scope bounds implementation writes
{
  const run = mkRun([
    mkStage("s0", "planner", { status: "passed", result: { scope: ["src/"], steps: [], acceptance: [] } }),
    mkStage("s1", "implementer"),
  ]);
  let g = gate(run, mkStage("s1", "implementer"), "implementer", implRes(["src/a.js"]), DIFF, true);
  ok(g.ok, `gate: change inside planning scope allowed (problems: ${g.problems.join("; ")})`);
  g = gate(run, mkStage("s1", "implementer"), "implementer", implRes(["docs/notes.md"]), [{ file: "docs/notes.md" }], true);
  ok(!g.ok, "gate: scope deviation stops the write");
}

{
  const stage = mkStage("s1", "implementer", { writePaths: ["src/a.js"] });
  const result = implRes(["src/a.js"]);
  const actualDiff = [{ file: "src/a.js" }, { file: "src/b.js" }];
  ok(!gate(mkRun([]), stage, "implementer", result, actualDiff, true).ok,
    "gate: claimed paths cannot hide an out-of-scope native change");
}

// weakened checks: only what the stage ADDED counts
{
  const TEST = "tests/test-a.js";
  const body = (extra = "") => `import { expect } from "x";\n${extra}it("a", () => { expect(1).toBe(1); });\n`;
  const run = (entries, runObj = mkRun([])) =>
    gate(runObj, mkStage("s1", "implementer"), "implementer", implRes(entries.map((e) => e.file)), entries, true);
  // [added line, marker the problem must name]
  const SKIPS = [["it.skip(\"b\", () => {});", "it.skip"], ["test.skip(\"b\", () => {});", "test.skip"], ["describe.skip(\"b\", () => {});", "describe.skip"],
    ["xit(\"b\", () => {});", "xit"], ["it.only(\"b\", () => {});", "it.only"], ["test.only(\"b\", () => {});", "test.only"],
    ["@pytest.mark.skip", "@pytest.mark.skip"], ["pytest.skip(\"no\")", "pytest.skip"], ["@pytest.mark.xfail", "xfail"],
    ["$this->markTestSkipped(\"no\");", "markTestSkipped"], ["$this->markTestIncomplete(\"no\");", "markTestIncomplete"]];
  for (const [line, name] of SKIPS) {
    const g = run([{ file: TEST, before: body(), after: body(`${line}\n`) }]);
    ok(!g.ok && g.revisable && g.problems.some((p) => p.includes(`${TEST}:2`) && p.includes(`"${name}"`)), `weakened: an added skip marker (${line}) is a revisable problem naming file:line (problems: ${g.problems.join("; ")})`);
  }
  const SUPPRESSIONS = ["// eslint-disable-next-line no-undef", "// @ts-ignore", "// @ts-expect-error", "x = 1  # noqa", "y = 2  # type: ignore", "/** @phpstan-ignore-next-line */"];
  for (const marker of SUPPRESSIONS) {
    const g = run([{ file: "src/a.js", before: "const a = 1;\n", after: `const a = 1;\n${marker}\nconst b = 2;\n` }]);
    ok(!g.ok && g.revisable && g.problems.some((p) => p.includes("src/a.js:2")), `weakened: an added suppression (${marker}) is a revisable problem naming file:line (problems: ${g.problems.join("; ")})`);
  }

  let g = run([{ file: TEST, before: body("it.skip(\"old\", () => {});\n"), after: body("it.skip(\"old\", () => {});\n") + "// more\n" }]);
  ok(g.ok && g.problems.length === 0, `weakened: a skip that was already there, in unchanged lines, gives no problem (problems: ${g.problems.join("; ")})`);
  g = run([{ file: "src/a.js", before: "// eslint-disable-next-line x\nconst a = 1;\n", after: "const z = 0;\n// eslint-disable-next-line x\nconst a = 1;\n" }]);
  ok(g.ok, `weakened: a pre-existing suppression that only moved down is not added (problems: ${g.problems.join("; ")})`);

  g = run([{ file: TEST, before: body(), after: "" }]);
  ok(!g.ok && g.revisable && g.problems.some((p) => p.includes(TEST) && p.includes("deleted")), `weakened: a deleted test file is a revisable problem naming the file (problems: ${g.problems.join("; ")})`);
  g = run([{ file: TEST, before: body(), after: "// nothing here\n" }]);
  ok(!g.ok && g.revisable && g.problems.some((p) => p.includes(TEST) && p.includes("no test")), `weakened: a test file emptied of its tests is a revisable problem (problems: ${g.problems.join("; ")})`);

  g = run([{ file: TEST, before: body(), after: body("it(\"c\", () => { expect(2).toBe(2); });\n") }, { file: "src/a.js", before: "a\n", after: "a\nb\n" }]);
  ok(g.ok && g.problems.length === 0, `weakened: a clean diff gives no problem (problems: ${g.problems.join("; ")})`);

  g = run([{ file: TEST, before: body("it.skip(\"o\", () => {});\n"), after: body("it.skip(\"o\", () => {});\nit.skip(\"o\", () => {});\n") }]);
  ok(!g.ok && g.problems.some((p) => p.includes(`${TEST}:3`)), `weakened: a second copy of an existing skip counts as added (problems: ${g.problems.join("; ")})`);

  // the planner named the file: a note, not a refusal
  const planned = mkRun([mkStage("s0", "planner", { status: "passed", result: { scope: [TEST], steps: [], acceptance: [] } })]);
  g = run([{ file: TEST, before: body(), after: body("it.skip(\"b\", () => {});\n") }], planned);
  ok(g.ok && g.problems.length === 0 && g.unverified.some((n) => n.includes(`${TEST}:2`)), `weakened: a file named in the planning scope gives a note instead of a refusal (problems: ${g.problems.join("; ")}; notes: ${g.unverified.join("; ")})`);
}

// planning gates
{
  let g = gate(mkRun([]), mkStage("s0", "planner"), "planner", { stageId: "s0", status: "pass", summary: "planned", scope: [], steps: ["a"], acceptance: ["b"] }, null, false);
  ok(!g.ok, "gate: planning stage with empty scope fails");
  g = gate(mkRun([]), mkStage("s0", "planner"), "planner", { stageId: "s0", status: "pass", summary: "planned", scope: ["src/"], steps: ["a"], acceptance: ["b"] }, null, false);
  ok(g.ok, "gate: complete planning result passes");
}

// P1-8: tester log tail in the handoff; P1-9: stage rules in every child prompt
{
  const longOut = "a" + "é".repeat(3000) + "b"; // 6002 bytes; a 4096-byte cut lands inside a character
  const passedT = { stageId: "s3", status: "pass", summary: "ok", evidence: [{ kind: "test", ref: "npm test", observation: "ran" }], unverified: [], tests: [{ command: "npm test", exitCode: 0, status: "passed" }] };
  const tester = mkStage("s3", "tester", { status: "passed", childID: "ses_t", result: passedT });
  const nativeOut = [{ id: "prt_9", sessionID: "ses_t", tool: "bash", state: { status: "completed", input: { command: "npm test" }, metadata: { exit: 0 }, output: longOut } }];
  gate(mkRun([]), tester, "tester", passedT, null, false, nativeOut);
  const run = mkRun([tester]);
  const text = mgr._handoff(run, mkStage("s4", "reviewer", { requiredReview: true }), "reviewer", false);
  const m = /output \(last (\d+) bytes\):\n([^]*?)\n(?=Rules:)/.exec(text);
  ok(m && Number(m[1]) <= 4096 && Buffer.byteLength(m[2]) <= 4096 && m[2].endsWith("b"), "handoff: tester output limited to the last 4096 bytes");
  ok(m && !m[2].includes("�") && /^é+b$/.test(m[2]), "handoff: multi-byte character is not split");
  ok(/command: npm test \| exit code: 0 \| full output: session ses_t, tool part prt_9/.test(text), "handoff: tester command, exit code and output reference present");

  const missing = mkStage("s3", "tester", { status: "passed", childID: "ses_t", result: passedT });
  gate(mkRun([]), missing, "tester", passedT, null, false, [{ id: "prt_1", sessionID: "ses_t", tool: "bash", state: { status: "completed", input: { command: "npm test" }, metadata: { exit: 0 } } }]);
  ok(mgr._handoff(mkRun([missing]), mkStage("s4", "implementer"), "implementer", true).includes("output not captured"), "handoff: missing native output says \"output not captured\"");

  const RULES = "Rules: do not ask for, switch to, or recommend another or a paid model";
  const REV = "Start from the task, acceptance criteria, actual diff and test evidence, without relying on the author's conversation history.";
  const rolesOk = ["planner", "implementer", "tester", "reviewer"].every((r) => mgr._handoff(mkRun([]), mkStage("s9", r), r, r === "implementer").includes(RULES));
  ok(rolesOk, "handoff: every child prompt contains the stage rules block");
  ok(mgr._handoff(mkRun([]), mkStage("s9", "reviewer"), "reviewer", false).includes(REV), "handoff: reviewer starts from primary evidence without the author's conversation");
  ok(!mgr._handoff(mkRun([]), mkStage("s9", "implementer"), "implementer", true).includes(REV), "handoff: implementer does not get the reviewer-only rule");
}

// P7-1: plan steps, evidence refs and open findings of passed dependency stages
{
  const FOOT = "Start from these references; do not re-scan the repository for what they already locate.";
  const planRes = {
    stageId: "s1", status: "pass", summary: "plan",
    scope: ["src"], acceptance: ["works"],
    steps: Array.from({ length: 15 }, (_, i) => `step-${i} ` + "x".repeat(300)),
    evidence: Array.from({ length: 14 }, (_, i) => ({ kind: "file", ref: `src/f${i}.js`, observation: "o".repeat(300) })),
    findings: [{ severity: "info", message: "info-only" }, ...Array.from({ length: 8 }, (_, i) => ({ severity: i % 2 ? "critical" : "warning", message: `finding-${i} ` + "m".repeat(300) }))],
    unverified: [],
  };
  const planner = mkStage("s1", "planner", { status: "passed", result: planRes });
  const impl = mkStage("s2", "implementer", { depends_on: ["s1"] });
  const text = mgr._handoff(mkRun([planner, impl]), impl, "implementer", true);
  ok(text.includes("step-0 ") && text.includes("step-11 ") && !text.includes("step-12 "), "refs: planner steps carried, at most 12");
  ok(text.includes("file src/f11.js - ") && !text.includes("src/f12.js"), "refs: evidence carried as kind ref - observation, at most 12");
  ok(!/o{121}/.test(text) && !/m{161}/.test(text) && !/x{201}/.test(text), "refs: observation, finding and step lengths bounded");
  ok(text.includes("[warning] finding-0") && text.includes("[critical] finding-1") && !text.includes("info-only") && !text.includes("finding-6"), "refs: only warning/critical findings, at most 6");
  ok(text.includes(FOOT), "refs: do-not-rescan line present");

  // oversized input: the block never exceeds its budget and keeps the footer
  const big = { ...planRes, steps: Array.from({ length: 12 }, (_, i) => `step-${i} ` + "x".repeat(190)),
    evidence: Array.from({ length: 12 }, (_, i) => ({ kind: "file", ref: "r".repeat(190) + i, observation: "o".repeat(120) })) };
  const bigPlanner = mkStage("s1", "planner", { status: "passed", result: big });
  const bt = mgr._handoff(mkRun([bigPlanner, impl]), impl, "implementer", true);
  const block = bt.slice(bt.indexOf("plan steps:"), bt.indexOf(FOOT) + FOOT.length);
  ok(block.length > 0 && block.length <= 4000 && bt.includes(FOOT), `refs: oversized input stays within the 4000-char budget (${block.length})`);
  ok(bt.includes("[warning] finding-0") && bt.includes("[critical] finding-5"), "refs: findings kept while least important items are dropped first");

  // no dependencies -> no block; a passed stage that is not a dependency is not used
  const lone = mkStage("s3", "implementer");
  const lt = mgr._handoff(mkRun([planner, lone]), lone, "implementer", true);
  ok(!lt.includes("plan steps:") && !lt.includes(FOOT) && !lt.includes("evidence references:"), "refs: stage without dependencies gets no block");
}

// A long run keeps its newest completed stages in the handoff
{
  const priorLines = (text) => {
    const at = text.indexOf("completed stages:\n");
    if (at < 0) return [];
    return text.slice(at + "completed stages:\n".length).split("\n").filter((l, i, all) => all.slice(0, i + 1).every((x) => /^(\d+ earlier stages? omitted$|stage-)/.test(x)));
  };
  const mkPassed = (n, summaryLen) => Array.from({ length: n }, (_, i) => {
    const id = `stage-${String(i + 1).padStart(2, "0")}-end`;
    return mkStage(id, "implementer", { status: "passed", result: { stageId: id, status: "pass", summary: "w".repeat(summaryLen), changedPaths: [`src/f${i}.js`] } });
  });
  const next = mkStage("next", "implementer");
  const BUDGET = 2400;

  const long = mkPassed(30, 250);
  const lines = priorLines(mgr._handoff(mkRun(long), next, "implementer", true));
  const block = lines.join("\n");
  const kept = lines.filter((l) => l.startsWith("stage-"));
  const m = /^(\d+) earlier stages omitted$/.exec(lines[0] ?? "");
  ok(block.includes("stage-30-end") && kept.at(-1).startsWith("stage-30-end [implementer] pass") && kept.at(-1).includes("src/f29.js"), "handoff: the last passed stage is present whole on a long run");
  ok(!block.includes("stage-01-end"), "handoff: the first stage is dropped on a long run");
  ok(m && Number(m[1]) === 30 - kept.length && kept.length > 0 && lines.filter((l) => /omitted$/.test(l)).length === 1, "handoff: one 'N earlier stages omitted' line with N equal to the dropped count");
  ok(block.length <= BUDGET, `handoff: prior block within the budget (${block.length})`);
  ok(kept.every((l) => l.endsWith(".js")), "handoff: every kept stage line is whole");

  const short = mkPassed(3, 100);
  const sl = priorLines(mgr._handoff(mkRun(short), next, "implementer", true));
  ok(sl.length === 3 && sl.every((l) => l.startsWith("stage-")) && !sl.join("\n").includes("omitted"), "handoff: a run under the budget is unchanged");

  const huge = mkPassed(2, 250);
  huge[1].result.summary = "z".repeat(300);
  huge[1].result.acceptance = ["q".repeat(3000)];
  const hl = priorLines(mgr._handoff(mkRun(huge), next, "implementer", true)).join("\n");
  ok(hl.includes("stage-02-end") && hl.length <= BUDGET && !hl.includes("stage-01-end"), "handoff: a single stage line over the budget is cut, never dropped");
}

// The reviewer stage judges the artifact, not the author's claim
{
  const MARK_I = "IMPL-NARRATIVE-7f3a", MARK_T = "TESTER-NARRATIVE-91bc";
  const planRes = { stageId: "p1", status: "pass", summary: "PLAN-SUMMARY-55", scope: ["src/area"], steps: ["do it"], acceptance: ["the area works"], unverified: [] };
  const implResult = { stageId: "i1", status: "pass", summary: `done ${MARK_I}`, evidence: [{ kind: "diff", ref: "src/a.js", observation: "seen" }], changedPaths: ["src/a.js", "src/b.js"], unverified: [] };
  const testResult = { stageId: "t1", status: "pass", summary: `all green ${MARK_T}`, evidence: [{ kind: "test", ref: "npm test", observation: "ran" }], unverified: [], tests: [{ command: "npm test", exitCode: 0, status: "passed" }] };
  const planner = mkStage("p1", "planner", { status: "passed", result: planRes });
  const impl = mkStage("i1", "implementer", { status: "passed", result: implResult });
  const tester = mkStage("t1", "tester", { status: "passed", childID: "ses_t", result: testResult });
  gate(mkRun([]), tester, "tester", testResult, null, false, [{ id: "prt_1", sessionID: "ses_t", tool: "bash", state: { status: "completed", input: { command: "npm test" }, metadata: { exit: 0 }, output: "all ok" } }]);
  const run = mkRun([planner, impl, tester]);

  const reviewer = mgr._handoff(run, mkStage("r1", "reviewer", { requiredReview: true }), "reviewer", false);
  ok(!reviewer.includes(MARK_I) && !reviewer.includes(MARK_T), "reviewer handoff: the implementer's and tester's own summaries are absent");
  ok(reviewer.includes("scope: src/area") && reviewer.includes("acceptance: the area works") && reviewer.includes("PLAN-SUMMARY-55"), "reviewer handoff: the planner's scope, acceptance and summary are present");
  ok(reviewer.includes("changed: src/a.js, src/b.js"), "reviewer handoff: the implementer's changed paths are present");
  ok(/command: npm test \| exit code: 0/.test(reviewer), "reviewer handoff: the tester's native command and exit code are present");

  const testerHandoff = mgr._handoff(run, mkStage("t2", "tester"), "tester", false);
  ok(testerHandoff.includes(`i1 [implementer] pass: done ${MARK_I} | changed: src/a.js, src/b.js`), "tester handoff: the implementer's summary line is unchanged");
  const implHandoff = mgr._handoff(run, mkStage("i2", "implementer"), "implementer", true);
  ok(implHandoff.includes(`t1 [tester] pass: all green ${MARK_T}`) && implHandoff.includes(`i1 [implementer] pass: done ${MARK_I} | changed: src/a.js, src/b.js`), "implementer handoff: prior stage lines are unchanged");
}

// plan critic: by weight of the task (medium and heavy), architecture questions for architect / multi-directory plans
{
  const baseConfig = mgr.config;
  const withCritic = (planCritic) => { mgr.config = { ...baseConfig, generation: { ...baseConfig.generation, ...(planCritic ? { planCritic } : {}) } }; };
  const run = (difficulty, stage) => ({ ...mkRun([stage]), taskInfo: difficulty ? { difficulty } : undefined });
  const planner = (difficulty, scope = ["src/a.js"]) => mkStage("p1", "planner", { difficulty, result: { summary: "plan", scope, steps: ["do"], acceptance: ["ok"] } });
  try {
    withCritic(null);
    ok(mgr._criticApplies(run(null, planner("normal")), planner("normal")), "critic: a normal (medium) task is reviewed");
    ok(mgr._criticApplies(run(null, planner("heavy")), planner("heavy")), "critic: a heavy task is reviewed");
    ok(!mgr._criticApplies(run("light", planner("light")), planner("light")), "critic: a light task is not reviewed");
    ok(!mgr._criticApplies(run("light", planner(undefined)), planner(undefined)), "critic: a light task per the assessment is not reviewed");
    ok(mgr._criticApplies(run("heavy", planner("light")), planner("light")), "critic: the heavier of stage and task difficulty decides");
    withCritic({ minDifficulty: "heavy" });
    ok(!mgr._criticApplies(run(null, planner("normal")), planner("normal")) && mgr._criticApplies(run(null, planner("heavy")), planner("heavy")), "critic: minDifficulty heavy restores heavy-only");
    withCritic({ enabled: false });
    ok(!mgr._criticApplies(run(null, planner("heavy")), planner("heavy")), "critic: enabled=false turns it off");
    withCritic(null);
    const text = (stage) => mgr._criticText(run(null, stage), stage);
    ok(/module boundaries/i.test(text(mkStage("a1", "architect", { difficulty: "heavy", result: { summary: "arch", scope: ["src/a.js"], steps: [], acceptance: [] } }))), "critic text: an architect stage gets the architecture block");
    ok(/module boundaries/i.test(text(planner("normal", ["src/a.js", "docs/x.md"]))), "critic text: a planner whose scope spans two top-level directories gets the architecture block");
    ok(!/module boundaries/i.test(text(planner("normal", ["src/a.js", "src/b/c.js"]))), "critic text: a planner on a single-directory plan does not");
    // project rules: the critic is pointed at the project's own architecture documents
    const baseWorkspace = mgr.workspace;
    const proj = mkdtempSync(join(tmpdir(), "fl-gates-rules-"));
    try {
      mgr.workspace = proj;
      const none = text(planner("normal"));
      ok(/no project rules or architecture documents found/i.test(none) && /same kind of thing/i.test(none), "critic text: a project without rules documents says so and still asks for the existing module");
      mkdirSync(join(proj, "docs"), { recursive: true });
      writeFileSync(join(proj, "docs", "architecture.md"), "# arch\n");
      writeFileSync(join(proj, "AGENTS.md"), "# rules\n");
      const found = text(planner("normal"));
      ok(found.includes("docs/architecture.md") && found.includes("AGENTS.md") && !/no project rules/i.test(found), "critic text: the project's rules and architecture documents are named by path");
      for (const n of ["CLAUDE.md", "CONTRIBUTING.md", "ARCHITECTURE.md"]) writeFileSync(join(proj, n), "x\n");
      mkdirSync(join(proj, "docs", "adr"), { recursive: true });
      for (const n of ["0001.md", "0002.md", "0003.md", "0004.md"]) writeFileSync(join(proj, "docs", "adr", n), "x\n");
      const capped = text(planner("normal")).split("\n").filter((l) => /^- (AGENTS|CLAUDE|CONTRIBUTING|ARCHITECTURE)\.md|^- docs\//.test(l));
      ok(capped.length === 6, `critic text: at most 6 rules paths are listed (${capped.length})`);
    } finally { mgr.workspace = baseWorkspace; rmSync(proj, { recursive: true, force: true }); }
  } finally { mgr.config = baseConfig; }
}

if (failed) {
  console.error(`\n${failed} gate test(s) FAILED`);
  process.exit(1);
}
console.log("\nall gate tests passed");
