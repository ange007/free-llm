> **Design record:** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# Agent roles per task — a catalogue in core, and how roles are chosen

Status: draft, third revision after the second independent review. The code has not been changed yet.

This document is about the roles that carry out a task: rooms of an orchestrator (a room client) and the stages of the `fl-orchestrate`
plugin. The goal: team roles (analyst, designer, test-case author, manual QA, security/accessibility/performance
reviewers, documentation) appear in a task **only when the task needs them**, and every role has a clear input, output,
tools, and a gate that consumes its result.

**Decision: the role catalogue and the selection rules live in core.** This changes the boundary in
[00 §3](00-architecture.md) ("core does not know about orchestration roles") and the rule in [00 §4](00-architecture.md)
("new roles are not added to the engine"). The amendment to 00 is made together with this document (§3.1 below); the
engine's `policy_version` is bumped in step R-1.

Path abbreviations: **R** = the orchestrator's room-client package (outside this repository), **S** = the orchestrator's worker tool
profiles file, **P** = `agent-tools/opencode/fl-orchestrate/`, **E** = `litellm/task_analysis.py`,
**L** = `litellm/lane_roles.py`.

## 1. What exists today

| Role | Room client | fl-orchestrate |
|---|---|---|
| Analyst (request → acceptance) | partly: acceptance is written by the task author outside the room client; scout fills in `acceptance`, `assumptions` (R `scout.py:260`); readiness refuses with `no_acceptance` (R `dispatcher/eligibility.py:244`) | partly: planner/analyst provide `acceptance[]`; the plan critic runs only for heavy tasks (P `guards.js:187`) |
| Architect / planner | yes: scout, splitter (R `split.py:369`), room planner with a Proof section (R `roomplan.py:36`, plan choice `wanted` R `roomplan.py:57`) | yes: planner, architect, plan critic |
| UI/UX designer | none (design review happened only in operator sessions) | none: the `ui-designer` profile in [00 §4](00-architecture.md) is not rejected but **blocked** until the `vision` lane exists |
| Implementer | yes: the author room (R `panel/brief.py:33`) | yes: implementer |
| Test-case author (before the code, independent of the author) | only stage 0 "make a check", when the task has no runnable check (R `scout.py:15-17,625`) | none: the planner names `testsToAdd` (P `contracts.js:1031-1048`), and the same implementer writes them (P `handoffs.js:204-205`) |
| Manual / exploratory QA | none (and **there is no preview before review today**: only `send_card` plans it, R `cards.py:139`, for verdict/merge cards, so `missing` appears only after review): preview builds the branch, `demo_probe` looks for 404s on static links, but `missing` goes only into the card text (R `preview.py:175,313`), and `preview.probe_blocks` is off (R `preview.py:274-281`) | none, and forbidden: "skip skill steps that start servers or open browsers" (P `handoffs.js:51`) |
| Code reviewer | yes, the strongest part: independence, strength threshold, packet, arbiter, patches (R `review/*`) | yes, with proof that the changed files were read (P `stage-gates.js:170`) |
| Security | partly: gitleaks in hygiene (R `gate/hygiene.py:213`) | no role: `security_risk`/`money_flow` are only **reasons** in the risk assessment (E `:1123-1150`), which add one more general reviewer |
| Accessibility, performance, documentation | none (performance only via `check_expect: measures`) | none |
| Debugger | partly: operator skills, supervise/park | only in `model` mode (E `:2044-2088`); the heuristic does not emit it |

The engine's `STAGE_ROLES` (E `:88-89`) contains **10** roles (`explorer`, `researcher`, `analyst`, `implementer`,
`architect`, `reviewer`, `reporter`, `planner`, `debugger`, `tester`); the plugin knows **11** (it adds `scout`) and maps
them onto **four agents** (P `roles.js:6-18`: `explore`, `fl-planner`, `fl-implementer`, `fl-reviewer`), so tester and
debugger are the same `fl-reviewer`.

**Preview before review.** It does not exist today: preview is planned only in `send_card` (R `cards.py:139`) and only
for verdict/merge cards, that is, after review. So Q1 (§6) and qa-explorer (§4.5) need a separate step **P-0 "preview
before review"** (decided: yes, for tasks that touch the demo/interface). The plugin itself adds a
tester and a reviewer after every implementer in write mode (P `admission.js:110-119`). The tester only runs the plan's
commands and compares exit codes (P `stage-gates.js:119`).

### 1.1. How the shape of a task is decided today

- **Room client:** size (`work_size` — lines of the touched files plus the weight of the heavy check, R `scout.py:461`) and
  complexity → small/medium/large; the room plan is chosen by route and complexity (R `roomplan.py:57`); stage 0 — when
  there is no check; the tool profile — by project shape (S `profiles`: `lib`, `lib-site`, `app`, `site`) and words in
  the text (R `dispatch.py:344,362`); the reviewer — by independence and strength. **The type and path of the touched
  files are not a signal.**
- **Plugin:** `analyze` (E `:2281`): scores for complexity/risk/scope/uncertainty/verifiability, task type, risk reasons
  (`security_risk`, `money_flow`, production); context `affected_files`, `has_images` (→ `vision`). `model` mode sees
  only kind/writes/difficulty and picks one of five templates (E `:2044`).

The data for choosing roles exists in both systems; **there is no place where "task signs" are turned into a set of
roles.**

## 2. Gaps

| ID | Gap | Evidence |
|---|---|---|
| G1 | Demo files with a 404 stop nobody | R `preview.py:175,313`; `probe_blocks` off R `:274-281` |
| G2 | Nobody walks through the result as a user (browser, phone, themes) | room client: no stage requires it; plugin: P `handoffs.js:51`; the probe does not see what a script loads |
| G3 | The tests are written by the same author as the code | R `panel/brief.py:33`; P `handoffs.js:204-205` |
| G4 | The content of the tests is not checked: a test with no assertions, a test that is a regex over the code | only "test file deleted/emptied" exists (R `gate/rounds.py:478`) and fail-to-pass of a new test (R `gate/check.py:559`) |
| G5 | The plugin has no fail-to-pass | the tester only compares exit 0 (P `stage-gates.js:119-160`) |
| G6 | Bounds of the author's first version: an edit to a source file outside `files:` in the first version is caught by nobody | `rounds.outside_task` (R `gate/rounds.py:144,212`) counts files outside the task only in fix rounds. `mergecode.OUTSIDE` (R `common/mergecode.py:55-67`) covers **hygiene** findings (junk, mass deletion, a new root file; R `gate/hygiene.py:762-763`), not "a file outside `files:`". Whether this is a real problem is **not measured** (Q3: measure the false-positive rate first) |
| G7 | Security, accessibility, performance, documentation — no roles | E `:1123-1150` — only risk reasons |
| G8 | The UI/UX designer exists only outside the room client | — |
| G9 | Plugin: `scout` is not emitted; tester/debugger only in `model` mode; the plugin's 11 roles (10 `STAGE_ROLES` + `scout`) share 4 agents and one handoff template | E `:88-89`; P `roles.js:6-18` |
| G10 | Role choice does not take the touched files into account | §1.1 |
| G11 | The room client's role profiles (S `roles`: only `reviewer`, `resolver`) have no browser; a browser is available only through the author's `need_tools` (R `needtools.py`) | S `roles` |
| G12 | The `vision` lane exists in core (L `:144-146`) but with `rooms: False`: no room can call it (the orchestrator's `ladder.routable` reads the published `rooms`) | L `:144-147`; R `common/ladder.py:170`, `common/laneroles.py:100` |

## 3. Principles

1. **A role only on demand.** A task gets the minimal set of roles that covers its risks. A small backend fix:
   implementer + check + reviewer, as now.
2. **The choice is explainable.** Every added role has a reason (a signal) visible on the task/run card: "added
   ui-reviewer: touched `src/views/Tasks.vue`, the project has tokens".
3. **Every role has an input, an output, and a gate.** A role without a consumer of its result is not added (the lesson
   of G1: the probe exists, the consumer does not).
4. **Independence where it makes sense:** test-designer, qa-explorer, and reviewers do not see the code author's
   conclusions, only the task, the diff, and the result.
5. **Money follows core's rules.** A new role opens no path to paid calls outside `escalation.mode`
   ([00 §5](00-architecture.md)) in the plugin, and outside `paid_switch_hold` and the run cost ceiling in the room client.
   Roles start in the free band.
6. **The catalogue lives in core, as data.** Roles, their route requirements, and the selection rules form one
   versioned document in core; the room client and the plugin are consumers. Each system keeps its own prompt texts and agents.
7. **For the room client the catalogue is evidence, not an order (I3).** The role set from core is an input for scout/route,
   like the Assessment score; the decision about rooms stays with the room client.
8. **A missing tool means refusal, not a silent downgrade (fail-closed).** A role that needs a browser or `vision` does
   not start "as a text-only role" without them; the stage reports what is missing, and the task goes on without that
   role with a visible reason.

### 3.1. Amendment to 00-architecture

- **§3, core:** core also owns the **orchestration role catalogue and the rules for choosing roles** (the `roles`
  document below) and returns a set of roles with reasons for a task. Core still does not know about runs, stages in
  time, consent, agents, and prompts.
- **§4:** the engine emits **only catalogue roles**, and the catalogue contains every role the engine emits today: all
  10 `STAGE_ROLES` names (E `:88-89`) plus the plugin's `scout`, under the **engine's names** (`reviewer`, not
  `code-reviewer`), plus the new roles. A new role is added only through the catalogue (§4), with a `policy_version`
  bump of the engine and a CHANGELOG line.
- **Unchanged:** the composition of lanes (`model-plan`), guard.json, and `lane_roles` — the role catalogue does not
  extend them and is not published in guard.json.

## 4. Role catalogue

### 4.0. The catalogue document

- A separate versioned core file (working name `litellm/role_catalogue.json`, `catalogue_version`), with a validator and
  a schema test; Assessment returns `roles[]` with `catalogue_version`. Not in guard.json and not in `lane_roles`:
  lanes are routes, roles are the composition of a task.
- The catalogue's role set = all 10 `STAGE_ROLES` + `scout` + new roles (engine names; see §3.1). Card fields:
  `route_class`, `required_capabilities`, `optional_capabilities`, `sees`, `writes`, `independence`, `enabled`.
- A role card names a **route class** — one of `planning` | `coding` | `reviewing` (the validator accepts only this
  set; the names `plan`/`code`/`review` coincide with lane names and are not used) — and `required_capabilities`
  (`tools`, `browser`, `vision`, `long_context`), **not lane names**. Which lane or model to take is decided by the
  consumer: the plugin by `roleRoutes` ([00 §5](00-architecture.md)), the room client by its own lane ladder.
- Path patterns (interface, security) are policy keys (`roles.ui_paths`, `roles.security_paths`) with default values;
  a project overrides them. No project names in core code.

Each card below: when it is added, input, output, tools, route class, who consumes the result.

### 4.1. analyst — acceptance criteria
- **When:** readiness refused with `no_acceptance` or `no_check` (room client, R `dispatcher/eligibility.py:244`). A low
  `verifiability` from the heuristic is the default value of any task without a check, so it is not a signal. **Room client
  only:** the plugin has no task door, so analyst in the plugin is out of scope (`roles[]` may contain it; the plugin
  skips it with a note).
- **Output:** a **proposal** to edit the task (behaviours "given / when / then", bounds) through the task door
  (`task_edit`), not new fields in the run; the operator or the readiness rule accepts it. The analyst does not rewrite the
  task itself.
- **Tools:** read only. **Route:** `planning`, strong.
- **Consumer:** readiness, test-designer, planner.

### 4.2. ui-designer — design before code
- **When:** files under `roles.ui_paths` are touched **and** the project has tokens / a design system
  (`project_facts`: a token file was found).
- **Input:** the task, existing components and tokens; screenshots of the current state — **optional**, only when
  preview and `vision` are available. **Output:** notes for the plan: components, states (empty/error/loading), phone
  390, both themes, accessibility.
- **Tools:** read (+ browser, if available). **Route:** `planning`; `vision` — desirable, not required.
- **Consumer:** planner (a plan section), ui-reviewer.

### 4.3. test-designer — test cases before code
- **When:** `risk >= 4`, **or** the acceptance describes visible behaviour and there is no check that is red on the base
  for it (`onbase.dispatch_verdict` in the room client).
- **Relation to the room client's stage 0:** stage 0 stays for tasks **with no runnable check at all** (it makes the check
  itself); test-designer is for tasks where a check runs but does not cover the acceptance behaviour. One task does not
  get both.
- **Input:** the acceptance, existing tests, and public code; in the plugin, also the public interfaces from the
  planner's plan. In the room client there is no room plan before the stage is created, so there test-designer reads the task's
  acceptance and the existing public code, not the plan. It **does not see** the author's implementation.
- **Output:** tests that fail on the base for the reason in the acceptance (one behaviour per test), + a list of
  "QA only" cases (browser, phone).
- **Tools:** write only in test paths, run tests. **Route:** `coding`.
- **Gate:** the new tests are red on the base (fail-to-pass, like R `gate/check.py:559`; in the plugin — Q4); a check of
  the tests' content (Q2). The implementer is forbidden to weaken these tests (like R `common/prompts.py:48`).

### 4.4. implementer — as now
- No changes, except: it receives test-designer's tests and ui-designer's notes.

### 4.5. qa-explorer — walks through the result as a user
- **When:** `roles.ui_paths` or routes are touched, **and** there is a preview/demo or a runnable application; or
  test-designer left "QA only" cases. In the room client it needs P-0 "preview before review" (§1).
- **Preconditions (fail-closed, §3 item 8):** room client — a role profile with `browser_tool_set` without write access (a new
  entry in S `roles`, step R-4a) and a preview URL reachable from the room's sandbox; plugin — a browser MCP found in
  OpenCode, otherwise the role does not start and the report says "qa-explorer skipped: no browser".
- **Input:** the preview URL, the acceptance, QA cases, the list of changed pages. It **does not see** the author's
  conclusions.
- **Output:** for each case — passed / failed, steps, a screenshot; console errors and network 4xx/5xx; desktop and
  phone 390, light and dark themes if the application has them.
- **Tools:** browser, read-only access to code. **Route:** `reviewing`; `vision` for screenshots — desirable.
- **Gate:** a failed acceptance case is a blocker finding with reproduction steps, and the author gets a fix round (like
  review findings); 4xx/5xx of the task's own files is a blocker (closes G1); the rest are improvements.

### 4.6. ui-reviewer — design review of the result
- **When:** only when the task has **both** ui-designer **and** qa-explorer (without QA screenshots there is nothing to
  review).
- **Input:** qa-explorer's screenshots, ui-designer's notes, tokens. **Output:** findings: layout, contrast (WCAG AA),
  touch targets ≥ 44 px on a phone, states, overflow.
- **Route:** `reviewing` + **`vision` required**. In the room client — only after step C2 (§7: the narrow `room_roles` field);
  until then the role is not added in the room client (a text-only ui-reviewer with no images sees nothing).
- **Gate:** like code review findings (blocker / improvement).

### 4.7. security-reviewer
- **When:** `roles.security_paths` are touched (auth/session/billing/payments/permissions), new dependencies, raw
  SQL/shell calls; or the `security_risk`/`money_flow` reasons in the risk assessment (E `:1123-1150`).
- **Relation to the general reviewer:** **alongside, not instead.** The general reviewer stays; security-reviewer is a
  second independent reviewer with a narrow focus. Strict independence (`strict`, [00 §2 item 4](00-architecture.md))
  applies to each of them separately with respect to the author; between themselves they may be the same model.
- **Input:** the diff, the touched routes/policies. **Output:** findings with `file:line` in the diff, class (authz,
  injection, secrets, money). **Tools:** read, run tests. **Route:** `reviewing`.
- **Gate:** like code review.

### 4.8. a11y-reviewer, perf-checker, docs-writer (later, R-7)
- **a11y-reviewer:** UI + accessibility wording in the acceptance, or public pages; needs qa-explorer. Output: findings
  (roles, names, focus, contrast).
- **perf-checker:** acceptance about speed/size. Input: the measuring command + a baseline value. Gate — the task's
  threshold (like `check_expect: measures`).
- **docs-writer:** a public API/CLI/config changed, and the project has documentation for it. Output: a documentation
  edit in the same branch **before review**, so the reviewer sees it too.

### 4.9. Engine roles as now: reviewer, planner, tester, explorer, researcher, architect, reporter, scout; debugger
- **reviewer** (in the text above "general / code reviewer") — under the engine name `reviewer`. All these roles are in
  the catalogue (§3.1).
- **debugger:** as now — only the engine's `model` mode (E `:2068-2069`); we do not change the heuristic (Q5 closed). Roles the heuristic does not emit (`scout`, `reporter`, `debugger`) stay as they
  are.

## 5. Choosing roles

### 5.1. Signals

| Signal | Where it comes from (room client / plugin) |
|---|---|
| touched and planned files (paths) | scout `files`, `new_files` / `context.paths[]` (a new request field; `context.affected_files` is only an **integer** and carries no names), the planner's `scope[]` |
| task type (feature, fix, debug, docs, refactor) | scout `kind` / the engine's task type |
| acceptance: visible behaviour, speed, accessibility | the `acceptance` text (the engine's classifier) |
| risk and its reasons | — / `risk`, `security_risk`, `money_flow` |
| the project has tokens / a design system | `project_facts` (both systems) |
| there is a preview/demo or a runnable application | `preview.preview_plan` (R `preview.py:139`) / the plugin's project config |
| there is a check that is red on the base | `onbase.dispatch_verdict` / — |
| readiness refused | `no_acceptance`, `no_check` / `verifiability` |

Signals that Assessment itself does not know **come in the request**: `context.paths[]` and the flags `has_tokens`,
`has_preview`, `onbase_red`, `readiness_gap` (R-1 adds them to `validate_request` and `docs/contract.md`, additive; the
engine drops unknown `context` fields, `validate_request` E `:300-304`). They are sent by the plugin (P
`assessment.js:265` — allowlist, `project-facts.js`; R-2) and the room client (R `assessment.py` `context_numbers`/`_request_body`;
R-4b). A missing flag = a rule that needs it does not fire.

### 5.2. Rules (catalogue data, not code)

`roles[]` is computed **in both modes** (heuristic and model). It adds only roles that are **not already among the
recommendation's `stages`** (debugger/tester/reviewer are not duplicated).

| Condition | Roles |
|---|---|
| always on write | implementer, reviewer (+ tester in the plugin) — as now |
| readiness `no_acceptance`/`no_check` | + analyst (a proposal through the task door; room client only) |
| `risk >= 4`, or visible behaviour without a check red on the base (and not stage 0) | + test-designer |
| `roles.ui_paths` touched **and** the project has tokens | + ui-designer |
| (`roles.ui_paths` or routes touched) **and** there is a preview/application; or there are "QA only" cases | + qa-explorer (if the §4.5 preconditions hold) |
| ui-designer **and** qa-explorer **and** `vision` available | + ui-reviewer |
| `roles.security_paths`, new dependencies, `security_risk`/`money_flow` reasons | + security-reviewer (alongside the general one) |
| type debug | + debugger before implementer |
| UI + accessibility / speed / public API with documentation | a11y / perf / docs (R-7) |

### 5.3. Stage order

analyst → planner → (test-designer ∥ ui-designer) → implementer → docs-writer (if present) → test gate →
(qa-explorer → ui-reviewer) ∥ reviewer ∥ security-reviewer → merge.

In the plugin test-designer goes **after** planner, because it sees the interfaces from the plan but not the
implementation; ui-designer goes in parallel, and its notes supplement the plan before implementer. In the room client
test-designer goes alongside stage 0 and does not see the plan (§4.3).

**Analyst in the room client** is not a run stage but a **stop**: its proposal goes through the task door and waits for the
operator (open question 3) until the task passes readiness.

## 6. Quick fixes (independent of the catalogue, first)

| Step | What | System |
|---|---|---|
| Q1 | 4xx/5xx of the demo's own files (`missing` from `demo_probe`) are returned **to the author's room as a fix item** (like a review finding), for tasks that touch the demo/interface; not only a card line. **Needs P-0** (preview before review, §1) | room client |
| Q2 | a check of the content of **new/changed** tests in the diff: a test with no assertion at all (calling a project helper that asserts also counts as an assertion: in core the tests call `check()`, `tests/vision-lane-admits-only-image-models.py:29`), a test that reads the text of a source file with a regex, is a gate finding. Only test files from the task's diff, not the whole suite | room client + plugin |
| Q3 | bounds of the author's first version: today an edit to a source file outside `files:` in the first version is caught by nobody (G6; `mergecode.OUTSIDE` is hygiene). **Measure first** the false-positive rate on recent first versions (`files:` lists are often incomplete); then reuse `rounds.outside_task` for the first version: a file outside `files:`/`new_files` with no explanation in the room's notes becomes a finding for the author before review | room client |
| Q4 | fail-to-pass in the plugin: the new tests are run by the **plugin process** (not an agent) on the pre-change code in a separate worktree (git stash is forbidden); the base commit is recorded at run start; uncommitted user changes at start — fail-to-pass refuses with a note | plugin |
| Q5 | ~~the engine heuristic emits `debugger`~~ — closed (decided): the plugin defaults to `model` mode, where debugger is already present; we do not touch the consumers' reference sets | — |

Q1–Q3 in the room client: `pre_review_gate` returns True when the `prereview` fix budget is spent (R `gate/rounds.py:532`), so
the reviewer does not start; new kinds of findings after the budget is exhausted become **advice** (review continues,
a note on the card).

## 7. Implementation steps (after the operator's "ok")

| Step | What | Where |
|---|---|---|
| R-0 | the catalogue document (§4.0): schema, validator, test; roles = 10 `STAGE_ROLES` + `scout` + new ones; `route_class` ∈ `planning`/`coding`/`reviewing`; amendment to 00 §3/§4 | core |
| R-1 | the selector in Assessment: signals → `roles[]` with reasons and `catalogue_version` in both modes; `context.paths[]` and the flags `has_tokens`, `has_preview`, `onbase_red`, `readiness_gap` in `validate_request` and `docs/contract.md`; `policy_version` bump; a test for every §5.2 row | core (`task_analysis`) |
| R-2 | plugin: the scaffolding (`ALLOWED.roles` P `contracts.js:50`, `ROLE_AGENTS` P `roles.js:6`, GUI, stages from `roles[]` without duplicates, handoff rules per role instead of one template, reasons in the report, sending the new request fields) and **only test-designer**; security — fully in R-6a | plugin |
| R-3 | plugin: an exception to P `handoffs.js:51` only for qa-explorer; browser MCP detection, otherwise refusal (fail-closed) | plugin |
| C2 | core publishes for `vision` a narrow field `room_roles: ["ui-reviewer"]` (opt-in policy), `rooms` stays `false`: `ladder.routable` still gives no room a first attempt on `vision`, the `loop`/`panel_main` pools do not change (I1) | core |
| P-0 | room client: preview **before** review for tasks that touch the demo/interface (today only in `send_card`, R `cards.py:139`); one build per head; needs Q1 and qa-explorer | orchestrator |
| R-4a | room client: a `qa` role profile in S `roles` with `browser_tool_set`; `terminal` writes, so "read only" is held by the brief and the sandbox, not enforced; a check that the preview URL is reachable from the sandbox | orchestrator |
| R-4b(a) | room client: scout reads `roles[]` as evidence (I3); the room client sends the new request fields | orchestrator |
| R-4b(b) | room client: a test-designer room, held on `check_on_base` (the door refused a check that is green on the base), writes only test paths; reads the acceptance and existing public code, not the plan | orchestrator |
| M-1 | measurement: qa-explorer on 5 tasks (time, tokens, share of useful findings) before R-4c — **operator session work** after R-4a, not a room task (decided) | operator |
| R-4c | room client: a qa-explorer room with a preview URL; needs P-0 | orchestrator |
| R-5a | room client: ui-designer in the room plan (no dependency on R-4c) | orchestrator |
| R-5b | room client: ui-reviewer — after R-4c and C2; the ui-reviewer room takes `vision` only when the published `room_roles` names it, other rooms as now | orchestrator |
| R-6a | plugin: security-reviewer alongside the general one | plugin |
| R-6b | room client: security-reviewer in the review rotation by signals; a verdict with a blocker from either of the two reviewers blocks | orchestrator |
| R-7 | a11y / perf / docs | later, as a separate decision |

The `POLICY_VERSION` bump is done by R-1.

The orchestrator takes the core part read-only through a pinned version; changes to the Assessment contract are additive (`roles[]` is a
new field), with an I8 note (04).

## 8. Open questions

1. A QA acceptance failure is a fix round for the author, like review findings (so in §4.5). Is a separate round limit
   needed for QA?
2. How much does qa-explorer cost in the free band (browser + vision)? The answer is measurement M-1 (operator session)
   before R-4c.
3. Who accepts the analyst's proposal in the room client: the operator always, or readiness automatically if the proposal passes
   `queue_gaps`? Proposal: the operator for the first 10, then review.
