// fl-orchestrate tests: the qa-explorer stage with the browser, fail-closed (07-roles R-3). Offline: the OpenCode config is a
// fixture and the browser is a fake tool call in a fake child session; no real browser is started.
import { assessmentDocument } from "./assessment-fixture.js";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunManager } from "../runner.js";
import { rulesetFor } from "../child-run.js";
import { stageContractRule } from "../handoffs.js";
import { ROLE_AGENTS } from "../roles.js";
import { ALLOWED, validateStageResult } from "../contracts.js";
import { MANAGED_AGENTS } from "../default-config.js";
import { detectBrowserMcp, readOpencodeMcp } from "../browser-mcp.js";

let failed = 0;
const ok = (cond, name, extra = "") => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}${extra ? `\n  ${extra}` : ""}`); }
};

const WORKTREE = mkdtempSync(join(tmpdir(), "fl-qa-explorer-"));
process.on("exit", () => rmSync(WORKTREE, { recursive: true, force: true }));
mkdirSync(join(WORKTREE, "src"));
writeFileSync(join(WORKTREE, "src", "a.js"), "fixture");

const card = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 131072, outputTokens: 8192, ...extra });
const SNAPSHOT = {
  schemaVersion: 1, gatewayOrigin: "free-llm-gateway", generatedAt: new Date().toISOString(),
  lanes: { plan: card({ contextTokens: 16384, outputTokens: 4096 }), code: card(), review: card({ contextTokens: 16384, outputTokens: 4096 }) },
};
const CONFIG = {
  schemaVersion: 1, enabled: true, policy: "free_first", writePaths: ["src/a.js"],
  assessment: { url: "http://127.0.0.1:4000/v1/task-assessment", tokenEnv: "FL_ASSESSMENT_TOKEN", mode: "heuristic" },
  generation: { planCritic: { enabled: false }, providerId: "free-llm", lanes: { plan: "plan", code: "code", review: "review" }, capabilityMaxAgeSec: 86400 },
  limits: { stageTimeoutMs: 4000, parallelReadStages: 2 },
};
const BROWSER = { "pw-browser": { type: "local", command: ["npx", "@playwright/mcp@latest"] }, docs: { type: "remote", url: "https://docs.example.invalid/mcp" } };

const reply = (body) => ({ info: { parentID: "msg_child_user" }, parts: [{ type: "text", text: JSON.stringify(body) }] });
const base = (id, extra) => ({ stageId: id, status: "pass", summary: "done", evidence: [{ kind: "file", ref: "src/a.js", observation: "read" }], unverified: [], ...extra });
const results = {
  planner: (id) => base(id, { scope: ["src/"], steps: ["step one"], acceptance: ["CASE-ONE: the page shows the title", "CASE-TWO: the form saves"] }),
  implementer: (id) => base(id, { summary: "IMPL-RESULT-TEXT", changedPaths: ["src/a.js"] }),
  reviewer: (id) => base(id, { findings: [] }),
  tester: (id) => ({ stageId: id, status: "pass", summary: "checked", tests: [{ command: "node --test", status: "passed", exitCode: 0 }] }),
};
const PASSED_WALK = (id) => base(id, { summary: "2 of 2 cases passed", evidence: [{ kind: "test", ref: "case CASE-ONE", observation: "passed: opened /, title shown" }, { kind: "test", ref: "case CASE-TWO", observation: "passed: saved" }] });
const FAILED_CASE = (id) => base(id, { status: "changes", summary: "1 case failed", findings: [{ severity: "critical", message: "CASE-TWO failed: save button gives no response; steps: open /form, fill name, click save", file: "src/a.js" }] });

// `qa`: the qa-explorer's answers in order (the last one repeats). `qaBrowser: false`: its session holds no browser call.
function makeV2({ qa = [PASSED_WALK], qaBrowser = true } = {}) {
  let seq = 0;
  const sessionAgent = new Map();
  const prompts = [];
  const order = [];
  let qaCalls = 0;
  const v2 = {
    app: { agents: async () => ["fl-planner", "fl-implementer", "fl-reviewer", "fl-test-designer", "fl-qa-explorer", "explore"].map((name) => ({ name, permission: [] })) },
    session: {
      create: async (args) => { const id = `ses_${++seq}`; sessionAgent.set(id, args.agent); return { id }; },
      prompt: async (args) => {
        const text = args.parts[0].text;
        const revision = /STAGE REVISION/.test(text);
        const stage = revision ? text.match(/stageId "([^"]+)"/)?.[1] : text.match(/stage: ([^ ]+)/)?.[1] ?? "?";
        const agent = sessionAgent.get(args.sessionID) ?? args.agent;
        const role = revision ? "implementer" : text.match(/role: ([a-z-]+)/)?.[1] ?? "?";
        prompts.push({ stage, role, agent, text, revision });
        order.push(revision ? "revision" : role);
        if (role === "qa-explorer") return reply(qa[Math.min(qaCalls++, qa.length - 1)](stage));
        return reply((results[role] ?? results.planner)(stage));
      },
      messages: async ({ sessionID }) => [{
        info: { role: "assistant", sessionID },
        parts: [
          { tool: "bash", state: { status: "completed", input: { command: "node --test" }, metadata: { exit: 0 } } },
          { tool: "read", state: { status: "completed", input: { filePath: join(WORKTREE, "src", "a.js") } } },
          ...(sessionAgent.get(sessionID) === "fl-qa-explorer" && qaBrowser ? [{ tool: "pw-browser_browser_navigate", state: { status: "completed", input: { url: "http://localhost:5173/" } } }] : []),
        ].map((part) => ({ type: "tool", sessionID, ...part })),
      }],
      diff: async () => [{ file: "src/a.js" }],
      abort: async () => true,
    },
  };
  return { v2, prompts, order };
}

const stage = (id, role, depends_on = []) => ({ id, role, depends_on, purpose: `${role} purpose`, recommended_lane: role === "implementer" ? "code" : "plan", model_tier: "free" });
const PLAN_AND_WRITE = [stage("s1", "planner"), stage("s2", "implementer", ["s1"])];
const QA = [{ role: "qa-explorer", reason: "ui path touched" }];
const ids = (run) => run.order.map((id) => `${id}:${run.stages.find((s) => s.id === id).role}`).join(",");

async function runWith({ roles = QA, mcp = BROWSER, write = true, config = CONFIG, ...fake } = {}) {
  const doc = assessmentDocument(PLAN_AND_WRITE, "plan_execute");
  doc.roles = roles;
  const { v2, prompts, order } = makeV2(fake);
  const msgs = {
    msg_asst: { info: { id: "msg_asst", parentID: "msg_user" }, parts: [] },
    msg_user: { info: { id: "msg_user" }, parts: [{ type: "text", text: `[FL-ORCHESTRATE v1\nop=run\nargs=${write ? "--write " : ""}fix the form\n]` }] },
  };
  const mgr = new RunManager({
    store: false,
    client: { session: { message: async ({ path }) => ({ data: msgs[path.messageID] ?? null }) }, app: { log: async () => ({ data: null }) } },
    v2client: v2, directory: WORKTREE, worktree: WORKTREE, config, mcpConfig: mcp,
    assessment: { assess: async () => ({ ok: true, doc, diagnostics: {} }) },
    capabilitySnapshot: SNAPSHOT, now: () => Date.now(), log: () => {},
  });
  const out = await mgr.start({ sessionID: "ses_root", messageID: "msg_asst", agent: "fl-coordinator" }, { op: "start" });
  const run = [...mgr.runs.values()].at(-1);
  return { out: typeof out === "string" ? out : JSON.stringify(out), run, prompts, order, mgr };
}

// ---- finding the browser in the OpenCode config ----
ok(detectBrowserMcp(BROWSER)?.server === "pw-browser", "a local MCP server whose command names a browser tool is the browser");
ok(detectBrowserMcp({ x: { type: "local", command: ["npx", "chrome-devtools-mcp"] } })?.server === "x", "a browser tool named only in the command is found");
ok(detectBrowserMcp({ "pw-browser": { ...BROWSER["pw-browser"], enabled: false } }) === null, "a disabled browser server is not a browser");
ok(detectBrowserMcp({ docs: BROWSER.docs, files: { type: "local", command: ["fs-server"] } }) === null, "servers that are not browsers give no browser");
ok(detectBrowserMcp({ broken: { type: "local" } }) === null && detectBrowserMcp(null) === null && detectBrowserMcp([]) === null && detectBrowserMcp({ a: 7 }) === null, "a malformed mcp section is no browser");

{
  const project = mkdtempSync(join(tmpdir(), "fl-qa-project-"));
  const home = mkdtempSync(join(tmpdir(), "fl-qa-home-"));
  try {
    mkdirSync(join(home, ".config", "opencode"), { recursive: true });
    writeFileSync(join(home, ".config", "opencode", "opencode.json"), JSON.stringify({ mcp: { globalone: { type: "local", command: ["puppeteer-mcp"] } } }));
    ok(detectBrowserMcp(readOpencodeMcp({ directory: project, home }))?.server === "globalone", "the global OpenCode config is read for a browser server");
    writeFileSync(join(project, "opencode.jsonc"), `{\n  // the project's own servers\n  "mcp": { "pw-browser": { "type": "local", "command": ["npx", "@playwright/mcp"], }, },\n}\n`);
    const merged = readOpencodeMcp({ directory: project, home });
    ok(Object.keys(merged).sort().join() === "globalone,pw-browser", "the project's opencode.jsonc (comments, trailing commas) adds to the global servers", Object.keys(merged).join());
    writeFileSync(join(project, "opencode.jsonc"), "{ not json");
    ok(detectBrowserMcp(readOpencodeMcp({ directory: project, home }))?.server === "globalone", "an unreadable project config is skipped, not fatal");
  } finally { rmSync(project, { recursive: true, force: true }); rmSync(home, { recursive: true, force: true }); }
}

// ---- fail-closed: no browser, no stage ----
{
  const { run, out, order } = await runWith({ mcp: { docs: BROWSER.docs } });
  ok(!run.stages.some((s) => s.role === "qa-explorer") && !order.includes("qa-explorer"), "without a browser MCP the qa-explorer stage is not started", ids(run));
  ok(/qa-explorer skipped: no browser/.test(out), "the report says qa-explorer skipped: no browser", out);
  ok(run.state === "done" && order.join() === "planner,implementer,tester,reviewer", "the rest of the run is unchanged without the qa-explorer", `${run.state} ${order.join()}`);
}
{
  const { run, out } = await runWith({ mcp: {} , write: true, roles: [...QA, { role: "ui-reviewer", reason: "ui" }] });
  ok(/role ui-reviewer not run by the plugin yet/.test(out) && !run.stages.some((s) => s.role === "ui-reviewer"), "the ui-reviewer stays not run by the plugin");
}

// ---- with a browser ----
{
  const { run, out, order } = await runWith();
  const qa = run.stages.find((s) => s.role === "qa-explorer");
  ok(qa && ids(run) === "s1:planner,s2:implementer,fl-tester-1:tester,fl-reviewer-1:reviewer,fl-qa-explorer-1:qa-explorer", "with a browser MCP the qa-explorer is a stage after the checks and the reviewer", ids(run));
  ok(qa?.agent === ROLE_AGENTS["qa-explorer"] && qa?.status === "passed" && qa?.browserServer === "pw-browser", "it runs on its own agent, passes, and names the browser server", `${qa?.agent} ${qa?.status} ${qa?.browserServer}`);
  ok(run.paidDispatches === 0 && qa?.model_tier === "free" && (qa?.band ?? "free") === "free" && qa?.priceClass !== "premium", "it starts in the free band and nothing paid was dispatched", `${run.paidDispatches} ${qa?.band} ${qa?.priceClass}`);
  ok(run.state === "done" && order.at(-1) === "qa-explorer", "a run whose cases all passed is done", `${run.state} ${order.join()}`);
  ok(/added qa-explorer \(fl-qa-explorer-1\): ui path touched/.test(out) && !/qa-explorer skipped/.test(out), "the report lists the added qa-explorer with its reason", out);
}
{
  const { run, out } = await runWith({ write: false });
  ok(!run.stages.some((s) => s.role === "qa-explorer") && /qa-explorer skipped: read-only run/.test(out), "a read-only run has no change to walk: the qa-explorer is skipped with that reason", out);
}

// ---- the contract: only the qa-explorer may open a browser ----
{
  const config = { ...CONFIG, generation: { ...CONFIG.generation, stageSkills: { reviewer: ["review-skill"], "qa-explorer": ["qa-skill"] } } };
  const { prompts } = await runWith({ config });
  const qaText = prompts.find((p) => p.role === "qa-explorer")?.text ?? "";
  const reviewerText = prompts.find((p) => p.role === "reviewer")?.text ?? "";
  ok(/MCP server "pw-browser"/.test(qaText) && !/skip skill steps that start servers or open browsers/.test(qaText), "the qa-explorer contract allows the browser through the detected server and not the others");
  ok(/do not start servers/.test(qaText) && /never write|read code/.test(qaText), "the qa-explorer contract still forbids starting servers and writing");
  ok(/skip skill steps that start servers or open browsers/.test(reviewerText) && !/pw-browser/.test(reviewerText), "the reviewer keeps the rule that forbids starting servers and opening browsers");
  ok(/skip skill steps that start servers or open browsers/.test(stageContractRule(true)) && /skip skill steps that start servers or open browsers/.test(stageContractRule(false)), "the stage contract forbids browsers by default, write run or read-only");
  ok(!/skip skill steps that start servers or open browsers/.test(stageContractRule(false, "pw-browser")) && /pw-browser/.test(stageContractRule(false, "pw-browser")), "the stage contract names the browser server when one is given");
}
{
  const { prompts } = await runWith();
  const qaText = prompts.find((p) => p.role === "qa-explorer")?.text ?? "";
  ok(qaText.includes("CASE-ONE") && qaText.includes("CASE-TWO"), "the qa-explorer gets the plan's acceptance cases to walk");
  ok(!qaText.includes("IMPL-RESULT-TEXT") && !qaText.includes("s2 [implementer]") && !/reviewer pass/.test(qaText), "the qa-explorer never sees the author's or the reviewer's conclusions");
  ok(qaText.includes("src/a.js") && /console errors/.test(qaText) && /4xx\/5xx/.test(qaText), "it is told the changed file names and to report console errors and 4xx/5xx");
}
{
  const write = rulesetFor("qa-explorer", "write").map((r) => `${r.permission}:${r.action}:${r.pattern}`);
  ok(write.includes("edit:deny:*") && write.includes("bash:deny:*") && !write.some((r) => r.startsWith("edit:allow")), "even in a write run the qa-explorer may not edit or run a shell", write.join(" "));
  const agent = MANAGED_AGENTS["fl-qa-explorer"];
  ok(agent?.permission?.edit === "deny" && agent?.permission?.bash === "deny" && agent?.tools?.bash === false && agent?.tools?.edit === false && !Object.hasOwn(agent.tools, "*"),
    "the managed qa-explorer agent denies edit and shell and leaves the MCP browser tools open");
  ok(ALLOWED.roles.includes("qa-explorer"), "qa-explorer is an allowed stage role");
}

// ---- a failed case is a blocking finding that goes back to the implementer ----
{
  const { run, order, prompts } = await runWith({ qa: [FAILED_CASE, PASSED_WALK] });
  ok(order.join() === "planner,implementer,tester,reviewer,qa-explorer,revision,tester,reviewer,qa-explorer", "a failed acceptance case sends the implementer a revision, then the checks, the review and the walk run again", order.join());
  const revision = prompts.find((p) => p.revision)?.text ?? "";
  ok(/CASE-TWO failed: save button gives no response/.test(revision) && /click save/.test(revision), "the revision carries the failed case and its reproduction steps", revision.slice(0, 400));
  ok(run.state === "done" && run.stages.find((s) => s.role === "qa-explorer").status === "passed", "the run is done once the revised change passes the walk", run.state);
}
{
  const critical4xx = (id) => base(id, { status: "pass", summary: "all cases passed but a file is missing", findings: [{ severity: "critical", message: "GET /src/missing.js returned 404 (own file)", file: "src/a.js" }] });
  const { order, prompts } = await runWith({ qa: [critical4xx, PASSED_WALK] });
  ok(order.includes("revision") && /404 \(own file\)/.test(prompts.find((p) => p.revision)?.text ?? ""), "a 404 for the project's own file is blocking even when every case passed");
}
{
  const consoleError = (id) => base(id, { findings: [{ severity: "warning", message: "console error: favicon warning" }] });
  const { run, order } = await runWith({ qa: [consoleError] });
  ok(run.state === "done" && !order.includes("revision"), "a console error alone is an improvement, not a blocker");
}
{
  const { run, order } = await runWith({ qa: [FAILED_CASE] });
  const revisions = order.filter((a) => a === "revision").length;
  ok(run.state !== "done" && revisions >= 1 && revisions <= 2, "a case that keeps failing is revised within the existing limits and the run does not finish as done", `${run.state} revisions=${revisions} ${order.join()}`);
}

// ---- a walk nobody did is not trusted ----
{
  const { run, order } = await runWith({ qa: [FAILED_CASE], qaBrowser: false });
  const qa = run.stages.find((s) => s.role === "qa-explorer");
  ok(qa.status === "failed" && /no browser call through the MCP server "pw-browser"/.test(qa.errors.join("\n")), "a qa-explorer report with no browser call in its session fails the stage", `${qa.status} ${qa.errors}`);
  ok(!order.includes("revision") && run.state !== "done", "and its unverified finding is not sent to the implementer", `${run.state} ${order.join()}`);
}

// ---- an application that cannot be reached is a skip, not a failure ----
{
  const unreachable = (id) => ({ stageId: id, status: "skipped", summary: "nothing was served", skipReason: "opened http://localhost:5173/: connection refused", evidence: [], findings: [], unverified: ["CASE-ONE", "CASE-TWO"] });
  const { run, order, out } = await runWith({ qa: [unreachable], qaBrowser: false });
  const qa = run.stages.find((s) => s.role === "qa-explorer");
  ok(qa.status === "passed" && run.state === "done", "an unreachable application ends the qa-explorer as skipped and the run continues to done", `${qa.status} ${run.state}`);
  ok(/qa-explorer skipped: application not reachable \(opened http:\/\/localhost:5173\/: connection refused\)/.test(out), "the report says qa-explorer skipped: application not reachable, with what it tried", out);
  ok(!order.includes("revision") && qa.walkSkipped?.includes("connection refused"), "a skipped walk sends nothing back to the implementer");
}
{
  const ctx = (extra) => ({ stageId: "q", status: "skipped", summary: "s", skipReason: "tried the page", ...extra });
  ok(validateStageResult(ctx(), "q", "qa-explorer").ok, "the contract accepts status skipped with a skipReason for the qa-explorer");
  ok(!validateStageResult(ctx({ skipReason: undefined }), "q", "qa-explorer").ok, "status skipped without a skipReason is refused");
  ok(!validateStageResult(ctx({ findings: [{ severity: "critical", message: "x" }] }), "q", "qa-explorer").ok, "a skipped walk-through cannot carry a critical finding");
  ok(!validateStageResult(ctx(), "q", "reviewer").ok, "no other role may report status skipped");
}

if (failed) { console.error(`${failed} check(s) failed`); process.exit(1); }
console.log("qa-explorer: all checks passed");
