import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { GatewayCapabilities } from "../capabilities.js";

const root = await mkdtemp(join(tmpdir(), "fl-capabilities-"));
let now = Date.now();
let calls = 0;
let fail = false;
const snapshot = () => ({ schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date(now).toISOString(),
  lanes: { code: { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 } } });
const file = join(root, "capabilities.json");
const options = { config: { generation: { capabilitySnapshotFile: file, capabilityMaxAgeSec: 600 } },
  assessment: { url: "http://127.0.0.1:4100/v1/task-assessment", getToken: () => "fixture" }, now: () => now,
  fetchImpl: async (url, init) => {
    calls++;
    assert.equal(url.pathname, "/v1/task-capabilities");
    assert.equal(init.redirect, "error");
    assert.equal(init.headers.Authorization, "Bearer fixture");
    if (fail) return new Response("unavailable", { status: 503 });
    return Response.json(snapshot());
  } };
try {
  const gateway = new GatewayCapabilities(options);
  const [a, b] = await Promise.all([gateway.get(), gateway.get()]);
  assert.deepEqual(a, b);
  assert.equal(calls, 1);
  assert.equal(JSON.parse(await readFile(file, "utf8")).lanes.code.priceClass, "free");
  assert.equal(new GatewayCapabilities(options).cached().lanes.code.priceClass, "free");
  await gateway.get();
  assert.equal(calls, 1);
  now += 300001;
  await gateway.get();
  assert.equal(calls, 2);
  fail = true;
  const restarted = new GatewayCapabilities(options);
  assert.ok(await restarted.get());
  assert.equal(restarted.status.source, "cache");
  now += 600001;
  assert.equal(new GatewayCapabilities(options).cached(), null);
  assert.equal(await restarted.get(), null);
  assert.equal(restarted.status.source, "unavailable");
  const oversized = new GatewayCapabilities({ ...options, fetchImpl: async () => new Response("x".repeat(128 * 1024 + 1)) });
  assert.equal(await oversized.get(), null);
  assert.match(oversized.status.message, /128 KiB/);
  // P2-11: a generation key is the credential when no assessment token exists
  const sent = []; let n = 0;
  const viaKey = (assessmentUrl, baseURL, token = null) => new GatewayCapabilities({
    config: { generation: { capabilitySnapshotFile: join(root, `key${n++}.json`), capabilityMaxAgeSec: 600 } },
    assessment: { url: assessmentUrl, getToken: () => token }, now: () => now,
    generationAccess: async () => ({ baseURL, apiKey: "gen-key" }),
    fetchImpl: async (url, init) => { sent.push(`${url.origin} ${init.headers.Authorization}`); return Response.json(snapshot()); } });
  // loopback assessment + REMOTE provider: the key must not go to a local port (L4)
  const loopRemote = viaKey("http://127.0.0.1:4100/v1/task-assessment", "https://gw.example/v1");
  assert.equal(await loopRemote.get(), null);
  assert.match(loopRemote.status.message, /different origin/);
  assert.ok(await viaKey("http://127.0.0.1:4100/v1/task-assessment", "http://localhost:4000/v1").get());
  assert.ok(await viaKey("https://gw.example:4100/v1/task-assessment", "https://gw.example:4100/v1").get());
  const foreign = viaKey("https://evil.example/v1/task-assessment", "https://gw.example/v1");
  assert.equal(await foreign.get(), null);
  assert.match(foreign.status.message, /different origin/);
  assert.ok(await viaKey("https://evil.example/v1/task-assessment", "https://gw.example/v1", "assess-tok").get());
  assert.deepEqual(sent, ["http://127.0.0.1:4100 Bearer gen-key", "https://gw.example:4100 Bearer gen-key",
    "https://evil.example Bearer assess-tok"]);
  console.log("automatic discovery, single-flight, cache persistence, refresh, stale refusal and response bounds passed");
} finally {
  await rm(root, { recursive: true, force: true });
}
