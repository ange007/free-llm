// fl-orchestrate tests: the security-reviewer runs BESIDE the general reviewer (07-roles R-6a): both stages, both must pass,
// a critical finding of either sends the author a revision, independence applies to each. Offline, fake SDK clients.
import { assessmentDocument } from "./assessment-fixture.js";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager } from "../runner.js";
import { ROLE_AGENTS } from "../roles.js";
import { ALLOWED } from "../contracts.js";

let failed = 0;
const ok = (cond, name, extra = "") => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}${extra ? `\n  ${extra}` : ""}`); }
};

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-sec-reviewer-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));
mkdirSync(join(WORKTREE, "src"));
writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");

const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192, ...extra });
const snapshot = (families) => ({
  schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(),
  lanes: {
    plan: card({ contextTokens: 16384, outputTokens: 4096, families: families.plan }),
    code: card({ families: families.code }),
    review: card({ contextTokens: 16384, outputTokens: 4096, families: families.review }),
  },
});
const CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: { planCritic: { enabled: false }, providerId: "free-llm", lanes: { plan: "plan", code: "code", review: "review" }, capabilityMaxAgeSec: 86400 },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 2 },
};

const reply = (body) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: JSON.stringify(body) }] });
const base = (id, extra) => ({ stageId: id, status: "pass", summary: "done", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }], unverified: [], ...extra });
const GENERAL_OK = (id) => base(id, { summary: "GENERAL-REVIEW-VERDICT", findings: [{ severity: "warning", message: "GENERAL-WARNING-TEXT" }] });
const SECURITY_OK = (id) => base(id, { summary: "no security defect found", findings: [] });
const SECURITY_CRITICAL = (id) => base(id, { status: "changes", summary: "an authorization check is missing", findings: [{ severity: "critical", message: "authz: the handler does not check the owner before deleting (src/a.js:12)", file: "src/a.js:12" }] });
const GENERAL_CRITICAL = (id) => base(id, { status: "changes", summary: "a defect", findings: [{ severity: "critical", message: "off by one in the loop (src/a.js:3)", file: "src/a.js:3" }] });
const results = {
  planner: (id) => base(id, { scope: ["src/"], steps: ["step one"], acceptance: ["ACCEPT-CRITERION"] }),
  implementer: (id) => base(id, { summary: "IMPL-RESULT-TEXT", changedPaths: ["src/a.js"] }),
  tester: (id) => ({ stageId: id, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "passed", exitCode: 0 }] }),
};

// `general` / `security`: answer queues (the last one repeats).
function makeV2({ general = [GENERAL_OK], security = [SECURITY_OK] } = {}) {
  let seq = 0;
  const sessionAgent = new Map();
  const prompts = [];
  const order = [];
  const lanes = [];
  const calls = { reviewer: 0, "security-reviewer": 0 };
  const queues = { reviewer: general, "security-reviewer": security };
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => { const id = `ses_${++seq}`; sessionAgent.set(id, args.agent); return { id }; },
      prompt: async (args) => {
        const text = args.parts[0].text;
        const revision = /STAGE REVISION/.test(text);
        const stage = revision ? text.match(/stageId "([^"]+)"/)?.[1] : text.match(/stage: ([^ ]+)/)?.[1] ?? "?";
        const role = revision ? "implementer" : text.match(/role: ([a-z-]+)/)?.[1] ?? "?";
        prompts.push({ stage, role, agent: sessionAgent.get(args.sessionID) ?? args.agent, text, revision });
        order.push(revision ? "revision" : role);
        lanes.push({ role, model: args.model?.modelID });
        if (queues[role]) { const queue = queues[role]; return reply(queue[Math.min(calls[role]++, queue.length - 1)](stage)); }
        return reply((results[role] ?? results.planner)(stage));
      },
      messages: async ({ sessionID }) => [{
        info: { role: "assistant", sessionID },
        parts: [
          { tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 0 } } },
          { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
        ].map((part) => ({ type: "tool", sessionID, ...part })),
      }],
      diff: async () => [{ file: "src/a.js" }],
      abort: async () => true,
    },
  };
  return { v2, prompts, order, lanes };
}

const stage = (id, role, depends_on = []) => ({ id, role, depends_on, purpose: `${role} purpose`, recommended_lane: role === "implementer" ? "code" : "plan", model_tier: "free" });
const PLAN_AND_WRITE = [stage("s1", "planner"), stage("s2", "implementer", ["s1"])];
const SEC = [{ role: "security-reviewer", reason: "money_flow: payments touched" }];
const ids = (run) => run.order.map((id) => `${id}:${run.stages.find((s) => s.id === id).role}`).join(",");

async function runWith({ roles = SEC, write = true, config = CONFIG, families = { plan: ["alpha"], code: ["alpha"], review: ["beta"] }, ...fake } = {}) {
  const doc = assessmentDocument(PLAN_AND_WRITE, "plan_execute");
  if (roles) doc.roles = roles;
  const { v2, prompts, order, lanes } = makeV2(fake);
  const msgs = {
    msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
    msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: `[FL-ORCHESTRATE v1\nop=run\nargs=${write ? "--write " : ""}fix the payment handler\n]` }] },
  };
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: msgs[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config, mcpConfig: {},
    assessment: { assess: async () => ({ ok: true, doc, diagnostics: {} }) },
    capabilitySnapshot: snapshot(families), now: () => Date.now(), log: () => {},
  });
  const out = await mgr.start({ sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" }, { op: "start" });
  const run = [...mgr.runs.values()].at(-1);
  return { out: typeof out === "string" ? out : JSON.stringify(out), run, prompts, order, lanes, mgr };
}
const byRole = (run, role) => run.stages.find((s) => s.role === role);

ok(ALLOWED.roles.includes("security-reviewer") && ROLE_AGENTS["security-reviewer"] === ROLE_AGENTS.reviewer, "security-reviewer is an allowed stage role on the reviewer's read-only agent");

// ---- beside, not instead ----
{
  const { run, order, out } = await runWith();
  const general = byRole(run, "reviewer");
  const security = byRole(run, "security-reviewer");
  ok(general && security && ids(run) === "s1:planner,s2:implementer,fl-tester-1:tester,fl-reviewer-1:reviewer,fl-security-reviewer-1:security-reviewer",
    "a security-reviewer in roles[] is a stage in addition to the general reviewer, after it", ids(run));
  ok(security?.depends_on.includes(general?.id) && security?.depends_on.includes("s2"), "the security-reviewer waits for the implementer and for the general reviewer", `${security?.depends_on}`);
  ok(general?.status === "passed" && security?.status === "passed" && run.state === "done" && order.join() === "planner,implementer,tester,reviewer,security-reviewer",
    "both reviewers run and pass, and the run is done", `${run.state} ${order.join()}`);
  ok(/added security-reviewer \(fl-security-reviewer-1\): money_flow: payments touched/.test(out), "the report lists the added role with its reason", out);
  ok(run.paidDispatches === 0 && security?.model_tier === "free" && (security?.band ?? "free") === "free" && security?.priceClass !== "premium", "the security-reviewer starts in the free band and nothing paid was dispatched");
  ok(security?.requiredReview === true && security?.agent === "fl-reviewer", "it must have read every changed file, like the general reviewer");
}
{
  const { run, order } = await runWith({ roles: [] });
  ok(!byRole(run, "security-reviewer") && order.join() === "planner,implementer,tester,reviewer", "without it in roles[] the run has the general reviewer only");
}
{
  const { run, out } = await runWith({ write: false });
  ok(!byRole(run, "security-reviewer") && /security-reviewer: read-only run/.test(out), "a read-only run has no diff to review: the role is skipped with that reason", out);
}

// ---- the focused handoff ----
{
  const { prompts } = await runWith();
  const sec = prompts.find((p) => p.role === "security-reviewer")?.text ?? "";
  const general = prompts.find((p) => p.role === "reviewer")?.text ?? "";
  ok(["authorization", "injection", "secrets", "money"].every((word) => sec.includes(word)), "the security handoff names authorization, injection, secrets and money");
  ok(/file:line in the diff/.test(sec) && /authz, injection, secrets, money/.test(sec), "it asks for findings with file:line in the diff and their class");
  ok(sec.includes("\"src/a.js\"") && /Read every changed file/.test(sec), "it lists the changed files to read");
  ok(!/security-reviewer, a second reviewer/.test(general) && !/injection/.test(general), "the general reviewer's handoff is not the security one");
  ok(!sec.includes("GENERAL-REVIEW-VERDICT") && !sec.includes("GENERAL-WARNING-TEXT"), "the security-reviewer does not see the general reviewer's verdict or findings");
  ok(sec.includes("ACCEPT-CRITERION"), "it still sees the plan's acceptance");
}

// ---- both must pass ----
{
  const { run, order, prompts } = await runWith({ security: [SECURITY_CRITICAL, SECURITY_OK] });
  ok(order.join() === "planner,implementer,tester,reviewer,security-reviewer,revision,tester,reviewer,security-reviewer", "a critical security finding sends the implementer a revision and both reviewers run again", order.join());
  ok(/does not check the owner before deleting/.test(prompts.find((p) => p.revision)?.text ?? ""), "the revision carries the security finding");
  ok(run.state === "done", "the run is done once both pass on the revised change", run.state);
}
{
  const { run, order } = await runWith({ general: [GENERAL_CRITICAL, GENERAL_OK] });
  ok(order.join() === "planner,implementer,tester,reviewer,revision,tester,reviewer,security-reviewer" && run.state === "done",
    "a critical finding of the general reviewer still blocks, and the security review follows the revised change", `${run.state} ${order.join()}`);
}
{
  const blocked = (id) => base(id, { status: "blocked", summary: "cannot judge the payment flow" });
  const { run, order } = await runWith({ security: [blocked] });
  ok(run.state !== "done" && byRole(run, "reviewer").status === "passed" && byRole(run, "security-reviewer").status === "failed" && !order.includes("revision"),
    "a security review that could not pass keeps the run from finishing even though the general review passed", `${run.state} ${byRole(run, "security-reviewer")?.status}`);
}
{
  const { run, order } = await runWith({ security: [SECURITY_CRITICAL] });
  const revisions = order.filter((a) => a === "revision").length;
  ok(run.state !== "done" && revisions >= 1 && revisions <= 2, "a security finding that is never fixed is revised within the existing limits and the run does not finish as done", `${run.state} ${order.join()}`);
}

// ---- independence applies to each reviewer against the author ----
const STRICT = { ...CONFIG, generation: { ...CONFIG.generation, escalation: { mode: "never", independence: "strict", strictRiskAtLeast: 1 } } };
{
  const { run } = await runWith({ config: STRICT });
  const general = byRole(run, "reviewer");
  const security = byRole(run, "security-reviewer");
  ok(general.status === "passed" && security.status === "passed" && general.independence?.outcome === "independent" && security.independence?.outcome === "independent",
    "under strict independence each reviewer is checked against the author and both are independent", `${general.independence?.outcome} ${security.independence?.outcome}`);
  ok(general.lane === security.lane && general.lane === "review", "the two reviewers may share a model", `${general.lane} ${security.lane}`);
}
{
  const config = { ...STRICT, generation: { ...STRICT.generation, roleRoutes: { "security-reviewer": { free: [{ lane: "code" }] } } } };
  const { run, order } = await runWith({ config });
  const general = byRole(run, "reviewer");
  const security = byRole(run, "security-reviewer");
  ok(general.status === "passed" && general.independence?.outcome === "independent", "the general reviewer on its own route is independent of the author");
  ok(security.status !== "passed" && security.independence?.outcome === "needs_other_band" && !order.includes("security-reviewer"),
    "a security-reviewer routed to the author's model family is refused under strict independence and does not run", `${security.status} ${security.independence?.outcome} ${order.join()}`);
  ok(run.state !== "done", "and the run does not finish without it", run.state);
}

if (failed) { console.error(`${failed} check(s) failed`); process.exit(1); }
console.log("security-reviewer beside general: all checks passed");
