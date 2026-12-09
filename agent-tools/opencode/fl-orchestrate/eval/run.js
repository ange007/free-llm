#!/usr/bin/env node
// fl-orchestrate eval / run.js
// Evaluation set runner. Two modes:
//
//   node eval/run.js --offline [--records <dir>] [--only a,b] [--json <file>]
//       Validates the expectations of every brief against recorded run records (default eval/recorded/<id>.json, each file
//       { brief, recordedAt, run } where `run` is the run object of the plugin's run record). No OpenCode, no network.
//
//   node eval/run.js --live [--only a,b] [--max-briefs N] [--seconds N] [--total-seconds N] [--opencode <path>]
//                    [--save-records <dir>] [--json <file>] [--keep] [--no-auto]
//       Runs each brief against a live OpenCode from a temp copy of its fixture: `opencode-cli run --standalone --print-logs`
//       with the fl-coordinator agent (write briefs get --write). Run it on the same OS as OpenCode: the plugin's run records
//       are read from its state directory (override with FL_EVAL_STATE_ROOT). Each run is killed after --seconds (the brief's
//       own cap, default 600); no new brief starts after --total-seconds (default 3600). The live mode costs free-lane tokens
//       and minutes per brief: use --only. OpenCode's config files are hashed before and after (they are never written).
//
// Prints a scorecard; exit code 1 when a brief misses an expectation.

import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, statSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { canonicalDirectory } from "../workspace-state.js";
import { BRIEFS } from "./briefs.js";
import { DEFAULT_MAX_SECONDS, checkRun, formatScorecard, recordsByTask, recordsSince, summarize } from "./lib.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const LOG_MAX = 200_000;

function parseArgs(argv) {
  const o = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith("--")) { o._.push(a); continue; }
    const key = a.slice(2);
    if (["offline", "live", "keep", "no-auto", "help"].includes(key)) o[key] = true;
    else o[key] = argv[++i];
  }
  return o;
}

const sha = (path) => createHash("sha256").update(readFileSync(path)).digest("hex");

// Every regular file of a directory tree with its hash, outside .git / node_modules / OpenCode's own dirs.
function hashTree(root) {
  const out = {};
  const walk = (dir) => {
    for (const name of readdirSync(dir)) {
      if ([".git", "node_modules", ".opencode"].includes(name)) continue;
      const full = join(dir, name);
      const st = statSync(full);
      if (st.isDirectory()) walk(full);
      else if (st.isFile()) out[relative(root, full).replace(/\\/g, "/")] = sha(full);
    }
  };
  walk(root);
  return out;
}

function changedBetween(before, after) {
  const names = new Set([...Object.keys(before), ...Object.keys(after)]);
  return [...names].filter((n) => before[n] !== after[n]).sort();
}

function findOpenCode(explicit) {
  const candidates = [explicit, process.env.FL_EVAL_OPENCODE];
  if (process.platform === "win32") candidates.push(join(process.env.LOCALAPPDATA || join(homedir(), "AppData", "Local"), "Programs", "@opencode-aidesktop", "resources", "opencode-cli.exe"));
  for (const c of candidates) if (c && existsSync(c)) return c;
  return "opencode-cli";
}

// The OpenCode config files a live run must leave exactly as they are.
function configFiles() {
  const dir = join(homedir(), ".config", "opencode");
  return ["opencode.jsonc", "opencode.json", "fl-orchestrate-settings.json", "fl-orchestrate-assessment.json"].map((n) => join(dir, n)).filter((p) => existsSync(p));
}

function git(cwd, ...args) {
  return spawnSync("git", ["-c", "user.name=fl-eval", "-c", "user.email=fl-eval@example.invalid", ...args], { cwd, encoding: "utf8", windowsHide: true });
}

function runOpenCode(bin, cwd, message, { seconds, auto, title }) {
  return new Promise((resolve) => {
    const args = ["run", "--standalone", "--print-logs", "--agent", "fl-coordinator", "--format", "json", "--archived", "--title", title, ...(auto ? ["--auto"] : []), message];
    const started = Date.now();
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const child = spawn(bin, args, { cwd, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    const keep = (text, add) => (text.length >= LOG_MAX ? text : (text + add).slice(0, LOG_MAX));
    child.stdout.on("data", (d) => { stdout = keep(stdout, d.toString()); });
    child.stderr.on("data", (d) => { stderr = keep(stderr, d.toString()); });
    const timer = setTimeout(() => {
      timedOut = true;
      if (process.platform === "win32") spawnSync("taskkill", ["/pid", String(child.pid), "/t", "/f"], { windowsHide: true });
      else child.kill("SIGKILL");
    }, seconds * 1000);
    child.on("error", (error) => { clearTimeout(timer); resolve({ code: null, stdout, stderr: `${stderr}\n${error.message}`, timedOut, seconds: (Date.now() - started) / 1000, spawnError: error.message }); });
    child.on("close", (code) => { clearTimeout(timer); resolve({ code, stdout, stderr, timedOut, seconds: (Date.now() - started) / 1000 }); });
  });
}

async function live(opts, briefs) {
  const bin = findOpenCode(opts.opencode);
  const before = Object.fromEntries(configFiles().map((p) => [p, sha(p)]));
  const totalSeconds = Number(opts["total-seconds"] ?? 3600);
  const t0 = Date.now();
  const results = [];
  for (const brief of briefs) {
    if ((Date.now() - t0) / 1000 > totalSeconds) { results.push({ brief, run: null, checks: [{ name: "record", ok: false, detail: "total time budget spent before this brief started" }] }); continue; }
    const fixture = join(HERE, "fixtures", brief.fixture);
    const dir = mkdtempSync(join(realpathSync.native(tmpdir()), `fl-eval-${brief.id}-`));
    cpSync(fixture, dir, { recursive: true });
    git(dir, "init", "-q");
    git(dir, "add", "-A");
    git(dir, "commit", "-q", "-m", "fixture");
    const baseline = hashTree(dir);
    const message = `${brief.write ? "--write " : ""}${brief.brief}`;
    const seconds = Number(opts.seconds ?? brief.expect?.maxSeconds ?? DEFAULT_MAX_SECONDS);
    process.stderr.write(`[eval] ${brief.id}: running (cap ${seconds} s) in ${dir}\n`);
    const startedAt = Date.now() - 2000;
    const out = await runOpenCode(bin, dir, message, { seconds, auto: !opts["no-auto"], title: `fl-eval ${brief.id}` });
    const records = recordsSince(canonicalDirectory(dir), startedAt);
    const run = (records.length ? records : recordsByTask(message.replace(/^--write /, "").slice(0, 40), startedAt))[0] ?? null;
    const observed = { changedFiles: changedBetween(baseline, hashTree(dir)), seconds: out.seconds, exitCode: out.code, timedOut: out.timedOut };
    const checks = checkRun(brief, run, observed);
    if (out.spawnError) checks.unshift({ name: "opencode", ok: false, detail: out.spawnError });
    if (out.timedOut) checks.unshift({ name: "caps.timeout", ok: false, detail: `killed after ${seconds} s` });
    results.push({ brief, run, observed, checks, logs: { stdout: out.stdout, stderr: out.stderr } });
    if (opts["save-records"] && run) {
      mkdirSync(opts["save-records"], { recursive: true });
      writeFileSync(join(opts["save-records"], `${brief.id}.json`), `${JSON.stringify({ brief: brief.id, recordedAt: new Date().toISOString(), run }, null, 2)}\n`);
    }
    if (!opts.keep) rmSync(dir, { recursive: true, force: true });
  }
  const after = Object.fromEntries(configFiles().map((p) => [p, sha(p)]));
  const changed = Object.keys({ ...before, ...after }).filter((p) => before[p] !== after[p]);
  process.stderr.write(changed.length ? `[eval] WARNING: OpenCode config changed during the run: ${changed.join(", ")}\n` : `[eval] OpenCode config files unchanged (${Object.keys(before).length} hashed)\n`);
  return { results, configChanged: changed };
}

function offline(opts, briefs) {
  const dir = opts.records ?? join(HERE, "recorded");
  const results = briefs.map((brief) => {
    const file = join(dir, `${brief.id}.json`);
    if (!existsSync(file)) return { brief, run: null, checks: [{ name: "record", ok: false, detail: `no recorded run (${file})` }] };
    let doc;
    try { doc = JSON.parse(readFileSync(file, "utf8")); } catch (e) { return { brief, run: null, checks: [{ name: "record", ok: false, detail: `unreadable: ${e.message}` }] }; }
    const run = doc?.run ?? doc;
    return { brief, run, observed: doc?.observed, checks: checkRun(brief, run, doc?.observed ?? null) };
  });
  return { results, configChanged: [] };
}

export async function main(argv) {
  const opts = parseArgs(argv);
  if (opts.help || (!opts.live && !opts.offline)) {
    process.stdout.write("usage: node eval/run.js --offline [--records dir] [--only a,b] [--json file]\n       node eval/run.js --live [--only a,b] [--max-briefs N] [--seconds N] [--total-seconds N] [--opencode path] [--save-records dir] [--json file] [--keep] [--no-auto]\n");
    return opts.help ? 0 : 2;
  }
  let briefs = BRIEFS;
  if (opts.only) {
    const ids = String(opts.only).split(",").map((s) => s.trim()).filter(Boolean);
    const unknown = ids.filter((id) => !BRIEFS.some((b) => b.id === id));
    if (unknown.length) { process.stderr.write(`unknown brief(s): ${unknown.join(", ")}\n`); return 2; }
    briefs = BRIEFS.filter((b) => ids.includes(b.id));
  }
  if (opts["max-briefs"]) briefs = briefs.slice(0, Math.max(0, Number(opts["max-briefs"]) || 0));
  const { results, configChanged } = opts.live ? await live(opts, briefs) : offline(opts, briefs);
  const summary = summarize(results);
  process.stdout.write(`${formatScorecard(summary)}\n`);
  if (opts.json) writeFileSync(opts.json, `${JSON.stringify({ mode: opts.live ? "live" : "offline", at: new Date().toISOString(), summary, configChanged, results: results.map((r) => ({ id: r.brief.id, checks: r.checks, observed: r.observed ?? null })) }, null, 2)}\n`);
  return summary.ok && configChanged.length === 0 ? 0 : 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.argv.slice(2)).then((code) => process.exit(code), (error) => { process.stderr.write(`${error?.stack ?? error}\n`); process.exit(2); });
}
