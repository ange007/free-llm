# Recut

A write stage failed every allowed band: a read-only planner is asked once whether it can be cut into 2 or 3 smaller
stages with separate files. The stage purpose, its validation and the planned scope are added in code between these
texts.

Used by `agent-tools/opencode/fl-orchestrate/guards.js` (`_recutStage`).

## intro

The stage "{{stageId}}" failed in every allowed band ({{reason}}). Decide whether it can be cut into 2 or 3 smaller
sequential stages whose FILES DO NOT OVERLAP (each sub-stage owns its own files).

## changed-files

files already changed by the failed attempts (they stay on the tree): {{files}}

## separable

If the work is separable: status "pass", "steps" = one entry per sub-stage, each as `<comma-separated relative files> ::
<what that sub-stage does>` (at most 3 entries, no file in two entries), "scope" = all those files, "acceptance" = what
must hold afterwards.

## not-separable

If the files are not separable (one change touches the same files everywhere) or one stage is already the smallest
sensible unit: status "blocked" and say why in summary. Do not invent a split. Even when blocked, fill scope, steps and
acceptance with ["n/a"].
