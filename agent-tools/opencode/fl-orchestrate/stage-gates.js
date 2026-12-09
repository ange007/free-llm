// fl-orchestrate / stage-gates.js
// Quality gates (spec 11.2): the child's diff and tool parts, path mapping, and the gate that decides whether a stage result passes.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { readFileSync, statSync } from "node:fs";
import { isAbsolute, relative, resolve, sep } from "node:path";
import { runOnBase } from "./workspace-state.js";
import { FINDING_ROLES, PLANNING_ROLES, TEST_WRITE_ROLES } from "./roles.js";
import { TEST_LOG_MAX_ENTRIES, TEST_LOG_TAIL_BYTES, tailUtf8 } from "./handoffs.js";
import { commandCovers } from "./verification.js";

// ---- Q2: the content of new and changed tests ----------------------------------------------------------------------------
// Names that count as "this call checks something" when a test calls them. `*` ends a prefix (assert* matches assertSame).
// A project that checks through its own helper lists it in the plugin option testAssertionHelpers (replaces this list).
export const DEFAULT_ASSERTION_HELPERS = Object.freeze(["assert*", "expect*", "check", "ok"]);
const TEST_SOURCE_EXT = /\.(?:[cm]?[jt]sx?|py|php)$/;
const SOURCE_EXT = "(?:[cm]?[jt]sx?|vue|py|php|go|rs|java|rb|sh)";

// A test file is named like one (a file in tests/ that is a fixture or helper is not): test-x.js, x.test.ts, x.spec.js,
// test_x.py, x_test.py, XTest.php.
export function isTestFilePath(path) {
  const name = String(path ?? "").split("/").pop() ?? "";
  if (!TEST_SOURCE_EXT.test(name)) return false;
  return /^test[-_.]/i.test(name) || /[-_.](?:test|spec)\.[a-z]+$/i.test(name) || /_test\.py$/.test(name) || /[a-z0-9]Test\.php$/.test(name);
}

// ---- Weakened checks: what the implementer ADDED that turns a red check green without fixing it ----------------------------
// One list so a sibling (an operator-side gate) can mirror it. A marker counts only on a line the stage added
// (a line of `after` with no unmatched copy in `before`); the whole line is searched, so a marker inside a string literal counts too.
export const WEAKENING_MARKERS = Object.freeze({
  skip: Object.freeze(["it.skip", "test.skip", "describe.skip", "xit", "it.only", "test.only", "@pytest.mark.skip", "pytest.skip", "xfail", "markTestSkipped", "markTestIncomplete"]),
  suppression: Object.freeze(["eslint-disable", "@ts-ignore", "@ts-expect-error", "# noqa", "# type: ignore", "@phpstan-ignore"]),
});
const MARKER_PATTERNS = Object.entries(WEAKENING_MARKERS).flatMap(([family, names]) => names.map((name) =>
  ({ family, name, re: new RegExp(`(?<![\\w$])${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![\\w$])`) })));
const HAS_TEST = /(?<![\w$])(?:it|test|describe)(?:\.\w+)?\s*\(|\bdef\s+test_|\bfunction\s+test\w|@test\b|@Test\b/;

// Added lines of one diff entry as [{ line, text }] (line is 1-based in `after`). Multiset difference: a second copy of a line is added.
function addedLines(before, after) {
  const seen = new Map();
  for (const text of (typeof before === "string" ? before : "").split("\n")) seen.set(text, (seen.get(text) ?? 0) + 1);
  const added = [];
  (typeof after === "string" ? after : "").split("\n").forEach((text, index) => {
    const left = seen.get(text) ?? 0;
    if (left > 0) seen.set(text, left - 1);
    else added.push({ line: index + 1, text });
  });
  return added;
}

// Problems for one diff entry: [] when nothing was weakened. Needs the entry's before/after text; an entry without text is skipped.
export function weakeningFindings(path, entry) {
  if (typeof entry?.after !== "string" && entry?.status !== "deleted") return [];
  const before = typeof entry.before === "string" ? entry.before : "";
  const after = typeof entry.after === "string" ? entry.after : "";
  const out = [];
  if (isTestFilePath(path)) {
    if (entry.status === "deleted" || (before && !after.trim())) out.push(`weakened check: test file deleted: ${path}`);
    else if (HAS_TEST.test(before) && !HAS_TEST.test(after)) out.push(`weakened check: test file left with no test: ${path}`);
  }
  for (const { line, text } of addedLines(before, after)) {
    const hit = MARKER_PATTERNS.find((m) => m.re.test(text));
    if (hit) out.push(`weakened check: ${hit.family} marker "${hit.name}" added at ${path}:${line}`);
  }
  return out;
}

const stripComments = (text, path) => (/\.py$/.test(path)
  ? text.replace(/^\s*#.*$/gm, "")
  : text.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:\\])\/\/.*$/gm, "$1").replace(/^\s*#.*$/gm, ""));

const NON_SOURCE_DIRS = new Set(["tests", "test", "__tests__", "spec", "specs", "fixtures", "__fixtures__", "testdata"]);
const REGEX_USE = /\.(?:match|matchAll|search)\(|\.test\(|toMatch\(|\bre\.\w+\(|\bpreg_match(?:_all)?\(|assertRegExp\(|assertMatchesRegularExpression\(|assertRegex\(|assertMatch\(|\bassert\.match\(/;
// True when a regex is applied to the value held in `name` (a /re/.test(name), name.match(...), re.search(p, name), toMatch ...).
function regexAppliedTo(code, name) {
  const v = name.replace(/\$/g, "\\$");
  return new RegExp([
    `\\/[^/\\n]+\\/[a-z]*\\.(?:test|exec)\\(\\s*${v}(?![\\w$])`,
    `(?<![\\w$])${v}\\.(?:match|matchAll|search)\\(`,
    `\\bre\\.\\w+\\([^)\\n]*(?<![\\w$])${v}(?![\\w$])`,
    `\\bpreg_match(?:_all)?\\([^)\\n]*(?<![\\w$])${v}(?![\\w$])`,
    `expect\\(\\s*${v}(?![\\w$])[^\\n]*toMatch`,
    `\\bassert\\.match\\(\\s*${v}(?![\\w$])`,
    `\\bassert(?:Regex|RegExp|MatchesRegularExpression)\\([^)\\n]*(?<![\\w$])${v}(?![\\w$])`,
    `new RegExp\\([^)\\n]*\\)\\.test\\(\\s*${v}(?![\\w$])`,
  ].join("|")).test(code);
}

function helperPattern(names) {
  const parts = names.map((name) => name.replace(/[^\w$*]/g, "")).filter(Boolean)
    .map((name) => name.endsWith("*") ? `${name.slice(0, -1)}[\\w$]*` : name);
  return parts.length ? new RegExp(`(?<![\\w$])(?<!\\b(?:function|def)\\s+)(?:${parts.join("|")})\\s*\\(`) : null;
}

// Findings for one test file's text: [] when it is fine. `helpers` are names (see DEFAULT_ASSERTION_HELPERS).
export function testContentFindings(path, text, helpers = DEFAULT_ASSERTION_HELPERS) {
  if (!isTestFilePath(path) || typeof text !== "string") return [];
  const code = stripComments(text, path);
  const findings = [];
  const call = helperPattern([...new Set(["assert", ...helpers])]);
  const pythonAssert = /^\s*assert\s+\S/m.test(code);
  const dotted = /(?<![\w$])assert\s*\./.test(code);
  if (!(call && call.test(code)) && !pythonAssert && !dotted) findings.push(`test file has no assertion and calls no checking helper: ${path}`);
  // Reads a project source file (not a test, fixture or data folder) as text and applies a regex to what the read returned:
  // in the same statement, or to the variable the result was assigned to.
  const lines = code.split("\n");
  const literal = new RegExp(`["'\`]([^"'\`\\n]+\\.${SOURCE_EXT})["'\`]`, "g");
  for (let i = 0; i < lines.length && !findings.some((f) => f.includes("source text")); i++) {
    const read = /\b(?:readFileSync|readFile|read_text|file_get_contents|open)\s*\(/.exec(lines[i]);
    if (!read) continue;
    let end = i;
    while (end < lines.length - 1 && end < i + 3 && !/[;{}]\s*$/.test(lines[end]) && !(/\.py$/.test(path) && end === i)) end++;
    const statement = lines.slice(i, end + 1).join("\n");
    const target = [...statement.matchAll(literal)].map((m) => m[1]).find((p) => !isTestFilePath(p) && !p.split(/[\\/]/).some((seg) => NON_SOURCE_DIRS.has(seg)));
    if (!target) continue;
    const assigned = /(?:^|[\s;(])(?:const|let|var)?\s*([A-Za-z_$][\w$]*)\s*=[^=]/.exec(lines[i].slice(0, read.index + 1) + " ")?.[1];
    if (REGEX_USE.test(statement) || (assigned && regexAppliedTo(code.slice(code.indexOf(statement) + statement.length), assigned))) {
      findings.push(`test file reads source text of ${target} and matches it with a regex: ${path}`);
    }
  }
  return findings;
}

export const gateMethods = {
  async _childDiff(childID, messageID) {
    // OpenCode 1.19.5 returns an empty diff when messageID is omitted.
    if (typeof messageID !== "string" || !messageID) return null;
    try {
      const response = await this.v2.session.diff({ sessionID: childID, directory: this.directory, messageID });
      const diff = response?.data ?? response;
      return Array.isArray(diff) ? diff : null;
    } catch {
      return null;
    }
  },

  async _childToolParts(childID) {
    try {
      const response = await this.v2.session.messages({ sessionID: childID, directory: this.directory, limit: 64 });
      const messages = response?.data ?? response;
      if (!Array.isArray(messages)) return [];
      return messages.flatMap((message) => message?.info?.role === "assistant" &&
        message.info.sessionID === childID && Array.isArray(message.parts) ? message.parts : [])
        .filter((part) => part?.type === "tool" && part.sessionID === childID);
    } catch {
      return [];
    }
  },

  // Q2: findings for the test files of the run's diff (only those). The text comes from the working tree, else the diff entry.
  _testContentProblems(files, diff) {
    const out = [];
    const configured = this.config?.testAssertionHelpers;
    const helpers = Array.isArray(configured) && configured.length ? configured : DEFAULT_ASSERTION_HELPERS;
    for (const path of files) {
      if (!isTestFilePath(path) || !this._projectPath(path)) continue;
      let text = null;
      try {
        const full = resolve(this.worktree, path);
        if (statSync(full).size <= 512 * 1024) text = readFileSync(full, "utf8");
      } catch { /* deleted or unreadable: fall back to the diff */ }
      if (text === null) {
        const entry = diff.find((e) => this._worktreePath(e?.file) === path);
        if (typeof entry?.after === "string") text = entry.after;
      }
      if (text !== null) out.push(...testContentFindings(path, text, helpers));
    }
    return out;
  },

  _worktreePath(file) {
    if (typeof file !== "string") return "";
    return (isAbsolute(file) ? relative(this.worktree, file) : file).split(sep).join("/");
  },

  _projectPath(file) {
    if (typeof file !== "string" || !file || file.includes("\0") || isAbsolute(file) || /^[A-Za-z]:|^\\\\/.test(file)) return false;
    const parts = file.replaceAll("\\", "/").split("/");
    return !parts.some((part) => part === ".." || !part);
  },

  // Q4: every new test the plan names must FAIL on the commit the run started from. The plugin runs the planned commands
  // that name those files in a temporary worktree at that commit (the new files copied in) and never trusts a report. A
  // command that exits 0 there means the test does not need the change: one problem per such file. Anything that makes the
  // check impossible (not git, dirty start tree, no command names the file, git failure) is a note in run.diagnostics.
  async _baseFailToPassProblems(run) {
    const pv = this._planVerification(run);
    // The planned new tests plus the test files a passed test-designer stage wrote (its gate verified them from the session diff).
    const designed = run.stages.filter((s) => TEST_WRITE_ROLES.has(s.role) && s.status === "passed").flatMap((s) => s.verifiedChangedPaths ?? []);
    const tests = [...new Set([...(pv?.testsToAdd ?? []), ...designed])].filter((path) => this._projectPath(path));
    if (!tests.length) return [];
    const note = (text) => {
      const line = `fail-to-pass skipped: ${text}`;
      if (!run.diagnostics.includes(line)) run.diagnostics.push(line);
      return [];
    };
    if (!run.baseCommit) return note("the workspace has no git commit recorded at run start");
    if (run.baseClean !== true) return note("the working tree was not clean at run start");
    const covering = new Map(tests.map((path) => [path, pv.commands.map((c) => c.command).filter((command) => command.includes(path))]));
    const unnamed = tests.filter((path) => !covering.get(path).length);
    const commands = [...new Set([...covering.values()].flat())];
    if (!commands.length) return note(`no planned command names ${unnamed.join(", ")}`);
    if (unnamed.length) note(`no planned command names ${unnamed.join(", ")}`);
    const outcome = await runOnBase({ directory: this.worktree, commit: run.baseCommit, files: tests.filter((path) => covering.get(path).length), commands });
    if (!outcome.ok) return note(`could not run the tests on the base commit (${outcome.reason})`);
    const passed = new Set(outcome.results.filter((r) => r.exit === 0).map((r) => r.command));
    const problems = [];
    for (const [path, list] of covering) {
      const hit = list.find((command) => passed.has(command));
      if (hit) problems.push(`test does not fail without the change: ${path} passes on the base commit ${run.baseCommit.slice(0, 8)} (${hit.slice(0, 120)})`);
    }
    return problems;
  },

  _gate(run, stage, role, result, diff, isWrite, nativeParts = []) {
    const problems = [];
    const unverified = [];
    let contentOnly = false;
    if (result.status === "blocked") {
      problems.push("stage reported blocked");
      if (typeof result.summary === "string") problems[0] += `: ${result.summary.slice(0, 200)}`;
      return { ok: false, problems, revisable: false };
    }
    const changesRequested = result.status === "changes";
    if (changesRequested && !isWrite) {
      problems.push("stage reported changes");
      return { ok: false, problems, revisable: true };
    }
    if (PLANNING_ROLES.has(role)) {
      if (!Array.isArray(result.scope) || !result.scope.length) problems.push("planning gate: scope empty");
      if (!Array.isArray(result.acceptance) || !result.acceptance.length) problems.push("planning gate: acceptance empty");
      for (const u of result.unverified ?? []) unverified.push(u);
    }
    if (role === "implementer") {
      if (isWrite) {
        const claimed = Array.isArray(result.changedPaths) ? result.changedPaths : [];
        if (diff === null) {
          problems.push("diff evidence unavailable - result marked unverified, mandatory gate not met");
          return { ok: false, problems, revisable: false };
        }
        if (claimed.length === 0 && diff.length === 0 && !stage.optionalWrites) {
          problems.push("no changes reported and no diff found - nothing verified");
          return { ok: false, problems, revisable: false };
        }
        if (claimed.length > 0 && Array.isArray(diff) && diff.length === 0) {
          problems.push("changedPaths reported but session diff is empty - claim not verified");
          return { ok: false, problems, revisable: false };
        }
        const files = new Set(diff.map((entry) => this._worktreePath(entry?.file)));
        if (claimed.length !== files.size || claimed.some((path) => !this._projectPath(path) || !files.has(path))) {
          problems.push(claimed.length === 0
            ? "session diff contains changes the stage did not report"
            : "reported changes do not match native session diff");
        }
        if ([...files].some((path) => !this._projectPath(path))) {
          problems.push("native session diff contains a file outside the project");
        }
        // Planning scope bounds implementation writes (defense in depth: the
        // session permission ruleset is the primary boundary, the gate is the audit).
        const scope = run.stages.flatMap((entry) =>
          entry.role === "planner" && entry.status === "passed" && Array.isArray(entry.result?.scope)
            ? entry.result.scope.filter((s) => typeof s === "string" && s.length > 0) : []);
        if (scope.length && files.size > 0 && !stage.optionalWrites) {
          const inScope = (path) => scope.some((s) =>
            path === s || path.startsWith(s.endsWith("/") ? s : s + "/"));
          const out = [...files].filter((path) => path && !inScope(path));
          if (out.length) problems.push(`changes outside planning scope: ${out.slice(0, 4).join(", ")}`);
        }
        if (problems.length === 0) {
          stage.verifiedChangedPaths = [...new Set([...(stage.verifiedChangedPaths ?? []), ...files])];
          // Q2: a weak test in the diff goes back to the implementer as a revision item.
          const weak = this._testContentProblems([...files], diff);
          if (weak.length) { problems.push(...weak); contentOnly = true; }
          // A marker or a deleted test in a file the planner named in its scope is a note (the task asked for it), not a refusal.
          const named = new Set(scope);
          for (const entry of diff) {
            const path = this._worktreePath(entry?.file);
            for (const finding of weakeningFindings(path, entry)) {
              if (named.has(path)) unverified.push(`${finding} (file named in the planning scope)`);
              else { problems.push(finding); contentOnly = true; }
            }
          }
          // P8-5: size of the native diff; lines are unknown (null) unless every entry reports additions/deletions.
          const counted = diff.every((entry) => Number.isFinite(entry?.additions) && Number.isFinite(entry?.deletions));
          stage.diffStats = { files: files.size, lines: counted ? diff.reduce((n, entry) => n + entry.additions + entry.deletions, 0) : null };
        }
        if (changesRequested) {
          const revisable = problems.length === 0;
          problems.push("stage reported changes");
          return { ok: false, problems, revisable };
        }
      } else {
        const claimed = Array.isArray(result.changedPaths) ? result.changedPaths : [];
        if (claimed.length > 0) {
          problems.push("read-only stage claims changedPaths - not possible without write mode");
          return { ok: false, problems, revisable: false };
        }
      }
    }
    if (role === "tester") {
      stage.testLogs = [];
      const tests = Array.isArray(result.tests) ? result.tests : [];
      // OpenCode 1.x named the shell tool "bash"; 2.x renamed it "shell".
      const native = [];
      for (const part of nativeParts) {
        if (part.tool !== "bash" && part.tool !== "shell") continue;
        const state = part.state;
        if (!this._isConfiguredTest(state?.input)) continue;
        native.push({
          command: state.input.command,
          passed: state.status === "completed" && state.metadata?.exit === 0,
        });
        // P1-8/P6-2: keep the exit code and the output tail for later stages; persisted with the run (tails <= 4096 bytes).
        const output = typeof state.output === "string" ? state.output : typeof state.metadata?.output === "string" ? state.metadata.output : null;
        if (stage.testLogs.length >= TEST_LOG_MAX_ENTRIES) stage.testLogs.shift();
        stage.testLogs.push({
          command: String(state.input.command).slice(0, 1000),
          exit: Number.isInteger(state.metadata?.exit) ? state.metadata.exit : null,
          tail: output === null ? null : tailUtf8(output, TEST_LOG_TAIL_BYTES),
          ref: `session ${part.sessionID ?? stage.childID ?? "?"}, tool part ${part.id ?? part.callID ?? "?"}`,
        });
      }
      // A native command is evidence for a reported command only when it IS that command, optionally followed by trailing
      // redirections (2>&1, > file, >> file): no pipe, ;, &&, || and no extra argument (commandCovers).
      const matches = (reported) => native.filter((entry) => commandCovers(reported, entry.command));
      const reported = new Set(tests.map((test) => test.command));
      const planCommands = this._planCommands(run);
      if (!tests.length) {
        // Only the discover-or-report tester (no plan commands) may have nothing to list, and only with a reason and no native command run.
        if (planCommands.length || native.length || typeof result.noTestsReason !== "string" || !result.noTestsReason.trim()) {
          problems.push("tester gate: checks require matching native exit-zero evidence; failed commands must be resolved");
        } else {
          (Array.isArray(result.unverified) ? result.unverified : (result.unverified = [])).push(`no automated checks ran: ${result.noTestsReason.slice(0, 200)}`);
          unverified.push(result.unverified.at(-1));
        }
      } else if (reported.size !== tests.length || tests.some((test) =>
        test.status !== "passed" || test.exitCode !== 0 || !matches(test.command).some((entry) => entry.passed)
      ) || native.some((entry) => !entry.passed)) {
        problems.push("tester gate: checks require matching native exit-zero evidence; failed commands must be resolved");
      }
      // Every plan command needs its own native exit-zero evidence: the exact command (trailing redirections allowed only).
      for (const command of planCommands) {
        const hit = native.some((entry) => entry.passed && commandCovers(command, entry.command));
        if (!hit) problems.push(`tester gate: plan command has no native exit-zero evidence: ${command.slice(0, 160)}`);
      }
      // The configured lint commands are part of the checks: each needs its own native exit-zero evidence too.
      for (const command of this.lintCommands) {
        if (!native.some((entry) => entry.passed && commandCovers(command, entry.command))) problems.push(`tester gate: lint command has no native exit-zero evidence: ${command.slice(0, 160)}`);
      }
    }
    if (stage.requiredReview) {
      const expected = run.stages.flatMap((entry) => entry.verifiedChangedPaths ?? []);
      // 1.x read input is "filePath"; 2.x renamed the field to "path".
      const inspected = new Set(nativeParts.filter((part) =>
        part.tool === "read" && part.state?.status === "completed"
      ).map((part) => this._worktreePath(part.state.input?.filePath ?? part.state.input?.path)));
      if (!expected.length || expected.some((path) => !inspected.has(path)) || !result.evidence?.length) {
        problems.push("independent review has no native inspection evidence for every changed file");
      }
    }
    if (FINDING_ROLES.has(role) || stage.requiredReview) {
      for (const f of result.findings ?? []) {
        if (f.severity === "critical") {
          problems.push(`${role} critical finding: ${String(f.message).slice(0, role === "qa-explorer" ? 400 : 200)}`);
          return { ok: false, problems, revisable: true };
        }
      }
    }
    return { ok: problems.length === 0, problems, revisable: contentOnly && problems.length > 0, unverified };
  },
};
