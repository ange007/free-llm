# Task Analysis Engine — what a task IS and how to execute it

`task_analysis` is a stateless Decision Engine in core. It does not execute tasks, does not start agents,
does not keep state between calls, and does not touch the caller's files. It **reads** a task (text plus
optional structured metadata), rates five independent characteristics, decides whether decomposition is
needed, and returns a versioned JSON document: what the task is, which sequence of stages to execute it in,
which lane is needed at each stage, and where a premium model earns its place.

One implementation, three doors:

| door | how | who |
|---|---|---|
| HTTP | `POST /v1/chat/completions` with `model: "task-analysis"` (alias) | an agent, the CLI, any HTTP client |
| CLI | `task-analysis` (stdin → JSON document on stdout) | a person, scripts |
| MCP | the `analyze_task` tool, provided on the consumer's side (not by this repository) | the consumer's agents |

The doors are thin wrappers around a single `task_analysis.analyze()`. They contain no business logic.

## Four modes

| mode | what it does | when |
|---|---|---|
| `heuristic` | deterministic analysis from signals, with **no** LLM call at all | simple tasks, offline, verifiability |
| `llm` | one call to a configurable small model with a strict JSON contract | when semantic reading of the text is needed |
| `auto` (default) | heuristic first; if the reading needs interpretation (complex/ambiguous/risky, or short without metadata) — it gets the LLM and merges the two by transparent rules | by default |
| `model` | a different contract: code extracts facts only; the classifier decides `kind`, `writes` and `difficulty`; when it cannot, the document asks the user. It never falls back to the heuristic reading ([contract.md](contract.md) section 1d) | the plugin's default |

The `auto` rule is declared, not guessed: **ask the LLM when** `complexity >= 4`, or `risk >= 4`,
or `scope >= 4` and `uncertainty >= 3`, or the heuristic's confidence is below 0.55 (the signals are thin).
**Do not ask when** everything is <= 2 (simple, unambiguous, small) and metadata is present. A short task **without**
metadata should ask: short does not mean simple. If the LLM is unavailable, it degrades to heuristic,
and the document says why (`fallback_used`, `limitations`).

The heuristic does not read text length and does not count words as complexity. Every number has a named
signal in `signals`. The keyword lists are English, words match whole (not as substrings: `auth` is not
found in `author`); for text where more than 10% of the letters are not Latin, the heuristic honestly raises
`non_english_text`, lowers confidence, and says in `limitations` that the LLM mode reads it — `auto` mode
always asks the model for such text. The heuristic takes the task size from facts in the brief: file paths in the text and items of the
`files:` front matter raise scope (`files_named_in_brief`) if the caller did not pass
`affected_files`; the number of files, acceptance items, and explicit volume estimates add no more than
+2 to complexity (`size_in_complexity`). A single-stage task gets a role by type (research → researcher, planning →
planner, review → reviewer), not always implementer. The regression set of synthetic briefs is
`tests/task-analysis-benchmark.py`; the evaluation on real tasks (2026-11-18) is a private record.

## Five characteristics (1–5)

| field | what |
|---|---|
| `complexity` | logical depth, not size |
| `risk` | the cost of a mistake, not the size of the change |
| `scope` | how far the change spreads, and dependencies |
| `uncertainty` | how much is unknown |
| `verifiability` | how objectively the result can be verified |

Additionally: `task_type` (11 types, including `mixed`), `decomposition` (`none` / `recommended` /
`required`), `confidence` — a reading, **not** a calibrated probability (the document does not pass it off as
statistics).

## Findings: facts, assumptions, unknowns

Every finding is a statement with a `basis`:

- `observed` — confirmed by what the caller actually sent (a metadata field, a word in the text, a constraint);
- `inferred` — a reasoned conclusion, not a confirmed fact;
- `unknown` — there is **no** information; the finding names the gap rather than filling it.

The main rule of the section: **absence of data is `unknown`, never a statement about the project**.
The caller did not mention tests → "test coverage is unknown; verify before changes" (`unknown`), not
"the project has no tests" (that would be `observed` and a lie). `critical` needs a concrete basis
(security + production-critical together); it is never the default. Categories: `missing_information`,
`ambiguity`, `risk`, `testing_gap`, `validation_gap`, `dependency`, `decomposition`,
`compatibility`, `security`, `performance`, `other`.

`missing_information` is a separate field: short questions to the caller with a `blocking` flag
(cannot safely continue without an answer / can continue with the stated assumptions).
For a simple task with full context the list is empty — no unnecessary questions are generated.

## Policy Engine: decisions separate from scores

The policy is a table of rules, versioned (`policy_version`), explainable (every verdict is a sentence in
`explanations`). No ML, no training. Separately from the LLM scores it decides:

- **strategy**: `direct`, `plan_execute`, `research_synthesis`, `implement_validate`,
  `review_escalate`, `adaptive`;
- **stages**: each has `id`, `purpose`, `role`, `depends_on`, `recommended_lane` (a lane role, not a
  model), `model_tier`, `required_capabilities`, `validation`, `escalation_conditions`.
  A simple task is one stage (excessive decomposition is a defect); a large architecture is
  exploration → research → risk → synthesis, where synthesis is `premium_preferred`, because that is where
  a free model is weakest (synthesis/the final verdict), not where it is good (reading code).
- **premium**: `free` / `premium_preferred` / `premium_required`. The policy **never invents**
  `premium_required` — it is a caller constraint (`context.premium_required: true`), which the
  document carries as a limitation with a stated free alternative.

## The classifier is a separate model, not the one being recommended

Configuration (keys in `hooks.env`, all optional, empty = unset):

```
TASK_ANALYSIS_ENABLED=true            # turn the door off entirely
TASK_ANALYSIS_MODE=auto               # default mode
TASK_ANALYSIS_CLASSIFIER_SELECTION=lane   # lane | model | auto
TASK_ANALYSIS_CLASSIFIER_LANE=fast
TASK_ANALYSIS_CLASSIFIER_MODEL=
TASK_ANALYSIS_MIN_CONTEXT_WINDOW=8192
TASK_ANALYSIS_MAX_INPUT_TOKENS=3000
TASK_ANALYSIS_MAX_OUTPUT_TOKENS=600
TASK_ANALYSIS_TEMPERATURE=0
TASK_ANALYSIS_TIMEOUT_SECONDS=15
TASK_ANALYSIS_MAX_RETRIES=1
```

Selection priority: the request's explicit model → the request's lane → the configured lane → auto-selection from
`guard.json` (`lane_roles`: single_shot, few_calls, the client lane) → heuristic fallback.
A request may override **only the name of the target** (`classifier.lane` / `classifier.model`); the allowlist,
quotas, and limits are read from the host — an override from above does not bypass the policy.

Optimization for small models: one call, a compact system prompt, low temperature,
bounded output (600 tokens), a timeout, bounded retries (only for codes that a retry can fix).
The response is validated strictly: invalid JSON, out-of-range values, an unknown
`task_type` — each is a **fallback with a stated reason**, not an invention of fields.

## Input safety

- The request is data, not commands: clipping (`task` up to 20,000 characters, context up to 32 fields,
  constraints up to 24 × 200), unneeded fields are dropped.
- **Recursion**: a task that names an endpoint ("run the task-analysis of …") gets a 400 refusal,
  before any scoring. A room does not route an analysis of analyses.
- Prompt injection: the input text reaches the LLM prompt as **the task text**, never as a
  directive; no request field overwrites the host configuration.
- The door (alias `task-analysis`) is strict about what counts as a request: a JSON object with `task` or a
  JSON string. Prose sent to the alias passes through as an ordinary `fast` lane completion —
  a client that wrote a sentence instead of a request never meets a 400.
- On a host without the callback the alias degrades to a `fast` completion: not a refusal, but a degradation.

## Document contract

`schema_version` 1.1, `policy_version` 1.2 (1.0 → the analysis+recommendation core; 1.1 →
`findings` + `missing_information`; 1.2 → `roles[]`, the roles chosen from the role catalogue). Adding fields is free; changing/removing them bumps the
version. The following are always kept distinct: `signals` (facts about the text/metadata), LLM scores
(prefix `llm:`), policy recommendations, `limitations` (limits of the analysis itself).
`metadata` carries **what was actually used**: `classifier_model`/`classifier_lane`,
`classifier_seconds`, `llm_used`, `fallback_used` — requested ≠ used, and the document
does not invent what it does not know (`null`, not empty).

The full contract is in [contract.md](contract.md), section 1b (the door), 1c (lane capabilities) and 1d (`model` mode).

## Classifier benchmark

`local-probes/task-analysis-bench.py` (explicit, with network, on the gateway) compares candidates by
valid/schema conformance, agreement of type/decomposition/scores with a reference set (9 tasks,
human labels), latency, and fallback rate. The verdict it keeps: **the least resource-hungry
model that passes the bar** (type_agree >= 0.7, score_close >= 0.7), not "the smarter one".
Substitutions of type (coding/refactoring, debugging/refactoring, ...) do not count against a model — two
competent readings can name the same thing differently.

Live run 2026-11-16 (fast lane, 9 tasks, 1 repeat): `fast` — 2.9 s average,
type 0.89, scores 0.67, fallback 0; `plan` — 12.5 s, type 1.00, decomp 0.67;
`strong` — 11.0 s, type 1.00, scores 0.75, **fallback 5/9** (unstable); `code` — 14 s,
type 1.00. Conclusion for the configuration: `fast` is the default classifier (the fastest,
adequate quality, no fallback); `plan` — when maximum type accuracy is needed.

## Limitations

- The heuristic word lists are English. Ukrainian/mixed text is read by the LLM mode; the heuristic
  for it is metadata plus a stated limitation, not a read text.
- The benchmark is 9 tasks, one repeat: a starting point for configuration, not a ranking reference for models.
- `confidence` is a reading, not a probability; calibration has not been done and is not passed off as
  done.
- The engine does not see the repository. Metadata (`affected_files`, `tests_available`,
  `production_critical`) is what the caller **confirmed**; its absence is `unknown`.

## Example (live, 2026-11-16, lane `fast`)

Request: `{"task": "Design the architecture of a scalable authentication system that replaces
the session store, integrating the identity provider and billing", "context":
{"repository_summary": "Backend service", "affected_files": 20}, "mode": "auto"}`.

Response (abridged): `architecture`, c=4 r=4 s=4 u=3 v=2, `decomposition: required`,
strategy `research_synthesis`, premium checkpoint `recommended` (stage `synthesis`),
4 stages: `exploration` (code/free) → `research` (strong/free) → `risk` (review/free) →
`synthesis` (plan/**premium_preferred**), `llm_used: true`, 1.2 s.

## The OpenCode plugin

The OpenCode orchestrator plugin `agent-tools/opencode/fl-orchestrate` is the consumer built on this door: it asks for one
assessment per brief (`model` mode by default), applies the strategy and stages as a plan, starts a premium stage only
when `premium_checkpoint` is `recommended` and its own settings and the person allow it, and asks again when the
`reassessment_triggers` fire. It reaches the engine through the optional `task-assessment-http` service, whose setup is in
[SETUP-CORE.md](../SETUP-CORE.md#connecting-opencode-task-assessment); install and settings are in the
[plugin README](../agent-tools/opencode/fl-orchestrate/README.md). The design record behind it is
[orchestration/](orchestration/00-architecture.md) (a record of intent; the code and [contract.md](contract.md) are authoritative).
