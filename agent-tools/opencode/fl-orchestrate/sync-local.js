#!/usr/bin/env node
// Copies the BUILT plugin package (dist/, package.json, README.md; build it first with `npm run build`) into a local
// directory OpenCode loads the plugin from. Nothing is compiled or installed on the target: the bundle inlines its
// dependencies and the OpenCode host provides @opencode/plugin.
// Why a copy and not a link: OpenCode on Windows cannot watch a directory under \\wsl.localhost
// (`failed to watch directory ... EISDIR` on every start), so a checkout inside WSL is loaded
// from a plain local copy instead. Only changed files are written; the sources, tests/ and node_modules/
// are never copied; nothing in the target is deleted.
//
//   node sync-local.js [target]        target: argument, else FL_ORCHESTRATE_COPY, else ~/.config/opencode/fl-orchestrate
//   node sync-local.js --check [target] lists what would change, writes nothing (exit 1 if something would)

import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { homedir } from "node:os";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
// Beside OpenCode's config, not under its plugins/ directory (OpenCode loads everything there by itself, a backup too).
const DEFAULT_TARGET = join(homedir(), ".config", "opencode", "fl-orchestrate");

/** The files of the built package, relative to `root`: package.json, README.md and `dist/`. Throws when not built. */
export function pluginFiles(root = HERE) {
  const dist = join(root, "dist");
  if (!existsSync(join(dist, "index.js"))) throw new Error(`dist/index.js is missing in ${root}: run \`npm run build\` first`);
  const out = ["package.json", "README.md"].filter((name) => existsSync(join(root, name)));
  for (const name of readdirSync(dist)) if (statSync(join(dist, name)).isFile()) out.push(`dist/${name}`);
  return out.sort();
}

const digest = (path) => createHash("sha256").update(readFileSync(path)).digest("hex");

/** `{ changed }`; writes the changed files unless `check`. */
export function sync({ source = HERE, target, check = false } = {}) {
  if (!target) throw new Error("no target directory");
  if (resolve(target) === resolve(source)) throw new Error("the target is the checkout itself");
  const changed = [];
  for (const rel of pluginFiles(source)) {
    const from = join(source, rel), to = join(target, rel);
    if (existsSync(to) && digest(to) === digest(from)) continue;
    changed.push(rel);
    if (!check) {
      mkdirSync(dirname(to), { recursive: true });
      writeFileSync(to, readFileSync(from));
    }
  }
  return { changed };
}

export function main(argv = process.argv.slice(2)) {
  const check = argv.includes("--check");
  const target = argv.find((arg) => arg !== "--check") || process.env.FL_ORCHESTRATE_COPY || DEFAULT_TARGET;
  const { changed } = sync({ target, check });
  process.stdout.write(`${check ? "would change" : "copied"} ${changed.length} file(s) ${check ? "in" : "to"} ${target}${changed.length ? ":\n  " + changed.join("\n  ") : ""}\n`);
  if (!check && changed.length) process.stdout.write("restart OpenCode to load the new plugin code\n");
  return check && changed.length ? 1 : 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try { process.exitCode = main(); } catch (error) { process.stderr.write(`${error.message}\n`); process.exitCode = 1; }
}
