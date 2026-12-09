// What `npm test` runs is the whole contract: CI's js-plugin job calls `npm test` and names no file, so a
// tests/test-*.js that is not invoked by scripts.test runs nowhere. That is what happened to
// test-orchestration-boundaries.js until 2026-11-29 (a test-suite audit found it) and nothing said
// so, because `npm test` was green either way. Measured 2026-11-30 on efdafad: dropping that one chain segment gives
// `npm test` rc=0 with the file never executed.
//
// npm runs `pretest` before `test`, so this check runs before the chain and is not part of the set it validates: a
// segment cannot certify its own presence. Its name avoids the `test-*.js` glob on purpose and lives beside the
// suite's other helpers (assessment-fixture.js, legacy-policy.js).
//
// The chain is `&&`-joined, so every segment must BE an invocation. A segment that is anything else is not one, and
// a chain that holds one is not the aggregate this check stands behind: a leading `# && ` comments the whole line
// out in the shell (the runs happen none), `echo node tests/<file>` only prints the command, a piped segment
// reports `tee`'s exit code, and an empty spot is a broken join. Measured 2026-11-30: with "# && " in front of the
// chain as committed, the shell runs no test at all and npm test is green - the bypass this parse closes.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const manifest = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8"));

// One file exempt from the aggregate, named with its reason and nothing else: test-offline-smoke.js reads the host's
// own opencode.jsonc (~/.config/opencode), so registering it would make `npm test` red on every machine where the
// plugin is not installed yet. A second exemption is an edit to this line, in the open, not a list that grows.
const MANUAL_SMOKE = "test-offline-smoke.js";

// Parse, never filter: every `&&` segment of the chain, trimmed, with the file it invokes or null.
const parsed = String(manifest.scripts.test ?? "").split("&&").map((segment) => {
  const text = segment.trim();
  return { text, file: /^node tests\/(test-[A-Za-z0-9._-]+\.js)$/.exec(text)?.[1] ?? null };
});

const unsupported = parsed.filter((segment) => !segment.file).map((segment) => JSON.stringify(segment.text));
assert.deepEqual(unsupported, [], `every && segment of scripts.test must be exactly node tests/<file>, got: ${unsupported.join(", ")}`);

const invoked = parsed.map((segment) => segment.file);
const counts = new Map();
for (const file of invoked) counts.set(file, (counts.get(file) ?? 0) + 1);
const onDisk = readdirSync(join(ROOT, "tests")).filter((name) => /^test-.*\.js$/.test(name)).sort();

const twice = [...counts].filter(([, times]) => times > 1).map(([file]) => file);
assert.deepEqual(twice, [], `these test files are invoked more than once by scripts.test: ${twice.join(", ")}`);

const nowhere = onDisk.filter((name) => name !== MANUAL_SMOKE && !counts.has(name));
assert.deepEqual(nowhere, [], `these test files run nowhere: add them to scripts.test or say why not: ${nowhere.join(", ")}`);

assert.ok(onDisk.includes(MANUAL_SMOKE), `the manual exception names ${MANUAL_SMOKE}, which is not in tests/`);
assert.ok(!counts.has(MANUAL_SMOKE), `${MANUAL_SMOKE} is a check of an installed configuration: keep it out of scripts.test (it reads the host's own opencode.jsonc)`);

console.log(`suite chain: ${invoked.length} segments, ${counts.size} distinct test files, every segment a plain invocation, ${MANUAL_SMOKE} exempt (manual, reads the host's opencode.jsonc)`);