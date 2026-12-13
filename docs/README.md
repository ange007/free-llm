# Documentation index

## User documentation (kept current)

| document | what it is for |
|---|---|
| [contract.md](contract.md) | what a consumer may rely on: endpoints, versioned files, exit codes, what the core does not do |
| [policy.md](policy.md) | every key in `providers.yaml` and what it buys |
| [tiers.md](tiers.md) | lanes, the planner, and how a model earns a place |
| [watchdogs.md](watchdogs.md) | what runs on a timer, what each may change, the tools |
| [task-analysis.md](task-analysis.md) | the Task Analysis Engine: modes, document, configuration |
| [prompts.md](prompts.md) | every prompt sent to a model: where it lives (`prompts/`), who reads it, how to change it |
| [upgrading.md](upgrading.md) | `litellm-upgrade`: moving a gateway's LiteLLM to the pin, rolling back, and making the lock a new pin is committed with |
| [releasing.md](releasing.md) | signed release tags (maintainers) |

Installing and using it: [SETUP-CORE.md](../SETUP-CORE.md), [SETUP-PC.md](../SETUP-PC.md). Changing this repository:
[AGENTS.md](../AGENTS.md), [CONTRIBUTING.md](../CONTRIBUTING.md).

## Historical snapshots (dated; the registry is current)

* [providers.md](providers.md): what each provider gave and cost on its date.
* [models.md](models.md): the quality index and tool-calling measurements of its date.

## Design records (intent at the time; the code and the contract are authoritative)

* [orchestration/](orchestration/00-architecture.md): the agent orchestration design, the plugin side, the role catalogue.
* [opencode-integration/](opencode-integration/01-architecture-and-spec.md): the OpenCode adaptive orchestration specification, the V2 desktop settings and the analyzer-driven paid routing.

Files named `*.uk.md` are Ukrainian copies of the English document beside them.
