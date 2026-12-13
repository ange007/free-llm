# AGENTS.md — working in the free-llm core

For a coding agent (or a person in a hurry) changing this repository. What the gateway is and how to run it is
in [README.md](README.md) and [SETUP-CORE.md](SETUP-CORE.md); this file is the rules for changing it.

## What is where

| path | what | where it lands (see `install/manifest.tsv`) |
|---|---|---|
| `litellm/` (no suffix) | the tools: `model-*`, `provider-*`, `quota-*`, `litellm-*`, `llm-*`, `workstation-key` | `/usr/local/bin` |
| `litellm/*.py` | proxy callbacks (`strip_thinking`, `lane_wait`, `quota_gate`, the gates, …) and the modules the tools import | `/etc/litellm` (the proxy's `PYTHONPATH`) |
| `litellm/modelplan/`, `model-plan`, `model-plan-launcher`, `modelplan-install` | the planner: a package, its entry, a fixed launcher, and the installer that swaps one release atomically | `/usr/local/lib/free-llm/modelplan`, `/usr/local/bin/model-plan` |
| `litellm/*.service`, `litellm/*.timer`, `systemd/` | units | `/etc/systemd/system` |
| `litellm/providers-registry.json`, `litellm/rating-set/` | data: what is true of each provider; the measured-rating test set | `/etc/litellm` |
| `lib/` | stdlib helpers every tool may import: `filestore`, `envfile`, `env`, `notify`, `pkginstall`, … | `/usr/local/lib/free-llm` |
| `policy/providers.example.yaml`, `install/hooks.env.example` | the seeds for the host's own files | `/etc/litellm`, written once |
| `install/manifest.tsv`, `install.sh` | the only list of installable files, and the script that reads it | |
| `install/retired.tsv` | the only list of paths a release stopped installing (path, reason); each install backs up a listed path that exists under `/var/backups/free-llm-retired/<date>/` and removes it | |
| `tests/` | plain scripts and the shell checks (`smoke-install.sh`, `private-refs.sh`, `install-retired.sh`); `tests/fixtures-gen/` holds the seeded generators of synthetic test data (no data captured from a live system goes in the repository) | not installed |
| `agent-tools/` | client-side plugins and skills: `opencode/fl-orchestrate` (the OpenCode orchestrator, its own `npm test`), `skills/free-llm-lanes` | not installed on the gateway ([agent-tools/README.md](agent-tools/README.md)) |
| `prompts/` | every instruction text sent to a model, one Markdown file per role ([docs/prompts.md](docs/prompts.md)); `tools/build-prompts.py` generates what the code reads, `tests/prompts-generated.py` fails while it is stale | not installed (the generated `task_analysis.py` block is) |
| `tools/`, `release.toml` | the maintainers' release tooling and the release manifest: version, contract level, pins ([docs/releasing.md](docs/releasing.md)) | not installed |
| `local-probes/` | print-only probes for a live gateway host; not tests, not run by CI | not installed |
| `measurements/` | a small synthetic example of the catalogue's shape, to read, never installed | not installed |
| `CHANGELOG.md` | what changed, dated by when it was measured; add a line under `## Unreleased` for a change a stranger would notice; the release workflow publishes the section of the tagged version as the release notes | not installed |
| `quickstart/`, `docs/`, `SETUP-*.md` | the container quickstart and the documentation | not installed |

## Branches

GitHub `main` and the release tags are the public truth. Outside contributors fork the repository, open a pull
request against `main`, and it is merged on GitHub after CI and review. The maintainer develops privately and
publishes release-ready work to `main` in batches (one squashed commit per publish), so `main` moves in steps,
not per commit. Work on a branch of your own, never directly on `main`; for a task that changes files, prefer a
separate Git worktree so that your main checkout stays clean. If the base you were told to use is missing, stop and
report it instead of substituting another branch. Read-only inspection needs no worktree. The full flow:
[CONTRIBUTING.md](CONTRIBUTING.md).

## The rules

1. **No provider or model names in code.** Which provider a route string, a host or a basket means comes from
   `provider_map.py`, which derives every table from `providers-registry.json`. A new provider is a registry
   object, and nothing else changes; `if provider == "x"` is a bug. A behaviour that differs per provider is a field
   of its registry entry (`adapter`, `access`, `allowance`, …), not a branch.
2. **Data-driven, generic defaults.** A fresh install with no agent and no policy must configure itself from data.
   When a deployment needs something the code hard-codes (a path, a URL, a threshold, a key name), make it a key —
   a policy key in `providers.yaml`, or a setting in `hooks.env` read with `lib/env.py` — with a default that is
   right for a stranger. Never patch a core file to suit one deployment.
3. **One door for each write.** `config.yaml` and `providers.yaml` are written only through `gateway_store`
   (lock, atomic install, backup, validation, reload); the gateway's JSON stores are read and written only through
   its `read_json`/`write_json`/`update_json`; bytes reach a disk only through `lib/filestore.atomic_write`. Who
   leads a lane, and in what order, is decided by `model-plan` alone: a tool that has a decision about a lane
   records it as planner input (`write_policy`) and calls `request_plan`; it does not edit the lanes.
4. **The core never notifies.** Say something with `notify.notify(text, source, ...)` from `lib/notify.py`; it runs
   the hook `FREE_LLM_NOTIFY` names, and with none records the notice locally. No call to a messenger, no
   `OnFailure=` in a unit. Read a host setting with `env.setting(name, default)`, not `os.environ` alone.
   ([docs/contract.md](docs/contract.md) §5.)
5. **Helpers: stdlib only in `lib/`.** Tools may use PyYAML. A tool finds a helper beside itself, then in
   `$FREE_LLM_LIB` (default `/usr/local/lib/free-llm`), and never by importing anything from outside this repository.
6. **A file that installs has a manifest row.** A new tool, module, unit or data file gets a row in
   `install/manifest.tsv` (destination, mode, role, and for a unit the `enable` column); `install.sh` holds no list
   and `tests/smoke-install.sh` fails for a shipped file without a row. A file a release moves or stops installing gets a row in
   `install/retired.tsv` in the same commit (`tests/install-retired.sh`), or its old copy stays on every host that had it. A timer needs its service; a unit may run
   only a tool the manifest installs. A unit that spends money or someone's allowance without being asked is `no`.
7. **Every fix carries the test that would have caught it.** Tests are plain scripts in `tests/`: run with
   `python3`, exit non-zero on failure, offline, loading the tool from this checkout, building their own fixtures,
   never touching `/etc/litellm` or a live gateway. Name the measured failure in the test, not a ticket.
8. **Nothing private or host-specific in the tree.** No key (CI scans for the shapes), no address that is not a
   placeholder, no host name or path that exists on one machine, no task id, no name of someone's private project,
   notifier or deployment, no reference to a document a stranger cannot open, no task records or measurements of
   a particular host. A comment says why in words and, when it was measured, with the number and the date.
   `tests/private-refs.sh` enforces this as a ratchet: the references that arrived with older files are in
   `tests/private-refs.baseline` and may fall, never rise. `.gitignore` keeps runtime state and keys out; do not
   force-add what it ignores. A maintainer may keep extra scan patterns in an optional, git-ignored
   `.private-patterns` that `private-refs.sh` reads; CI runs the generic patterns only.
9. **Say what a change did to the contract.** `usage.json`, `guard.json`, `health.json` and the `model-watch` report
   are versioned ([docs/contract.md](docs/contract.md)); adding a field is free, changing or removing one bumps
   `version`. Behaviour a stranger would notice goes into `README.md` or `docs/` in the same commit.
10. **Idempotent, and honest on failure.** `install.sh` and every watchdog may be run twice; a tool exits `1` only when
    it could not read what it needed, never because a *model* failed (that is data).
11. **One owner for a provider's day, one rule for an empty setting.** When an allowance renews, which date a pause lasts until and what "today" means for a provider come from
    `litellm/day_window.py` (the registry's `adapter.day_zone`, DST-safe, UTC by default; `rolling:<hours>` for a rolling window) - never a `replace(hour=0)`, a `timedelta(days=1)` on a
    reset, an epoch divided by 86400, a host-local date or a fixed `+03`; `tests/day-boundary-scan.py` fails on a new one. A setting whose value is empty is unset (`first_set` in `lib/env.py`):
    read a setting with `env.setting` or `env.environ`, not `os.environ.get(name, default)` (`tests/settings-empty-value.py` counts those down).
12. **No stray directories; leave no test data behind.** Do not create new directories beside the repository, in the
    home directory or in a shared temp folder for tests, experiments or notes unless the task needs one. Use the
    places that exist: fixtures under `tests/`, documents under `docs/`, throwaway data in a fresh `mktemp -d`, branch
    work in a git worktree. Name anything you do create for its purpose (`tmp-<task>-<date>`), never `test`, `smoke`
    or `base`. When the work ends, also on failure, remove what you made: scratch directories, temporary worktrees
    (`git worktree remove`), test projects, run records, stashes, and restore any configuration you changed for a
    test. Before deleting, check that nothing unique is inside (uncommitted changes, unpushed commits); if there is,
    report it instead. A test builds its fixtures in a temporary directory and deletes them, pass or fail.

## Checks

This is the one list of checks; [CONTRIBUTING.md](CONTRIBUTING.md) points here.

During development, run checks for changed behavior, direct callers and quick repository guards.
After integration, add scenarios that test the changed components together. Reserve broad suites
for the release candidate or an explicit project requirement. If a run disconnects without a
verdict, report it as unknown and check that it ended before retrying.

For each new test, name the concrete failure it catches. For a fix, verify the regression fails
for that reason before the fix and passes afterward. Prefer the normal entry point and observable
outcomes; when refusing a write, check that state and external actions are unchanged. Mock only
the boundaries needed for the test. Add coverage at another layer only if it catches a distinct
failure, and use explicit synchronization in race tests.
Extend the nearest existing test when it covers the same contract. Mechanical edits and behavior
already covered need no new test. Keep environment-only probes temporary; when one uncovers a product
defect, add an isolated regression to the normal test entry point.

Start independent review in a fresh session with a reviewer of comparable capability, preferably
from another model family. Pass the task, acceptance criteria, exact diff and test evidence without
the author's conversation history. Escalate only on request or for significant risk, conflicting
findings or unresolved decisions; send the narrower questions and links to primary evidence.

```bash
python3 tests/<name>.py            # one test: the file for what you changed, then its direct callers
python3 tests/tmp-leftovers.py     # the whole core suite, each test alone, also checking that none leaves files in /tmp; for a global change or a release candidate
bash tests/smoke-install.sh        # install.sh --destdir into a temporary root: every manifest row lands with its mode and bytes
bash tests/private-refs.sh         # no new reference to a private tree; `--update` after a count falls
bash tests/install-retired.sh      # when install/retired.tsv changed
bash tests/install-rebuild.sh      # when install.sh changed: --rebuild, LITELLM_VERSION/--off-pin, run as a stand-in root with stubs
(cd agent-tools/opencode/fl-orchestrate && npm ci && npm test)   # when the plugin changed
```

CI (`.github/workflows/checks.yml`) runs these plus the key-shape and private-address greps, `bash -n` and `ast.parse`
over every script, and JSON/YAML validity. Run them before you push; on a machine where a runaway test could hurt,
run them in a throwaway container, not on a host that serves traffic.

## Language, changelog and releases

* Documentation, code, comments, commit messages and error messages are English. A Ukrainian copy of a document,
  where one exists, sits beside it as `<name>.uk.md`.
* A change a stranger would notice gets a line in `CHANGELOG.md` under `## Unreleased`, in the same pull request. A
  release turns that section into `## X.Y.Z (date)`; the release workflow publishes that section as the release notes.
* A release is a tag `vX.Y.Z` on `main` whose number equals `version` in `release.toml`. A workflow builds the source
  archive, `SHA256SUMS` and a build-provenance attestation. Tags are not signed: trust is write access to the
  repository plus the attestation ([docs/releasing.md](docs/releasing.md#releases-on-github)). Do not create or move
  tags unless you are asked to cut a release.
* Never rewrite published history on `main`.

## Known gaps

What a stranger will hit today, as of 2026-12-08. They are the next things to fix, at the source:

* `provider-apply` is the gateway end of a front end that writes request files (keys encrypted to a keypair it makes) into a
  spool directory (`PROVIDER_APPLY_SPOOL`). Without a front end, a provider is added by hand: its key in `.env`, an object in
  `/etc/litellm/providers-registry.local.json` (laid over the registry by id, never written by install), and
  `providers.yaml`.
* `systemd/litellm.service` runs `/root/.local/bin/litellm` by default (where `uv tool install` as root puts it); a host
  that installed it elsewhere sets `LITELLM_BIN` in `/etc/default/litellm`. `systemd/litellm.service.d/10-memory-max.conf`
  bounds the proxy at 3G, so `litellm-memory-watch` has a `MemoryMax` to measure; a drop-in of your own that sorts
  after it changes the number.
* Of the single doors in rules 3 and 4, `tests/layering-rule5.py`, `tests/core-writes-through-filestore.py` and
  `tests/notify-one-door.py` are tests; the rest hold by review.
