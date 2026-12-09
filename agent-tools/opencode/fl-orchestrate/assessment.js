// fl-orchestrate / assessment.js
// Thin HTTP client for the free-llm Task Assessment door (spec 7.1, 12).
//
// Guarantees:
//   - one outbound call per logical request (single-flight on the normalized key)
//   - bearer token resolved at call time from env/file (never stored, never logged)
//   - 16 KiB request bound, 128 KiB response bound, no redirects, strict JSON
//   - stable error codes; auth errors never retried; 429/5xx degrade after one call
//   - TTL cache (default 300 s, max 64 entries) for valid successful documents only
//   - secret-shape refusal before any send (spec 12)
//
// No chat-completion fallback: a failed assessment degrades, it never becomes
// a model call (spec 12, 15).

import { realpathSync, statSync } from "node:fs";
import { resolve, sep } from "node:path";
import { ERR, ALLOWED, MAX_ASSESSMENT_REQUEST_BYTES as MAX_REQUEST_BYTES, CLASSIFICATION_FIELDS, CLASSIFICATION_NOTE_MAX_CHARS, CLASSIFICATION_NOTES_MAX, isFieldValue, taskFitsBrief, TASK_DIFFICULTIES, TASK_KINDS, findSecretShapes, validateAssessmentDocument } from "./contracts.js";

const MAX_RESPONSE_BYTES = 128 * 1024;
const MAX_CACHE_ENTRIES = 64;
const MAX_CONTEXT_FIELDS = { repository_summary: 500, constraintLen: 200, constraintCount: 12 };

const STATUS_TO_CODE = Object.freeze({
  400: ERR.INVALID_REQUEST,
  401: ERR.UNAUTHENTICATED,
  403: ERR.FORBIDDEN,
  413: ERR.PAYLOAD_TOO_LARGE,
  415: ERR.UNSUPPORTED_MEDIA_TYPE,
  429: ERR.RATE_LIMITED,
  503: ERR.ASSESSMENT_UNAVAILABLE,
  504: ERR.DEADLINE_EXCEEDED,
});

const NO_RETRY = new Set([ERR.UNAUTHENTICATED, ERR.FORBIDDEN, ERR.INVALID_REQUEST, ERR.RECURSION_REFUSED,
  ERR.PAYLOAD_TOO_LARGE, ERR.UNSUPPORTED_MEDIA_TYPE]);

export const MODEL_MODE_TIMEOUT_MS = 35000;

export class AssessmentClient {
  /**
   * @param {object} opts
   *   url: string (full POST url, e.g. .../v1/task-assessment)
   *   getToken: () => Promise<string|null> | string|null   (resolved per call)
   *   timeoutMs, cacheTtlSec
   *   fetchImpl: global fetch (injectable for tests)
   *   now: () => number (injectable clock)
   */
  constructor(opts) {
    if (!opts || typeof opts.url !== "string") throw new TypeError("AssessmentClient: url required");
    this.url = opts.url;
    this.getToken = typeof opts.getToken === "function" ? opts.getToken : () => opts.getToken ?? null;
    this.prepare = opts.prepare;
    // Heuristic mode answers in milliseconds (default 6 s); mode "model" waits for the server's classifier (default 35 s).
    // The owner's timeoutMs should be >= MODEL_MODE_TIMEOUT_MS for model mode; a smaller value is raised for that mode (logged once).
    this.timeoutConfigured = Number.isInteger(opts.timeoutMs) && opts.timeoutMs > 0 ? opts.timeoutMs : null;
    this.timeoutMs = this.timeoutConfigured ?? 6000;
    this.log = typeof opts.log === "function" ? opts.log : null;
    this._timeoutNoted = false;
    this.cacheTtlSec = Number.isInteger(opts.cacheTtlSec) && opts.cacheTtlSec >= 0 ? opts.cacheTtlSec : 300;
    this.fetchImpl = opts.fetchImpl ?? globalThis.fetch;
    this.now = opts.now ?? (() => Date.now());
    this.cache = new Map(); // key -> {doc, at}
    this.inflight = new Map(); // key -> Promise
    this.stats = { calls: 0, cacheHits: 0, errors: {} };
  }

  // Client timeout for one call: model mode needs at least MODEL_MODE_TIMEOUT_MS (a configured smaller value is raised).
  timeoutFor(mode) {
    if (mode !== "model") return this.timeoutMs;
    if (this.timeoutConfigured === null) return MODEL_MODE_TIMEOUT_MS;
    if (this.timeoutConfigured >= MODEL_MODE_TIMEOUT_MS) return this.timeoutConfigured;
    if (!this._timeoutNoted) {
      this._timeoutNoted = true;
      try { this.log?.(`assessment.timeoutMs ${this.timeoutConfigured} is below ${MODEL_MODE_TIMEOUT_MS} ms: using ${MODEL_MODE_TIMEOUT_MS} ms for mode model (the classifier needs it)`); } catch {}
    }
    return MODEL_MODE_TIMEOUT_MS;
  }

  static normalizeTask(task) {
    return String(task ?? "")
      .replace(/\r\n/g, "\n")
      .replace(/[ \t]+/g, " ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }

  cacheKey(task, mode, context, policyVersionAllowlist) {
    const parts = [
      AssessmentClient.normalizeTask(task),
      mode,
      JSON.stringify(context ?? null),
      (policyVersionAllowlist || ALLOWED.policyVersions).join(","),
    ];
    return parts.join("\u0000");
  }

  /**
   * @returns {Promise<{ok:boolean, doc?:object, degraded?:boolean, code?:string, message?:string,
   *           cached?:boolean, diagnostics?:object}>}
   */
  async assess({ task, mode = "heuristic", context = null }) {
    const diag = {};
    const normTask = AssessmentClient.normalizeTask(task);
    if (!normTask) return this.fail(ERR.INVALID_REQUEST, "task text is empty", diag);
    if (typeof mode !== "string" || !ALLOWED.assessmentModes.includes(mode))
      return this.fail(ERR.INVALID_REQUEST, `mode must be one of ${ALLOWED.assessmentModes.join(", ")}`, diag);

    // Secret-shape gate (spec 12): refuse to send, degrade, explain.
    const secrets = findSecretShapes(normTask);
    if (secrets.length > 0) {
      diag.refused = "secret-shape detected in task text; assessment not sent";
      return this.fail(ERR.REDACTION_REFUSED, "task text contains credential-shaped data", diag);
    }

    // Minimal allowlisted context only (spec 7.1). Unknown keys are dropped.
    if (!taskFitsBrief(normTask)) return this.fail(ERR.PAYLOAD_TOO_LARGE, "complete brief exceeds the assessment request bound", diag);
    let cleanContext = sanitizeContext(context);
    const body = { task: normTask, mode };
    let bodyText = JSON.stringify(cleanContext ? { ...body, context: cleanContext } : body);
    if (Buffer.byteLength(bodyText, "utf8") > MAX_REQUEST_BYTES) {
      // Supplemental context is optional; the user's task is not.
      cleanContext = null;
      bodyText = JSON.stringify(body);
      diag.contextOmitted = true;
    }

    const key = this.cacheKey(normTask, mode, cleanContext);
    // TTL cache: valid successful documents only.
    if (this.cacheTtlSec > 0) {
      const hit = this.cache.get(key);
      if (hit && this.now() - hit.at < this.cacheTtlSec * 1000) {
        this.stats.cacheHits++;
        return { ok: true, doc: hit.doc, cached: true, diagnostics: { ...diag, cache: "hit" } };
      }
    }
    // Single-flight: concurrent identical requests share one HTTP call.
    if (this.inflight.has(key)) {
      const res = await this.inflight.get(key);
      return { ...res, cached: false, diagnostics: { ...(res.diagnostics ?? {}), ...diag, dedup: "inflight" } };
    }

    const promise = this.doFetch(bodyText, mode, diag).finally(() => this.inflight.delete(key));
    this.inflight.set(key, promise);
    const res = await promise;
    if (res.ok && this.cacheTtlSec > 0) {
      if (this.cache.size >= MAX_CACHE_ENTRIES) {
        const oldest = this.cache.keys().next().value;
        this.cache.delete(oldest);
      }
      this.cache.set(key, { doc: res.doc, at: this.now() });
    }
    return res;
  }

  async doFetch(bodyText, mode, diag) {
    this.stats.calls++;
    try {
      await this.prepare?.();
    } catch {
      return this.fail(ERR.ASSESSMENT_UNAVAILABLE, "could not open the saved Assessment tunnel", diag);
    }
    const token = await this.getToken();
    if (!token) {
      return this.fail(ERR.ASSESSMENT_UNAVAILABLE, "no assessment token available (tokenEnv/tokenFile not set)", diag);
    }
    const started = this.now();
    const timeoutMs = this.timeoutFor(mode);
    let response;
    try {
      response = await this.fetchImpl(this.url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: bodyText,
        redirect: "manual",
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (e) {
      // Network failure or timeout: degraded path, one call, no retry (spec 12).
      const name = e?.name ?? "Error";
      diag.latencyMs = this.now() - started;
      diag.networkError = name === "TimeoutError" || name === "AbortError" ? "timeout" : "network";
      return this.fail(ERR.ASSESSMENT_UNAVAILABLE,
        name === "TimeoutError" || name === "AbortError" ? `assessment timed out after ${timeoutMs} ms` : "assessment endpoint unreachable",
        diag);
    }

    diag.status = response.status;
    diag.latencyMs = this.now() - started;

    // Redirects are not followed (spec 7.1: no redirects).
    if (response.status >= 300 && response.status < 400) {
      response.body?.cancel?.().catch?.(() => {});
      return this.fail(ERR.ASSESSMENT_UNAVAILABLE, `assessment returned redirect ${response.status}; not followed`, diag);
    }

    const decoder = new TextDecoder();
    let text = "";
    let bytes = 0;
    try {
      if (response.body) {
        for await (const chunk of response.body) {
          bytes += chunk.byteLength;
          if (bytes > MAX_RESPONSE_BYTES) {
            return this.fail(ERR.PAYLOAD_TOO_LARGE, `response exceeds ${MAX_RESPONSE_BYTES} bytes`, diag);
          }
          text += decoder.decode(chunk, { stream: true });
        }
        text += decoder.decode();
      }
    } catch {
      return this.fail(ERR.ASSESSMENT_UNAVAILABLE, "could not read assessment response", diag);
    }

    const ct = (response.headers?.get?.("content-type") ?? "").toLowerCase();
    if (response.ok && !ct.includes("application/json")) {
      return this.fail(ERR.UNSUPPORTED_MEDIA_TYPE, "assessment response content-type is not application/json", diag);
    }

    if (!response.ok) {
      const mapped = STATUS_TO_CODE[response.status] ?? ERR.ASSESSMENT_UNAVAILABLE;
      let code = mapped;
      const message = `assessment error (HTTP ${response.status})`;
      try {
        const errBody = JSON.parse(text);
        // The door's own code (error.code, code or detail.code), any case: CLASSIFIER_UNAVAILABLE = mode "model" without a classifier.
        const named = [errBody?.error?.code, errBody?.code, errBody?.detail?.code].find((v) => typeof v === "string");
        if (named && Object.values(ERR).includes(named.toUpperCase())) code = named.toUpperCase();
      } catch {
        // Short message, no raw upstream body in diagnostics (spec 12).
      }
      if (response.status === 429) {
        const ra = response.headers?.get?.("retry-after");
        if (ra) diag.retryAfter = ra;
      }
      return this.fail(code, message, diag, { retriable: !NO_RETRY.has(code) });
    }

    let doc;
    try {
      doc = JSON.parse(text);
    } catch {
      return this.fail(ERR.INVALID_REQUEST, "assessment response is not valid JSON", diag);
    }

    if (!validateAssessmentDocument(doc).ok) {
      return this.fail(ERR.INVALID_ASSESSMENT, "assessment document failed validation", diag);
    }
    return { ok: true, doc, cached: false, diagnostics: diag };
  }

  bumpError(code) {
    this.stats.errors[code] = (this.stats.errors[code] ?? 0) + 1;
  }

  fail(code, message, diag, extra) {
    this.bumpError(code);
    return { ok: false, degraded: true, code, message, diagnostics: diag, ...(extra ?? {}) };
  }
}

// Allowlisted context fields with hard bounds (spec 7.1). Unknown keys dropped.
export function sanitizeContext(ctx) {
  if (!ctx || typeof ctx !== "object" || Array.isArray(ctx)) return null;
  const out = {};
  const str = (v, max) => (typeof v === "string" ? v.slice(0, max) : undefined);
  const s = str(ctx.repository_summary, MAX_CONTEXT_FIELDS.repository_summary);
  if (s) out.repository_summary = s;
  const lang = str(ctx.language, 32);
  if (lang) out.language = lang;
  // E-18: only a count, never names or content; bounds match the door (0..100000, omitted when 0).
  if (Number.isInteger(ctx.affected_files) && ctx.affected_files > 0) out.affected_files = Math.min(ctx.affected_files, 100000);
  if (Number.isInteger(ctx.changed_lines) && ctx.changed_lines >= 0) out.changed_lines = ctx.changed_lines;
  if (typeof ctx.tests_available === "boolean") out.tests_available = ctx.tests_available;
  if (typeof ctx.production_critical === "boolean") out.production_critical = ctx.production_critical;
  // P4-1: only the fact that images exist; never their names or bytes.
  if (ctx.has_images === true) out.has_images = true;
  // The role selector's inputs, bounded like the door (docs/contract.md): relative paths (at most 200, 300 characters each),
  // booleans as given, and only the readiness gaps the door knows. Absent facts stay absent.
  const paths = sanitizePaths(ctx.paths);
  if (paths) out.paths = paths;
  for (const flag of ["has_tokens", "has_preview", "onbase_red"]) if (typeof ctx[flag] === "boolean") out[flag] = ctx[flag];
  if (Array.isArray(ctx.readiness_gap)) {
    const gaps = READINESS_GAPS.filter((gap) => ctx.readiness_gap.includes(gap));
    if (gaps.length) out.readiness_gap = gaps;
  }
  // The user's answers to the classification questions (kind / writes / difficulty), all three or nothing.
  const cls = ctx.classification;
  if (cls && typeof cls === "object" && TASK_KINDS.includes(cls.kind) && typeof cls.writes === "boolean" && TASK_DIFFICULTIES.includes(cls.difficulty)) {
    out.classification = { kind: cls.kind, writes: cls.writes, difficulty: cls.difficulty };
  }
  // The user's free-text answers to the classification questions (read by the classifier model, never by words here): at most
  // 3, one per field, the answer clipped; `value` is the canonical value of an offered option, else null.
  if (Array.isArray(ctx.classification_notes)) {
    const seen = new Set();
    const notes = [];
    for (const note of ctx.classification_notes) {
      if (!note || typeof note !== "object" || !CLASSIFICATION_FIELDS.includes(note.field) || seen.has(note.field)) continue;
      const answer = typeof note.answer === "string" ? note.answer.replace(/\s+/g, " ").trim().slice(0, CLASSIFICATION_NOTE_MAX_CHARS) : "";
      if (!answer) continue;
      seen.add(note.field);
      notes.push({ field: note.field, answer, value: isFieldValue(note.field, note.value) ? note.value : null });
    }
    if (notes.length) out.classification_notes = notes.slice(0, CLASSIFICATION_NOTES_MAX);
  }
  // Cheap offline workspace facts (project-facts.js): counts and short enums only.
  const project = sanitizeProject(ctx.project);
  if (project) out.project = project;
  if (Array.isArray(ctx.constraints)) {
    const list = ctx.constraints
      .filter((x) => typeof x === "string")
      .slice(0, MAX_CONTEXT_FIELDS.constraintCount)
      .map((x) => x.slice(0, MAX_CONTEXT_FIELDS.constraintLen));
    if (list.length) out.constraints = list;
  }
  return Object.keys(out).length ? out : null;
}

const READINESS_GAPS = ["no_acceptance", "no_check"];
const MAX_PATHS = 200;
const MAX_PATH_CHARS = 300;
function relativePath(value) {
  if (typeof value !== "string" || !value || value.length > MAX_PATH_CHARS || /[\u0000-\u001f\u007f]/.test(value)) return false;
  if (value.startsWith("/") || value.startsWith("\\") || /^[A-Za-z]:/.test(value)) return false;
  return !value.split(/[\\/]/).some((part) => part === "..");
}
function sanitizePaths(paths) {
  if (!Array.isArray(paths)) return null;
  const list = [];
  for (const value of paths) {
    if (list.length >= MAX_PATHS) break;
    if (relativePath(value) && !list.includes(value)) list.push(value);
  }
  return list.length ? list : null;
}

const FACT_WORD = /^[a-z0-9][a-z0-9+#._-]{0,23}$/;
function sanitizeProject(project) {
  if (!project || typeof project !== "object" || Array.isArray(project)) return null;
  const out = {};
  const count = (value, max) => (Number.isInteger(value) && value >= 0 ? Math.min(value, max) : undefined);
  for (const [key, max] of [["files_total", 10_000_000], ["files_affected", 100_000], ["commits_recent", 1_000_000], ["repo_size_kb", 100_000_000]]) {
    const n = count(project[key], max);
    if (n !== undefined) out[key] = n;
  }
  for (const key of ["languages", "test_harness"]) {
    if (!Array.isArray(project[key])) continue;
    out[key] = project[key].filter((x) => typeof x === "string" && FACT_WORD.test(x)).slice(0, key === "languages" ? 8 : 6);
  }
  if (typeof project.has_ci === "boolean") out.has_ci = project.has_ci;
  return Object.keys(out).length ? out : null;
}

// E-18: number of DISTINCT relative file paths mentioned in the brief that exist inside the workspace.
// Absolute paths, `..` segments and symlinks resolving outside the root are ignored. At most 200 tokens are
// examined. Only the count leaves this function.
export function countAffectedFiles(task, root) {
  return Math.min(affectedPaths(task, root).length, 100000);
}

// The same files, by name (relative, as the brief wrote them): the door's context.paths. Nothing outside the workspace
// and nothing that does not exist is named.
export function affectedPaths(task, root) {
  if (typeof task !== "string" || !task || typeof root !== "string" || !root) return [];
  let realRoot;
  try { realRoot = realpathSync(root); } catch { return []; }
  const tokens = task.match(/(?<![\w.\\/~:-])[\w@.-]+(?:\/[\w@.-]+)*\.[A-Za-z0-9]{1,8}(?![\w/-])/g) ?? [];
  const seen = new Set();
  for (const token of tokens.slice(0, 200)) {
    const rel = token.replace(/^\.\//, "");
    if (seen.has(rel) || rel.split("/").some((part) => part === ".." || part === "." || part === "")) continue;
    try {
      const real = realpathSync(resolve(realRoot, rel));
      const inside = real === realRoot || real.startsWith(realRoot + sep);
      if (inside && statSync(real).isFile()) seen.add(rel);
    } catch { /* missing or unreadable: not counted */ }
  }
  return [...seen];
}

// Token resolution: env name first, then a file (trimmed). Never logged.
export async function readAssessmentConnection(path) {
  const { readFile } = await import("node:fs/promises");
  const { homedir } = await import("node:os");
  const { join } = await import("node:path");
  const connectionPath = path ?? join(homedir(), ".config", "opencode", "fl-orchestrate-assessment.json");
  try {
    const connection = JSON.parse(await readFile(connectionPath, "utf8"));
    if (connection?.version !== 1 || typeof connection.token !== "string" ||
        !/^[\x21-\x7e]{1,1024}$/.test(connection.token)) return null;
    const url = new URL(connection.url);
    const local = ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname);
    if ((url.protocol !== "https:" && !(url.protocol === "http:" && local)) ||
        url.username || url.password || url.search || url.hash ||
        url.pathname !== "/v1/task-assessment") return null;
    const transport = connection.transport;
    if (transport !== undefined && (url.protocol !== "http:" || url.hostname !== "127.0.0.1" ||
        !validAssessmentTransport(transport))) return null;
    let opening;
    return {
      url: url.href,
      getToken: () => connection.token,
      prepare: transport ? () => {
        opening ??= ensureAssessmentTunnel(transport, url.port || "80").finally(() => { opening = undefined; });
        return opening;
      } : undefined,
    };
  } catch {
    return null;
  }
}

export function validAssessmentTransport(transport, platform = process.platform) {
  if (typeof transport?.host !== "string" || !/^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$/.test(transport.host)) return false;
  if (transport.kind === "ssh") return platform !== "win32";
  return transport.kind === "wsl-ssh" && platform === "win32" &&
    typeof transport.distribution === "string" && /^[A-Za-z0-9_.-]{1,80}$/.test(transport.distribution);
}

export async function ensureAssessmentTunnel(transport, port) {
  const { execFile } = await import("node:child_process");
  const { promisify } = await import("node:util");
  const run = promisify(execFile);
  const prefix = ["-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
    "-S", "~/.ssh/fl-assessment-" + port + "-%C"];
  const target = ["--", transport.host];
  const opts = { windowsHide: true, timeout: 12000 };
  const command = transport.kind === "wsl-ssh" ? "wsl.exe" : "ssh";
  const transportPrefix = transport.kind === "wsl-ssh" ? ["-d", transport.distribution, "--", "ssh"] : [];
  try {
    await run(command, [...transportPrefix, ...prefix, "-O", "check", ...target], opts);
  } catch {
    await run(command, [...transportPrefix, ...prefix, "-o", "ExitOnForwardFailure=yes", "-M", "-fNT", "-L",
      "127.0.0.1:" + port + ":127.0.0.1:4100", ...target], opts);
  }
}

export function makeTokenGetter({ tokenEnv, tokenFile }) {
  return async () => {
    if (tokenEnv) {
      const v = process.env[tokenEnv];
      if (v && v.trim()) return v.trim();
    }
    if (tokenFile) {
      try {
        const { readFileSync } = await import("node:fs");
        const { homedir } = await import("node:os");
        let p = tokenFile;
        if (p.startsWith("~")) p = homedir() + p.slice(1);
        const v = readFileSync(p, "utf8");
        if (v.trim()) return v.trim();
      } catch {
        // Fall through: no token.
      }
    }
    return null;
  };
}
