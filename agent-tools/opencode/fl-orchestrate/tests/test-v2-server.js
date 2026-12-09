import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import plugin from "../v2.js";

const home = mkdtempSync(join(tmpdir(), "fl-v2-server-"));
const oldLocal = process.env.LOCALAPPDATA;
process.env.LOCALAPPDATA = home;
const oldHome = process.env.HOME;
const oldProfile = process.env.USERPROFILE;
process.env.HOME = home;
process.env.USERPROFILE = home;
// OpenCode 2.4 checks every RPC answer against its JSON schema (effect/schema/Json): null, a boolean, a string, a finite
// number, an array or a plain object of those. One undefined field anywhere rejects the whole answer, and the GUI shows
// "Expected JSON value" instead of the settings. Returns the path of the first value that check refuses, or null.
function notJsonAt(value, path = "$") {
  if (value === null || typeof value === "string" || typeof value === "boolean") return null;
  if (typeof value === "number") return Number.isFinite(value) ? null : path;
  if (typeof value !== "object") return path;
  if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i++) { const bad = notJsonAt(value[i], `${path}[${i}]`); if (bad) return bad; }
    return null;
  }
  const proto = Object.getPrototypeOf(value);
  if (proto !== null && proto !== Object.prototype) return path;
  for (const [key, item] of Object.entries(value)) { const bad = notJsonAt(item, `${path}.${key}`); if (bad) return bad; }
  return null;
}
let tool;
let reads = 0;
const dispose = () => {};
let cleanup;
const extraCleanups = [];
let modelTransform;
let rpcHandlers;
let agentTransform;
const hooks = {};
// the agent each fake session runs (its context carries the newest agent-switched message)
const SESSION_AGENTS = { coord: "fl-coordinator", build: "build", child: "fl-planner" };
try {
  mkdirSync(join(home, ".config", "opencode"), { recursive: true });
  writeFileSync(join(home, ".config", "opencode", "capability-snapshot.json"), JSON.stringify({
    schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
    lanes: { discovered: { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 },
      declared: { priceClass: "free", toolCall: true, contextTokens: 64000, outputTokens: 8192 },
      kept: { priceClass: "free", toolCall: true, contextTokens: 64000, outputTokens: 8192 },
      tiny: { priceClass: "free", toolCall: true, contextTokens: 4096, outputTokens: 1024 },
      "acct:model": { priceClass: "free", toolCall: true, contextTokens: 64000, outputTokens: 8192 } },
  }));
  // Match Plugin.Context: the session domain is directly on ctx, and exposes
  // context(), without a nested client or a message.get() API.
  const setupWith = async (options) => {
    let transform;
    const stop = await plugin.setup({ location: { directory: home }, options, model: { list: async () => [], transform: async () => ({ dispose }), reload: async () => {} },
      rpc: { register: async () => ({ dispose }) }, tool: { transform: async () => ({ dispose }), hook: async () => ({ dispose }) },
      agent: { transform: async (change) => { transform = change; return { dispose }; } } });
    extraCleanups.push(stop);
    return transform;
  };
  cleanup = await plugin.setup({
    location: { directory: home }, options: { schemaVersion: 1, enabled: true, generation: { providerId: "gateway", lanes: { discovered: "discovered", declared: "declared", kept: "kept", tiny: "tiny", pub: "acct:model" } } },
    model: { list: async () => [], transform: async (change) => { modelTransform = change; return { dispose }; }, reload: async () => {} },
    session: { context: async ({ sessionID } = {}) => {
      reads++;
      if (sessionID in SESSION_AGENTS) return [{ id: "sw", type: "agent-switched", agent: SESSION_AGENTS[sessionID] }];
      return [
        { id: "user", type: "user", text: "[FL-ORCHESTRATE v1\nop=run\nargs=Inspect README\n]" },
        { id: "assistant", type: "assistant", content: [] },
      ];
    } },
    rpc: { register: async (_definition, handlers) => { rpcHandlers = handlers; return { dispose }; } },
    tool: {
      transform: async (change) => { change({ add: (value) => { tool = value; } }); return { dispose }; },
      hook: async (name, handler) => { hooks[name] = handler; return { dispose }; },
    },
    agent: { transform: async (change) => { agentTransform = change; return { dispose }; } },
  });
  const created = new Map();
  modelTransform({
    list: () => [{ id: "existing", modelID: "existing", providerID: "gateway", capabilities: { tools: true },
      limit: { context: 32000, output: 4096 }, settings: {} },
      { id: "declared", modelID: "declared", providerID: "gateway", capabilities: { tools: true }, settings: {} },
      { id: "kept", modelID: "kept", providerID: "gateway", capabilities: { tools: true }, limit: { context: 20000, output: 3000 }, settings: {} }],
    get: (provider, id) => ["existing", "declared", "kept"].includes(id) ? {} : undefined,
    update: (provider, id, change) => { const model = {}; change(model); created.set(id, model); },
  });
  assert.equal(created.get("discovered").modelID, "discovered", "discovered aliases register through the native model transform");
  assert.deepEqual(created.get("declared").limit, { context: 64000, output: 8192 }, "user-declared lane without limit gets the card limit");
  assert.equal(created.has("kept"), false, "a user-declared limit is left untouched");
  assert.equal(created.has("tiny"), false, "below-floor lane is not registered");
  assert.equal(created.has("acct:model"), false, "public names are not registered");
  const result = await tool.execute({ op: "start" }, { sessionID: "root", messageID: "assistant", agent: "fl-coordinator", signal: new AbortController().signal });
  assert.equal(tool.options.codemode, false, "coordinator entry must be callable directly by gateway models");
  assert.ok(reads > 0, result.content);
  assert.ok(result.content.includes("assessment"));
  assert.ok(!result.content.includes("OUT_OF_SCOPE"));
  // The GUI consent RPC is registered and refuses an unknown run/nonce without dispatching anything.
  assert.equal(typeof rpcHandlers.approveEscalation, "function");
  assert.equal(typeof rpcHandlers.denyEscalation, "function");
  assert.equal((await rpcHandlers.approveEscalation({ runId: "fl-none", stageId: "s1", nonce: "0000000000000000" })).ok, false);
  assert.equal((await rpcHandlers.denyEscalation({ runId: "fl-none", stageId: "s1", nonce: "0000000000000000" })).ok, false);
  // Every settings-panel answer is a JSON value OpenCode accepts: the lanes' cards carry fields a gateway may leave unset.
  const settings = await rpcHandlers.get({});
  assert.equal(settings.ok, true, settings.error);
  assert.ok(Object.keys(settings.effective.gatewayLanes).length > 0, "the fixture lanes reach the settings answer");
  for (const [name, answer] of [["get", settings], ["runs", await rpcHandlers.runs({})], ["problems", await rpcHandlers.problems({})]]) {
    assert.equal(notJsonAt(answer), null, `settings RPC ${name} answers a value OpenCode's JSON check refuses`);
  }
  // execute.before: the coordinator may call only fl_orchestrate and question, whatever the config's global permission says
  const call = (tool, sessionID) => hooks["execute.before"]({ tool, sessionID, input: { command: "ls" } });
  await assert.rejects(call("bash", "coord"), /fl-coordinator agent may only call fl_orchestrate and question/, "a coordinator session's bash call is refused");
  await assert.rejects(call("shell", "coord"), /refused/, "the 2.x shell tool too");
  await assert.rejects(call("read", "coord"), /refused/, "any other tool too");
  await call("fl_orchestrate", "coord");
  await call("question", "coord");
  await call("bash", "build");
  await call("bash", "child");
  await call("bash", "unknown-session");
  await call("read", undefined);
  // the default agent only when the plugin is usable
  const defaultsFor = (change) => { const seen = []; const agents = new Map(); change({ get: (id) => agents.get(id), update: (id, fn) => { if (!agents.has(id)) agents.set(id, { id, permissions: [] }); fn(agents.get(id)); }, default: (id) => seen.push(id) }); return seen; };
  assert.deepEqual(defaultsFor(agentTransform), ["fl-coordinator"], "a valid, enabled config makes the coordinator the default agent");
  const off = await setupWith({ schemaVersion: 1, enabled: false });
  assert.deepEqual(defaultsFor(off), [], "enabled: false leaves the default agent alone");
  const bad = await setupWith({ schemaVersion: 1, mystery: true });
  assert.deepEqual(defaultsFor(bad), [], "an invalid config leaves the default agent alone");
  console.log("V2 native server context reaches assessment without a nested SDK client");
} finally {
  await cleanup?.();
  for (const stop of extraCleanups) await stop?.();
  if (oldLocal === undefined) delete process.env.LOCALAPPDATA; else process.env.LOCALAPPDATA = oldLocal;
  if (oldHome === undefined) delete process.env.HOME; else process.env.HOME = oldHome;
  if (oldProfile === undefined) delete process.env.USERPROFILE; else process.env.USERPROFILE = oldProfile;
  rmSync(home, { recursive: true, force: true });
}
