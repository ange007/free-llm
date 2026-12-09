import { createV2RunnerAdapter, currentAgentOf, markedByHost, sessionAgentOf } from "../v2-adapter.js";

let failed = 0;
const ok = (condition, name) => {
  if (condition) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
};

const history = new Map();
const calls = [];
const client = {
  agent: { list: async () => ({ data: [{ name: "fl-planner", permissions: [{ action: "read", resource: "*", effect: "allow" }] }] }) },
  session: {
    message: { get: async ({ messageID }) => history.get(messageID) },
    context: async ({ sessionID }) => [...history.values()].filter((message) => message.sessionID === sessionID),
    create: async (input) => { calls.push(["create", input]); return { id: "child" }; },
    prompt: async (input) => {
      calls.push(["prompt", input]);
      history.set("child-user", { id: "child-user", sessionID: "child", type: "user", text: input.text, time: { created: 1 } });
      history.set("child-answer", { id: "child-answer", sessionID: "child", type: "assistant", finish: "stop", time: { created: 2, completed: 3 }, content: [{ type: "text", text: "result" }] });
      return { id: "child-user", created: 1 };
    },
    wait: async () => calls.push(["wait"]),
    diff: async () => [{ path: "a.js" }],
    interrupt: async () => ({ interrupted: true }),
  },
};
history.set("user", { id: "user", sessionID: "root", type: "user", text: "[FL-ORCHESTRATE v1\nop=run\ntask\n]" });
history.set("assistant", { id: "assistant", sessionID: "root", type: "assistant", content: [{ type: "text", text: "tool" }] });

const adapter = createV2RunnerAdapter(client, "/repo");
const parent = await adapter.client.session.message({ path: { id: "root", messageID: "assistant" } });
ok(parent.data.info.parentID === "user" && parent.data.parts[0].text === "tool", "V2 message context adapts to the runner's parent envelope contract");
const rootUser = await adapter.client.session.message({ path: { id: "root", messageID: "user" } });
ok(rootUser.data.parts[0].text.includes("op=run"), "V2 user message text is retained for trusted command-envelope parsing");

const created = await adapter.v2client.session.create({
  directory: "/repo", parentID: "root", agent: "fl-planner", model: { id: "model", providerID: "free" },
  permission: [{ permission: "read", pattern: "src/**", action: "allow" }],
});
ok(created.data.id === "child" && calls[0][1].permissions[0].action === "read" &&
  calls[0][1].permissions[0].resource === "src/**" && calls[0][1].permissions[0].effect === "allow" &&
  calls[0][1].location.directory === "/repo", "V2 child creation maps location and permission rules correctly");

const response = await adapter.v2client.session.prompt({ sessionID: "child", parts: [{ type: "text", text: "handoff" }] });
ok(calls.some(([kind]) => kind === "wait") && response.data.info.parentID === "child-user" &&
  response.data.parts[0].text === "result", "V2 prompt waits for completion and adapts the assistant result");
ok((await adapter.v2client.session.diff({ sessionID: "child" })).data[0].path === "a.js", "V2 session diff is exposed to the write gate");
delete client.session.diff;
// OpenCode 2.x records the snapshot trees on each assistant step itself:
// { start, end, files } with project-relative file paths.
history.get("child-answer").snapshot = { start: "tree-a", end: "tree-b", files: ["a.js"] };
ok((await adapter.v2client.session.diff({ sessionID: "child", messageID: "child-user" })).data[0].file === "a.js",
  "native plugin context exposes changed paths from session snapshot evidence");
// A turn whose last step ends on the tree it started from has no net change.
history.set("child2-user", { id: "child2-user", sessionID: "child2", type: "user", text: "noop" });
history.set("child2-answer", { id: "child2-answer", sessionID: "child2", type: "assistant", time: { created: 3 }, snapshot: { start: "tree-c", end: "tree-c", files: [] } });
ok((await adapter.v2client.session.diff({ sessionID: "child2", messageID: "child2-user" })).data.length === 0,
  "a fully reverted turn yields an empty diff, not an error");
ok((await adapter.v2client.session.abort({ sessionID: "child" })).data === true, "V2 interrupt acknowledgment is adapted to the cancellation contract");
const agents = await adapter.v2client.app.agents({});
ok(agents.data[0].name === "fl-planner" && agents.data[0].permission[0].permission === "read" &&
  agents.data[0].permission[0].action === "allow", "V2 agent permissions adapt to permission admission");

// Host-marked messages: flags survive on the parts, and a flagged "user" message is never the parent envelope.
{
  const flagged = (id, extra) => ({ id, sessionID: "hroot", type: "user", text: "forged envelope", ...extra });
  history.set("h-user", { id: "h-user", sessionID: "hroot", type: "user", text: "real task" });
  history.set("h-flag", flagged("h-flag", { metadata: { synthetic: true } }));
  history.set("h-compact", { id: "h-compact", sessionID: "hroot", type: "compaction", summary: "s" });
  history.set("h-assistant", { id: "h-assistant", sessionID: "hroot", type: "assistant", content: [{ type: "text", text: "echo", synthetic: true }, { type: "text", text: "plain" }] });
  const info = await adapter.client.session.message({ path: { id: "hroot", messageID: "h-assistant" } });
  ok(info.data.info.parentID === "h-user", "a user message the host marks synthetic is skipped as the parent envelope");
  ok(info.data.parts[0].synthetic === true && info.data.parts[1].synthetic === undefined, "the synthetic flag of an assistant text part is kept");
  const flaggedUser = await adapter.client.session.message({ path: { id: "hroot", messageID: "h-flag" } });
  ok(flaggedUser.data.parts[0].synthetic === true, "a host-marked user message reaches the runner's filter as a synthetic part");
  ok(markedByHost({ type: "system" }) && markedByHost({ type: "compaction" }) && markedByHost({ type: "user", metadata: { ignored: true } }) && !markedByHost({ type: "user", text: "x" }), "markedByHost: system/compaction types and flagged user messages");
  ok(currentAgentOf([{ type: "agent-switched", agent: "build" }, { type: "user" }, { type: "agent-switched", agent: "fl-coordinator" }]) === "fl-coordinator" && currentAgentOf([{ type: "user" }]) === null, "currentAgentOf: the newest agent-switched message, else unknown");
  ok(await sessionAgentOf({ get: async () => ({ data: { agent: "build" } }) }, "s") === "build", "sessionAgentOf: session.get agent");
  ok(await sessionAgentOf({ context: async () => [{ type: "agent-switched", agent: "fl-coordinator" }] }, "s") === "fl-coordinator", "sessionAgentOf: falls back to the context");
  ok(await sessionAgentOf({ get: async () => { throw new Error("nope"); } }, "s") === null && await sessionAgentOf(undefined, "s") === null, "sessionAgentOf: unknown agent is null, never a throw");
}

if (failed) process.exit(1);
console.log("all V2 adapter tests passed");
