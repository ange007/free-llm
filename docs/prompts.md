# Prompts

The role and rule texts free-llm gives a model (what an agent or a stage is told it is and must do) live in
[`prompts/`](../prompts/), one Markdown file per role. Read them there, link to them from other documents, and change
them there: the code holds no copy of these texts.

What stays in the code: data labels (`run: ... | stage: ...`, `stage purpose:`, `completed stages:`, the test-log
lines), the plugin's own status reports to the coordinator, and the data itself.

## Where each one goes

| file | what it is | read by |
|---|---|---|
| [fl-orchestrate/coordinator.md](../prompts/fl-orchestrate/coordinator.md) | the `fl-coordinator` agent and the `fl_orchestrate` tool description | the OpenCode plugin |
| [fl-orchestrate/stage-rules.md](../prompts/fl-orchestrate/stage-rules.md) | rules in every stage handoff, the role texts (reviewer, test-designer, security-reviewer, qa-explorer, implementer, tester), the stage contract and the StageResult shape | the OpenCode plugin |
| [fl-orchestrate/auto-stages.md](../prompts/fl-orchestrate/auto-stages.md) | purpose and required validation of the stages the plugin adds itself (test-designer, security-reviewer, qa-explorer) | the OpenCode plugin |
| [fl-orchestrate/questions.md](../prompts/fl-orchestrate/questions.md) | how a stage asks the user, how answers and assumptions reach later stages, the dialog continuation | the OpenCode plugin |
| [fl-orchestrate/revision.md](../prompts/fl-orchestrate/revision.md) | the revision request after findings, and its escalated form | the OpenCode plugin |
| [fl-orchestrate/recut.md](../prompts/fl-orchestrate/recut.md) | the request to cut a stage that failed in every band into smaller ones | the OpenCode plugin |
| [fl-orchestrate/research-scout.md](../prompts/fl-orchestrate/research-scout.md) | the read-only scouts the planner sends ahead | the OpenCode plugin |
| [fl-orchestrate/plan-critic.md](../prompts/fl-orchestrate/plan-critic.md) | the one critic pass over a fresh plan | the OpenCode plugin |
| [fl-orchestrate/verification.md](../prompts/fl-orchestrate/verification.md) | how tests are chosen and run: the verification shape, the planner's, implementer's, tester's and reviewer's lines, the project test hints | the OpenCode plugin |
| [task-analysis/assessment.md](../prompts/task-analysis/assessment.md) | the rating prompt of the task-analysis door | `litellm/task_analysis.py` on the gateway |
| [task-analysis/classifier.md](../prompts/task-analysis/classifier.md) | the brief classifier (`model` mode) | `litellm/task_analysis.py` on the gateway |
| [zoo/](../prompts/zoo/) | modes for Zoo Code / Roo Code: instructions, code, debug, architect, orchestrator, review | `agent-tools/zoo/build-import.py` |

A prompt is fixed prose with the run's data put around it or into it in code (the task, the prior stages, the plan).
Only the prose is in these files. Data inside a sentence is a placeholder, `{{name}}`, filled by
`fill("<file>.<key>", { name })` in the plugin and `_fill("<file>.<key>", name=...)` on the gateway. Both refuse a
placeholder without a value and a value the section does not use.

## The format

* A `## <key>` heading starts one text; it is addressed as `<file>.<key>` (`stage-rules.reviewer`).
* A plain section is prose: wrap the lines freely, they are joined with one space. A blank line, or a line that starts
  a list item (`- `, `* `, `1. `), starts a new line of the text.
* A section with a ` ```text ` fence is taken exactly as written, line breaks included. Use it for anything whose line
  breaks matter (a JSON shape, a gateway template).
* Text before the first `##` heading is a note for the reader; it is never sent.

## Changing a prompt

```bash
$EDITOR prompts/fl-orchestrate/stage-rules.md
python3 tools/build-prompts.py            # rewrites the generated targets
python3 tests/prompts-generated.py        # targets fresh, every section used, no unknown section named
```

`tools/build-prompts.py` writes `agent-tools/opencode/fl-orchestrate/prompts.generated.js` (bundled into the plugin by
its build) and the `GENERATED PROMPTS` block of `litellm/task_analysis.py` (installed as before; nothing new is
installed). Both are committed, so the plugin's tests and an unbuilt checkout read the same texts. Then run the
consumer's own tests: `npm test` in the plugin, the `tests/task-analysis-*.py` and `tests/task-assessment-*.py`
scripts for the gateway. A changed gateway prompt reaches a gateway with the next install of `task_analysis.py`.

## Zoo Code and Roo Code

`agent-tools/zoo/build-import.py` builds a settings import file from `prompts/zoo/`: profiles for the free-llm lanes
(`code-free`, `strong-free`, `plan-free`, `review-free`), an optional local model, the mode prompts and a read-only
`review` mode. Keep personal texts (your own stack, your language) out of the repository in an overlay directory with
the same file names; a section there replaces the repository's, and a section name the repository does not have is
refused:

```bash
python3 agent-tools/zoo/build-import.py /tmp/zoo-import.json \
  --overlay ~/.config/free-llm/zoo \
  --local-url http://127.0.0.1:8040/v1 --local-model qwen36
```

Import the file in Zoo Code (Settings, About, Import) and delete it afterwards: it holds the gateway key.
