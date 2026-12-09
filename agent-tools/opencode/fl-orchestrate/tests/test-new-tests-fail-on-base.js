// fl-orchestrate tests: a new test must fail on the code before the change (Q4). The plugin process runs the planned
// test commands in a temporary git worktree at the commit recorded at run start, with the new test files copied in.
// The fixture repository is built here in a private temp dir and removed at exit; nothing touches a real project.
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

// One private temp root: the fixture repo and (through TMPDIR/TEMP) everything the plugin creates while it runs.
const ROOT = mkdtempSync(join(tmpdir(), "tmp-fl-base-fixture-"));
process.on("exit", () => rmSync(ROOT, { recursive: true, force: true }));
const PLUGIN_TMP = join(ROOT, "plugin-tmp");
mkdirSync(PLUGIN_TMP);
process.env.TMPDIR = PLUGIN_TMP;
process.env.TEMP = PLUGIN_TMP;
process.env.TMP = PLUGIN_TMP;

const { RunManager } = await import("../runner.js");
const { recordBase } = await import("../workspace-state.js");

const git = (dir, ...args) => execFileSync("git", ["-C", dir, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });

// A repo whose base commit has answer() === 1; the "change" makes it 2 and adds two test scripts: one asserts the new
// behaviour (fails on the base), one asserts something the base already satisfies (passes on the base).
function fixture(name) {
  const dir = join(ROOT, name);
  mkdirSync(dir);
  git(dir, "init", "-q");
  writeFileSync(join(dir, "lib.cjs"), "exports.answer = () => 1;\n");
  git(dir, "add", "-A");
  git(dir, "commit", "-q", "-m", "base");
  return dir;
}
function applyChange(dir) {
  writeFileSync(join(dir, "lib.cjs"), "exports.answer = () => 2;\n");
  mkdirSync(join(dir, "tests"), { recursive: true });
  writeFileSync(join(dir, "tests", "new-behaviour.cjs"), "if (require('../lib.cjs').answer() !== 2) process.exit(1);\n");
  writeFileSync(join(dir, "tests", "already-true.cjs"), "if (require('../lib.cjs').answer() < 1) process.exit(1);\n");
}

function managerFor(dir) {
  return new RunManager({ store: false,
    client: { session: { message: async () => ({ data: null }) } }, v2client: { session: {} },
    directory: dir, worktree: dir,
    config: { enabled: true, schemaVersion: 1, testCommands: [], policy: "free_first", generation: { providerId: "free-llm", lanes: { plan: "free-llm/plan" } } },
    assessment: null, capabilitySnapshot: null, now: () => Date.now(), log: () => {} });
}
function runWith(dir, base, verification) {
  return { runId: "fl-t", task: "t", state: "running", mode: "write", workspace: dir,
    baseCommit: base?.commit ?? null, baseClean: base ? base.clean : null,
    stages: [{ id: "s1", role: "planner", status: "passed", result: { verification } }],
    premium: { checkpoints: [], used: 0 }, diagnostics: [] };
}
const VERIFY = {
  commands: [{ command: "node tests/new-behaviour.cjs", purpose: "new behaviour" }, { command: "node tests/already-true.cjs", purpose: "invariant" }],
  testsToAdd: ["tests/new-behaviour.cjs", "tests/already-true.cjs"],
};

// 1. A new test that also passes on the base is a finding that names the file; one that fails there is accepted.
{
  const dir = fixture("repo-main");
  const base = recordBase(dir);
  ok(base?.commit?.length === 40 && base.clean === true, "recordBase: reads HEAD and says the tree is clean at run start");
  applyChange(dir);
  const run = runWith(dir, base, VERIFY);
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 1 && problems[0].includes("test does not fail without the change") && problems[0].includes("tests/already-true.cjs"),
    `a new test that passes on the base commit is a finding naming it (${problems.join(" | ")})`);
  ok(!problems.some((p) => p.includes("tests/new-behaviour.cjs")), "a new test that fails on the base and passes after is accepted");

  // 2. The worktree and the temp folder are gone, no stash was used, the user's tree is untouched.
  ok(git(dir, "worktree", "list").trim().split("\n").length === 1, "the temporary worktree is removed after the check");
  ok(readdirSync(PLUGIN_TMP).length === 0, "the temporary folder is removed after the check");
  ok(git(dir, "stash", "list").trim() === "", "no git stash was used");
  ok(git(dir, "status", "--porcelain").includes("lib.cjs") && existsSync(join(dir, "tests", "new-behaviour.cjs")), "the working tree keeps the user's change");
}

// 3. Uncommitted changes at run start: the check is refused with a note, nothing runs, the run is not stopped.
{
  const dir = fixture("repo-dirty");
  writeFileSync(join(dir, "lib.cjs"), "exports.answer = () => 1; // user edit\n");
  const base = recordBase(dir);
  ok(base?.clean === false, "recordBase: an uncommitted edit makes the start tree not clean");
  applyChange(dir);
  const run = runWith(dir, base, VERIFY);
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 0, "a dirty start tree yields no finding");
  ok(run.diagnostics.some((d) => d.includes("fail-to-pass skipped: the working tree was not clean at run start")), "a dirty start tree is reported as a skipped check");
  ok(git(dir, "worktree", "list").trim().split("\n").length === 1 && readdirSync(PLUGIN_TMP).length === 0, "a skipped check creates no worktree");
}

// 4. No planned command names the new test: skipped with a note; a runner is never guessed.
{
  const dir = fixture("repo-nocommand");
  const base = recordBase(dir);
  applyChange(dir);
  const run = runWith(dir, base, { commands: [{ command: "node --version", purpose: "unrelated" }], testsToAdd: ["tests/already-true.cjs"] });
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 0, "no command naming the test yields no finding");
  ok(run.diagnostics.some((d) => d.includes("fail-to-pass skipped") && d.includes("tests/already-true.cjs")), "the missing command is reported as a skipped check naming the test");
  ok(readdirSync(PLUGIN_TMP).length === 0, "a skipped check leaves no temp folder");
}

// 5. A failure inside the check (the recorded commit does not exist) is a note, not a crash, and still cleans up.
{
  const dir = fixture("repo-badbase");
  applyChange(dir);
  const run = runWith(dir, { commit: "0".repeat(40), clean: true }, VERIFY);
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 0 && run.diagnostics.some((d) => d.includes("fail-to-pass skipped")), "an unusable base commit is a skipped check, not a failure");
  ok(git(dir, "worktree", "list").trim().split("\n").length === 1 && readdirSync(PLUGIN_TMP).length === 0, "the failure path removes the worktree and the temp folder");
}

// 6. A run without testsToAdd, or without a recorded base, is not checked and says nothing.
{
  const dir = fixture("repo-nothing");
  const base = recordBase(dir);
  applyChange(dir);
  const mgr = managerFor(dir);
  const none = runWith(dir, base, { commands: VERIFY.commands, testsToAdd: [] });
  const unrecorded = runWith(dir, null, VERIFY);
  ok((await mgr._baseFailToPassProblems(none)).length === 0 && none.diagnostics.length === 0, "no testsToAdd: nothing to check");
  ok((await mgr._baseFailToPassProblems(unrecorded)).length === 0 && unrecorded.diagnostics.some((d) => d.includes("fail-to-pass skipped")), "no recorded base commit: skipped with a note");
}

// 7. Untracked dependency folders are linked into the base worktree: a test that fails there only because a dependency
//    is missing must not count as "fails on base"; the links go away with the worktree and the real folder is untouched.
{
  const dir = fixture("repo-deps");
  writeFileSync(join(dir, ".gitignore"), "node_modules\n");
  git(dir, "add", "-A");
  git(dir, "commit", "-q", "-m", "ignore deps");
  mkdirSync(join(dir, "node_modules", "dep"), { recursive: true });
  writeFileSync(join(dir, "node_modules", "dep", "index.js"), "module.exports = 1;\n");
  const base = recordBase(dir);
  ok(base?.clean === true, "recordBase: an ignored dependency folder does not make the tree dirty");
  mkdirSync(join(dir, "tests"));
  writeFileSync(join(dir, "tests", "needs-dep.cjs"), "require('dep');\n");
  const run = runWith(dir, base, { commands: [{ command: "node tests/needs-dep.cjs", purpose: "dep" }], testsToAdd: ["tests/needs-dep.cjs"] });
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 1 && problems[0].includes("tests/needs-dep.cjs"), `a test that passes on the base once the project's dependencies are present is a finding (${problems.join(" | ")})`);
  ok(existsSync(join(dir, "node_modules", "dep", "index.js")), "removing the base worktree leaves the real dependency folder untouched");
  ok(git(dir, "worktree", "list").trim().split("\n").length === 1 && readdirSync(PLUGIN_TMP).length === 0, "the dependency links are removed with the worktree");
}

// 8. The test files a test-designer stage wrote go through the same check, even when the plan's testsToAdd does not list them.
{
  const dir = fixture("repo-designer");
  const base = recordBase(dir);
  applyChange(dir);
  const run = runWith(dir, base, { commands: VERIFY.commands, testsToAdd: [] });
  run.stages.push({ id: "fl-test-designer", role: "test-designer", status: "passed", verifiedChangedPaths: ["tests/already-true.cjs", "tests/new-behaviour.cjs"], result: {} });
  const problems = await managerFor(dir)._baseFailToPassProblems(run);
  ok(problems.length === 1 && problems[0].includes("tests/already-true.cjs") && !problems[0].includes("new-behaviour"),
    `a test the test-designer wrote that passes on the base is a finding (${problems.join(" | ")})`);
}

if (failed) {
  console.error(`${failed} check(s) failed`);
  process.exit(1);
}
console.log("new tests must fail on the base: all checks passed");
