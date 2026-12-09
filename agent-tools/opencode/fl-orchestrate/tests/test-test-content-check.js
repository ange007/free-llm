// fl-orchestrate tests: the content of new and changed tests is checked by the implementer gate (Q2). A test file in the
// run's diff with no assertion (and no call to a configured checking helper), or one that reads a source file's text and
// matches it with a regex, is a revision item naming the file. Tests outside the diff are not inspected. Inline fixtures
// in a private temp dir, no network.
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { RunManager } from "../runner.js";
import { validateConfig } from "../contracts.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
}

const worktree = mkdtempSync(join(tmpdir(), "tmp-fl-content-"));
process.on("exit", () => rmSync(worktree, { recursive: true, force: true }));
const put = (path, text) => { mkdirSync(dirname(join(worktree, path)), { recursive: true }); writeFileSync(join(worktree, path), text); };

const managerWith = (extra = {}) => new RunManager({ store: false,
  client: { session: { message: async () => ({ data: null }) } }, v2client: { session: {} },
  directory: worktree, worktree,
  config: { enabled: true, schemaVersion: 1, testCommands: [], policy: "free_first", generation: { providerId: "free-llm", lanes: { plan: "free-llm/plan" } }, ...extra },
  assessment: null, capabilitySnapshot: null, now: () => Date.now(), log: () => {} });
const mgr = managerWith();

// The implementer gate for a write stage whose diff (and report) is exactly `paths`.
function gateFor(paths, m = mgr) {
  const run = { runId: "fl-t", task: "t", state: "running", mode: "write", stages: [], premium: { checkpoints: [], used: 0 }, diagnostics: [] };
  const result = { stageId: "s1", status: "pass", summary: "ok", evidence: [{ kind: "diff", ref: paths[0], observation: "seen" }], changedPaths: paths, unverified: [] };
  return m._gate(run, { id: "s1", role: "implementer", status: "pending" }, "implementer", result, paths.map((file) => ({ file })), true);
}
const named = (g, path) => g.problems.filter((p) => p.includes(path));

put("src/parser.js", "export const parse = (s) => s.trim();\n");

// No assertion
put("tests/empty.test.js", "import { parse } from '../src/parser.js';\nparse(' a ');\nconsole.log('done');\n");
put("tests/asserts.test.js", "import assert from 'node:assert/strict';\nimport { parse } from '../src/parser.js';\nassert.equal(parse(' a '), 'a');\n");
put("tests/expects.test.js", "import { parse } from '../src/parser.js';\ntest('trims', () => { expect(parse(' a ')).toBe('a'); });\n");
put("tests/helper.test.js", "import { parse } from '../src/parser.js';\ncheck('trims', parse(' a ') === 'a', 'detail');\n");
put("tests/custom-helper.test.js", "import { parse } from '../src/parser.js';\nverifyThat('trims', parse(' a ') === 'a');\n");
put("tests/defines-only.test.js", "function ok(cond, name) { if (!cond) throw new Error(name); }\nconsole.log('no call');\n");
put("tests/test_py_empty.py", "from parser import parse\n\ndef test_trims():\n    parse(' a ')\n");
put("tests/test_py_asserts.py", "from parser import parse\n\ndef test_trims():\n    assert parse(' a ') == 'a'\n");
put("tests/ParserTest.php", "<?php\nclass ParserTest extends TestCase { public function testTrims() { $this->assertSame('a', parse(' a ')); } }\n");
put("tests/EmptyTest.php", "<?php\nclass EmptyTest extends TestCase { public function testTrims() { parse(' a '); } }\n");
put("tests/fixtures-helper.js", "export const make = () => ({});\n");

{
  const g = gateFor(["tests/empty.test.js"]);
  ok(!g.ok && g.revisable && named(g, "tests/empty.test.js").some((p) => p.includes("no assertion")), `a changed test file with no assertion is a revision item naming it (${g.problems.join(" | ")})`);
}
ok(gateFor(["tests/asserts.test.js"]).ok, "a test with assert calls is accepted");
ok(gateFor(["tests/expects.test.js"]).ok, "a test with expect calls is accepted");
ok(gateFor(["tests/helper.test.js"]).ok, "a test that calls the default checking helper (check) is accepted");
ok(gateFor(["tests/ParserTest.php"]).ok, "a PHP test with assert methods is accepted");
ok(gateFor(["tests/test_py_asserts.py"]).ok, "a Python test with an assert statement is accepted");
ok(!gateFor(["tests/test_py_empty.py"]).ok, "a Python test with no assert is a finding");
ok(!gateFor(["tests/EmptyTest.php"]).ok, "a PHP test with no assertion is a finding");
ok(!gateFor(["tests/defines-only.test.js"]).ok, "defining a helper without calling it is not an assertion");
ok(gateFor(["tests/fixtures-helper.js"]).ok, "a helper file inside tests/ (not named like a test) is not inspected");
ok(gateFor(["src/parser.js"]).ok, "a source file without assertions is not a test and is not flagged");

// Configurable helper names
{
  ok(!gateFor(["tests/custom-helper.test.js"]).ok, "an unlisted helper name does not count as an assertion by default");
  ok(!gateFor(["tests/expects.test.js"], managerWith({ testAssertionHelpers: ["verifyThat"] })).ok, "a configured helper list replaces the defaults (expect no longer counts)");
  const listed = managerWith({ testAssertionHelpers: ["verifyThat", "check"] });
  ok(gateFor(["tests/custom-helper.test.js"], listed).ok, "a configured helper name counts as an assertion");
  const wildcard = managerWith({ testAssertionHelpers: ["verify*"] });
  put("tests/wild.test.js", "verifyEqual(1, 1);\n");
  ok(gateFor(["tests/wild.test.js"], wildcard).ok, "a configured wildcard helper name counts as an assertion");
  ok(validateConfig({ schemaVersion: 1, testAssertionHelpers: ["check", "assert*"] }).ok, "the plugin options accept testAssertionHelpers");
  ok(!validateConfig({ schemaVersion: 1, testAssertionHelpers: ["a b"] }).ok && !validateConfig({ schemaVersion: 1, testAssertionHelpers: "check" }).ok, "testAssertionHelpers must be a list of plain names");
}

// Reading a source file's text and matching it with a regex
put("tests/greps-source.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nconst text = readFileSync(new URL('../src/parser.js', import.meta.url), 'utf8');\nassert.ok(/trim\\(\\)/.test(text));\n");
put("tests/py_greps_source_test.py", "import re\n\ndef test_source():\n    text = open('src/parser.js').read()\n    assert re.search(r'trim', text)\n");
put("tests/reads-fixture.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nconst data = JSON.parse(readFileSync('tests/data.json', 'utf8'));\nassert.equal(data.a, 1);\n");
put("tests/reads-source-no-regex.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nconst text = readFileSync('src/parser.js', 'utf8');\nassert.equal(text.length > 0, true);\n");
put("tests/regex-on-output.test.js", "import assert from 'node:assert/strict';\nimport { parse } from '../src/parser.js';\nassert.match(parse(' a1 '), /a\\d/);\n");
{
  const g = gateFor(["tests/greps-source.test.js"]);
  ok(!g.ok && g.revisable && named(g, "tests/greps-source.test.js").some((p) => p.includes("source text") && p.includes("src/parser.js")), `a JS test that regex-matches a source file's text is a revision item naming the test (${g.problems.join(" | ")})`);
  ok(!gateFor(["tests/py_greps_source_test.py"]).ok, "a Python test that regex-matches a source file's text is a finding");
}
ok(gateFor(["tests/reads-fixture.test.js"]).ok, "reading a data fixture is not reading source text");
ok(gateFor(["tests/reads-source-no-regex.test.js"]).ok, "reading source text without a regex match is not the pattern");
ok(gateFor(["tests/regex-on-output.test.js"]).ok, "a regex over a function's output is a normal assertion");

// The regex must be applied to what the read returned, and the read path must be a project source file
put("tests/data.json", "{\"a\":1}\n");
put("tests/fixtures/sample.js", "export const s = 1;\n");
put("tests/chained.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nassert.ok(readFileSync('src/parser.js', 'utf8').match(/trim/));\n");
put("tests/json-then-code-output.test.js", "import { readFileSync } from 'node:fs';\nimport { expect } from 'vitest';\nimport { parse } from '../src/parser.js';\nconst data = JSON.parse(readFileSync('tests/data.json', 'utf8'));\nexpect(parse(' a1 ')).toMatch(/a\\d/);\nexpect(data.a).toBe(1);\n");
put("tests/source-read-other-var-regexed.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nimport { parse } from '../src/parser.js';\nconst text = readFileSync('src/parser.js', 'utf8');\nconst out = parse(' a1 ');\nassert.ok(/a\\d/.test(out));\nassert.ok(text.length > 0);\n");
put("tests/reads-fixture-source.test.js", "import { readFileSync } from 'node:fs';\nimport assert from 'node:assert/strict';\nconst text = readFileSync('tests/fixtures/sample.js', 'utf8');\nassert.ok(/export/.test(text));\n");
put("tests/test_py_reads_data.py", "import re\n\ndef test_x():\n    raw = open('tests/data.json').read()\n    out = str(1)\n    assert re.search(r'1', out)\n    assert raw\n");
{
  const g = gateFor(["tests/chained.test.js"]);
  ok(!g.ok && named(g, "tests/chained.test.js").some((p) => p.includes("source text")), "a regex chained onto the read call's result is the pattern");
}
ok(gateFor(["tests/json-then-code-output.test.js"]).ok, "a JSON fixture read plus a regex on code output is not the pattern");
ok(gateFor(["tests/source-read-other-var-regexed.test.js"]).ok, "a source read that is never regexed is not the pattern even when another value is");
ok(gateFor(["tests/reads-fixture-source.test.js"]).ok, "a read under tests/fixtures is not a project source read");
ok(gateFor(["tests/test_py_reads_data.py"]).ok, "a Python read of a data file with a regex on other output is not the pattern");

// Only the run's diff is inspected
{
  const g = gateFor(["tests/asserts.test.js"]);
  ok(g.ok && !g.problems.some((p) => p.includes("empty.test.js")), "a bad test file outside the diff is not inspected");
  const both = gateFor(["tests/asserts.test.js", "tests/empty.test.js"]);
  ok(!both.ok && named(both, "tests/empty.test.js").length === 1 && named(both, "tests/asserts.test.js").length === 0, "only the offending file of the diff is named");
}

if (failed) {
  console.error(`${failed} check(s) failed`);
  process.exit(1);
}
console.log("test content check: all checks passed");
