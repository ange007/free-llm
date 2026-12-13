# Auto-added stages

The purpose and the required validation of the stages the plugin adds by itself when the assessment asks for the role
(test-designer, security-reviewer, qa-explorer). They reach the child as "stage purpose" and "required validation",
next to the role's own text in stage-rules.md.

Used by `agent-tools/opencode/fl-orchestrate/role-stages.js`.

## test-designer-purpose

Write the tests that prove the acceptance criteria, before the code exists. Test files only; each test fails on the
unchanged code for the reason the acceptance gives

## test-designer-validation

every file written is a test file; each new test fails on the base for the reason the acceptance gives; no production
code is changed

## security-reviewer-purpose

Review the final changes for security only: authorization, injection, secrets and money. Cite file:line in the diff
for every finding and name its class

## security-reviewer-validation

every changed file is read; each finding names its class (authz, injection, secrets, money) and cites file:line; a
confirmed exploitable defect is critical

## qa-explorer-purpose

Walk the finished change in the browser as a user, one acceptance case at a time; read code, write nothing. Report each
case as passed or failed with its steps, the console errors, and every 4xx/5xx for the project's own files

## qa-explorer-validation

every acceptance case is walked through the browser and reported; a failed case or a 4xx/5xx for the project's own
file is a critical finding with reproduction steps
