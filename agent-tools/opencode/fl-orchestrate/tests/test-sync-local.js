// sync-local.js: copies only the changed files of the built package (dist/, package.json, README.md), never the
// sources, tests/ or node_modules/, and deletes nothing.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pluginFiles, sync } from "../sync-local.js";

let failed = 0;
function test(name, fn) {
  try { fn(); console.log(`ok - ${name}`); } catch (error) { failed++; console.log(`not ok - ${name}\n  ${error.message}`); }
}

// Every temp tree is removed on exit, also when an assertion above fails.
const made = [];
process.on("exit", () => { for (const dir of made) rmSync(dir, { recursive: true, force: true }); });

function tree() {
  const src = mkdtempSync(join(tmpdir(), "fl-sync-src-")), dst = mkdtempSync(join(tmpdir(), "fl-sync-dst-"));
  made.push(src, dst);
  for (const dir of ["tests", "node_modules/x", "dist"]) mkdirSync(join(src, dir), { recursive: true });
  writeFileSync(join(src, "index.js"), "source\n");
  writeFileSync(join(src, "gui.tsx"), "x\n");
  writeFileSync(join(src, "package.json"), JSON.stringify({ name: "a" }));
  writeFileSync(join(src, "README.md"), "doc\n");
  writeFileSync(join(src, "tests", "test-a.js"), "t\n");
  writeFileSync(join(src, "node_modules", "x", "i.js"), "m\n");
  writeFileSync(join(src, "dist", "index.js"), "export default 1;\n");
  writeFileSync(join(src, "dist", "gui-experimental.cjs"), "g\n");
  return { src, dst };
}

test("the plugin files are the built package, never sources, tests/ or node_modules/", () => {
  const { src } = tree();
  assert.deepEqual(pluginFiles(src), ["README.md", "dist/gui-experimental.cjs", "dist/index.js", "package.json"]);
});

test("an unbuilt checkout is refused with the build command", () => {
  const { src } = tree();
  rmSync(join(src, "dist"), { recursive: true });
  assert.throws(() => pluginFiles(src), /npm run build/);
});

test("a first sync copies the whole package and no source", () => {
  const { src, dst } = tree();
  const result = sync({ source: src, target: dst });
  assert.equal(result.changed.length, 4);
  assert.equal(readFileSync(join(dst, "dist", "gui-experimental.cjs"), "utf8"), "g\n");
  assert.equal(existsSync(join(dst, "index.js")), false);
  assert.equal(existsSync(join(dst, "gui.tsx")), false);
  assert.equal(existsSync(join(dst, "tests")), false);
});

test("a second sync writes only the changed file and keeps target-only files", () => {
  const { src, dst } = tree();
  sync({ source: src, target: dst });
  writeFileSync(join(dst, "local-only.txt"), "keep\n");
  writeFileSync(join(src, "dist", "index.js"), "export default 2;\n");
  const result = sync({ source: src, target: dst });
  assert.deepEqual(result.changed, ["dist/index.js"]);
  assert.equal(readFileSync(join(dst, "local-only.txt"), "utf8"), "keep\n");
});

test("--check lists and writes nothing", () => {
  const { src, dst } = tree();
  const result = sync({ source: src, target: dst, check: true });
  assert.equal(result.changed.length, 4);
  assert.equal(existsSync(join(dst, "dist", "index.js")), false);
});

test("the checkout itself is refused as a target", () => {
  const { src } = tree();
  assert.throws(() => sync({ source: src, target: src }), /checkout itself/);
});

if (failed) { console.log(`${failed} FAIL`); process.exit(1); }
