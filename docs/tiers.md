# Lanes, not models

A client asks for `code`. It does not ask for `nvidia/nemotron-3-ultra-550b`, and it must not: the model
behind a lane changes whenever the measurement changes, which is the entire point. A free provider withdraws
a model without notice, a quota empties, a model starts answering `HTTP 200` with tokens that are not text —
and the name a client sends keeps working through all of it.

## The lanes

| lane | for | judged on |
|---|---|---|
| `reasoning` | the hard turn: a plan, a design decision, a long diff | quality at full request size, with tools |
| `code` | ordinary agent work, the default | tool-call rate and latency at full size |
| `review` | reading a change and judging it | quality; one call, so speed matters least |
| `plan` | planning and short reasoning | quality |
| `fast` | titles, summaries, one-liners | speed only, judged at a small request size |
| `interactive` | a person's own client: an IDE agent, a browser assistant that hangs up at 60 s | tool calls; at or above an agentic floor (the median of the tool-calling routes), the shortest measured wait leads; the chain ends inside the client's 60 s; no room may call it |
| `bulk` | mass, unattended, tolerant of a bad answer | throughput |
| `plan-paid` | the same work when the free lanes are on limit; no free model is expected here | quality, and cost per step |
| `strong` | a loop lane for work that needs the best agentic model; the rung a room escalates to | the agentic rating, kept apart from `code` |
| `vision` | opt-in: only models that take images (below) | tool calls, with image input |
| `lead`, `last-chance` | opt-in: a strong model for few calls; the pay-as-you-go rung of last resort (below) | quality; a rung that is spent only on purpose |
| `review-static`, `arbiter`, `condense` | single calls: a static review, a decision that must not be wrong (`arbiter` never admits an unrated model), one small completion | the role's own rating category |
| `<lane>-free`, `<lane>-paid` | derived variants for external agents (below) | the base lane's rules, with a stricter price filter |

The table is `ROLES` in `litellm/lane_roles.py`; the guide to choosing among them for a subagent is the
[`free-llm-lanes` skill](../agent-tools/skills/free-llm-lanes/SKILL.md), whose `reference.md` is generated from it.

A **room** below means any long-running agent session whose virtual key matches `AGENT_CALLERS` (default `room-*`,
`litellm/caller_classes.py`); a person's own client matches `CLIENT_CALLERS` (default `client-*`).

A lane's name is a **role**, and what a role needs is one table, `litellm/lane_roles.py` (`ROLES`; a policy
`roles:` block overrides a field, and the legacy keys `require_tool_calls`, `smart_first_tiers`, `paid_tiers`,
`paid_fallback_only` and `volume_reserve.tiers` still decide their field for every lane but one added after them,
`interactive` - a list written before it existed says nothing about it). Beside the lanes above
it knows `strong` (a loop lane judged on the agentic rating), `review-static` and `arbiter` (a few single calls
whose answer decides something; `arbiter` never admits a model with no rating) and `condense` (one small
completion). Each role says how it runs (`loop`, `decisive`, `single_shot`), whether a model must call tools
reliably, where a priced deployment may stand (`any`, only behind every free one, or `no`), and how its head is
chosen among routes within a few points of the best rating: `code` takes the fastest of them, `review` and
`reasoning` the strongest. `interactive` is the one lane where latency is a first-class criterion: among ALL the
routes at or above its floor (never one under it) the shortest expected wait leads and orders the chain - the
route's p90 when it answers, its head timeout when it fails, weighted by its failure share; waits within 20% (or
2 s) of each other count as equal, and then a route that takes images goes first. Its role's `patience` (60 s)
gives it a short clock: a 50 s chain, the head cut at 25 s (also the p95 a head may have), every link given the
rest, so a slow head hands over while the client still listens. A room's key (`AGENT_CALLERS`) that asks for it
gets `403` (`room_gate`).

### `vision`: opt-in, only models that take images

`vision` is a loop lane with tool calls whose pool is only the models whose catalogue row states `image` among its `input_modalities`
(role field `needs_image`; a row that states none - an absent, empty or malformed value - is refused, never guessed). It is paid only behind
every free row (`paid: tail`), no room may call it (`rooms: false`), no person's client key lists it, and an external agent's key may
(`external`: a derived `vision-free` holds only free rows with image input). A legacy `paid_tiers` / `paid_fallback_only` says nothing about it.
It exists only on a host that asks for it: add `vision:` under `tiers:` (for example `vision: {want: quality}`); with no such tier the
role row alone makes no group.

#### A lane named like a group of your own

Some hosts already hold a hand-written group called `vision`. `model-plan` never overwrites a group it did not write: when `config.yaml`
holds a `vision` group some row of which lacks the planner's stamp (`model_info.client`), the lane is not written, the run says so
(`lane vision was not written: ...`, and a warning notice on a write), and the group is left exactly as it is. To migrate, rename your group
(or remove it, once nothing calls it), then keep `tiers: vision` in the policy and run `model-plan` again; the next run writes the lane.
`litellm/llm-verify` still asks the name `vision`: with the lane on, that is the lane; with a group of your own, it is your group.

### Variants for external agents (`<lane>-free`, `<lane>-paid`)

A person's agent on a workstation (`workstation-key`) is given the lanes whose role says `external: true` (`code`, `review`, `reasoning`, `plan`, `strong`, `fast`, `bulk`),
and for each of them a derived **`<lane>-free`**: the same role and the same tier (`want`, `request_tokens`, `min_quality`, ... are copied from the base lane by the
planner), but a row stands in it only if its price class is `free`, whatever its account (`strict_free`; `unknown`, `priced` and `included` rows are out - the `paid: no`
filter alone only removes the rows of paid accounts), and no room may call it (`rooms: false`). A variant's `apart_from` names its own counterparts (`review-free` is kept
apart from `strong-free`). The variants are derived, never written in `ROLES`; a row of that name there stands as written (`plan-paid` is not a variant of `plan`).
A `<lane>-free` variant also keeps only rows whose context window is known and at least the policy key `free_variant_min_context` (default 8192), and whose output limit is known (the catalogue's `max_output`, or a configured `max_tokens` / `max_completion_tokens`; `capability_carry.output_limit`, the figure the lane card uses): a lane card's `outputTokens` is the minimum over the whole chain and 0 when any row's limit is unknown, which an orchestrator that needs a minimum output refuses. The base lanes keep such a row.
Switch one off with `roles: {code-free: {disabled: true}}`; any other field written under a variant's name is laid over the derived row.

A `-paid` variant is the exception to "free lanes only": only the paid client key (`workstation-key --paid --budget <USD>`, alias `PAID_CLIENT_ALIAS`, default
`client-paid`) may call it, under a required LiteLLM budget; `paid_variant_gate` refuses every other key, the master key included, with a 403 and journals the
refusal. Its task-capabilities cards are shown to a key whose model list names the variant, which in practice is that key alone.

`<lane>-paid` exists only when the policy opts in (`paid_variants: [code, review]`): the role says `paid: only` (priced rows and nothing else), paid by design, no
rooms, no client key; the workstation key never lists it. Room clients keep working on the base lanes, which are not changed: a variant has a hyphen in its name,
and no pool of `lane_roles.POOLS` holds one. `lead`, `last-chance` and `plan-paid` stay what they are.

Two more lanes exist only when you mark providers for them, through the `lanes:` block of the policy (see
[policy.md](policy.md)):

* **`lead`** — a strong model for few, high-value calls (splitting a task, reviewing a diff). The strongest free
  models fill it when nothing is marked.
* **`last-chance`** — the one rung where pay-as-you-go money, or a free allowance too small for ordinary work,
  may be spent. It appears in no other lane; `last-chance-scrub` removes a marked provider from any other lane,
  and the planner refuses to write a config that has one there.

Both lanes are guarded by a proxy callback that admits a caller by the **alias of its key**, matched against
shell-style patterns set in `hooks.env`: `lead` by `LEAD_CALLERS` (default `lead,lead-*`, `litellm/lead_lane.py`;
more exact aliases through the `LEAD_CALLER_ALIASES` environment variable of the proxy), `last-chance` by
`LAST_CHANCE_CALLERS` (default `last-chance,last-chance-*`, `litellm/last_chance.py`) and nothing else. Mint such
a key in LiteLLM with `key_alias` set to a name that fits; any other caller, the master key included, gets `403`.

Each lane is a chain: a primary plus fallbacks. `model-plan` builds them under two rules that exist because
of specific failures — **never the same provider twice in a row** (a fallback that shares the primary's
quota is not a fallback), and **the same model through a different provider first**, because an identical
model at another host is the closest substitute there is.

## The planner and its owner inputs

`model-plan` turns the catalogue, the evidence and the policy into every lane's chain and writes the config;
nothing else decides lane membership or order. It is the package `modelplan` (`litellm/modelplan/`) behind a
fixed launcher, installed as one release that is swapped atomically and can be rolled back
(`modelplan-install --rollback`). `model-plan --check` writes nothing and fails when a lane would have no head;
`--apply` builds a proposal and shows the difference; `--apply --write` installs it. Each time it writes the
config it lists the proxy callbacks that config needs.

**The owner can favour a model for some days.** `model-favour set <provider:model> --lanes all --days 1 --why "..."`
puts a deployment at the head of the lanes it passes the hard checks for (key, tool calls, context window, a free
price class), ahead of every rated model, until the day it names; `list` and `remove` complete it. It is the one
exception to "a secondary signal never outranks the rating": it is the owner's decision and it has an end date. The
plan says which lane carries a favour, until when and why.

**Models with no public rating are measured on our own tests.** `measured_rating.py` takes a free model the rating
sources do not know and checks it on a fixed set of checkable tasks and review items; a pass makes it an *audition*
link, late in the chain, never the head. It is optional, off by default (`measured-rating.timer`), and starts in
shadow: it records and the planner ignores the result until the policy key `measured_rating_shadow` is switched off.

**Room clients stay on their link.** A room keeps being served by the link of its lane that answered last, so it
does not move between models and lose the provider's prompt cache, until that link fails (`room_sticky`; which
keys are rooms is `AGENT_CALLERS`, see [policy.md](policy.md) and `install/hooks.env.example`).

## One alias, for clients that cannot follow a moving name

* **`lane`** — re-pointed by `model-guard` at whatever it last measured as working, and never at a model in
  `agent_unfit`. This is the name a client should use unless it has a reason not to. Typing `code` into a
  shell profile is how a workstation ends up on a lane the gateway moved off hours ago.

## How a model earns a place

Four kinds of evidence, and they are not interchangeable:

1. **a public rating** — `quality-index-build` writes `/etc/litellm/quality-index.json` from a published
   leaderboard. It is a starting point and nothing more: a rating without a latency measurement is what put
   a model rated 51 into `plan` while it was taking 100 seconds to begin answering.
2. **our own latency and correctness** — `model-score` runs four checkable tasks straight at the provider,
   one model at a time, and writes `/etc/litellm/bench.json`. Straight at the provider on purpose: scoring
   an alias scores whatever answered, and an alias is a chain.
3. **behaviour at size** — `model-context-bench` sends a real ~30k-token payload with a checkable answer and
   writes `/etc/litellm/bench-big.json`. This is the one that separates "works" from "works on a toy
   prompt": a model benched at 0.53 s per solved task on small prompts took 250–280 s per call at 60k,
   because the provider answered 429 and the proxy retried until one got through.
4. **what happened in production** — `model-health` sorts the spend log's failures by cause and writes
   `/etc/litellm/health.json`. Only failures the model or its endpoint caused count against it; a rate
   limit is not a refusal.

And one kind of evidence no probe can produce:

**`agent_unfit`.** A model that returns a real tool call in 1.4 seconds and abandons a task in four minutes.
Three long tasks proved it in one evening; every probe passed. So it is carried in the policy as knowledge,
with a date and a sentence, and the planner never leads a lane with it.

## What a lane can be, in a verdict

`model-guard` writes one of five verdicts per lane into `/etc/litellm/guard.json` (see
[contract.md](contract.md) §3), and the distinction between the last three is the useful part:

| verdict | meaning |
|---|---|
| `ok` | answered a full-size request with a real tool call, quickly enough |
| `slow` | answered correctly, too late to finish a long task |
| `prose` | wrote the tool call as text — a success to a status counter, a failure to an agent |
| `garbage` | answered `200` with tokens that are not text |
| `dead` | did not answer |

A lane can also be **on limit**: nothing is wrong with it, the allowance is spent, and `paused_until`
carries the provider's own reset time. That is a thing to wait for, not to retry harder at.
