import { mkdir, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { randomUUID } from "node:crypto";
import { validateCapabilitySnapshot } from "./contracts.js";

const MAX_BYTES = 128 * 1024;

export async function readBoundedJson(response) {
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BYTES) throw new Error("Gateway response exceeds 128 KiB");
      chunks.push(Buffer.from(value));
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

export class GatewayCapabilities {
  // generationAccess: optional async () => ({ baseURL, apiKey }) of the generation provider (P2-11).
  constructor({ assessment, config, fetchImpl = globalThis.fetch, now = Date.now, generationAccess }) {
    this.assessment = assessment;
    this.generationAccess = generationAccess;
    this.fetch = fetchImpl;
    this.now = now;
    const generation = config.generation ?? {};
    const file = process.env[generation.capabilitySnapshotEnv ?? ""] || generation.capabilitySnapshotFile ||
      join(homedir(), ".config", "opencode", "capability-snapshot.json");
    this.file = file.startsWith("~") ? homedir() + file.slice(1) : file;
    this.maxAgeSec = generation.capabilityMaxAgeSec ?? 86400;
    this.value = null;
    this.checkedAt = null;
    this.inflight = null;
    this.status = { source: "unavailable", message: "Gateway capabilities have not been loaded" };
  }

  // No assessment token: a generation key may stand in, but only toward the provider's own origin or loopback, so the key never reaches a foreign host.
  async generationKeyFor(url) {
    const access = await this.generationAccess?.();
    if (!access?.apiKey || !access.baseURL) throw new Error("Assessment credential is unavailable");
    let provider;
    try { provider = new URL(access.baseURL); } catch { throw new Error("Assessment credential is unavailable"); }
    // Loopback only counts when the provider is loopback too: a remote provider's key never goes to a local port.
    const isLoopback = (u) => ["127.0.0.1", "localhost", "[::1]"].includes(u.hostname);
    if (url.origin !== provider.origin && !(isLoopback(url) && isLoopback(provider))) {
      throw new Error("Assessment credential is unavailable; the generation key is not sent to a different origin than the provider");
    }
    return access.apiKey;
  }

  valid(snapshot) {
    return validateCapabilitySnapshot(snapshot, { maxAgeSec: this.maxAgeSec, nowMs: this.now() }).ok;
  }

  cached() {
    try {
      if (statSync(this.file).size > MAX_BYTES) return null;
      const snapshot = JSON.parse(readFileSync(this.file, "utf8"));
      return this.valid(snapshot) ? snapshot : null;
    } catch {
      return null;
    }
  }

  async get() {
    if (this.valid(this.value) && this.checkedAt !== null &&
        this.now() - this.checkedAt < Math.min(300000, this.maxAgeSec * 1000)) return this.value;
    this.inflight ??= this.refresh().finally(() => { this.inflight = null; });
    return this.inflight;
  }

  async refresh() {
    if (!this.value) {
      try {
        const raw = await readFile(this.file, "utf8");
        if (Buffer.byteLength(raw) <= MAX_BYTES) this.value = JSON.parse(raw);
      } catch {}
    }
    try {
      if (!this.assessment) throw new Error("Assessment connection is not configured");
      await this.assessment.prepare?.();
      const url = new URL(this.assessment.url);
      let token = await this.assessment.getToken();
      if (!token) token = await this.generationKeyFor(url);
      url.pathname = "/v1/task-capabilities";
      url.search = "";
      url.hash = "";
      const response = await this.fetch(url, { headers: { Authorization: `Bearer ${token}` },
        redirect: "error", signal: AbortSignal.timeout(6000) });
      if (!response.ok) throw new Error(`Gateway capability endpoint returned HTTP ${response.status}`);
      const snapshot = await readBoundedJson(response);
      if (!this.valid(snapshot)) throw new Error("Gateway returned invalid or stale capabilities");
      this.value = snapshot;
      this.checkedAt = this.now();
      this.status = { source: "gateway", generatedAt: snapshot.generatedAt, message: "Gateway capabilities are current" };
      const temporary = `${this.file}.${process.pid}.${randomUUID()}.tmp`;
      try {
        await mkdir(dirname(this.file), { recursive: true });
        await writeFile(temporary, JSON.stringify(snapshot, null, 2) + "\n", { mode: 0o600, flag: "wx" });
        await rename(temporary, this.file);
      } catch {
        await unlink(temporary).catch(() => {});
        this.status.message += "; disk cache could not be saved";
      }
      return snapshot;
    } catch (error) {
      const usable = this.valid(this.value);
      this.status = { source: usable ? "cache" : "unavailable", generatedAt: usable ? this.value.generatedAt : undefined,
        message: String(error?.message ?? error).slice(0, 200) };
      // Retry failed refreshes on the next request. Expired data never admits a lane.
      return usable ? this.value : null;
    }
  }
}
