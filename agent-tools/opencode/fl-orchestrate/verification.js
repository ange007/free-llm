// fl-orchestrate / verification.js
// Verification by plan: the plan verification block, the skip reason and the lines of a tester/reviewer handoff.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { discoverTestHints } from "./project-facts.js";
import { prompt as promptText, fill as fillPrompt } from "./prompts.generated.js";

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
export const NARROW_TESTS_RULE = promptText("verification.narrow-tests");
const REGRESSION_RULE = promptText("verification.regression");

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
      ? fillPrompt("verification.hints", { hints: hints.map((h) => `${h.command} [${h.source}]`).join("; ") })
      : promptText("verification.hints-none");
  },

  // Verification part of a handoff, by stage role. The planner decides; the implementer follows the plan or, with no plan
  // verification, decides itself; the tester runs the plan's commands; the reviewer judges the reason / the self-named tests.
  _verificationLines(run, stage, role, isWrite) {
    const verificationShape = promptText("verification.shape");
    const pv = this._planVerification(run);
    if (role === "planner" && stage.role === "planner") {
      return [
        this._testHintsLine(),
        fillPrompt("verification.planner", { shape: verificationShape }),
        NARROW_TESTS_RULE,
        REGRESSION_RULE,
      ];
    }
    if (role === "implementer" && isWrite) {
      if (pv?.source === "planner") {
        return [
          pv.testsToAdd.length ? fillPrompt("verification.implementer-planned-tests", { tests: JSON.stringify(pv.testsToAdd) }) : "",
          pv.commands.length ? fillPrompt("verification.implementer-planned-commands", { commands: pv.commands.map((c) => c.command).join(" ; ") }) : "",
          REGRESSION_RULE,
        ];
      }
      return [
        this._testHintsLine(),
        fillPrompt("verification.implementer-unplanned", { shape: verificationShape }),
        NARROW_TESTS_RULE,
        REGRESSION_RULE,
      ];
    }
    if (role === "tester") {
      const lint = this.lintCommands?.length
        ? [fillPrompt("verification.tester-lint", { commands: this.lintCommands.join(" ; ") })]
        : [];
      if (pv?.commands.length) {
        return [...lint, fillPrompt("verification.tester-planned", { commands: pv.commands.map((c) => `${c.command} (${c.purpose})`).join(" ; ") })];
      }
      return [...lint, promptText("verification.tester-unplanned"), NARROW_TESTS_RULE, this._testHintsLine()];
    }
    if (role === "reviewer") {
      return [
        promptText("verification.reviewer"),
        REGRESSION_RULE,
        NARROW_TESTS_RULE,
        pv?.none ? fillPrompt("verification.reviewer-no-tests", { reason: pv.none.reason }) : "",
        pv?.source === "implementer" && pv.commands.length
          ? fillPrompt("verification.reviewer-self-chosen", { tests: pv.testsToAdd.length ? JSON.stringify(pv.testsToAdd) : "no new test files", commands: pv.commands.map((c) => c.command).join(" ; ") })
          : "",
      ];
    }
    return [];
  },
};
