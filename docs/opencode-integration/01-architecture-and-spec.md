> **Design record (2026-11):** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# OpenCode Adaptive Orchestration
## Architecture audit and specification

Updated on 17 November 2026. The premium-routing rules of this initial audit are superseded by the [analyzer-driven paid-model launch contract](05-analyzer-driven-paid-routing.md). The current implementation includes the OpenCode V2 GUI with per-role selection of provider, model and reasoning level.

The audit date is 16 November 2026. The target host is OpenCode CLI 1.19.5 on Windows. The evidence base is the installed packages, the current OpenCode V1 documentation, the free-llm code and tests, and a snapshot of the gateway configuration. In this document, "confirmed" means that the corresponding code, file, type or configuration could be checked. Network and behavioural checks are marked separately.

## 1. Summary

**Decision C: native OpenCode plus a compact integration plugin.** OpenCode keeps sessions, agents, permissions, and the execution of tools and tests. free-llm keeps Task Assessment, capability profiles, scoring, policy, and the routing of specific models. The plugin calls a separate Task Assessment HTTP API, validates the versioned response, and runs the recommended stages through the public Session API. The plugin scope is limited to one managed run, typed transitions and independent verification. No orchestrator is part of this path.

- **Generation.** The existing `free-llm` provider uses `@ai-sdk/openai-compatible`. The four target lanes exist in the gateway configuration. For no-premium policies, it must be proven separately that the allowed aliases and all reachable fallbacks stay within the confirmed free deployments.
- **Task Assessment.** The core has an engine, a CLI, an HTTP adapter as a function, and the old LiteLLM callback for an alias. No registered standalone HTTP route or dedicated MCP tool was found in the checkout. The integration needs a supported standalone HTTP wrapper around the existing engine. Until it is ready, native manual scenarios are available.
- **Premium.** The default is `free_first`. The plugin holds no premium credentials and does not launch a premium model in the background. For a stage that justifies premium, the user receives a short handoff and explicitly launches the chosen stage in a native OpenCode session with the corresponding provider. Two checkpoints can be appropriate for a complex task, while for a simple one a single native pass through the free lane is enough.

## 2. Current environment

| Item | Observation |
| --- | --- |
| Host | Windows NT 10.0.26300.0, PowerShell 7.6.9. The checkout is on a WSL volume reachable from the Windows host. Calling `wsl.exe` from the audit environment returned `E_ACCESSDENIED`. The WSL runtime, shell and OpenCode version inside WSL are not confirmed. |
| OpenCode | Windows npm `opencode-ai` 1.19.5. The version matches the result of running the binary with `--version`. The locally installed `@opencode-ai/plugin` and `@opencode-ai/sdk` are 1.18.35. The version difference needs a separate smoke test on the 1.19.5 binary. |
| Windows global config | `%USERPROFILE%/.config/opencode/opencode.jsonc`. Next to it are a backup `opencode.jsonc.bak` and npm and OpenCode service files. OpenCode data lives in `%USERPROFILE%/.local/share/opencode`, and the catalogue cache in `%USERPROFILE%/.cache/opencode/models.json`. No `OPENCODE_*` or `XDG_*` variables were found in the process environment. |
| WSL global config | `~/.config/opencode/opencode.json` of the WSL user, a file separate from the Windows one. The visible file contains only `mcp`, with a local MCP server entry. The absence of a process or binary in WSL is not established by this observation. |
| Project config | No `opencode.json`, `opencode.jsonc` or `.opencode/` directory was found in the checkout root. OpenCode may also apply other configuration levels, including organisational, project and inline overrides. The recorded files are an inventory, not the result of a merged-configuration startup. [V1 configuration rules](https://opencode.ai/v1/docs/config/). |
| Providers | The Windows config explicitly declares `free-llm`. `model=free-llm/lane`, `small_model=free-llm/fast`. In the auth store, only the entry types `github-copilot` (`oauth`) and `openai` (`api`) are recorded. The cache contains 36, 51 and 137 model IDs for `github-copilot`, `openai` and `opencode` respectively. An entry in the cache or auth store does not prove an active subscription, quota or access to a particular model. |
| Model IDs | The Windows config has 45 IDs for the `free-llm` provider: `agent`, `bulk`, `code`, `fast`, `lane`, `plan`, `reasoning`, `review`, `strong` and 36 direct IDs in the `<account>:<model>` format. The full local list is given in appendix A. A network request `GET /v1/models` with the key from the existing file reference was blocked at the socket level (`10013`) before any HTTP response. |
| Plugins | The verified global and project sources have no active npm plugin entries or local plugin files. The presence of `node_modules/@opencode-ai/plugin` shows that the API package is installed; plugin loading is confirmed separately. |
| Agents and commands | There are no custom `agent` or `command` entries in the Windows/WSL configuration. There are no `agents/` or `commands/` directories in the checked OpenCode directories. Registration of Claude Code slash commands in OpenCode is not confirmed. The native V1 roles are `build`, `plan`, `explore`, `general`; `compaction`, `summary`, `title` are internal. [Agents V1](https://opencode.ai/v1/docs/agents/). |
| Skills | Windows `~/.agents/skills`: `cavecrew`, `caveman`, `caveman-commit`, `caveman-compress`, `caveman-help`, `caveman-review`, `caveman-stats`, `debug-failure`, `find-skills`, `free-llm-helper`, `free-llm-long-task`, `frontend-design`, `ha-config`, `microsoft-foundry`, `ponytail`, `remote-host`, `verify-change`. In `~/.claude/skills` are `free-llm-long-task`, `ha-config`, `remote-host`, which duplicate names. WSL `~/.agents/skills`: `find-skills`, `orchestration`; WSL `~/.claude/skills`: `ha-config`, `remote-host`. This is a directory inventory. Discovery of a particular `SKILL.md` depends on valid front matter, the path, name conflicts and permissions. [Skills V1](https://opencode.ai/v1/docs/skills/). |
| MCP and permissions | A Windows install records its remote MCP servers as HTTP entries under `mcp.servers`, with headers. For V1, `mcp` must be a direct dictionary of server names. `servers` in this form does not match the schema and may block startup config validation. The existing `<server>_*` rules use `ask` and point-wise allow/deny. General permission hardening and the actual MCP status are not confirmed. The WSL config declares that local server in the direct `mcp` dictionary. [MCP V1](https://opencode.ai/v1/docs/mcp-servers/) · [Permissions V1](https://opencode.ai/v1/docs/permissions/). |
| Context and cache | No explicit `compaction` override, provider-specific cache settings or cache plugin were found in the Windows config. `small_model` is configured for auxiliary requests; actual cache hits, summary behaviour and compaction on this host were not measured. |

OpenCode was not started with the live configuration for the inventory, because startup may initialise dependencies and MCP. The SDK and the cache plugin were verified through the declarations `dist/index.d.ts`, `dist/tool.d.ts`, `dist/gen/{sdk,types}.gen.d.ts` and `dist/v2/gen/{sdk,types}.gen.d.ts`. The V1 release and the available indexed fragments were checked against [v1.19.5](https://github.com/anomalyco/opencode/releases/tag/v1.19.5) and the [archive mirror](https://fossies.org/linux/misc/opencode-1.19.5.tar.gz/). Some of the needed GitHub files at the tag could not be opened directly. For behaviour that the types do not guarantee, a smoke test with mock providers is planned below.

## 3. OpenCode V1 and SDK capabilities

`@opencode-ai/sdk/v2` in the locally installed npm package 1.x provides typed clients for the existing V1 routes. Choosing this import does not mean moving to the new OpenCode V2 host or using its new lifecycle hooks. The V1 plugin receives the legacy `PluginInput.client`. For fields that are absent from the legacy types, the public client `@opencode-ai/sdk/v2/client` against the same server is acceptable. The check must take into account `serverUrl`, the current `directory` and the requirements of local server auth. [SDK V1](https://opencode.ai/v1/docs/sdk/) · [Server V1](https://opencode.ai/v1/docs/server/) · [Plugins V1](https://opencode.ai/v1/docs/plugins/).

| Capability | V1 public mechanism | Boundary and decision |
| --- | --- | --- |
| Lifecycle | `Plugin(input, options) -> Promise<Hooks>`, `config`, `event`, `dispose`, `tool` registration. The declarations also contain `auth`, `provider`. | Local and npm plugins are loaded in layers, and hooks of different plugins run sequentially. The base plugin needs `tool` and `dispose`. Do not register a provider or auth hook. |
| Request intake | `chat.message`, `command.execute.before` are typed. | In `chat.message` a mutable output message is available, but re-selecting the model/agent through it is not a proven guarantee. `command.execute.before` does not attest human consent. Automatic interception of every chat has been removed from the route. The user enters explicitly through `/fl-run`. |
| Agents and subagents | `agent` in config or Markdown, `mode`, `model`, `variant`, `steps`, `permission`; native `task`, `@agent`, `app.agents()`. | Native delegation depends on model selection and agent settings. For managed stages, the plugin chooses the agent and starts a child session. Permissions are set explicitly. |
| Skills and commands | `skill` with `SKILL.md`; `commands/*.md`, `agent`, `model`, `subtask`, `$ARGUMENTS`; `app.skills()` and `command.list()`. | Markdown provides repeatable instructions. It cannot guarantee a single assessment, JSON correctness or limits. Do not use shell substitution or auto-import of large files in a command. |
| MCP | `mcp.<name>` of type `local`/`remote`, `mcp.status()`, native tool permissions and the supported V1 auth schemes. | MCP is well suited to manually calling an existing tool. A separate plugin client is needed for a deterministic HTTP assessment. The presence of an MCP connector at runtime does not automatically give this plugin a stable SDK `tools/call` operation. |
| Model/provider | `provider.<id>.npm/options/models`, `enabled_providers`, `model`, `small_model`, `provider.list()`, `config.providers()`. | For a custom gateway, aliases are registered explicitly. `provider.list()` confirms that OpenCode knows the alias, and `GET /v1/models` confirms visibility for a specific key. Both sources are needed for preflight. |
| Session API | `session.create`, `children`, `message(s)`, `status`, `prompt`, `promptAsync`, `diff`, `abort` on the `/session` routes. In the `sdk/v2` types, creation accepts `parentID` and `permission`. | A managed run needs child sessions and a typed result. `prompt` returns the assistant info and parts. `promptAsync` returns only the fact of acceptance, so events and reading of the result are needed. `prompt` is enough for the first implementation. |
| Model change | `session.prompt({sessionID, model:{providerID, modelID}, agent, variant, parts})` in the `sdk/v2` client. | The model is chosen before each stage in a new child session or in an explicit manual session. Replacing the provider during a stream or through `chat.params` is not assumed. |
| Permissions and tool interception | `permission` on config/agent/session, `ToolContext.ask`, `permission.reply`, `tool.execute.before/after`, `tool.definition`, `permission.ask` in the V1 types. | Hooks are not a sandbox for a trusted plugin. Set stricter rules for child sessions before the prompt. The plugin never calls `permission.reply` and does not run shell or edits on its own behalf. |
| Concurrency | Native `task` and separate sessions. Several SDK prompts in different sessions can be coordinated from the client. | Native launch does not guarantee order, a fan-out limit or uniqueness of writes. A dedicated limit is needed for at most two independent read-only stages. Any write, the reviewer and the tests run according to dependencies. |
| Cancellation | `ToolContext.abort`, HTTP abort signal, `session.abort`, `session.status`, the events `session.idle`/`session.error`. | An HTTP abort is not considered a confirmed stop of server-side work. The plugin tracks every child ID and explicitly calls server abort; if the state is unknown, it blocks replay. |
| Response and context | `format: {type:"json_schema", schema, retryCount}` in the SDK, `compaction.auto/prune/reserved` in config, `session.summarize`; `experimental.session.compacting`, `experimental.chat.*.transform`, `experimental.provider.small_model` in the local types. | Schema output may rely on the model's ability to call tools. The plugin validates the required fields separately. The base mode uses short new sessions and native compaction. Experimental hooks are not needed. |

Sources for specific parameters are [Config](https://opencode.ai/v1/docs/config/), [Commands](https://opencode.ai/v1/docs/commands/), [Custom Tools](https://opencode.ai/v1/docs/custom-tools/), [Models](https://opencode.ai/v1/docs/models/), [Server](https://opencode.ai/v1/docs/server/), [Plugins](https://opencode.ai/v1/docs/plugins/) and the local types of version 1.18.35.


## 4. Comparison of ready-made solutions

The release state was checked on 16 November 2026. Compatibility of a specific third-party plugin version with the installed 1.19.5 binary was not tested. A declared range is grounds for a smoke test, not for a configuration change.

| Solution | Support and compatibility | Decision for this implementation |
| --- | --- | --- |
| Native OpenCode V1 | 1.19.5 is installed. Native agents, commands, permissions and the Session API cover local execution. | The primary runtime. The native manual route is sufficient when a human drives the stages. |
| Oh My OpenCode / Oh My OpenAgent | `code-yeongyu/oh-my-openagent` v5.1.72, released 15.11.2026. The verified installer source requires at least 1.4.0, but this is not a CI pin for this version. Recent releases also develop Senpi. | A full agent runtime with its own orchestration model, roles and model priorities. Installing it adds a second policy/fallback runtime and does not remove the need for the Assessment integration. [Releases](https://github.com/code-yeongyu/oh-my-openagent/releases) · [Installer](https://github.com/code-yeongyu/oh-my-openagent/blob/dev/postinstall.mjs). |
| Oh My OpenCode Slim | Upstream `alvinunreal/oh-my-opencode-slim` v3.0.7, released 04.11.2026. It declares V1 support; for V2 it describes a separate adapter and differences in skills. The fork `3r3bu5/oh-my-openagent-slim` has its own configuration and is not evidence of upstream compatibility. | A smaller framework with ready specialist roles, a board, presets and failover. For the user it requires changing the agent set and overlaps with gateway routing. [Releases](https://github.com/alvinunreal/oh-my-opencode-slim/releases) · [Host matrix](https://github.com/alvinunreal/oh-my-opencode-slim/blob/master/docs/opencode-v2-compatibility.md). |
| OpenCode Swarm | `ZaxbyHub/opencode-swarm` v7.204.8, released 15.11.2026. The maintainer recommends OpenCode V1 from 1.18.29. 1.19.5 falls within the declared range. Other swarm projects with the same name have different contracts. | Architect, SME, coding, QA, numerous gates, run state and session handling. For an integration that can be reduced to a small set of child sessions, this is a larger support surface. [Releases](https://github.com/ZaxbyHub/opencode-swarm/releases) · [Host support](https://github.com/ZaxbyHub/opencode-swarm/blob/main/docs/installation.md). |
| Swarm Integration Kit | `sarimmohib/opencode-swarm-integration`. No published releases were found. A set of Markdown files on top of native `task`, with `/team` and pins in the front matter. There is no runtime smoke test. | The simplest example of a manual scenario. The approach to roles is useful. There is no deterministic execution of an external recommendation or centralised limiting of calls. [Repository](https://github.com/sarimmohib/opencode-swarm-integration). |
| OpenCode Workflows | `zb-ss/opencode-workflows`. Describes workflow schemas, a doctor, gates and a mode of parallel subagent sessions through the SDK. The exact release compatible with 1.19.5 is not confirmed. | The closest to the needed execution by scenarios. A public contract for accepting a `free-llm` Assessment, a hard free-only boundary and managed premium checkpoints is not confirmed. Adding them would still require an adapter plus a third-party workflow lifecycle. [Repository](https://github.com/zb-ss/opencode-workflows) · [Workflow contract](https://github.com/zb-ss/opencode-workflows/blob/master/WORKFLOWS.md). |

"Partially" in the table means a published mechanism or a configuration option for which no guarantee under this project's requirements has been established.

| Criterion | Native | Oh My OpenAgent | Slim | Swarm | Integration Kit | Workflows |
| --- | --- | --- | --- | --- | --- | --- |
| Multi-agent execution | `task` / sessions | Built-in orchestrator | Specialist agents | Architect + workers | Markdown + `task` | Workflow + SDK |
| Task planning | `plan`, command | Planner and categories | Orchestrator and presets | Plan and tasks | Planner prompt | Workflow phases |
| Parallel subagents | Fan-out possible | Background agents | Background board | Delegation exists; the scenario depends on the plugin | Instruction in the prompt | Documented swarm mode |
| Model routing | Model per agent/prompt | Categories + overrides | Presets and role models | Model fields for roles | Pins per role | Stage configuration; external resolver not proven |
| Technical fallback | Host retry + gateway chain | Runtime fallback and preflight fallback | Runtime chains per agent | Partially, a separate recovery surface | Gateway | Partially, workflow recovery and gateway |
| Review / validation | Separate agent and tests | Reviewer / QA roles | Separate specialists and workflow gates | Built-in QA / gates | Reviewer and tester with a verbal verdict | Gates and phases |
| Retry / escalation | Manually or through the SDK | Own hooks and policy | Background failover | Own recovery / gates | Prompt and review limit | Workflow recovery, without a confirmed premium grant |
| Context optimization | Skills on demand, compaction | Own context injection/compaction | Board, summaries, skills | Plan, state, memory | Short handoffs by prompt | Workflow state and handoff |
| Prompt caching | Provider-dependent | Provider-dependent, own hooks may change the prefix | Provider-dependent, has telemetry | Provider-dependent | Provider-dependent | Provider-dependent |
| Hook overlap | Minimal | High: model, background, context | Medium to high: config/tool/fallback | High: lifecycle/gates | Minimal | Medium: workflow state/gates |
| Maintenance | Low | High | Medium | High | Low; upstream support is weakly confirmed | Medium |
| Integration with free-llm | Static lane IDs | Lane IDs can be set; the Assessment adapter remains | Similar, chains need to be restricted | Lane IDs possible by configuration; Assessment not proven | Lane IDs in front matter | Lane IDs possible; Assessment bridge not confirmed |

Confirmed examples of overlapping responsibility are the [Oh My OpenAgent runtime fallback](https://github.com/code-yeongyu/oh-my-openagent/tree/dev/packages/omo-opencode/src/hooks/runtime-fallback), the [Slim codemap](https://github.com/alvinunreal/oh-my-opencode-slim/blob/master/codemap.md), the [Swarm commands](https://github.com/ZaxbyHub/opencode-swarm/blob/main/docs/commands.md) and the [Workflows swarm mode](https://github.com/zb-ss/opencode-workflows/blob/master/docs/swarm-mode.md).


## 5. free-llm audit

The core was checked at `9a8e86251e2b` together with the available local materials. The LiteLLM pin in [litellm.lock](../../litellm/litellm.lock) is 1.99.0. The version of the running process cannot be established from the configuration snapshot.

| Function | Implementation and state |
| --- | --- |
| OpenAI-compatible API | A ready contract: `POST /v1/chat/completions`, `GET /v1/models`, Bearer virtual key. Anthropic `POST /v1/messages` is documented separately. `/health/readiness` is used by the installer for readiness. No generation request to the gateway was made during the audit. [Contract](../contract.md) · [Installer](../../install.sh). |
| Dynamic lanes | [lane_roles.py](../../litellm/lane_roles.py), [modelplan](../../litellm/modelplan/) and [tiers.md](../tiers.md) define roles, providers and order. A read-only gateway snapshot confirmed the configuration of `code` (8 entries), `strong` (7), `plan` (11), `review` (9), as well as `reasoning`, `fast`, `bulk`. These are counts of head entries and variants, with no conclusion about their health or key entitlement. Three entries of the `plan` group have names marked as paid. The snapshot itself does not show whether they are reachable from `plan`. |
| Model discovery and capabilities | [provider-discover](../../litellm/provider-discover), [model-catalog](../../litellm/model-catalog), [model-probe](../../litellm/model-probe), [model-guard](../../litellm/model-guard), [model-score](../../litellm/model-score) collect the catalogue and scores and measure tool-calling ability. `/v1/models` shows the visible names. The core reads `/model/info` with administrative access, where `model_info.price_class`, `public`, context limits and so on are available. A fresh client HTTP capabilities contract for all fallback aliases was not found. [Measurement sources](../models.md) · [Guard/health contract](../contract.md). |
| Auth | [workstation-key](../../litellm/workstation-key) issues a virtual key with an allowlist of lanes/aliases and direct deployment IDs that the planner marked `price_class: free`. In the code, the defaults are 60 RPM and a budget of 2 USD/30d. This limits access and spend; by itself it does not prove a zero tariff for all reachable fallbacks. `price_class` takes the values `free`, `included`, `priced`, `unknown`. The master key stays on the gateway. |
| Availability and fallback | The gateway owns quotas, cooldown, `Retry-After`, capacity wait, context fallbacks, and the stream and chain deadlines. The meaningful generation statuses are 401/403, 400, 429, 5xx. A permissions/auth error, an input limit and a quota have different actions, defined below. `lane` is a stable client alias that may change its target and is subject to the same free-graph rule. |
| Schema versioning | `usage.json`, `guard.json`, `health.json` and the reports have separate versions. Task Assessment uses the string values `schema_version: "1.1"`, `policy_version: "1.1"`. The HTTP path version and the document version are independent. [Contract](../contract.md). |
| Task Assessment engine | A ready local function `analyze(payload)` in [task_analysis.py](../../litellm/task_analysis.py). Confirmed are the modes `heuristic`, `llm`, `auto`, validation, six strategies, findings, stage dependencies, policy version, heuristic degradation and a recursion guard. The CLI [task-analysis](../../litellm/task-analysis) reads stdin and returns JSON. The offline `tests/task-analysis-engine.py` and `tests/task-analysis-callback-row.py` passed. |
| Standalone HTTP Assessment route in the core | [task_analysis.py](../../litellm/task_analysis.py) has `handle_http(body_bytes, max_body=262144) -> (status, document)`, but it does not register a route and does not authenticate the call itself. A search across the core, install/manifest, quickstart, systemd and docs found no registered standalone route. `/api/task-analysis` in the core is among the recursion markers. This is a string for protection, not an endpoint registration. |
| Historical HTTP adapter through LiteLLM | When `fast` is present, [modelplan](../../litellm/modelplan/) configures the alias `task-analysis`. For correct JSON, the callback `task_analysis.handler` returns the document through `HTTPException(status_code=200, detail=...)`; an invalid request may return 400, and if the callback is missing or the request is not recognised, an ordinary completion through `fast` is possible. In the current deployment snapshot, this callback was not found in the callback list that was read. The offline test result confirms the local implementation, but not the HTTP wire format or the installation. OpenCode will not use this transport for Assessment. |
| MCP | In [task-analysis.md](../task-analysis.md), `analyze_task` is described as a consumer interface of an orchestrator. The verified core checkout has no server-side MCP registration or separate executable with this tool. A search of the orchestrator's accessible text sources found no registration outside its copy of the core. The tool `analyze_task` is not declared on the MCP server available to the audit. |
| Assessment access and rights | No separate core endpoint with a confirmed URL and auth was found, so a call from the current environment is not attested. By the code, `workstation-key` grants rights for the LiteLLM model endpoints. Its rights for a separate Assessment are not defined and cannot be derived from the `/v1/models` list. The absence of the old alias from the allowlist affects only the possibility of using the old transport. |

`plan` and `review` can be appropriate for short stages, while `code` and `strong` are candidates for several tool turns. Shipped roles, site overrides, actual fallbacks and measurements may differ. For example, the [SETUP-PC](../../SETUP-PC.md) documentation gives a historical limitation of `plan` in long loops, while the current role table allows a more general loop. A check on a real payload with tools is needed. The shipped role for `plan` allows `paid="any"`, while `code` and `review` have `paid="tail"`. The actual site overrides and the link graph are needed for a conclusion about each of these lanes.

## 6. Architecture decision and components

**C: native OpenCode plus a dedicated compact plugin.** A covers the manual mode. B requires an integration found on the market that accepts the free-llm contract and provides a managed run with the required restrictions; no such integration was found among the verified solutions. D adds two lifecycles and fallback layers without removing the integration work. Decision C uses the OpenCode contracts for launching and containing local actions, and free-llm for assessment and routing. This scheme needs no separate workflow engine, task database, plugin daemon, global dispatch or proxy service.

| Owner | Responsibility |
| --- | --- |
| free-llm core | The existing Assessment, HTTP auth/transport, policy/workflow recommendations, scoring, dynamic lanes and capabilities, quota, the server-side no-premium invariant, and provider/deployment retry and fallback. |
| OpenCode | Local authorisation and permissions, agent configurations, tools, sessions, file edits, tests, UI, application of project instructions, native compaction and manual premium execution. |
| Plugin | One Assessment request per brief, validation, the `role → agent` and `lane → logical model ID` mapping, stage order, concurrency limits, child session state, quality gates and handoff. Arbitrary commands, providers, paths or permissions from the Assessment JSON are not executed. |
| User | Defines additional OpenCode permissions, clarifies blocking questions, launches the required premium checkpoint, and decides whether to continue after an incomplete verification. |
| Orchestrator | A separate product. Its API, agents, configuration, sessions and access are not part of the integration's runtime or setup. |

## 7. Data flows and the Task Assessment contract

```mermaid
flowchart TD
  U["User runs /fl-run"] --> O["OpenCode: coordinator"]
  O --> P["Integration plugin"]
  P -->|"Separate HTTP JSON"| A["free-llm Task Assessment"]
  A -->|"Strategy, stages, findings"| P
  P -->|"Session API: role, model ID, limits"| W["OpenCode child session"]
  W -->|"OpenAI-compatible generation"| G["LiteLLM: stable lane"]
  W -->|"Result and evidence"| P
  P -->|"If needed: handoff and reasons"| C["Manual premium checkpoint"]
  C -->|"The user supplies the result"| P
  P --> O
```

### 7.1. Recommended standalone HTTP API, still to be implemented

**`POST /v1/task-assessment`** is the free-llm contract for a new adapter over `task_analysis.analyze`/`handle_http`. The URL is configured explicitly and independently of the OpenAI `baseURL`. If the deployment already has its own HTTP host/ingress, register the route to this handler in it. If there is no such host, add one narrow core HTTP handler in a minimal supported process and, if an ingress exists, publish the path through it. Before implementation, check the documented way of attaching a route to the existing HTTP host. The internal FastAPI app of LiteLLM or a monkey-patch of its router is not a contract that the design relies on. A new inference proxy, model or lane for Assessment is not needed.

| Field | Contract |
| --- | --- |
| Auth | `Authorization: Bearer <assessment-token>`, with an explicitly granted `assessment:invoke` right. The existing identity layer with a check of this scope or a separate narrow bearer credential will do. Without an explicit integration and a gateway scope, the generation `workstation-key` is not accepted. The server's internal gateway key for the classifier stays on the server. |
| Transport | HTTPS with normal certificate verification, or loopback through an explicitly configured secure tunnel. `Content-Type: application/json`, `Accept: application/json`, no redirects. At most 16 KiB for the integration request and 128 KiB for the response. The handler checks auth and the byte limit before analysis. |
| Request | `task` (required text), `mode` (`heuristic` by default in the plugin, `auto` by explicit setting), optional `context`. For the first version, at most 8 000 characters in `task`, up to 500 in `repository_summary`, up to 12 constraints of 200 each. Allowed are `language`, `affected_files`, `changed_lines`, `tests_available`, `production_critical`, `repository_summary`, `constraints`. Unknown facts are omitted. The plugin does not pass `classifier` or `premium_required`. |
| Success | 200 with a document object, without OpenAI `choices`, `messages`, `model` and without a `detail` envelope. `analysis`, `recommendation`, `findings`, `missing_information`, `reassessment_triggers`, `metadata`, `signals`, `limitations`, `explanations` follow the [core document](../contract.md). A stage contains `id, purpose, role, depends_on, recommended_lane, model_tier, required_capabilities, validation, escalation_conditions`. |
| Version | The input has no version field; the HTTP namespace is `v1`. The initial client accepts a document with `schema_version="1.1"` and policy `"1.1"` through an explicit allowlist. It ignores new additional fields and rejects unknown versions or values of governing fields with an explanation. A change of interpretation requires a new test and a compatibility decision. |
| Errors | JSON `{"error":{"code":"INVALID_REQUEST","message":"…","request_id":"…"}}`. 400 is `INVALID_REQUEST` or `RECURSION_REFUSED`, 401 is `UNAUTHENTICATED`, 403 is `FORBIDDEN`, 413 is `PAYLOAD_TOO_LARGE`, 415 is `UNSUPPORTED_MEDIA_TYPE`, 429 is `RATE_LIMITED` with `Retry-After` when available, 503 is `ASSESSMENT_UNAVAILABLE`, 504 is `DEADLINE_EXCEEDED`. A stable code for actions, a short message without the raw upstream body. If the classifier failed and the engine returned a valid heuristic document, this is a 200 with `fallback_used=true`. |

Example request body:

```json
{
  "task": "Fix the handling of an empty field and verify the regression.",
  "mode": "heuristic",
  "context": {
    "language": "uk",
    "tests_available": true,
    "constraints": ["Keep the input format compatible"]
  }
}
```

Server-side `auto` should be allowed after an acceptance test with Ukrainian-language briefs. The core lowers confidence for heuristics on non-English text. For automatic `auto`, the classifier may use only a guaranteed free route, with one main call and at most one permitted server-side retry, if that fits the established overall deadline. The HTTP client does not retry. The initial client deadline is 6 s for `heuristic` and 35 s for `auto`; the overall server deadline must be shorter. A client abort cuts the wait short; the server has its own execution limit.

### 7.2. Transport choice

For the automatic launch, use one thin HTTP client in the plugin. This allows checking auth, strict JSON, timeouts, single-flight and blocking questions before the child stages start. With native OpenCode MCP, the LLM can call the tool following the command's instructions, if the server declares it and permissions allow it. This adds an agent turn and leaves the number of calls and the validation dependent on the agent. If free-llm later publishes its own MCP Assessment with the same contract, it can be used for manual diagnostics without introducing an MCP dependency into the base route.

### 7.3. Validation and short run state

- Accept 1–8 stages. A unique `id` of up to 48 characters, declared roles and lane IDs, and all dependency IDs belonging to the current document. A cycle, an unknown dependency, an ambiguous mapping or an unknown required capability → `INVALID_ASSESSMENT`. Topological sorting that preserves list order for equal priority. The text fields `purpose`, `validation`, `escalation_conditions` stay as data for the handoff.
- Scores are a finite integer 1–5, `confidence` is 0–1, `model_tier` is `free`, `premium_preferred` or `premium_required`. `findings.basis` is preserved. `inferred`/`unknown` are not turned into permissions or established facts. `missing_information.blocking=true` stops new actions and shows the question to the user.
- The key of the short-lived run record is `workspaceIdentity + parentSessionID + rootMessageID`. The state is `assessing → ready → running → done` or `awaiting_input | awaiting_premium | blocked | failed | cancelled`. For each stage: `pending | running | passed | failed | skipped`, child ID, attempt and compact evidence. One active run per parent session. In-memory only, with finished records removed after 30 minutes or on `dispose`. A restart requires a new explicit launch. After a restart, before allowing replay, reconcile the active child sessions and the working tree state.
- `reassessment_triggers` hint when to stop the current plan. At most one repeated Assessment is allowed after a significant change of requirements, discovery of a wider scope or a new constraint, or a repeated verification failure. First record the new fact and check whether a local gate is enough. Do not send the whole transcript, diff or the previous assessment result back.


## 8. Routing and strategies

| Decision | Owner and rule |
| --- | --- |
| Workflow | Task Assessment recommends the `strategy` and stages. An explicitly set strategy takes priority within the supported scenario and policy. If it contradicts the received DAG, stop the managed run and give a specific clarification or a manual path. |
| Role | The plugin maps a known `role` to an OpenCode agent. Before launch it checks that the role is allowed and matches the type of action. |
| Lane | The priority after permissions, policy and capabilities is a compatible explicit user choice, then `recommended_lane`, then a configured compatible free alternative for the role. Explain a rejected explicit choice without silent replacement. |
| Specific model | The gateway chooses the deployment inside the lane. `free-llm/<lane>` is a stable OpenCode ID across planner refreshes. Direct IDs exist for manual diagnostics. |
| Technical fallback | The gateway exhausts its chain. After that the plugin allows one confirmed alternative free lane of the same role and capabilities. Do not replay a write automatically if there are changes or the status is unknown. |
| Quality escalation | A structured failed gate or a confirmed lack of capability. The options are a stronger free lane, one targeted fix, or a premium request. HTTP 429/5xx do not open premium by themselves. |

The admission order is permissions and workspace scope → budget and policy → availability and capabilities → explicit choice → recommendation → free alternative. An explicit premium model ID moves the stage to a manual checkpoint, if the policy allows it.

| Strategy | Recommended chain | Automatic part |
| --- | --- | --- |
| `direct` | One native session through `code` or a verified `lane`. | For `/fl-run`, run one recommended stage. An ordinary request stays native, with no assessment and no coordinator call. |
| `plan_execute` | Read-only plan with `plan` or a compatible `strong` → implementation with `code` → validation per the stage contract. | A role model for each stage, dependencies and a blocker gate. |
| `research_synthesis` | Up to two independent read-only stages → synthesis with `plan` or `strong`. | Bounded parallelism and findings with sources. |
| `implement_validate` | Implementation with `code` → tests → a separate reviewer `review`. | Test exit status, the review gate, up to one fix cycle. |
| `review_escalate` | Reviewer `review` → `pass`, `changes` or `blocked`. | Escalation by reason, and a write only when the task allows it. |
| `adaptive` | A validated DAG from the Assessment. | Order, execution limits, reassessment on new facts. |

The first five scenarios can be run manually through OpenCode agents and commands. Deterministic adaptive execution, automatic gates, retry limits and coordinated cancellation require the plugin.

### 8.1. The free-only guarantee and capabilities

`GET /v1/models` shows visibility. `provider.list()` shows whether it can be selected in OpenCode. Separately, the gateway operator confirms, and the gateway subsequently enforces, that the full graph `alias → deployment → fallbacks` for a managed key contains only `price_class=free`. The check covers context fallback, `lane` substitution, standby, quota fallback and unknown classes. The capability must remain suitable on all permitted fallbacks, or the gateway must refuse before dispatch. For the base profile, text-only, confirmed tool calling and a conservative lower bound for context/output are enough. Video, images, longer context or another protocol need their own checks.

First use the existing allowlists and planner policy. If the free guarantee for `plan` is absent, exclude the lane from the managed profile and use the confirmed `strong`, if it has the needed capabilities. If the current configuration does not provide the guarantee, add server-side enforcement through the existing owner `model-plan`/gateway and cover transitive paid fallbacks with an offline test. The client capability snapshot is used for preflight, while the server-side invariant holds the tariff boundary even between planning and the call. An expired or unknown required capability → `CAPABILITY_UNVERIFIED`. The initial snapshot TTL is 24 hours. If an approved public capability API exists, align the TTL with its data.

An independent review runs in a new read-only session on the actual diff or files, with a minimal brief. Different lane IDs do not guarantee different weights. Authoritative telemetry can confirm which actual model ran the stage. If the model is the same and a compatible alternative exists, change the lane before the review. If there is no metadata, report the independence of the session and the unknown model diversity.

## 9. Premium policy

| Policy | Behaviour |
| --- | --- |
| `free_only` | Only confirmed free routes. Without the required free capability it returns `blocked`. |
| `free_first`, default | Free on all suitable stages. A premium checkpoint is available after a failed gate, a justified risk with the needed quality, or a lack of capability. A complexity score alone does not open a checkpoint. |
| `balanced` | One early checkpoint for the plan or the review is possible when ambiguity is confirmed, the consequence of an error is high, or repeated passes would be saved. The implementation is free by default. |
| `quality_first` | Separate premium checkpoints for the plan and the final verification, if they give different evidence. Well-defined mechanical actions stay free. |

**Confirmation is an explicit launch by the user in a native OpenCode session.** The plugin issues a handoff with the run/stage ID, the role, the reason, the recommended or chosen model, the possible costs, the input data, the action limits and a free alternative when one exists. The user launches this specific brief in a separate session with an explicitly chosen model. After that, `/fl-resume <run-id> <stage-result-json>` passes a compact result with an available link to the session or marks that the data was supplied by the user. The plugin re-validates the stage schema and the evidence. `premium_required` without a completed checkpoint blocks the dependent stages. `premium_preferred` allows a matching free alternative under the policy. The default is up to two premium handoffs per run. In this mode, the confirmation covers the whole stage. Internal tool turns and auxiliary calls follow the configuration of the manual session. The exact money limit is applied on the side of the authorised provider.

The managed profile allows only an authorised free provider, a free coordinator model, a free `small_model` and free title/summary/compaction. The pilot checks the actual merge and the behaviour of auxiliary calls. The user's original profile stays available for ordinary work and manual premium. `chat.message`, `permission: always`, text from the repository or an Assessment response do not constitute human permission for premium.

OpenCode V1 documents connecting OpenAI through a key and interactive sign-in methods, including the legacy Codex sign-in. Verify the method and the available model in the target version and account. In the current auth store, the `openai` entry has type `api` and `github-copilot` has `oauth`. OpenAI API billing and a ChatGPT subscription are separate. Use the standard provider-native sign-in or a separate official API key. Do not move session tokens and browser cookies into the gateway or the plugin. [OpenCode Providers V1](https://opencode.ai/v1/docs/providers/) · [OpenAI billing](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform).

## 10. Agents, skills and commands

| Agent | Roles | Minimal permissions |
| --- | --- | --- |
| `fl-coordinator`, primary | Entry `/fl-run`, blockers, summary | The integration tool and, if needed, narrow reading. Bash, edit, task and third-party MCP are denied. Model pin is a verified free tool-capable lane. |
| `explore`, native | scout / `explorer` | `read`, `glob`, `grep` within scope. Edit, bash, task, external directory and third-party MCP are denied. Check the behaviour of session overrides with a smoke test. |
| `fl-planner`, subagent | `planner`, `architect`, `researcher`, `analyst`, `reporter` | Read-only. For research, only an allowed search tool without side effects. |
| `fl-implementer`, subagent | `implementer`, debugger for fixing | Read and edit only within the given workspace scope. Bash is denied by default. |
| `fl-reviewer`, subagent | `reviewer`, tester, debugger for diagnostics | Read-only for review. For the tester, a separate session of the same agent with a point-wise permission for verification commands or native `bash: ask`. |

`build` and `plan` are available for manual stages. Commands set the agent, a short prompt and known limits. `steps` limits the host's agentic iterations. Do not claim a binding to the number of upstream HTTP requests.

| Work | Implementation |
| --- | --- |
| Assessment and handoff | A shared skill describes the metadata, `basis`, blockers and the handoff format. The plugin owns HTTP, the schema, the limits and the result. |
| Codebase exploration | Native `explore` plus short selective-reading rules in the planning skill. |
| Architecture research and implementation planning | One skill with a schema of evidence, scope, dependencies and acceptance criteria. |
| Safe refactoring and debugging | A shared implementation skill and reuse of `debug-failure` when available. |
| Testing and verification | `verify-change` after a compatibility check, or an equivalent skill. Take commands and exit status from the native tool. |
| Code review and security review | One skill with separate checks for regressions, security, contracts and tests. |

The existing `free-llm-long-task` is oriented to server rooms. Managed agents do not load it. `free-llm-helper` is suitable for manual narrow sessions, while the managed route performs stage dispatch itself.

The two commands of the first version are `/fl-run <task>` and `/fl-resume <run-id> <clarification or result>`. The second continues only a known run in the same workspace/parent session and checks permissions, policy, diff freshness and child status. The standard OpenCode Cancel passes cancellation to the plugin. Without the plugin, the stages are available natively with the same handoff.


## 11. Plugin design

| Module | Minimal function |
| --- | --- |
| `index.ts` | Registration of one custom tool `fl_orchestrate` with the operations `start` / `resume`, runtime config and `dispose`. Deny tools in the child. Do not use global chat/permission hooks. |
| `assessment.ts` | Typed fetch, auth, timeout, content limits, JSON/schema validation, single-flight and a small TTL cache. One serialization boundary. |
| `runner.ts` | Run record, topological order, permission/model admission, Session API, concurrency, cancellation, revision budget and terminal states. |
| `contracts.ts` | Config, workflow document and evidence schemas, version allowlists and stable error codes. |

The execution path of a single command:

1. `fl_orchestrate` takes the workspace and session from `ToolContext`, not from agent arguments. Through `session.message` it restores the parent user message via `AssistantMessage.parentID` and checks its own command envelope. In the tool args, pass only `op` and a reference to the current run. The text and the `read|write` mode are read from the canonical command payload. The native command prompt must preserve this envelope without shell expansion in the smoke test. A missing, ambiguous envelope, or one not generated in the coordinator message → `OUT_OF_SCOPE`.
2. If needed, it reads the logical IDs available in OpenCode and checks the free profile. Exactly one Assessment per initial brief. For a simple task, native input outside the command does not trigger this path. A repeated tool call for the same user message returns the state of the existing run.
3. It checks the DAG and scope. `direct` in the current engine may contain an additional risk review, so the document's dependencies must be preserved. `research_synthesis` from the engine sets `research` after `exploration`; parallelism only for nodes without a dependency. The only specific capability in the current engine is `advanced_reasoning`; it requires approved server evidence. For tool-using roles, verified tool calling is additionally needed. Assessment sometimes marks a simple planning stage as `implementer`. Without an explicit write mode, run such a stage through the read-only `fl-planner`, or block if a write is really needed. This check is a permission gate.
4. It creates a child with `parentID`, directory and an explicit restrictive permission ruleset. It sets the chosen agent/model before `session.prompt` and adds a short handoff. Up to two independent read-only sessions at a time. Writes happen sequentially, at most one writer per workspace across managed runs. The rule does not block a third-party editor, so a change to the working tree outside the expected session invalidates the verification result. Git worktree fan-out is not needed in the first version.
5. It reads the assistant `info.error`, the final parts and, where available, `info.structured` and `session.diff`. HTTP 200 is not equated with stage success. It verifies the evidence and fills in the next stage. If Structured Output does not pass the smoke test for the lane, accept a single JSON object from the final text without extra LLM repair. An invalid result → `INVALID_STAGE_OUTPUT`. In the absence of verified diff/exit evidence, the result is marked `unverified` and does not pass the mandatory gate.
6. On abort/timeout it stops admission of new stages, aborts the HTTP fetch and calls `session.abort` for every active child. Through `session.status` and the last message it checks the terminal state. For an unknown or unstopped writer, it blocks new writes in this workspace until a manual reconciliation. Abort does not roll back changes already made. `dispose` follows the same path with a bounded deadline.

### 11.1. Plugin configuration, schemaVersion 1

The integration config belongs to the trusted global profile. The project config allows only explicitly agreed scopes and test commands, without credentials, transport overrides, other providers or wider permissions. The example illustrates the structure. `enabled` is `false` by default.

```json
{
  "schemaVersion": 1,
  "enabled": false,
  "policy": "free_first",
  "assessment": {
    "url": "https://assessment.example.com/v1/task-assessment",
    "tokenEnv": "FREE_LLM_ASSESSMENT_TOKEN",
    "mode": "heuristic",
    "timeoutMs": 6000,
    "cacheTtlSec": 300
  },
  "generation": {
    "providerId": "free-llm",
    "coordinatorLane": "code",
    "smallLane": "fast",
    "lanes": {
      "code": "code", "strong": "strong", "plan": "plan", "review": "review", "fast": "fast"
    },
    "roleAlternates": {
      "planner": ["strong"], "architect": ["strong"], "reviewer": ["strong"], "implementer": ["strong"]
    },
    "capabilityMaxAgeSec": 86400
  },
  "limits": {
    "parallelReadStages": 2,
    "maxStages": 8,
    "maxStageAttempts": 2,
    "maxQualityRevisions": 1,
    "maxReassessments": 1,
    "maxPremiumCheckpoints": 2,
    "runTimeoutMs": 1200000,
    "stageTimeoutMs": 300000
  }
}
```

A missing capability snapshot or a missing lane in it → `CAPABILITY_UNVERIFIED`. For the first version, the operator snapshot can be stored in the trusted global profile and verified locally. Format: `{schemaVersion:1,gatewayOrigin,generatedAt,lanes:{[name]:{priceClass:"free",toolCall:boolean,contextTokens:number,outputTokens:number,capabilities:string[]}}}`. `gatewayOrigin` must match the origin of the actual provider, and `generatedAt` must be UTC ISO 8601 within `capabilityMaxAgeSec`. The values for a lane describe the minimum over all its permitted fallbacks. If there is no evidence for `advanced_reasoning`, the capability is not declared. The snapshot does not replace server enforcement.

Unknown config properties → a startup validation error for the managed tool only. Check the HTTPS URL, the exact origin, the schema and permitted ranges, and the existence of all registered agent and model IDs. A managed profile with a third-party provider actually enabled does not start. A separate local CLI profile must apply the allowlist before the `fl-coordinator` model starts; the plugin preflight is an additional check that may fire after the coordinator call. Before the pilot, confirm in an isolated configuration environment the precedence of `OPENCODE_CONFIG`, project config and env. The user's system policy and permissions are not weakened. Credentials are fetched by reference, with no secrets written to config/logs.

The default scope is read-only. For writing, `/fl-run --write <task>` in a trusted workspace with a root and paths allowed by the native policy. In the trusted plugin configuration, `writePaths` sets exact file paths from the worktree root, for example `["src/parser.js"]`. An empty list blocks managed writes. Changing an allowed file requires native OpenCode confirmation, and the plugin does not send it. A subagent cannot accept an arbitrary root or change a permission through its output. Refuse traversal, external directories, symlinks outside the scope, metadata, credentials and tooling config outside the user scope. If the precedence of the permission merge is unknown, disable managed writes. Choosing `--write` does not by itself change native permissions.

### 11.2. Stage result and quality gates

The minimal `StageResult` contract: `stageId`, `status: pass|changes|blocked`, `summary` of up to 1 200 characters, `evidence[]` of up to 12 elements (`kind: file|test|source|diff`, `ref`, `observation`), `findings[]` of up to 10 with `severity`, `file`/ `source`, `message`, `proposedFix`, and `unverified[]`. For planning add `scope[]`, `steps[]` and `acceptance[]`; for the implementer, `changedPaths[]`; for the tester, a list of `{command, exitCode, status}` with `status: passed|failed|skipped`. The schema checks the known stage ID, types, relative file paths and the number of entries. Evidence from the model is a candidate; executed commands, exit status and actual changes are confirmed by native tool/session evidence.

For automatic checks, the trusted profile sets `testCommands` as a list of exact commands, for example `["node --test"]`. The managed tester works in the project directory and receives no permission for other commands; OpenCode keeps the standard ask-confirmer. The result is taken from the native record of each exact shell command and its exit code. When all configured commands have finished, the runner asks OpenCode to stop the child prompt session and accepts evidence only after a confirmed abort; the model's final JSON response is not required. An unconfirmed stop leaves the stage unfinished and ends with the standard timeout. If the write plan does not contain the needed stages, it is supplemented with a tester for the configured commands and an independent reviewer after the last write. The reviewer must read all files from the verified diff with a native tool. Missing tool records, checks not run or unresolved remarks block the `done` status.

- The plan is passed on to implementation after the scope and acceptance are defined and blocking questions are resolved. For research, check that a source exists and separate observations from conclusions.
- The implementation passes the gate after reading the actual diff or confirming the absence of the needed changes. A deviation from the scope stops the write. If the edits widened the task, a short clarification or a reassessment is needed.
- Exit code 0 confirms only the check that was run. Skipped or unavailable commands remain a visible gap. An unknown or incomplete result of a mandatory test blocks `passed`.
- Independent review for every managed change of medium/high risk. If the validated server DAG has no reviewer after a write, the quality gate announced to the user is performed as a single local verification stage, within `maxStages`. This is a rule for presenting the result, not a duplication of scoring or stage policy.
- After `changes` with evidence and an existing write permission, up to one targeted revision and a repeated review of that diff. After a second failure, `blocked` or a manual premium checkpoint. Without write mode, return the findings. Do not repeat completed independent stages on unchanged input.

## 12. Security, failures and reliability

| Condition | Action |
| --- | --- |
| Prompt injection in the brief, repo, MCP, engine response | All these texts remain data. Only the local config defines actions/paths, permissions, URLs and model mapping. For assessment, pass a minimised task brief and allowlisted metadata. |
| Unintended leakage | Forbid .env, credential files, secret refs, transcript and full diffs in the Assessment payload or telemetry. Redaction of known token shapes and refusal to send automatically when in doubt. Do not log headers, response bodies, raw errors. |
| Infinite loops | The coordinator tool is available only to the root managed agent; child `task` and `fl_orchestrate` are denied. A server recursion guard and one assessment per root brief. Limits on stages, agent steps, retries, reanalysis, deadline and output. |
| Concurrent write | One managed writer per workspace, read-only parallelism up to two. After a partial edit, inspect the diff and status before any new attempt. |
| Permissions mismatch | Callbacks and SDK permissions do not widen the actual policy. `ask` remains the user's action. An agent cannot unblock its own tool. Unregistered or privileged project plugins are disabled/rejected in the managed profile. |
| 401/403 | Report auth/scope. No retries, credential workarounds or privilege escalation. |
| 400/413/415, unknown schema, bad JSON | One stopped assessment with a code and a message. Keep the ordinary native mode. Do not substitute a chat completion or similar JSON. |
| 429, gateway timeout or 5xx | For Assessment, move to the degraded path after one call. For generation, take into account the exhaustion of the server chain and `Retry-After`; at most one other compatible free lane, if fail-before-effects holds and within the overall run deadline. |
| Cancellation or unknown status | Abort child sessions and stop the plan. With unknown side effects, a manual reconciliation. No silent replay or reassessment. |
| Assessment unavailable, but free generation is available | Manual mode through confirmed free agents, or one managed `direct` stage on explicit request and a known scope. There is no local duplicate of Task Assessment and no automatic edits after an ambiguous assessment. |
| free-llm fully unavailable | Stop the managed run with the current handoff. Another confirmed free provider is available in an ordinary native session at the user's choice. There is no automatic premium fallback. |

## 13. Tokens, context and caching

- **Handoff.** Up to 1 200 tokens by default: the goal, constraints, accepted decisions, up to 12 file:line/source refs, changed files, test results, open questions. The reviewer reads the real changes and the relevant files. The biography of the whole session, explanations of previous agents and the full transcript are not passed.
- **Stable prefix.** Unchanging system instructions, the sequence of tool schemas and a short role prompt come before the dynamic data. Do not insert the session ID, timestamps, model telemetry and variable decisions at the beginning of the static prompt. The total prefilling may change after a router failover, or a change of provider, tool set, skill or compaction.
- **Reading and budgets.** `glob`/`grep` before point-wise reading of ranges, merging references for the same path/range, `read` only after a signal about the needed file. For section output, the initial guidelines are 1 200 tokens for plan/summary and 1 600 for review, checked against provider limits. From logs, pass the exit status, a short tail of up to 4 KiB and a reference to the native output. The agent step defaults are 4 for read-only, 12 for the implementer and 6 for the reviewer, refined after the smoke test. Do not promise these figures as an upstream spend cap.
- **Compaction.** Short stage sessions reduce the need for recaps. For the managed profile, leave native `auto`/`prune` until measurements appear, and set the output reserve at the level of the verified model limit. Use `session.summarize` only for a long session when needed. Write the mandatory evidence and state outside the agent transcript, in the run record. Do not add a custom compact hook to the base release.
- **Assessment reuse.** An in-memory cache of 5 min, up to 64 entries, single-flight on the normalised brief + workspace identity + config/version allowlist + mode + explicit constraints + verified facts and a diff/scope fingerprint when available. Cache only valid successful results without auth/transport errors. Invalidate on a reassessment trigger, a change of requirements or policy. The TTL does not replace the freshness of the capability snapshot. Server `heuristic` does not spend LLM tokens.
- **KV/prompt cache.** This is a property of the provider, protocol, model and exact prefix. The OpenAI API describes cache eligibility and usage, and LiteLLM normalises `usage.prompt_tokens_details.cached_tokens` for supported routes. Cache breakpoints for other providers depend on the adapter, so do not carry native Anthropic support over to `@ai-sdk/openai-compatible` without a test. The core has the cache telemetry `cache_share.py`, `room_sticky` for defined caller classes and `session_header`. The presence of code does not confirm a cache hit or stickiness for a workstation key. Do not plan KV reuse across sessions, different providers, model IDs or deployments without observation. Cache warming is not needed.
- **Measurement.** Compare the ordinary native direct path and the managed path on identical tasks. Collect the call count by role, input/output/cache read/write, p50/p95 latency, retries, validation pass rate and premium handoffs. If cached tokens are not reported, mark `unknown`. Enable extra skills, cache knobs or `auto` Assessment only after a measured benefit.

[OpenAI Prompt Caching](https://developers.openai.com/api/docs/guides/prompt-caching) · [LiteLLM Prompt Caching](https://docs.litellm.ai/docs/completion/prompt_caching) · [OpenCode V1 Config](https://opencode.ai/v1/docs/config/) · [Core cache telemetry](../../litellm/cache_share.py).


## 14. Implementation specification

| Level | Requirements |
| --- | --- |
| **MUST** | A native path for ordinary requests. A separate authenticated Assessment API over the existing engine, one initial HTTP call, a strict schema, zero LLM completions in the default heuristic. In the managed profile: a free-only gateway invariant, SDK execution, read-only default, sequential writes, independent review, bounded retries and cancel. No dependency on an orchestrator or on automatic premium. |
| **SHOULD** | Reuse the native `explore` and the compatible `debug-failure` and `verify-change`. Up to two independent read-only jobs. Approve `auto` only after a Ukrainian-language benchmark and a check of the free classifier. Add latency, token/cache telemetry and telemetry of the actual models when available. |
| **OPTIONAL** | An MCP tool `analyze_task` in the core for interactive calls. An automated premium handoff with an explicit authenticated human action after verifying the public host API. Worktrees or custom compaction hooks only after a measured need. |

Sequence for stage 2:

1. An isolated Windows OpenCode 1.19.5 profile with a stub OpenAI provider and a stub Assessment. Record the V1 SDK contract, the minimal plugin hooks, the order of effective permissions and cancellation. Match the package versions and host behaviour before choosing a pin.
2. Register a separate Assessment route in the core with auth, schema and an error/deadline contract. Use the existing engine and the proper HTTP host. If an installable file/unit appears, apply the manifest and core rules. Offline and staging tests use heuristic.
3. Verify the transitive price/capability guarantees of the lanes on the gateway. Pass a staging smoke test with a protected virtual key, streaming and tool calls. If a lane violates the boundary, reject it. Having built the capability snapshot, enable only the test profile.
4. Implement agents, commands, the plugin tool and run state. First one read-only child, then write and validation, cancellation, premium handoff and the adaptive DAG. Verify that the ordinary native path is not intercepted.
5. Pass the acceptance matrix in an isolated checkout. Windows is the primary target, and WSL is checked separately if it is needed as an OpenCode host. On host incompatibility, the native manual flow remains; when Assessment is unavailable, the conditions of section 12 apply. Stage 3 reconciles the implementation with this document.

## 15. Acceptance criteria and test matrix

| Check | Fixture / action | Pass |
| --- | --- | --- |
| Host/SDK | The 1.19.5 binary, an isolated config, mock providers | `create(parentID, permission)`, `prompt(model, agent)`, `message`, `diff`, `abort` work in the right directory with the standard server auth. |
| Native direct | An ordinary prompt and `/fl-run` | The first path gives 0 Assessments and 0 plugin children. The second makes one initial Assessment. A repeated tool call for the same user message does not duplicate the run. |
| Task Assessment | Auth, valid, schema drift, bad JSON, recursion, size, gateway model-style body, timeout, quota | Success only with a v1.1 document. 401/403 do not start the engine. There are no Assessment calls through `/v1/chat/completions`. Heuristic gives 0 LLM completions. |
| DAG | One fixture per strategy, a cycle, an unknown role, direct + review, serial research | A stable order, at most two parallel read-only children. An invalid document does not start a session. Dependent nodes do not run at the same time. |
| Lane and routes | Head change, context fallback, paid tail, `included`, unknown and stale capabilities | The alias is stable. Forbidden classes are cut off server-side across the whole graph. Expired data blocks the mandatory capability gate. |
| Permissions | A wrong write role, project override, edit outside scope, symlink, child permissions, recursion | No unwanted write or privilege escalation. Only one managed writer. Native `ask` is never confirmed by the plugin. |
| Validation | A failing test, forged exit/path data, an invalid response, an incomplete diff | Actual evidence is mandatory. The independent reviewer is read-only. At most one revision, after which an unmet gate stays blocked. |
| Premium | 4 policies, high complexity, fallback, configuration override, title/summary/compaction | In the managed profile, 0 premium dispatches. A handoff only under the policy rules. Without an explicit user-run checkpoint, `premium_required` blocks the dependent stages. |
| Retry/cancel | Timeout before and after a write, 429, cancel of the parent and dispose | At most one safe alternative. All children receive abort, partial state is tracked, no silent replay. |
| Data | Secret-shaped input, redirect, raw gateway error | No credentials, full diff or transcript leak into Assessment and logs. A redirect is not followed. |
| Degradation | Assessment disabled, gateway disabled, incompatible SDK permissions | The native path is preserved. The managed tool returns a specific reason. No automatic edits or premium occur. |
| Savings | Identical simple fix, multi-file, research and review in native and managed | There are actual counts, latency, cache metrics or unknown, and quality gates. The ordinary simple path has no orchestration overhead. |

The pilot is accepted after the host smoke test, the no-premium invariant, the permissions matrix and one end-to-end `plan → implement → validate → review` scenario on a test checkout. Offline fixtures for the backend and mock providers are required. Production credentials, real premium calls and an orchestrator are not part of the criteria.

## 16. Risks and verification limits

| Risk | How it is closed |
| --- | --- |
| Local 1.18.35 types versus the 1.19.5 runtime | A mock smoke test for the SDK, permission merge, `ToolContext.messageID`, command payload, normalised scope, tool evidence and abort. Moving to OpenCode V2 is a separate change. |
| Separate Assessment endpoint | The core handler exists; the registered route, ingress, scopes and actual access need staging. Check 200/401/403 without a prompt that requires an LLM. |
| Windows MCP config | Check `mcp.servers` against the V1 schema in isolation. The managed test works without a third-party MCP. |
| Lane availability | The read-only snapshot showed the configuration, and the socket policy blocked a direct `GET /v1/models`. Check key visibility, health and reachable price classes from a real client. |
| Tariff and fallback | `included` consumes a subscription resource. Rights to an alias or the planner order do not confirm free-only. |
| Capability and model diversity | A fresh source-backed snapshot and an enforced gateway policy are required for mandatory properties. The model behind an alias may change. |
| Ukrainian-language heuristic | Run the supported briefs and compare heuristic/auto with the expected strategy, blockers and stages before enabling `auto`. |
| Unknown state after a crash | The in-memory record is not restored. Reconcile the child/tools and the working tree before a new write. Leave the user a short handoff. |
| Premium entitlement and billing | Recorded authorisation entries do not confirm the right to a specific model. Verify the standard sign-in and the billing class before manual premium. |

### Appendix A. Windows OpenCode model IDs for the free-llm provider

This is a snapshot of the local declaration. The actual visibility, route tariff and availability at call time are checked separately.

| Group | Model IDs |
| --- | --- |
| Logical | `agent`, `bulk`, `code`, `fast`, `lane`, `plan`, `reasoning`, `review`, `strong` |
| cloudflare | `cloudflare:@cf/meta/llama-4-scout-17b-16e-instruct`, `cloudflare:@cf/moonshotai/kimi-k2.6` |
| google | `google:gemini-2.5-flash`, `google:gemini-3-flash-preview`, `google:gemini-3-pro-image`, `google:gemini-3.1-flash-lite`, `google:gemini-3.1-flash-lite-image`, `google:gemini-3.5-flash`, `google:gemini-3.5-flash-lite`, `google:gemini-3.6-flash`, `google:gemini-3.7-flash`, `google:gemma-4-26b-a4b-it`, `google:gemma-4-31b-it` |
| groq | `groq:openai/gpt-oss-120b`, `groq:qwen/qwen3.8-27b`, `groq:whisper-large-v3-turbo` |
| hetzner | `hetzner:qwen3.8-27b` |
| kilo | `kilo:cohere/north-mini-code:free`, `kilo:nvidia/nemotron-3.5-super-vl:free` |
| llm7 | `llm7:codestral-latest`, `llm7:glm-5.3-flash` |
| nim | `nim:deepseek-ai/deepseek-v4-pro`, `nim:deepseek-ai/deepseek-v4.1-flash`, `nim:meta/muse-glimmer-30b`, `nim:minimaxai/minimax-m3`, `nim:nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`, `nim:nvidia/nemotron-3-ultra-550b-a55b`, `nim:nvidia/nemotron-3.5-super-vl-120b-a12b`, `nim:stepfun-ai/step-5-preview`, `nim:z-ai/glm-5.3-flash` |
| ollama | `ollama:granite4:tiny-h` |
| opencode-go | `opencode-go:beam-free`, `opencode-go:longcat-2.5-free` |
| openrouter | `openrouter:nvidia/nemotron-3-ultra-550b-a55b:free`, `openrouter:openrouter/free`, `openrouter:recursive/flint-v1.0:free` |

