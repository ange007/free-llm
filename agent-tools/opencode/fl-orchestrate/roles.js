// fl-orchestrate / roles.js
// Role tables shared by the runner and its helper modules.

// Role -> OpenCode agent (spec 10). `debugger` is diagnosis-side by default;
// fix-side debugging is carried by `implementer` stages in the engine DAG.
export const ROLE_AGENTS = Object.freeze({
  scout: "explore",
  explorer: "explore",
  planner: "fl-planner",
  architect: "fl-planner",
  researcher: "fl-planner",
  analyst: "fl-planner",
  reporter: "fl-planner",
  implementer: "fl-implementer",
  reviewer: "fl-reviewer",
  tester: "fl-reviewer",
  debugger: "fl-reviewer",
  // The test-designer (07-roles 4.3) writes test files only; it has its own agent so that its tools differ from the implementer.
  "test-designer": "fl-test-designer",
  // The security-reviewer (4.7) is a second reviewer beside the general one: the same read-only agent, a narrower handoff.
  "security-reviewer": "fl-reviewer",
  // The qa-explorer (4.5) walks the result in a browser and never writes: its own agent, so that its tools are its own.
  "qa-explorer": "fl-qa-explorer",
});

export const PLANNING_ROLES = new Set(["scout", "explorer", "planner", "architect", "researcher", "analyst", "reporter"]);
export const WRITE_ROLES = new Set(["implementer"]);
// Roles that may run checked commands (bash: ask) -> serialized like writers.
export const EXEC_ROLES = new Set(["tester"]);
// Roles that write in a write run, but only test files: they take the writer slot and have their diff checked against
// isTestPath, and are not authors of the production change (no recut, no reviewer-driven revision, no probe writer).
export const TEST_WRITE_ROLES = new Set(["test-designer"]);
// Roles that judge the author's change: a critical finding of one fails the author stage (a revision, then the checks and the
// reviews run again). The reviewers must also have read every changed file (stage.requiredReview); the qa-explorer need not.
export const REVIEWER_ROLES = new Set(["reviewer", "security-reviewer"]);
export const FINDING_ROLES = new Set([...REVIEWER_ROLES, "qa-explorer"]);

// What counts as a test path, for the session permission rules (wildcard patterns, `*` also crosses `/`) and for the gate
// that audits the session diff. The two must agree; the patterns are the narrower or equal side.
export const TEST_PATH_PATTERNS = Object.freeze([
  "tests/*", "*/tests/*", "test/*", "*/test/*", "__tests__/*", "*/__tests__/*", "spec/*", "*/spec/*",
  "*.test.*", "*.spec.*", "test_*.py", "*/test_*.py", "*_test.*", "*Test.php", "*_spec.rb",
]);
export function isTestPath(path) {
  if (typeof path !== "string" || !path) return false;
  const parts = path.replaceAll("\\", "/").split("/");
  const file = parts.pop();
  if (parts.some((part) => part === "tests" || part === "test" || part === "__tests__" || part === "spec")) return true;
  return /\.(test|spec)\.[^.]+$/.test(file) || /^test_.+\.py$/.test(file) || /_test\.[A-Za-z0-9]+$/.test(file) || /Test\.php$/.test(file) || /_spec\.rb$/.test(file);
}

// OpenCode 2.x renamed tool permissions (bash -> shell, task -> subagent, apply_patch -> patch; seen in the 2.3.2 binary
// and in its "permission requested: shell (...)" prompts). A rule under the old name alone does not match there.
export const PERMISSION_ALIASES = Object.freeze({ bash: "shell", task: "subagent", apply_patch: "patch" });
