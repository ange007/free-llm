// Cheap, offline facts about the workspace for the Task Assessment door (context.project). Counts and enums only: no file
// names, paths or contents leave this module. Everything is bounded (entries, time) and every failure just omits a fact.
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { extname, join } from "node:path";

const WALK_MAX_ENTRIES = 20000;
const SIZE_STAT_MAX_FILES = 5000;
const GIT_TIMEOUT_MS = 1500;
const TOTAL_BUDGET_MS = 2500;
const CACHE_MS = 60_000;
const SKIP_DIRS = new Set([".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".next", ".cache", "vendor", ".idea", ".vscode"]);

const LANGUAGES = Object.freeze({
  ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
  ".py": "python", ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".cs": "csharp", ".rb": "ruby", ".php": "php",
  ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".swift": "swift", ".scala": "scala", ".sh": "shell", ".ps1": "powershell",
  ".html": "html", ".css": "css", ".scss": "css", ".vue": "vue", ".svelte": "svelte", ".sql": "sql", ".lua": "lua", ".dart": "dart",
});

const cache = new Map(); // root -> { at, facts }

function git(root, args, timeout = GIT_TIMEOUT_MS) {
  return execFileSync("git", args, { cwd: root, encoding: "utf8", timeout, maxBuffer: 32 * 1024 * 1024, stdio: ["ignore", "pipe", "ignore"], windowsHide: true });
}

// Tracked files via git, else a bounded directory walk. Returns { files: string[] (relative), complete: boolean } or null.
function listFiles(root, deadline) {
  try {
    const out = git(root, ["ls-files", "-z"]);
    const files = out.split("\0").filter(Boolean);
    return { files, complete: true };
  } catch { /* not a git repository, or git is missing */ }
  const files = [];
  const stack = [""];
  let complete = true;
  while (stack.length) {
    if (Date.now() > deadline || files.length >= WALK_MAX_ENTRIES) { complete = false; break; }
    const rel = stack.pop();
    let entries;
    try { entries = readdirSync(join(root, rel), { withFileTypes: true }); } catch { continue; }
    for (const entry of entries) {
      if (entry.isDirectory()) { if (!SKIP_DIRS.has(entry.name) && !entry.isSymbolicLink()) stack.push(rel ? `${rel}/${entry.name}` : entry.name); }
      else if (entry.isFile()) files.push(rel ? `${rel}/${entry.name}` : entry.name);
      if (files.length >= WALK_MAX_ENTRIES) { complete = false; break; }
    }
  }
  return files.length ? { files, complete } : null;
}

function testHarness(root) {
  const found = [];
  try {
    const pkg = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
    const test = pkg?.scripts?.test;
    if (typeof test === "string" && test.trim() && !/no test specified/i.test(test)) found.push("npm");
  } catch { /* none */ }
  const has = (name) => existsSync(join(root, name));
  const text = (name) => { try { return readFileSync(join(root, name), "utf8").slice(0, 200_000); } catch { return ""; } };
  if (has("pytest.ini") || has("tox.ini") || /\[tool\.pytest|pytest/.test(text("pyproject.toml")) || /\[tool:pytest\]/.test(text("setup.cfg"))) found.push("pytest");
  if (/^test[A-Za-z0-9_-]*\s*:/m.test(text("Makefile"))) found.push("make");
  if (has("go.mod")) found.push("go");
  if (has("Cargo.toml")) found.push("cargo");
  if (has("phpunit.xml") || has("phpunit.xml.dist")) found.push("phpunit");
  if (has("pom.xml") || has("build.gradle") || has("build.gradle.kts")) found.push("jvm");
  return [...new Set(found)].slice(0, 6);
}

function hasCi(root) {
  const has = (name) => existsSync(join(root, name));
  try {
    if (has(".github/workflows") && readdirSync(join(root, ".github", "workflows")).length > 0) return true;
  } catch { /* none */ }
  return has(".gitlab-ci.yml") || has(".circleci") || has("Jenkinsfile") || has("azure-pipelines.yml") || has(".travis.yml") || has("bitbucket-pipelines.yml");
}

/**
 * @param {string} root workspace directory
 * @param {{ filesAffected?: number, now?: () => number, useCache?: boolean }} [opts]
 * @returns {object|null} { files_total, files_affected?, languages, test_harness, commits_recent?, repo_size_kb?, has_ci } or null
 */
export function collectProjectFacts(root, opts = {}) {
  if (typeof root !== "string" || !root || !existsSync(root)) return null;
  const now = opts.now ?? (() => Date.now());
  const hit = opts.useCache === false ? null : cache.get(root);
  if (hit && now() - hit.at < CACHE_MS) return withAffected(hit.facts, opts.filesAffected);
  const deadline = Date.now() + TOTAL_BUDGET_MS;
  const facts = {};
  try {
    const listing = listFiles(root, deadline);
    if (listing) {
      if (listing.complete) facts.files_total = listing.files.length;
      const counts = new Map();
      for (const file of listing.files) {
        const language = LANGUAGES[extname(file).toLowerCase()];
        if (language) counts.set(language, (counts.get(language) ?? 0) + 1);
      }
      facts.languages = [...counts.entries()].sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1)).slice(0, 8).map(([name]) => name);
      if (listing.complete && listing.files.length <= SIZE_STAT_MAX_FILES) {
        let bytes = 0;
        let all = true;
        for (const file of listing.files) {
          if (Date.now() > deadline) { all = false; break; }
          try { bytes += statSync(join(root, file)).size; } catch { /* a file removed since listing */ }
        }
        if (all) facts.repo_size_kb = Math.round(bytes / 1024);
      }
    }
  } catch { /* omit */ }
  try { facts.test_harness = testHarness(root); } catch { /* omit */ }
  try { facts.has_ci = hasCi(root); } catch { /* omit */ }
  if (Date.now() < deadline) {
    try {
      const count = Number.parseInt(git(root, ["rev-list", "--count", "--since=30.days", "HEAD"]).trim(), 10);
      if (Number.isInteger(count) && count >= 0) facts.commits_recent = count;
    } catch { /* no git, or no commits */ }
  }
  if (opts.useCache !== false) cache.set(root, { at: now(), facts });
  return withAffected(facts, opts.filesAffected);
}

function withAffected(facts, filesAffected) {
  const out = { ...facts };
  if (Number.isInteger(filesAffected) && filesAffected > 0) out.files_affected = filesAffected;
  return Object.keys(out).length ? out : null;
}

export function clearProjectFactsCache() { cache.clear(); }

const HINTS_MAX = 12;
const SCRIPT_NAME = /^[A-Za-z0-9][A-Za-z0-9:_-]*$/;

/**
 * Deterministic candidate commands for running the project's tests. Hints only: the planner (or the implementer when
 * there is no planner) decides. Local use only (handoffs); nothing here goes to the assessment door.
 * @param {string} root workspace directory
 * @returns {{ command: string, source: string }[]} at most 12 entries
 */
export function discoverTestHints(root) {
  const out = [];
  const add = (command, source) => { if (out.length < HINTS_MAX && !out.some((h) => h.command === command)) out.push({ command, source }); };
  if (typeof root !== "string" || !root || !existsSync(root)) return out;
  const has = (name) => existsSync(join(root, name));
  const text = (name) => { try { return readFileSync(join(root, name), "utf8").slice(0, 200_000); } catch { return ""; } };
  try {
    const pkg = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
    const scripts = pkg?.scripts && typeof pkg.scripts === "object" ? pkg.scripts : {};
    const manager = has("pnpm-lock.yaml") ? "pnpm" : has("yarn.lock") ? "yarn" : has("bun.lockb") || has("bun.lock") ? "bun" : "npm";
    const run = (name) => (name === "test" ? `${manager} test` : `${manager} run ${name}`);
    const usable = (name) => typeof scripts[name] === "string" && scripts[name].trim() && !/no test specified/i.test(scripts[name]);
    if (usable("test")) add(run("test"), "package.json scripts.test");
    for (const name of Object.keys(scripts).filter((n) => /^test:/.test(n) && SCRIPT_NAME.test(n) && usable(n)).sort()) add(run(name), `package.json scripts.${name}`);
    if (usable("lint")) add(run("lint"), "package.json scripts.lint");
  } catch { /* no package.json */ }
  const pyproject = text("pyproject.toml");
  if (has("pytest.ini") || /\[tool\.pytest|pytest/.test(pyproject) || /\[tool:pytest\]/.test(text("setup.cfg"))) add("pytest", "pytest configuration");
  if (has("tox.ini")) add("tox", "tox.ini");
  const make = text("Makefile");
  for (const match of make.matchAll(/^((?:test|check)(?:[-_][A-Za-z0-9_-]+)?)\s*:/gm)) add(`make ${match[1]}`, "Makefile target");
  if (has("go.mod")) add("go test ./...", "go.mod");
  if (has("Cargo.toml")) add("cargo test", "Cargo.toml");
  return out;
}

// Facts for the role selector (context.has_tokens / has_preview). Only what a file in the workspace proves is sent, and
// only as true: a project with no signal sends nothing (the door treats an absent fact as unknown), so nothing is guessed.
const TOKEN_FILES = [
  "tokens.json", "design-tokens.json", "src/tokens.json", "src/design-tokens.json", "design/tokens.json",
  "style-dictionary.config.js", "style-dictionary.config.cjs", "style-dictionary.config.mjs", "style-dictionary.config.json",
  "tailwind.config.js", "tailwind.config.cjs", "tailwind.config.mjs", "tailwind.config.ts",
];
const PREVIEW_SCRIPTS = ["preview", "storybook", "dev", "start", "serve"];

export function collectRoleFacts(root) {
  const out = {};
  if (typeof root !== "string" || !root || !existsSync(root)) return out;
  const has = (name) => existsSync(join(root, name));
  try { if (TOKEN_FILES.some(has)) out.has_tokens = true; } catch { /* omit */ }
  try {
    let preview = has(".storybook");
    if (!preview) {
      const scripts = JSON.parse(readFileSync(join(root, "package.json"), "utf8"))?.scripts;
      preview = Boolean(scripts) && typeof scripts === "object" && PREVIEW_SCRIPTS.some((name) => typeof scripts[name] === "string" && scripts[name].trim());
    }
    if (preview) out.has_preview = true;
  } catch { /* no package.json: no signal */ }
  return out;
}
