---
name: free-llm-lanes
description: >
  How an agent connected to a free-llm gateway chooses lanes (models) for its own subagents and parallel work,
  cheaper and faster: what to split off, which lane for which job, how to read live lane facts, when money may
  be spent. Use before spawning subagents, defining subagent models, or fanning out parallel work against the gateway.
  Not for the fl-orchestrate orchestrator, which picks lanes for its own stages.
triggers: [subagent, lane, parallel, delegate, model choice, free-llm, fan out, task tool]
---

# free-llm lanes for subagents

A lane (`code`, `review`, `fast`, ...) is a role, not a model: the gateway re-points it at whatever it last measured as working.
Choose the lane by the job, read the live facts, spend nothing without consent. The shipped roles per lane are in
[reference.md](reference.md) (generated from the gateway's code; a gateway's policy can differ, so live facts win).

## 1. Split or not

- Do not spawn for a task of 1-2 tool calls; do it yourself. A subagent costs a brief, a wait and a check.
- Parallel is fine for independent read-only work: search, listing, reading several files, summaries, independent reviews.
- Never run two writers on the same files in parallel. One writer at a time per tree; give a second writer its own copy or wait.
- Batch small lookups into one subagent with a list, not one subagent per lookup.
- Fan out only as far as the key's rate limit allows (a workstation key is about 60 requests a minute across all your subagents).
  A tight loop of agents is what empties a free daily allowance; stop at 3-4 parallel unless the user says more.

## 2. Lane per kind of work

| work | lane | note |
|---|---|---|
| search, listing, lookups, summaries, classification | `fast` or `bulk` | no tool-call guarantee: if the subagent must call tools, check the card says `toolCall: true`, else use `code` read-only |
| edits, implementation, tests | `code` | agent loop with tools; fast route within the quality margin |
| planning, decomposition | `plan` | few calls, slow is fine |
| review | `review` | pick a lane whose head family differs from the author's (see below) |
| hard debugging, architecture | `strong`, or `reasoning` for a pure thinking question | slower (up to 120 s per call); use sparingly |
| images in the input | `vision` | only if `GET /v1/models` lists it (opt-in on the gateway); never send images to another lane |

- Simple does not mean cheap in wasted waiting: a job the main thread can finish in one or two tool calls costs more as a
  subagent (a brief, a wait, a check) than inline. Send off work that needs its own context window, its own tools, or a
  different head, not work that is merely small.
- Prefer the `<lane>-free` variant when it is listed: free rows only, so it can never spend money. The base lane may put a priced row
  behind the free ones (`tail`) or even first (`plan`).
- Review independence: read `families` (head first) from the author's lane card and the reviewer's lane card; use a reviewer whose
  first family differs. `review` is kept apart from `strong`, not from `code`, so check. If the families cannot be read, say the review
  is not independent rather than claim it is.
- A person's own tool lane `interactive` and the `lead`, `last-chance`, `plan-paid` lanes are not for your subagents.

## 3. Read live facts, do not trust this text

1. Lanes your key may call: `GET <gateway>/v1/models` with the key (`Authorization: Bearer <key>`). Use only names in that list.
   A workstation key lists the aliases, the `<lane>-free` variants and the base lanes; a lane not listed is refused with 403.
2. Lane cards: `GET /v1/task-capabilities` on the gateway's Task Assessment service (a separate origin from the proxy; the
   service's default port is 4100, the operator may publish it elsewhere: ask, or read the plugin's assessment URL setting).
   It accepts the same client key as the bearer token (the service checks it against `/v1/models`) and returns only your lanes.
   A card has `band` (`free`, `included`, `priced`, `mixed`, `unknown`), `contextTokens` and `outputTokens` (guaranteed minimums;
   0 means unknown), `toolCall`, `capabilities` (`vision`), `families` and `basis` (how each figure is known: `measured`
   beats `declared`).
3. Without cards (401, 404, unreachable, or only the assessment token works): use the reference table, say the figures are unverified,
   assume a small context (hand each subagent a few files, not a repository), assume `fast`/`bulk` cannot call tools, and cap parallelism at 2-3.
   Do not ask the user for the assessment token; ask them to expose cards for your key.
4. Use the card:
   - `contextTokens` below the job's size: split the job or pick a lane with more; never hand a 200k-token job to a small-context lane.
   - agentic subagent (reads, edits, runs commands) needs `toolCall: true`.
   - `band` other than `free` (or an unknown band): treat as money, section 4.
   - `basis` `unknown` or `declared` for the figure that matters: test with one cheap call before fanning out.

## 4. Money

- Free first. Use `-free` lanes or lanes whose card band is `free`. `included` (subscription quota) and `priced` (per token)
  need the user's consent for this task; ask once with the expected volume, then keep to it. `-paid` variants exist only for the
  paid client key: never use one unasked.
- 429, "quota", a held lane, a timeout storm: wait and retry with backoff, or move to another free lane. Never switch to
  a paid or included lane because the free one is busy; report it and let the user decide.
- A subagent that loops without progress is spending allowance others share: stop it after a few steps (set `steps`) and report.

## 4a. The model provider's own limits (not the gateway's)

A lane error is not always the gateway's. An answer like "the usage limit has been reached", "rate limit exceeded" or
"insufficient quota" can be the *model provider's* cap behind the row the lane currently points at, coming back with the
gateway's 200. It looks like a task failure, so it burns a whole subagent before it says anything.

- Read it as: that row is exhausted for now, not the lane or the gateway. Check which row it was (the lane's card head,
  the gateway's log or the user) before blaming the job.
- Move to another free lane (another `-free` variant or another lane) or wait out the limit; the gateway will usually
  re-point the same lane at a healthy row on its next plan.
- Do not retry the same subagent in a tight loop: every retry re-runs the prompt against the same exhausted row. One
  retry after a backoff, then a different lane or a stop.
- When every free lane hits a provider limit, stop fanning out, tell the user which rows are exhausted and wait or ask.
  Never fall back to a paid or `included` lane because the free ones are capped.
- Checkpoint before you wait: park the worktree state and findings on disk (see section 5) so a resumed run does not
  redo finished work after the limit lifts.

## 4b. The session's model and the subagent's model are two choices

In most clients a subagent inherits the session's model unless it is pinned. When the session runs on one concrete
provider row (`free-llm/<provider>:<model>`), every subagent inherits that row, and one provider limit on it takes
down all subagents at once - the symptom is a fan-out where nothing runs.

- Name the lane for the subagent (`free-llm/code`, `free-llm/review`, ...) or configure the subagent agents with their
  own model (section 6), instead of letting them inherit a row-pinned session model.
- Switching the session's model does not move an already-running subagent: a resumed subagent session keeps the model
  it was created with. Start a fresh subagent session to pick up the new model, and carry the state with the brief.
- Verify one cheap call on the intended lane before a fan-out; a fan-out is where a wrong model choice is most expensive.

## 5. Brief, verify, clean up

- Brief a subagent as a peer with no memory: goal, exact files and paths, what is already ruled out, constraints (read-only or
  which files it may write), output format (a short list with `file:line`, or a diff, or a yes/no with evidence).
- Verify claims yourself: reread the cited lines, run the tests, check the diff. A free model's confident summary is a hypothesis.
- Clean up what you made: scratch files and directories, temporary worktrees, test projects. Remove them when the work ends,
  also on failure, after checking nothing unique is inside.

## 6. Per client

### OpenCode
Subagents are agents with `mode: subagent`, called through the `task` tool; each takes its model as `free-llm/<lane>` (the provider's
`models` must list the lane). The snippet uses the base lanes that exist on every gateway; switch each to `<lane>-free` when `/v1/models` lists it (a `-free` lane exists only after the planner has written the variants). A client key may call `fast` and `code` but not `plan` or `review`: those need the workstation key. Put this in `opencode.json` (or `opencode.jsonc`, which allows the comments):

```jsonc
{
  // switch each model to <lane>-free when /v1/models lists it
  "agent": {
    "scout": {            // read-only search and summaries; needs a card with toolCall true, else use code here
      "description": "Read-only search, listing, summaries. Returns file:line facts, no edits.",
      "mode": "subagent", "model": "free-llm/fast", "temperature": 0.1, "steps": 8,
      "permission": { "edit": "deny", "bash": "deny", "task": "deny" }
    },
    "coder": {            // the one writer in a tree
      "description": "Implements one scoped change in the named files and runs the named tests.",
      "mode": "subagent", "model": "free-llm/code", "steps": 16,
      "permission": { "task": "deny" }
    },
    "reviewer": {         // independent review: check its head family differs from the author's
      "description": "Reviews a diff against its goal; findings as file:line, verdict with evidence.",
      "mode": "subagent", "model": "free-llm/review", "steps": 12,
      "permission": { "edit": "deny", "task": "deny" }
    },
    "planner": {
      "description": "Plans and decomposes; returns ordered steps with files and risks, no edits.",
      "mode": "subagent", "model": "free-llm/plan", "steps": 8,
      "permission": { "edit": "deny", "bash": "deny", "task": "deny" }
    }
  }
}
```

On OpenCode 2.x also deny under the 2.x names (`shell`, `subagent`, `patch`): `bash`/`task` rules alone did not take effect there.
Run scouts in parallel (several `task` calls in one turn); run one `coder` at a time.

### Agents run by an orchestrator
Do not load this skill in a stage of fl-orchestrate or in a room run by an orchestrator: the orchestrator picks the lane for every stage
and room, and a room's key is refused on lanes rooms may not call. Leave the model as it was given.

### Claude Code
Only useful when Claude Code is pointed at the gateway (`ANTHROPIC_BASE_URL=http://<gateway>:4000`, the key in
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL=lane`, `ANTHROPIC_SMALL_FAST_MODEL=fast`). Then a subagent file's `model:` can carry a lane
name (it is sent to the gateway as written), or map the aliases with `ANTHROPIC_DEFAULT_HAIKU_MODEL=fast`,
`ANTHROPIC_DEFAULT_SONNET_MODEL=code`, `ANTHROPIC_DEFAULT_OPUS_MODEL=strong` and `CLAUDE_CODE_SUBAGENT_MODEL` for all subagents. Verify with one call that the
name is accepted. A Claude Code on Anthropic's own models cannot use lanes: skip this skill there.
