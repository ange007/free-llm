> **Design record:** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# Agent orchestration - the `fl-orchestrate` plugin side

Directory: `agent-tools/opencode/fl-orchestrate/`. General logic - [00-architecture.md](00-architecture.md);
step IDs are in square brackets.

The plugin does not change free-llm. It reads the lane cards and the Assessment document, picks a band and a route for
each stage, runs the cascade, asks for consent and verifies the result through actual OpenCode actions.

## 1. Current state (2026-11-19)

| What | Where | How it works |
|---|---|---|
| Entry | `runner.js` `_checkScopeAsync`, `contracts.js` `parsePlainMessage` | (1) a **plain message** to the `fl-coordinator` agent without an envelope = `op=start`; the user's text is the task; the write mode is decided by Assessment (`task.writes`) or the `--write` flag; flags only at the start: `--read`, `--dry` (plan only), `--write`, `--direct` (no assessment and no plan: exactly one stage - `researcher` in read mode, `implementer` with `--write`; no classification questions, no planner, no scouts; the lane follows the ordinary route choice for the role, band and consent unchanged; after the implementer, tester and reviewer are added as usual; the report says `strategy: direct (forced, no assessment)`). The message's agent: `info.agent` of the user message (V1 and V2 through the adapter), otherwise `info.agent`/`info.mode` of the reply; undetermined - `OUT_OF_SCOPE`. (2) `/fl-run` - read only, `--write` for write. (3) `/fl-resume <run> approve\|deny <nonce>` - envelope only. A plain message **never** gives resume/consent/denial/nonce. If the session has an active run - refusal "a run is active: /fl-resume <id> or wait" |
| Agents and commands | `default-config.js` `applyManagedAgentsV2`, `v2.js` | the plugin owns the `fl-*` agents and commands (`MANAGED_AGENTS`/`MANAGED_COMMANDS`). The default coordinator model is a guaranteed-free lane (`plan-free`). V2 only (the V1 `server`/`config` path was removed): agents are edited through `ctx.agent.transform` (only those already in the registry; a missing one - `AGENTS_MISSING`), V2 commands are registered through `ctx.command.transform` |
| Roles → agents | `roles.js` `ROLE_AGENTS` (re-exported from `runner.js`) | scout/explorer → `explore`; planner/architect/researcher/analyst/reporter → `fl-planner`; implementer → `fl-implementer`; reviewer/tester/debugger → `fl-reviewer`. In practice the analyzer emits six roles: researcher, planner, implementer, debugger, tester, reviewer |
| Permissions (bash) | `default-config.js`, `runner.js` `rulesetFor` | only the implementer edits, in `--write`; without `--write` the implementer quietly becomes a planner. **bash:** `fl-planner` - deny; `fl-reviewer` - `ask`; implementer - native rules without an extra allow and with the native `question` forbidden; **only the tester gets allow**, and only one rule per exact command from `testCommands` (no `*`/`?`), plan commands outside the list - `ask`; native denials stay last (§11.5) |
| Auto stages | `runner.js` `_completeWritePlan` | a write run adds an independent reviewer; **tester - per the plan's `verification`** (§11): plan commands run with a native exit 0, `verification.none` skips the tester with a recorded reason, with no plan and no commands the tester looks for checks or returns `noTestsReason` |
| Route choice | `routes.js` `normalizeRoutes`/`stageCandidates`, `runner.js` `_selectLane` | one `roleRoutes[role]` table (see §2); candidate order within a band - section "Normalization"; the `CAP_FLOOR` threshold = tools, context ≥ 8192, output ≥ 2048; `required_capabilities` ⊆ `capabilities` |
| Admission | `_admitAll`, `_startBand`, `_laneProblem` | the role's **Start** (`roleBands` without `free` = paid), not `policy` and not `model_tier`; a paid Start that is impossible falls back to free with a recorded reason (`startFallback`); an admission refusal names the real reason per route (context below the minimum, lane not in the snapshot, not registered...) |
| Retries | `_runStageInner`, `runner.js` | up to `maxStageAttempts` (2); on a technical failure - **the next route of the same band** (immediately another list entry, then the `roleAlternates` fallbacks) only on attempt 1, not for writer/tester; the same failure twice → stop |
| An invalid StageResult | `child-run.js` `_reaskStageResult` | a child turn that ended without a usable StageResult (prose, a truncated JSON, steps spent on reading) is re-asked **once in the same session** with a short "send the JSON now" message. Bounded: one re-ask per child session, never after a host-side `StructuredOutputError`, and it shares the attempt's single quality verdict (no route, no new session). A planning list (`scope`/`steps`/`acceptance`) given as objects with an obvious text key is read as text (`contracts.js` `listEntryText`). Measured 2026-12-12: two free lanes of a read-only stage answered in prose, both routes failed quality on the invalid result and the run fell back to an included model |
| Agent step budgets | `default-config.js` `MANAGED_AGENTS` | coordinator 8, planner 16, implementer 24, test-designer 20, qa-explorer 32, reviewer 20. A stage that reaches its step limit cannot deliver a StageResult at all (measured 2026-12-12: a read-only stage over a large repository), so the budget must cover reading + acting + the result; the stage deadline, not the step count, is what bounds a stage |
| Escalation | `_nextBand` → `_requestBand` | only exhaustion of a band's routes by quality (2 failures per route, the next route of the same band, ceiling `limits.maxFreeRoutesPerStage`=3) and two opt-in "unavailable" cases (`onFreeUnavailable`, `onPaidUnavailable`); paid - through `escalation.mode` (`never`/`ask`/`auto`); the premium checkpoint was removed |
| Resume | `resume`, `runner.js` | `/fl-resume <run> approve\|deny <nonce>` for consent to a paid transition and for continuing after pauses |
| Limits | `contracts.js` `LIMITS_DEFAULT` | parallelReadStages 2, maxStages 8, maxStageAttempts 2, maxQualityRevisions 1, maxReassessments 1, maxPaidDispatches 4, maxPaidDispatchesPerDay 8, maxChildSessionsPerRun 30 (§12), maxQuestionRounds 2, USD ceilings 0 (off), runTimeoutMs 20 min, stageTimeoutMs 5 min |
| Snapshot | `capabilities.js` | `GET <assessment origin>/v1/task-capabilities`, cache `~/.config/opencode/capability-snapshot.json`, checked every 5 min, expires after 24 h |
| Key access | `gateway-lanes.js` | `GET <provider baseURL>/models` with the generation key |
| Direct models | `model-routes.js` | a model route in `roleRoutes` (any band; `free` - from the list): lane `direct-route-<band>-<role>` (`-heavy` for the heavy tier, `-<n>` for the n-th free-list entry); free - zero price in the OpenCode catalog; the card's band is the column key. Reports and refusal reasons show `provider/model`, not the internal alias |
| Limits in OpenCode | `v2.js`, `gateway-lanes.js` | `limit` is written only for lanes that are **not yet** in `provider.models` (AUD-04); lane routes from `roleRoutes` are registered |
| Runner modules | `runner.js`, `paid-policy.js`, `handoffs.js`, `questions.js`, `verification.js`, `roles.js` | `runner.js` - the `RunManager` state machine; `paid-policy.js` - money and limits for orchestrated runs only (band choice, `escalation.mode` never/ask/auto consent, paid-session limits and USD ceilings, per-day counters, cost and cache accounting; pure functions, no global interception); `handoffs.js` - texts of hand-offs to child stages (`DIALOG_SKILL_RULE`, `stageContractRule`, blocks of logs/references/skills, `_handoff`); `questions.js` - question and answer rounds; `verification.js` - plan-based verification, `commandCovers`; `roles.js` - role tables; `guards.js` - quality guards (§12). The `handoffs/questions/verification/guards` methods are attached to `RunManager.prototype` |
| Plugin entry | `index.js`, `v2.js` | `index.js` - only the V2 module `{ id, setup }` (`Plugin.define(V2Plugin)`); all logic is in `v2.js` |
| Run store | `run-store.js` | `VERSION = 2` (reads 1 and 2); `safeValue` drops secret keys |
| GUI | `gui.tsx`, `gui-profile.js` | "Paid models", per role: an ordered **list** of free routes (lane or direct model; add/remove/up/down), Start, "Subscription" and "Balance" (+ "Hard tasks"); rows only for the six analyzer roles (others only if they already have routes, with a note); limits; help (EN+UK) states the rule from 00 §5 |

## 2. Route configuration

Generation keys are added to **both** allowlists: `GENERATION_KEYS` (`contracts.js`) and the GUI profile (`settings.js`), with
validation in `validateConfig`. Unknown keys are an error (fail-closed). The old routing keys (`roleLanes`,
`paidRoleLanes`, `roleModels`, `providerBands`, `coordinatorLane`, `smallLane`, `laneVariants`, `variantByDifficulty`,
`difficultyLanes`) are **accepted** as migration input but are not read at run time.

```js
generation: {
  roleBands: {               // which bands a role may use; all three by default; without "free" = Start "Paid straight away"
    implementer: ["free", "included", "priced"],
  },
  roleRoutes: {              // ONE route table per role
    implementer: {
      free: [{ lane: "code-free" }, { providerID: "<p>", modelID: "<free-m>", variant: "low" }],   // ordered LIST
      included: { providerID: "<p>", modelID: "<m>", variant: "high" },                            // a route...
      priced: { default: { lane: "plan-paid" }, heavy: { providerID: "<p>", modelID: "<big>" } },  // ...or { default, heavy? }
    },
  },
  roleAlternates: { implementer: ["agent"] },   // fallback routes of the same band for technical failures
  escalation: {
    mode: "ask",             // never | ask | auto (manual removed: migrates to ask)
    independence: "heads",   // context | heads | strict
    strictRiskAtLeast: 4,    // strict only for stages with risk >= this
    onFreeUnavailable: "wait",   // wait | subscription
    onPaidUnavailable: "wait",   // wait | next_band
  },
},
limits: {
  maxPaidDispatchesPerDay: 8,  // shared limit across all runs per day (in sessions), 0 = paid disabled
}
```

**Normalization.** One pure function `normalizeRoutes(config, { cards })` reads **only** `roleRoutes` (and `roleAlternates`) and produces
`{role: {free: [...], included: [...], priced: [...], alternates: [...], tiers}}`. The candidate order for a stage within a band
(`stageCandidates`):

1. the band's routes: `free` - the list in order; `included`/`priced` - the column entry with a tier by `stage.difficulty` (heavy: `heavy`, then `default`;
   otherwise `default`, then `heavy` as a fallback; missing difficulty = normal);
2. `recommended_lane` from core - only when the role has **no** route at all in this band (free and the obsolete "premium"), translated to the
   variant (`code` → `code-free` if the `code-free` card exists; otherwise the base, only if its `band == "free"`);
3. `roleAlternates`;
4. a capability search over cards of the same band [P2-7] (only when the named candidates did not pass the requirements).

In the free band every base lane whose card is not free, while a `<lane>-free` card exists, is replaced by the variant (`+free_variant`).
Difficulty does **not** change the order of the free band: the "light/hard lane" tables (`DEFAULT_DIFFICULTY_LANES`, `difficultyLanes`) and
the local difficulty rule from `analysis` are gone; without `stage.difficulty` a stage is normal. The runner reads **only** the result of
normalization. Reports name the route `provider/model` (`runner.js` `_routeName`). The user's saved profile is not
rewritten until the user presses Save.

**Migration.** `route-migration.js` `migrateLegacyRoutes` (pure, idempotent) is called by the config loader
(`normalizeLegacyConfig` in `mergeSettingsProfile`) and by the Settings page; the key mapping is 00 §5 item 4. `paidRoleLanes` needs
lane cards to pick a column, so it stays "pending" until `normalizeRoutes` / the RPC `get` response, where the cards are known.
`providerBands` is accepted and ignored with a one-time note. Tests: `tests/test-route-migration.js`.

## 2a. Settings: two paid columns, Start, Limits, `onPaidUnavailable`

- **Two paid columns per role.** Instead of a single "premium model": "Subscription" (`roleRoutes[role].included`) and
  "Balance" (`roleRoutes[role].priced`). Each is a direct OpenCode model (any provider, plus a "Reasoning" variant)
  or a gateway lane. **The column determines the band**: for a direct route the band is taken from the key (`model-routes.js` puts it in the
  lane card `direct-route-<band>-<role>`). An empty column removes the route (`null` in the profile).
- **Free routes are an ordered list.** A role row in the GUI: a list of entries (a gateway lane with band `free` or a free
  direct model, with "Reasoning" for a model), the buttons "Up", "Down", "Remove" and an "Add free route" picker. The
  whole `roleRoutes[role].free` list is written, only when it changed; an emptied list is written as `[]` (explicitly empty, so that a
  stale route from the project options does not come back).
- **Difficulty tiers of a paid route.** `roleRoutes[role][band]` is either a single route (for all tasks, as before),
  or `{ default, heavy? }` (`default` is required; each element is a model or `{lane}`). A hard stage
  (`stage.difficulty` = heavy from Assessment; missing difficulty = normal, there is no local rule from `analysis`) takes
  `heavy`, other stages (easy ones too) take `default`; the second route stays as a fallback in the same band after the chosen one (technical failure →
  switch within the band). There is no `light` tier for paid routes (validation rejects it); the free band does not
  know difficulty - there the list order applies. `model-routes.js` registers `direct-route-<band>-<role>-heavy`.
  GUI: in each paid column "Ordinary tasks" (= `default`) and an optional "Hard tasks" (empty = the model
  for ordinary ones); only "Ordinary" is stored as a single route (compatibility).
- **Plan detail level.** The planner/architect hand-off gets an instruction by stage difficulty: ordinary - steps and
  acceptance criteria, affected files and tests; hard - plus risks, alternatives considered and the rollback order (in the
  existing `StageResult` fields, the schema is unchanged). There is no light text: these roles are never light.
  `generation.planDetailByDifficulty: false` turns it off (default true).
- **Migration.** Old keys move into `roleRoutes` once, when the config loads (00 §5 item 4); the GUI profile on Save
  is written already without them. The GUI shows the effective (migrated) values, so "Subscription"/"Balance" and the free list
  also show the former `roleModels`/`paidRoleLanes`/`roleLanes`. Roles the analyzer does not emit (architect, analyst, scout,
  reporter) appear in the GUI only when they already have routes.
- **Per-role "Start".** "Free first" (`roleBands` absent or containing `free`) / "Paid straight away"
  (`["included","priced"]`; a saved `["included"]` is shown the same way). `["included","priced"]` is written only
  if the user changed something in this role; going back to "Free first" removes the role from `roleBands`.
- **"Limits" section.** Paid sessions per run (integer 0..8) and per day (0..100): `0` disables paid models. USD per run
  and per day (0..100000): `0` = unlimited. Validation matches `validateConfig`; only changed values are written.
- **`generation.escalation.onPaidUnavailable`** `"wait"` (default) | `"next_band"`; GUI: "When the subscription is unavailable:
  Wait / Switch to balance". Only when the CURRENT band is `included` and the stage failed with class `unavailable` (429, quota,
  provider failure), and the next allowed band (`priced`) has an admissible route: the stage moves there through the
  ordinary gate (`escalation.mode`: auto - immediately, ask - a consent request, never as always; limits and ceilings
  apply). The reason "subscription unavailable → balance" is in diagnostics, stage errors and the consent request. From `free` into a
  paid band - never. With `wait` the behavior is unchanged. The GUI profile replaces `escalation` and `roleBands` as a whole
  (`settings.js`), so Save carries over the effective keys alongside the changed one.
- **`generation.escalation.onFreeUnavailable`** `"wait"` (default) | `"subscription"`; GUI: "When free models are unavailable:
  Wait / Switch to subscription". Only when the CURRENT band is `free`, the stage failed with class `unavailable` (not quality, not
  context overflow, not auth), the role allows `included` and has an `included` route (tier by stage difficulty).
  First another admissible free route (alternate) - the subscription is not burned while free capacity exists; if every free route
  returned a Retry-After shorter than `FREE_SHORT_RETRY_AFTER_MS` (20 s, `runner.js`), the stage waits. Otherwise - a move to
  `included` through the ordinary gate (`_nextBand(..., "included")` → `_requestBand`: auto - immediately, ask - a consent request
  with the reason "free lanes unavailable → subscription", never/limits/ceilings/no route - the old behavior). Straight into `priced` -
  never; from `included` onward `onPaidUnavailable` applies. Tests: test-scenarios 18a-l, test-contracts, test-gui-profile.

## 3. Route band

`laneBand(card)` [P1-2]:
- `card.band` is present → its value;
- absent (old server): `priceClass` `free` → `free`; `premium` → `priced` (conservatively); anything else → not
  usable.
- `mixed`, `unknown` → not usable for **any** band.

Direct model: the band is the `roleRoutes` column key (`free` / `included` / `priced`); for `free` additionally a zero price in the OpenCode catalog.

## 4. Admission and the cascade [P1-5]

The single priority table is in [00-architecture.md](00-architecture.md) §5. Pseudocode:

```
startBand(stage):
  if "free" in roleBands[role] (or roleBands absent): return free       // Start "Free first"
  paid = (roleBands[role] ∩ {included, priced}) if escalation.mode != never, else ∅
  if paid is empty: return free + fallback("paid models never / role allows no paid band")
  return first(paid)                                                    // Start "Paid straight away"; then enterBand

enterBand(stage, band):
  if band != "free" and not stage.approvedBands.includes(band):
      switch escalation.mode:
        ask    -> openEscalation(stage, band); return WAIT          // §5; the limit is reserved only after consent
        never  -> blocked(stage); return NO_ROUTE                   // paidAllowed(config) = false; never gets here
        auto   -> pass
  if band != "free" and not reservePaid(run):                       // maxPaidDispatches + maxPaidDispatchesPerDay
      blocked(stage, "paid limit"); return NO_ROUTE
  route = firstAdmissible(normalizeRoutes[role][band], stage)        // CAP_FLOOR, capabilities, key access
  if not route: return NO_ROUTE

runStage(stage):
  band = startBand(stage)
  loop:
    r = enterBand(stage, band)
    if r is WAIT: return                                   // waiting for consent
    if r is NO_ROUTE: blocked("no route in band"); return  // do NOT move to a pricier band
    outcome = dispatch(stage, route)
    classify(outcome):                       // classes from SPIKE P1-1
      technical      -> next route of the same band (once per stage); otherwise blocked
      unavailable    -> wait within the deadline (Retry-After) or blocked; NEVER the next band
      auth           -> blocked (no retries)
      context_overflow -> route of the same band with a bigger contextTokens (if any), otherwise blocked
      invalid_output -> qualityFailures[band]++
      quality_fail   -> qualityFailures[band]++
      pass           -> done
    if qualityFailures[band] == 1: one revision in the same band
    if qualityFailures[band] >= 2: band = nextBand(allowed, band) or blocked("bands exhausted")
```

Clarifications:
- **A missing route in a band is not a reason to move to a pricier band.** Only a quality failure is.
- **Quality failures are per route** (`_nextQualityRoute`): after 2 failures of a route the stage takes the next admissible route of THE SAME band (`stage.routesTried[band]`, the `qualityFailures[band]` counter is reset), while fewer than `limits.maxFreeRoutesPerStage` have been tried (default 3, 1..8); after that - the next band through the ordinary gate. `stage.routeFailures` and `run.diagnostics` name the route that failed, the reason and why the stage went up.
- **A failed review = a failure of the author** (NEW-11): a critical finding from the reviewer → a revision by the implementer in its band,
  then the review is repeated on the new diff. The `qualityFailures` counters are per stage.
- **Writer escalation** (AUD-27): a new attempt in a pricier band is a revision on the current tree; the prompt
  contains the actual diff, the findings and permission to rewrite the changed files. Before it - a diff check and a
  confirmed stop of the previous child (the existing `_unconfirmed` logic).
- A writer's technical error, as now, is not retried automatically.

### Child session error classes (SPIKE P1-1)

Source: the `AssistantMessage.error` types in `@opencode-ai/sdk` 1.18.35 (`dist/gen/types.gen.d.ts` - V1,
`dist/v2/gen/types.gen.d.ts` - V2) and `@opencode/schema` (`dist/v1/session.d.ts`) for Desktop 2.3.
Function: `classifyChildError(error)` in `errors.js`; the runner will be wired to it in P1-5 (`runner.js` is not changed here).

| OpenCode error | V1 | V2 | Class |
|---|---|---|---|
| `MessageAbortedError` | yes | yes | `aborted` |
| `ProviderAuthError` | yes | yes | `auth` |
| `APIError`, `statusCode` 401/403 | yes | yes | `auth` |
| `APIError`, `statusCode` 429/503/529 or the words rate limit / quota / usage limit | yes | yes | `unavailable` |
| `ContextOverflowError` | no | yes | `context_overflow` |
| `APIError` with the words `context_length_exceeded`, `maximum context length`, `ContextWindowExceeded` in `message`/`responseBody` | yes | yes | `context_overflow` |
| `MessageOutputLengthError` | yes | yes | `output_limit` |
| `APIError` 5xx (except 503/529), `UnknownError`, `StructuredOutputError`, `ContentFilterError`, unknown/empty | yes | yes (the last two only V2) | `technical` |

What the SDKs do not distinguish:
- **429 and quota.** There is no separate type: both are `APIError` with `statusCode` 429 (or 402) and text in
  `message`/`responseBody`. Both go to `unavailable`; "wait" can be told apart from "quota exhausted"
  only by words or `responseHeaders` (`retry-after`).
- **Context overflow in V1** has no error of its own: it is an `APIError` (usually 400/413), so it is
  recognized only by words. V2 has `ContextOverflowError`, but provider wrappers may also return a
  plain `APIError`, so the words are checked there too.
- **Network failures/provider failures without a response** have no separate name: `APIError` without `statusCode` or
  `UnknownError` → `technical`.
- `MessageOutputLengthError` has an empty `data`: neither the limit nor the size is known.
- Rule order: abort → names (`ProviderAuthError`, `ContextOverflowError`, `MessageOutputLengthError`) →
  401/403 → 429/503/529 and rate/quota words → context words → `technical`.

## 5. The `awaiting_escalation` state [P1-6]

| Aspect | Rule |
|---|---|
| Entry | `openEscalation(stage, band)`: `stage.escalation = {nonce, fromBand, toBand, reason, route, openedAt}`, `run.state = "awaiting_escalation"` |
| Run clock | paused: `run.pausedMs += now - openedAt` on exit; deadline check = `now - startedAt - pausedMs > runTimeoutMs` (currently `runner.js:788` without the pause - NEW-04) |
| Writer lock | released (`_releaseWriter`, `runner.js:1493`) only when the child is confirmed stopped; add the new state next to `awaiting_premium` |
| Recover | `recover` (`runner.js:524`) handles the state like `awaiting_premium`: the run waits, starts nothing |
| Consent | only (a) the user-message envelope `/fl-resume <runId> approve <nonce>` / `deny <nonce>` (`parseEnvelope`, `runner.js:573-586`) or (b) a GUI RPC. **Never** from the arguments of a tool driven by the LLM coordinator (NEW-05) |
| Nonce | one approval = one transition (stage + band); a repeated/foreign one is refused |
| After approve | retake the writer lock, check the diff and the workspace fingerprint, refresh the card snapshot (NEW-13), check limits, start |
| Deny | the stage is `blocked` with the reason "user denied"; dependent stages do not start; independent free stages continue |
| GUI | a request card: stage, role, reason, from which band to which, route/model, the buttons "Allow"/"Deny" |

## 5a. The `awaiting_answer` state: questions with answers, `questions.mode`, `generation.stageSkills`

- **State.** `awaiting_answer` is non-terminal, the clock is paused (like `awaiting_escalation`), recover and /fl-resume know it.
  The run carries `questions: [{id, question, header (<=30), options: [{label, description}], recommended, source}]`
  (`source`: `assessment` | `planner`), `questionRounds`, `answers`, `answeredCalls` (all in `RUN_FIELDS`).
- **Where questions come from.** (1) Assessment `missing_information` with `blocking: true` (previously a terminal `blocked`; `--dry` and
  a document without usable questions stay `blocked`). Optional `options`/`recommended` are taken from the document.
  (2) Planner: an optional `StageResult.questions` (same shape, validated in `validateStageResult`); the stage
  goes back to `pending` and after the answers runs again with the answers in the hand-off.
- **Limit.** `limits.maxQuestionRounds` (default 2 per run). After that, even in `recommended` mode there are no questions: the
  recommended option is taken as an assumption; without options - "proceed with the task as written; most conservative reading".
- **Report.** For `awaiting_answer` it contains an `AWAITING_ANSWER` line and the JSON `questions` for the native `question` tool
  (recommended option first, with " (Recommended)"). The coordinator calls `question` once, then
  `fl_orchestrate` with `op="answer"` and `runId`. `question` permissions for the coordinator: `tools.question: true` (V1),
  an allow rule (V2).
- **`op="answer"`.** Answers are **not** taken from tool arguments. The plugin reads the completed `question` tool part in the
  current session (`part.tool === "question"`, `state.status === "completed"`, `state.input.questions` must match the
  open ones; answers - `state.metadata.answers` (`string[][]`, in question order), as a fallback - parsing the text
  of `state.content`/`state.output`). A used `callID` is not taken a second time. Only a call created **after** the current round was opened is accepted (`run.roundOpenedAt`, the time of the tool part/message; without a time the `[fl <id>.<round>]` marker is required, which the report appends to the text of every question): identical questions from a previous run or round are ignored. A rejected question (`status: "error"`)
  = no answer: the run stays in `awaiting_answer`, and the report says to answer with a plain message.
- **Classification questions (`task.needs_input`).** They are **never assumed** - even in `questions.mode: recommended` (`recommended` is only a hint and is never the user's answer). Each field (`kind`, `writes`, `difficulty`) is identified by the door's question `id`, never by its text; an answer is read from the chosen option label (-> that option's `value`) or a canonical token, and nothing else is parsed (no word lists, any language). Free text is sent back as `context.classification_notes` for the classifier model to read; if the classifier is unavailable the question is re-asked with its options (up to 3 re-asks); the `kind`/`writes` pair is checked locally, and a contradiction is re-asked with the conflict named (the same 400 of the classification door). The values read are kept in `run.classificationPartial`.
- **Fallback path.** A plain user message while the run is in `awaiting_answer` is the answer (free text for
  all open questions; `/fl-run` at this time - `RUN_CONFLICT`). An answer **never** approves or denies paid work:
  "approve <nonce>" in an answer is just text (consent is only `/fl-resume … approve|deny <nonce>` or the GUI).
- **`questions.mode`** `ask` (default) | `recommended`. In `recommended` the run does not wait: every question gets the recommended
  option (source `assumption`), the user's answers have source `user`. Implementer/planner hand-off:
  "Confirmed by the user:" and "Assumptions (not confirmed by the user):"; the reviewer gets the block "These assumptions were taken
  without the user…" (assumptions can be challenged with a finding), the user's answers remain requirements. The run report
  lists the assumptions. GUI: the choice "Questions: Ask me / Take the recommended option", written only when changed.
- **`generation.stageSkills`** `{ <role>: [skill, ...] }` (roles from `ALLOWED.roles`, names `^[a-z0-9][a-z0-9:_-]{0,63}$`,
  default `{}`). `rulesetFor`: `skill` deny, then allow for each skill of the role, then the native denials (they win).
  Hand-off: "Load these skills first, and no others: …" instead of "Skill loading is disabled…". GUI: the section "Skills for
  stages" (planner, implementer, reviewer, tester), written only when changed.

### Dialog skills in stages (2026-11-19)

A stage of any role that returns `StageResult.questions` (or `status: "needs_input"`, only together with questions)
moves the run to `awaiting_answer`. After the answers (the `question` tool or a plain message) the plugin sends them
as **the next user message into the same child session** (`session.prompt` on `stage.dialog.childID`; the V2 adapter has
`session.get` to check that the session exists) and then waits for the StageResult as usual. The old path (a new child, answers in the
hand-off) remains as a fallback, only when the host says 404/not found for the child. Tokens/cost of the continuation are not counted twice
(`stage.messagesSeen`); a paid continuation is reserved like an ordinary paid dispatch. Answers approve nothing paid,
and are taken from the tool part, not from model arguments.

- Rounds: `limits.maxQuestionRounds` (2, per run) for stages without skills; for a role with `stageSkills` - separately per stage,
  `limits.maxSkillQuestionRounds` (6, 0..12). Exhausted in `questions.mode: ask` - the stage/run is `blocked` with a clear report,
  nothing is assumed (exception: an old planner with status `pass` + questions without skills - an assumption, as before).
  In `recommended` the recommended options go into the same session as assumptions. The last answer tells the model that the round is
  the last.
- A hand-off of a stage with skills adds the rule: "You cannot talk to the user directly in this stage…" (questions in
  `StageResult.questions`, 2-4 options, one recommended, `needs_input`, no more than 3 questions per round). Design approval is
  also a question with options ("Yes" / "Change: …"). Validation: `questions` are bounded and checked for all
  roles; `needs_input` without questions is rejected; plan fields/`changedPaths` are not yet required for `needs_input`.
- GUI ("Skills for stages"): chips of the chosen skills (×), a "+ add skill" button → a searchable `ctx.dialogs.select`
  over the list that OpenCode itself provides (`client.skill.list`: id = folder name, description from SKILL.md); a free id is allowed, and
  one unknown to the host is marked with a warning. There is no import from Claude Code plugins: to use any
  skill, put its folder into one of the OpenCode skill folders (`~/.config/opencode/skills`, `~/.claude/skills`,
  `~/.agents/skills`, the project's `.opencode/skills`, etc.).

## 6. Run store v2 [P1-4]

- `VERSION = 2`. `load()` accepts 1 and 2: v1 is migrated in memory (stage band: `priceClass free` → `free`,
  `premium` → `priced`; no new counters → 0). Writes are always v2.
- `safeValue` (`run-store.js:29`): instead of the substring `token` - exact secret names (`token`, `apiKey`,
  `api_key`, `authorization`, `password`, `secret`, `accessToken`, `refreshToken`, `bearer`), so that
  `contextTokens`/`outputTokens` are preserved.
- `RUN_FIELDS` (`run-store.js:12-16`) - add `pausedMs` and the new stage fields.

## 7. Registering lanes in OpenCode [P2-9]

- Register **only lanes from cards** (not public names) that are available to the key: for `-free`/`-paid` variants and
  base lanes with `band == free`.
- For each: `limit.context = contextTokens` (the guaranteed minimum), `limit.output = outputTokens`,
  `tool_call`, `modalities.input` with `image` if `vision`, `reasoning` if `advanced_reasoning`.
- A lane already declared in `provider.models` without `limit` → add `limit`; **do not overwrite explicit user
  values**. A lane with limits below `CAP_FLOOR` is not registered for managed use (NEW-15).
- The same in V1 (`index.js` hook `config`) and V2 (`v2.js` editor).

## 8. Review independence [P2-8]

- On each stage's dispatch store `stage.routeFamilies` (from `card.families`; for a direct model - the
  normalized `modelID`: lower case, without the provider prefix, without the `:free`/`-free` suffixes).
- `heads`: the reviewer's `families[0]` ≠ `families[0]` of any author in the run → otherwise another free lane →
  otherwise the review as is + `unverified: ["same_model_fresh_context"]`.
- `strict` (stages with risk ≥ `strictRiskAtLeast`): the intersection of all families is empty → otherwise another lane →
  the next band through `escalation.mode` → `blocked`.
- Unknown families → `unverified`, not a block (except `strict`).

## 9. Other

- **Log tail [P1-8]:** in the tester's hand-off - the command, the exit code, the last ≤ 4 KiB of the native
  shell tool's output, a reference to the full output.
- **Rules for agents [P1-9]:** short vendor-neutral band/escalation rules - in the agent prompts of
  `default-config.js`, not in the root `AGENTS.md`.
- **Text-only stages [P2-10]:** a separate threshold for roles without tools (reporter, summaries): `toolCall` is not
  required, so `fast-free` becomes admissible.
- **GUI [P0-1, P1-6, P2-12]:** there is no routing policy (removed 2026-11-19); "Paid models" is written only if the user changed it;
  escalation settings; a list of lanes with band, context/output, vision, families and basis.
- **Prompt cache accounting:** for each stage the input/output/reasoning/cache read/write tokens and the cost are counted from the
  child session's assistant messages (`stage.usage`, the `cache` field in the log); cache share = cacheRead / (input +
  cacheRead); USD savings - only when the model catalog knows the input and cache read prices (otherwise "n/a"); the run report has
  a line per stage and a total, without data - "no usage data".

## 10. P0 safety rules (2026-11-19, after the Opus + Fable review)

1. **Stricter settings take effect at once.** `RunManager.applyRestrictive(latest)`: "Paid models" narrower (auto → ask → never), lower
   `maxPaidDispatches` / `maxPaidDispatchesPerDay`, enabled/lower USD ceilings, narrower paid `roleBands` - are applied to the
   live manager before the next child start: V2 `save` pushes them into the manager, and `liveSettings` (V1 and V2) re-reads the
   profile before a paid reservation, consent and admission. Softer changes - from the next run (`pendingConfig`). Running children
   are not interrupted; a note goes into the diagnostics of active runs.
2. **Assessment mode and plain message.** `assessment.mode` defaults to `model` (`ALLOWED.assessmentModes`: heuristic | auto | model).
   Plain message: write only with `task.writes === true` or `--write`; `/fl-run` unchanged. `503 CLASSIFIER_UNAVAILABLE` →
   a clear stop without heuristics. Classification questions (`task.needs_input`: kind / whether to change files / difficulty) go through
   `awaiting_answer`; the answers → `context.classification` (`classificationFromAnswers`), a repeated call of the door
   (`runner.js` `_reassess`, limit `maxReassessments`). The `await-classification` placeholder is not executed. `context.project` is
   `project-facts.js`.
3. **A paid Start is not a dead end.** Start "Paid straight away", if paid is impossible (Never, limits/ceilings, no route, subscription
   unavailable), → the role's free route with the reason in the report; reviewer - "not independently reviewed (paid reviewer unavailable:
   <reason>)". The text names the real reason.
4. **Limit semantics.** `included` and `priced` count toward session limits; USD ceilings only for `priced`. The GUI hints (EN+UK) are updated.
5. **The coordinator only on a free lane.** Default `<providerId>/plan-free` (otherwise the first free card with tool calls, `defaultCoordinatorLane`); it is set on a coordinator the plugin creates and on an existing entry that has no model, never over a model the user set (a model picked in the chat's own picker is the user's choice: the check below warns);
   at start the coordinator model is checked: not free → a WARNING in the report; with Never → refusal `COORDINATOR_NOT_FREE`.
6. **V2: agents and commands.** A missing `fl-*` agent in the 2.x registry (the plugin cannot create it without a model) - a clear error
   `AGENTS_MISSING` (log + tool result, the run does not start) with a ready fragment for `opencode.jsonc`. `/fl-run` and
   `/fl-resume` are registered through `ctx.command.transform` (`execute` substitutes `{{args}}` into the template and sends it to the session); the session
   agent must be `fl-coordinator` (the 2.x API does not let a command choose the agent).
7. **Short Retry-After.** After one short wait, a repeated "unavailable" on the same free route counts as
   "free unavailable" and follows `onFreeUnavailable` (another free → subscription, if enabled), instead of waiting forever.
8. **`policy` and `manual` removed.** Migration on load (`normalizeLegacyConfig`): `policy: free_only` → `escalation.mode: never`,
   other values - ignored with a one-time note; `mode: manual` → `ask`; `limits.maxPremiumCheckpoints` dropped. The premium checkpoint
   (`awaiting_premium`, StageResult through `/fl-resume`) is gone; `/fl-resume approve|deny` and continuation remain. `premium_required` /
   `premium_preferred` from Assessment do not start paid work. A saved old run in `awaiting_premium` is closed as `blocked`.

## 11. Plan-based verification (2026-11-19)

1. **The `verification` field** in the planner's StageResult (and the implementer's, if there is no planner or it did not provide one):
   `{ commands: [{command, purpose}], testsToAdd: [relative paths], none?: {reason} }` (`contracts.js` `validateVerification`:
   up to 8 commands, up to 12 tests, a command is one line ≤ 512 characters, paths relative only, `none` excludes `commands`, without `none`
   at least one command is required). The field is optional for validation; its absence = "the plan said nothing".
2. **Hints.** `project-facts.js` `discoverTestHints`: `package.json` scripts (`test`, `test:*`, `lint`; manager by lock file),
   pytest/tox, `Makefile` `test*`/`check*`, `go test ./...`, `cargo test`. Only hints in the planner/implementer hand-off; the decision is the
   model's, nothing goes to core. The owner's rule: tests are written when possible; `none` only with a real reason.
3. **Run flow.** The implementer writes/updates `testsToAdd` together with the changes. The tester runs the plan's commands (extra ones are allowed too); the gate requires
   a native exit 0 for EVERY plan command (the exact plan command; after it only trailing redirects `2>&1`, `> file`, `>> file`: no `|`, `;`, `&&`, `||` and no extra arguments - `commandCovers`, one rule for the tester gate and for skipping the review). `verification.none` → the tester
   stage is **skipped** with a recorded reason (report line `tests skipped: ...`), the run does not fail, the reviewer is mandatory, and its
   hand-off asks it to assess the reason; skipping the review of a trivial change is not available. A tester that assessment did not specify is added for a
   write run and takes the commands from the plan at run time; if neither assessment nor the plan said anything, it searches and runs, or
   returns `status: pass`, `tests: []`, `noTestsReason` (never a fail merely because "there are no tests"; recorded in `unverified`).
4. **Anti-self-certification.** If the tests were named by the implementer itself (a direct run), the reviewer checks that they really verify the change.
5. **`testCommands` is an exact allowlist.** For the tester, `rulesetFor` adds one `bash` allow rule per command
   (no `*`/`?`), before the native denials, which stay last. Plan commands outside the list - "ask". Nobody except the tester gets allow;
   write implementer: bash without an extra allow, the native `question` is forbidden (questions go through the coordinator).
   Skipping the review of a trivial change relies on the **planner's** commands (not on commands the implementer chose itself) with a native exit 0, not on `testCommands`.
   GUI (2026-11-20): the settings page shows the current `testCommands` and the commands found in the project (`discoverTestHints`: package.json, pytest, Makefile, go.mod, Cargo.toml) as **suggestions** with a "+ add" button (one click adds and saves); nothing is enabled on its own. The profile (`fl-orchestrate-settings.json`) gets the full enabled list (the profile list replaces the list from the plugin options), only what the user added.
6. **Vision.** `model-routes.js` `acceptsImageInput`: if the host catalog says the model accepts images (`capabilities.input.image`,
   `modalities.input` or `capabilities.input` with the value `image`), a direct-model lane gets `vision`. Gateway lane cards are unchanged.

## 12. Quality guards (2026-11-20)

The `guards.js` module (methods on `RunManager.prototype`, like `handoffs.js`). Everything is free and bounded; there is no shell in the plugin: the tester runs the commands, and the guard reads its native results.

| What | Setting (default) | How it works |
|---|---|---|
| **Loop guard** | `limits.maxChildSessionsPerRun` (30, 1..200) | An attempt's signature = status + hash of `changedPaths` + the failing command and output tail (durations and timestamps are masked). Two identical signatures in a row → do not repeat the same way: `_qualityFailure` / `_reviseLoop` treat the band budget as exhausted and take the ordinary cascade (next route of the band, then the next band through the gate), and without it the stage is `blocked` with the report "no progress: two consecutive attempts…". An overall ceiling on child sessions per run (attempts, revisions, critic, recut): after it nothing is started, the stage is `blocked` ("child session cap reached"). The `run.childSessions` counter is persisted |
| **Pre-check before the reviewer** | `lintCommands` (none), `generation.preChecks` (true) | The tester goes before the reviewer and is the pre-check. The set: plan commands that exactly match `testCommands` (`commandCovers`), plus `lintCommands` (exact commands, the same safety rules; the tester gets an allow rule for each, and the gate requires a native exit 0 for them). A command from the set failed → the implementer's stage goes back for a revision with the command and the output tail (`_failAuthor`), the tester runs again, **the reviewer is not called** while the pre-check fails. The same failure and changes twice, or more than `maxQualityRevisions+1` returns → the tester stage is `failed`. The narrow-tests rule is unchanged: nothing broader than the plan and lint is added. `verification.none` skips the tester together with lint |
| **Plan critic** | `generation.planCritic: {enabled: true, minStages: 0, minDifficulty: "normal"}` | By task weight: for medium (normal) and hard (heavy) tasks, not for light. Difficulty is the higher of the stage's `difficulty` and Assessment's (missing = normal); `minDifficulty` (`light`/`normal`/`heavy`) raises or lowers the threshold (`heavy` = hard only); `minStages` > 0 additionally enables the critic by stage count regardless of difficulty. After the planner/architect passes, one read-only child with the reviewer role (not a plan stage, free band, a different model family by cards, otherwise any other free route; without a route - skipped with a record) checks for missed steps, order, unverifiable acceptance, scope creep and mismatched tests. It is given the **paths** of the project's own rules (up to the first 6 existing among `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `ARCHITECTURE.md`, `docs/architecture*`, `docs/adr`, `docs/decisions`; if there are none - one line saying so) with an instruction to read them and flag a plan that contradicts them or does something differently from what the project already does (naming the existing module). For an architect stage, or when the plan's scope spans more than one top-level directory, architectural questions are added: module boundaries and ownership, data and contract changes (API, schema, config) and their callers, migration and compatibility, a simpler alternative with fewer files, failure modes. The diagnostics line says what triggered it (`[difficulty normal]`, `[stages N]`). Warning/critical findings go back to the planner **once**; a failed revision keeps the original plan |
| **Handoff compression (P6-4)** | `generation.compressHandoff` (true) | `context_overflow` without a bigger route in the band: one retry on the same route with a hand-off that keeps the plan (steps), references, the last failure and the tail of the last crash, without the old narrative of completed stages. A repeated overflow → `blocked` |
| **Recut (P6-5)** | `generation.recutStages` (true) | A write stage that exhausted all allowed bands (`bands exhausted`) is split by the planner (a read-only child, free) **once** into 2..3 smaller stages with separate files (`steps`: `files :: what it does`, no overlap, within the plan's scope). Files indivisible, the split invalid, no route or `maxStages` limit short → the stage is `blocked` as before. Sub-stages (`recutOf`) start in the free band, go in a chain, dependent stages wait for all of them; a recut of a recut stage is forbidden (depth 1, as in room-based orchestrators). Recorded in `run.recuts`, the reason in diagnostics. A trivial skipped review is not available for a run with a recut |
| **Scout researchers (`research.js`)** | `generation.researchers: {enabled: true, max: 2}` (max 0..3, 0 = off) | Before the first attempt of a planner/architect/researcher/analyst stage, up to `max` read-only children run **in parallel** (free band, lanes `fast-free` -> `code-free` -> `fast` -> `code` by cards, otherwise the routes of the `researcher` role; without a route - skipped with a record). Each has one narrow question (angles: `locate` - files and symbols, `tests` - tests and commands, `callers` - who uses it) and path hints from the task text. Tools as the planner without write: `rulesetFor` forbids shell, edit, execute, subagent. They are not plan stages; they count toward `maxChildSessionsPerRun` (one session is left for the planner), and in the log and accounting they are like any child. The condensed finding (summary 300, up to 6 files and 6 points per scout) goes as a `research findings` block (up to 3000 characters, the longest loses its last lines) into the planner's hand-off as a hint, and the refs (up to 4) into the implementer's references block. Applies when Assessment is not `light` (without classification - only for a heavy stage) **and** the run has a `planner` stage or two or more stages; a single-stage run (one research, `--direct`) has no scouts; a scout's failure does not fail the stage |


## 13. Evaluation suite (eval/, 2026-11-20)

`eval/` - 8 typical briefs (research, plan, small-change, multi-file, debug, review, Ukrainian, ambiguous) with tiny repo fixtures (`eval/fixtures/calc`, `lib`) and expected properties (`eval/briefs.js`): classification (kind/writes), stages (roles present/absent), no paid usage at all, tests run (tester with exit 0), review done, changed files within scope, reply language, child-session and time limits. `node eval/run.js --offline` checks the expectations against recorded run records (`eval/recorded/<id>.json`, shape `{brief, recordedAt, run}`; the records of the 8 briefs are synthetic at first, a live recording replaces the file via `--save-records eval/recorded`). `node eval/run.js --live --only <id>` runs a brief on live OpenCode (`opencode-cli run --standalone --print-logs --agent fl-coordinator --format json --auto`, a write brief with `--write`) from a temporary copy of the fixture (git init), with a per-brief time limit (`--seconds`) and an overall one (`--total-seconds`), reads the run record from the plugin's state directory (`FL_EVAL_STATE_ROOT` overrides it), compares the fixture file hashes before and after, prints a scorecard and hashes the OpenCode config before and after (the config is not written). Run on the same OS as OpenCode. Tests in `tests/test-eval.js`.

## 14. Installation: a ready-made package (2026-11-22)

The plugin is a ready-made package, nobody builds it at the install site. `npm run build` produces `dist/index.js` (the server entry, one ESM file with the plugin's own code bundled in; `@opencode/plugin` and `effect` stay external, because the OpenCode host supplies its own instances, which is why `@opencode/plugin` is a peerDependency) and `dist/gui-experimental.cjs` (the GUI, one CommonJS file built with the SDK preset `@opencode/plugin/gui/vite`). `package.json`: `main` and `exports` lead into `dist/`, `files` = `dist`, `README.md`, `prepack` builds, `npm run pack` produces `fl-orchestrate-<version>.tgz`; `private: true` stays until the public release.

- **Now:** `npm run pack`, then unpack the tgz and point to the folder as a local plugin path, or `npm run build` + `node sync-local.js` (copies only `dist/`, `package.json`, `README.md`; builds and installs nothing on the targets). `node setup.js install` and `link-opencode.ps1` build the package in the checkout and link it.
- **Later** (the public free-llm release, publishing to npm): `opencode plugin add @<scope>/fl-orchestrate` or `"plugin": ["@<scope>/fl-orchestrate@^0.2"]`, OpenCode updates it by itself.

Tests import the source modules directly; `tests/test-package.js` builds the package in a temporary copy (so `npm test` needs no prior build) and checks the bundle, the GUI, the `npm pack` list and the exports.
