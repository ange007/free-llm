// V2: missing managed agents are a loud setup error (not a late failure), and /fl-run and /fl-resume are registered
// as 2.x commands through ctx.command.transform.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import plugin from "../v2.js";
import { MANAGED_AGENTS, applyManagedAgentsV2, expandCommandTemplate, missingAgentsMessage, missingManagedAgents, staleManagedAgents, v2AgentFields } from "../default-config.js";

const home = mkdtempSync(join(tmpdir(), "fl-v2-agents-"));
const saved = { LOCALAPPDATA: process.env.LOCALAPPDATA, HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE };
process.env.LOCALAPPDATA = home; process.env.HOME = home; process.env.USERPROFILE = home;
const dispose = () => {};
const cleanups = [];

// unit: applyManagedAgentsV2 reports what it could not own
{
  const present = new Set(["fl-coordinator", "fl-reviewer"]);
  const editor = { get: (name) => (present.has(name) ? { name } : undefined), update: (name, change) => { change({ permissions: [] }); } };
  assert.deepEqual(applyManagedAgentsV2(editor), ["fl-planner", "fl-implementer", "fl-test-designer", "fl-qa-explorer"].filter((n) => Object.hasOwn(MANAGED_AGENTS, n)), "the absent managed agents are returned");
  const msg = missingAgentsMessage(["fl-planner"], "gw", { lanes: { "plan-free": { priceClass: "free", toolCall: true } } });
  assert.ok(msg.includes("AGENTS_MISSING") && msg.includes("fl-planner") && msg.includes("opencode.jsonc") && msg.includes("gw/plan-free") && msg.includes("No run was started"), msg);
  assert.equal(expandCommandTemplate("fl-run", "/fl-run --write fix x"), "[FL-ORCHESTRATE v1\nop=run\nargs=--write fix x\n]");
  assert.equal(expandCommandTemplate("fl-resume", "fl-1 approve abc"), "[FL-ORCHESTRATE v1\nop=resume\nrun=fl-1 approve abc\n]");
  assert.equal(expandCommandTemplate("nope", "x"), null);
}

// unit: the final-registry checks
{
  const full = Object.entries(MANAGED_AGENTS).map(([id, m]) => ({ id, ...v2AgentFields(m) }));
  assert.deepEqual(missingManagedAgents(full), []);
  assert.deepEqual(missingManagedAgents(full.filter((a) => a.id !== "fl-planner")), ["fl-planner"]);
  assert.deepEqual(missingManagedAgents(null), [], "an unreadable registry is never 'missing'");
  assert.deepEqual(staleManagedAgents(full), [], "a registry equal to MANAGED_AGENTS is not stale");
  const old = full.map((a) => (a.id === "fl-planner" ? { ...a, system: "old prompt", steps: 3, permissions: [] } : a));
  const stale = staleManagedAgents(old);
  assert.equal(stale.length, 1);
  assert.equal(stale[0].name, "fl-planner");
  assert.ok(stale[0].fields.includes("prompt") && stale[0].fields.includes("steps") && stale[0].fields.some((f) => f.startsWith("tools/permission")), JSON.stringify(stale));
}

// registry: array of ids the FINAL registry holds; undefined = ctx.agent.list is not available; editorAgents = what the transform editor shows
async function setup({ registry, editorAgents = [], commands = true, sessionAgent = null }) {
  mkdirSync(join(home, ".config", "opencode"), { recursive: true });
  writeFileSync(join(home, ".config", "opencode", "capability-snapshot.json"), JSON.stringify({
    schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
    lanes: { plan: { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 } },
  }));
  const seen = { tool: null, commands: [], prompts: [] };
  const ctx = {
    location: { directory: home },
    options: { schemaVersion: 1, enabled: true, generation: { providerId: "gateway", lanes: { plan: "plan" } } },
    model: { list: async () => [], transform: async () => ({ dispose }), reload: async () => {} },
    session: {
      context: async () => [{ id: "user", type: "user", text: "[FL-ORCHESTRATE v1\nop=run\nargs=Inspect README\n]" }, { id: "assistant", type: "assistant", content: [] }],
      prompt: async (input) => { seen.prompts.push(input); return { id: "m1" }; },
      ...(sessionAgent ? { get: async () => ({ data: { agent: sessionAgent } }) } : {}),
    },
    rpc: { register: async () => ({ dispose }) },
    tool: { transform: async (change) => { change({ add: (value) => { seen.tool = value; } }); return { dispose }; }, hook: async () => ({ dispose }) },
    agent: { transform: async (change) => {
      change({ list: () => editorAgents.map((id) => ({ id })), get: (name) => (editorAgents.includes(name) ? { name, permissions: [] } : undefined), update: (name, edit) => edit({ permissions: [] }) });
      return { dispose };
    }, ...(registry ? { list: async () => ({ data: registry.map((id) => ({ id, ...(MANAGED_AGENTS[id] ? v2AgentFields(MANAGED_AGENTS[id]) : {}) })) }) } : {}) },
    ...(commands ? { command: { transform: async (change) => { change({ add: (definition) => seen.commands.push(definition) }); return { dispose }; } } } : {}),
  };
  cleanups.push(await plugin.setup(ctx));
  return seen;
}

try {
  // the transform editor is EMPTY (config-defined agents are not in it) but the final registry has them -> no refusal
  {
    const seen = await setup({ registry: Object.keys(MANAGED_AGENTS), editorAgents: [] });
    const out = await seen.tool.execute({ op: "start" }, { sessionID: "root", messageID: "assistant", agent: "fl-coordinator", signal: new AbortController().signal });
    assert.ok(!out.content.includes("AGENTS_MISSING"), out.content);
  }
  // ctx.agent.list is not available -> never refuse on the editor alone
  {
    const seen = await setup({ registry: undefined, editorAgents: [] });
    const out = await seen.tool.execute({ op: "start" }, { sessionID: "root", messageID: "assistant", agent: "fl-coordinator", signal: new AbortController().signal });
    assert.ok(!out.content.includes("AGENTS_MISSING"), out.content);
  }
  // a managed agent is genuinely missing from the final registry -> a clear refusal naming it and the fix, and no run
  {
    const seen = await setup({ registry: ["fl-coordinator", "fl-planner", "fl-reviewer"], editorAgents: ["fl-coordinator", "fl-planner", "fl-reviewer"] }); // fl-implementer absent
    const out = await seen.tool.execute({ op: "start" }, { sessionID: "root", messageID: "assistant", agent: "fl-coordinator", signal: new AbortController().signal });
    assert.ok(out.content.includes("AGENTS_MISSING") && out.content.includes("fl-implementer") && !out.content.includes("fl-planner,"), out.content);
    assert.ok(out.content.includes("opencode.jsonc") && out.content.includes("No run was started"), "the fix is named");
  }
  // all present -> the tool proceeds to the normal path (assessment is not configured here: a normal report, not AGENTS_MISSING)
  {
    const seen = await setup({ registry: Object.keys(MANAGED_AGENTS) });
    const out = await seen.tool.execute({ op: "start" }, { sessionID: "root", messageID: "assistant", agent: "fl-coordinator", signal: new AbortController().signal });
    assert.ok(!out.content.includes("AGENTS_MISSING"), out.content);
    // commands: /fl-run and /fl-resume are registered and submit the expanded envelope to the session
    assert.deepEqual(seen.commands.map((c) => c.name).sort(), ["fl-problems", "fl-resume", "fl-run"]);
    const run = seen.commands.find((c) => c.name === "fl-run");
    assert.ok(typeof run.description === "string" && run.description.length > 0);
    await run.execute({ sessionID: "ses_1", prompt: { text: "--write fix the parser" }, delivery: "steer" });
    assert.deepEqual(seen.prompts[0], { sessionID: "ses_1", text: "[FL-ORCHESTRATE v1\nop=run\nargs=--write fix the parser\n]", delivery: "steer" });
    await seen.commands.find((c) => c.name === "fl-resume").execute({ sessionID: "ses_1", prompt: { text: "fl-9 deny abc" } });
    assert.equal(seen.prompts[1].text, "[FL-ORCHESTRATE v1\nop=resume\nrun=fl-9 deny abc\n]");
  }
  // /fl-run in a chat whose agent is not fl-coordinator: refused with a clear message, nothing is submitted
  {
    const other = await setup({ registry: Object.keys(MANAGED_AGENTS), sessionAgent: "build" });
    await assert.rejects(() => other.commands.find((c) => c.name === "fl-run").execute({ sessionID: "ses_2", prompt: { text: "fix x" } }), /only works in a chat whose agent is fl-coordinator .this chat uses "build"./);
    await assert.rejects(() => other.commands.find((c) => c.name === "fl-resume").execute({ sessionID: "ses_2", prompt: { text: "fl-9 deny abc" } }), /fl-coordinator/);
    assert.equal(other.prompts.length, 0, "nothing was submitted to the other agent");
    const coordinator = await setup({ registry: Object.keys(MANAGED_AGENTS), sessionAgent: "fl-coordinator" });
    await coordinator.commands.find((c) => c.name === "fl-run").execute({ sessionID: "ses_3", prompt: { text: "fix x" } });
    assert.equal(coordinator.prompts.length, 1, "the coordinator chat is submitted to");
  }
  // a host without ctx.command still works
  {
    const seen = await setup({ registry: Object.keys(MANAGED_AGENTS), commands: false });
    assert.equal(seen.commands.length, 0);
    assert.ok(seen.tool);
  }
  console.log("V2 missing agents are reported and /fl-run, /fl-resume are registered as commands");
} finally {
  for (const cleanup of cleanups) await cleanup?.();
  for (const [key, value] of Object.entries(saved)) { if (value === undefined) delete process.env[key]; else process.env[key] = value; }
  rmSync(home, { recursive: true, force: true });
}
