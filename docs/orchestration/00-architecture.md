> **Design record:** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# Agent orchestration — general logic

Status: the target architecture, agreed with the operator. Implementation proceeds in steps. The core side —
[01-free-llm.md](01-free-llm.md), the plugin side — [02-plugin.md](02-plugin.md).

## 1. Glossary

| Term | Meaning |
|---|---|
| **lane** | A role name in free-llm (`code`, `review`, `plan`…). The client asks for a role, the gateway decides which model stands behind it. The composition and order of a lane is defined **only** by `model-plan`. |
| **lane variant** | `<lane>-free` (free models only) and `<lane>-paid` (paid models only) — for **external agents**. The base `<lane>` without a suffix stays mixed, as it is now; an orchestrator works on it. |
| **public model** | `<account>:<model>` — one free model of one provider, without fallback. For manual choice in an IDE. Orchestration does not use them. |
| **band** | The price class of a route: `free` (Tier 0), `included` (Tier 1, subscription: the quota is already paid for), `priced` (Tier 2, pay per token). Matches the `price_class` values in the core. |
| **lane card** | The lane description published by the core: band, guaranteed context, output, tools, vision, reasoning, model families and the **source** of each characteristic (`basis`). |
| **role** | The role of an orchestration stage (`planner`, `implementer`, `reviewer`…), assigned by Task Assessment. |
| **profile** | A scenario from the reference matrix (scout-deep, coder-algo…) — a description, not code. Maps to a role + level L1/L2 (§4). |

**Why "band" and not "Tier".** In the core the word "tier" is already taken: the policy `tiers:` is lanes, there
are `paid_tiers`, `smart_first_tiers`. So that a weaker agent does not confuse them, we use **band** in code and
documents. "Tier 0/1/2" is only an explanation in texts for humans. An orchestrator may use "money bands" for the lanes
`last-chance`/`lead`/`plan-paid` — a different concept.

## 2. Owner decisions

1. **Unavailability ≠ quality failure.** 429, an exhausted free quota, no admissible free lane — **never**
   move a stage to a paid band automatically. Wait within the deadline or `blocked` with a reason.
   **The only exception (opt-in):** `generation.escalation.onPaidUnavailable = "next_band"` — an unavailable
   SUBSCRIPTION (`included`) moves to `priced` through the ordinary gateway (`escalation.mode`, limits, ceilings,
   reservation).
   **The second opt-in exception:** `generation.escalation.onFreeUnavailable = "subscription"` — when ALL free
   routes of the role are unavailable (another free route is tried first; a short Retry-After is simply waited
   out), the stage moves `free` → `included` (subscription only, never `priced`) through the same gateway. From
   `free` straight to `priced` because of unavailability — never.
2. **Band escalation — only after the band's routes are exhausted on quality.** Quality failures are counted
   **per route**: 2 failures on a route → the next route of THE SAME band (for free — the next entry of the list
   `roleRoutes[role].free`), while there are routes and the ceiling `limits.maxFreeRoutesPerStage` (3, per stage
   and band) has not been reached. Only when the list is exhausted or the ceiling is reached does the stage move
   to the next band through the same gateway. The log/report says which route failed and why the stage went up.
   A band with one route behaves as before (2 failures → the next band).
3. **The default escalation mode is `ask`**: the run pauses, the user approves or rejects, and after approval the
   plugin itself starts the stage in the next band. `auto` (without questions, within limits) is an option;
   `never` — paid never starts. There is no manual mode (`manual`) and no premium checkpoint any more
   (2026-11-19).
4. **Review independence is soft.** Checking with the same model in a fresh context is acceptable. The plugin
   tries a reviewer with a different head model; if there is no such free lane, the review goes ahead as is with
   the mark `same_model_fresh_context`. Strict independence (`strict`) is an option for stages with risk ≥ 4. We
   do not change the lane composition in the gateway for the sake of independence.
5. **`vision` is a separate lane in the core, enabled by the operator** (opt-in).
6. **Lanes are separate from models**, and lanes have explicit characteristics with a source of confirmation
   (cards).
7. **An orchestrator stays on mixed lanes.** The `-free`/`-paid` split is only for external agents. The core creates the
   `-free` variants automatically.
8. **Paid models for external agents — both paths:** opt-in `-paid` lanes with a separate paid key and a
   LiteLLM budget, and direct OpenCode models (credentials stay in OpenCode).

## 3. Who owns what

| Side | Responsibility | What it does NOT do |
|---|---|---|
| **free-llm core** | Catalogue, prices, measurements, lane composition and order (`model-plan`), `-free`/`-paid` variants, lane cards, Task Assessment, keys and gates. The role catalogue and the rules for choosing roles ([07](07-roles.md)). | It does not know about runs, stages over time, consent, agents and prompts. The role catalogue does not extend lanes and does not go into guard.json. |
| **Plugin `fl-orchestrate`** | One Assessment per task, the stage DAG, the choice of band and lane/model for a stage, the escalation cascade, user consent, quality gates, the report. | It does not change the lane composition, does not bypass the gateway, does not invent characteristics, does not confirm OpenCode permissions in place of a human. |
| **OpenCode** | Sessions, agents, permissions, tools, credentials of paid providers. | — |
| **Orchestrator** | Its own orchestration of rooms on mixed lanes. | It does not use the `-free`/`-paid` variants. |
| **User** | "Paid models" (`never`/`ask`/`auto`), the role's Start, consent to a paid transition (`ask`), limits. | — |

## 4. Profiles → roles

In practice the analyzer (Task Assessment) emits six roles: **researcher, planner, implementer, debugger, tester,
reviewer** (`STAGE_ROLES` in `task_analysis.py` allows others too, but they do not occur). The plugin roles
`architect`, `analyst`, `scout`, `reporter` stay valid in the config, and the GUI shows them only when the user
already has routes for them (with the note "the analyzer does not create this role"). So profiles are a
**description** of how a role + complexity give behaviour, not new roles.

**Stage complexity** is only `stage.difficulty` (`light` / `normal` / `heavy`) from the Assessment document. The
plugin has no complexity rule of its own and no L1/L2 levels: a missing or unknown value = `normal`. Complexity
chooses only the **tier of the paid route** (heavy → `heavy`, otherwise `default`, §5); the free band follows its
own list. `strict` review independence depends on `analysis.risk ≥ strictRiskAtLeast`, not on complexity.
Complexity does not choose the band and does not open paid: `model_tier` (`premium_preferred` /
`premium_required`) also no longer starts paid (2026-11-19). In the "Complexity" table it is only a guide
(L1 ≈ light/normal, L2 ≈ heavy).

| Profile | Role | Complexity (guide) | Starting band | Feature |
|---|---|---|---|---|
| scout-fast | explorer / researcher | L1 | free | `code`, read-only |
| scout-deep | researcher / analyst | L2 | free | a lane with enough `contextTokens`; large logs — grep and a tail ≤ 4 KiB |
| architect | planner / architect | L1 | free | `plan-free` → `strong-free` |
| architect-reviewer | reviewer | L2 | free | `heads` independence |
| coder | implementer | L1 | free | `code-free` |
| coder-algo | implementer | L2 | free | `reasoning-free`/`strong-free`, then paid via consent |
| ui-coder | implementer + `vision` | L1 | free | lane `vision` (track P4) |
| ui-designer | planner + `vision` | L2 | free | `vision` or a paid model via consent |
| debugger-fast | implementer | L1 | free | `code-free` |
| debugger-root | analyst → implementer | L2 | free | `reasoning-free`; independent check |
| qa-unit | tester (added by the plugin) | L1 | free | only the configured check commands |
| qa-security | reviewer | L2 | free | `strict` at risk ≥ 4 |
| reviewer-style | reviewer | L1 | free | `review-free` |
| reviewer-gatekeeper | reviewer | L2 | free | `strict` at risk ≥ 4; then paid via consent |

The engine emits **only roles of the catalogue** of core roles ([07 §4](07-roles.md), decision of 2026-12-06), and
the catalogue contains every role the engine emits today: all 10 names of `STAGE_ROLES` plus the plugin's `scout`
(under engine names, e.g. `reviewer`), plus new roles. A new role is added only through the catalogue, with a
`policy_version` bump and a line in the CHANGELOG.

## 5. One route table and one rule

`policy` (free_only / free_first / balanced / quality_first) and the `manual` mode are **removed** (owner
decision, 2026-11-19). All routing fits in one paragraph:

> **Paid models (`never` / `ask` / `auto`) — the single money switch.** Every role has a Start (`free` | `paid`)
> and one route table `roleRoutes[role]`: `free` (an ordered LIST of routes — a lane or direct models), `included`
> and `priced` (each — a route or `{default, heavy?}`). A stage starts in its Start band; a paid Start that is
> impossible falls back to free. It goes up only after the band's routes are exhausted on quality (2 failures per
> route, ceiling `limits.maxFreeRoutesPerStage`) or through unavailability at a boundary where an opt-in is
> enabled (`onFreeUnavailable`, `onPaidUnavailable`), always through the same gateway (consent in `ask`; limits
> always). Within a band a route is an entry of that band; the tier comes from `stage.difficulty` from the core
> (heavy → heavy, otherwise default; missing → normal). Technical failures try the next route of the same band.

**The role's route table** (`roleRoutes[role]`; a route = `{ lane, variant? }` or `{ providerID, modelID, variant? }`):

| Key | Value | Order within the band |
|---|---|---|
| `free` | a **list** of routes | list order; when the role has **no** free route at all — first `recommended_lane` from the core, **then** `roleAlternates`; then a capability search over the cards |
| `included` (subscription) | a route or `{ default, heavy? }` | a hard stage: `heavy`, then `default`; otherwise `default`, then `heavy`; then `roleAlternates` |
| `priced` (balance) | the same | the same |

The band of a route is the **key** it stands in (for a direct model the lane card gets its band from the key);
there is no separate provider → band map. The reasoning level is `route.variant` (for a gateway lane it applies
only when the host's catalogue lists the variant for the model; a `heavy` route may be the same model with a
different `variant`).

Details of the rules:

1. `roleBands[role]` — which bands are **allowed** to the role (for example `["free"]` or
   `["free","included","priced"]`).
2. The role's **Start** — which band the stage starts from: "Free first" (`free` in `roleBands` or no `roleBands`)
   or "Paid at once" (`roleBands` without `free`, e.g. `["included","priced"]`).
3. `escalation.mode` — **any** transition into a paid band, **including the start**, passes through the mode:
   - `never` → a paid band never starts and is never enabled, whatever `roleBands` say (the rule
     `paidAllowed(config)`);
   - `ask` (default) → pause `awaiting_escalation`, consent needed;
   - `auto` → without questions, within `maxPaidDispatches` and the daily limit.
4. **Key migration (one-off, on config load; `route-migration.js`).** The old keys are no longer read at run
   time: `roleLanes` → the end of the `free` list; `roleModels[role].free` → the start of the `free` list;
   `roleModels[role].premium` → the column by `providerBands` (default `priced`); `paidRoleLanes` → the column by
   the lane card's band (no card → `priced`); `roleAlternates` → appended to the end of `free` if the role has a
   main free route, and **stay** as spare routes of the same band for technical failures; `laneVariants` /
   `variantByDifficulty` → `route.variant` (for paid lane routes also a `heavy` route with a `heavy` variant);
   `providerBands`, `coordinatorLane`, `smallLane`, `difficultyLanes` are dropped (a one-off note in the log).
   Whatever could not be carried over is **not lost silently**: premium `roleModels`/`paidRoleLanes` when the
   column is already filled by an explicit entry (a paid column is one route, not a list), and a stale `light`
   free route, go into the log as `dropped: <provider/model> (…)`. An explicit `roleRoutes` entry is never
   overwritten by a stale value. A saved GUI profile is rewritten in the new form on Save, and the plugin does
   not change the `opencode.jsonc` file.

**A paid Start that is impossible is not a dead end.** When a role starts paid and paid is impossible — `Never`,
the session limit or USD ceiling is reached, there is no admissible paid route, the subscription is unavailable
at admission — the stage goes to the role's **free** route (if there is one), and the reason is recorded in the
report (`stage.startFallback`, diagnostics, the stage row). The same on a refusal at the dispatcher before the
first paid session (the limit was exhausted between admission and launch). A reviewer that fell to free this way
gets `not independently reviewed (paid reviewer unavailable: <reason>)` in its result. The reason text names the
real reason (Never / limit or ceiling / no route / route unusable now), not the generic "no admissible paid
route".

**Limit semantics.** Subscription (`included`) and paid (`priced`) sessions are counted together in
`maxPaidDispatches` and `maxPaidDispatchesPerDay`. The USD ceilings (`maxRunCostUsd` / `maxDailyCostUsd`) apply
only to `priced` (a subscription is not measured in USD; its sessions do not add cost and do not mark cost as
"unknown").

**Stricter settings apply at once.** "Paid models" saved while the manager is running at a lower rank
(auto → ask → never), lower session limits, enabled or lower USD ceilings and narrower paid `roleBands` are
applied to the live manager **before the next child launch** (`RunManager.applyRestrictive`; the V2 `save` pushes
them into the manager, and before every paid reservation the settings are re-read from the profile). Softer
changes take effect from the next run. Children already running were not interrupted. A run waiting for the user
(consent, answers) **does not become unresolvable** through tightening: its `executionConfig` is updated to the
new, stricter settings, a refusal/cancellation/answers are always accepted, and paid consent given under other
settings is not applied (it can be declined). Turning off `onFreeUnavailable: subscription` /
`onPaidUnavailable: next_band` also counts as stricter.

**The coordinator — only on a guaranteed free lane.** The default model of `fl-coordinator` is
`<providerId>/plan-free` if the snapshot has it, otherwise the first card with band `free` and tool calls. During
a run the model that the coordinator answered with is checked: not `free` (or no card) → a loud WARNING in the run
report; with "Paid models: Never" the run refuses (`COORDINATOR_NOT_FREE`) with a hint on how to fix the model.

Default: `escalation.mode = ask`. In the GUI the single setting "Paid models" (Never / On consent / Without
consent) = `never` / `ask` / `auto`. A saved `policy: free_only` migrates on load to `escalation.mode: never`
(other `policy` values are ignored with a one-off note in the log), `escalation.mode: manual` → `ask`,
`limits.maxPremiumCheckpoints` is dropped. The GUI never writes a mode the user did not choose.

## 6. The cascade

```
for a stage:
  band := starting band (§5)
  while band is in roleBands[role]:
    attempt 1 in the band (lane/model of the band)
      technical failure   → next route of THE SAME band (once), not counted as a quality failure
      429 / quota / no route → wait within the deadline or blocked (NEVER the next band;
                                      exceptions: free + onFreeUnavailable == subscription → included; included + onPaidUnavailable == next_band → priced; both through the gateway)
      invalid StageResult      → counted as a quality failure
    quality failure #1 → one revision in the same band
    quality failure #2 on a route → next route of THE SAME band (counter per route), while there are routes and
                         tried < limits.maxFreeRoutesPerStage; otherwise → next band via escalation.mode
  band exhausted → blocked with a reason
```

- A quality failure for a review (a critical finding) is a failure of the **author**: the implementer is revised,
  and the review is repeated on the new diff.
- Writer escalation = a revision on the current working tree: the paid model gets the diff, the findings and the
  right to rewrite the changed files. The plugin does not do a git rollback.
- Counters are kept per stage.

## 7. Review independence

| Level | Rule | What if impossible |
|---|---|---|
| `context` | A new session without the author's history | — |
| `heads` (default) | The reviewer's head model is of a different family (`families[0]` of the card) | Try another free lane; none → the review goes ahead, mark `same_model_fresh_context` |
| `strict` (option, risk ≥ 4) | No shared family in the author's and the reviewer's graphs | Another lane → next band via `escalation.mode` → `blocked` |

"Family" = the same weights (`identity.Key.family`), not the vendor. The plugin does not see the model actually
served, so the check is before dispatch, by the lane composition.

## 8. Context and characteristics

- **The guaranteed context of a lane** = the minimum over all models of its fallback graph (`contextTokens` of
  the card). `headContextTokens` — the context of the head model, informational only.
- OpenCode gets exactly the guaranteed minimum as `limit.context` (if it is not smaller than the plugin's
  threshold); explicit limits that the user wrote themselves are not overwritten.
- Each card characteristic has a `basis`: `measured` (measured through the gateway), `measured_direct` (measured
  on the provider's endpoint), `inherited` (inherited from the same model at another provider), `declared` (a
  claim of the provider/catalogue), `configured` (from the deployment config), `unknown`. For a lane the weakest
  basis over the graph is taken. In the first release `basis` is only shown and blocks no decisions.
- Large logs and test results in a handoff: exit code + a tail ≤ 4 KiB + a link to the full output.

## 8a. The `model` mode for task assessment (decision)

The plugin calls `POST /v1/task-assessment` with `mode: "model"`; a room-based orchestrator stays on `heuristic` (evidence without a
model call on every tick, its test goldens do not change). The rule: **heuristics only extract facts** (named
files and their count, URLs, images, brief size, the security-words flag, `context.project` from the caller), and
**the kind of task, whether it changes files, and the complexity are decided by the model** (one classifier call,
a closed JSON schema, a brief in any language). Stages are five fixed templates by kind (`research`, `review`,
`plan`, `debug`, `change`), without dictionary classification and without a strategy from scores. When the model
cannot (unavailable, invalid response, `confidence: low`, a contradictory pair) — the document **asks the user**:
three blocking questions with options (kind, whether to change files, complexity), the recommended answer being
the model's guess if there was one (only as a hint for the user). The plugin returns the answers as
`context.classification` — then the classifier is not called. If there is no classifier on this host at all —
`503 CLASSIFIER_UNAVAILABLE`, not a heuristic guess. Contract: `docs/contract.md`, §1d.

**What the plugin does with this (2026-11-19).** `assessment.mode` defaults to `model`. An ordinary message to the
`fl-coordinator` agent starts **a write only when `task.writes === true` or the user typed `--write`**; otherwise
the run is read-only, and the report says how to repeat with `--write`. `/fl-run` is unchanged (`--write` as
typed). `task.needs_input` → the placeholder stage `await-classification` is **not executed**; the run becomes
`awaiting_answer` with three questions (the question queue as for any), and the answers (a question button or
text) are mapped to `context.classification {kind, writes, difficulty}`, and the door is called once more (limit
`maxReassessments`, then `blocked`). **Classification questions are always put to the user — even in
`questions.mode: recommended`** (other questions may be assumed there); `recommended` is never read as the user's
answer. The plugin reads no words and works the same in any language: a question is identified by the door's
`id` (`kind`, `writes`, `difficulty`), a chosen option label maps to that option's machine `value`, and a canonical
token (`research`, `heavy`, `true`) is accepted as it stands. Any other answer is free text: it is **not parsed**, it
goes back to the door as `context.classification_notes` and the classifier model reads it. If the classifier is
unavailable (`503`), the field stays unresolved and its question is asked again with its options; the `kind`/`writes`
pair is checked locally (change ⇒ changes files; research/review/plan ⇒ no; debug — either way), a contradiction
is re-asked with the conflict named (and a door 400 response on the classification too). Answers are accepted only
from `question` calls created **after** the current round was opened (time + the marker `[fl <id>.<round>]` in the
question text). The client timeout for `mode: model` is 35 s by default; the owner's `assessment.timeoutMs` must
be ≥ 35000 (a smaller value is raised to 35000 with one log entry). `503 CLASSIFIER_UNAVAILABLE` → a stop with a
clear report, without a heuristic fallback path. The plugin also sends `context.project` (only counters and enums
from the working folder: `files_total`, `files_affected`, `languages`, `test_harness`, `commits_recent`,
`repo_size_kb`, `has_ci`; time-bounded; a failure just skips the fact).

## 9. Limits (what the system does not promise)

- There is no currency budget in the plugin: `maxPaidDispatches` counts sessions. The real money limit is the
  budget of the paid LiteLLM key (`-paid` lanes) or the provider's limits (direct models).
- A provider may start charging between catalogue updates; the last line of defence is the key's budget.
- The model actually served by a gateway lane is invisible to the plugin.
- The Assessment heuristic is weaker for Ukrainian tasks — the stage complexity (`stage.difficulty`) may be
  understated (P5-2).
