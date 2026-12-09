import { laneBand } from "./contracts.js";
import { PERMISSION_ALIASES } from "./roles.js";

export const DEFAULT_OPTIONS = {
  schemaVersion: 1, enabled: true,
  assessment: { mode: "model" },
  generation: { providerId: "free-llm", lanes: {} },
};

export const MANAGED_AGENTS = {
  "fl-coordinator": {
    description: "Managed orchestration entry: any message starts a run; /fl-resume continues one", steps: 6, mode: "primary",
    prompt: "Decide the action from the conversation context, then call fl_orchestrate at most once per user message. Call op=start when the user's message contains a new actionable task, or when it is a bare confirmation or continuation (in any language) of a task already stated or proposed in this conversation — in that case pass the actual task via the task argument, grounded in what the user asked or confirmed, never invented; the report shows both the user's message and the task that ran. A bare message with no task in the context, a question to you, or small talk starts no run: answer from the conversation context, and if the user wants to continue an earlier run, give the exact /fl-resume <id> command from its report (never invent an id). Use op=resume only when the message is a /fl-resume command envelope; use op=problems only when the message is a /fl-problems command envelope and relay the list it returns briefly (the most frequent problems and their proposals). The tool reads the task, mode flags and run ID from the user's own message; never pass them as arguments (the bare-confirmation task argument is the only exception). Report the tool result accurately, in the language the user used in their message; code, comments and artifacts remain in English by default. When the report has a `## Result` section, that section is the answer to the user's question: give it to the user as the answer, in the user's language, and add the run state in one line (not the whole status table). When the report has a `## Problems noticed` section, relay it briefly after that: one line per problem with its proposal. Do not perform the task yourself. When a run report contains a line that starts with `/fl-resume`, give the user that exact command line unchanged (the full run id, never shortened or invented, and the approve/deny lines with their nonce as printed): the user types it themselves. A `/fl-resume` typed without an id resumes the only resumable run or lists the runs with their exact commands; relay that list as it is. Never ask for, switch to, or recommend a paid or different model; model choice belongs to the orchestrator and the user. If the task needs something you cannot do with your tools or context (such as images, a larger context, or a missing capability), state that as a fact in your result and stop without working around it. Never approve or answer permission prompts on the user's behalf. Call the orchestration tool exactly once as instructed and never pass an approval, consent or nonce as a tool argument; approvals come only from the user's own `/fl-resume` message. When the tool report says AWAITING_ANSWER, call the native `question` tool exactly once with the JSON `questions` array that the report lists (unchanged), then call fl_orchestrate once with op=\"answer\" and the runId from the report. Never pass the answers as tool arguments: the plugin reads them from the question tool result. If the question was dismissed, tell the user they can answer by typing a plain message. An answer never approves or denies anything paid.",
    // Allow-list: every tool is denied ("*" first), then the two it needs are allowed (v2AgentFields keeps that order).
    tools: { "*": false, read: false, bash: false, task: false, write: false, edit: false, apply_patch: false, fl_orchestrate: true, question: true },
  },
  // The stage agents are only started by the run (with an explicit model per stage): hidden from the agent picker and @-mentions.
  "fl-planner": {
    description: "Managed planning and research", steps: 8, mode: "subagent", hidden: true,
    permission: { edit: "deny", bash: "deny", task: "deny" },
    tools: { write: false, edit: false, apply_patch: false, bash: false, task: false, fl_orchestrate: false },
  },
  "fl-implementer": {
    description: "Managed implementation with native OpenCode permissions", steps: 16, mode: "subagent", hidden: true,
    permission: { task: "deny" }, tools: { task: false, fl_orchestrate: false },
  },
  "fl-test-designer": {
    description: "Managed test design: writes test files only, from the acceptance and the plan", steps: 12, mode: "subagent", hidden: true,
    permission: { bash: "deny", task: "deny" },
    tools: { task: false, bash: false, fl_orchestrate: false },
  },
  // The qa-explorer reads code and drives the browser MCP tools (they are not denied here): no edit, no shell, no subagent.
  "fl-qa-explorer": {
    description: "Managed QA walk-through: drives the application in a browser, reads code, never writes", steps: 24, mode: "subagent", hidden: true,
    permission: { edit: "deny", bash: "deny", task: "deny" },
    tools: { write: false, edit: false, apply_patch: false, bash: false, task: false, fl_orchestrate: false },
  },
  "fl-reviewer": {
    description: "Managed verification and independent review", steps: 12, mode: "subagent", hidden: true,
    permission: { bash: "ask", edit: "deny", task: "deny" },
    tools: { write: false, edit: false, apply_patch: false, task: false, fl_orchestrate: false },
  },
};

export const MANAGED_COMMANDS = {
  "fl-run": { description: "Run a managed task (read-only by default; --read is accepted); use --write to edit project files, --dry to only show the plan (stages, candidate lanes, consent points, limits) without running anything, --direct to run the task as one stage with no assessment, no questions, no plan and no research scouts (a researcher; with --write an implementer plus the usual tester and reviewer)", agent: "fl-coordinator",
    template: "[FL-ORCHESTRATE v1\nop=run\nargs={{args}}\n]" },
  "fl-problems": { description: "Show the problems journal of this workspace: the problems the orchestrator and its stages met (did not start, did not recover, limits, refused commands, missing access, gateway errors) with counts and proposals. /fl-problems [N] shows the top N (default 10)", agent: "fl-coordinator",
    template: "[FL-ORCHESTRATE v1\nop=problems\nargs={{args}}\n]" },
  "fl-resume": { description: "Continue or recover a managed run in this chat. /fl-resume alone continues the only resumable run, or lists the resumable runs with the exact command for each; /fl-resume <run-id> continues that run (a unique prefix of at least 6 characters of the id also works). /fl-resume <run-id> approve <nonce> or deny <nonce> answers a paid-escalation request: approve and deny always need the run id and the nonce, both are in the run report", agent: "fl-coordinator",
    template: "[FL-ORCHESTRATE v1\nop=resume\nrun={{args}}\n]" },
};

// The coordinator only forwards the user's message to fl_orchestrate, so it must run on a GUARANTEED-FREE lane (its own
// tokens are outside every paid limit). Default: `plan-free` when the capability snapshot lists it, else the first card
// whose band is free and that supports tool calls; without a snapshot the conventional name `plan-free`.
export function defaultCoordinatorLane(snapshot) {
  const cards = snapshot && typeof snapshot.lanes === "object" && snapshot.lanes ? snapshot.lanes : null;
  if (!cards || Object.hasOwn(cards, "plan-free")) return "plan-free";
  for (const [name, card] of Object.entries(cards)) {
    if (laneBand(card) === "free" && card?.toolCall === true) return name;
  }
  return "plan-free";
}

// OpenCode 2.x has no `config` hook; agents live in the core registry and are edited through `ctx.agent.transform`.
// This maps a MANAGED_AGENTS entry to the 2.x Agent.Info fields the plugin owns (prompt -> system, tools/permission ->
// permissions rules). Model/temperature/other fields of an existing agent are left as the user set them.
export function v2AgentFields(managed) {
  const rules = [];
  for (const [tool, enabled] of Object.entries(managed.tools ?? {})) if (enabled === false) rules.push({ action: tool, resource: "*", effect: "deny" });
  // An allow-list agent (`"*": false`, the coordinator) gets an allow rule for each tool it keeps, after the denies (the last
  // matching rule wins), so the model is not even offered the others. Otherwise only `question` is granted explicitly.
  const allowList = managed.tools?.["*"] === false;
  for (const [tool, enabled] of Object.entries(managed.tools ?? {})) {
    if (enabled === true && (allowList || tool === "question")) rules.push({ action: tool, resource: "*", effect: "allow" });
  }
  for (const [action, effect] of Object.entries(managed.permission ?? {})) if (typeof effect === "string") rules.push({ action, resource: "*", effect });
  // 2.x names the shell/subagent/patch permissions differently: emit the 2.x name right after each 1.x one.
  const aliased = rules.flatMap((rule) => (Object.hasOwn(PERMISSION_ALIASES, rule.action) ? [rule, { ...rule, action: PERMISSION_ALIASES[rule.action] }] : [rule]));
  rules.splice(0, rules.length, ...aliased);
  return { description: managed.description, mode: managed.mode, hidden: managed.hidden === true, steps: managed.steps, system: managed.prompt, permissions: rules };
}

// Owns the fl-* agents in the 2.x registry. The plugin transform runs BEFORE the config-defined agents are applied, and
// the config applies only the fields an entry sets (an opencode.jsonc entry `{ model }` keeps the plugin's mode, hidden,
// prompt and permissions). An agent the editor does not have yet is created (`update` creates it from the host's
// defaults; the model is optional): without this, a config entry alone created it as a visible primary agent with no
// prompt. `coordinatorModel` ({ id, providerID }) is set only on a coordinator the plugin creates, never over a model.
// The coordinator becomes the default agent of a new chat; a `default_agent` in opencode.jsonc is applied later and wins.
// The coordinator is made the default only with `makeDefault: true` (the caller sets it when the plugin is usable: a valid
// config that is not disabled); otherwise a new chat keeps the host's own default agent instead of a coordinator that refuses.
// Returns the names of the agents this call created.
export function applyManagedAgentsV2(editor, { coordinatorModel = null, makeDefault = false } = {}) {
  const created = [];
  for (const [name, managed] of Object.entries(MANAGED_AGENTS)) {
    const existed = Boolean(editor.get(name));
    if (!existed) created.push(name);
    const fields = v2AgentFields(managed);
    editor.update(name, (agent) => {
      if (!existed && name === "fl-coordinator" && coordinatorModel && !agent.model) agent.model = { ...coordinatorModel };
      for (const [key, value] of Object.entries(fields)) {
        if (key === "permissions") continue;
        if (value === undefined) delete agent[key]; else agent[key] = value;
      }
      // Appended, not replaced: the agent's own and the host's base rules stay, and the plugin's narrowing rules come
      // last (the last matching rule wins), so a managed agent is never given more than its existing rules allow.
      const existing = Array.isArray(agent.permissions) ? agent.permissions : [];
      // The one grant (`question` for the coordinator) is not added over the user's own deny of that action.
      const denied = new Set(existing.filter((r) => r?.effect === "deny").map((r) => r.action));
      agent.permissions = [...existing, ...fields.permissions.filter((r) => r.effect !== "allow" || !denied.has(r.action))];
    });
  }
  if (makeDefault && typeof editor.default === "function") editor.default("fl-coordinator");
  return created;
}

// What to tell the user (log + the tool result) when managed agents are missing from the 2.x registry.
export function missingAgentsMessage(missing, providerId = DEFAULT_OPTIONS.generation.providerId, snapshot = null) {
  const model = `${providerId || DEFAULT_OPTIONS.generation.providerId}/${defaultCoordinatorLane(snapshot)}`;
  const snippet = JSON.stringify({ agent: Object.fromEntries(missing.map((name) => [name, { model }])) });
  return `FL-ORCHESTRATE AGENTS_MISSING: the managed agent(s) ${missing.join(", ")} are not registered in OpenCode 2.x (the plugin creates them at startup; an opencode.jsonc entry with "disable": true or a failed agent registration removes them). Remove any "disable" for them, or add ${snippet} to opencode.jsonc (any free lane works as the model; the plugin then owns the prompt, tools and permissions), and restart OpenCode. No run was started.`;
}

// The FINAL registry (what ctx.agent.list() returns at run time) is the only place the config-defined agents are visible:
// the transform editor of ctx.agent.transform runs on a registry without them and the config is applied after it. So
// existence is judged on this list, never on the editor. A list that cannot be read (API missing or failing) is null.
export function registryAgentList(result) {
  const list = Array.isArray(result) ? result : Array.isArray(result?.data) ? result.data : null;
  return list ? list.filter((agent) => agent && typeof agent.id === "string") : null;
}

export function missingManagedAgents(list) {
  if (!Array.isArray(list)) return [];
  const ids = new Set(list.map((agent) => agent.id));
  return Object.keys(MANAGED_AGENTS).filter((name) => !ids.has(name));
}

// Fields of a registry agent that differ from MANAGED_AGENTS (prompt, mode, steps, tool/permission denials). A config-defined
// agent overrides the plugin's transform edits on 2.x, so a stale copy in opencode.jsonc is what actually runs.
export function staleAgentFields(agent, managed) {
  if (!agent || !managed) return [];
  const fields = v2AgentFields(managed);
  const stale = [];
  if (agent.system !== fields.system) stale.push("prompt");
  if (agent.mode !== fields.mode) stale.push("mode");
  if ((agent.hidden === true) !== fields.hidden) stale.push("hidden");
  if (agent.steps !== fields.steps) stale.push("steps");
  const rules = Array.isArray(agent.permissions) ? agent.permissions : [];
  // A 1.x name and its 2.x alias are the same permission (OpenCode may have normalized a config-defined agent either way).
  const same = (action) => {
    const names = new Set([action, PERMISSION_ALIASES[action]]);
    for (const [legacy, current] of Object.entries(PERMISSION_ALIASES)) if (current === action) names.add(legacy);
    return names;
  };
  // A rule whose action is "*" or a pattern ("sh*") also covers the action: OpenCode appends the config's global
  // `permission` rules after the agent's own, so a later `{ action: "*", effect: "allow" }` is the last effective rule.
  const covers = (names, ruleAction) => {
    if (typeof ruleAction !== "string") return false;
    if (names.has(ruleAction)) return true;
    if (!ruleAction.includes("*")) return false;
    const re = new RegExp(`^${ruleAction.split("*").map((p) => p.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*")}$`);
    return [...names].some((name) => typeof name === "string" && re.test(name));
  };
  const last = (action) => { const names = same(action); return rules.filter((r) => covers(names, r?.action) && r?.resource === "*").at(-1)?.effect; };
  const wrong = new Set();
  for (const rule of fields.permissions) if (rule.effect !== "allow" && last(rule.action) !== rule.effect) wrong.add(rule.action);
  if (wrong.size) stale.push(`tools/permission (${[...wrong].join(", ")})`);
  return stale;
}

export function staleManagedAgents(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const agent of list) {
    const managed = MANAGED_AGENTS[agent.id];
    const fields = managed ? staleAgentFields(agent, managed) : [];
    if (fields.length) out.push({ name: agent.id, fields });
  }
  return out;
}

export function staleAgentsMessage(stale) {
  const names = stale.map((s) => `${s.name} [${s.fields.join("; ")}]`).join(", ");
  return `FL-ORCHESTRATE AGENTS_STALE: on OpenCode 2.x the fl-* agents defined in opencode.jsonc override the plugin, so these run with an outdated definition: ${names}. The run still works (the fl_orchestrate tool call is instructed by the tool itself) but the stale prompt/tool settings are used. Fix: in opencode.jsonc replace the prompt, mode, hidden, steps and tools/permission of these agents with the current MANAGED_AGENTS values (keep your own model and temperature), or delete the agent entries except model/temperature, and restart OpenCode.`;
}

// A command template with {{args}} filled. A leading "/<name>" typed with the arguments is dropped.
export function expandCommandTemplate(name, text) {
  const managed = MANAGED_COMMANDS[name];
  if (!managed) return null;
  const args = String(text ?? "").replace(new RegExp("^ */" + name + "( +|$)"), "");
  return managed.template.replaceAll("{{args}}", args);
}
