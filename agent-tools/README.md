# agent-tools

Client-side tools that are not installed on the gateway host (they are not in `install/manifest.tsv`).

| path | what |
|---|---|
| `opencode/fl-orchestrate/` | the OpenCode plugin that orchestrates a task across lanes |
| `zoo/` | `build-import.py`: a Zoo Code / Roo Code settings import from `prompts/zoo/` (lane profiles, mode prompts, a review mode) ([docs/prompts.md](../docs/prompts.md#zoo-code-and-roo-code)) |
| `skills/free-llm-lanes/` | a skill: how an agent chooses lanes for its own subagents and parallel work outside the orchestrator |

## Install the free-llm-lanes skill

A skill is a directory with a `SKILL.md`. Copy `skills/free-llm-lanes/` (only `SKILL.md` and `reference.md` are read) to where the client looks:

| client | directory |
|---|---|
| OpenCode | `~/.config/opencode/skills/free-llm-lanes/` |
| Codex | `~/.codex/skills/free-llm-lanes/` |
| Claude Code | `~/.claude/skills/free-llm-lanes/`, useful only when Claude Code is pointed at the gateway |

```bash
mkdir -p ~/.config/opencode/skills && cp -r agent-tools/skills/free-llm-lanes ~/.config/opencode/skills/
```

`reference.md` is generated from `litellm/lane_roles.py`: after a change to the roles run
`python3 agent-tools/skills/free-llm-lanes/build-reference.py`; `tests/free-llm-lanes-skill.py` fails while it is stale.
