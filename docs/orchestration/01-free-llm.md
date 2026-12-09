> **Design record:** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# Agent orchestration — the free-llm core side

What the core must give orchestration, what already exists and what changes. The general logic is in
[00-architecture.md](00-architecture.md), the step IDs are in square brackets.

Core rules every change must follow (`AGENTS.md`): no provider/model names in code (provider differences are a
registry field); thresholds are policy keys or `hooks.env`; only `gateway_store` writes `config.yaml` and
`providers.yaml`, and only `model-plan` decides the lane composition; every new file gets a row in
`install/manifest.tsv`; every change comes with an offline test `python3 tests/<name>.py`; adding a field to the
contract is free, changing or removing one means a `version` bump and an entry in `docs/contract.md`.

## 1. Lanes today

The source of truth is the `ROLES` table in `litellm/lane_roles.py:104-134` (the fields are explained in its
docstring and in [../tiers.md](../tiers.md)). A lane group appears in the config when the policy `tiers:` names it
(`modelplan/candidates.py:65`, `modelplan/limits.py:265`); the role of a new lane can be set in the policy `roles:`
(`lane_roles.table()`, lines 247-256).

| Lane | Shape | Tools | Paid (`paid`) | Client (`client`) | Workstation key | Notes |
|---|---|---|---|---|---|---|
| `code` | loop | yes | `tail` (only after all free) | agent | yes | the fastest among those close in rating |
| `plan` | loop | yes | `any` (anywhere) | no | yes | may be NOT free if the account has paid models |
| `review` | loop | yes | `tail` | no | yes | `overall` rating; `apart_from: strong` |
| `reasoning` | loop | yes | `tail` | think | yes | the strongest among those close in rating |
| `strong` | loop | yes | `no` | agent | yes | agentic rating; `apart_from: code` |
| `fast` | single_shot | — | `no` | quick | yes | `request_tokens: 6000` |
| `bulk` | single_shot | — | `no` | no | yes | `request_tokens: 6000` |
| `interactive` | loop | yes | `no` | agent | no | for IDEs, `rooms: False`, `prefer_vision` |
| `plan-paid` | decisive | — | `any`, `paid_by_design` | no | no | paid reserve of an orchestrator |
| `lead` | decisive | — | `any` | no | no | gate by key alias (`lead_gate.py`) |
| `last-chance` | decisive | — | `any`, `paid_by_design` | no | no | PAYG queue, gate by key alias (`last_chance_gate.py`) |
| `review-static`, `arbiter` | decisive | no | `tail` | no | no | one-shot calls |
| `condense` | single_shot | — | `no` | no | no | — |

Aliases: `lane` (which `model-guard` switches to the last working lane), `task-analysis`.
The workstation key is the `MODELS` list in `litellm/workstation-key:34` plus public names (`workstation-key:83-97`).

**Important about "free".** `paid: no` does not guarantee that a lane is free:
- the policy `roles:` or the old keys `paid_tiers`/`paid_fallback_only` can change `paid` for a lane;
- the `paid: no` filter (`eligibility.py:390-395`) cuts off only rows of **paid accounts**
  (`modelplan/quota.py:329-333`: the account is in `paid_accounts` AND the class is above free). A row of a
  non-paid account with class `unknown` or `priced` passes the filter;
- the lane composition and provider prices change between plan writes.

Therefore the band is a property of the **current lane graph** (computed on every plan write), not of the name.

## 2. What is already published

| Channel | Content | Who reads it |
|---|---|---|
| `GET /v1/models` (LiteLLM) | a flat list of lanes, aliases and public names allowed to the key | all clients |
| `GET /v1/task-capabilities` (door `task-assessment-http`, :4100, assessment token) | per lane: `priceClass` (`free`/`premium`/`mixed`/`unknown`), `toolCall`, `contextTokens`, `outputTokens` (minimum over the fallback graph, 0 = unknown), `capabilities` (`advanced_reasoning`), `deploymentCount`, `fallbackGroupCount` (`litellm/task_capabilities.py`, `docs/contract.md` §1c) | plugin only |
| guard.json `lane_roles` | the role of each lane, pools (`POOLS` + derived `client`, `loop`, `paid`…) | an orchestrator; the plugin does not read it |
| `/model/info`, `/model_group/info` (LiteLLM) | per deployment / per group, without the fallback graph | an orchestrator's panel |

## 3. What changes

### 3.1 Lane variants for external agents [P3-2, P3-3]

- **`<lane>-free`** for every lane called by external clients: `code, review, reasoning, plan,
  strong, fast, bulk`. It is created **automatically** by `lane_roles` (a derived table row), a stable name
  on every gateway. A variant = the role of the base + a **strict free filter** (a new role flag, for example
  `strict_free: True`: only rows with `price_class == "free"` regardless of the account, `unknown` excluded) +
  `rooms: False`. The base's `apart_from` is translated to variants without widening (`review-free` ⟂ `strong`).
  The variant copies the tier specification (`want`, `request_tokens`, `min_quality`) from the base. Opt-out is by
  policy.
- **`<lane>-paid`** — a new mode `paid: "only"` (only non-free rows). Created only by an opt-in policy.
  The existing `plan-paid`, `lead`, `last-chance` are **not renamed** and not overwritten: an explicit `ROLES`
  row takes priority over a derived variant.
- The base `<lane>` without a suffix is mixed, unchanged. An orchestrator and its rooms work on it.

Why such an orchestrator is not affected: its name filter `^[a-z][a-z0-9]{1,20}$` (`ladder.py:120`) does not let a
hyphen through, so scout never routes to a variant; the literal `POOLS` do not change. `model-guard` probes
only `code, review, reasoning, plan` (`model-guard:101`) — variants do not double the probes.

### 3.2 Keys [P3-1, P3-4]

- A new role flag (for example `external: True`) for lanes that external clients see. `workstation-key`
  builds its list from `lane_roles`: aliases (`lane`, `agent`) + `<lane>-free` for every external lane +
  the base external lanes for a transition period + public names. This closes the `MODELS` ↔
  `client_lanes()` mismatch (AUD-18) without losing `plan`/`review`/`bulk`.
- A **paid client key** (opt-in): a separate alias (for example `client-paid`), a LiteLLM budget (the real
  limit in money), access only to `-paid` variants. The `-paid` lanes are guarded by a fail-closed gate by key
  alias, modelled on `lead_gate.py`. Units/timers, if needed, are `enable=no` in the manifest.

### 3.3 Lane cards [P2-1 … P2-6, P2-11]

Computed by the **planner** when writing the plan (the chain order, `written_order`, is known there) and
published in guard.json next to `lane_roles` (field `lane_cards`, additive, guard.json stays v1). The door only
serves the finished result; if `lane_cards` is missing, it builds them as now (compatibility). One calculator —
the functions of `litellm/task_capabilities.py`, extended.

The shape of the `GET /v1/task-capabilities` response stays `schemaVersion: 1`; new fields are **only added**
(the plugin rejects any other `schemaVersion`, `contracts.js:389`):

```json
{
  "schemaVersion": 1,
  "gatewayOrigin": "free-llm-gateway",
  "generatedAt": "2026-11-18T10:00:00+00:00",
  "lanes": {
    "code-free": {
      "priceClass": "free",
      "band": "free",
      "variantOf": "code",
      "toolCall": true,
      "contextTokens": 131072,
      "headContextTokens": 262144,
      "outputTokens": 8192,
      "limitsComplete": true,
      "capabilities": ["advanced_reasoning"],
      "families": ["<family-of-head>", "<family-2>"],
      "basis": {"toolCall": "measured", "contextTokens": "declared", "outputTokens": "declared",
                "vision": "unknown", "advanced_reasoning": "declared"},
      "checkedAt": "2026-11-18T09:55:00+00:00",
      "deploymentCount": 6,
      "fallbackGroupCount": 3
    }
  },
  "publicModels": [
    {"id": "<account>:<model>", "band": "free", "contextTokens": 131072, "toolCall": true,
     "basis": {"toolCall": "measured", "contextTokens": "declared"}}
  ]
}
```

Field rules:
- `band`: `free` — all classes are free; `included` — all are included; `priced` — all are in {included, priced}
  and at least one is priced; `mixed` — free together with paid; `unknown` — there is an unknown class or the
  graph is incomplete. `mixed` and `unknown` are **not the target of any band** in the plugin. `priceClass` stays
  as it was (old clients).
- `contextTokens`/`outputTokens` — the guaranteed minimum over the graph (as now); `headContextTokens` — the head
  model; `limitsComplete: false` explains why `contextTokens = 0`.
- `families` — families (the same weights, `identity`/`lane_served.family`) in chain order, without repeats,
  the head first.
- `basis` — the weakest source over the whole lane graph. Order from weakest to strongest:
  `unknown` < `declared` < `configured` < `inherited` < `measured_direct` < `measured`.
  Sources: bench through the gateway (`bench-big.json` `tools_ok`), `tools_ok_direct`, inherited values
  (`<field>_inherited_from`, `capability_carry.py:15-22`), the provider catalogue, the deployment `model_info`.
- `vision` appears in `capabilities` only when **every** model of the graph declares `image` in
  `input_modalities` (an intersection, `capability_carry.py:22, 45`).
- `publicModels` — separate from `lanes` (not `directModels`: that name is already taken in the plugin).
- Response size: a test that a realistic document is < 128 KiB (a limit on both sides, NEW-10).

**Access** [P2-11]: besides the assessment token, GET accepts the client's **generation key**. The door checks
it with a loopback request `GET /v1/models` to LiteLLM using that key and returns cards only for the lanes
available to the key (except the gated `lead`/`last-chance`). GET only (the Assessment POST — assessment token
only). Negative cache, semaphore, a bounded LRU keyed by the HMAC of the key with a process salt; the key is not
logged.

### 3.4 The `vision` lane (opt-in) [P4-2, P4-3]

- A `vision` row in `ROLES`: loop, tools, `paid: tail`, `rooms: False`, `client: "no"`, in `AFTER_LEGACY`
  (so that the legacy policy does not give it `paid: any`, NEW-02), a new hard modality filter field (unknown →
  deny) on top of `prefer_vision` (the latter already lifts the name exclusion of `-vision`/`-image`,
  `eligibility.py:27`).
- The lane group exists only if the operator adds `tiers: vision` to the policy. The `ROLES` row itself will
  still appear in guard.json `lane_roles` — a consumer of guard.json should expect it.
- The `-free` variant `vision-free` — by the same rule as 3.1.

### 3.5 Long context

We do not add a separate lane. A stage that needs a large context chooses a lane by `contextTokens`. If the
live inventory (S-1) shows that no lane fits what is needed, add a lane only through policy
(`tiers: <name>: {request_tokens: N}` + `roles:`), without code.

### 3.6 Task Assessment

- Door: only `task-assessment-http` (:4100). Remove the duplicate `litellm/task-assessment` (:4087) [P0-2].
- The engine does not change the set of roles and does not recommend new lanes (`_free_lane_for`,
  `task_analysis.py:963-973`): translating `code` → `code-free` and finding a lane by capability is the plugin's
  job.
- New, additive: the context key `has_images` → stages that read images get
  `required_capabilities: ["vision"]` [P4-4]. The plugin already accepts any capability string
  (`contracts.js:425`), so the order is: first the plugin learns to find a lane with `vision` (P2-7) and to pass
  the image (P4-1), then the engine starts emitting it.

## 4. Scenario coverage

In short: only `vision` is missing; long
context and `plan` as free depend on live numbers (S-1); `plan-free` closes the second problem.
