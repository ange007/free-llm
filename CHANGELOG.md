# Changelog

Changes to the gateway, the policy and the tools. Each release has its own section; a line says what a user or an
operator would notice.

## Unreleased

## 0.4.2 (2026-12-13)

### Added

* `fl-orchestrate`: one re-ask in the same child session when a stage's turn ends without a usable StageResult (prose
  instead of the final JSON, a truncated object, or steps spent on reading). Before, each such turn spent a route's
  quality budget on a brand-new session - on 2026-12-12 a read-only stage lost two free lanes that way and fell back to
  an included model. Bounded: once per child session, never after a host-side structured-output rejection, inside the
  stage deadline, and it shares the attempt's one quality verdict. The diagnostics record it either way, and an invalid
  StageResult or a provider-rejected request now carries a proposal in the run report and `/fl-problems`.
* The managed agents' step budgets were raised (coordinator 6→8, planner 8→16, implementer 16→24, test-designer 12→20,
  qa-explorer 24→32, reviewer 12→20): a stage that reaches its step limit cannot deliver a StageResult at all, so the
  budget must cover reading, acting and the result. The stage deadline, not the step count, bounds the cost.
* `fl-orchestrate`: a planning StageResult whose `steps`, `scope` or `acceptance` are objects that carry their text under
  `text`/`step`/`description`/`title`/`action`/`summary`/`what`/`name` is read as that text (run fl-43025bf3 was cancelled on
  `steps` written as objects); other non-string entries are still invalid and are re-asked once. An existing
  `fl-coordinator` entry that has no model is now put on the free coordinator lane too (before, only a coordinator the
  plugin created got it); a model set by the user is never replaced.

* `prompts/`: the role and rule texts the plugin and the task-analysis door give a model now live in one Markdown file per
  role, the text the documentation links to ([docs/prompts.md](docs/prompts.md)); `tools/build-prompts.py` generates what the code reads. This
  includes the templated ones (StageResult shape, questions and answers, revision, recut, verification lines, the
  auto-added stages), with `{{name}}` placeholders. The texts themselves are unchanged.
* `agent-tools/zoo/build-import.py`: a Zoo Code / Roo Code settings import with free-llm lane profiles, an optional local model,
  mode prompts from `prompts/zoo/` (with a personal overlay directory) and a read-only review mode.

## 0.4.1 (2026-12-09)

### Added

* `install.sh --rebuild`: restore a gateway from a backup. It installs LiteLLM from the pin and its lock, lays the files and creates
  and migrates the database with the password of the restored `.env`'s `DATABASE_URL`, then stops before the master key, the catalogue,
  the plan and every start, so none of them overwrites the state about to be restored. `LITELLM_VERSION=X` names the release the backup
  was written by: the pin installs from its lock; any other version is refused unless `--off-pin` is given, which installs it from its
  spec alone with a warning (no lock exists for it). Works with `--destdir` and `--dry-run`; a failed migration stops it without
  touching `.env`. Also: a database created on a host whose `.env` already holds a `DATABASE_URL` reuses its password instead of
  appending a second URL; the installer's own directories are put on its PATH; `FREE_LLM_ETC` and `FREE_LLM_SYSTEMD` move the
  directories a real install writes (for tests). See `docs/upgrading.md`, "Restoring a gateway".
* `litellm-upgrade`: the core now carries its own LiteLLM upgrade, run on the gateway host. `status` (installed, running, the pin,
  whether the environment equals the pin's lock, advisories with their severity), `freeze-lock FILE` (the full lock of the live
  environment: how a new pin is made), `upgrade` (stage, backup, install from the lock, `prisma migrate deploy`, restart, verify,
  and roll back on any failure; `--dry-run`, `--post-install`), and the ledger steps `schema-switch`, `baseline` and `migrate-only`.
  The pin is read from `release.toml`, which is now installed beside its lock in `/usr/local/lib/free-llm`. See `docs/upgrading.md`.

### Fixed

* `install.sh`: a fresh install failed at the local fixes step ("the local LiteLLM fixes could not be applied"; under `--off-pin`
  a warning that blamed the version), because the fixes' probe imports the Prisma client and it was generated only later, in the
  database step. The client is now generated right after LiteLLM is installed, before the fixes, also with `--no-db` (generation needs
  no database); under `--rebuild` a failed generation stops the install. The summary line `litellm:` no longer prints blank.

## 0.4.0 (2026-12-09)

First public release.

free-llm is a gateway that keeps coding agents running on free models, and the tools that decide which free model is
worth running them on. One port answers the OpenAI and the Anthropic protocol; a client asks for a lane (`code`,
`review`, `reasoning`, ...), never for a model, and the lane's chain is built from measurements.

### Gateway hooks and lanes

- One port, two protocols: `POST /v1/chat/completions` and `GET /v1/models` (OpenAI), `POST /v1/messages` (Anthropic). Model names are lanes; the `lane` alias is kept by `model-guard` on a lane that is working (`docs/contract.md`, `docs/tiers.md`).
- The lanes and what each is judged on are one table, `litellm/lane_roles.py`: `reasoning`, `code`, `review`, `plan`, `fast`, `interactive`, `bulk`, `plan-paid`, `strong`, plus the opt-in `vision`, `lead` and `last-chance`, the single-call roles `review-static`, `arbiter` and `condense`, and derived `<lane>-free` and `<lane>-paid` variants for external agents. A policy `roles:` block overrides a field.
- Call-time gateway callbacks in `litellm/`: `quota_gate` (a provider whose daily allowance is spent is not asked until its reset), `lane_wait` (a lane out of capacity waits for the earliest return instead of failing at once), `chain_deadline` and `stream_deadline` (a wall clock for a walk through fallbacks, and for a streamed call without an answer), `stream_stall`, `param_refusal` (a parameter a deployment refuses is learned from its answer and dropped for it), `cooldown_bound`, `live_timeout`, `room_sticky` and `room_start` (a room keeps the model that holds its prompt cache; a new room starts on any fit link), `strip_thinking`, and `session_header`.
- Access gates by key: `room_gate` (no room calls a lane whose role says `rooms: false`), `lead_gate`, `last_chance_gate`, and `paid_variant_gate` (only the paid client key may call a `<lane>-paid` variant, fail-closed and journalled). `workstation-key` issues a virtual key with its own model list, rate limit and budget; `--paid` requires a budget.
- The gateway never notifies: `lib/notify.py` runs the command `FREE_LLM_NOTIFY` names and, with none, records the notice locally (`docs/contract.md`, section 5).
- The task-analysis door: ask for the model `task-analysis` and receive a Task Assessment document (what the task is, how to execute it, where a premium model earns its place) instead of a completion. `task-assessment-http` serves the same engine over HTTP for a client that cannot use the proxy's model (optional, not enabled by the installer). `docs/task-analysis.md`.
- Versioned files a consumer may rely on, with a contract level (`contract = 1` in `release.toml`, `docs/contract.md` section 0): `usage.json`, `guard.json`, `health.json` and the `model-watch` report.

### Planner (model-plan) and watchdogs

- `model-plan` turns the catalogue, the evidence and the policy into every lane's chain; nothing else decides lane membership. Owner favours and measured ratings feed it, and `plan_gate` gives every live member one margin and one dwell before it may be replaced (`docs/tiers.md`).
- The watchdogs run as systemd timers and `model-policy` stages in a fixed order, each reading its evidence and each limited to what it may change: `quota-watch`, `quota-replan`, `model-daily-cap`, `model-refusals`, `litellm-unpin`, `last-chance-scrub`, `model-guard`, `model-repair`, `model-health`, `model-widen`, `model-prune`, `model-autoroute`, `model-watch`, `litellm-reload`, `litellm-memory-watch`, `litellm-engine-watch`, `measured-rating` (off by default) and `ollama-watchdog`. Each that changes something takes `--dry-run` (`docs/watchdogs.md`).
- Quota is read, not guessed: `quota-watch` reads each provider's allowance into one state file, pauses a spent free band and paces a long window; `budget_gate` checks that a scheduled sweep of probe calls still fits inside what is left of a provider's day.
- Measured rules: a head that fails its calls is held out at call time; a model's day is paced at the gateway (`day_pace`); a model that answers with tokens that are not text, or abandons tasks, does not earn a place. The incidents behind each rule are in `docs/watchdogs.md` and `docs/tiers.md`.
- The policy file `providers.yaml` and what each key buys: `docs/policy.md`. `model-policy --status` says when each stage last ran.

### Providers registry

- `litellm/providers-registry.json` holds per-provider facts (54 providers in this release, 11 with `access: free_tier`); the operator's `/etc/litellm/providers.yaml` holds decisions. A paid provider is registered as paid and arrives switched off.
- `provider-discover`, `provider-audit`, `provider-upstream`, `provider-apply` and `provider-state` read and apply provider changes; `model-catalog` and `quality-index-build` build the catalogue and the quality index.

### Installer and setup

- `bash install.sh` installs LiteLLM from the pinned lock (`release.toml` `[third_party.litellm]`, `litellm/litellm.lock`), the policy and catalogue, the `model-*` tools and their timers, on Debian or Ubuntu with one provider key. The Postgres spend log is off by default and is a deliberate second step (`--with-db`; see `SETUP-CORE.md`). Options: `--unattended`, `--no-db`, `--with-db`, `--prefix`, `--destdir` (lay the files under a directory and stop), `--retire-only`, `--dry-run`. Every step is idempotent.
- What goes where is `install/manifest.tsv`; what no longer goes anywhere is `install/retired.tsv` (a listed path is backed up, then removed).
- `model-setup` completes the console setup: plain prompts, non-interactive flags, unknown policy keys kept.
- `install.ps1` points a Windows workstation's agents at an existing gateway (the client half only; the gateway is not run on Windows); `SETUP-PC.md` covers Claude Code, opencode, Codex, Cline and Continue through a workstation key. `quickstart/` is a one-container Docker setup without the watchdogs. The Ukrainian setup guides are kept as `.uk.md` copies.
- Releases are tags `vX.Y.Z` on `main`, each with a source archive, `SHA256SUMS` and a build-provenance attestation (`SECURITY.md`, `docs/releasing.md`).

### OpenCode plugin fl-orchestrate

- `agent-tools/opencode/fl-orchestrate`: an OpenCode Desktop 2.x plugin with configurable lane and model routing, a single Task Assessment per brief, bounded orchestration of child sessions, a settings GUI and a problems journal. The default agent is `fl-coordinator`; `/fl-run` and the flags `--read`, `--write`, `--dry` and `--direct` control a run. It is built from a checkout (`npm run pack`, Node 22); it is not published on npm.
- Stages run through role cards (`litellm/role_catalogue.json`); the plan critic runs for medium and heavy tasks; an implementer stage that weakens tests is sent back instead of passing the gate.
- `agent-tools/skills/free-llm-lanes`: a skill for choosing lanes in an agent's own subagents; its `reference.md` is generated from the lane table.

### Tooling and tests

- The tests in `tests/` are plain Python scripts and shell scripts, one behaviour group per file; the plugin has its own JS suite (`npm test` in the plugin directory, guarded by `tests/suite-chain-check.js`, which fails when a test file is not in the chain). Fixtures that stand in for a live gateway are generated, seeded and synthetic (`tests/fixtures-gen`).
- Ratchets run in CI (`.github/workflows/checks.yml`): key shapes, private references (`tests/private-refs.sh`), settings read with an empty value (`tests/settings-empty-value.py`), function size, layering, a fresh install laying down every file of the manifest, valid policy, registry and compose file, and every systemd unit naming a tool that exists.
- `tools/release` cuts and describes release tags from `release.toml`; the public release is built by `.github/workflows/release.yml`, which uses the section of this file for the version as the release notes.

### Compatibility

Names were changed to neutral ones before this release. The older names are still accepted for now and will be removed in a later release; move to the new ones.

| old name (still accepted) | new name |
|---|---|
| request header `x-rig-deadline` | `x-free-llm-deadline` |
| spend-log metadata keys `rig_*` (rows up to 30 days old are still read) | `fl_*` |
| environment `RIG_COOLDOWN_CEILING`, `RIG_COOLDOWN_SNAPSHOT`, `RIG_RELOAD_URGENT`, `RIG_HOOKSTATE_FILE`, `RIG_LITELLM_LOCK` | `FREE_LLM_COOLDOWN_CEILING`, `FREE_LLM_COOLDOWN_SNAPSHOT`, `FREE_LLM_RELOAD_URGENT`, `FREE_LLM_HOOKSTATE_FILE`, `FREE_LLM_LITELLM_LOCK` |
| module `rig_hookstate` (a shim for the new module) | `hookstate` |
| API header `X-Rig-Api-Token` (still sent by `spend_window` beside the new one) | `X-Free-Llm-Api-Token` (`SPEND_WINDOW_TOKEN_HEADER`) |
| setting `PROVIDER_INBOX` | `PROVIDER_APPLY_SPOOL` |
| setting `SK_MCP_URL` (finds a container for the `model-score` JS checks) | `MODEL_SCORE_JS_CMD` |
| environment `LITELLM_MIRROR` (`identity-shadow`) | `IDENTITY_SHADOW_REGISTRY_COPY` |
| source layout `devtools-stacks/litellm/` (`modelplan-install`) | `litellm/` |
| sign-in helper `rig-run` (`provider-apply`) | `PROVIDER_SIGNIN_HELPER` |
