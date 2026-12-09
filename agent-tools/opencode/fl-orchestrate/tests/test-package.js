// The packaged plugin: `npm run build` output is self-contained and loads with no node_modules of its own.
// Builds in a temp copy (so a plain `npm test` needs no prior build and never touches the checkout's dist/), then
// checks the bundle, the GUI file, the `npm pack` file list and that the package exports resolve.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import vm from "node:vm";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const temps = [];
const temp = (label) => { const dir = mkdtempSync(join(tmpdir(), `fl-pkg-${label}-`)); temps.push(dir); return dir; };
let failed = 0;
function test(name, fn) {
  try { fn(); console.log(`ok - ${name}`); } catch (error) { failed++; console.log(`not ok - ${name}\n  ${error.message}`); }
}
const run = (command, args, options) => spawnSync(command, args, { encoding: "utf8", windowsHide: true, ...options });

try {
  // A copy of the plugin sources (no node_modules, dist, tests, eval); node_modules is linked so vite resolves.
  const build = temp("build");
  cpSync(ROOT, build, { recursive: true, filter: (src) => !/[\\/](node_modules|dist|tests|eval)$/.test(src) });
  symlinkSync(join(ROOT, "node_modules"), join(build, "node_modules"), "junction");
  const vite = join(ROOT, "node_modules", "vite", "bin", "vite.js");
  for (const args of [["build", "-c", "vite.server.config.js"], ["build"]]) {
    const result = run(process.execPath, [vite, ...args], { cwd: build });
    assert.equal(result.status, 0, `vite ${args.join(" ")} failed:\n${result.stdout}\n${result.stderr}`);
  }
  const dist = join(build, "dist");
  const manifest = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8"));

  test("the build writes exactly the server bundle and the GUI bundle", () => {
    assert.deepEqual(readdirSync(dist).sort(), ["gui-experimental.cjs", "index.js"]);
  });

  test("the server bundle imports only what the host or Node provides", () => {
    const code = readFileSync(join(dist, "index.js"), "utf8");
    // Static imports start a line; a `from "x"` inside a template literal in the source is not an import.
    const found = code.matchAll(/^import\b[^;\n]*?\bfrom\s*["']([^"']+)["']|^import\s*["']([^"']+)["']|\bimport\(\s*["']([^"']+)["']\s*\)/gm);
    const specifiers = [...found].map((match) => match[1] || match[2] || match[3]);
    assert.ok(specifiers.length > 0);
    for (const specifier of specifiers) {
      assert.match(specifier, /^(node:|@opencode\/plugin(\/|$)|effect(\/|$))/, `unexpected import ${specifier}`);
    }
    assert.ok(specifiers.includes("@opencode/plugin"), "the host's @opencode/plugin stays external");
  });

  test("dist/index.js loads in a clean directory with no node_modules and has the shape of index.js", () => {
    const clean = temp("clean"), hooks = temp("hooks");
    writeFileSync(join(clean, "package.json"), '{"type":"module"}\n');
    cpSync(join(dist, "index.js"), join(clean, "index.js"));
    // The OpenCode host resolves @opencode/plugin and effect to its own instances; stand in for it with the dev install.
    const base = pathToFileURL(join(ROOT, "package.json")).href;
    writeFileSync(join(hooks, "hook.mjs"), [
      "export async function resolve(specifier, context, next) {",
      "  const hosted = /^(@opencode\\/plugin|effect)(\\/|$)/.test(specifier);",
      `  return next(specifier, hosted ? { ...context, parentURL: ${JSON.stringify(base)} } : context);`,
      "}", ""].join("\n"));
    writeFileSync(join(hooks, "register.mjs"), [
      'import { register } from "node:module";',
      `register(${JSON.stringify(pathToFileURL(join(hooks, "hook.mjs")).href)});`, ""].join("\n"));
    writeFileSync(join(hooks, "probe.mjs"), [
      "const shape = (m) => ({ keys: Object.keys(m.default).sort(), types: Object.fromEntries(Object.entries(m.default).map(([k, v]) => [k, typeof v])), id: m.default.id });",
      "const built = shape(await import(process.argv[2])), source = shape(await import(process.argv[3]));",
      "console.log(JSON.stringify({ built, source }));", ""].join("\n"));
    const result = run(process.execPath, ["--import", pathToFileURL(join(hooks, "register.mjs")).href, join(hooks, "probe.mjs"),
      pathToFileURL(join(clean, "index.js")).href, pathToFileURL(join(ROOT, "index.js")).href], { cwd: clean });
    assert.equal(result.status, 0, `load failed:\n${result.stderr}`);
    const { built, source } = JSON.parse(result.stdout.trim().split("\n").pop());
    assert.equal(built.id, "fl-orchestrate");
    assert.deepEqual(built, source);
    assert.ok(built.keys.length > 1, "the default export carries the Plugin.define fields besides id");
    assert.equal(existsSync(join(clean, "node_modules")), false);
  });

  test("dist/gui-experimental.cjs is a CommonJS script", () => {
    const code = readFileSync(join(dist, "gui-experimental.cjs"), "utf8");
    assert.ok(!/^\s*(import|export)\s/m.test(code), "no ES module statements");
    assert.match(code, /\bexports\b/);
    new vm.Script(`(function (exports, require, module) {${code}\n})`); // compiles as a CommonJS function body
  });

  test("npm pack lists only dist/, package.json and the README", () => {
    const packed = run("npm", ["pack", "--dry-run", "--json", "--ignore-scripts"], { cwd: build, shell: process.platform === "win32" });
    assert.equal(packed.status, 0, packed.stderr);
    const files = JSON.parse(packed.stdout)[0].files.map((file) => file.path).sort();
    for (const file of files) assert.match(file, /^(dist\/[^/]+|package\.json|README\.md|LICENSE[^/]*)$/, `unexpected packed file ${file}`);
    for (const file of ["dist/index.js", "dist/gui-experimental.cjs", "package.json", "README.md"]) assert.ok(files.includes(file), `${file} missing from the package`);
  });

  test("the package exports resolve to the built files", () => {
    const consumer = temp("consumer"), installed = join(consumer, "node_modules", manifest.name);
    mkdirSync(installed, { recursive: true });
    cpSync(dist, join(installed, "dist"), { recursive: true });
    cpSync(join(ROOT, "package.json"), join(installed, "package.json"));
    const require = createRequire(join(consumer, "x.js"));
    assert.equal(require.resolve(manifest.name), join(installed, "dist", "index.js"));
    assert.equal(require.resolve(`${manifest.name}/gui-experimental`), join(installed, "dist", "gui-experimental.cjs"));
  });

  test("package.json is a prebuilt, not yet published package", () => {
    assert.equal(manifest.name, "fl-orchestrate");
    assert.equal(manifest.private, true, "stays private until the public release");
    assert.equal(manifest.main, "dist/index.js");
    assert.deepEqual(manifest.exports, { ".": "./dist/index.js", "./gui-experimental": "./dist/gui-experimental.cjs" });
    assert.deepEqual(manifest.files, ["dist", "README.md"]);
    assert.equal(manifest.scripts.prepack, "npm run build");
    assert.ok(manifest.scripts.pack && manifest.scripts.build);
    assert.equal(manifest.dependencies, undefined, "nothing to install next to the bundle");
    assert.ok(manifest.peerDependencies["@opencode/plugin"], "the host provides @opencode/plugin");
    assert.ok(existsSync(join(ROOT, "README.md")));
  });
} finally {
  for (const dir of temps) rmSync(dir, { recursive: true, force: true });
}

if (failed) { console.log(`${failed} FAIL`); process.exit(1); }
