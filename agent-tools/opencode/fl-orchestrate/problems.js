// fl-orchestrate / problems.js
// The problems journal: the orchestrator and its stage agents record the problems they meet (something did not start,
// did not recover, hit a limit, was refused, had no access, got a gateway error) together with a proposal when one is
// known. Recording is deterministic (code, not model), best effort and never fails or slows a run.
//
//   - local: `<state root>/problems.jsonl` (private mode, one folder per workspace, next to the run records). Event lines are
//     appended; repeats fold by fingerprint (kind + code + normalized message: numbers, ids and paths stripped) into
//     count / firstSeen / lastSeen / up to 3 example run ids. The file is compacted to the newest MAX_FINGERPRINTS folded
//     entries (stage-reported ones capped separately, evicted by count then age) when the file passes COMPACT_BYTES and folding
//     would really shrink it; appends and compaction hold a lockfile.
//   - central: after recording, a folded entry may be POSTed (async, short timeout, one send per fingerprint per hour,
//     batched) to the gateway door POST /v1/orchestrate-problems, same origin and token as the task-assessment client.
//   - every text is scrubbed first: credential-shaped text is replaced, home paths become `~`, URLs lose host/query, secret-looking
//     pairs, e-mails and host names go. Stage-reported free text is never sent centrally (only kind/code/count/role/lane/model).
//
// The module imports only the secret-shape filter from contracts.js.

import { createHash, randomBytes } from "node:crypto";
import { appendFileSync, chmodSync, closeSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { homedir, hostname, platform as osPlatform } from "node:os";
import { dirname, join } from "node:path";
import { ENV_ISSUE_LIMITS, ERR, findSecretShapes } from "./contracts.js";
export { environmentIssueWarnings } from "./contracts.js";

export const PROBLEM_LIMITS = Object.freeze({
  maxFingerprints: 500,
  maxStageFingerprints: 100,
  maxMessage: 300,
  maxSuggestion: 300,
  maxExamples: 3,
  compactBytes: 1024 * 1024,
  maxRunNotes: 20,
  sendIntervalMs: 60 * 60 * 1000,
  sendTimeoutMs: 3000,
  sendDebounceMs: 2000,
  sendBatch: 20,
  sendBackoffMs: 60 * 1000,
  lockWaitMs: 2000,
  lockStaleMs: 10000,
});

export const PROBLEM_KINDS = Object.freeze(["refused", "gateway", "assessment", "capability", "admission", "lock", "child", "timeout",
  "limits", "access", "permission", "stage_result", "recover", "runner_error", "setup", "environment", "provider"]);
const SOURCES = new Set(["runner", "stage", "setup"]);
export const PROBLEMS_PATH = "/v1/orchestrate-problems";
const REDACTED = "[redacted: credential-shaped text]";

// ---------------------------------------------------------------------------
// Text scrubbing and fingerprints
// ---------------------------------------------------------------------------

function escapeRe(text) { return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }

// Home directories become `~` (the current user's home, and any /home/<user>, /Users/<user>, C:\Users\<user>).
// A Windows user name may hold spaces ("John Smith"): it is taken up to the next separator; the JSON-escaped form (C:\\Users\\...) too.
const WIN_USER = /[A-Za-z]:[\\/]+Users[\\/]+(?:[^\\/\s"'`:;,)\]<>|*?]+(?: [^\\/\s"'`:;,)\]<>|*?]+){0,2}(?=[\\/])|[^\\/\s"'`:;,)\]<>|*?]+)/gi;
export function homeToTilde(text) {
  let out = String(text);
  const homes = new Set();
  try { const h = homedir(); if (h && h.length > 2) { homes.add(h); homes.add(h.replace(/\\/g, "/")); homes.add(h.replace(/\//g, "\\")); } } catch { /* no home */ }
  for (const h of [...homes].sort((a, b) => b.length - a.length)) out = out.replace(new RegExp(escapeRe(h), "gi"), "~");
  out = out.replace(WIN_USER, "~");
  out = out.replace(/(?:[A-Za-z]:)?[\\/]+(?:home|Users)[\\/]+[^\\/\s"'`:;,)\]]+/g, "~");
  out = out.replace(/\\\\wsl\.localhost\\[^\\\s]+\\home\\[^\\\s"'`]+/gi, "~");
  return out;
}

const LOCAL_HOSTS = /^(?:localhost|127(?:\.\d{1,3}){3}|\[?::1\]?)$/i;
const FILE_EXTENSIONS = new Set(["js", "mjs", "cjs", "jsx", "ts", "tsx", "json", "jsonl", "md", "py", "sh", "txt", "log", "yml", "yaml", "toml", "ini", "cfg", "conf",
  "lock", "tmp", "css", "html", "map", "bak", "env", "pid", "sock", "db", "csv", "xml", "pem", "key", "crt"]);
const COMMON_TLDS = new Set(["com", "net", "org", "io", "dev", "ai", "co", "app", "cloud", "xyz", "info", "biz", "edu", "gov", "me", "us", "uk", "de", "ru", "ua", "eu", "fr", "nl", "pl", "cz", "it", "es", "ch", "se", "no", "fi", "jp", "cn", "in", "br", "ca", "au"]);
const PRIVATE_TLDS = new Set(["lan", "local", "internal", "corp", "home", "intranet", "localdomain", "private", "test", "example", "invalid", "localhost"]);
const SECRET_KEY = "[\\w.-]*(?:token(?!s\\b)|key|secret|passw(?:or)?d|passwd|auth|bearer|cookie|session)[\\w.-]*";

// A dotted name that looks like a host (not a file name): a.b.c, an IPv4 address, or name.<known or private suffix>.
function looksLikeHost(name) {
  const labels = name.toLowerCase().split(".");
  if (labels.some((l) => !l)) return false;
  if (labels.length === 4 && labels.every((l) => /^\d{1,3}$/.test(l))) return true;
  const tld = labels[labels.length - 1];
  if (!/^[a-z][a-z0-9-]*$/.test(tld) || FILE_EXTENSIONS.has(tld)) return false;
  if (PRIVATE_TLDS.has(tld)) return true;
  return labels.length >= 3 || COMMON_TLDS.has(tld);
}

function hostOnlyUrl(match) {
  const m = /^([a-z][a-z0-9+.-]*):\/\/(?:[^\s/@?#]*@)?(\[[^\]]*\]|[^\s/:?#]*)(:\d+)?([^\s?#]*)/i.exec(match);
  if (!m) return "<url>";
  const [, scheme, host, port, path] = m;
  const shownHost = LOCAL_HOSTS.test(host) ? `${host}${port ?? ""}` : "<host>";
  return `${scheme}://${shownHost}${path}`;
}

// Free text for storage or sending: URLs lose host, port, user info, query and fragment; secret-looking key=value pairs, bearer
// tokens, e-mail addresses and user@host forms, non-local host names and a runner error's lines after the first are removed.
export function redactText(value) {
  let text = String(value ?? "");
  text = text.replace(/(runner error:[^\r\n]*)[\s\S]*/i, "$1");
  text = text.replace(/\b[a-z][a-z0-9+.-]*:\/\/[^\s"'`<>]+/gi, (m) => {
    const tail = /[.,;:!?)\]}]+$/.exec(m)?.[0] ?? "";
    return hostOnlyUrl(tail ? m.slice(0, -tail.length) : m) + tail;
  });
  text = text.replace(new RegExp(`\\b(${SECRET_KEY})\\s*[:=]\\s*(?:(?:Bearer|Basic)\\s+)?(?:"[^"]*"|'[^']*'|[^\\s,;&"']+)`, "gi"), (m, key) => `${key}=<redacted>`);
  text = text.replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi, "Bearer <redacted>");
  text = text.replace(/(?<![\w@])[\w.-]+:[^\s:@/]+@(?=[\w.[-])/g, "");
  text = text.replace(/[\w.+-]+@[\w-]+(?:\.[\w-]+)*/g, "<email>");
  text = text.replace(/\b[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d{2,5})?\b/gi, (m) => {
    const name = m.replace(/:\d+$/, "");
    return !LOCAL_HOSTS.test(name) && looksLikeHost(name) ? "<host>" : m;
  });
  try { const h = hostname(); if (h && h.length >= 3) text = text.replace(new RegExp(`\\b${escapeRe(h)}\\b`, "gi"), "<host>"); } catch { /* no host name */ }
  return text;
}

// One text, ready to store or send: control characters out, credential shapes replaced, home paths shortened, bounded.
export function scrubText(value, max = PROBLEM_LIMITS.maxMessage) {
  let text = typeof value === "string" ? value : value === null || value === undefined ? "" : String(value);
  text = text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, " ");
  if (findSecretShapes(text).length) return REDACTED;
  text = redactText(homeToTilde(text)).replace(/\s+/g, " ").trim();
  if (findSecretShapes(text).length) return REDACTED;
  return text.length > max ? `${text.slice(0, Math.max(0, max - 1))}\u2026` : text;
}

// A message for the central collector: no path at all (a `~` prefix or an absolute path becomes <path>), and the same free-text redaction.
export function centralText(text) {
  return redactText(String(text))
    .replace(/~(?:[\\/][^\s"'`)\]]*)?/g, "<path>")
    .replace(/(?:[A-Za-z]:)?[\\/][\w.@-]+(?:[\\/][\w.@-]+)+/g, "<path>");
}

// Numbers, ids and paths stripped, so the same problem on another run, stage or machine has the same fingerprint.
// Words with underscores (stage_timeout, rate_limited, max_tokens) stay; only uuid-like and known-prefix / digit-bearing ids go.
// An HTTP status stays part of it (429 and 500 are different problems).
export function normalizeMessage(text) {
  return String(text ?? "").toLowerCase()
    .replace(/~(?:[\\/][^\s"'`)\]]*)?/g, "<path>")
    .replace(/(?:[a-z]:)?[\\/][\w.@-]+(?:[\\/][\w.@-]+)+/g, "<path>")
    .replace(/\b(?:fl-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/g, "<id>")
    .replace(/\b(?:ses|msg|prt|run|req|call|toolu|chatcmpl|gen|usr)_[a-z0-9]{6,}\b/g, "<id>")
    .replace(/\b[a-z]{2,5}_(?=[a-z0-9]*\d)[a-z0-9]{8,}\b/g, "<id>")
    .replace(/\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b/g, "<id>")
    .replace(/\b(?:http|status(?: code)?)[\s:=/]*([1-5]\d\d)\b/g, (m, status) => `<http ${status.replace(/\d/g, (d) => "abcdefghij"[d])}>`)
    .replace(/\d+(?:\.\d+)?/g, "#")
    .replace(/\s+/g, " ").trim();
}

export function fingerprintOf(kind, code, message) {
  return createHash("sha256").update(`${kind}|${code}|${normalizeMessage(message)}`).digest("hex").slice(0, 16);
}

// ---------------------------------------------------------------------------
// Likely causes: a suggestion where the code knows one (never a guess without a signal)
// ---------------------------------------------------------------------------

export function suggestFor({ kind, code, message = "", lane } = {}) {
  const text = `${code ?? ""} ${message}`;
  const laneName = typeof lane === "string" && lane ? lane : null;
  if (/ProviderModelNotFound|model .*not found|unknown model|session\.create returned no id/i.test(text) && laneName) {
    return `lane "${laneName}" may not be in provider.models of the OpenCode config - add it or re-run setup (npm run setup), then restart OpenCode`;
  }
  if (/CLASSIFIER_UNAVAILABLE/.test(text)) return "configure the task classifier on the free-llm server, or set assessment.mode to heuristic in the plugin options";
  if (/UNAUTHENTICATED|FORBIDDEN/.test(text)) return "the assessment token is missing or rejected: check assessment.tokenEnv / tokenFile (or re-run the connect script) and the gateway's token list";
  if (/no assessment token/i.test(text)) return "set assessment.tokenEnv or assessment.tokenFile, or run the connect script to save a connection";
  if (/ASSESSMENT_UNAVAILABLE/.test(text) && /unreachable|timed out|tunnel/i.test(text)) return "check that the gateway is reachable from this machine (network, VPN, the saved SSH tunnel) and that assessment.timeoutMs is not too small";
  if (/RATE_LIMITED|HTTP 429|rate.?limit|quota|too many requests/i.test(text)) return "the gateway or provider is rate limiting: wait for Retry-After, add another free route for the role, or set generation.escalation.onFreeUnavailable to subscription";
  if (kind === "timeout" || /STAGE_TIMEOUT/.test(text)) return "check retry and native tool activity in the attempt diagnostic; give the stage a smaller scope";
  if (/context overflow|context_overflow/i.test(text)) return "route this role to a lane with a larger context, or split the task into smaller stages";
  if (/capability snapshot|CAPABILITY_UNVERIFIED/i.test(text)) return "refresh the capability snapshot: check the gateway is reachable and generation.capabilityMaxAgeSec is not too small";
  if (/permissions unavailable/i.test(text)) return "OpenCode did not return the agent's permission rules: check the fl-* agents are registered and restart OpenCode";
  if (/credentials|auth/i.test(text) && kind === "access") return "re-authenticate the provider in OpenCode, or pick another route for the role";
  if (/another managed write|workspace is used/i.test(text)) return "another run holds the workspace write slot: wait for it, or recover/cancel it from the run monitor";
  if (/agents? .*not registered|AGENTS_MISSING/i.test(text)) return "remove any \"disable\" of the fl-* agents in opencode.jsonc (or add a model for them) and restart OpenCode";
  if (/CONFIG_INVALID|config invalid/i.test(text)) return "fix the plugin options reported in the message (opencode.jsonc or the settings profile) and restart OpenCode";
  if (/TEMPLATE_UNFILLED/.test(text)) return "send the command with its argument, for example /fl-run <task>";
  if (/COORDINATOR_NOT_FREE/.test(text)) return "set the fl-coordinator agent's model to a free lane in the OpenCode agent settings";
  if (/no free route can run it/i.test(text)) return "add a free route for the role (generation.roleRoutes) or refresh the capability cards; the stage needs a lane with enough context and tool calls";
  if (/invalid StageResult|INVALID_STAGE_OUTPUT/i.test(text)) return "the child did not end its turn with the StageResult JSON: the run re-asks it once in the same session, and if it repeats give the stage a smaller scope, or route this role to a lane with a larger output";
  // A provider that rejects the request itself (HTTP 400, a malformed tool call, an unsupported parameter): another
  // lane of the same role is the only thing the orchestrator can change; a model-side refusal is not this.
  if (kind === "child" && /child error: provider\.|HTTP 400|invalid-request|bad request/i.test(text)) return `the provider rejected the request${laneName ? ` on lane "${laneName}"` : ""}: add or pick another free route for this role (generation.roleRoutes), or re-check the gateway's route for that lane`;
  return undefined;
}

// ---------------------------------------------------------------------------
// StageResult.environment_issues
// ---------------------------------------------------------------------------

// Items with the right shape, bounded. Wrong-shaped items are dropped; nothing here can fail a stage.
export function sanitizeEnvironmentIssues(value) {
  if (!Array.isArray(value)) return [];
  const out = [];
  for (const item of value.slice(0, ENV_ISSUE_LIMITS.maxItems)) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    if (typeof item.what !== "string" || !item.what.trim()) continue;
    const text = (v) => (typeof v === "string" ? scrubText(v, ENV_ISSUE_LIMITS.maxText) : "");
    const issue = { what: text(item.what), tried: text(item.tried), impact: text(item.impact) };
    const suggestion = text(item.suggestion);
    if (suggestion) issue.suggestion = suggestion;
    out.push(issue);
  }
  return out;
}

// ---------------------------------------------------------------------------
// The local journal
// ---------------------------------------------------------------------------

function ensurePrivateDir(path) {
  mkdirSync(path, { recursive: true, mode: 0o700 });
  try { chmodSync(path, 0o700); } catch { /* Windows has no POSIX mode bits */ }
}

function parseLines(text) {
  const events = [];
  for (const line of String(text).split("\n")) {
    if (!line.trim()) continue;
    try {
      const e = JSON.parse(line);
      if (e && typeof e === "object" && typeof e.fp === "string" && typeof e.ts === "string") events.push(e);
    } catch { /* a torn line is skipped */ }
  }
  return events;
}

// Events (count defaults to 1) -> Map fingerprint -> folded entry.
export function foldEvents(events) {
  const map = new Map();
  for (const e of events) {
    const n = Number.isInteger(e.count) && e.count > 0 ? e.count : 1;
    const first = typeof e.firstSeen === "string" ? e.firstSeen : e.ts;
    let entry = map.get(e.fp);
    if (!entry) {
      entry = { fingerprint: e.fp, kind: e.kind, code: e.code, message: e.message, count: 0, firstSeen: first, lastSeen: e.ts, examples: [] };
      map.set(e.fp, entry);
    }
    entry.count += n;
    if (first < entry.firstSeen) entry.firstSeen = first;
    if (e.ts >= entry.lastSeen) {
      entry.lastSeen = e.ts;
      entry.message = e.message ?? entry.message;
      for (const key of ["role", "lane", "model", "source", "stageId"]) if (e[key]) entry[key] = e[key];
    }
    // the suggestion of the newest event of THIS fingerprint that has one
    if (e.suggestion && (!entry.suggestion || e.ts >= (entry._suggestionAt ?? ""))) { entry.suggestion = e.suggestion; entry._suggestionAt = e.ts; }
    const ids = [...(Array.isArray(e.examples) ? e.examples : []), ...(e.runId ? [e.runId] : [])];
    for (const id of ids) {
      if (typeof id !== "string") continue;
      entry.examples = entry.examples.filter((x) => x !== id);
      entry.examples.push(id);
    }
    if (entry.examples.length > PROBLEM_LIMITS.maxExamples) entry.examples = entry.examples.slice(-PROBLEM_LIMITS.maxExamples);
  }
  for (const entry of map.values()) delete entry._suggestionAt;
  return map;
}

function sleepSync(ms) {
  try { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); } catch { /* no Atomics: spin ends at the deadline */ }
}

// The entries to keep: real problems first (count desc, then newest), stage-reported ones only in the room left and at most maxStage.
export function selectKept(entries, max, maxStage) {
  const rank = (a, b) => b.count - a.count || (a.lastSeen < b.lastSeen ? 1 : a.lastSeen > b.lastSeen ? -1 : 0);
  const real = entries.filter((e) => e.source !== "stage").sort(rank).slice(0, max);
  const stage = entries.filter((e) => e.source === "stage").sort(rank).slice(0, Math.max(0, Math.min(maxStage, max - real.length)));
  return [...real, ...stage].sort((a, b) => (a.lastSeen < b.lastSeen ? 1 : a.lastSeen > b.lastSeen ? -1 : 0));
}

export class ProblemJournal {
  constructor({ dir, now = () => Date.now(), maxFingerprints = PROBLEM_LIMITS.maxFingerprints, compactBytes = PROBLEM_LIMITS.compactBytes,
    maxStageFingerprints = Math.min(PROBLEM_LIMITS.maxStageFingerprints, Math.max(1, Math.floor(maxFingerprints / 5))) } = {}) {
    if (typeof dir !== "string" || !dir) throw new TypeError("ProblemJournal: dir required");
    this.dir = dir;
    this.path = join(dir, "problems.jsonl");
    this.now = now;
    this.maxFingerprints = maxFingerprints;
    this.compactBytes = compactBytes;
    this.maxStageFingerprints = maxStageFingerprints;
    this.lockPath = `${this.path}.lock`;
  }

  // A simple O_EXCL lockfile with a stale timeout. Returns a release function, or null when the lock could not be had in time.
  _lock() {
    const deadline = Date.now() + PROBLEM_LIMITS.lockWaitMs;
    for (;;) {
      try {
        const fd = openSync(this.lockPath, "wx", 0o600);
        try { writeFileSync(fd, String(process.pid)); } catch { /* the lock is the file itself */ }
        closeSync(fd);
        return () => { try { rmSync(this.lockPath, { force: true }); } catch { /* stale locks are broken by age */ } };
      } catch (error) {
        if (error?.code !== "EEXIST") return null;
        try { if (Date.now() - statSync(this.lockPath).mtimeMs > PROBLEM_LIMITS.lockStaleMs) { rmSync(this.lockPath, { force: true }); continue; } } catch { continue; }
        if (Date.now() >= deadline) return null;
        sleepSync(20);
      }
    }
  }

  _read() {
    try { return parseLines(readFileSync(this.path, "utf8")); } catch { return []; }
  }

  folded() { return foldEvents(this._read()); }

  // Newest-first or most-frequent-first folded entries.
  list({ limit = 20, by = "count" } = {}) {
    const all = [...this.folded().values()];
    all.sort(by === "recent" ? (a, b) => (a.lastSeen < b.lastSeen ? 1 : -1) : (a, b) => b.count - a.count || (a.lastSeen < b.lastSeen ? 1 : -1));
    return all.slice(0, Math.max(1, Math.min(limit, this.maxFingerprints)));
  }

  totals() {
    const all = [...this.folded().values()];
    return { distinct: all.length, occurrences: all.reduce((sum, e) => sum + e.count, 0) };
  }

  // problem: { kind, code, message, suggestion?, source?, runId?, stageId?, role?, lane?, model? } -> { entry, isNew } | null
  record(problem) {
    const kind = PROBLEM_KINDS.includes(problem?.kind) ? problem.kind : "runner_error";
    const code = scrubText(problem?.code ?? "", 64).replace(/[^A-Za-z0-9_.:-]/g, "_") || "UNKNOWN";
    const message = scrubText(problem?.message ?? "", PROBLEM_LIMITS.maxMessage);
    if (!message) return null;
    const fp = fingerprintOf(kind, code, message);
    const ts = new Date(this.now()).toISOString();
    const event = { v: 1, fp, ts, kind, code, message, source: SOURCES.has(problem?.source) ? problem.source : "runner" };
    const suggestion = problem?.suggestion ? scrubText(problem.suggestion, PROBLEM_LIMITS.maxSuggestion) : "";
    if (suggestion) event.suggestion = suggestion;
    for (const [key, max] of [["runId", 80], ["stageId", 64], ["role", 32], ["lane", 80], ["model", 120]]) {
      const v = problem?.[key];
      if (typeof v === "string" && v) event[key] = scrubText(v, max);
    }
    const before = this.folded().get(fp);
    ensurePrivateDir(this.dir);
    const release = this._lock();
    try {
      appendFileSync(this.path, `${JSON.stringify(event)}\n`, { flag: "a", mode: 0o600 });
      // Compact only when the file is big AND folding would really shrink it (more rows than entries to keep): a file that is over the
      // byte bound only because of long multi-byte text is not rewritten on every record.
      try { if (release && statSync(this.path).size > this.compactBytes && this._shouldCompact()) this._compactLocked(); } catch { /* compaction is housekeeping */ }
    } finally { release?.(); }
    const entry = this.folded().get(fp) ?? foldEvents([event]).get(fp);
    return { entry, isNew: !before, fp };
  }

  _shouldCompact() {
    const rows = this._read().length;
    const slack = Math.max(1, Math.min(50, Math.floor(this.maxFingerprints / 10)));
    return rows > Math.min(this.maxFingerprints, this.folded().size) + slack;
  }

  // Rewrites the journal as folded entries (see selectKept), under the lock.
  compact() {
    const release = this._lock();
    try { this._compactLocked(); } finally { release?.(); }
  }

  _compactLocked() {
    const kept = selectKept([...this.folded().values()], this.maxFingerprints, this.maxStageFingerprints);
    const lines = kept.map((e) => JSON.stringify({ v: 1, fp: e.fingerprint, ts: e.lastSeen, firstSeen: e.firstSeen, count: e.count, kind: e.kind, code: e.code,
      message: e.message, ...(e.suggestion ? { suggestion: e.suggestion } : {}), source: e.source ?? "runner",
      ...(e.role ? { role: e.role } : {}), ...(e.lane ? { lane: e.lane } : {}), ...(e.model ? { model: e.model } : {}), ...(e.stageId ? { stageId: e.stageId } : {}),
      examples: e.examples }));
    const tmp = `${this.path}.${process.pid}.tmp`;
    try {
      writeFileSync(tmp, lines.length ? `${lines.join("\n")}\n` : "", { mode: 0o600 });
      renameSync(tmp, this.path);
    } catch (error) {
      try { rmSync(tmp, { force: true }); } catch { /* nothing to clean */ }
      throw error;
    }
  }
}

// ---------------------------------------------------------------------------
// Central sending (best effort)
// ---------------------------------------------------------------------------

let cachedVersion;
export function pluginVersion() {
  if (cachedVersion) return cachedVersion;
  for (const rel of ["./package.json", "../package.json"]) {
    try {
      const v = JSON.parse(readFileSync(new URL(rel, import.meta.url), "utf8"));
      if (v?.name === "fl-orchestrate" && typeof v.version === "string") return (cachedVersion = v.version);
    } catch { /* try the next place */ }
  }
  return (cachedVersion = "unknown");
}

// A random id of this installation, made once and kept in the state root (private mode). It is never derived from the host, the user
// or a path. Without a place to keep it, a process-lifetime random id is used.
let processMachine;
export function machineId(dir) {
  const fresh = () => randomBytes(8).toString("hex");
  if (typeof dir !== "string" || !dir) return (processMachine ??= fresh());
  const file = join(dir, "machine-id");
  try {
    const saved = readFileSync(file, "utf8").trim();
    if (/^[0-9a-f]{16}$/.test(saved)) return saved;
  } catch { /* none yet */ }
  const id = fresh();
  try {
    ensurePrivateDir(dir);
    try { writeFileSync(file, `${id}\n`, { mode: 0o600, flag: "wx" }); } catch (error) {
      if (error?.code === "EEXIST") { const raced = readFileSync(file, "utf8").trim(); if (/^[0-9a-f]{16}$/.test(raced)) return raced; }
      else throw error;
    }
  } catch { return (processMachine ??= id); }
  return id;
}

export class ProblemSender {
  /**
   * @param {object} opts
   *   url: the assessment URL (the door's origin is reused), getToken, prepare (the assessment client's own)
   *   fetchImpl, now, version, platform, machine: injectable; statePath: where fingerprint -> last send is kept
   */
  constructor(opts) {
    const base = new URL(opts.url);
    this.url = new URL(PROBLEMS_PATH, base.origin).href;
    this.getToken = typeof opts.getToken === "function" ? opts.getToken : () => opts.getToken ?? null;
    this.prepare = opts.prepare;
    this.fetchImpl = opts.fetchImpl ?? globalThis.fetch;
    this.now = opts.now ?? (() => Date.now());
    this.intervalMs = opts.intervalMs ?? PROBLEM_LIMITS.sendIntervalMs;
    this.timeoutMs = opts.timeoutMs ?? PROBLEM_LIMITS.sendTimeoutMs;
    this.debounceMs = opts.debounceMs ?? PROBLEM_LIMITS.sendDebounceMs;
    this.version = opts.version ?? pluginVersion();
    this.platform = opts.platform ?? osPlatform();
    this.machine = opts.machine ?? machineId(opts.statePath ? dirname(opts.statePath) : null);
    this.statePath = opts.statePath ?? null;
    this.log = typeof opts.log === "function" ? opts.log : null;
    this.pending = new Map();
    this.timer = null;
    this.stats = { sent: 0, failed: 0, throttled: 0 };
    this.lastSent = null; // fingerprint -> { at, count }: only what the collector has accepted (a 2xx)
    this.backoffUntil = 0;
  }

  _state() {
    if (this.lastSent) return this.lastSent;
    this.lastSent = new Map();
    if (this.statePath) {
      try {
        const saved = JSON.parse(readFileSync(this.statePath, "utf8"));
        for (const [fp, v] of Object.entries(saved ?? {})) if (v && Number.isFinite(v.at)) this.lastSent.set(fp, { at: v.at, count: Number.isInteger(v.count) ? v.count : 0 });
      } catch { /* no state yet */ }
    }
    return this.lastSent;
  }

  _saveState() {
    if (!this.statePath) return;
    try {
      const entries = [...this._state().entries()].sort((a, b) => b[1].at - a[1].at).slice(0, PROBLEM_LIMITS.maxFingerprints);
      const tmp = `${this.statePath}.${process.pid}.tmp`;
      try {
        writeFileSync(tmp, JSON.stringify(Object.fromEntries(entries)), { mode: 0o600 });
        renameSync(tmp, this.statePath);
      } catch (error) { try { rmSync(tmp, { force: true }); } catch { /* nothing to clean */ } throw error; }
    } catch { /* the rate limit then only holds in memory */ }
  }

  // A folded journal entry. Returns true when it was queued (at most one send per fingerprint per interval).
  enqueue(entry) {
    try {
      const last = this._state().get(entry.fingerprint);
      if (last && this.now() - last.at < this.intervalMs) { this.stats.throttled++; return false; }
      if (this.now() < this.backoffUntil) { this.stats.throttled++; return false; }
      this.pending.set(entry.fingerprint, entry);
      if (!this.timer) {
        this.timer = setTimeout(() => { this.timer = null; void this.flush(); }, this.debounceMs);
        this.timer.unref?.();
      }
      return true;
    } catch { return false; }
  }

  payload(entries) {
    const state = this._state();
    return {
      schema: 1,
      client: { name: "fl-orchestrate", version: this.version, platform: this.platform, machine: this.machine },
      problems: entries.map((e) => {
        const previous = state.get(e.fingerprint)?.count ?? 0;
        const stage = e.source === "stage";
        // A stage's free text never leaves the machine: only kind/code/count/role/lane/model and a generic line (its fingerprint is
        // made from those too, not from the text).
        const out = {
          fingerprint: stage ? fingerprintOf(e.kind, e.code, `stage reported an environment issue|${e.role ?? ""}|${e.lane ?? ""}`) : e.fingerprint,
          kind: e.kind, code: e.code, message: stage ? "stage reported an environment issue" : centralText(e.message), count: Math.max(1, e.count - previous),
          firstSeen: e.firstSeen, lastSeen: e.lastSeen, source: e.source ?? "runner",
        };
        if (e.suggestion && !stage) out.suggestion = centralText(e.suggestion);
        for (const key of ["role", "lane", "model"]) if (e[key]) out[key] = centralText(e[key]);
        if (e.examples?.length) out.examples = e.examples.slice(-PROBLEM_LIMITS.maxExamples);
        return out;
      }),
    };
  }

  // Sends what is queued. Never throws; a failure is counted and logged once.
  async flush() {
    if (this.timer) { clearTimeout(this.timer); this.timer = null; }
    if (!this.pending.size) return false;
    const batch = [...this.pending.values()].slice(0, PROBLEM_LIMITS.sendBatch);
    for (const e of batch) this.pending.delete(e.fingerprint);
    if (this.pending.size) {
      this.timer = setTimeout(() => { this.timer = null; void this.flush(); }, this.debounceMs);
      this.timer.unref?.();
    }
    try {
      await this.prepare?.();
      const token = await this.getToken();
      if (!token) return false; // no token: nothing is sent and nothing is marked as sent
      const body = JSON.stringify(this.payload(batch));
      const response = await this.fetchImpl(this.url, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", Accept: "application/json" },
        body,
        redirect: "manual",
        signal: AbortSignal.timeout(this.timeoutMs),
      });
      try { response?.body?.cancel?.().catch?.(() => {}); } catch { /* body is not read */ }
      const status = Number(response?.status);
      if (!response || response.ok === false || (response.ok !== true && !(status >= 200 && status < 300))) throw new Error(`HTTP ${response?.status}`);
      // Only now is it sent: the per-fingerprint state moves on a 2xx; a failure keeps the count delta for the next attempt.
      const state = this._state();
      for (const e of batch) state.set(e.fingerprint, { at: this.now(), count: e.count });
      this._saveState();
      this.stats.sent += batch.length;
      return true;
    } catch (error) {
      this.stats.failed += batch.length;
      this.backoffUntil = this.now() + PROBLEM_LIMITS.sendBackoffMs;
      if (!this._warned) { this._warned = true; try { this.log?.(`problems journal: central send failed (further failures not logged): ${String(error?.message ?? error).slice(0, 120)}`); } catch { /* logging must not fail */ } }
      return false;
    }
  }
}

// ---------------------------------------------------------------------------
// The recorder: journal + optional central sender
// ---------------------------------------------------------------------------

export class ProblemRecorder {
  /**
   * @param {object} opts
   *   dir: state root of the workspace (problems.jsonl lives there)
   *   assessment: the AssessmentClient (url / getToken / prepare are reused) or null
   *   central: boolean (default false here; the plugin passes config.problems.central)
   *   fetchImpl, now, log, version, platform, machine, intervalMs, debounceMs, timeoutMs: injectable
   */
  constructor(opts) {
    this.journal = new ProblemJournal({ dir: opts.dir, now: opts.now });
    this.sender = null;
    const a = opts.assessment;
    if (opts.central === true && a && typeof a.url === "string" && a.url) {
      try {
        this.sender = new ProblemSender({ url: a.url, getToken: a.getToken, prepare: a.prepare, fetchImpl: opts.fetchImpl, now: opts.now,
          statePath: join(opts.dir, "problems-sent.json"), log: opts.log, version: opts.version, platform: opts.platform, machine: opts.machine,
          intervalMs: opts.intervalMs, debounceMs: opts.debounceMs, timeoutMs: opts.timeoutMs });
      } catch { this.sender = null; }
    }
    this.log = opts.log ?? null;
  }

  get path() { return this.journal.path; }
  get central() { return this.sender !== null; }

  // Never throws and never waits for the network.
  record(problem) {
    try {
      const res = this.journal.record(problem);
      if (res && this.sender) this.sender.enqueue(res.entry);
      return res;
    } catch (error) {
      if (!this._warned) { this._warned = true; try { this.log?.(`problems journal write failed (further failures not logged): ${String(error?.message ?? error).slice(0, 160)}`); } catch { /* logging must not fail */ } }
      return null;
    }
  }

  list(options) { try { return this.journal.list(options); } catch { return []; } }
  totals() { try { return this.journal.totals(); } catch { return { distinct: 0, occurrences: 0 }; } }
  async flush() { return this.sender ? this.sender.flush() : false; }
}

// ---------------------------------------------------------------------------
// RunManager methods (installed on RunManager.prototype by runner.js)
// ---------------------------------------------------------------------------

const KIND_OF_OUTCOME = { error: "child", technical: "child", timeout: "timeout", auth: "access", unavailable: "limits", context_overflow: "limits", budget: "limits" };

function relativeAge(iso, nowMs) {
  const ms = nowMs - Date.parse(iso);
  if (!Number.isFinite(ms) || ms < 0) return "just now";
  const min = Math.round(ms / 60000);
  if (min < 1) return "just now";
  if (min < 90) return `${min} min ago`;
  const h = Math.round(min / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} d ago`;
}

export const problemMethods = {
  // Records one problem of this run (run and stage may be null). Never throws.
  _problem(run, stage, problem) {
    if (!this.problems) return;
    try {
      const lane = problem.lane ?? stage?.lane ?? undefined;
      const message = String(problem.message ?? "");
      const res = this.problems.record({
        ...problem, message, runId: run?.runId, stageId: stage?.id, role: stage?.role, lane,
        model: lane && Object.hasOwn(this.lanes ?? {}, lane) ? this.lanes[lane] : undefined,
        suggestion: problem.suggestion ?? suggestFor({ kind: problem.kind, code: problem.code, message, lane }),
      });
      if (!res || !run) return;
      const notes = (run.problemNotes ??= []);
      const existing = notes.find((n) => n.fp === res.fp);
      if (existing) { existing.n = (existing.n ?? 1) + 1; return; }
      if (notes.length >= PROBLEM_LIMITS.maxRunNotes) return;
      notes.push({ fp: res.fp, kind: res.entry.kind, code: res.entry.code, message: res.entry.message, ...(res.entry.suggestion ? { suggestion: res.entry.suggestion } : {}),
        source: res.entry.source ?? "runner", n: 1, isNew: res.isNew });
    } catch { /* the journal must never fail a run */ }
  },

  // One finished attempt (or revision child) of a stage: orchestrator-side failures become problems.
  _noteOutcome(run, stage, laneChoice, outcome, revision) {
    try {
      const kind0 = outcome?.kind;
      if (!kind0 || kind0 === "pass" || kind0 === "cancelled") return;
      if (outcome.providerRetry) return; // recorded as provider/RATE_LIMITED by _noteProviderRetry once the next step is known
      const route = this._routeName(laneChoice?.lane ?? stage.lane);
      const lane = laneChoice?.lane ?? stage.lane;
      const suffix = ` (lane ${route}${revision ? ", revision" : ""})`;
      if (kind0 === "invalid") {
        if ((stage.attempt ?? 0) >= this.limits.maxStageAttempts) {
          this._problem(run, stage, { kind: "stage_result", code: outcome.code ?? "INVALID_STAGE_OUTPUT", lane, message: `invalid StageResult after ${stage.attempt} attempt(s): ${outcome.message ?? ""}${suffix}` });
        }
        return;
      }
      if (kind0 === "failed") return; // a revision that produced no usable result is a quality outcome, not an environment problem
      const kind = /permissions unavailable/i.test(outcome.message ?? "") ? "permission" : KIND_OF_OUTCOME[kind0];
      if (!kind) return;
      const code = kind0 === "budget" ? "DISPATCH_LIMIT" : kind0 === "timeout" ? "STAGE_TIMEOUT" : outcome.code ?? "CHILD_ERROR";
      this._problem(run, stage, { kind, code, lane, message: `${outcome.message ?? kind0}${suffix}` });
    } catch { /* never fails a run */ }
  },

  // A child stopped because OpenCode kept retrying a rate-limited request. `to`: the lane the run switched to (none = waiting / blocking).
  _noteProviderRetry(run, stage, lane, outcome, to) {
    try {
      const r = outcome.providerRetry ?? {};
      const route = this._routeName(lane);
      this._problem(run, stage, {
        kind: "provider", code: "RATE_LIMITED", lane,
        message: `rate-limited on lane ${route} (attempt ${r.attempt ?? "?"}, next retry in ${Math.round((outcome.retryAfterMs ?? 0) / 1000)} s): ${String(r.message ?? "").slice(0, 160)}`,
        suggestion: `free lane ${route} is rate-limited; ${to ? `the run switched to ${this._routeName(to)}` : "no other free route; waiting Retry-After or blocking"}`,
      });
    } catch { /* never fails a run */ }
  },

  // StageResult.environment_issues: each valid item is a problem with source "stage". Never changes the stage status.
  _recordEnvironmentIssues(run, stage, result) {
    if (!this.problems || !result || typeof result !== "object") return;
    try {
      for (const issue of sanitizeEnvironmentIssues(result.environment_issues)) {
        this._problem(run, stage, {
          kind: "environment", code: "STAGE_REPORTED", source: "stage",
          message: `${issue.what}${issue.tried ? ` | tried: ${issue.tried}` : ""}${issue.impact ? ` | impact: ${issue.impact}` : ""}`,
          suggestion: issue.suggestion,
        });
      }
    } catch { /* never fails a run */ }
  },

  // "## Problems noticed" lines of the run report: this run's problems, new or seen before (with the journal count).
  _problemsSection(run) {
    const notes = run.problemNotes;
    if (!Array.isArray(notes) || !notes.length) return [];
    const counts = new Map();
    try { for (const e of this.problems?.list({ limit: PROBLEM_LIMITS.maxFingerprints }) ?? []) counts.set(e.fingerprint, e.count); } catch { /* counts are optional */ }
    const lines = ["", "## Problems noticed"];
    for (const n of notes.slice(0, 8)) {
      const total = counts.get(n.fp);
      const tag = n.isNew ? "new" : `seen before${total ? `, ${total}x in total` : ""}`;
      lines.push(`- [${tag}${n.n > 1 ? `, ${n.n}x in this run` : ""}] ${n.kind}/${n.code}${n.source === "stage" ? " (reported by a stage)" : ""}: ${String(n.message).slice(0, 220)}`);
      if (n.suggestion) lines.push(`  proposal: ${String(n.suggestion).slice(0, 220)}`);
    }
    if (notes.length > 8) lines.push(`- ... and ${notes.length - 8} more (see /fl-problems)`);
    lines.push("Recorded in the problems journal; /fl-problems lists the most frequent ones.");
    return lines;
  },

  // /fl-problems: the journal's top fingerprints with counts and proposals.
  problemsText(limit = 10) {
    if (!this.problems) return "The problems journal is off (config problems.enabled is false, or this workspace has no state store).";
    const top = this.problems.list({ limit, by: "count" });
    const totals = this.problems.totals();
    if (!top.length) return `The problems journal is empty (${this.problems.path}). Nothing was recorded for this workspace yet.`;
    const now = this.now();
    const lines = [`FL-ORCHESTRATE problems journal - ${totals.distinct} distinct problem(s), ${totals.occurrences} occurrence(s); top ${top.length} by count`];
    top.forEach((e, i) => {
      lines.push(`${i + 1}. [${e.count}x] ${e.kind}/${e.code}${e.source === "stage" ? " (stage report)" : ""}: ${String(e.message).slice(0, 240)}`);
      lines.push(`   proposal: ${e.suggestion ? String(e.suggestion).slice(0, 240) : "none known yet"}`);
      lines.push(`   last seen ${relativeAge(e.lastSeen, now)}${e.role ? `, role ${e.role}` : ""}${e.lane ? `, lane ${e.lane}` : ""}${e.examples?.length ? `, runs ${e.examples.join(", ")}` : ""}`);
    });
    lines.push(`journal: ${this.problems.path}; central collector: ${this.problems.central ? "on" : "off"}`);
    return lines.join("\n");
  },

  async problemsOp(ctx, toolArgs) {
    if (!this._enabled()) return this._refusal(ERR.DISABLED, "fl_orchestrate is disabled in the plugin config (enabled: false).", {});
    const scope = await this._checkScope(ctx, toolArgs, "problems");
    if (!scope.ok) return this._refusal(scope.code, scope.message, {});
    const limit = Number.isInteger(scope.parsed?.limit) ? scope.parsed.limit : 10;
    return {
      title: "fl problems",
      output: `${this.problemsText(limit)}\n\nRelay this list to the user briefly (the most frequent problems and their proposals).`,
      metadata: { op: "problems", ...this.problems?.totals() },
    };
  },

  // RPC for the settings GUI: read-only.
  problemsList(limit = 20) {
    if (!this.problems) return { ok: true, enabled: false, problems: [], totals: { distinct: 0, occurrences: 0 } };
    return { ok: true, enabled: true, central: this.problems.central, totals: this.problems.totals(),
      problems: this.problems.list({ limit, by: "count" }).map((e) => ({ fingerprint: e.fingerprint, kind: e.kind, code: e.code, message: e.message, suggestion: e.suggestion ?? null,
        count: e.count, firstSeen: e.firstSeen, lastSeen: e.lastSeen, source: e.source ?? "runner", role: e.role ?? null, lane: e.lane ?? null })) };
  },
};
