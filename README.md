# free-llm

A gateway that keeps coding agents running on free models, and the tools that decide which free model is
worth running them on.

```
    your agent ──► free-llm ──► the free model that answered a full-size request with a real tool call
                      │
                      └── watchdogs: measure, deny, re-plan, wait for a reset, resume
```

## What and why

* **It is not a model list.** Providers give away capacity and take it back, a model that answered yesterday
  returns 404 today, and one of them will answer `HTTP 200` with tokens that are not text. So routing is
  **measured**: each lane is asked the question an agent asks, judged the way an agent needs, and repaired
  without anybody watching.
* **One OpenAI and Anthropic endpoint.** Point Claude Code, opencode, Codex, Cline or Continue at one port and
  ask for a lane (`code`, `review`, ...), never for a model.
* **One allowance can sit behind many names, and a model that "works" can still be useless.** A rate limit is
  not a refusal, and a probe cannot see a model that abandons tasks. The measured incidents behind each rule are
  in [docs/watchdogs.md](docs/watchdogs.md) and [docs/tiers.md](docs/tiers.md).
* **It stays honest about being free.** When nothing free works, the lanes go on limit with the reset time.

## How it works

* **Lanes are roles, models are measured.** A lane is a chain of a primary and fallbacks, and what sits in it
  changes with the measurements. `lane` is an alias the guard keeps on a lane that is working.
  [docs/tiers.md](docs/tiers.md).
* **One planner builds the chains.** `model-plan` turns the catalogue, the evidence and the policy into every
  lane's chain; nothing else decides lane membership. Owner favours and measured ratings feed it.
  [docs/tiers.md](docs/tiers.md#the-planner-and-its-owner-inputs).
* **Quota is read, not guessed.** `quota-watch` reads each provider's allowance into one state file; a spent
  provider is not asked until its reset, a long window is paced, and a lane out of capacity waits within a bound.
  [docs/watchdogs.md](docs/watchdogs.md#quota-reading-pacing-and-waiting).
* **The same port answers the task-analysis door.** Ask for the model `task-analysis` and get a document (what
  the task is, how to execute it, where a premium model earns its place) instead of a completion.
  [docs/task-analysis.md](docs/task-analysis.md).
* **The gateway never notifies; it runs a hook.** `lib/notify.py` runs the command `FREE_LLM_NOTIFY` names, and
  with none records the notice locally. [docs/contract.md](docs/contract.md) section 5.
* **The registry says what is true, the policy says what you decided.** `litellm/providers-registry.json` holds
  per-provider facts (54 providers; 11 with `access: free_tier`, the count `install.sh` prints); the owner's
  `/etc/litellm/providers.yaml` holds decisions. [docs/policy.md](docs/policy.md).

## Getting in

1. **A clean host**: `bash install.sh` (Debian or Ubuntu, one provider key). See [SETUP-CORE.md](SETUP-CORE.md).
2. **Docker**: `quickstart/`, one container, no watchdogs.
3. **Somebody else's gateway**: two environment variables. See [SETUP-PC.md](SETUP-PC.md).

Releases are tags `vX.Y.Z` on `main`, each with a source archive, `SHA256SUMS` and a build-provenance attestation
(how to verify: [SECURITY.md](SECURITY.md)); `main` itself moves in batches.

Then, from any agent:

```bash
export ANTHROPIC_BASE_URL=http://<host>:4000
export ANTHROPIC_AUTH_TOKEN=<your key>
export ANTHROPIC_MODEL=lane          # follows the guard: always the lane measured to work
claude
```

`lane` is not a model. It is a name the guard re-points at whatever it last measured as working, and never at a
model that abandons tasks.

## What it will not do

* **It will not make a free model good.** It finds the best of what is free right now and says so when that is
  nothing.
* **It will not spend money by accident.** A paid provider is registered as paid and arrives switched off; a
  workstation key gets the free lanes only and `403` on the rest.
* **It does not notify.** It runs the hook you name; who gets told is your business.

## Plugins and agents

[agent-tools/](agent-tools/README.md) is client-side and is not installed on the gateway host:

* `agent-tools/opencode/fl-orchestrate`: an OpenCode orchestrator plugin that runs a task across lanes, with one
  Task Assessment per brief ([plugin README](agent-tools/opencode/fl-orchestrate/README.md)).
* `agent-tools/skills/free-llm-lanes`: a skill for choosing lanes in an agent's own subagents.

## Where things are

| | |
|---|---|
| [SETUP-CORE.md](SETUP-CORE.md), [SETUP-PC.md](SETUP-PC.md) | install the gateway; point an agent at one |
| [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md) | how to contribute (fork, pull request, tests); rules and checks for changing this repository |
| [docs/README.md](docs/README.md) | index of the user docs and the design records |
| [docs/contract.md](docs/contract.md) | what a consumer may rely on; every versioned file and endpoint |
| [docs/policy.md](docs/policy.md), [docs/tiers.md](docs/tiers.md) | every `providers.yaml` key; lanes and the planner |
| [docs/watchdogs.md](docs/watchdogs.md) | what runs on a timer, and the tools |
| [docs/releasing.md](docs/releasing.md) | how releases are cut and verified (maintainers) |
| [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md) | what changed; what this assumes and how to report a vulnerability |
| [install/manifest.tsv](install/manifest.tsv) | what `install.sh` lays down, file by file |
| [litellm/providers-registry.json](litellm/providers-registry.json), [policy/providers.example.yaml](policy/providers.example.yaml) | the registry; the policy to start from |

## Licence

MIT. See [LICENSE](LICENSE).

### Third-party data

The quality index (`litellm/quality-index-build`) downloads model ratings from
[BenchLM.ai](https://benchlm.ai) at install and refresh time. This repository ships the code that
fetches them, never the data. BenchLM's data was CC BY-NC 4.0 (non-commercial) when last read on
2026-09-23, and BenchLM says building a product on it requires a licence from them. Personal and
non-commercial use of this gateway is fine with attribution: ratings from BenchLM.ai. Commercial use
needs BenchLM's licence, or the fetcher switched off, which leaves the other rating sources and a
thinner index.
