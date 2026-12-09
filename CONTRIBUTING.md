# Contributing

This is a working gateway published as-is, not a product with a roadmap. Contributions are welcome; these
are the conventions it runs on.

## How this project is developed

Be clear about the model before you spend time on a change:

* **GitHub `main` and the release tags are the public truth.** Fork, open a pull request against `main`, CI runs,
  a maintainer reviews, and the pull request is merged on GitHub.
* **The maintainer develops privately** and publishes release-ready work to `main` in batches, as one squashed
  commit per publish, on top of the current `main`. Before each publish, `main` is merged back into the private
  line, so a merged pull request is never lost. The consequence for you: `main` moves in steps, not commit by
  commit, and a change you started against an old `main` may need a rebase.
* **Open an issue before large work.** Because `main` moves in batches, a big change can collide with work that
  is already under way privately. A short issue ("I want to do X this way") costs a few minutes and saves you from
  a pull request that cannot be merged. Small fixes (a typo, a one-file bug with a test) need no issue.
* **Response time is best effort.** There is no support contract and no promised turnaround; a pull request may
  wait for the next batch.

## What makes a good change here

**Measure, then write.** Every rule in these documents exists because something broke and the cost was
counted. A change that says "this is better" without a number is hard to accept, because the rule it
replaces has one. "489 calls and 21.5M tokens with nothing to show" is an argument; "cleaner" is not.

**Say what it cost.** If your change came out of a failure, the failure is the valuable half, including a
wrong diagnosis. Rolling back a version that was never the problem is worth a paragraph, because the next
person will reach for the same rollback.

**One boundary per change.** The thing you set out to fix is the deliverable. Something else looks wrong
nearby? That is a separate issue, not a drive-by edit; a fix bundled with unrelated changes gets reverted
whole, useful part included.

**A model failing is data, not an error.** A tool here exits non-zero when it could not read what it needed,
never because a provider said no. See [docs/contract.md](docs/contract.md) §4 before changing an exit code.

## The pull request flow

1. Fork the repository and cut a branch from the current `main`.
2. Make the change with its test (a fix carries the test that would have caught it; see [AGENTS.md](AGENTS.md)).
3. Run the checks below for what you changed.
4. Open the pull request. Say what changed, what you measured, and whether a versioned file's schema moved.
   Add a line under `## Unreleased` in [CHANGELOG.md](CHANGELOG.md) if a stranger would notice the change.
5. CI (`.github/workflows/checks.yml`) must be green. A maintainer reviews; expect questions and requests for a
   narrower diff.
6. After approval the pull request is merged on GitHub.

Reporting a security problem is different: do not open a pull request or a public issue, see
[SECURITY.md](SECURITY.md).

## Running the tests locally

The core's tests are plain Python scripts in `tests/`: each exits non-zero on failure, runs offline, loads the tool
from your checkout and builds its own fixtures. PyYAML is needed (`python3 -c 'import yaml'`).

```bash
python3 tests/<name>.py            # one test: the file for what you changed, then its direct callers
python3 tests/tmp-leftovers.py     # the whole core suite, one test at a time; also fails if a test leaves files in /tmp
bash tests/smoke-install.sh        # install.sh into a temporary root: every manifest row lands with its mode and bytes
bash tests/private-refs.sh         # no private names, hosts or task ids in the tree
bash tests/install-retired.sh      # when install/retired.tsv changed
bash tests/install-rebuild.sh      # when install.sh changed (--rebuild, LITELLM_VERSION, --off-pin)
bash -n <script>                   # for any shell script you touched
(cd agent-tools/opencode/fl-orchestrate && npm ci && npm test)   # when the plugin changed (Node 22)
```

Run the tests of what you changed and of its direct callers, plus the guards; run the whole suite only for a change
that touches shared code. The list with the reasons is in [AGENTS.md](AGENTS.md#checks). On a machine where a runaway
test could hurt, use a throwaway container. `llm-verify`, on a host that has a gateway, should show every lane
answering with zero FAIL.

If you touched a tool that writes one of the files in `docs/contract.md`, say in the pull request whether
the schema changed. Adding a field needs no version bump; changing what a field *means* does, and the
contract has to say what moved.

## Layout

`litellm/` and `lib/` look similar and are installed differently, which matters if you are adding code
rather than editing prose:

* **`litellm/`** is what `install.sh` puts on `$PATH`: one file per tool, `install -m 755 -t
  "$PREFIX/bin"`. A new tool goes here only if a person or a timer is meant to run it directly.
* **`lib/`** is shared code with no command line of its own, installed read-only to
  `$PREFIX/lib/free-llm` and imported by tools in `litellm/` via
  `sys.path.insert(0, os.environ.get("FREE_LLM_LIB", "/usr/local/lib/free-llm"))`. It imports the standard
  library and other `lib/` modules only (`tests/layering-rule5.py`). A helper that needs `provider_map` or
  `gateway_store` is a module of `litellm/` instead, installed to `/etc/litellm`: `prune_guard.py` is the pattern
  to follow, one question two tools needed the same answer to (`model-prune` and `model-watch`'s `prune_dead`),
  written once so the two could not quietly disagree again.

Everything else: `docs/` is reference material read by a person, `policy/providers.example.yaml` is the
policy to start from, `quickstart/` is the Docker path, `systemd/` is the units `install.sh` copies into
place, `tests/` is what `checks.yml` runs, `measurements/` is a snapshot to read, not to install,
`agent-tools/` is client-side plugins and skills (not installed on the gateway), `tools/` is the maintainers'
release tooling, `local-probes/` is print-only probes for a live host.

## Language

Documentation, code, commits and error messages are English. A Ukrainian copy of a document, where one exists, sits
beside it as `<name>.uk.md`.

## What not to send

- **Secrets**, including in examples. `.env`, key files and the runtime state files are in `.gitignore`;
  do not work around that. A private key once sat unnoticed in a related tree for five weeks; a history cannot
  be un-leaked.
- **Your addresses.** Hosts, container ids and internal names belong in configuration, not in documents.
  Every example here uses `<gateway>` and an environment variable with a default.
- **A notifier.** Sending a message is the consumer's job (`FREE_LLM_NOTIFY`). A pull request that teaches
  a tool to talk to one particular messenger will be declined however good the messenger is.
- **Reformatting passes.** A diff of a hundred files with equal insertions and deletions is a line-ending
  rewrite, and it hides real work inside itself.

Cutting a release is for maintainers: [docs/releasing.md](docs/releasing.md). By contributing you agree your change is
licensed under the repository's [MIT licence](LICENSE); conduct is covered by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
