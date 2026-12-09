# The contract between the core and anything built on it

This repository is a gateway and the tools that decide what a lane means. Everything a deployment builds
around it - a dashboard, an operator panel, a chat or messaging integration, an application host - is that deployment's own opinion
about how to use it, and none of it is required or present here. This document is the seam: what the
gateway promises, in what shape, and what a consumer may rely on.

Everything below is versioned by `version` in each file. A consumer must check it and refuse rather than
guess: a missing field is a bug, a bumped version is a decision.

Current: **version 2** for `usage.json` (2026-09-15), **version 1** for `guard.json`, **version 2** for `health.json` (2026-09-08)
and **version 2** for the `model-watch` report (2026-09-13); together they are contract level 1 (section 0). Section 5 gained the notice hook's command line, `hooks.env`
and `lib/env.py` on 2026-10-18; that is additive, so no file changed version.

## 0. The contract level

One number names the whole contract: **level 1**. A release (`release.toml`, `contract = 1`) carries it, and `tools/release cut` refuses a
release whose `release.toml` says another level than this section. A change to any row below that is not additive raises the level, and a
level change is a MAJOR release. The table is checked by `tests/contract-level.py` against the code that writes each file.

| level 1 | `version` | written by | read by |
|---|---|---|---|
| `usage.json` | 2 | `litellm/model-usage-json` (`CONTRACT_VERSION`) | a consumer outside the core |
| `guard.json` | 1 | `litellm/model-guard` (`"version"`) | a consumer outside the core |
| `health.json` | 2 | `litellm/model-health` (`VERSION`) | |
| `model-watch` report | 2 | `litellm/model-watch` (`REPORT_VERSION`) | a consumer outside the core |

## 1. The endpoints

One port answers both protocols. There is no second proxy and no protocol shim to install.

| protocol | path | auth |
|---|---|---|
| OpenAI | `POST /v1/chat/completions`, `GET /v1/models` | `Authorization: Bearer <key>` |
| Anthropic | `POST /v1/messages` | `x-api-key: <key>` (or `Authorization`) |

Measured on 2026-09-08 from a host with no core files on it: `200` on both, and `403 key not allowed to
access model` when a restricted key names a paid lane.

**Model names are lanes, not models.** `code`, `review`, `reasoning`, `plan`, `fast`, `bulk`, and `interactive` and `strong`
(the full list, with what each is for, is [tiers.md](tiers.md)) - what serves a
lane changes whenever the measurement changes, which is the point. One alias exists for consumers that
cannot follow that:

* `lane` - re-pointed by `model-guard` at whatever it last measured as working, and never at a model in
  `agent_unfit`. This is the name a client should use unless it has a reason not to.

A reply may open with a `thinking` block: the free heads reason out loud, and the answer is in the `text`
block after it.

**Keys.** The master key stays on the gateway host. A consumer gets a virtual key with its own model list,
rate limit and budget (`workstation-key` issues one). A key naming a model outside its list gets `403`; over
its budget it stops. This is what makes it safe to hand the endpoint to a laptop.

**The paid client key.** `workstation-key --paid --budget <USD>` issues the one key that may call a `<lane>-paid` variant (policy `paid_variants`;
role `paid: only`): alias from the host setting `PAID_CLIENT_ALIAS` (default `client-paid`), a model list of the `-paid` variants plus the free lanes and
names, and a LiteLLM budget (`--budget`, `--budget-duration`, or the settings `PAID_CLIENT_BUDGET` / `PAID_CLIENT_BUDGET_DURATION`) that is required: the tool
refuses to issue the key without one, because the budget is the only ceiling on the money. The callback `paid_variant_gate` (listed first in
`litellm_settings.callbacks` once a policy opts a variant in) refuses every other caller of a `-paid` lane - a room's key, a free workstation key, the
master key - with a `403` and a sentence, fail-closed, and journals each refusal (`PAID_VARIANT_LOG`, default `/var/lib/litellm/paid-variant-refusals.jsonl`).

## 1b. The `task-analysis` door

The same port answers the **Task Analysis Engine**: a stateless decision engine that reads a task
(text plus optional structured metadata), scores five independent characteristics (1–5), decides
decomposition, and returns a versioned JSON document — the strategy, the stages with the lane each
wants, the findings, and where a premium model would earn its place. It does not run tasks, start
agents, keep state, or touch the caller's files. Full behaviour: [task-analysis.md](task-analysis.md).

| how | request | answer |
|---|---|---|
| HTTP | `POST /v1/chat/completions`, `model: "task-analysis"`, the user message is the request (a JSON object with `task`, a JSON string, `{"mode": "heuristic" | "llm" | "auto" | "model"}` (`model`: section 1d), optional `context`, optional `classifier`) | `200` the document, or `400` the engine's words (bad shape, over the limit, recursive) |
| CLI | `task-analysis`, the request on stdin | the document on stdout; exit 0 / 1 (refused) / 2 (usage) |

`task-analysis` is an **alias, not a lane** (the planner writes it into
`router_settings.model_group_alias`, pointing at `fast`): it takes no head, no measurement, no
rating, and no lane's behaviour changes. On a host where the callback is not installed the name
degrades to a cheap `fast` completion — never a refusal. A task that names this endpoint is refused
before any scoring (no recursive analysis). A request may override only the classifier's **name**
(`classifier.lane` / `classifier.model`); the host's allowlist, quotas and limits are read from the
host, not the request.

Request `context.has_images` (bool, optional): the caller attached images. When `true`, the stages
that read them (implementer, planner, architect) carry `"vision"` in `required_capabilities` and
`signals` gains `images_attached`; absent or `false`, the document is unchanged.

Role selector inputs (optional, additive; they live beside `context`, so the ratings of a request that does not send
them are unchanged). `affected_files` stays an integer count; the names come in `paths`:

| key | type and bounds |
|---|---|
| `context.paths` | array of relative file paths, at most 200, each at most 300 characters; an absolute path, a drive letter, a `..` segment, a control character or a non-string entry is dropped (counted in `limitations`), duplicates are read once |
| `context.has_tokens` | boolean: the project has design tokens / a design system |
| `context.has_preview` | boolean: there is a preview, a demo or a runnable app |
| `context.onbase_red` | boolean: the task's check is red on the base (read and carried; no catalogue rule asks for it yet) |
| `context.readiness_gap` | array of known gap names: `no_acceptance`, `no_check` (other names are dropped and named in `limitations`) |

An absent input is an unknown, never a guess: a catalogue rule that needs it does not fire. A value of the wrong type is
dropped and named in `limitations`, not an error. An unknown `context` field is still dropped.

The document (`schema_version` 1.1, `policy_version` 1.2; adding a field is free, changing or
removing one bumps a version):

```
schema_version, policy_version
analysis       task_type, complexity, risk, scope, uncertainty, verifiability,
               decomposition, confidence, [premium_tier_constraint]
recommendation strategy, premium_checkpoint, stages[]
  stages[]     id, purpose, role, depends_on, recommended_lane, model_tier,
               required_capabilities, validation, escalation_conditions, difficulty
roles[]        {role, reason, [scope], [before]}: roles added beside the stages (additive, `policy_version` 1.2)
catalogue_version  the version of the role catalogue the rules came from (null when it could not be loaded)
findings[]     type, severity, basis (observed | inferred | unknown), message,
               [evidence], [suggested_action]
missing_information[] {question, blocking}
reassessment_triggers[]
metadata       analysis_mode, llm_used, fallback_used, classifier_selection,
               classifier_lane, classifier_model, classifier_seconds
signals[]      the heuristic facts about the text and metadata
limitations[]  the limits of this reading itself
explanations   decomposition, strategy, premium_checkpoint (the sentence per verdict)
```

`stages[].difficulty` (`light` | `normal` | `heavy`, additive, P8-6): the one classification of a
stage's difficulty, owned by the core so the plugin and any other consumer read the same answer. Rule
(module data `DIFFICULTY_*` in `task_analysis.py`, no model call, deterministic): `heavy` when the run's
complexity >= 4, risk >= 4, or files > 10 (`context.affected_files`, else the files the brief names) -
every stage of such a run, a reviewer or planner too; `light` when complexity <= 1, scope <= 1,
risk <= 2, files <= 3 (an unknown count does not block) and the role is implementer, tester or
reporter; otherwise `normal`.

`roles[]` (both `heuristic`/`llm`/`auto` and `model` mode): the rules are the role catalogue's own
(`litellm/role_catalogue.json`, [`docs/orchestration/07-roles.md`](orchestration/07-roles.md) section 5, a design record: the catalogue file and this section are authoritative), evaluated over the facts of the request and
the reading, never by a rule written in the engine. An entry is `{role, reason}`: `reason` names the rule and the
inputs that fired it (a path rule names the matching files). `scope` (`rig`, the value for the room-client side, or `plugin`) is present only when the
rule is limited to one consumer, who keeps the entries that are unscoped or his own; `before` names the role the entry
goes before. A role that is already a `stages[].role` is never repeated, a disabled role is never listed. The path
classes are the catalogue's `path_classes` (`roles.ui_paths`, `roles.security_paths`); `task_analysis.analyze` takes an
optional `path_classes` argument that replaces either (the engine reads no policy file of its own). What the engine
does not know is not a fact: no request field carries `always_on_write`, `visible_behaviour_unchecked`,
`routes_touched`, `new_dependencies`, `has_vision`, `qa_only_cases`, accessibility, performance, public-API or docs
signals yet, so a rule that needs one of them does not fire. In `model` mode the model's own `analysis` numbers decide
nothing and are not facts (`risk_min`, `verifiability_max` do not fire there); the decided kind, the security-words
flag and `context.tests_available` (or `project.test_harness`) are. In the other modes `verifiability` 3 is the
baseline for a task with no stated check, so the `analyst` rule (scope `rig`) is often present: filter by `scope`.

The metadata carries what was **actually used** (the lane/model the classifier ran on, its
seconds), not only what was asked; an unknown stays `null`. The classifier is its own model
choice, independent of the models it recommends (`TASK_ANALYSIS_CLASSIFIER_*` in hooks.env);
a model failure degrades to the heuristic reading with the reason in `limitations`, never an
error to the caller.

## 1c. Gateway lane capabilities

The opt-in Task Assessment HTTP service also exposes `GET /v1/task-capabilities`,
authenticated with its existing bearer token, or with a client's generation key (below). It reads the gateway configuration,
model catalog and tool-call measurements. It runs no inference and changes no lane. The service caches the built response
in-process for `TASK_CAPABILITIES_CACHE_SEC` seconds (default 30, 0 disables);
authentication is checked on every request and failures are never cached.
The planner publishes the cards into guard.json with a `configDigest` (SHA-256 of the lane rows and fallback/alias maps they were computed from); the
service serves them only while that digest matches the current config, and builds fresh cards otherwise.

The response has `schemaVersion: 1`, `gatewayOrigin`, UTC `generatedAt`, and
`lanes` keyed by alias. Each lane contains `priceClass`, `toolCall`,
`contextTokens`, `outputTokens`, `capabilities`, `deploymentCount`, and
`fallbackGroupCount`. Ordinary, context-window and content-policy fallback edges
and `model_group_alias` mappings are traversed, including cycles. A lane is `free` only when every reachable
deployment is stamped free. Mixed price classes produce `mixed`. Missing groups
produce `unknown`. Missing tool evidence or numeric limits prevents admission.
Limits are the smallest supported limits across reachable deployments.

The planner computes the cards when it writes a plan and publishes them as guard.json `lane_cards` (section 3); the door serves that document while it is
fresh and builds the same document itself otherwise. `schemaVersion` stays 1; every field below is additive and a client that does not know one ignores it.
Per lane, besides the fields above:

- `band`: `free` (every reachable deployment's class is free), `included` (all included), `priced` (all in {included, priced}, some priced), `mixed` (free
  together with a paid class) or `unknown` (an unknown class, or an incomplete graph). `priceClass` is unchanged.
- `contextTokens` and `outputTokens` are the guaranteed figures: the minimum over the whole graph, 0 when any figure is unknown. `headContextTokens` is the head
  deployment's context; `limitsComplete: false` says a figure in the graph is unknown (so `contextTokens` is 0).
- `families`: the model families (same weights at any provider) of the reachable deployments in chain order, head first, without repeats.
- `basis`: per `toolCall`, `contextTokens`, `outputTokens`, `advanced_reasoning`, `vision` the weakest source over the graph, weakest first:
  `unknown` < `declared` (the provider's catalogue) < `configured` (the deployment's `model_info`/params) < `inherited` (`<field>_inherited_from`) <
  `measured_direct` (`tools_ok_direct`) < `measured` (the gateway bench verdict).
- `capabilities` holds `vision` only when every deployment states `image` in `input_modalities`.
- `checkedAt`: the newest time of the evidence read (catalogue, bench), else `generatedAt`.
- `variantOf`: for `<base>-free` / `<base>-paid` when `<base>` is also a lane, the base name.

Top level, apart from `lanes`: `publicModels[]`, one entry per public `<account>:<model>` name with `id`, `band`, `contextTokens`, `outputTokens`, `toolCall`
and `basis` (`toolCall`, `contextTokens`, `outputTokens`). The whole document stays under 128 KiB.

The OpenCode plugin fetches this endpoint on first use and rechecks it after five
minutes when settings are opened or a new run starts. It atomically caches the
response under the user's OpenCode config directory. A failed refresh can use a
cache within `generation.capabilityMaxAgeSec` (default 24 hours). Expired data
cannot admit gateway stages. The token and provider credentials are absent from
the response and cache.

A generation key (a client's LiteLLM key) is accepted on this GET only. The door checks it with one loopback `GET <LiteLLM>/v1/models` (base from
`ASSESSMENT_LITELLM_BASE`, default `http://127.0.0.1:4000`; 3 s, no redirects) and answers the same document restricted to the lanes that call
returned, minus gated lanes (the `lane_roles` pools `presiding`, `last_resort` and `paid_by_design`: `lead`, `last-chance`, `plan-paid` and any `-paid` variant, except that a `-paid` variant card is shown to a key whose own `/v1/models` list names it - any key whose model list includes a `-paid` lane (the paid client key, but also e.g. the master key) sees the card, and `paid_variant_gate` still refuses every other caller's calls; lanes with `client: "no"` such as `plan`, `review`, `bulk` stay visible because workstation keys use them), with `publicModels`
restricted to the returned ids. A rejected key is 401 `UNAUTHENTICATED` (remembered 60 s, so a repeat does not reach LiteLLM); LiteLLM unreachable is 503
`ASSESSMENT_UNAVAILABLE` (never the full document); more than 4 concurrent checks is 429 `RATE_LIMITED`. Results are cached 60 s under an HMAC of the key
with a per-process salt in a bounded LRU; the key is never logged. `POST /v1/task-assessment` still takes only the assessment token (a generation key is 403).

## 1d. Assessment mode `model` (the model decides, code only extracts facts)

`mode: "model"` (engine and `POST /v1/task-assessment`; the other modes are unchanged and ignore everything below).
Code extracts **facts** only: the files the brief names and their count (`context.affected_files`, else
`context.project.files_affected`, else the named files), URLs, images (`context.has_images`), the brief's size, a
security-words flag, and the caller's `context.project`. The **model** decides `kind`, `writes` and `difficulty`
through the same classifier call path as `auto` (`TASK_ANALYSIS_CLASSIFIER_*`: lane, model, key, timeout, retries),
one completion, a language-independent prompt that carries the facts. Its answer is one closed JSON object, validated
strictly (exactly these keys, any other key or type is a failure, never repaired):

```
{"kind": "research|review|plan|debug|change", "writes": true|false,
 "difficulty": "light|normal|heavy", "confidence": "high|low",
 "reason": "<short>", "questions": ["<what would change the answer>", ...]}   // questions optional, at most 3
```

A pair that contradicts itself (`change` with `writes: false`) is treated as no decision. `research`, `review` and
`plan` with `writes: true` are valid (a test that confirms a finding, a probe script, the report or plan file): the
stages stay the read-only template and the caller adds the writing stage. **Stages** come from five fixed templates; every stage's `difficulty` is the model's, except
planner, reviewer and debugger (never `light`: light becomes `normal`) and every stage is `heavy` when the facts say
more than 10 files:

| kind | stages |
|---|---|
| `research` | researcher |
| `review` | reviewer |
| `plan` | planner (always planner; there is no architect flag) |
| `debug` | debugger (read-only) -> implementer -> tester; the implementer and tester only when `writes` |
| `change` | planner (omitted when `light`) -> implementer -> tester -> reviewer |

Added to the document (additive; `schema_version` stays 1.1):

```
task      kind, writes, difficulty, classified_by ("model" | "user" | null), confidence ("high" | "low" | null),
          reason, needs_input (bool), [suggested {kind, writes, difficulty}], [project_facts]
metadata  analysis_mode "model", llm_used, fallback_used (always false: there is no heuristic fallback), classifier_*
analysis  derived from the decision and the facts so the shared shape holds (they decide nothing)
```

**No decision -> questions, not a guess.** When the classifier failed (unreachable, timeout, invalid or extra-key
output), answered `confidence: low`, or contradicted itself, the answer is still a valid `200` document: `task.kind` and
`task.writes` are `null`, `task.needs_input` is `true`, `missing_information` carries three **blocking** questions in the
shape the plugin accepts (`{id, question, header (<= 30 chars), options: [{label, value, description}], blocking: true,
recommended}`): `Task kind` (the five kinds), `Change files` (`yes` / `no`), `Difficulty` (`light` / `normal` / `heavy`).
Each question has a stable machine `id` (`kind`, `writes`, `difficulty`) and each option a machine `value` (the kind
name; `true` / `false`; the difficulty name), so a caller maps an answer without reading any text: the `header`,
`question` and `label` are for display and may be shown in any language. `id` and `value` are additive; the other
fields are unchanged.
`recommended` is the classifier's low-confidence answer when there was one, else `null`. The only stage is the read-only
placeholder `await-classification` (a researcher; the run is blocked until the questions are answered).

**Passing the answers back.** `context.classification: {kind, writes, difficulty}` (all three, a real boolean, a
non-contradictory pair; anything else is `400`). When present it is used as it stands (`task.classified_by: "user"`,
`confidence: null`), no classifier is called and no classifier needs to be configured. It is read **only in `mode:
"model"`**; in `heuristic`, `llm` and `auto` it is ignored (not validated, never a `400`, the document is byte-identical).
A bad request-level `classifier` override (a name the host cannot resolve) is a `400`, not a `503`.

**Free-text answers.** An answer that is not one of the offered options is never parsed by words (by the engine or by
the plugin): it is passed back as `context.classification_notes: [{field, answer, value}]` (`model` mode only, at most 3
entries, one per `field` in `kind` | `writes` | `difficulty`, `answer` a non-empty string clipped to 500 characters;
`value` is the canonical value when the answer was an offered option (the user's own decision, it sticks over the
classifier's), else `null`; anything else is `400`). The classifier model reads the answers (the same text given for
several fields is shown once, marked as data) and decides as for a plain brief: a decision, or the blocking questions
again. Ignored when `context.classification` is present; ignored outside `model` mode. With no classifier the door
answers `503 CLASSIFIER_UNAVAILABLE` as always, and the caller keeps the fields unresolved and asks the questions again.

**No classifier at all.** When the host has no classifier (no lane or model resolves, or the gateway key is not
readable), the door answers `503` with the stable code `CLASSIFIER_UNAVAILABLE` and a sentence; never a heuristic guess.

**The shared facts contract, `context.project`** (the plugin and any other consumer send the same object; `model` mode only; counts and
short ids, never file contents or names the brief does not already carry). Unknown keys are ignored; a key of the
wrong type or out of bounds is dropped and named in `limitations` (`context.project.<key> ignored: ...`), never an error:

| key | type and bounds |
|---|---|
| `files_total` | integer 0..10000000 |
| `files_affected` | integer 0..100000 (`context.affected_files` wins when both are sent) |
| `languages` | at most 8 ids, `[a-z0-9+#._-]`, 1..20 chars each (lower-cased, sorted) |
| `test_harness` | at most 8 ids as above, 1..30 chars (`pytest`, `npm-test`, `make-check`); `[]` means "none detected" |
| `commits_recent` | integer 0..1000000 |
| `repo_size_kb` | integer 0..100000000 |
| `has_ci` | boolean |

The facts go to the classifier prompt as input. Deterministic fact rules: `files_affected` (or `affected_files`, or the
named files) above 10 makes every stage `heavy`; a `test_harness` list sets the `tester` stage's `validation` to run that
check and replaces the `coverage unknown` finding with the known state; `test_harness: []` makes the document say so (an
`observed` testing gap, and the tester's validation asks for a manual check and the list of what was not verified).

## 1e. The fl-orchestrate problems journal collector

The OpenCode plugin `fl-orchestrate` records the problems it meets (something did not start, did not recover, a limit was hit, a command
was refused, access was missing, the gateway answered an error) together with a proposal when one is known, and - best effort, never
blocking a run - sends each folded entry here at most once per fingerprint per hour. The Task Assessment door serves it on the same port and
with the same bearer (the assessment token; a generation key is 403) as `POST /v1/task-assessment`; module `orchestrate_problems`.

| call | what it does |
|---|---|
| `POST /v1/orchestrate-problems` | accept a batch; body at most 64 KiB (413 `PAYLOAD_TOO_LARGE`, refused before the body is read), `Content-Type: application/json` (415), a malformed body or shape is 400 `INVALID_REQUEST`; 200 `{"accepted": N}` |
| `GET /v1/orchestrate-problems?limit=N` | the folded entries, newest `lastSeen` first (default 50, at most 200, trimmed to fit the 128 KiB response bound): `{"problems": [...], "total": T, "returned": R}` |

Request: `{"schema": 1, "client": {"name", "version", "platform", "machine"}, "problems": [ ... ]}` with 1..50 problems. `machine` is a hash (8..64
hex), never a user or host name. Each problem: `fingerprint` (16 hex: the client's digest of kind + code + normalized message), `kind`, `code`,
`message` (at most 300 characters; no path beyond what the client already replaced), `count` (the occurrences since that client's last send),
`firstSeen`, `lastSeen` (ISO UTC, `2026-11-25T10:00:00Z`), `source` (`runner`, `stage` or `setup`), optional `suggestion` (at most 300), `role`,
`lane`, and `examples` (up to 3 run ids). Credential-shaped text in a message or proposal is stored as `[redacted: credential-shaped text]`.

Store: one JSONL file, `orchestrate-problems.jsonl` in the etc directory (the one place the unit may write; `ORCHESTRATE_PROBLEMS_FILE`
overrides), mode 0600, one fsync'd line per received problem under a path lock. Past 2 MiB it is folded to one line per fingerprint (the
newest 1000 kept) and replaced atomically. Folding is by fingerprint: `count` is the sum, `firstSeen` the earliest, `lastSeen` the latest, the
three newest example run ids, the latest message and proposal, and `machines` (GET shows the number of distinct machines, at most 50).

## 2. `/etc/litellm/usage.json`

Written by `model-usage-json` (every 15 minutes is a sane schedule, but the schedule is the consumer's).
What was spent, on what, and against which ceilings.

```
version        2
written        epoch seconds
hour, day      {"rows": [...], "totals": {...}}   the spend log, grouped
  rows[]       alias, served, calls, failed, avg_s, tok_in, tok_out, spend
history[]      hour, calls, failed, tok_in        25 hours, for a chart
failures       {"hour": {...}, "day": {...}}      counts by error class and message
  rows[]       alias, reason, message, failures, tok_in
  reason       the exception class LiteLLM recorded
  message      the text underneath it, which is the part that names a cause: one line, redacted (a key, a
               ciphertext or a run of 16+ hex characters is replaced by a placeholder), up to 200 characters
limits         caps, paid, purse, rows
  rows[]       lane, kind, known, lane_on, percent, ceiling_percent, resets_at, note
  lane_on      the policy's own `paid:` switch for that lane (a lane with no entry, such as a free band, is true)
  purse        {window: {percent, resets_at}} of the first basket that has windows given as a share used
lanes          {basket: {lane alias: links}}: which lanes each provider is a link of, from the router's config
               (additive, no version bump)
allowances[]   provider, policy_name, served_as, free, auto_routed, calls, failed,
               tok_in, percent, day_capacity, request_cap, rpm, source,
               day_start, resets_at, day_zone, day_label   (the last four added 2026-10-20, no version bump)
  auto_routed  the basket is in the policy's top-level `enabled:` list. Not "this provider is switched on": a paid
               subscription lane is rightly absent from that list while carrying the day's traffic
cooldowns      the router's own cooldown list, `model-cooldowns --json` (additive, no version bump)
  known        false when it could not be read: unknown, not "nothing cooled"; `why` says which
  checked      epoch seconds the list was read; every `back_in` / `remaining` is from here, not from `written`
  deployments[], lanes_out{}, chains_out{}, clamped_recent[], holds{}   what is cooled, per lane and per chain
served         {day, week, window_hours, families, min_share}, or {error}: who answered each room lane's successful
               calls. `day` / `week` are {lane: {ok, total, dominant, dominant_share, serves, models[]}}; a consumer
               must not read `dominant` of a lane whose `serves` is false. Freshness is the snapshot's `written`
room_share     {"hour": {...}, "day": {...}}: the spend log split by what names the caller: total, room (a `room-*` key),
               bridge, healthcheck, other, and share_pct (room / total, null when the window is empty)
  bridge       calls whose key alias fits the host's `SERVICE_CALLERS` patterns (hooks.env or the environment; a
               chat bridge or a scheduler on its own key). 0 when the host sets none, which is the default
error          "" when the read succeeded
```

**Version 2 (2026-09-15)** renamed two fields and nothing else: both were called `enabled` and answered different
questions, `limits.rows[].enabled` (the paid switch, now `lane_on`) and `allowances[].enabled` (auto-route membership,
now `auto_routed`). Version 1's spelling is not written any more. `failures[].message`, `lanes`, `cooldowns` and `served`
were added without a bump: a field a consumer does not know is ignored, so a strict superset does not change the version.

`resets_at` is what a consumer should show instead of inventing a countdown: allowances reset on the
provider's clock, not ours.

An allowance row counts `calls` and `percent` in the provider's own day: `day_start` and `resets_at` are the epochs of its midnight,
`day_zone` the IANA zone the registry gives it (`adapter.day_zone`, with the page that says so in `adapter.day_zone_source`; null = UTC, the
default) and `day_label` the same in words. A provider whose allowance resets at midnight Pacific time is counted from there, not from 00:00 UTC. Every reset, pause and "today" of the core is read from the same helper (`litellm/day_window.py`): a `paused:` entry's `retry_after` is a date of the provider's calendar, a per-day hold ends at the end of its day, and a zone with summer time has days of 23 and 25 hours. `adapter.day_zone` may also be `rolling:<hours>`: an allowance counted over the last `<hours>`, which has no calendar date (its date key is the UTC date).

## 3. `/etc/litellm/guard.json`

Written by `model-guard`. **The lanes as an agent experiences them**, which is not what an HTTP status says:
a model can answer `200` with tokens that are not text, or write a tool call as prose, and both are failures
for an agent and successes for a status counter.

```
version           1
written           epoch seconds
lanes{}           per lane: verdict, seconds, served, detail, checked, evidence
  verdict         ok | slow | prose | garbage | dead
  evidence        "traffic" | "probe 8k" | "probe 25k"   - how it was decided
usable_lanes[]    lanes with verdict ok or slow
agent_lanes_ok    true when any lane is usable
dead_lanes[]      lanes this guard measured and found not answering (a lane it does not measure is unknown, not dead)
gateway_down      true when the gateway itself is down rather than a limit; written on every pass, so a healthy one clears it
recommended_lane  the lane a consumer should use for agent work
recommended_unfit true when that lane answers but cannot carry a loop
paused_until      epoch: nothing answers; wait, do not start work
paused_reason     one sentence, for a human
floors{}          the quality floor per tier, as the policy has it
floor_original{}  where each floor started, so a restore cannot invent a number
actions[]         what this pass changed: deny | floor | floor-restore | pause | resume | alias
```

Five more keys are written by `model-plan`, not by `model-guard` (which keeps them when it rewrites the file): `served` and `degraded` (who answered each
lane over 24 h and 7 days, and which lane's head or real server the index does not back) and

```
lane_floors{}     version 1; written (epoch seconds); lanes{}: per lane, the floor the planner admits a head by
  floor           the rating a head must reach (`min_quality`), null when the lane has none (too few rated routes)
  category        the rating it is read in (overall, agentic, coding, reasoning)
  source          pinned (a number the policy or the shipped default states) | derived (this run's quantile of the pool) | none
  why             the sentence the planner's report prints
```

and, written by `model-plan` the same way:

```
lane_roles{}      version 1; written (epoch seconds); lanes{}: per lane of the role table, whether a person's own tool may call it
  client          agent (an agent loop with tool calls) | think (a hard question, a few calls) | quick (a short chat, no tools) | no (closed to clients)
  shape           loop | decisive | single_shot
  tools           true | false | null (no rule)
  category        the rating the lane is judged on
  why             the sentence that says why the lane is open or closed, from the role's own fields
  patience        seconds a person's client waits on the lane (its chain ends inside them), null for a room's 300 s
  rooms           false: a room's key may not call the lane (`room_gate`), true otherwise
  room_roles      optional, additive: present only when the operator's policy `roles:` entry names room roles (today `ui-reviewer`); the lane stays closed
                  to a room's first attempt (`rooms` false, not in the `loop` pool) and only a room of one of these roles may read it as its own. Absent otherwise.
  paid            any | tail (only behind every free row) | no: where a priced row may stand on the lane
  paid_by_design  true: no free model is expected on the lane
  steps           true: a call is a room-sized agent conversation
  few_calls       true: one completion per call, a few a day
  pools[]         the pools (below) the lane is in
pools{}           {pool: [lane, ...]}, each in the pool's own order (a caller that takes one lane takes the first): work (a room works a task on it and is
                  moved between them sideways), start (where a room starts when nothing routed it), escalation (the rung a work-lane room escalates to),
                  resolver (where a conflict resolver works), presiding (the strong single-shot lane), review (every lane a review may run on, preferred
                  first), static_review (a review round's rotation), paid_rung, last_resort (the pay-as-you-go queue), and from the role fields:
                  agent_review (the review lanes a room runs steps on), loop (a room's own agent loop), client, paid (paid is not `no`), paid_by_design
```

and, written by `model-plan` after each config it writes:

```
lane_order{}      version 1; written (epoch seconds); lanes{}: per lane of the config, its links in the order the config holds them, head first
  alias           the row's `model_name` (the lane, then `<lane>-fb1`, ...)
  provider        the account the row is filed under, null when nothing names one
  model           the row's `litellm_params.model`
```

and, written by `model-plan` after `lane_order` (additive; guard.json stays version 1; `model-guard` keeps it like the other planner keys):

```
lane_cards{}      version 1; written (epoch seconds); lanes{}: per lane, the card `GET /v1/task-capabilities` serves (section 1c);
                  gatewayOrigin, generatedAt; publicModels[]: the public `<account>:<model>` names, each with the same figures
```

The door serves `lane_cards` while `written` is at most `TASK_CAPABILITIES_CARDS_MAX_AGE_SEC` old (default 86400) and the key holds lanes; otherwise it builds the
document from the config and the evidence as before.

usage.json `lead.queue` and `last_chance.queue` list the lane's providers in this written order (`place` 1 = the head's provider, `order` the policy's number), then a
marked provider with nothing written (`place` null).

A client key's `models` are the lanes whose `client` is not `no`. Every `model_list` row also carries `model_info.client` (its lane's value) and `model_info.price_class`
(`free` | `included` | `priced` | `unknown`, from `identity.price_class`; `unknown` is never free, and an `included` row is written at cost 0 like a free one).

A row a new room of its lane may start on (`room_start`, docs/policy.md) carries `model_info.room_start` (`{equal, rating, outcome, thompson}`: the weight of
each mode, every one > 0, and `beta: [a, b]`, the link's Beta posterior of its merge share on the lane); a lane not spread carries none, and its absence
means "the head, as before". A request the rule covers carries `spend_logs_metadata.fl_room_start` on its spend-log row: `mode` (equal | rating | outcome
| thompson | off), `home` and `home_model` (the link the room comes back to), `start` (the group the request was started at), `fit` (how many links the set
had), `first` (true when the room had no pin before it), while `outcome` or `thompson` is shadow `shadow` and `shadow_model`, and under `thompson` `draw`
(the draw of the link picked, or picked in shadow). All of it is additive. The planner reads the posterior's evidence from the outcomes store
(`model-outcomes.json`, a store a consumer's tooling writes, when the host has one): `since.lane_starts[lane][route]` = `{rooms, merged_rooms}` - each room of the lane counted for the
route it STARTED on, deleted rooms included - when the store carries it, else `since.lane_routes` (the route that served most of the room). On a spread lane `served`'s dominant model is no longer expected to hold half of the calls: a
reader that asks "does the lane's planned set serve it" sums the shares of the set's models (`lane_served.serves(row, families)`); the `degraded`
flag means what it meant.

`floors{}` above is the policy's pins as `model-guard` steps them; `lane_floors` is the number each lane is actually held to, derived floors included
(`code`, `review` and `reasoning` carry no pin). A reader that needs one lane's floor reads it here and treats a file older than a day as absent.

Two rules a consumer must honour:

* **`paused_until` in the future means do not start work.** Not "retry harder" - the allowance is spent and
  the reset time is in the field.
* **`recommended_unfit: true` means hold too.** The lane answers; it will abandon a task in minutes. This
  is what "answers but cannot carry a loop" means. A consumer may choose differently - but knowingly.

## 3b. `/etc/litellm/health.json`

```
version           2
written           unix seconds
windows           {fast_minutes, slow_hours, min_attempts, broken_floor}
client_faults     {day, window, reasons{}, note}   failures that never left the proxy: ours, not a
                                                   provider's - a malformed header, a missing key
routes            { "<basket>|<model>": {
  basket, model
  ok_24h, attempts_24h, kinds_24h{}       the day: answers, attempts, failures by kind
  ok_window, attempts_window, kinds_window{}
  yield        answers / attempts          **what orders the queue**: a route that answers nothing is
                                           worth nothing, whoever's fault that is
  blame        broken / (answers+broken)   **what may rest it**: only failures the model or its
                                           endpoint caused (`broken`, `empty`, `hung`)
  blame_lower  the Wilson lower bound of blame, so a small sample cannot produce a verdict
  factor       0.5 + 0.5 * yield           what `model-plan` multiplies a score by
  ceiling      an upper bound on the input this route accepts, from a provider-side 413 only
  mean_completion, tiny_answers, answers_chat
                                           the short answers (`tiny_answers` are the short `empty` ones);
                                           `answer_note` is no longer written (2026-10-26)
  client_gone_24h                          calls the client hung up on while an earlier link held
                                           them: charged to nobody (optional)
  rest_until, rest_reason, rests_today, rest_day
} }
```

The failure kinds are the log's own classification, not a text match: `throttled`, `too_big`, `payment`,
`entitlement`, `auth`, `gone`, `broken`, `other`. Two more come from rows the log calls `success`: `empty` (3
tokens or fewer back for a question of 2000 or more, from a text model, or an answer that is a tool call written as text when the request offered tools: the gateway stamps it `spend_logs_metadata.fl_text_tool_call`) and `hung` (the client hung up with
nothing back while this route's own link held the call). `broken`, `empty` and `hung` count against a model.
A failed attempt that was followed by another leaves no row of its own in the spend log; the gateway stamps it
on the request's row (`spend_logs_metadata.fl_failed_links`) and its `broken` ones count for the route that
failed. All of this is additive under version 2: new kinds in the open `kinds` maps, one optional field, and
`answer_note`, which was only ever written for an outlier, is no longer written.

A consumer must check `version` and refuse rather than guess. Version 1 existed briefly and was wrong in
two ways worth recording, because both are easy to reintroduce: it classified failures by regexing
`metadata::text`, where LiteLLM writes the *keys* `error_rate_limit_type`/`error_rate_limit_category` on
every failure - so every failure read as a rate limit and `broken` was unreachable; and its windows
compared a naive-UTC `startTime` against a local `now()`, so the 30-minute window selected nothing at all.

## 3c. `/var/lib/model-watch/report.json`

Written by `model-watch`. This is the file the split is *for*: the measurement is here, and nothing in this
repository sends it anywhere.

```
version          2
written          epoch seconds
day              "YYYY-MM-DD", the measurement's own day, so a consumer need not guess a timezone
gateway          the base URL that was measured
problems[]       one sentence each: a lane answered by something other than its primary, an alias that
                 is not in the config, a link that answers nothing, a chain that was pruned
throttled[]      rate-limited right now. Separate from problems on purpose: a spent allowance and a
slow[]           timed out.          dead model both stop work, but only one needs the chain changed
money[]          a paid alias past 80% of its ceiling today
lanes{}          per lane, what was measured:
  ok             true when the lane answered at all
  primary        the model configured first in the chain
  answered       the model that actually answered        (ok only)
  on_primary     answered == primary                     (ok only)
  kind, error    why it did not answer                   (not ok only)
  seconds        how long it took
deep             true when every link in every chain was swept, not only the lane heads
pruned[]         {alias, removed[]} - links taken out for being dead twice running
always           true when `--always` was passed: a person asked for a report even if nothing is wrong
```

Two rules for a consumer, both learned the expensive way:

* **`throttled` is not `problems`.** A spent allowance and a dead model both stop work; only one of them
  means the chain has to change, and only one is worth waking somebody for.
* **check `written` before believing it.** A report older than the schedule means `model-watch` is what
  needs looking at, not the models.

A consumer must check `version` **and** that the fields it needs are there, because version 1 was not
one document. Until 2026-09-13 two tools were called `model-watch` and both wrote `"version": 1`: the
measurement above, and an older copy that ran beside its consumer rather than beside the gateway, whose
keys were `always checked day deep fresh money problems quiet version written`. It carried no `lanes`,
`gateway`, `throttled`, `slow` or `pruned`, and it carried two fields the gateway has no business
writing - `fresh`, a "do not say the same thing twice" list, and `quiet`, a command-line flag. Both are
statements about an audience, which §5 gives to the consumer. Version 2 is the shape above and nothing
else, and `lanes` is the field that tells the two apart: validating only the fields you happen to read
is how one number came to mean two shapes.

## 4. Exit codes

Every core tool: `0` did something or found nothing to do, `1` could not read what it needed (no key, no
catalogue, no spend log). A tool never exits non-zero because a *model* failed - that is data, not an error.

## 5. What the core does not do

* It does not notify. `model-watch` measures and writes its result; sending that to a messenger, a push service
  or a log is the consumer's job, and every deployment has a different opinion about messengers. Where a
  tool has something worth saying it calls `notify.notify(text, source, ...)` of `lib/notify.py`, which does
  one of two things. The settings below are the consumer's, kept in `/etc/litellm/hooks.env`; unset is a
  complete setup.

  **The hook.** `FREE_LLM_NOTIFY` names an executable, and it is run as

  ```
  $FREE_LLM_NOTIFY --quiet --source NAME [--urgent] [--severity S] [--kind K] [--category C] [--markdown] [--no-hold] TEXT
  ```

  `--source` is the tool that spoke, `--severity` and `--kind` classify the notice, `--urgent` asks it not to
  be held back, `--no-hold` that a repeat of an identical text is not suppressed, `--markdown` that TEXT is
  markdown. The hook may ignore an option it does not know (that is how this section grows without a
  version), reads nothing from stdin, and must exit `0` when it kept the notice. It has 60 seconds.

  **No hook.** The notice is appended as one JSON line (`v`, `at`, `source`, `urgent`, `text`, and
  `severity`, `kind`, `category` when given) to `FREE_LLM_NOTICES` (default `/var/lib/free-llm/notices.jsonl`);
  when that cannot be written, to stderr, which a systemd unit sends to the journal. Nothing leaves the
  host. A hook that is named but missing, not executable, slow or failing does not lose the notice: it is
  recorded the same way, with the reason in `hook_error`.

  **Where a setting lives.** A tool reads a setting through `lib/env.py` - `setting(name, default)` - which
  answers from the process environment, else from `hooks.env`, else the default. An empty value is an unset one
  (`first_set`: `NAME=` falls through to the next source and the default; `FREE_LLM_NOTIFY=/bin/true tool` silences the hook for one call). `hooks.env` is `KEY=VALUE`
  lines and `#` comments, with an optional `export `, one pair of quotes around a value, and no expansion, so
  that systemd can load the same file (`EnvironmentFile=-/etc/litellm/hooks.env`, which every core unit
  does) and a bash tool can `source` it. Keys and tokens do not belong there; they stay in `/etc/litellm/.env`.
  `FREE_LLM_ETC` and `FREE_LLM_LIB` move the directory of `hooks.env` and of the shared helpers, for a test
  or another layout. The keys the core reads today: `FREE_LLM_NOTIFY`, `FREE_LLM_NOTICES`,
  `FREE_LLM_CONTEXT_METER` (a file of measured request sizes for `model-budget`), `MODEL_SCORE_JS_CMD` (the command prefix
  `model-score` runs node with for its JS checks, sandboxed; unset, the JS checks are skipped), `PROVIDER_APPLY_SPOOL` (the directory
  `provider-apply` empties), `PROVIDER_SIGNIN_HELPER` (what it runs for a device-code sign-in; unset, `copilot-signin`)
  and `SPEND_WINDOW_TOKEN_HEADER` (the header of `spend_window`'s token). `SK_MCP_URL` and `PROVIDER_INBOX` are the
  older names of the first two settings and are still accepted.

  A core unit carries no `OnFailure=`: a consumer that wants one adds it with a drop-in
  (`/etc/systemd/system/<unit>.d/`). When a consumer needs a behaviour the core hard-codes, the core makes it
  a key with a generic default; a consumer never patches a core file.
* It does not know about tasks, worktrees, hosts or hypervisors.
* It does not reach out of its host. Files are written locally; carrying them anywhere is the consumer's
  own transport.

## 6. Changing this contract

Add a field: no version bump, consumers ignore what they do not know. Change or remove a field, or change
what a value means: bump `version`, and say here what moved and why. A consumer that reads a version it does
not know must say so and stop, not guess.
