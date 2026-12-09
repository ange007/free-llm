// Translate OpenCode 2.x's SDK shapes into the runner's stable internal API.
// Keeping this boundary small lets the orchestration policy stay identical
// as it was written against the 1.x SDK shapes.

// 2.x keeps synthetic text, system notes and compaction summaries as their own message types ("synthetic", "system",
// "compaction"); a "user" message may still carry a host flag in metadata. None of these is text the user typed.
const HOST_TYPES = new Set(["synthetic", "system", "compaction", "skill", "shell", "agent-switched", "model-switched", "location-switched"]);
export function markedByHost(message) {
  if (!message || typeof message !== "object") return false;
  if (HOST_TYPES.has(message.type)) return true;
  const flags = [message, message.metadata];
  return flags.some((f) => f && typeof f === "object" && (f.synthetic === true || f.ignored === true || f.system === true || f.compaction === true));
}

// The runner filters text parts with `synthetic !== true && ignored !== true`: keep those flags (the 1.x names) on the part.
const hostFlags = (source, message) => ({
  ...(source?.synthetic === true || markedByHost(message) ? { synthetic: true } : {}),
  ...(source?.ignored === true || message?.metadata?.ignored === true || message?.ignored === true ? { ignored: true } : {}),
});

// A named non-terminal finish: the model stopped mid-turn to call a tool or hit a limit, not to answer.
const NON_TERMINAL_FINISH = new Set(["tool-calls", "length"]);
// Both `finish` and `time.completed` are optional in the session-message schema, so either one alone confirms a
// terminal step; a named non-terminal finish never does. An errored step is terminal by itself.
const terminalStep = (message) => !NON_TERMINAL_FINISH.has(message.finish) &&
  (message.finish === "stop" || Number.isFinite(message.time?.completed));
const stepShape = (message) => `finish=${String(message.finish ?? "absent")}, completed=${Number.isFinite(message.time?.completed)}`;

// The session's current agent from its context: the newest "agent-switched" message. null when it cannot be told.
export function currentAgentOf(messages) {
  const list = Array.isArray(messages) ? messages : [];
  for (let i = list.length - 1; i >= 0; i--) {
    if (list[i]?.type === "agent-switched" && typeof list[i].agent === "string") return list[i].agent;
  }
  return null;
}

// Best-effort: the agent the session runs now (session.get -> .agent, else the context's agent-switched messages), or null.
export async function sessionAgentOf(session, sessionID) {
  try {
    if (typeof session?.get === "function") {
      const info = await session.get({ sessionID });
      const agent = (info?.data ?? info)?.agent;
      if (typeof agent === "string" && agent) return agent;
    }
  } catch { /* fall through to the context */ }
  try {
    if (typeof session?.context === "function") return currentAgentOf(await session.context({ sessionID }));
  } catch { /* unknown */ }
  return null;
}

function legacyParts(message, sessionID) {
  if (message?.type === "user" && typeof message.text === "string") {
    return [{ type: "text", text: message.text, ...hostFlags(null, message) },
      ...(message.files ?? []).filter((f) => f && typeof f.uri === "string")
        .map((f) => ({ type: "file", mime: f.mime, url: f.uri, filename: f.name }))];
  }
  return (message?.content ?? []).map((part) => {
    if (part.type === "text") return { type: "text", text: part.text, ...hostFlags(part, null) };
    if (part.type !== "tool") return part;
    return {
      type: "tool",
      sessionID,
      callID: part.id,
      tool: part.name,
      state: part.state,
    };
  });
}

// One shared `session.status` event subscription for the sessions being watched (the child stage sessions). The host event
// stream is the supported way to see OpenCode's in-session retry (status { type: "retry", attempt, message, next }); without
// client.event.subscribe nothing is watched and the stage timeout stays the only guard. The stream closes with the last watcher.
export function createStatusWatcher(client, { retryDelayMs = 1000, maxTries = 5 } = {}) {
  const watchers = new Map();
  const lost = new Map(); // handler -> onLost: told once when the stream is given up on
  const tools = new Map(); // handler -> native tool activity callback
  const toolEvents = new Map([
    ["session.tool.called", "started"], ["session.tool.progress", "progressed"],
    ["session.tool.success", "completed"], ["session.tool.failed", "failed"],
  ]);
  let abort = null;
  const pump = async (signal) => {
    let tries = 0;
    while (tries < maxTries && !signal.aborted && watchers.size) {
      let delivered = false;
      try {
        for await (const event of client.event.subscribe({ types: ["session.status", ...toolEvents.keys()], signal })) {
          delivered = true;
          const id = event?.data?.sessionID;
          const handlers = typeof id === "string" ? watchers.get(id) : undefined;
          if (handlers) for (const handler of [...handlers]) {
            try {
              if (event.type === "session.status") handler(event.data.status);
              else if (toolEvents.has(event.type)) tools.get(handler)?.(toolEvents.get(event.type));
            } catch { /* a handler never stops the stream */ }
          }
        }
      } catch { /* reconnect below */ }
      if (signal.aborted || !watchers.size) return;
      tries = delivered ? 0 : tries + 1; // a stream that worked is not a failed try
      if (tries < maxTries) await new Promise((resolve) => setTimeout(resolve, retryDelayMs));
    }
    if (signal.aborted || abort?.signal !== signal) return;
    // Given up: a later watcher starts a new stream; the current watchers are told that the early stop is off.
    abort = null;
    for (const set of watchers.values()) for (const handler of set) { const cb = lost.get(handler); lost.delete(handler); try { cb?.(); } catch { /* best effort */ } }
  };
  return function watch(sessionID, handler, { onLost, onTool } = {}) {
    if (typeof client?.event?.subscribe !== "function" || typeof sessionID !== "string") return () => {};
    if (!watchers.has(sessionID)) watchers.set(sessionID, new Set());
    watchers.get(sessionID).add(handler);
    if (typeof onLost === "function") lost.set(handler, onLost);
    if (typeof onTool === "function") tools.set(handler, onTool);
    if (!abort) { abort = new AbortController(); void pump(abort.signal); }
    return () => {
      const set = watchers.get(sessionID);
      set?.delete(handler);
      lost.delete(handler);
      tools.delete(handler);
      if (set && !set.size) watchers.delete(sessionID);
      if (!watchers.size && abort) { abort.abort(); abort = null; }
    };
  };
}

export function createV2RunnerAdapter(client, directory) {
  const watchStatus = createStatusWatcher(client);
  return {
    client: {
      session: {
        async message({ path }) {
          const messages = await client.session.context({ sessionID: path.id });
          const data = messages.find((message) => message.id === path.messageID);
          if (!data) throw new Error("Current message is missing from session context");
          const index = messages.findIndex((message) => message.id === path.messageID);
          const parent = index > 0 ? messages.slice(0, index).reverse().find((message) => message.type === "user" && !markedByHost(message)) : null;
          return { data: { info: { ...data, parentID: parent?.id }, parts: legacyParts(data, path.id) } };
        },
      },
    },
    v2client: {
      app: {
        async agents() {
          const response = await client.agent.list({ location: { directory } });
          const agents = response?.data ?? response;
          return {
            data: Array.isArray(agents) ? agents.map((agent) => ({
              ...agent,
              permission: (agent.permissions ?? agent.permission ?? []).map((entry) => ({
                permission: entry.action ?? entry.permission,
                pattern: entry.resource ?? entry.pattern,
                action: entry.effect ?? entry.action,
              })),
            })) : [],
          };
        },
      },
      session: {
        watchStatus,
        async confirmStopped({ sessionID }) {
          try {
            await client.session.interrupt({ sessionID, resume: false });
            const wait = client.experimental?.session?.wait ?? client.session.wait;
            if (typeof wait !== "function") return false;
            let timer;
            try {
              return await Promise.race([
                wait.call(client.experimental?.session?.wait ? client.experimental.session : client.session, { sessionID }).then(() => true),
                new Promise((resolve) => { timer = setTimeout(() => resolve(false), 5000); }),
              ]);
            } finally { clearTimeout(timer); }
          } catch { return false; }
        },
        // Existence probe of a child session (dialog continuation): a missing session throws a not-found error.
        async get({ sessionID }) {
          const data = await client.session.get({ sessionID });
          return { data };
        },
        async create(input) {
          const data = await client.session.create({
            parentID: input.parentID,
            title: input.title,
            agent: input.agent,
            model: input.model,
            location: { directory: input.directory },
            metadata: input.metadata,
            permissions: (input.permission ?? []).map((entry) => ({
              action: entry.permission,
              resource: entry.pattern,
              effect: entry.action,
            })),
          });
          return { data };
        },
        async prompt(input) {
          const user = await client.session.prompt({
            sessionID: input.sessionID,
            text: input.parts?.filter((part) => part.type !== "file").map((part) => part.text ?? "").join("\n") ?? "",
            ...(input.parts?.some((part) => part.type === "file")
              ? { files: input.parts.filter((part) => part.type === "file").map((part) => ({ uri: part.url, mime: part.mime, name: part.filename })) }
              : {}),
            // Each attempt (including a dialog reply) is a new user turn, not input to an in-flight model step.
            delivery: "queue",
          });
          const wait = client.experimental?.session?.wait ?? client.session.wait;
          if (typeof wait !== "function") throw new Error("OpenCode 2.x session wait API is unavailable");
          await wait.call(client.experimental?.session?.wait ? client.experimental.session : client.session, { sessionID: input.sessionID });
          const messages = await client.session.context({ sessionID: input.sessionID });
          const boundary = messages.findIndex((message) => message.id === user?.id);
          const unconfirmed = (why) => new Error(`Child prompt completion unconfirmed: ${why}`);
          if (boundary < 0 || messages[boundary].type !== "user") throw unconfirmed("the boundary user turn is missing from the session context");
          const turn = messages.slice(boundary + 1);
          if (turn.some((message) => message.type === "user" && !markedByHost(message))) throw unconfirmed("another user turn started inside this one");
          const answer = turn.reverse().find((message) => message.type === "assistant" && !markedByHost(message));
          if (!answer) throw unconfirmed("no assistant step in the turn");
          // `finish` and `time.completed` are optional in the session-message schema, so neither may be
          // required on its own: a provider that omits one must not turn every turn into "completion
          // unconfirmed". A named non-terminal finish is never a result; otherwise either signal confirms the
          // step. An errored step is terminal by itself and keeps its error for the caller to classify.
          if (!answer.error && !terminalStep(answer)) {
            throw unconfirmed(`no terminal signal (${stepShape(answer)})`);
          }
          return {
            data: {
              info: { ...answer, parentID: user?.id, error: answer.error },
              parts: legacyParts(answer, input.sessionID),
            },
          };
        },
        async diff({ sessionID, messageID }) {
          // A future core may expose session.diff on the domain; its input field is `from`.
          if (typeof client.session.diff === "function") {
            const data = await client.session.diff({ sessionID, from: messageID });
            return { data: Array.isArray(data) ? data : (data?.data ?? []) };
          }
          const messages = await client.session.context({ sessionID });
          const index = messages.findIndex((message) => message.id === messageID);
          if (index < 0) throw new Error("Diff boundary message is missing");
          const steps = messages.slice(index + 1).filter((message) => message.type === "assistant");
          // The first step records the snapshot tree the turn started from; if the
          // last step ends on the same tree, the net change is empty.
          const first = steps.find((message) => message.snapshot?.start)?.snapshot?.start;
          if (!first) throw new Error("Native snapshot evidence is unavailable");
          const last = [...steps].reverse().find((message) => message.snapshot?.end)?.snapshot?.end;
          if (first === last) return { data: [] };
          const files = [...new Set(steps.flatMap((message) => (message.snapshot?.files ?? [])
            .filter((file) => typeof file === "string")))];
          return { data: files.map((file) => ({ file })) };
        },
        async messages({ sessionID }) {
          const messages = await client.session.context({ sessionID });
          return {
            data: messages.filter((message) => message.type === "assistant").map((message) => ({
              // Usage identity for cost accounting [P6-3] / served-model independence [P6-1]. 2.x keeps the model as
              // `model: { id, providerID }`; absent fields stay absent.
              info: { role: "assistant", sessionID, ...(typeof message.cost === "number" ? { cost: message.cost } : {}),
                // 2.x step usage: tokens { input, output, reasoning, cache: { read, write } } (absent stays absent).
                ...(message.tokens && typeof message.tokens === "object" ? { tokens: message.tokens } : {}),
                ...(typeof (message.providerID ?? message.model?.providerID) === "string" ? { providerID: message.providerID ?? message.model.providerID } : {}),
                ...(typeof (message.modelID ?? message.model?.id) === "string" ? { modelID: message.modelID ?? message.model.id } : {}) },
              parts: legacyParts(message, sessionID),
            })),
          };
        },
        async abort({ sessionID }) {
          const data = await client.session.interrupt({ sessionID, resume: false });
          return { data: data?.interrupted === true };
        },
      },
    },
  };
}

export function v2ToolResult(result) {
  return {
    content: result?.output ?? String(result ?? ""),
    metadata: result?.metadata ?? {},
  };
}
