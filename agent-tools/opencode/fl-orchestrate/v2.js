import { Plugin } from "@opencode/plugin";
import { LIMITS_DEFAULT, drainConfigNotes, laneBand, validateCapabilitySnapshot, validateConfig } from "./contracts.js";
import { slimLaneCard } from "./gui-cards.js";
import { AssessmentClient, makeTokenGetter, readAssessmentConnection } from "./assessment.js";
import { RunManager } from "./runner.js";
import { ProblemRecorder, suggestFor } from "./problems.js";
import { stateRootFor } from "./run-store.js";
import { canonicalDirectory } from "./workspace-state.js";
import { mergeSettingsProfile, readSettingsProfile, writeSettingsProfile } from "./settings.js";
import { SettingsRpc, jsonAnswers } from "./settings-rpc.js";
import { createV2RunnerAdapter, sessionAgentOf, v2ToolResult } from "./v2-adapter.js";
import { resolveModelRoutes } from "./model-routes.js";
import { migrateLegacyRoutes } from "./route-migration.js";
import { GatewayCapabilities } from "./capabilities.js";
import { discoverTestHints } from "./project-facts.js";
import { appendFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { MANAGED_COMMANDS, applyManagedAgentsV2, defaultCoordinatorLane, expandCommandTemplate, missingAgentsMessage, missingManagedAgents, registryAgentList, staleAgentsMessage, staleManagedAgents } from "./default-config.js";
import { authorizedModels, gatewayModels, generationSource, readGatewayAccess, resolveGatewayLanes } from "./gateway-lanes.js";

// Non-fatal debug marker. The desktop runs this plugin on Windows, where a
// hard-coded /tmp path is fatal (ENOENT) and a bare require() is undefined under
// ESM; both crashed setup before the earlier version could register anything.
// Resolve the temp dir at runtime and swallow every error so logging can never
// break the plugin.
function debugMarker(message) {
  try {
    appendFileSync(join(tmpdir(), "fl-orchestrate-debug.log"), message + "\n");
  } catch {
    // logging must never break the plugin
  }
}

const id = "fl-orchestrate";
// The only tools the coordinator agent may use (its prompt says the same; this is the enforcement).
const COORDINATOR_TOOLS = new Set(["fl_orchestrate", "question"]);
const SESSION_AGENT_TTL_MS = 5000;
const argsSchema = {
  type: "object",
  properties: {
    op: { type: "string", enum: ["start", "resume", "answer", "problems"] },
    runId: { type: "string" },
    // Only for op=start when the user's message is a bare confirmation/continuation of an already-stated task: the
    // actual task, grounded in the conversation. Never for a message that already carries the task (refused).
    task: { type: "string", maxLength: 8000 },
  },
  required: ["op"],
  additionalProperties: false,
};

async function assessmentFor(config) {
  const a = config.assessment;
  if (!a) return null;
  const connection = await readAssessmentConnection();
  const url = connection?.url || process.env[a.urlEnv ?? ""] || a.url;
  if (!url) return null;
  return new AssessmentClient({
    url,
    prepare: connection?.prepare,
    getToken: connection?.getToken ?? makeTokenGetter({ tokenEnv: a.tokenEnv, tokenFile: a.tokenFile }),
    timeoutMs: a.timeoutMs,
    cacheTtlSec: a.cacheTtlSec,
    log: debugMarker,
  });
}

export default Plugin.define({
  id,
  async setup(ctx) {
    debugMarker("V2 setup called at " + new Date().toISOString());
    const directory = ctx.location.directory;
    const log = (message) => { try { console.info(`[${id}] ${message}`); } catch {} };
    const getConfig = () => {
      const config = mergeSettingsProfile(ctx.options ?? {}, readSettingsProfile());
      const result = validateConfig(config);
      if (!result.ok) throw new Error(result.errors.slice(0, 5).join("; "));
      return config;
    };
    let config;
    let invalid;
    let managerPromise;
    let pendingConfig;
    let capabilities;
    // Problems met before (or outside) a run manager: the journal of this workspace, same file the manager writes. Best effort.
    let setupRecorder;
    const setupProblem = async (problem) => {
      try {
        if (config?.problems?.enabled === false) return;
        if (!setupRecorder) {
          const central = config?.problems?.central !== false;
          const assessment = config && !invalid && central ? await assessmentFor(config) : null;
          setupRecorder = new ProblemRecorder({ dir: stateRootFor(canonicalDirectory(ctx.location.project?.directory ?? directory)), assessment, central, log });
        }
        setupRecorder.record({ source: "setup", suggestion: suggestFor(problem), ...problem });
      } catch { /* the journal must never break the plugin */ }
    };
    const gatewayCapabilities = async (current) => {
      capabilities ??= new GatewayCapabilities({ config: current, assessment: await assessmentFor(current),
        generationAccess: async () => { const catalog = await ctx.model.list(); return generationSource(catalog?.data ?? catalog, current.generation?.providerId); } });
      return capabilities;
    };
    try { config = getConfig(); } catch (error) { invalid = String(error?.message ?? error); }
    for (const note of drainConfigNotes()) log(`config note: ${note}`);
    const cachedSnapshot = new GatewayCapabilities({ config: config ?? {} }).cached();
    const configuredModels = new Set(Object.values(config?.generation?.lanes ?? {}));
    let discoveredSnapshot = cachedSnapshot ? { ...cachedSnapshot,
      lanes: Object.fromEntries(Object.entries(cachedSnapshot.lanes).filter(([name]) => configuredModels.has(name))) } : null;
    let discoverySignature;
    let allowedModels;
    let accessCheckedAt = 0;
    const modelRegistration = await ctx.model.transform((editor) => {
      const providerId = config?.generation?.providerId;
      if (!providerId || !discoveredSnapshot) return;
      const existing = editor.list(providerId);
      const existingById = new Map(existing.map((model) => [model.id, model]));
      for (const model of gatewayModels(existing, discoveredSnapshot)) {
        if (!editor.get(providerId, model.id)) {
          editor.update(providerId, model.id, (target) => Object.assign(target, model));
        } else if (existingById.get(model.id) !== model) {
          // user-declared lane without a limit: fill only the limit from the capability card
          editor.update(providerId, model.id, (target) => { target.limit = { ...target.limit, ...model.limit }; });
        }
      }
    });
    // The plugin creates/edits the fl-* agents in its transform. On 2.x the config-defined agents are NOT in that editor yet
    // (the config is applied after the plugin transforms, field by field over what the plugin set), so the editor says
    // nothing about the final state. Existence and staleness are judged on the FINAL registry (ctx.agent.list) at run time.
    let missingAgents = null; // null: registry not readable (API absent/failing) -> never refuse
    let staleAgents = [];
    let staleLogged = "";
    let agentRegistration;
    try {
      agentRegistration = typeof ctx.agent?.transform === "function" ? await ctx.agent.transform((editor) => {
        // A coordinator the plugin creates gets a free lane only when the plugin itself registered that lane (a model the
        // provider does not know would break the chat); otherwise it runs on the host default model and the run warns.
        const providerId = config?.generation?.providerId;
        const lane = defaultCoordinatorLane(discoveredSnapshot);
        const coordinatorModel = providerId && discoveredSnapshot?.lanes && Object.hasOwn(discoveredSnapshot.lanes, lane) ? { id: lane, providerID: providerId } : null;
        // The coordinator becomes the default agent only when the plugin can work: a valid config that is not disabled.
        applyManagedAgentsV2(editor, { coordinatorModel, makeDefault: !invalid && config?.enabled !== false });
      }) : undefined;
    } catch (error) { log(`managed agent registration failed: ${String(error?.message ?? error).slice(0, 160)}`); }
    const refreshRegistry = async () => {
      if (typeof ctx.agent?.list !== "function") { missingAgents = null; return; }
      try {
        const list = registryAgentList(await ctx.agent.list());
        if (!list) { missingAgents = null; return; }
        missingAgents = missingManagedAgents(list);
        staleAgents = staleManagedAgents(list);
        const signature = JSON.stringify([missingAgents, staleAgents]);
        if (signature !== staleLogged) {
          staleLogged = signature;
          if (missingAgents.length) log(missingAgentsMessage(missingAgents, config?.generation?.providerId, discoveredSnapshot));
          if (staleAgents.length) log(staleAgentsMessage(staleAgents));
          if (staleAgents.length) void setupProblem({ kind: "setup", code: "AGENTS_STALE", message: `agent definitions in opencode.jsonc override the plugin and are outdated: ${staleAgents.map((s) => `${s.name} [${s.fields.join("; ")}]`).join(", ")}`, suggestion: "replace the prompt, mode, hidden, steps and tools/permission of these agents in opencode.jsonc with the plugin's current values (keep your own model), or delete those entries, and restart OpenCode" });
        }
      } catch (error) { missingAgents = null; log(`agent registry check failed: ${String(error?.message ?? error).slice(0, 160)}`); }
    };
    // Once at start, deferred: the registry is complete only after the plugins finished loading.
    try { const timer = setTimeout(() => { void refreshRegistry(); }, 3000); timer.unref?.(); } catch {}
    // /fl-run and /fl-resume: a 2.x command is an `execute` callback that submits the expanded envelope text to the
    // session. The run still needs the fl-coordinator agent to be the session's agent (the tool refuses otherwise).
    let commandRegistration;
    try {
      commandRegistration = typeof ctx.command?.transform === "function" ? await ctx.command.transform((editor) => {
        for (const [name, managed] of Object.entries(MANAGED_COMMANDS)) {
          editor.add({
            name, description: managed.description,
            execute: async ({ sessionID, prompt, delivery }) => {
              // The envelope must reach the fl-coordinator agent. When the host tells the session's agent and it is another one,
              // refuse instead of submitting the user's text to that agent. An unknown agent is not blocked (the tool still refuses).
              const agent = await sessionAgentOf(ctx.session, sessionID);
              if (agent !== null && agent !== "fl-coordinator") {
                void setupProblem({ kind: "refused", code: "OUT_OF_SCOPE", message: `/${name} was used in a chat whose agent is "${agent}", not fl-coordinator`, suggestion: "switch the chat's agent to fl-coordinator and send the command again" });
                throw new Error(`/${name} only works in a chat whose agent is fl-coordinator (this chat uses "${agent}"). Switch the agent to fl-coordinator and send the command again; nothing was submitted.`);
              }
              const text = expandCommandTemplate(name, prompt?.text);
              await ctx.session.prompt({ sessionID, text, ...(Array.isArray(prompt?.files) && prompt.files.length ? { files: prompt.files } : {}), ...(delivery ? { delivery } : {}) });
            },
          });
        }
      }) : undefined;
    } catch (error) { log(`managed command registration failed: ${String(error?.message ?? error).slice(0, 160)}`); }
    const loadGateway = async (current) => {
      const snapshot = await (await gatewayCapabilities(current)).get();
      if (!allowedModels || Date.now() - accessCheckedAt >= 300000) {
        const catalog = await ctx.model.list();
        allowedModels = await readGatewayAccess(catalog?.data ?? catalog, current.generation?.providerId);
        accessCheckedAt = Date.now();
      }
      const routes = resolveGatewayLanes(current, snapshot, Date.now(), allowedModels);
      if (validateCapabilitySnapshot(snapshot, { maxAgeSec: current.generation?.capabilityMaxAgeSec ?? 86400, nowMs: Date.now() }).ok) {
        const permitted = Object.fromEntries(Object.entries(snapshot.lanes).filter(([name]) => allowedModels?.has(name)));
        const signature = JSON.stringify(permitted);
        if (signature !== discoverySignature) {
          discoveredSnapshot = { ...snapshot, lanes: permitted };
          await ctx.model.reload();
          discoverySignature = signature;
        }
      }
      return routes;
    };

    debugMarker("About to register RPC");
    let rpc;
    try {
      rpc = await ctx.rpc.register(SettingsRpc, jsonAnswers({
      async runs() {
        try {
          await refreshRegistry();
          const manager = await getManager();
          return { ok: true, runs: manager.listRuns(), readiness: {
            ok: !!manager.assessment && manager._checkedSnapshot().ok && !(missingAgents?.length),
            missingAgents: missingAgents ?? [],
            staleAgents,
          } };
        } catch { return { ok: false, error: "Run monitor could not load workspace state; check plugin readiness" }; }
      },
      async cancel({ runId }) {
        try { return await (await getManager()).cancelRun(runId); }
        catch { return { ok: false, error: "Could not cancel run; inspect its child sessions" }; }
      },
      async recover({ runId }) {
        try { return await (await getManager()).recover(runId); }
        catch { return { ok: false, error: "Could not recover saved run; no actions replayed" }; }
      },
      // Read-only list for the settings GUI: the most frequent problems of this workspace.
      async problems() {
        try { return (await getManager()).problemsList(20); }
        catch { return { ok: false, error: "Problems journal is unavailable" }; }
      },
      async cleanup() {
        try { return { ok: true, removed: (await getManager()).store?.cleanup() ?? 0 }; }
        catch { return { ok: false, error: "Could not clean up saved runs" }; }
      },
      // Paid-escalation consent from the runs panel (a GUI click is the user's own action). The manager re-reads
      // the capability snapshot (refreshSnapshot) before any paid dispatch and binds the nonce to one request.
      async approveEscalation({ runId, stageId, nonce }) {
        try { return await (await getManager()).approveEscalation(runId, { stageId, nonce }); }
        catch { return { ok: false, error: "Could not apply the approval; no paid dispatch was started" }; }
      },
      async denyEscalation({ runId, stageId, nonce }) {
        try { return await (await getManager()).denyEscalation(runId, { stageId, nonce }); }
        catch { return { ok: false, error: "Could not apply the decision" }; }
      },
      async get() {
        try {
          const profile = readSettingsProfile() ?? { schemaVersion: 1, generation: {} };
          const config = getConfig();
          const gateway = await gatewayCapabilities(config);
          const gatewayRoutes = await loadGateway(config);
          const snapshot = gatewayRoutes.snapshot;
          let models = [];
          try {
            const response = await ctx.model.list();
            const available = response?.data ?? response;
            models = authorizedModels(Array.isArray(available) ? available : [], config.generation?.providerId, allowedModels)
              .filter((model) => model.enabled !== false)
              .map((model) => ({
              id: model.id,
              providerID: model.providerID,
              name: model.name ?? model.id,
              variants: Array.isArray(model.variants) ? model.variants.map((variant) => variant.id) : Object.keys(model.variants ?? {}),
              cost: model.cost,
              limit: model.limit,
              capabilities: model.capabilities,
            }));
          } catch {}
          const checkedSnapshot = validateCapabilitySnapshot(snapshot, {
            gatewayOrigin: config.generation?.capabilityGatewayOrigin,
            maxAgeSec: config.generation?.capabilityMaxAgeSec ?? 86400,
            nowMs: Date.now(),
          });
          return {
            ok: true,
            profile,
            effective: {
              paidMode: config.generation?.escalation?.mode ?? null,
              providerId: config.generation?.providerId ?? "",
              lanes: gatewayRoutes.config.generation.lanes,
              gatewayLanes: Object.fromEntries(Object.entries(gatewayRoutes.lanes).map(([name, lane]) => [name, {
                ...slimLaneCard(lane, laneBand(lane)), model: lane.model, usable: lane.usable, reasons: lane.reasons,
              }])),
              gatewayMinimums: gatewayRoutes.minimums,
              questionsMode: config.questions?.mode ?? "ask",
              stageSkills: config.generation?.stageSkills ?? {},
              writePaths: config.writePaths ?? [],
              testCommands: config.testCommands ?? [],
              // Suggestions only: what the project's files say runs its tests. Nothing is enabled until the user adds one.
              testHints: (() => { try { return discoverTestHints(ctx.location.project?.directory ?? directory); } catch { return []; } })(),
              lanePriceClasses: checkedSnapshot.ok
                ? Object.fromEntries(Object.entries(checkedSnapshot.lanes).map(([name, lane]) => [name, lane?.priceClass ?? "unknown"]))
                : {},
              paidSnapshotVerified: checkedSnapshot.ok,
              laneUsable: Object.fromEntries(Object.entries(gatewayRoutes.lanes).map(([name, lane]) => [name, lane.usable])),
              capabilityStatus: gateway.status,
              maxPaidDispatches: config.limits?.maxPaidDispatches ?? LIMITS_DEFAULT.maxPaidDispatches,
              maxPaidDispatchesPerDay: config.limits?.maxPaidDispatchesPerDay ?? LIMITS_DEFAULT.maxPaidDispatchesPerDay,
              maxRunCostUsd: config.limits?.maxRunCostUsd ?? LIMITS_DEFAULT.maxRunCostUsd,
              maxDailyCostUsd: config.limits?.maxDailyCostUsd ?? LIMITS_DEFAULT.maxDailyCostUsd,
              // the one route table per role; a paidRoleLanes still pending in the loaded config is migrated here (cards known)
              roleRoutes: migrateLegacyRoutes(config.generation ?? {}, { bandOf: (lane) => (Object.hasOwn(gatewayRoutes.lanes ?? {}, lane) ? laneBand(gatewayRoutes.lanes[lane]) : null) }).generation.roleRoutes ?? {},
              roleBands: config.generation?.roleBands ?? {},
              onPaidUnavailable: config.generation?.escalation?.onPaidUnavailable ?? "wait",
              onFreeUnavailable: config.generation?.escalation?.onFreeUnavailable ?? "wait",
              escalation: config.generation?.escalation ?? {},
            },
            models,
          };
        } catch (error) {
          return { ok: false, error: String(error?.message ?? error).slice(0, 300) };
        }
      },
      async save({ profile }) {
        try {
          const current = mergeSettingsProfile(ctx.options ?? {}, profile);
          const result = validateConfig(current);
          if (!result.ok) return { ok: false, error: result.errors.slice(0, 5).join("; ") };
          await loadGateway(current);
          const catalog = await ctx.model.list();
          resolveModelRoutes(current, authorizedModels(catalog?.data ?? catalog, current.generation?.providerId, allowedModels));
          writeSettingsProfile(profile);
          // Stricter paid settings reach the running manager now (before its next dispatch); the rest waits for the next run.
          if (managerPromise) void managerPromise.then((manager) => manager.applyRestrictive(current)).catch(() => {});
          capabilities = null;
          allowedModels = undefined;
          if (invalid) {
            config = current;
            invalid = undefined;
            managerPromise = null;
          } else if (managerPromise) pendingConfig = current;
          else {
            config = current;
            invalid = undefined;
          }
          return { ok: true };
        } catch (error) {
          return { ok: false, error: String(error?.message ?? error).slice(0, 300) };
        }
      },
    }));
    } catch (e) {
      debugMarker("RPC registration FAILED: " + String(e && e.message || e));
      console.error('[fl-orchestrate] RPC registration failed:', String(e && e.message || e));
      throw e;
    }

    const getManager = () => {
      managerPromise ??= Promise.resolve().then(async () => {
        if (invalid) throw new Error(`config invalid: ${invalid}`);
        const assessment = await assessmentFor(config);
        const adapter = createV2RunnerAdapter(ctx, directory);
        const gatewayRoutes = await loadGateway(config);
        const catalog = await ctx.model.list();
        const routes = resolveModelRoutes(gatewayRoutes.config, authorizedModels(catalog?.data ?? catalog, config.generation?.providerId, allowedModels));
        const manager = new RunManager({
          ...adapter,
          directory,
          worktree: ctx.location.project?.directory ?? directory,
          config: routes.config,
          directCapabilities: routes.directCapabilities,
          modelVariants: routes.modelVariants,
          lanePrices: routes.lanePrices,
          // Host toast [P8-4]: the V2 server plugin context documents no toast API (toast is GUI/TUI-side), so this
          // only uses one if the host exposes it; otherwise the runner skips the notification.
          notify: (toast) => (typeof ctx.tui?.showToast === "function"
            ? ctx.tui.showToast({ title: toast.title, message: toast.message, variant: toast.variant, duration: 15000 })
            : typeof ctx.toast?.show === "function" ? ctx.toast.show({ title: toast.title, message: toast.message, variant: toast.variant }) : undefined),
          assessment,
          problemsCentral: config?.problems?.central !== false,
          capabilitySnapshot: gatewayRoutes.snapshot,
          liveSettings: () => { try { return getConfig(); } catch { return null; } },
          // Re-read the capability cards when the user approves a paid escalation (NEW-13).
          refreshSnapshot: async () => {
            const fresh = await loadGateway(config);
            return { snapshot: fresh.snapshot, lanes: fresh.config.generation.lanes };
          },
          log,
        });
        // Start-up recovery: a run that only waited for the workspace write lock goes on when the lock is free (a stale lock of a dead process is cleared).
        void manager.startupRecovery();
        return manager;
      });
      return managerPromise.then(async (manager) => {
        if (pendingConfig && manager.activeRuns === 0) {
          await manager.dispose();
          config = pendingConfig;
          invalid = undefined;
          pendingConfig = null;
          managerPromise = null;
          return getManager();
        }
        return manager;
      });
    };

    const transform = await ctx.tool.transform((editor) => {
      editor.add({
        name: "fl_orchestrate",
        options: { codemode: false },
        description: invalid
          ? `Managed free-llm orchestration is unavailable because configuration is invalid: ${invalid}`
          : "Start or resume the managed free-llm orchestration run. Decide the action from the conversation context, then call once per user message (the question tool may precede op=answer): op=start when the user's message contains a new actionable task, or when it is a bare confirmation or continuation of a task already stated or proposed in this conversation — in that one case pass the actual task via the task argument (grounded in what the user asked or confirmed, never invented; the run report shows both the user's message and the task that ran). A bare message with no task in the context, a question to you, or small talk starts no run: answer from context, or if the user wants to continue an earlier run, give the exact /fl-resume <id> command from its report. op=resume only for the /fl-resume envelope; op=answer (+ runId) only right after you called the native question tool for a report that says AWAITING_ANSWER (the answers are read from that question tool result, never passed here). The task text and the --read/--write/--dry flags are read from the user's own message and never passed as arguments, except the bare-confirmation task argument above.",
        input: argsSchema,
        async execute(input, toolContext) {
          if (invalid) {
            void setupProblem({ kind: "setup", code: "CONFIG_INVALID", message: `config invalid: ${invalid}` });
            return { content: `FL-ORCHESTRATE CONFIG_INVALID: ${invalid}\nNative OpenCode path is unaffected.` };
          }
          await refreshRegistry();
          if (missingAgents?.length) void setupProblem({ kind: "setup", code: "AGENTS_MISSING", message: `the managed agent(s) ${missingAgents.join(", ")} are not registered in OpenCode 2.x` });
          if (missingAgents?.length) return { content: `${missingAgentsMessage(missingAgents, config?.generation?.providerId, discoveredSnapshot)}\nNative OpenCode path is unaffected.` };
          try {
            const manager = await getManager();
            // /fl-problems: the journal only, no gateway refresh.
            if (input.op === "problems") return v2ToolResult(await manager.problemsOp({ ...toolContext, abort: toolContext.signal }, { op: "problems" }));
            if (input.op === "start") {
              const gatewayRoutes = await loadGateway(config);
              manager.snapshot = gatewayRoutes.snapshot;
              manager.lanes = { ...manager.lanes, ...gatewayRoutes.config.generation.lanes };
            } else {
              // Resume keeps the same freshness as start. The approval path additionally refuses to proceed when
              // the refresh fails (RunManager.refreshSnapshot); here a failed refresh only keeps the old cards.
              try {
                const gatewayRoutes = await loadGateway(config);
                manager.snapshot = gatewayRoutes.snapshot;
                manager.lanes = { ...manager.lanes, ...gatewayRoutes.config.generation.lanes };
              } catch (error) {
                log(`snapshot refresh on resume failed: ${String(error?.message ?? error).slice(0, 160)}`);
                void setupProblem({ kind: "capability", code: "CAPABILITY_UNVERIFIED", message: `capability snapshot refresh failed: ${String(error?.message ?? error)}` });
              }
            }
            const result = input.op === "start"
              ? await manager.start({ ...toolContext, abort: toolContext.signal }, { op: "start", ...(typeof input.task === "string" && input.task.trim() ? { task: input.task } : {}) })
              : input.op === "answer"
              ? await manager.answer({ ...toolContext, abort: toolContext.signal }, { op: "answer", runId: input.runId })
              : await manager.resume({ ...toolContext, abort: toolContext.signal }, { op: "resume", runId: input.runId });
            return v2ToolResult(result);
          } catch (error) {
            void setupProblem({ kind: "runner_error", code: "TOOL_ERROR", message: `fl_orchestrate failed before or outside a run: ${String(error?.message ?? error)}` });
            return { content: `FL-ORCHESTRATE ERROR: ${String(error?.message ?? error).slice(0, 300)}\nNative path is unaffected.` };
          }
        },
      });
    });

    // The guard below runs on every tool call of every session; a long build session makes hundreds of them. The session's
    // agent is looked up at most once per SESSION_AGENT_TTL_MS (an agent switch inside a chat is seen within that time).
    const sessionAgents = new Map();
    const cachedSessionAgent = async (sessionID) => {
      const hit = sessionAgents.get(sessionID);
      const now = Date.now();
      if (hit && now - hit.at < SESSION_AGENT_TTL_MS) return hit.agent;
      const agent = await sessionAgentOf(ctx.session, sessionID);
      if (sessionAgents.size >= 500) sessionAgents.clear();
      sessionAgents.set(sessionID, { agent, at: now });
      return agent;
    };
    const before = await ctx.tool.hook("execute.before", async (event) => {
      // The coordinator only forwards the user's message: OpenCode 2.x appends the config's global `permission` rules after
      // the plugin's per-agent rules, so a config such as { "bash": "allow" } can re-allow tools for it. Refuse them here.
      // A session whose agent cannot be told is left alone, and so is every other agent (child stage sessions included).
      if (!COORDINATOR_TOOLS.has(event.tool) && typeof event.sessionID === "string") {
        const agent = await cachedSessionAgent(event.sessionID);
        if (agent === "fl-coordinator") {
          void setupProblem({ kind: "permission", code: "COORDINATOR_TOOL_REFUSED", message: `the fl-coordinator agent tried the tool "${event.tool}", which it may not use`, suggestion: "the coordinator only forwards the message: if a config-level permission re-allows tools for it, narrow that rule; the task itself should go through /fl-run or a plain message" });
          throw new Error(`The fl-coordinator agent may only call fl_orchestrate and question; the tool "${event.tool}" is refused. Send the task through /fl-run or a plain message, or switch to the build or plan agent to work directly.`);
        }
      }
      // 1.x named the shell tool "bash"; 2.x renamed it "shell".
      if ((event.tool === "bash" || event.tool === "shell") && managerPromise) {
        (await managerPromise).enforceManagedTool({ tool: event.tool, sessionID: event.sessionID }, event.input);
      }
    });
    const after = await ctx.tool.hook("execute.after", async (event) => {
      // Same rename as above: on 2.x the completed shell call is "shell" (before this, verification-by-plan never saw it).
      if ((event.tool === "bash" || event.tool === "shell") && managerPromise && event.status === "completed") {
        (await managerPromise).observeNativeTool({
          sessionID: event.sessionID,
          tool: event.tool,
          callID: event.id,
          input: event.input,
          result: event.result,
        });
      }
    });

    return async () => {
      before.dispose();
      after.dispose();
      transform.dispose();
      rpc.dispose();
      modelRegistration.dispose();
      agentRegistration?.dispose?.();
      commandRegistration?.dispose?.();
      if (managerPromise) await (await managerPromise).dispose();
    };
  },
});
