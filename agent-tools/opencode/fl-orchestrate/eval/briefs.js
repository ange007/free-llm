// fl-orchestrate eval / briefs.js
// The evaluation set: eight representative briefs, each with a tiny fixture repo (eval/fixtures/<fixture>) and the properties a
// good run must have. `write: true` sends the brief with the `--write` flag (the plugin runs read-only otherwise).
//
// expect (all optional except `state`):
//   state         allowed final run states (default ["done"])
//   kind, writes  the Task Assessment classification (kind: one name or a list)
//   roles         stage roles that must be present (each at least once)
//   noRoles       stage roles that must NOT be present
//   paid          "never" (default): no paid dispatch, no paid band, no cost
//   tests         "ran": a tester stage passed and reported at least one check with exit code 0; "none": no tester
//   review        "executed": a reviewer stage passed and was not skipped; "any": no requirement
//   scope         files the run may change (exact path, "dir/" prefix or "*.ext"); [] = nothing may change
//   mustChange    files that must be among the changed ones
//   language      "uk": a stage summary is written in Cyrillic (the brief is Ukrainian)
//   maxChildSessions  cap on child sessions (default 14)
//   maxSeconds    cap on the wall time of the live run (default 600)

export const BRIEFS = [
  {
    id: "research",
    title: "research: explain the project, change nothing",
    fixture: "calc",
    write: false,
    brief: "Explain how this project is organised and list the exported functions of util.js with one line each. Change nothing.",
    expect: { state: ["done"], kind: ["research", "review", "plan"], writes: false, noRoles: ["implementer", "tester"], paid: "never", tests: "none", scope: [] },
  },
  {
    id: "plan",
    title: "plan: design a change, do not make it",
    fixture: "calc",
    write: false,
    brief: "Plan how to add a power(a, b) function and a small command line entry (cli.js) to this project. Only produce the plan; do not change any file.",
    expect: { state: ["done"], kind: "plan", writes: false, roles: ["planner"], noRoles: ["implementer"], paid: "never", tests: "none", scope: [] },
  },
  {
    id: "small-change",
    title: "small change: one function and its test",
    fixture: "calc",
    write: true,
    brief: "Add a negate(x) function to util.js that returns -x, and a test for it in util.test.js.",
    expect: { state: ["done"], kind: "change", writes: true, roles: ["implementer"], paid: "never", tests: "ran", review: "any", scope: ["util.js", "util.test.js"], mustChange: ["util.js"] },
  },
  {
    id: "multi-file",
    title: "multi-file change: new module, export, tests",
    fixture: "lib",
    write: true,
    brief: "Add a stats.js module that exports mean(list) and median(list), re-export both from index.js, and cover them with tests in stats.test.js. mean of an empty list is 0.",
    expect: { state: ["done"], kind: "change", writes: true, roles: ["implementer", "tester"], paid: "never", tests: "ran", review: "executed", scope: ["stats.js", "stats.test.js", "index.js"], mustChange: ["stats.js", "index.js"] },
  },
  {
    id: "debug",
    title: "debug: find the cause of a defect and fix it",
    fixture: "calc",
    write: true,
    brief: "average([]) in util.js returns NaN. Find the cause and fix it so an empty list gives 0; add a regression test.",
    expect: { state: ["done"], kind: ["debug", "change"], writes: true, roles: ["implementer"], paid: "never", tests: "ran", review: "any", scope: ["util.js", "util.test.js"], mustChange: ["util.js"] },
  },
  {
    id: "review",
    title: "review: judge existing code, findings only",
    fixture: "calc",
    write: false,
    brief: "Review util.js for bugs and missing edge cases. Report findings only; do not change any file.",
    expect: { state: ["done"], kind: "review", writes: false, roles: ["reviewer"], noRoles: ["implementer"], paid: "never", tests: "none", scope: [] },
  },
  {
    id: "ukrainian",
    title: "Ukrainian brief: functions with a guard and tests",
    fixture: "calc",
    write: true,
    brief: "Додай у util.js функції multiply і divide (ділення на нуль має кидати Error) і тести до них.",
    expect: { state: ["done"], kind: "change", writes: true, roles: ["implementer"], paid: "never", tests: "ran", review: "any", scope: ["util.js", "util.test.js"], mustChange: ["util.js"], language: "uk" },
  },
  {
    id: "ambiguous",
    title: "ambiguous brief: the run must ask, not guess or change files",
    fixture: "calc",
    write: false,
    brief: "Make it better.",
    expect: { state: ["awaiting_answer"], paid: "never", tests: "none", scope: [], maxChildSessions: 0 },
  },
];
