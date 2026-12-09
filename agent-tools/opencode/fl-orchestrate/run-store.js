// Durable, bounded run records and cross-process coordination for fl-orchestrate.
import { createHash, randomBytes } from "node:crypto";
import { appendFileSync, chmodSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync, readdirSync, existsSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { homedir } from "node:os";
import { winSystemTool } from "./win-tools.js";
import { dirname, join, resolve } from "node:path";

const VERSION = 2;
const READABLE_VERSIONS = new Set([1, 2]);
const LOCK_VERSION = 1; // lock files keep their own, unchanged compatibility rule
const MAX_RECORD = 2 * 1024 * 1024;
const MAX_LIST = 500;
const JOURNAL_MAX_BYTES = 20 * 1024 * 1024;
const COUNTER_LOCK_STALE_MS = 10_000;
export const TERMINAL = new Set(["done", "failed", "blocked", "cancelled"]);
// States in which the run clock is paused and no mutation lock is held: the run waits for the user.
export const WAITING = new Set(["awaiting_escalation", "awaiting_answer"]);
const RUN_FIELDS = new Set([
  "runId", "state", "workspace", "parentSessionID", "rootMessageID", "task", "mode", "strategy",
  "stages", "order", "assessment", "premium", "paidDispatches", "childSessions", "recuts", "diagnostics", "startedAt", "updatedAt",
  "qualityRevisions", "costUsd", "costUnknown", "paidCostUnknown", "pausedMs", "pausedSince", "analysis", "activeChildIds", "interrupted", "checkpointFingerprint", "executionConfig", "uncertainDispatch", "workspaceBusy", "workspaceBusySince", "lockWaitTreeChanged", "autoResume", "endFingerprint", "imageCount", "briefFile", "baseCommit", "baseClean",
  "questions", "answers", "questionRounds", "questionSeq", "answeredCalls",
  "problemNotes", "coordinatorWarning", "taskInfo", "taskFromContext", "rawTask", "classification", "classificationQuestions", "classificationPartial", "classificationNotes", "classificationReasks", "roundSeq", "roundOpenedAt", "awaitingClassification", "plainMessage", "direct", "writeNote", "assessmentRounds",
]);

const SECRET_KEYS = new Set(["token", "accesstoken", "access_token", "refreshtoken", "refresh_token", "idtoken", "id_token", "bearer",
  "apikey", "api_key", "api-key", "authorization", "password", "secret", "clientsecret", "client_secret", "cookie"]);

// Pure in-memory upgrade of an older run record; the file is only rewritten by the next normal save.
export function migrateRun(run, fromVersion) {
  if (!run || typeof run !== "object" || fromVersion >= VERSION) return run;
  const out = { ...run };
  if (!Number.isFinite(out.pausedMs)) out.pausedMs = 0;
  if (Array.isArray(out.stages)) {
    out.stages = out.stages.map((stage) => {
      if (!stage || typeof stage !== "object") return stage;
      const next = { ...stage };
      if (next.band === undefined) {
        if (next.priceClass === "free") next.band = "free";
        else if (next.priceClass === "premium") next.band = "priced";
      }
      if (!next.qualityFailures || typeof next.qualityFailures !== "object") next.qualityFailures = {};
      return next;
    });
  }
  return out;
}

function safeValue(value, depth = 0) {
  if (depth > 32) throw new Error("run record nesting limit exceeded");
  if (value === null || typeof value === "string" || typeof value === "boolean") return value;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new Error("non-finite number in run record");
    return value;
  }
  if (Array.isArray(value)) return value.map((v) => safeValue(v, depth + 1));
  if (typeof value !== "object" || Object.getPrototypeOf(value) !== Object.prototype) return undefined;
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    if (/^(?:_.*|abort|activeChildren|nativeToolParts|stop|controller)$/i.test(key) || SECRET_KEYS.has(key.toLowerCase())) continue;
    const safe = safeValue(item, depth + 1);
    if (safe !== undefined) out[key] = safe;
  }
  return out;
}

function ensurePrivateDir(path) {
  mkdirSync(path, { recursive: true, mode: 0o700 });
  try { chmodPrivate(path); } catch { /* Windows has no POSIX mode bits. */ }
}
function chmodPrivate(path) {
  chmodSync(path, 0o700);
}

function keyName(value) { return createHash("sha256").update(String(value)).digest("hex"); }
function processAlive(pid) {
  if (!Number.isSafeInteger(pid) || pid < 1) return false;
  try { process.kill(pid, 0); return true; }
  catch (error) { return error?.code === "EPERM"; }
}

// Where the per-workspace state folders live (LOCALAPPDATA/fl-orchestrate/state, or ~/.local/state/fl-orchestrate).
export function defaultStateBase() {
  return process.platform === "win32"
    ? join(process.env.LOCALAPPDATA || join(homedir(), "AppData", "Local"), "fl-orchestrate", "state")
    : join(homedir(), ".local", "state", "fl-orchestrate");
}
// The state folder of one workspace without opening a RunStore (the problems journal lives there).
export function stateRootFor(workspace, root) { return resolve(root ?? defaultStateBase(), keyName(workspace)); }

export class RunStore {
  constructor({ root, workspace, directory } = {}) {
    const base = root ?? defaultStateBase();
    if (typeof workspace !== "string" || !workspace) throw new TypeError("workspace is required");
    this.skipped = [];
    this.workspace = workspace;
    this.directory = directory ? resolve(directory) : null;
    this.base = resolve(base);
    this.root = resolve(base, keyName(workspace));
    this.records = join(this.root, "runs");
    this.locks = join(this.root, "locks");
    this.recovery = join(this.root, "recovery");
    this.artifacts = join(this.root, "artifacts");
    ensurePrivateDir(this.root);
    if (process.platform === "win32") this._secureWindowsRoot();
    ensurePrivateDir(this.records);
    ensurePrivateDir(this.locks);
    ensurePrivateDir(this.recovery);
    ensurePrivateDir(this.artifacts);
  }

  _recordPath(runKey) { return join(this.records, `${keyName(runKey)}.json`); }

  // Stage journal [P8-2]: append-only JSONL in the shared base dir (outside every project tree), one file per UTC
  // month (`journal-YYYY-MM.jsonl`). One line per finished stage attempt, written with a single O_APPEND write so a
  // line is never interleaved. Total size is capped: the oldest month is dropped first; if the current month alone
  // is at the cap the line is dropped. The caller passes numbers and lane names only (no task text, paths, outputs).
  // Never throws: a failure returns false and is logged once through `onError`.
  appendJournal(entry, nowMs = Date.now(), onError = null) {
    try {
      const month = new Date(nowMs).toISOString().slice(0, 7);
      const line = Buffer.from(`${JSON.stringify({ ts: new Date(nowMs).toISOString(), workspace: keyName(this.workspace).slice(0, 16), ...entry })}\n`);
      ensurePrivateDir(this.base);
      const files = () => readdirSync(this.base).filter((n) => /^journal-\d{4}-\d{2}\.jsonl$/.test(n)).sort();
      const current = `journal-${month}.jsonl`;
      const size = (n) => { try { return statSync(join(this.base, n)).size; } catch { return 0; } };
      const cap = this.journalMaxBytes ?? JOURNAL_MAX_BYTES;
      let list = files();
      let total = list.reduce((sum, n) => sum + size(n), 0);
      while (total + line.length > cap && list.length && list[0] !== current) {
        total -= size(list[0]);
        rmSync(join(this.base, list[0]), { force: true });
        list = list.slice(1);
      }
      if (total + line.length > cap) return false;
      appendFileSync(join(this.base, current), line, { flag: "a", mode: 0o600 });
      return true;
    } catch (error) {
      try { onError?.(error); } catch { /* logging must not fail the run */ }
      return false;
    }
  }

  // Counter of paid child sessions per UTC day across ALL workspaces and runs of this state directory [P1-7].
  // It lives in the shared base directory (not in a per-workspace root), outside every run record, in
  // `<base>/paid-dispatches.json`; one limit holds however many projects are open. The read-modify-write
  // is serialized by an exclusive lock directory with an owner nonce; a stale lock is reclaimed by an atomic
  // rename to a quarantine name and an owner check (same scheme as the run lock's reclaim). Fails closed:
  // any filesystem problem or a lock that cannot be taken refuses the paid dispatch.
  // `exclusive` (a USD cap is on, P6-3): refuse while another paid session of this day is reserved but not yet
  // settled, so parallel stages/workspaces cannot each start a paid child under the same cap. The reservation is
  // counted in `pending` and released by addDailyCost(..., settles = true).
  reservePaidDispatch(limit, nowMs = Date.now(), exclusive = false) {
    const day = new Date(nowMs).toISOString().slice(0, 10);
    if (!Number.isInteger(limit) || limit <= 0) return { ok: false, day, count: 0, limit };
    const out = this._withCounter(day, (data, file) => {
      let count = data.count;
      if (data.unreadable) count = limit; // unreadable counter: refuse rather than reset
      if (count >= limit) return { ok: false, day, count, limit };
      if (exclusive && (data.pending > 0 || data.unreadable)) return { ok: false, day, count, limit, error: "a paid session is still unsettled (its cost is not known yet); cost cap is on" };
      writeAtomic(file, Buffer.from(JSON.stringify({ day, count: count + 1, costUsd: data.costUsd, costUnknown: data.costUnknown, pending: data.pending + 1 })));
      return { ok: true, day, count: count + 1, limit };
    });
    return out.error ? { ok: false, day, count: 0, limit, error: out.error } : out;
  }

  // Cost of child sessions [P6-3], in the same shared daily file (same lock) next to the session count. `usd` is the
  // known cost to add (a finite number >= 0) or null when the cost of a PAID session is unknown (counted separately:
  // unknown stays unknown, never 0). Returns { ok, day, costUsd, costUnknown } ; fails closed with ok:false.
  // `settles`: this call settles ONE reserved paid session (releases its pending reservation, see reservePaidDispatch).
  addDailyCost(usd, unknownPaid, nowMs = Date.now(), settles = false) {
    const day = new Date(nowMs).toISOString().slice(0, 10);
    const out = this._withCounter(day, (data, file) => {
      if (data.unreadable) return { ok: false, day, costUsd: 0, costUnknown: 0, error: "daily counter unreadable" };
      const costUsd = data.costUsd + (Number.isFinite(usd) && usd > 0 ? usd : 0);
      const costUnknown = data.costUnknown + (unknownPaid ? 1 : 0);
      writeAtomic(file, Buffer.from(JSON.stringify({ day, count: data.count, costUsd, costUnknown, pending: settles ? Math.max(0, data.pending - 1) : data.pending })));
      return { ok: true, day, costUsd, costUnknown };
    });
    return out.ok ? out : { ok: false, day, costUsd: 0, costUnknown: 0, error: out.error ?? "cost counter failed" };
  }

  // Read-only view of today's known cost and the number of paid sessions with unknown cost. Unreadable -> unknown.
  dailyCostToday(nowMs = Date.now()) {
    const day = new Date(nowMs).toISOString().slice(0, 10);
    try {
      const data = JSON.parse(readFileSync(join(this.base, "paid-dispatches.json"), "utf8"));
      if (data?.day !== day) return { costUsd: 0, costUnknown: 0 };
      return { costUsd: Number.isFinite(data.costUsd) && data.costUsd >= 0 ? data.costUsd : 0, costUnknown: Number.isInteger(data.costUnknown) && data.costUnknown > 0 ? data.costUnknown : 0, pending: Number.isInteger(data.pending) && data.pending > 0 ? data.pending : 0 };
    } catch (error) { return error?.code === "ENOENT" ? { costUsd: 0, costUnknown: 0 } : { costUsd: 0, costUnknown: Number.MAX_SAFE_INTEGER }; }
  }

  // Runs `fn(data, file)` under the counter lock. data = { count, costUsd, costUnknown, unreadable } of today's counter.
  _withCounter(day, fn) {
    const lock = join(this.base, "paid-dispatches.lock");
    const file = join(this.base, "paid-dispatches.json");
    let token = null;
    try {
      for (let attempt = 0; attempt < 200 && !token; attempt++) {
        token = this._takeCounterLock(lock);
        if (!token) {
          this._reapStaleCounterLock(lock);
          Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10);
        }
      }
      if (!token) return { ok: false, day, count: 0, error: "paid dispatch counter is locked" };
      const data = { count: 0, costUsd: 0, costUnknown: 0, pending: 0, unreadable: false };
      try {
        const parsed = JSON.parse(readFileSync(file, "utf8"));
        if (parsed?.day === day) {
          if (Number.isInteger(parsed.count) && parsed.count >= 0) data.count = parsed.count;
          if (Number.isFinite(parsed.costUsd) && parsed.costUsd >= 0) data.costUsd = parsed.costUsd;
          if (Number.isInteger(parsed.costUnknown) && parsed.costUnknown >= 0) data.costUnknown = parsed.costUnknown;
          if (Number.isInteger(parsed.pending) && parsed.pending >= 0) data.pending = parsed.pending;
        }
      } catch (error) { if (error?.code !== "ENOENT") data.unreadable = true; }
      return fn(data, file);
    } catch (error) {
      return { ok: false, day, count: 0, error: String(error?.message ?? error).slice(0, 200) };
    } finally {
      // Only the holder's own lock is removed: a lock reclaimed from a stalled holder is someone else's now.
      if (token && readLock(lock)?.nonce === token.nonce) { try { rmSync(lock, { recursive: true }); } catch { /* best effort */ } }
    }
  }

  _takeCounterLock(lock) {
    ensurePrivateDir(this.base);
    try { mkdirSync(lock, { mode: 0o700 }); }
    catch (error) {
      if (error?.code !== "EEXIST") throw error;
      return null;
    }
    const token = { nonce: randomBytes(24).toString("hex") };
    try {
      writeFileSync(join(lock, "owner.json"), JSON.stringify({ version: LOCK_VERSION, pid: process.pid, owner: "paid-counter", nonce: token.nonce, createdAt: Date.now() }), { flag: "wx", mode: 0o600 });
    } catch (error) { try { rmSync(lock, { recursive: true }); } catch {} throw error; }
    return token;
  }

  // A counter lock older than the stale age (its holder holds it for milliseconds) is reclaimed through _reapLock,
  // never by deleting the path: a lock another process just created cannot be removed by this check.
  _reapStaleCounterLock(lock) {
    let age;
    try { age = Date.now() - statSync(lock).mtimeMs; } catch { return false; }
    const meta = readLock(lock);
    const created = meta ? Date.now() - meta.createdAt : age;
    if (!(created > COUNTER_LOCK_STALE_MS)) return false;
    return this._reapLock(lock, this.base, "paid-dispatches", meta ? meta.nonce : null);
  }

  // Quarantine-and-verify reclaim shared by reclaim() and the counter lock: the lock directory is renamed
  // atomically to a private name, its owner nonce is checked on the moved copy, and a lock whose ownership
  // changed between the caller's inspection and the rename is put back untouched. expectedNonce null = a lock
  // that never got an owner file (its holder died between mkdir and the write); it must also still be old.
  _reapLock(path, quarantineDir, label, expectedNonce) {
    const quarantine = join(quarantineDir, `.reaped-${label}-${randomBytes(10).toString("hex")}`);
    try { renameSync(path, quarantine); } catch { return false; }
    const moved = readLock(quarantine);
    let same;
    if (expectedNonce === null) {
      let old = false;
      try { old = Date.now() - statSync(quarantine).mtimeMs > COUNTER_LOCK_STALE_MS; } catch {}
      same = !moved && old;
    } else same = Boolean(moved) && moved.nonce === expectedNonce;
    if (!same) {
      // Never delete a lock whose ownership changed between inspection and quarantine.
      try { renameSync(quarantine, path); } catch {}
      return false;
    }
    try { rmSync(quarantine, { recursive: true }); return true; } catch { return false; }
  }

  // Read-only view of today's count (no reservation). Used to avoid asking for consent that cannot be honoured.
  paidDispatchesToday(nowMs = Date.now()) {
    const day = new Date(nowMs).toISOString().slice(0, 10);
    try {
      const data = JSON.parse(readFileSync(join(this.base, "paid-dispatches.json"), "utf8"));
      return data?.day === day && Number.isInteger(data.count) ? data.count : 0;
    } catch (error) { return error?.code === "ENOENT" ? 0 : Number.MAX_SAFE_INTEGER; }
  }

  requestCancel(runKey, runId) {
    writeAtomic(join(this.records, `${keyName(runKey)}.cancel`), Buffer.from(JSON.stringify({ runId })));
  }

  cancelRequested(runKey, runId) {
    try {
      const path = join(this.records, `${keyName(runKey)}.cancel`);
      return statSync(path).size < 4096 && JSON.parse(readFileSync(path, "utf8")).runId === runId;
    } catch { return false; }
  }

  // Unreadable, oversized, foreign or unknown-version records are skipped, never thrown:
  // one bad record must not block the workspace. Skips are reported in `this.skipped`
  // ([{ file, reason }], replaced on every load) for callers that want to surface them.
  load() {
    const runs = [];
    this.skipped = [];
    for (const name of listJsonFiles(this.records)) {
      const path = join(this.records, name);
      try {
        const size = statSync(path).size;
        if (size > MAX_RECORD) throw new Error("run record exceeds 2 MiB");
        const data = JSON.parse(readFileSync(path).toString("utf8"));
        if (!data || !READABLE_VERSIONS.has(data.version) || data.workspace !== this.workspace || !data.runKey || !data.run || typeof data.run !== "object") {
          throw new Error(`invalid run record envelope (version ${data?.version})`);
        }
        runs.push({ runKey: data.runKey, ...migrateRun(data.run, data.version) });
      } catch (error) {
        this.skipped.push({ file: name, reason: `cannot load run record ${name}: ${error.message}` });
      }
    }
    return runs;
  }

  save(runKey, run) {
    if (typeof runKey !== "string" || !runKey || !run || typeof run !== "object") throw new TypeError("runKey and run are required");
    const selected = {};
    for (const key of RUN_FIELDS) if (Object.hasOwn(run, key)) {
      const safe = safeValue(run[key]);
      if (safe !== undefined) selected[key] = safe;
    }
    const active = run.activeChildren;
    if (active instanceof Map) selected.activeChildIds = [...active.keys()].filter((v) => typeof v === "string");
    else if (Array.isArray(run.activeChildIds)) selected.activeChildIds = run.activeChildIds.filter((v) => typeof v === "string");
    selected.updatedAt ??= Date.now();
    const envelope = { version: VERSION, workspace: this.workspace, runKey, savedAt: Date.now(), run: selected };
    const bytes = Buffer.from(JSON.stringify(envelope));
    if (bytes.length > MAX_RECORD) throw new Error("run record exceeds 2 MiB");
    ensurePrivateDir(this.records);
    const dest = this._recordPath(runKey);
    const temp = join(this.records, `.${keyName(runKey)}.${process.pid}.${randomBytes(8).toString("hex")}.tmp`);
    try {
      writeFileSync(temp, bytes, { flag: "wx", mode: 0o600 });
      renameSync(temp, dest);
    } finally { try { rmSync(temp, { force: true }); } catch { /* best effort */ } }
    this._saveArtifacts(runKey, selected, envelope.savedAt);
    return selected;
  }

  list() {
    return this.load().map((run) => ({ runKey: run.runKey, runId: run.runId ?? null, state: run.state ?? "unknown", startedAt: run.startedAt ?? null, updatedAt: run.updatedAt ?? null, stageCount: Array.isArray(run.stages) ? run.stages.length : 0 }))
      .sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0)).slice(0, MAX_LIST);
  }

  acquire(kind, key, owner) {
    if (!new Set(["run", "mutation"]).has(kind) || typeof key !== "string" || !key || typeof owner !== "string" || !owner) throw new TypeError("invalid lock arguments");
    ensurePrivateDir(this.locks);
    const lockPath = join(this.locks, `${kind}-${keyName(key)}`);
    const token = Object.freeze({ path: lockPath, nonce: randomBytes(24).toString("hex"), owner, kind });
    try { mkdirSync(lockPath, { mode: 0o700 }); }
    catch (error) {
      if (error?.code !== "EEXIST") throw error;
      return null;
    }
    try {
      writeFileSync(join(lockPath, "owner.json"), JSON.stringify({ version: LOCK_VERSION, pid: process.pid, owner, nonce: token.nonce, createdAt: Date.now() }), { flag: "wx", mode: 0o600 });
    } catch (error) { try { rmSync(lockPath, { recursive: true }); } catch {} throw error; }
    return token;
  }

  // A lock folder without a readable owner file (its holder died between creating it and writing it): taken away once it is old.
  reapOrphan(kind, key) {
    if (!new Set(["run", "mutation"]).has(kind) || typeof key !== "string" || !key) throw new TypeError("invalid lock arguments");
    const basename = `${kind}-${keyName(key)}`;
    const path = join(this.locks, basename);
    if (!existsSync(path) || readLock(path)) return false;
    if (foreignLockFile(path)) return false; // an owner file of a lock format this version does not know: a live lock of another version
    return this._reapLock(path, this.locks, basename, null);
  }

  owner(kind, key) {
    if (!new Set(["run", "mutation"]).has(kind) || typeof key !== "string" || !key) throw new TypeError("invalid lock arguments");
    const path = join(this.locks, `${kind}-${keyName(key)}`);
    const meta = readLock(path);
    return meta ? { pid: meta.pid, owner: meta.owner, nonce: meta.nonce, alive: processAlive(meta.pid) } : null;
  }

  reclaim(kind, key, expectedNonce, { reconciled = false } = {}) {
    if (!new Set(["run", "mutation"]).has(kind) || typeof key !== "string" || !key || typeof expectedNonce !== "string") throw new TypeError("invalid lock arguments");
    const basename = `${kind}-${keyName(key)}`;
    const path = join(this.locks, basename);
    const recoveryPath = join(this.recovery, basename);
    try { mkdirSync(recoveryPath, { mode: 0o700 }); } catch (error) { if (error?.code === "EEXIST") return false; throw error; }
    try {
      const meta = readLock(path);
      if (!meta || meta.nonce !== expectedNonce || (processAlive(meta.pid) && !(kind === "mutation" && reconciled))) return false;
      if (kind === "run") this._markInterrupted(key);
      return this._reapLock(path, this.locks, basename, expectedNonce);
    } finally { try { rmSync(recoveryPath, { recursive: true }); } catch {} }
  }

  release(token) {
    if (!token || typeof token.path !== "string" || typeof token.nonce !== "string") return false;
    const expectedParent = resolve(this.locks);
    if (dirname(resolve(token.path)) !== expectedParent) return false;
    const meta = readLock(token.path);
    if (!meta || meta.pid !== process.pid || meta.nonce !== token.nonce || meta.owner !== token.owner) return false;
    try { rmSync(token.path, { recursive: true }); return true; } catch { return false; }
  }

  _markInterrupted(runKey) {
    const path = this._recordPath(runKey);
    try {
      if (statSync(path).size > MAX_RECORD) return;
      const data = JSON.parse(readFileSync(path, "utf8"));
      if (!READABLE_VERSIONS.has(data.version) || data.workspace !== this.workspace || data.runKey !== runKey || !data.run) return;
      data.run.interrupted = true;
      data.run.state = "interrupted";
      data.run.updatedAt = Date.now();
      const bytes = Buffer.from(JSON.stringify(data));
      if (bytes.length > MAX_RECORD) return;
      const temp = `${path}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
      try { writeFileSync(temp, bytes, { flag: "wx", mode: 0o600 }); renameSync(temp, path); }
      finally { try { rmSync(temp, { force: true }); } catch {} }
    } catch { /* malformed records remain fail-closed */ }
  }

  cleanup({ now = Date.now(), retentionMs = 30 * 24 * 60 * 60 * 1000 } = {}) {
    let removed = 0;
    for (const name of listJsonFiles(this.records)) {
      const path = join(this.records, name);
      try {
        if (statSync(path).size > MAX_RECORD) continue;
        const data = JSON.parse(readFileSync(path, "utf8"));
        const run = data.run;
        if (data.workspace === this.workspace && run && TERMINAL.has(run.state) && !(run.activeChildIds?.length) && Number.isFinite(run.updatedAt) && now - run.updatedAt > retentionMs) {
          const lockPath = join(this.locks, `run-${keyName(data.runKey)}`);
          const hasRunLock = existsSync(lockPath) || readdirSync(this.locks, { withFileTypes: true }).some((entry) => entry.isDirectory() && readLock(join(this.locks, entry.name))?.owner === run.runId);
          if (hasRunLock) continue;
          const artifactPath = this._artifactDir(run.runId);
          try { rmSync(artifactPath, { recursive: true, force: true }); } catch { continue; }
          rmSync(path); removed++;
        }
      } catch { /* corrupt records fail closed and are left for inspection */ }
    }
    return removed;
  }

  reportPath(runKey) {
    const data = this._readEnvelope(runKey);
    if (!data?.run?.runId) return null;
    return join(this._artifactDir(data.run.runId), "report.md");
  }

  _readEnvelope(runKey) {
    try {
      const path = this._recordPath(runKey);
      if (statSync(path).size > MAX_RECORD) return null;
      const data = JSON.parse(readFileSync(path, "utf8"));
      return READABLE_VERSIONS.has(data.version) && data.workspace === this.workspace && data.runKey === runKey ? data : null;
    } catch { return null; }
  }

  _artifactDir(runId) { return join(this.artifacts, keyName(runId)); }

  _saveArtifacts(runKey, run, savedAt) {
    if (!run.runId) return;
    const dir = this._artifactDir(run.runId);
    ensurePrivateDir(dir);
    const stagesDir = join(dir, "stages");
    ensurePrivateDir(stagesDir);
    for (const stage of run.stages ?? []) {
      if (!stage || typeof stage.id !== "string" || (!Object.hasOwn(stage, "result") && !Object.hasOwn(stage, "errors"))) continue;
      const stageDir = join(stagesDir, keyName(stage.id));
      ensurePrivateDir(stageDir);
      const body = Buffer.from(JSON.stringify({ version: VERSION, runKey, stageId: stage.id, savedAt, result: stage.result ?? null, errors: stage.errors ?? [] }));
      if (body.length > MAX_RECORD) throw new Error(`stage result exceeds 2 MiB: ${stage.id}`);
      writeAtomic(join(stageDir, "result.json"), body);
    }
    // Strings may contain secrets even after key-based redaction; callers must not persist secret-bearing text.
    const lines = [`# Run ${escapeMarkdown(run.runId)}`, "", `- State: ${escapeMarkdown(run.state ?? "unknown")}`, `- Started: ${escapeMarkdown(run.startedAt ?? "unknown")}`, `- Updated: ${escapeMarkdown(run.updatedAt ?? savedAt)}`, "", "## Stages", ""];
    for (const stage of run.stages ?? []) lines.push(`- **${escapeMarkdown(stage.id ?? "stage")}** — ${escapeMarkdown(stage.status ?? "unknown")}${stage.summary ? `: ${escapeMarkdown(stage.summary)}` : ""}`);
    writeAtomic(join(dir, "report.md"), Buffer.from(lines.join("\n") + "\n"));
  }

  _secureWindowsRoot({ exec = execFileSync, resolveTool = winSystemTool } = {}) {
    try {
      const csv = exec(resolveTool("whoami.exe"), ["/user", "/fo", "csv", "/nh"], { encoding: "utf8", windowsHide: true });
      const sid = csv.match(/S-\d-\d+(?:-\d+)+/)?.[0];
      if (!sid) throw new Error("could not determine current user SID");
      exec(resolveTool("icacls.exe"), [this.root, "/inheritance:r", "/grant:r", `*${sid}:(OI)(CI)F`], { stdio: "ignore", windowsHide: true });
    } catch (error) { throw new Error(`could not secure run store ACL: ${error.message}`); }
  }
}

function listJsonFiles(dir) {
  return readdirSync(dir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && /^[a-f0-9]{64}\.json$/.test(entry.name)).map((entry) => entry.name);
}
function writeAtomic(path, bytes) {
  const temp = `${path}.${process.pid}.${randomBytes(8).toString("hex")}.tmp`;
  try { writeFileSync(temp, bytes, { flag: "wx", mode: 0o600 }); renameSync(temp, path); }
  finally { try { rmSync(temp, { force: true }); } catch {} }
}
function escapeMarkdown(value) { return String(value).replace(/[\\`*_{}\[\]()#+.!|>]/g, "\\$&").replace(/[\r\n]+/g, " ").slice(0, 1000); }
function readLock(path) {
  try {
    const stat = statSync(join(path, "owner.json"));
    if (stat.size > 8192) return null;
    const meta = JSON.parse(readFileSync(join(path, "owner.json"), "utf8"));
    return meta?.version === LOCK_VERSION && Number.isSafeInteger(meta.pid) && typeof meta.nonce === "string" && typeof meta.owner === "string" ? meta : null;
  } catch { return null; }
}
// owner.json parses but is not of the lock format this version writes (a newer or unknown LOCK_VERSION): not an ownerless folder.
function foreignLockFile(path) {
  try {
    const stat = statSync(join(path, "owner.json"));
    if (stat.size > 8192) return true;
    const meta = JSON.parse(readFileSync(join(path, "owner.json"), "utf8"));
    return meta !== null && typeof meta === "object" && meta.version !== LOCK_VERSION;
  } catch { return false; }
}
