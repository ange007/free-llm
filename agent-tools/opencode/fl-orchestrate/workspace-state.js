import { createHash } from "node:crypto";
import { execFile, execFileSync } from "node:child_process";
import { copyFileSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { promisify } from "node:util";

export function canonicalDirectory(directory) {
  const path = realpathSync(directory);
  return process.platform === "win32" ? path.toLowerCase() : path;
}

// A failed/bounded-out fingerprint is unknown, never an empty/clean tree.
// Non-Git tasks can run normally; automatic recovery requires a verifiable tree.
export function workspaceFingerprint(directory) {
  try {
    const git = (...args) => execFileSync("git", ["-C", directory, ...args], {
      encoding: "utf8", windowsHide: true, timeout: 10000, maxBuffer: 4 * 1024 * 1024,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const hash = createHash("sha256");
    try { hash.update(git("rev-parse", "--verify", "HEAD")); }
    catch { git("rev-parse", "--git-dir"); hash.update("unborn\0"); }
    hash.update(git("diff", "--cached", "--raw"));
    const files = [...new Set(git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0").filter(Boolean))].sort();
    if (files.length > 20000) return null;
    let total = 0;
    for (const file of files) {
      const path = resolve(directory, file);
      const rel = relative(directory, path);
      if (rel.startsWith("..") || isAbsolute(rel)) return null;
      hash.update(file + "\0");
      const stat = lstatSync(path, { throwIfNoEntry: false });
      if (!stat) { hash.update("deleted\0"); continue; }
      if (!stat.isFile() || stat.isSymbolicLink()) return null;
      const canonical = relative(realpathSync(directory), realpathSync(path));
      if (canonical.startsWith("..") || isAbsolute(canonical)) return null;
      total += stat.size;
      if (total > 32 * 1024 * 1024) return null;
      hash.update(String(stat.mode) + "\0");
      hash.update(readFileSync(path));
    }
    return hash.digest("hex");
  } catch { return null; }
}

// The base of a run: the commit HEAD points at when the run starts, and whether the tree had no uncommitted or untracked
// change then. null when the directory is not a git repository with a commit (nothing to compare against).
export function recordBase(directory) {
  try {
    const git = (...args) => execFileSync("git", ["-C", directory, ...args], {
      encoding: "utf8", windowsHide: true, timeout: 10000, maxBuffer: 4 * 1024 * 1024,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const commit = git("rev-parse", "--verify", "HEAD").trim();
    const clean = git("status", "--porcelain", "--untracked-files=normal").trim() === "";
    return { commit, clean };
  } catch { return null; }
}

// The run-record fields for the base: { baseCommit, baseClean }, both null outside a git repository.
export function baseFields(directory) {
  const base = recordBase(directory);
  return { baseCommit: base?.commit ?? null, baseClean: base ? base.clean : null };
}

export const BASE_TEST_TIMEOUT_MS = 120000;
const DEPENDENCY_DIRS = ["node_modules", "vendor", ".venv"];
const execFileAsync = promisify(execFile);

// Runs each command in a temporary git worktree at `commit`, after copying `files` (relative to `directory`, the project's
// current versions) into it. No stash: a worktree is a second checkout, the user's tree is only read. The worktree and its
// temp folder are removed on every path. Returns { ok: true, results: [{ command, exit, timedOut }] } or { ok: false, reason }.
export async function runOnBase({ directory, commit, files, commands, timeoutMs = BASE_TEST_TIMEOUT_MS }) {
  const git = (dir, args) => execFileAsync("git", ["-C", dir, ...args], { encoding: "utf8", windowsHide: true, timeout: 60000, maxBuffer: 4 * 1024 * 1024 });
  let temp = null;
  let added = false;
  try {
    temp = mkdtempSync(join(tmpdir(), "fl-base-"));
    const tree = join(temp, "wt");
    const prefix = (await git(directory, ["rev-parse", "--show-prefix"])).stdout.trim();
    await git(directory, ["worktree", "add", "--detach", tree, commit]);
    added = true;
    const cwd = join(tree, prefix);
    // Untracked dependency folders (installed, not committed) are linked in, so a test does not "fail on the base" only
    // because its dependencies are missing there. The links go away with the worktree; the real folders are not touched.
    const top = (await git(directory, ["rev-parse", "--show-toplevel"])).stdout.trim();
    for (const where of new Set([top, resolve(top, prefix)])) {
      for (const name of DEPENDENCY_DIRS) {
        const from = join(where, name);
        const to = join(tree, relative(top, where), name);
        try {
          if (!lstatSync(from, { throwIfNoEntry: false })?.isDirectory() || lstatSync(to, { throwIfNoEntry: false })) continue;
          if ((await git(directory, ["ls-files", "--", from])).stdout.trim()) continue;
          symlinkSync(from, to, "junction");
        } catch { /* a missing link only makes the check stricter about the base, never wrong about the change */ }
      }
    }
    for (const file of files) {
      const to = resolve(cwd, file);
      const inside = relative(cwd, to);
      if (inside.startsWith("..") || isAbsolute(inside)) throw new Error(`path outside the project: ${file}`);
      mkdirSync(dirname(to), { recursive: true });
      copyFileSync(resolve(directory, file), to);
    }
    const results = [];
    for (const command of commands) {
      try {
        await execFileAsync(command, { shell: true, cwd, timeout: timeoutMs, windowsHide: true, maxBuffer: 8 * 1024 * 1024 });
        results.push({ command, exit: 0, timedOut: false });
      } catch (error) {
        results.push({ command, exit: Number.isInteger(error?.code) ? error.code : null, timedOut: error?.killed === true });
      }
    }
    return { ok: true, results };
  } catch (error) {
    return { ok: false, reason: String(error?.message ?? error).split("\n")[0].slice(0, 200) };
  } finally {
    if (added) { try { await git(directory, ["worktree", "remove", "--force", join(temp, "wt")]); } catch { /* pruned below */ } }
    if (temp) rmSync(temp, { recursive: true, force: true });
    try { await git(directory, ["worktree", "prune"]); } catch { /* nothing to prune */ }
  }
}
