// fl-orchestrate tests: stages built from the Assessment's roles[] (07-roles R-2: the framework and the test-designer),
// and the request fields the door reads for them. Offline, fake SDK clients, one behaviour per check.
import { assessmentDocument } from "./assessment-fixture.js";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager } from "../runner.js";
import { rulesetFor } from "../child-run.js";
import { sanitizeContext } from "../assessment.js";
import { collectRoleFacts } from "../project-facts.js";
import { ALLOWED, validateAssessmentDocument } from "../contracts.js";
import { ROLE_AGENTS } from "../roles.js";

let failed = 0;
const ok = (cond, name, extra = "") => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}${extra ? `\n  ${extra}` : ""}`); }
};

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-role-stages-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));
mkdirSync(join(WORKTREE, "src"));
mkdirSync(join(WORKTREE, "tests"));
writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");

const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192, ...extra });
const SNAPSHOT = {
  schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(),
  lanes: { plan: card({ contextTokens: 16384, outputTokens: 4096 }), code: card(), review: card({ contextTokens: 16384, outputTokens: 4096 }) },
};
const CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: { providerId: "free-llm", lanes: { plan: "plan", code: "code", review: "review" }, capabilityMaxAgeSec: 86400 },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 2 },
};

const reply = (body) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: JSON.stringify(body) }] });
const results = {
  planner: (id) => ({ stageId: id, status: "pass", summary: "planned", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["src/"], steps: ["step one"], acceptance: ["ACCEPT-CRITERION"], unverified: [] }),
  implementer: (id) => ({ stageId: id, status: "pass", summary: "IMPL-RESULT-TEXT", evidence: [{ kind: "diff", ref: "src/a.js", observation: "verified" }], changedPaths: ["src/a.js"], unverified: [] }),
  reviewer: (id) => ({ stageId: id, status: "pass", summary: "reviewed", evidence: [{ kind: "file", ref: "src/a.js", observation: "read and checked" }], findings: [], unverified: [] }),
  tester: (id) => ({ stageId: id, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "passed", exitCode: 0 }] }),
  "test-designer": (id, paths) => ({ stageId: id, status: "pass", summary: "tests written", evidence: [{ kind: "file", ref: paths[0], observation: "written" }], changedPaths: paths, unverified: [] }),
};

// Fake v2 client: every prompt is one dispatch. The test-designer writes `designerPaths` (also its session diff).
function makeV2({ designerPaths = ["tests/a.test.js"] } = {}) {
  let seq = 0;
  const sessionAgent = new Map();
  const log = [];
  const prompts = [];
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "fl-test-designer", "fl-qa-explorer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => { const id = `ses_${++seq}`; sessionAgent.set(id, args.agent); return { id }; },
      prompt: async (args) => {
        const text = args.parts[0].text;
        const stage = text.match(/stage: ([^ ]+)/)?.[1] ?? "?";
        const agent = sessionAgent.get(args.sessionID) ?? args.agent;
        const role = text.match(/role: ([a-z-]+)/)?.[1] ?? "?";
        prompts.push({ stage, role, agent, text });
        const lane = Object.entries(CONFIG.generation.lanes).find(([, id]) => id === args.model?.modelID)?.[0];
        log.push({ stage, role, agent, lane });
        return reply(results[role]?.(stage, designerPaths) ?? results.planner(stage));
      },
      messages: async ({ sessionID }) => [{
        info: { role: "assistant", sessionID },
        parts: [
          { tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 0 } } },
          { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
          ...designerPaths.map((p) => ({ tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, p) } } })),
        ].map((part) => ({ type: "tool", sessionID, ...part })),
      }],
      diff: async ({ sessionID }) => (sessionAgent.get(sessionID) === "fl-test-designer" ? designerPaths.map((file) => ({ file })) : [{ file: "src/a.js" }]),
      abort: async () => true,
    },
  };
  return { v2, log, prompts };
}

const stage = (id, role, depends_on = []) => ({
  id, role, depends_on, purpose: `${role} purpose`, recommended_lane: role === "implementer" ? "code" : "plan", model_tier: "free",
});

async function runWith({ stages, roles, write = true, designerPaths, mutate }) {
  const doc = assessmentDocument(stages, "plan_execute");
  if (roles !== undefined) doc.roles = roles;
  if (mutate) mutate(doc);
  const { v2, log, prompts } = makeV2({ designerPaths });
  const msgs = {
    msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
    msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: `[FL-ORCHESTRATE v1\nop=run\nargs=${write ? "--write " : ""}fix the parser\n]` }] },
  };
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: msgs[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config: CONFIG,
    assessment: { assess: async () => ({ ok: true, doc, diagnostics: {} }) },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  const out = await mgr.start({ sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" }, { op: "start" });
  const run = [...mgr.runs.values()].at(-1);
  return { out: typeof out === "string" ? out : JSON.stringify(out), run, log, prompts, mgr };
}

const PLAN_AND_WRITE = [stage("s1", "planner"), stage("s2", "implementer", ["s1"])];
const TD = [{ role: "test-designer", reason: "risk 4: no check that is red on the base" }];
const ids = (run) => run.order.map((id) => `${id}:${run.stages.find((s) => s.id === id).role}`);

// ---- the catalogue roles are known to the plugin ----
ok(ALLOWED.roles.includes("test-designer"), "test-designer is an allowed stage role");
ok(typeof ROLE_AGENTS["test-designer"] === "string" && ROLE_AGENTS["test-designer"] !== ROLE_AGENTS.implementer, "test-designer has its own agent, not the implementer's");

// ---- the document the current door returns is accepted ----
{
  const doc = assessmentDocument(PLAN_AND_WRITE);
  doc.policy_version = "1.2";
  doc.roles = TD;
  doc.catalogue_version = "1";
  ok(validateAssessmentDocument(doc).ok, "an assessment with policy_version 1.2, roles[] and catalogue_version is valid");
}

// ---- stage insertion ----
{
  const { run, log } = await runWith({ stages: PLAN_AND_WRITE, roles: TD });
  const td = run.stages.find((s) => s.role === "test-designer");
  ok(td && ids(run).join(",") === "s1:planner,fl-test-designer-1:test-designer,s2:implementer,fl-tester-1:tester,fl-reviewer-1:reviewer",
    "a test-designer in roles[] becomes a stage after the planner and before the implementer", ids(run).join(","));
  ok(td?.depends_on.join() === "s1" && run.stages.find((s) => s.id === "s2")?.depends_on.includes(td.id),
    "the test-designer waits for the planner and the implementer waits for the test-designer");
  ok(td?.agent === ROLE_AGENTS["test-designer"] && td?.status === "passed", "the test-designer stage runs on its own agent and passes", `${td?.agent} ${td?.status}`);
  ok(log.find((x) => x.role === "test-designer")?.lane === "code" && run.paidDispatches === 0 && run.stages.every((s) => s.model_tier === "free"),
    "the test-designer starts in the free band and nothing paid was dispatched");
}

{
  const { run } = await runWith({ stages: PLAN_AND_WRITE, roles: [] });
  ok(ids(run).join(",") === "s1:planner,s2:implementer,fl-tester-1:tester,fl-reviewer-1:reviewer", "an empty roles[] changes nothing", ids(run).join(","));
}

{
  const { run } = await runWith({ stages: PLAN_AND_WRITE });
  ok(ids(run).join(",") === "s1:planner,s2:implementer,fl-tester-1:tester,fl-reviewer-1:reviewer" && !run.roleReport,
    "an assessment without roles[] runs the stages it always did");
}

{
  const stages = [stage("s1", "planner"), stage("td", "test-designer", ["s1"]), stage("s2", "implementer", ["td"])];
  const { run, out } = await runWith({ stages, roles: TD });
  ok(run.stages.filter((s) => s.role === "test-designer").length === 1, "a role that is already a stage is not added twice");
  ok(/test-designer.*already a stage/i.test(out), "the report says the role was already a stage", out);
}

{
  const { run } = await runWith({ stages: [stage("s1", "implementer")], roles: TD });
  ok(ids(run)[0] === "fl-test-designer-1:test-designer" && run.stages.find((s) => s.id === "s1").depends_on.includes("fl-test-designer-1"),
    "without a planner the test-designer goes first and the implementer still waits for it", ids(run).join(","));
}

// ---- roles the plugin skips, with a note ----
{
  const roles = [
    { role: "analyst", reason: "no acceptance" },
    { role: "perf-checker", reason: "speed acceptance" },
    { role: "ui-reviewer", reason: "ui path touched" },
    { role: "test-designer", reason: "r", scope: "rig" },
  ];
  const { run, out } = await runWith({ stages: PLAN_AND_WRITE, roles });
  ok(!run.stages.some((s) => ["analyst", "perf-checker", "ui-reviewer", "test-designer"].includes(s.role)), "roles the plugin cannot run, and rig-scoped roles, add no stage", ids(run).join(","));
  ok(/role analyst not run by the plugin yet/.test(out) && /role perf-checker not run by the plugin yet/.test(out) && /role ui-reviewer not run by the plugin yet/.test(out),
    "each role the plugin does not run is named in the report with that note", out);
  ok(!/rig/.test(out.split("\n").filter((l) => /roles/.test(l)).join("\n")) || !/test-designer.*rig/.test(out), "a rig-scoped role is not reported as added");
}

{
  const { run, out } = await runWith({ stages: PLAN_AND_WRITE, roles: TD, write: false });
  ok(!run.stages.some((s) => s.role === "test-designer"), "a read-only run adds no test-designer (it writes tests)");
  ok(/test-designer.*read-only/i.test(out), "the report says why the test-designer was skipped in a read-only run", out);
}

// ---- the report ----
{
  const { out } = await runWith({ stages: PLAN_AND_WRITE, roles: TD });
  ok(/test-designer/.test(out) && out.includes("risk 4: no check that is red on the base"), "the report lists the added role with its reason", out);
}

// ---- the handoff: acceptance and plan in, implementer's result out, tests only ----
{
  const { prompts } = await runWith({ stages: PLAN_AND_WRITE, roles: TD });
  const text = prompts.find((p) => p.role === "test-designer")?.text ?? "";
  ok(text.includes("ACCEPT-CRITERION") && text.includes("step one"), "the test-designer handoff carries the plan's acceptance and steps");
  ok(/only test paths/i.test(text) && /fail on the base/i.test(text), "the test-designer handoff says it writes only test paths and the tests must fail on the base");
  ok(!/Implement the project change only/.test(text), "the test-designer handoff is not the implementer's template");
  const impl = prompts.find((p) => p.role === "implementer")?.text ?? "";
  ok(/fl-test-designer-1/.test(impl) && /tests written/.test(impl), "the implementer sees the test-designer's stage result");
}

{
  // A rewound run: the implementer already passed with a result; the test-designer must still not see it.
  const { mgr, run } = await runWith({ stages: PLAN_AND_WRITE, roles: TD });
  const td = run.stages.find((s) => s.role === "test-designer");
  const handoff = mgr._handoff(run, td, "test-designer", true);
  ok(!handoff.includes("IMPL-RESULT-TEXT") && !handoff.includes("s2 [implementer]"), "the test-designer never sees the implementer's result, even when one exists");
  ok(handoff.includes("ACCEPT-CRITERION"), "and it still sees the acceptance");
}

// ---- writes only test paths ----
{
  const { run } = await runWith({ stages: PLAN_AND_WRITE, roles: TD, designerPaths: ["tests/a.test.js", "src/__tests__/b.spec.js"] });
  const td = run.stages.find((s) => s.role === "test-designer");
  ok(td.status === "passed" && td.verifiedChangedPaths?.join() === "tests/a.test.js,src/__tests__/b.spec.js", "test files written by the test-designer pass and are recorded as changed paths", `${td.status} ${td.verifiedChangedPaths}`);
}
{
  const { run, log } = await runWith({ stages: PLAN_AND_WRITE, roles: TD, designerPaths: ["tests/a.test.js", "src/a.js"] });
  const td = run.stages.find((s) => s.role === "test-designer");
  ok(td.status !== "passed", "a test-designer that also changed a production file does not pass", td.status);
  ok(!log.some((x) => x.role === "implementer"), "and the implementer does not run after it");
  ok(!td.verifiedChangedPaths?.length, "its changed paths are not recorded as verified");
}

// ---- session permissions ----
{
  const write = rulesetFor("test-designer", "write").map((r) => `${r.permission}:${r.action}:${r.pattern}`);
  const editRules = write.filter((r) => r.startsWith("edit:"));
  ok(!editRules.includes("edit:deny:*") || editRules.some((r) => r.startsWith("edit:allow:")), "in a write run the test-designer may edit test paths", write.join(" "));
  ok(write.includes("bash:deny:*"), "the test-designer gets no shell");
  const lastEditForSrc = editRules.at(-1);
  ok(!/^edit:allow:\*$/.test(lastEditForSrc ?? ""), "the test-designer is not granted an edit of every path");
  const read = rulesetFor("test-designer", "read").map((r) => `${r.permission}:${r.action}:${r.pattern}`);
  ok(read.includes("edit:deny:*") && !read.some((r) => r.startsWith("edit:allow")), "in a read-only run the test-designer may not edit");
}

// ---- the request: paths and flags ----
{
  const clean = sanitizeContext({
    paths: ["src/a.js", "src/a.js", "/etc/passwd", "../x.js", "C:\\x.js", "a\u0000b.js", 7, "x".repeat(301), "tests/b.test.js"],
    has_tokens: true, has_preview: false, onbase_red: true, readiness_gap: ["no_check", "bogus", "no_acceptance"],
  });
  ok(clean?.paths?.join() === "src/a.js,tests/b.test.js", "sanitizeContext keeps the relative paths once and drops absolute, parent, drive, control and oversized entries", JSON.stringify(clean?.paths));
  ok(clean?.has_tokens === true && clean?.has_preview === false && clean?.onbase_red === true, "sanitizeContext carries the three flags");
  ok(clean?.readiness_gap?.join() === "no_acceptance,no_check", "sanitizeContext keeps only the known readiness gaps", JSON.stringify(clean?.readiness_gap));
  const many = sanitizeContext({ paths: Array.from({ length: 300 }, (_, i) => `f${i}.js`) });
  ok(many?.paths?.length === 200, "sanitizeContext bounds paths at 200", String(many?.paths?.length));
  ok(sanitizeContext({ has_tokens: "yes", onbase_red: 1 }) === null, "a flag that is not a boolean is left out");
}

// ---- facts the plugin can know ----
{
  const root = mkdtempSync(join(tmpdir(), "fl-role-facts-"));
  try {
    ok(Object.keys(collectRoleFacts(root)).length === 0, "an empty project has no role facts: nothing is guessed");
    writeFileSync(join(root, "package.json"), JSON.stringify({ scripts: { storybook: "storybook dev" } }));
    writeFileSync(join(root, "tokens.json"), "{}");
    const facts = collectRoleFacts(root);
    ok(facts.has_tokens === true && facts.has_preview === true, "a tokens file and a storybook script give has_tokens and has_preview", JSON.stringify(facts));
    writeFileSync(join(root, "package.json"), JSON.stringify({ scripts: { test: "x" } }));
    rmSync(join(root, "tokens.json"));
    ok(!("has_preview" in collectRoleFacts(root)) && !("has_tokens" in collectRoleFacts(root)), "a project with neither signal sends neither fact");
  } finally { rmSync(root, { recursive: true, force: true }); }
}

{
  writeFileSync(join(WORKTREE, "tokens.json"), "{}");
  const sent = [];
  const mgr = new RunManager({
    store: false, client: { app: { log: async () => ({ data: null }) } }, v2client: makeV2().v2, directory: WORKTREE, worktree: WORKTREE, config: CONFIG,
    assessment: { assess: async (req) => { sent.push(req); return { ok: false, code: "X", message: "stop" }; } },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  const context = mgr._assessContext({ task: "fix src/a.js and tests/none.js", imageCount: 0 });
  ok(context.paths?.join() === "src/a.js", "the assessment context names the files of the brief that exist in the workspace", JSON.stringify(context.paths));
  ok(context.has_tokens === true && !("has_preview" in context), "the assessment context carries has_tokens when known and omits has_preview when unknown", JSON.stringify(context));
  ok(!("onbase_red" in context) && !("readiness_gap" in context), "the plugin does not guess onbase_red or readiness_gap");
}

if (failed) { console.error(`${failed} check(s) failed`); process.exit(1); }
console.log("role stages: all checks passed");
