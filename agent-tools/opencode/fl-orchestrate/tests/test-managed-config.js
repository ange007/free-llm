// fl-orchestrate tests: the plugin owns its agents and commands at runtime (2.x registry transforms); registration no longer writes them.
import assert from "node:assert/strict";
import { MANAGED_AGENTS, MANAGED_COMMANDS, applyManagedAgentsV2, staleManagedAgents, v2AgentFields } from "../default-config.js";
import { registerConfigText, unregisterConfigText, readConfigText } from "../config-registration.js";
import { parseEnvelope, parsePlainMessage } from "../contracts.js";
import { prompt } from "../prompts.generated.js";

// --- the managed definitions ---
assert.equal(MANAGED_AGENTS["fl-coordinator"].mode, "primary");
for (const name of ["fl-planner", "fl-implementer", "fl-test-designer", "fl-qa-explorer", "fl-reviewer"]) {
  assert.equal(MANAGED_AGENTS[name].mode, "subagent", `${name} is a subagent`);
  assert.equal(MANAGED_AGENTS[name].prompt, undefined, `${name} carries no prompt (an agent prompt replaces the system prompt)`);
}
// The coordinator is given its prompt file's text (what the text says is reviewed in prompts/fl-orchestrate/coordinator.md).
assert.equal(MANAGED_AGENTS["fl-coordinator"].prompt, prompt("coordinator.agent"));
// Agent step budget. Measured 2026-12-12: a read-only stage spent its steps reading and never reached its final
// StageResult, so the run burned its routes on invalid results; a stage that runs out of steps cannot report at all.
// Floor (a ratchet, not a target): the coordinator forwards one tool call and reports, every stage agent reads and
// writes its own result. Cost is bounded by the stage deadline, not by the step count.
assert.equal(MANAGED_AGENTS["fl-coordinator"].steps >= 8, true, "coordinator: enough steps to call the tool and report");
for (const name of ["fl-planner", "fl-implementer", "fl-test-designer", "fl-qa-explorer", "fl-reviewer"]) {
  assert.equal(MANAGED_AGENTS[name].steps >= 16, true, `${name}: enough steps to read, act and return a StageResult`);
}

// --- registration no longer writes agents/commands ---
{
  const text = registerConfigText('{ "plugin": [] }', "/x/plugin");
  const value = readConfigText(text);
  assert.equal(value.agent, undefined, "install writes no agent section");
  assert.equal(value.command, undefined, "install writes no command section");
  assert.equal(value.plugin.length, 1);
  const withOld = '{ "plugin": [], "agent": { "fl-planner": { "prompt": "old" } }, "command": { "fl-run": { "template": "old" } } }';
  const next = registerConfigText(withOld, "/x/plugin");
  assert.equal(readConfigText(next).agent["fl-planner"].prompt, "old", "install leaves existing entries alone");
  const gone = unregisterConfigText(next, "/x/plugin");
  assert.equal(readConfigText(gone).plugin.length, 0, "uninstall removes the plugin entry");
  assert.equal(readConfigText(gone).agent["fl-planner"].prompt, "old", "uninstall leaves fl-* agent entries (documented)");
}

// --- 2.x: agents are edited through ctx.agent.transform (only existing agents) ---
{
  const base = { action: "*", resource: "*", effect: "allow" };
  const agents = new Map([["fl-coordinator", { id: "fl-coordinator", system: "stale", mode: "all", model: { id: "m" } }], ["fl-planner", { id: "fl-planner", system: "stale", permissions: [base] }], ["other", { id: "other", system: "keep" }]]);
  // the host editor's `update` creates a missing agent from its defaults (a visible primary agent with allow-all rules)
  const hostDefault = (id) => ({ id, mode: "primary", hidden: false, permissions: [{ ...base }] });
  let defaultAgent;
  const editor = {
    get: (id) => agents.get(id),
    update: (id, change) => { if (!agents.has(id)) agents.set(id, hostDefault(id)); change(agents.get(id)); },
    default: (id) => { defaultAgent = id; },
  };
  const created = applyManagedAgentsV2(editor, { coordinatorModel: { id: "plan-free", providerID: "gw" } });
  assert.deepEqual(created, ["fl-implementer", "fl-test-designer", "fl-qa-explorer", "fl-reviewer"], "the agents the editor did not have are created");
  assert.equal(defaultAgent, undefined, "the coordinator is NOT made the default agent unless the caller says the plugin is usable");
  applyManagedAgentsV2(editor, { makeDefault: true });
  assert.equal(defaultAgent, "fl-coordinator", "with makeDefault the coordinator is the default agent of a new chat");
  const planner = agents.get("fl-planner").permissions;
  assert.deepEqual(planner[0], base, "2.x keeps the agent's existing rules first");
  assert.ok(planner.length > 1 && planner.slice(1).every((r) => r.effect !== "allow"), "2.x appends only the plugin's narrowing rules, last");
  assert.equal(agents.get("fl-coordinator").system, MANAGED_AGENTS["fl-coordinator"].prompt);
  assert.equal(agents.get("fl-coordinator").mode, "primary");
  assert.deepEqual(agents.get("fl-coordinator").model, { id: "m" }, "2.x keeps the user model (coordinatorModel is only for a created coordinator)");
  assert.equal(agents.get("fl-coordinator").hidden, false);
  assert.equal("system" in agents.get("fl-planner"), false, "2.x stage agent loses its stale prompt");
  assert.equal(agents.get("fl-planner").mode, "subagent");
  assert.equal(agents.get("other").system, "keep");
  for (const name of ["fl-planner", "fl-implementer", "fl-test-designer", "fl-qa-explorer", "fl-reviewer"]) {
    const agent = agents.get(name);
    assert.ok(agent && agent.mode === "subagent" && agent.hidden === true, `${name}: a hidden subagent (not in the agent picker)`);
    assert.equal(agent.model, undefined, `${name}: no model (the run gives each stage its model)`);
  }
  assert.equal(agents.get("fl-reviewer").permissions.at(-1).effect, "deny", "a created stage agent carries the plugin's narrowing rules last");
  // a coordinator the plugin creates gets the free lane it was given
  {
    const fresh = new Map();
    applyManagedAgentsV2({ get: (id) => fresh.get(id), update: (id, change) => { if (!fresh.has(id)) fresh.set(id, hostDefault(id)); change(fresh.get(id)); } }, { coordinatorModel: { id: "plan-free", providerID: "gw" } });
    assert.deepEqual(fresh.get("fl-coordinator").model, { id: "plan-free", providerID: "gw" });
    assert.equal(fresh.get("fl-coordinator").mode, "primary");
    assert.equal(fresh.get("fl-coordinator").system, MANAGED_AGENTS["fl-coordinator"].prompt);
    // a config entry applied afterwards sets only its own fields (model): the plugin's mode/hidden/prompt stay
    fresh.get("fl-planner").model = { id: "lane", providerID: "gw" };
    assert.deepEqual(staleManagedAgents([...fresh.values()]), [], "plugin-created agents plus a config model are not stale");
  }
  // a coordinator that exists without a model gets the free lane; one that has a model keeps it (the user's explicit choice)
  {
    const bare = new Map([["fl-coordinator", { id: "fl-coordinator", permissions: [] }]]);
    applyManagedAgentsV2({ get: (id) => bare.get(id), update: (id, change) => { if (!bare.has(id)) bare.set(id, hostDefault(id)); change(bare.get(id)); } }, { coordinatorModel: { id: "plan-free", providerID: "gw" } });
    assert.deepEqual(bare.get("fl-coordinator").model, { id: "plan-free", providerID: "gw" }, "an existing coordinator without a model is put on the free lane");
    const chosen = new Map([["fl-coordinator", { id: "fl-coordinator", model: { id: "gpt", providerID: "paid" }, permissions: [] }]]);
    applyManagedAgentsV2({ get: (id) => chosen.get(id), update: (id, change) => { if (!chosen.has(id)) chosen.set(id, hostDefault(id)); change(chosen.get(id)); } }, { coordinatorModel: { id: "plan-free", providerID: "gw" } });
    assert.deepEqual(chosen.get("fl-coordinator").model, { id: "gpt", providerID: "paid" }, "an explicit coordinator model is never replaced");
  }
  const own = new Map([["fl-coordinator", { id: "fl-coordinator", permissions: [{ action: "question", resource: "*", effect: "deny" }] }]]);
  applyManagedAgentsV2({ get: (id) => own.get(id), update: (id, change) => { if (!own.has(id)) own.set(id, hostDefault(id)); change(own.get(id)); } });
  assert.ok(!own.get("fl-coordinator").permissions.some((r) => r.action === "question" && r.effect === "allow"), "2.x does not grant `question` over the user's own deny");
  const rules = v2AgentFields(MANAGED_AGENTS["fl-planner"]).permissions;
  assert.ok(rules.some((r) => r.action === "edit" && r.effect === "deny") && rules.some((r) => r.action === "fl_orchestrate" && r.effect === "deny"));
}

// --- the coordinator is an allow-list: every tool denied, then fl_orchestrate and question allowed (last matching rule wins) ---
{
  const rules = v2AgentFields(MANAGED_AGENTS["fl-coordinator"]).permissions;
  const effective = (tool) => rules.filter((r) => r.action === tool || r.action === "*").at(-1)?.effect;
  assert.equal(rules.findIndex((r) => r.action === "*" && r.effect === "deny"), 0, "the wildcard deny comes first");
  for (const tool of ["glob", "grep", "list", "webfetch", "read", "shell"]) assert.equal(effective(tool), "deny", `coordinator: ${tool} denied`);
  for (const tool of ["fl_orchestrate", "question"]) assert.equal(effective(tool), "allow", `coordinator: ${tool} allowed`);
  const planner = v2AgentFields(MANAGED_AGENTS["fl-planner"]).permissions;
  assert.ok(!planner.some((r) => r.action === "*"), "a stage agent is not an allow-list");
}

// --- plain-message parsing ---
{
  assert.deepEqual(parsePlainMessage("fix it"), { op: "run", args: "fix it", task: "fix it", write: false, dry: false, direct: false, plain: true });
  assert.equal(parsePlainMessage("--read look").write, false);
  assert.equal(parsePlainMessage("--dry --read look").dry, true);
  assert.equal(parsePlainMessage("--read --write go").write, true);
  assert.equal(parsePlainMessage("   "), null);
  assert.equal(parsePlainMessage("--read"), null, "flags without a task are no task");
  assert.equal(parsePlainMessage("note --write").write, false, "flags only at the start");
  assert.equal(parsePlainMessage("--write go").write, true, "a typed --write is the only way a plain message writes by itself");
  // --direct: one stage, no assessment (the runner reads this flag)
  assert.equal(parsePlainMessage("fix it").direct, false);
  const direct = parsePlainMessage("--direct what does x do?");
  assert.deepEqual([direct.direct, direct.write, direct.task], [true, false, "what does x do?"]);
  const both = parsePlainMessage("--write --direct add a guard");
  assert.deepEqual([both.direct, both.write, both.task], [true, true, "add a guard"], "--direct and --write combine in any order");
  assert.equal(parsePlainMessage("--direct"), null, "--direct without a task is no task");
  assert.equal(parsePlainMessage("note --direct").direct, false, "flags only at the start");
  const env = parseEnvelope("[FL-ORCHESTRATE v1\nop=run\nargs=--direct --dry look at x\n]");
  assert.deepEqual([env.direct, env.dry, env.task], [true, true, "look at x"], "the /fl-run envelope carries --direct");
  assert.equal(parseEnvelope("[FL-ORCHESTRATE v1\nop=run\nargs=look at x\n]").direct, false);
  assert.match(MANAGED_COMMANDS["fl-run"].description, /--direct/, "/fl-run names the flag");
}

// --- a coordinator prompt that gives the report's Result section as the answer ---
assert.match(MANAGED_AGENTS["fl-coordinator"].prompt, /## Result/);

// --- a later wildcard rule (a config's global permission) makes a managed denial stale ---
{
  const managed = MANAGED_AGENTS["fl-coordinator"];
  const fields = v2AgentFields(managed);
  const agent = { id: "fl-coordinator", system: fields.system, mode: fields.mode, hidden: false, steps: fields.steps, permissions: [...fields.permissions] };
  assert.deepEqual(staleManagedAgents([agent]), [], "the plugin's own rules are not stale");
  const reallowed = { ...agent, permissions: [...agent.permissions, { action: "*", resource: "*", effect: "allow" }] };
  assert.equal(staleManagedAgents([reallowed])[0]?.fields.some((f) => /tools[/]permission/.test(f)), true, "a later action \"*\" allow is the last effective rule");
  const pattern = { ...agent, permissions: [...agent.permissions, { action: "ba*", resource: "*", effect: "allow" }] };
  assert.match(staleManagedAgents([pattern])[0]?.fields.join(";") ?? "", /bash/, "a later action pattern that matches counts too");
  const unrelated = { ...agent, permissions: [...agent.permissions, { action: "web*", resource: "*", effect: "allow" }] };
  assert.deepEqual(staleManagedAgents([unrelated]), [], "a pattern that matches none of the denied actions changes nothing");
}
console.log("all managed config tests passed");
