# Verification

How the planner, tester and reviewer choose tests: only what the change touches, and a named regression.

Used by `agent-tools/opencode/fl-orchestrate/verification.js`.

## narrow-tests

Test only what the change touches: name narrow commands for the changed behavior, direct callers and quick project
checks. After integration, add scenarios that verify the changed components together. Reserve broad or full runs for
an authorized release candidate or an explicit project requirement; explain their purpose. Never start a duplicate
run after a disconnect. Without a recorded verdict, report the result as unknown.

## regression

Name the concrete regression existing tests would miss. Extend the nearest test for the same contract; add a durable
test to the normal check only for a distinct gap. Mechanical edits or sufficient existing coverage need no new test.
Keep environment-only probes temporary; isolate product bugs they uncover in durable regressions. For a fix, show
failure for the expected reason on old behavior and a pass afterward. Test observable outcomes through normal entry
points; for a refused mutation, prove no state change or external action. Mock external boundaries, synchronize race
tests explicitly, and assert log text only when it is part of the contract.

## shape

"verification": {"commands":[{"command":"<exact command, one line>","purpose":"<why>"}],"testsToAdd":["<relative test
file paths>"]} or {"none":{"reason":"<why no test can run, e.g. docs-only change or no test harness>"}}

## hints

project test hints (candidate commands from the project files; hints only, you decide): {{hints}}

## hints-none

project test hints: no candidate test command was found in the project files (package.json, pytest/tox, Makefile,
go.mod, Cargo.toml).

## planner

Also decide the verification and return it as {{shape}}. Discover how this project runs its tests from the hints and
the project files, decide which tests to add or update (tests are written whenever possible), and name the exact
commands that prove the change. Use none only with a concrete reason.

## implementer-planned-tests

Write or update these tests together with the change (planned): {{tests}}. Include them in changedPaths.

## implementer-planned-commands

The tester will run exactly: {{commands}}

## implementer-unplanned

No plan verification exists, so also return it as {{shape}}. Write or update tests together with the change whenever
possible (list them in testsToAdd and in changedPaths) and name the exact commands that run them; use none only with a
concrete reason.

## tester-lint

Also run these configured lint/quick checks, each as its own native shell call without pipes or extra wrappers (exit
code 0 required, report them in tests): {{commands}}

## tester-planned

Run exactly these planned commands, each as its own native shell call without pipes or extra wrappers: {{commands}}.
Every one needs exit code 0 and must be reported in tests. You may run extra commands; an extra failing command fails
the stage. Do not widen the set to the whole suite: the plan chose it to match the change.

## tester-unplanned

The plan names no commands. Discover and run the relevant checks. If the project has no runnable checks, do NOT report
blocked: return status "pass" with "tests": [] and "noTestsReason": "<why nothing could run>".

## reviewer

Judge whether the checks cover the actual change. Collect blocking findings in one review; report minor observations
separately without requiring another round.

## reviewer-no-tests

The plan declared NO tests: {{reason}}. Judge whether that reason holds for this change; if tests were possible, report a
finding (warning, or critical when the risk is real).

## reviewer-self-chosen

The implementer chose these tests itself ({{tests}}; commands: {{commands}}). Check that the tests actually exercise the
changed behavior and could fail without the change; a test that cannot catch a regression is a finding.
