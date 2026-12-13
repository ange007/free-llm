# Revision

A stage that came back with findings (a reviewer's, or a gate's) gets one revision child on the current working tree;
an escalated revision is a higher-band model that may rewrite the changed files. The changed files, the diff, the
findings and the test logs are added in code.

Used by `agent-tools/opencode/fl-orchestrate/child-run.js` (`_revisionChildInner`).

## header

FL MANAGED STAGE REVISION - write mode{{escalation}}. run {{runId}} stage {{stageId}}.

## header-escalated

, escalated to band {{band}}

## skills

Load these skills first, and no others: {{skills}}. {{contract}}

## escalated

A previous model left the working tree in the state described below and could not finish. Start from the CURRENT tree
(nothing was rolled back). You may rewrite any of the changed files if that is the better fix; do not touch unrelated
files or expand scope.

## fix-only

Fix ONLY the findings below in the already-changed files. Do not expand scope.

## no-findings

(no findings listed)

## result

Return the final StageResult JSON with stageId "{{stageId}}". status "pass" = work is complete and self-verified (report
pass once the findings above are resolved, or documented as accepted design decisions); "changes" = work is still
incomplete; "blocked" = cannot proceed. Include changedPaths and evidence for every change you made. Do not write the
StageResult to a file.
