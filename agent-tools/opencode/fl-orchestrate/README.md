# fl-orchestrate

OpenCode Desktop 2.x plugin: configurable lane and model routing, a single Task Assessment per brief, and bounded
orchestration of child sessions, with a settings GUI. It talks to a free-llm gateway; see `docs/orchestration/` in the
free-llm repository for the design record (intent at the time; the code and `docs/contract.md` are authoritative).

`dist/` is **not committed**: build it first (`npm run build`, or `npm run pack`, see Install). The build writes
`dist/index.js` (the server entry, one ES module with its own code inlined) and `dist/gui-experimental.cjs` (the GUI,
one CommonJS file). Once built, nothing is compiled or installed on the machine that uses it: OpenCode provides
`@opencode/plugin` itself, which is why it is a peer dependency and stays external in the bundle.

The gateway side of the Task Assessment connection (the `task-assessment-http` service and its token) is in
[SETUP-CORE.md](../../../SETUP-CORE.md#connecting-opencode-task-assessment).

## Install

Today the package is not on npm. Build and pack it from a checkout (Node 22):

```sh
cd agent-tools/opencode/fl-orchestrate
npm ci
npm run pack          # builds dist/ and writes fl-orchestrate-<version>.tgz
```

Then use either form:

- the tarball: `tar -xzf fl-orchestrate-<version>.tgz`, which unpacks to `package/`; give OpenCode that folder as a local
  plugin path (`"plugin": ["/path/to/package"]` in `opencode.jsonc`);
- the built folder: `npm run build`, then `node sync-local.js [target]` copies `dist/`, `package.json` and this README to
  `~/.config/opencode/fl-orchestrate` (or `FL_ORCHESTRATE_COPY`) and OpenCode loads that copy.
  `node setup.js install` does the build and links and registers the checkout itself.

Restart OpenCode after installing.

**Future, not available yet:** once free-llm is released publicly and the package is published to npm,
`opencode plugin add @<scope>/fl-orchestrate` (or `"plugin": ["@<scope>/fl-orchestrate@^0.2"]`) would install it and
OpenCode would update it on its own. No scoped package exists today; use the build above.

## Use

Send a task to the `fl-coordinator` agent (the default agent while the plugin is enabled and its config is valid) as a
plain message, or with `/fl-run`. Flags go at the start of the message:

- `--read` (default) and `--write`: the run reads, or may edit project files. A plain message turns write mode on by
  itself only when the assessment says the task changes files.
- `--dry`: show the plan (stages, candidate lanes, consent points, limits) and run nothing.
- `--direct`: no assessment, no questions and no plan. The task runs as exactly one stage, a researcher (read) or an
  implementer (`--write`, still followed by the tester and reviewer gates), with no research scouts. Use it to answer a
  question or do one small task; the report says `strategy: direct (forced, no assessment)`.

The run report ends the coordinator's answer with a `## Result` section: what each passed stage found.
Switch to the `build` or `plan` agent before sending a task you want handled directly. A plain message to
`fl-coordinator` uses managed orchestration when it contains a task; the coordinator decides from context.

Briefs are sent to main and side stages in full, within 8000 characters and a 16 KiB assessment request.
Oversized briefs are refused before dispatch. A bare confirmation or follow-up ("do it", "continue", "yes",
in any language) does not start a new task or replay writes: the coordinator either answers from the
conversation, passes the already-stated task it confirms (the report then shows both the user's message and
the task that ran), or points at the exact `/fl-resume` command for an earlier run. A message that already
carries the task is never rewritten by the coordinator. Repeating the message in the tool argument is
ignored, including when the copy repeats leading mode flags. For a new standalone task shorter than
48 characters, use `/fl-run`. A short message typed while a run waits for answers is the answer.

For a longer specification, put one `@spec <path>` on the last line of a plain task or `/fl-run` brief:

```text
/fl-run --write Implement the workspace sync changes described in the specification.
@spec docs/workspace-sync.md
```

The file must be non-empty UTF-8 Markdown, at most 16 KiB, at a workspace-relative path outside hidden
directories. The brief should still describe the task: the assessment receives the brief, while child stages
receive the full specification. The run stores the path and SHA-256. If the file changes or goes missing,
the saved run cannot resume; use a new `/fl-run` for revised requirements.

Only the completed final assistant step of the current child turn can supply a `StageResult`. An unconfirmed
turn is reported separately from invalid JSON in a completed turn. A critical finding can be the result of
a successful read-only diagnosis, but still blocks mandatory review. The stage deadline covers the entire
attempt, including provider retries and native tools; timeout diagnostics show observed activity without
extending the deadline.

The agent picker shows `fl-coordinator`, `build` and `plan`. The stage agents (`fl-planner`, `fl-implementer`,
`fl-reviewer`) are hidden subagents: the run starts them as child sessions and gives each stage its own model. The
coordinator itself may only call `fl_orchestrate` and `question`.

Ways to run a task:

| Message | What happens |
|---|---|
| plain task | assessment, then a plan of one or more stages (research, plan, implement, test, review) on lanes chosen per stage |
| `--direct <task>` | one stage, no assessment, no plan |
| `--dry <task>` | the plan only, nothing runs |
| `/fl-resume` | no id: continues the only resumable run of this chat; with several of this chat it lists them (id, state, task, updated) with the exact command for each; runs of other chats are only counted (use `/fl-resume <run-id>` in that chat); with none it shows the latest run of this chat (its stored report) or says there is nothing to resume |
| `/fl-resume <run-id>` | continue or recover a run in this chat (after a restart, a block, or answered questions); a finished run shows its stored report (a run that was resumed automatically ends without the chat watching); a unique prefix of the id (at least 6 characters) works too. Every report of a run that can be continued ends with the exact line `/fl-resume <full runId>` |
| `/fl-resume <run-id> approve <nonce>` / `deny <nonce>` | answer a paid-stage request; the nonce is in the run report. The full id and the nonce are always required (no bare `approve <nonce>`, no id prefix): consent names the run |
| `/fl-problems [N]` | show the problems journal of this workspace: the top N (default 10) problems with counts and proposals |

When the assessment has questions, the run waits for the answers (state `awaiting_answer`); answer in the chat and the
coordinator continues the run.

## Settings

Two sources, merged: the plugin options in `opencode.jsonc` (`"plugin": [["<path>", { ...options }]]`) and the
user-private profile `~/.config/opencode/fl-orchestrate-settings.json`, which the settings GUI writes. The assessment
block and the capability snapshot source are options only; the profile cannot set them.

| Setting | Values | Default | Meaning |
|---|---|---|---|
| Paid models (`generation.escalation.mode`) | `never`, `ask`, `auto` | `ask` | never start a paid stage / only after your approval / without asking (daily and per-run limits still apply) |
| Start per role (GUI) | free first, paid | free first | where a role's stage starts; a paid start still goes through Paid models |
| When free is unavailable (`onFreeUnavailable`) | `wait`, `subscription` | `wait` | another free route of the role is tried first in both modes; when every free route is unavailable (429, quota, outage): wait out Retry-After or block, or move to the subscription route |
| Rate-limit retry wait (`limits.childRetryMaxWaitMs`) | integer 1000..600000 ms | `45000` | OpenCode retries a throttled (429 / quota / overloaded) request inside the stage session; when the next retry is further away than this (or the retry waits add up to twice this) the stage session is stopped and the stage is treated as unavailable (another free route, or Retry-After) instead of waiting for the stage timeout |
| Rate-limit retry attempts (`limits.childRetryMaxAttempts`) | integer 1..10 | `3` | the stage session is stopped at this OpenCode retry attempt of a rate limit; other retry reasons (network drops, a bare 503) are left to OpenCode until `limits.stageTimeoutMs`; a paid-band or writing stage is stopped only when the next retry is further away than `childRetryMaxWaitMs`, never on the attempt count |
| Resume when the workspace is free (`limits.autoResumeOnFreeLock`) | `true`, `false` | `true` | a run that ended `blocked` only because another run held the workspace write lock is resumed by the plugin when that lock is free (the oldest such run first; one at a time), in the same process, by a sweeper, and at plugin start; it goes through the same checks as `/fl-resume` (child sessions, saved settings, workspace state). Not resumed by itself, with the reason in the run report (`/fl-resume <run-id>` still works): a run whose chat already started a newer run (the task was retried), a write run whose tree changed since it was planned other than by a run of this plugin, a wait older than `limits.lockWaitMaxMs`, a chat this OpenCode does not know. A refusal that cannot change (settings or tree changed) ends the attempts at once; a transient failure is tried again at most 3 times with a growing wait; the outcome is saved on the run (`autoResume`: tries, last error, time). The `lock/AUTO_RESUMED` entry, the toast and the diagnostic line appear only after the resume worked. `false`: only your `/fl-resume` resumes it. Runs waiting for answers or consent and cancelled runs are never auto-resumed. A write lock left by a crashed process (its owner is gone and its child sessions are confirmed stopped) or by a finished run is taken over by the next run and recorded as `lock/STALE_LOCK_CLEARED`; a lock whose child session is not confirmed stopped, or whose owner file has an unknown lock version, is never taken over |
| Lock wait limit (`limits.lockWaitMaxMs`) | integer 60000..604800000 ms | `7200000` (2 h) | the time a run spends waiting for the workspace write lock is paused time (like waiting for your answer): it does not count against `limits.runTimeoutMs`. A run that waited longer than this is not resumed automatically (its report says so); `/fl-resume <run-id>` still continues it. A run that already passed stages and finds the tree changed after its queued lock wait stops before writing more and asks for your `/fl-resume` |
| When the subscription is unavailable (`onPaidUnavailable`) | `wait`, `next_band` | `wait` | wait or block, or move to the balance (pay-as-you-go) route |
| Questions (`questions.mode`) | `ask`, `recommended` | `ask` | ask you, or take the recommended answer as an assumption (classification questions are always asked) |
| Review independence (`escalation.independence`) | `context`, `heads`, `strict` | `heads` | how different the reviewer's model must be from the author's; `strict` applies from risk `strictRiskAtLeast` (4) |
| Problems journal (`problems.enabled`, `problems.central`, options only) | `true`, `false` each | `true`, `true` | record problems locally / also send them to the gateway's collector (needs the assessment URL) |
| Assessment (`assessment.mode`, options only) | `model`, `auto`, `heuristic` | `model` | the server's classifier plans the stages / heuristic plus the classifier when the heuristic is unsure / heuristic only, no classifier call |

Free unavailability never moves a stage straight to pay-as-you-go, and a free route never escalates to a paid one by
itself: a stage moves to the next band only after quality failures (2 per route, up to `limits.maxFreeRoutesPerStage`
routes, default 3), or starts there when its role starts paid, and always through Paid models.

A turn that ends without a usable StageResult is not yet a quality failure: the plugin re-asks **once in the same child
session** ("send the JSON now"), because that child already holds its own reads and diff. The re-ask spends no route and
no new session, never happens after a host-side structured-output rejection, and shares the attempt's one quality
verdict - when it fails too, that is the attempt's single quality failure.

## Problems journal

The orchestrator and its stage agents record, by themselves, the problems they meet: something did not start or
recover, a limit or 429, a refused command, missing access or permission, a gateway error, a stage that timed out or
returned an unusable result. Each entry carries a proposal where the code knows a likely cause (for example "lane X is
not in provider.models of the OpenCode config - add it or re-run setup"); a problem with no known fix is recorded too.

- Local: `problems.jsonl` in the workspace's state folder (next to the run records, private permissions). Repeats fold
  by fingerprint (kind + code + the message with numbers, ids and paths stripped): count, first and last seen, up to 3
  example run ids; at most 500 fingerprints are kept. Every text is checked for credential shapes and home paths
  become `~`.
- In a run: the report has a `## Problems noticed` section (new, or seen before with the total count); the coordinator
  relays it briefly. `/fl-problems` lists the most frequent ones; the settings screen has a read-only Problems list.
- Stage agents: a StageResult may carry `environment_issues: [{what, tried, impact, suggestion?}]` (at most 5, 300
  characters each) for tool, command, access or limit problems they hit even when they cannot fix them. Each item is
  recorded as a problem reported by a stage. It never changes the stage status, and a wrong shape is ignored with a
  warning, never a failed stage.
- Central: after recording, a folded entry is sent best effort (async, 3 s timeout, never blocking or failing a run) to
  `POST /v1/orchestrate-problems` of the assessment door: same origin and token as the assessment client, and only
  when the assessment URL is configured. At most one send per fingerprint per hour; the payload has the plugin version,
  OS platform and a hashed machine id, never a user name, host name or path. The door folds them (see
  `docs/contract.md`, section 1e); `GET /v1/orchestrate-problems?limit=N` with the same token lists them.

## Develop

`npm test` runs the automated plugin tests. `tests/test-offline-smoke.js` is a manual check of an installed configuration.
The automated tests import the source modules directly, and `tests/test-package.js` builds the
package in a temporary copy and checks it. What the aggregate runs is the whole contract - CI runs `npm test` and names
no file - so `tests/suite-chain-check.js` runs as `pretest`, before the chain, and fails when a `tests/test-*.js` file is
not invoked by `scripts.test`. It sits outside the aggregate on purpose (a segment cannot certify its own presence) and
outside the `test-*.js` glob, beside the suite's other helpers. The chain is split on `&&` and parsed, never filtered:
every segment, empty ones included, must be exactly `node tests/<file>`, and each non-manual file is invoked exactly
once. Nothing else belongs in the aggregate - `# && ` comments the whole line out in the shell, `echo node tests/<file>`
only prints the command, a piped segment reports `tee`'s exit code - and `test-offline-smoke.js` is the one exemption,
named with its reason. `npm run build` writes `dist/` (not committed).
