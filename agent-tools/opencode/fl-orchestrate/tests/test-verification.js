// fl-orchestrate tests: verification-by-plan (contract, hints, ruleset, gate, handoffs, vision). Offline.
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager, rulesetFor } from "../runner.js";
import { validateStageResult, validateVerification, VERIFICATION_LIMITS } from "../contracts.js";
import { discoverTestHints } from "../project-facts.js";
import { acceptsImageInput, resolveModelRoutes } from "../model-routes.js";
import { prompt } from "../prompts.generated.js";

// Temp directories are removed on exit, also when an assertion fails.
const made = [];
const tempDir = (prefix) => { const dir = mkdtempSync(join(tmpdir(), prefix)); made.push(dir); return dir; };
process.on("exit", () => { for (const dir of made) rmSync(dir, { recursive: true, force: true }); });

let failed = 0;
const ok = (cond, name) => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
};
const check = (v) => { const errors = []; validateVerification(v, errors); return errors; };

// ---- contract
{
  ok(check({ commands: [{ command: "npm test", purpose: "unit" }], testsToAdd: ["test/a.test.js"] }).length === 0, "verification: commands + testsToAdd valid");
  ok(check({ none: { reason: "docs-only change" } }).length === 0, "verification: none with a reason valid");
  ok(check({ commands: [], none: { reason: "no harness" }, testsToAdd: [] }).length === 0, "verification: none with empty commands valid");
  ok(check({}).length > 0, "verification: neither commands nor none is rejected");
  ok(check({ commands: [{ command: "npm test", purpose: "x" }], none: { reason: "r" } }).length > 0, "verification: none and commands are exclusive");
  ok(check({ none: { reason: "" } }).length > 0 && check({ none: {} }).length > 0, "verification: none needs a non-empty reason");
  ok(check({ commands: [{ command: "npm test\nrm -rf /", purpose: "x" }] }).length > 0, "verification: multi-line command rejected");
  ok(check({ commands: [{ command: " npm test", purpose: "x" }] }).length > 0, "verification: untrimmed command rejected");
  ok(check({ commands: [{ command: "npm test" }] }).length > 0, "verification: purpose required");
  ok(check({ commands: [{ command: "x".repeat(VERIFICATION_LIMITS.commandChars + 1), purpose: "p" }] }).length > 0, "verification: command length bounded");
  ok(check({ commands: Array.from({ length: VERIFICATION_LIMITS.maxCommands + 1 }, (_, i) => ({ command: `c${i}`, purpose: "p" })) }).length > 0, "verification: command count bounded");
  const base = { commands: [{ command: "npm test", purpose: "p" }] };
  for (const bad of ["/abs/t.js", "../t.js", "C:/t.js", "a//b.js", "a\\b.js"]) ok(check({ ...base, testsToAdd: [bad] }).length > 0, `verification: testsToAdd path ${bad} rejected`);
  ok(check({ ...base, testsToAdd: Array.from({ length: VERIFICATION_LIMITS.maxTests + 1 }, (_, i) => `t/${i}.js`) }).length > 0, "verification: testsToAdd count bounded");
  ok(check({ ...base, extra: 1 }).length > 0 && check([]).length > 0 && check(null).length > 0, "verification: unknown key / non-object rejected");

  const plan = { stageId: "s1", status: "pass", summary: "p", scope: ["src/"], steps: ["s"], acceptance: ["a"] };
  ok(validateStageResult(plan, "s1", "planner").ok, "planner: verification is optional for validation");
  ok(validateStageResult({ ...plan, verification: { none: { reason: "docs" } } }, "s1", "planner").ok, "planner: verification.none accepted");
  ok(!validateStageResult({ ...plan, verification: { commands: [] } }, "s1", "planner").ok, "planner: invalid verification rejected");
  const impl = { stageId: "s2", status: "pass", summary: "i", changedPaths: ["a.js"] };
  ok(validateStageResult({ ...impl, verification: { commands: [{ command: "npm test", purpose: "p" }], testsToAdd: ["a.test.js"] } }, "s2", "implementer").ok, "implementer: verification accepted");
  ok(!validateStageResult({ ...impl, verification: { testsToAdd: ["/x"], none: { reason: "r" } } }, "s2", "implementer").ok, "implementer: absolute testsToAdd rejected");
  const tester = { stageId: "t", status: "pass", summary: "t" };
  ok(!validateStageResult({ ...tester, tests: [] }, "t", "tester").ok, "tester: empty tests without a reason rejected");
  ok(validateStageResult({ ...tester, tests: [], noTestsReason: "no harness in this project" }, "t", "tester").ok, "tester: empty tests with noTestsReason accepted");
  ok(!validateStageResult({ ...tester, tests: [], noTestsReason: "" }, "t", "tester").ok, "tester: empty noTestsReason rejected");
}

// ---- discovery hints
{
  const root = tempDir("fl-hints-");
  ok(discoverTestHints(root).length === 0, "hints: empty project has none");
  writeFileSync(join(root, "package.json"), JSON.stringify({ scripts: { test: "node --test", "test:unit": "node --test unit", "test:e2e": "playwright test", lint: "eslint .", build: "vite build", "te st": "x" } }));
  writeFileSync(join(root, "pnpm-lock.yaml"), "");
  writeFileSync(join(root, "pytest.ini"), "[pytest]\n");
  writeFileSync(join(root, "Makefile"), "build:\n\tcc\ntest:\n\t./t\ncheck-all:\n\t./c\nlint:\n\tx\n");
  writeFileSync(join(root, "go.mod"), "module x\n");
  writeFileSync(join(root, "Cargo.toml"), "[package]\n");
  const cmds = discoverTestHints(root).map((h) => h.command);
  for (const want of ["pnpm test", "pnpm run test:unit", "pnpm run test:e2e", "pnpm run lint", "pytest", "make test", "make check-all", "go test ./...", "cargo test"]) ok(cmds.includes(want), `hints: ${want}`);
  ok(!cmds.some((c) => /build|te st|make lint/.test(c)), "hints: build, odd script names and non-test make targets are not suggested");
  const other = tempDir("fl-hints2-");
  writeFileSync(join(other, "package.json"), JSON.stringify({ scripts: { test: "echo \"Error: no test specified\" && exit 1" } }));
  writeFileSync(join(other, "tox.ini"), "[tox]\n");
  const o = discoverTestHints(other).map((h) => h.command);
  ok(!o.includes("npm test") && o.includes("tox"), "hints: the npm placeholder test script is ignored; tox.ini is a hint");
  ok(discoverTestHints(join(root, "missing")).length === 0, "hints: a missing directory yields none");
}

// ---- ruleset
{
  const native = [{ permission: "*", pattern: "*", action: "ask" }, { permission: "bash", pattern: "npm test", action: "deny" }, { permission: "bash", pattern: "dangerous *", action: "deny" }];
  const tester = rulesetFor("tester", "write", [], native, ["node --test", "npm run lint"]);
  const allows = tester.filter((r) => r.permission === "bash" && r.action === "allow");
  ok(allows.length === 2 && allows.every((r) => !/[*?]/.test(r.pattern)) && allows.map((r) => r.pattern).join() === "node --test,npm run lint", "ruleset: tester gets one exact allow rule per testCommand");
  const lastAllow = tester.findLastIndex((r) => r.action === "allow" && r.permission === "bash");
  const lastNativeDeny = tester.findLastIndex((r) => r.permission === "bash" && r.pattern === "dangerous *");
  ok(lastNativeDeny > lastAllow, "ruleset: native denials are re-appended after the allow rules");
  const withNativeDenied = rulesetFor("tester", "write", [], native, ["npm test"]);
  ok(withNativeDenied.findLastIndex((r) => r.permission === "bash" && r.pattern === "npm test" && r.action === "deny") > withNativeDenied.findLastIndex((r) => r.permission === "bash" && r.action === "allow"), "ruleset: a natively denied testCommand still ends up denied");
  ok(!rulesetFor("tester", "write", [], native, []).some((r) => r.permission === "bash" && r.action === "allow"), "ruleset: no testCommands, no allow rule (plan commands stay ask)");
  for (const role of ["implementer", "planner", "reviewer", "debugger"]) {
    ok(!rulesetFor(role, role === "implementer" ? "write" : "read", [], native, ["node --test"]).some((r) => r.permission === "bash" && r.action === "allow"), `ruleset: ${role} never gets a testCommands allow`);
  }
  const impl = rulesetFor("implementer", "write", ["src/a.js"], native, ["node --test"]);
  ok(impl.some((r) => r.permission === "question" && r.action === "deny"), "ruleset: write implementer cannot use the native question tool");
  ok(!impl.some((r) => r.permission === "bash" && r.pattern === "*" && r.action === "allow"), "ruleset: write implementer bash is not allowed wholesale");
  ok(rulesetFor("tester", "write", [], native, []).some((r) => r.permission === "question" && r.action === "deny") && rulesetFor("planner", "read", [], native, []).some((r) => r.permission === "question" && r.action === "deny"), "ruleset: question denied for every role");
  ok(!rulesetFor("tester", "write", [], native, ["a*b", "x\ny", ""]).some((r) => r.action === "allow" && r.permission === "bash"), "ruleset: wildcard / multi-line / empty entries never become allow rules");
}

// ---- gate, trivial review, handoffs
{
  const worktree = tempDir("fl-verif-");
  mkdirSync(join(worktree, "src"));
  const mgr = new RunManager({ store: false, client: { session: { message: async () => ({ data: null }) } }, v2client: { session: {} }, directory: worktree, worktree,
    config: { enabled: true, schemaVersion: 1, generation: { providerId: "free-llm", lanes: { plan: "plan" } } }, assessment: null, capabilitySnapshot: null, now: () => Date.now(), log: () => {} });
  const CMD = { commands: [{ command: "npm test", purpose: "unit" }, { command: "npm run lint", purpose: "style" }], testsToAdd: ["test/a.test.js"] };
  const planner = (verification) => ({ id: "s1", role: "planner", status: "passed", result: { stageId: "s1", status: "pass", summary: "p", scope: ["src/"], steps: [], acceptance: [], ...(verification ? { verification } : {}) } });
  const impl = (verification) => ({ id: "s2", role: "implementer", status: "passed", depends_on: ["s1"], result: { stageId: "s2", status: "pass", summary: "i", changedPaths: ["src/a.js"], ...(verification ? { verification } : {}) } });
  const run = (stages) => ({ runId: "fl-v", task: "fix it", mode: "write", state: "running", stages, diagnostics: [], answers: [] });
  const tester = { id: "t", role: "tester", status: "running" };
  const part = (command, exit) => ({ type: "tool", tool: "bash", state: { status: "completed", input: { command }, metadata: { exit } } });
  const res = (...cmds) => ({ stageId: "t", status: "pass", summary: "t", tests: cmds.map((command) => ({ command, status: "passed", exitCode: 0 })) });

  // gate: every plan command needs native exit-0 evidence
  const r1 = run([planner(CMD), impl()]);
  ok(mgr._gate(r1, { ...tester }, "tester", res("npm test", "npm run lint"), [], false, [part("npm test", 0), part("npm run lint", 0)]).ok, "gate: all plan commands with native exit 0 pass");
  let g = mgr._gate(r1, { ...tester }, "tester", res("npm test"), [], false, [part("npm test", 0)]);
  ok(!g.ok && g.problems.some((p) => /plan command has no native exit-zero evidence: npm run lint/.test(p)), "gate: a plan command that never ran fails the tester");
  g = mgr._gate(r1, { ...tester }, "tester", res("npm test", "npm run lint"), [], false, [part("npm test", 0), part("npm run lint", 1)]);
  ok(!g.ok, "gate: a plan command with a non-zero native exit fails");
  g = mgr._gate(r1, { ...tester }, "tester", res("npm test", "npm run lint"), [], false, [part("npm test:unit", 0), part("npm run lint", 0)]);
  ok(!g.ok, "gate: 'npm test:unit' is not evidence for 'npm test'");
  g = mgr._gate(r1, { ...tester }, "tester", res("npm test -- --watch=false", "npm run lint"), [], false, [part("npm test -- --watch=false", 0), part("npm run lint", 0)]);
  ok(!g.ok && g.problems.some((p) => /plan command has no native exit-zero evidence: npm test/.test(p)), "gate: the plan command followed by extra arguments is NOT evidence");
  g = mgr._gate(r1, { ...tester }, "tester", res("npm test", "npm run lint"), [], false, [part("npm test 2>&1", 0), part("npm run lint > lint.log", 0)]);
  ok(g.ok, "gate: the plan command with trailing redirections is evidence");
  ok(mgr._gate(r1, { ...tester }, "tester", res("npm test", "npm run lint", "node extra.js"), [], false, [part("npm test", 0), part("npm run lint", 0), part("node extra.js", 0)]).ok, "gate: extra commands are allowed when they pass");
  g = mgr._gate(r1, { ...tester }, "tester", { stageId: "t", status: "pass", summary: "t", tests: [], noTestsReason: "none" }, [], false, []);
  ok(!g.ok, "gate: a plan with commands cannot be answered with noTestsReason");

  // fallback tester: nothing said by the plan -> discover and run, or report a reason (never fail for 'no tests found')
  const r2 = run([planner(), impl()]);
  g = mgr._gate(r2, { ...tester }, "tester", { stageId: "t", status: "pass", summary: "t", tests: [], noTestsReason: "no test harness in the project" }, [], false, []);
  ok(g.ok && g.unverified.some((u) => /no automated checks ran: no test harness/.test(u)), "gate: with no plan commands, an empty list plus a reason passes and is recorded as unverified");
  g = mgr._gate(r2, { ...tester }, "tester", { stageId: "t", status: "pass", summary: "t", tests: [] }, [], false, []);
  ok(!g.ok, "gate: an empty list without a reason still fails");
  g = mgr._gate(r2, { ...tester }, "tester", { stageId: "t", status: "pass", summary: "t", tests: [], noTestsReason: "none" }, [], false, [part("ls", 0)]);
  ok(!g.ok, "gate: a reason is not accepted when the tester ran commands it did not report");
  ok(mgr._gate(r2, { ...tester }, "tester", res("python check.py"), [], false, [part("python check.py", 0)]).ok, "gate: discovered command with native evidence passes");

  // plan verification sources
  ok(mgr._planVerification(run([planner(CMD), impl({ none: { reason: "x" } })])).source === "planner", "plan: the planner's verification wins over the implementer's");
  const selfNamed = mgr._planVerification(run([planner(), impl(CMD)]));
  ok(selfNamed.source === "implementer" && selfNamed.commands.length === 2, "plan: without a planner verification the implementer's is used");
  ok(mgr._planVerification(run([planner(), impl()])) === null, "plan: nothing said -> null");
  ok(mgr._planVerification(run([planner({ none: { reason: "docs-only" } })])).none.reason === "docs-only", "plan: none carries its reason");
  ok(mgr._verificationSkipReason(run([planner({ none: { reason: "docs-only" } })]), tester) === "tests skipped: the planner's verification says none - docs-only", "plan: the tester skip reason is recorded");
  ok(mgr._verificationSkipReason(run([planner(CMD)]), tester) === null && mgr._verificationSkipReason(run([planner()]), tester) === null, "plan: commands or silence never skip the tester");
  ok(mgr._verificationSkipReason({ ...run([planner({ none: { reason: "d" } })]), mode: "read" }, tester) === null, "plan: a read-only run never skips (no tester there)");

  // handoffs
  const text = (r, stage, role, isWrite) => mgr._handoff(r, stage, role, isWrite);
  const pl = text(run([]), { id: "s1", role: "planner", purpose: "plan" }, "planner", false);
  ok(/project test hints/.test(pl) && /"verification"/.test(pl) && /tests are written whenever possible/.test(pl) && /none only with a concrete reason/.test(pl), "handoff: planner gets hints and the verification contract");
  const planned = run([planner(CMD)]);
  const ih = text(planned, { id: "s2", role: "implementer", purpose: "i" }, "implementer", true);
  ok(/Write or update these tests together with the change \(planned\): \["test\/a\.test\.js"\]/.test(ih) && !/No plan verification exists/.test(ih), "handoff: implementer writes the plan's testsToAdd");
  ok(/not the native question tool/.test(ih), "handoff: implementer is told questions go through the coordinator");
  const direct = text(run([]), { id: "s2", role: "implementer", purpose: "i" }, "implementer", true);
  ok(/No plan verification exists/.test(direct) && /"verification"/.test(direct) && /project test hints/.test(direct), "handoff: implementer without a plan names its own verification");
  const th = text(planned, { id: "t", role: "tester", purpose: "t" }, "tester", false);
  ok(/Run exactly these planned commands/.test(th) && /npm test \(unit\)/.test(th) && /npm run lint \(style\)/.test(th), "handoff: tester runs the plan's commands");
  const th2 = text(run([planner(), impl()]), { id: "t", role: "tester", purpose: "t" }, "tester", false);
  ok(/noTestsReason/.test(th2) && /do NOT report blocked/.test(th2), "handoff: the fallback tester discovers or reports a reason, never blocked");
  const none = run([planner({ none: { reason: "docs-only" } })]);
  const rh = text(none, { id: "r", role: "reviewer", purpose: "r", requiredReview: true }, "reviewer", false);
  ok(/The plan declared NO tests: docs-only\. Judge whether that reason holds/.test(rh), "handoff: reviewer judges the no-test reason");
  const self = text(run([planner(), impl(CMD)]), { id: "r", role: "reviewer", purpose: "r", requiredReview: true }, "reviewer", false);
  ok(/The implementer chose these tests itself/.test(self) && /exercise the changed behavior/.test(self), "handoff: reviewer checks self-named tests (anti self-certification)");
  const fromPlan = text(planned, { id: "r", role: "reviewer", purpose: "r", requiredReview: true }, "reviewer", false);
  ok(!/chose these tests itself/.test(fromPlan) && !/NO tests/.test(fromPlan), "handoff: a planner-defined verification adds no extra reviewer text");

  // narrow-tests rule: planner names narrow commands, tester runs exactly them, reviewer judges the selection
  ok(/Test only what the change touches/.test(pl) && /authorized release candidate/.test(pl) && /report the result as unknown/.test(pl), "narrow: planner reserves broad runs for release and reports interrupted tests honestly");
  ok(direct.includes(prompt("verification.narrow-tests")), "narrow: an implementer without a plan gets the same rule");
  ok(/Do not widen the set to the whole suite/.test(th) && /Every one needs exit code 0/.test(th), "narrow: tester runs exactly the planned set, not wider");
  ok(th2.includes(prompt("verification.narrow-tests")), "narrow: a tester without planned commands picks narrow checks");
  ok(/checks cover the actual change/.test(rh) && /one review/.test(rh), "narrow: reviewer checks coverage and groups blockers");

  // regression rule: the planner, both implementer paths and the reviewer carry it; the tester runs commands and does not
  ok(/Name the concrete regression/.test(pl) && /assert log text only when it is part of the contract/.test(pl), "regression: the planner prompt carries the regression rule, its head and tail pinned");
  ok(/Name the concrete regression/.test(ih), "regression: an implementer with a plan carries the regression rule");
  ok(/Name the concrete regression/.test(direct), "regression: an implementer without a plan carries the regression rule");
  ok(/Name the concrete regression/.test(rh), "regression: the reviewer prompt carries the regression rule");
  ok(!/Name the concrete regression/.test(th), "regression: the tester gets the planned commands, not the regression prose");

  // trivial-review skip needs plan commands with native exit 0
  // The commands must come from the PLANNER; `from` "implementer" gives them to the implementer (self-named) instead.
  const trivialRun = (verification, logs, from = "planner") => {
    const w = { ...impl(from === "implementer" ? verification : undefined), diffStats: { files: 1, lines: 7 }, verifiedChangedPaths: ["src/a.js"], attempt: 1, errors: [] };
    const t = { id: "t", role: "tester", status: "passed", attempt: 1, errors: [], testLogs: logs, result: { stageId: "t", status: "pass", summary: "t" } };
    return { ...run(from === "planner" ? [planner(verification), w, t] : [w, t]), strategy: "direct", analysis: { risk: 1 }, stages: [...(from === "planner" ? [planner(verification)] : []), { ...w, difficulty: "light" }, t] };
  };
  const reviewer = { id: "r", role: "reviewer", requiredReview: true };
  const good = [{ command: "npm test", exit: 0 }, { command: "npm run lint", exit: 0 }];
  ok(typeof mgr._trivialReviewReason(trivialRun(CMD, good), reviewer) === "string", "trivial: every plan command with exit 0 allows the skip");
  ok(mgr._trivialReviewReason(trivialRun(CMD, [good[0]]), reviewer) === null, "trivial: a plan command without evidence keeps the reviewer");
  ok(mgr._trivialReviewReason(trivialRun({ none: { reason: "docs" } }, []), reviewer) === null, "trivial: verification.none keeps the reviewer");
  ok(mgr._trivialReviewReason(trivialRun(undefined, good), reviewer) === null, "trivial: no plan verification keeps the reviewer (testCommands do not count)");
  ok(mgr._trivialReviewReason(trivialRun(CMD, good, "implementer"), reviewer) === null, "trivial: commands named by the implementer itself never skip the review (planner only)");
  const wrapped = [{ command: "npm test | tee o.log", exit: 0 }, { command: "npm run lint", exit: 0 }];
  ok(mgr._trivialReviewReason(trivialRun(CMD, wrapped), reviewer) === null, "trivial: a piped plan command is not evidence");
}

// ---- vision for direct models
{
  const base = { providerID: "connected", enabled: true, cost: [{ input: 0, output: 0 }], capabilities: { tools: true }, limit: { context: 32000, output: 4096 } };
  const cfg = { schemaVersion: 1, generation: { providerId: "gateway", roleRoutes: { implementer: { free: [{ providerID: "connected", modelID: "seer" }] } } } };
  const caps = (model) => resolveModelRoutes(cfg, [{ ...base, id: "seer", ...model }]).directCapabilities["direct-route-free-implementer"].capabilities;
  ok(caps({ capabilities: { tools: true, input: { text: true, image: true } } }).includes("vision"), "vision: V1 capabilities.input.image");
  ok(caps({ modalities: { input: ["text", "image"], output: ["text"] } }).includes("vision"), "vision: modalities.input lists image");
  ok(caps({ capabilities: { tools: true, input: ["text", "image"] } }).includes("vision"), "vision: capabilities.input as a list");
  ok(!caps({ capabilities: { tools: true, input: { text: true, image: false } } }).includes("vision") && !caps({}).includes("vision"), "vision: nothing stated or image false -> no vision");
  ok(acceptsImageInput(null) === false && acceptsImageInput({ modalities: { input: ["text"] } }) === false, "vision: absent / text-only models do not accept images");

  const seer = { ...base, id: "seer", capabilities: { tools: true, input: { image: true } } };
  const blind = { ...base, id: "blind" };
  const route = (model) => resolveModelRoutes({ schemaVersion: 1, generation: { providerId: "gateway", roleRoutes: { implementer: { free: [{ providerID: "connected", modelID: model }] } } } }, [seer, blind]);
  const worktree = tempDir("fl-vision-");
  const mk = (r) => new RunManager({ store: false, config: r.config, directCapabilities: r.directCapabilities, worktree, directory: worktree });
  const stage = { role: "implementer", recommended_lane: "code", required_capabilities: ["vision"] };
  ok(mk(route("seer"))._selectLane(stage, { ok: false }, null, "free")?.model === "seer", "vision: an image task routes to a direct model with image input");
  ok(mk(route("blind"))._selectLane(stage, { ok: false }, null, "free") === null, "vision: a direct model without image input is not admitted for an image task");
}

if (failed) { console.error(`${failed} verification test(s) failed`); process.exit(1); }
console.log("all verification tests passed");
