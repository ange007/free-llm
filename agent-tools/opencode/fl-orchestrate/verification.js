// fl-orchestrate / verification.js
// Verification by plan: the plan verification block, the skip reason and the lines of a tester/reviewer handoff.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { discoverTestHints } from "./project-facts.js";

// True when the executed shell command is the planned command: equal after trimming, optionally followed by trailing
// redirections (2>&1, > file, >> file). Pipes, ;, &&, || and extra arguments never count.
export function commandCovers(planned, executed) {
  let rest = String(executed ?? "").trim();
  for (let prev = null; prev !== rest;) {
    prev = rest;
    rest = rest.replace(/\s+(?:\d?>>?\s*&?[\w./\\-]+)$/, "").trim();
  }
  return rest === String(planned ?? "").trim() && rest !== "";
}

// Test selection: test only what the change touches. The planner chooses; the tester runs exactly that; the reviewer judges the choice.
export const NARROW_TESTS_RULE = "Test only what the change touches: name narrow commands for the changed behavior, direct callers and quick project checks. After integration, add scenarios that verify the changed components together. Reserve broad or full runs for an authorized release candidate or an explicit project requirement; explain their purpose. Never start a duplicate run after a disconnect. Without a recorded verdict, report the result as unknown.";
const REGRESSION_RULE = "Name the concrete regression existing tests would miss. Extend the nearest test for the same contract; add a durable test to the normal check only for a distinct gap. Mechanical edits or sufficient existing coverage need no new test. Keep environment-only probes temporary; isolate product bugs they uncover in durable regressions. For a fix, show failure for the expected reason on old behavior and a pass afterward. Test observable outcomes through normal entry points; for a refused mutation, prove no state change or external action. Mock external boundaries, synchronize race tests explicitly, and assert log text only when it is part of the contract.";

export const verificationMethods = {
  // The verification the plan decided: every passed planner's, else every passed implementer's (self-named). Merged:
  // commands are the union; "none" counts only when no command is named. Returns { source, commands, none, testsToAdd } or null.
  _planVerification(run) {
    const collect = (role) => run.stages.filter((s) => s.role === role && s.status === "passed" && s.result?.verification && typeof s.result.verification === "object" && !Array.isArray(s.result.verification))
      .map((s) => s.result.verification);
    for (const source of ["planner", "implementer"]) {
      const list = collect(source);
      if (!list.length) continue;
      const commands = [];
      for (const v of list) for (const c of Array.isArray(v.commands) ? v.commands : []) if (typeof c?.command === "string" && c.command && !commands.some((x) => x.command === c.command)) commands.push({ command: c.command, purpose: String(c.purpose ?? "") });
      const reasons = list.map((v) => v.none?.reason).filter((r) => typeof r === "string" && r);
      const testsToAdd = [...new Set(list.flatMap((v) => (Array.isArray(v.testsToAdd) ? v.testsToAdd : []).filter((p) => typeof p === "string")))];
      return { source, commands, none: commands.length ? null : reasons[0] ? { reason: reasons.join("; ").slice(0, 300) } : null, testsToAdd };
    }
    return null;
  },

  // A tester stage is skipped (recorded, not failed) when the plan says there is nothing to run and why.
  _verificationSkipReason(run, stage) {
    if (stage.role !== "tester" || run.mode !== "write") return null;
    const pv = this._planVerification(run);
    if (!pv?.none) return null;
    return `tests skipped: the ${pv.source}'s verification says none - ${pv.none.reason}`.slice(0, 400);
  },

  _testHintsLine() {
    const hints = discoverTestHints(this.workspace);
    return hints.length
      ? `project test hints (candidate commands from the project files; hints only, you decide): ${hints.map((h) => `${h.command} [${h.source}]`).join("; ")}`
      : "project test hints: no candidate test command was found in the project files (package.json, pytest/tox, Makefile, go.mod, Cargo.toml).";
  },

  // Verification part of a handoff, by stage role. The planner decides; the implementer follows the plan or, with no plan
  // verification, decides itself; the tester runs the plan's commands; the reviewer judges the reason / the self-named tests.
  _verificationLines(run, stage, role, isWrite) {
    const verificationShape = '"verification": {"commands":[{"command":"<exact command, one line>","purpose":"<why>"}],"testsToAdd":["<relative test file paths>"]} or {"none":{"reason":"<why no test can run, e.g. docs-only change or no test harness>"}}';
    const pv = this._planVerification(run);
    if (role === "planner" && stage.role === "planner") {
      return [
        this._testHintsLine(),
        `Also decide the verification and return it as ${verificationShape}. Discover how this project runs its tests from the hints and the project files, decide which tests to add or update (tests are written whenever possible), and name the exact commands that prove the change. Use none only with a concrete reason.`,
        NARROW_TESTS_RULE,
        REGRESSION_RULE,
      ];
    }
    if (role === "implementer" && isWrite) {
      if (pv?.source === "planner") {
        return [
          pv.testsToAdd.length ? `Write or update these tests together with the change (planned): ${JSON.stringify(pv.testsToAdd)}. Include them in changedPaths.` : "",
          pv.commands.length ? `The tester will run exactly: ${pv.commands.map((c) => c.command).join(" ; ")}` : "",
          REGRESSION_RULE,
        ];
      }
      return [
        this._testHintsLine(),
        `No plan verification exists, so also return it as ${verificationShape}. Write or update tests together with the change whenever possible (list them in testsToAdd and in changedPaths) and name the exact commands that run them; use none only with a concrete reason.`,
        NARROW_TESTS_RULE,
        REGRESSION_RULE,
      ];
    }
    if (role === "tester") {
      const lint = this.lintCommands?.length
        ? [`Also run these configured lint/quick checks, each as its own native shell call without pipes or extra wrappers (exit code 0 required, report them in tests): ${this.lintCommands.join(" ; ")}`]
        : [];
      if (pv?.commands.length) {
        return [...lint, `Run exactly these planned commands, each as its own native shell call without pipes or extra wrappers: ${pv.commands.map((c) => `${c.command} (${c.purpose})`).join(" ; ")}. Every one needs exit code 0 and must be reported in tests. You may run extra commands; an extra failing command fails the stage. Do not widen the set to the whole suite: the plan chose it to match the change.`];
      }
      return [...lint, 'The plan names no commands. Discover and run the relevant checks. If the project has no runnable checks, do NOT report blocked: return status "pass" with "tests": [] and "noTestsReason": "<why nothing could run>".', NARROW_TESTS_RULE, this._testHintsLine()];
    }
    if (role === "reviewer") {
      return [
        "Judge whether the checks cover the actual change. Collect blocking findings in one review; report minor observations separately without requiring another round.",
        REGRESSION_RULE,
        NARROW_TESTS_RULE,
        pv?.none ? `The plan declared NO tests: ${pv.none.reason}. Judge whether that reason holds for this change; if tests were possible, report a finding (warning, or critical when the risk is real).` : "",
        pv?.source === "implementer" && pv.commands.length
          ? `The implementer chose these tests itself (${pv.testsToAdd.length ? JSON.stringify(pv.testsToAdd) : "no new test files"}; commands: ${pv.commands.map((c) => c.command).join(" ; ")}). Check that the tests actually exercise the changed behavior and could fail without the change; a test that cannot catch a regression is a finding.`
          : "",
      ];
    }
    return [];
  },
};
