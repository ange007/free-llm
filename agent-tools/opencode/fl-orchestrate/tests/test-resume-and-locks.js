// fl-orchestrate tests: /fl-resume without an id or with an id prefix, the exact resume command in every report, the automatic
// resume of a run that only waited for the workspace write lock (limits.autoResumeOnFreeLock), and which paths leave the
// workspace write lock held (stage timeout with and without an acknowledged abort, run timeout, cancel, a thrown runner error,
// a crashed process). Real RunStore on disk, real git trees; each group has its own tree, so its own state folder.
// ONLY=locks runs just the stale-lock group; SOFT=1 prints failing checks instead of stopping at the first.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, utimesSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync, spawnSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { legacyConfig } from "./legacy-policy.js";
import { RunStore } from "../run-store.js";
import { canonicalDirectory, workspaceFingerprint } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";
import { validateConfig, mergeLimits, parseEnvelope, sameExecutionConfig } from "../contracts.js";
import { DEFAULT_OPTIONS, MANAGED_AGENTS, MANAGED_COMMANDS } from "../default-config.js";

const root = mkdtempSync(join(tmpdir(), "tmp-resume-locks-"));
const state = join(root, "state");
const managers = [];
let passed = 0;
function ok(cond, name) {
  if (!cond && process.env.SOFT) { console.log(`FAIL - ${name}`); return; } // SOFT=1: report every failing check (used to measure the old behaviour)
  assert.ok(cond, name); passed++; console.log(`ok - ${name}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, what, ms = 8000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (await fn()) return; await sleep(25); }
  assert.fail(`timed out waiting for: ${what}`);
}
const deadPid = (() => {
  const r = spawnSync(process.execPath, ["-e", "process.stdout.write(String(process.pid))"], { encoding: "utf8" });
  const pid = Number(r.stdout);
  assert.throws(() => process.kill(pid, 0), "the helper process is gone");
  return pid;
})();

let treeSeq = 0;
function mkTree() {
  const dir = join(root, `tree${++treeSeq}`);
  mkdirSync(dir);
  execFileSync("git", ["init", dir], { stdio: "ignore" });
  writeFileSync(join(dir, "README.md"), "fixture");
  return dir;
}

const msgs = new Map();
let mid = 0;
function say(sessionID, text) {
  const n = ++mid;
  msgs.set(`a${n}`, { info: { parentID: `u${n}` } });
  msgs.set(`u${n}`, { parts: [{ type: "text", text }] });
  return { sessionID, messageID: `a${n}`, agent: "fl-coordinator" };
}
// A plain (envelope-less) message typed by the fl-coordinator user: parsed as a run only when the message names the agent.
function sayPlain(sessionID, text) {
  const n = ++mid;
  msgs.set(`a${n}`, { info: { parentID: `u${n}` } });
  msgs.set(`u${n}`, { info: { agent: "fl-coordinator" }, parts: [{ type: "text", text }] });
  return { sessionID, messageID: `a${n}`, agent: "fl-coordinator" };
}
const runText = (write = true) => `[FL-ORCHESTRATE v1\nop=run\nargs=${write ? "--write " : ""}change the file\n]`;
const resumeText = (args = "") => `[FL-ORCHESTRATE v1\nop=resume\nrun=${args}\n]`;
const start = (m, chat, write = true) => m.start(say(chat, runText(write)), { op: "start" });
const resume = (m, chat, args = "") => m.resume(say(chat, resumeText(args)), { op: "resume", runId: "" });

const lanes = ["plan", "code", "review"];
const BASE = { ...DEFAULT_OPTIONS, generation: { providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review" } } };
const SNAP = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(), lanes: Object.fromEntries(lanes.map((id) => [id, { priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096 }])) };
let child = 0;
let fileSeq = 0;
// One RunManager over `tree` (its own RunStore in the shared state folder). hold(input) delays a child prompt.
function make({ tree, write = true, hold, limits = {}, abortResult = true, confirm = true, cfg = BASE, snap = SNAP, tier = "free", now, extra } = {}) {
  const workspace = canonicalDirectory(tree);
  const store = new RunStore({ root: state, workspace, directory: tree });
  const created = [];
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async (input) => { created.push(input); return { id: `child-${++child}` }; },
    prompt: async (input) => {
      await hold?.(input);
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }] };
      if (input.agent === "fl-implementer") {
        mkdirSync(join(tree, "dir"), { recursive: true });
        writeFileSync(join(tree, "dir", "file.js"), `export const value = ${++fileSeq};\n`);
        result.changedPaths = ["dir/file.js"];
      } else if (id.startsWith("fl-tester")) result.tests = [{ command: "node --check test.js", status: "passed", exitCode: 0 }];
      else if (input.agent === "fl-planner") Object.assign(result, { scope: ["project"], steps: ["inspect"], acceptance: ["verified"] });
      return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [
      { type: "tool", sessionID, tool: "bash", state: { status: "completed", input: { command: "node --check test.js" }, metadata: { exit: 0 } } },
      { type: "tool", sessionID, tool: "read", state: { status: "completed", input: { filePath: join(tree, "dir", "file.js") } } },
    ] }],
    diff: async () => [{ file: "dir/file.js" }],
    abort: async () => abortResult,
    confirmStopped: async () => (typeof confirm === "function" ? confirm() : confirm),
  } };
  const stageRole = write ? "implementer" : "planner";
  const manager = new RunManager({
    store, directory: tree, worktree: tree, capabilitySnapshot: snap, ...(now ? { now } : {}), ...(extra ?? {}),
    config: legacyConfig({ ...cfg, limits: { ...(cfg.limits ?? {}), ...limits } }, [{ role: stageRole, model_tier: tier }]),
    client: { session: { message: async ({ path }) => ({ data: msgs.get(path.messageID) }) } },
    v2client: v2,
    assessment: { assess: async () => ({ ok: true, doc: assessmentDocument([{ id: "s1", role: stageRole, purpose: "change", recommended_lane: write ? "code" : "plan", model_tier: tier }]) }) },
  });
  managers.push(manager);
  return { manager, store, created, workspace, tree };
}
const records = (h) => h.store.load();
const recordOf = (h, runId) => records(h).find((r) => r.runId === runId);
const hang = () => new Promise(() => {});
const lockOwner = (h) => h.store.owner("mutation", h.workspace);
const problemCodes = (h) => (h.manager.problems?.list({ limit: 100 }) ?? []).map((e) => `${e.kind}/${e.code}`);
const gateOf = () => { let open; const gate = new Promise((r) => { open = r; }); return { gate, open }; };
// A lock owned by a process that no longer exists (a crashed plugin).
function leakDeadLock(h, ownerRunId) {
  const token = h.store.acquire("mutation", h.workspace, ownerRunId);
  const file = join(token.path, "owner.json");
  const meta = JSON.parse(readFileSync(file, "utf8"));
  writeFileSync(file, JSON.stringify({ ...meta, pid: deadPid }));
  return token;
}
// The waiting managers use a short stageTimeoutMs to end blocked quickly; the manager that resumes them has other limits, and a saved run is
// bound to the settings it was planned under. Production has one manager per workspace, so the saved settings are aligned here.
function align(from, runId, to) {
  const run = [...from.manager.runs.values()].find((r) => r.runId === runId);
  run.executionConfig = to.manager._executionConfig();
  from.manager._persist(run);
}
const BUSY = { stageTimeoutMs: 250, autoResumeOnFreeLock: false };

try {
  if (process.env.ONLY !== "locks") {
    // ---- config ---------------------------------------------------------------------------------------------------------
    {
      ok(mergeLimits({}).autoResumeOnFreeLock === true, "limits.autoResumeOnFreeLock defaults to true");
      ok(mergeLimits({ limits: { autoResumeOnFreeLock: false } }).autoResumeOnFreeLock === false, "limits.autoResumeOnFreeLock: false is kept");
      const v = (limits) => validateConfig({ ...DEFAULT_OPTIONS, limits }).ok;
      ok(v({ autoResumeOnFreeLock: false }) && v({ autoResumeOnFreeLock: true }) && !v({ autoResumeOnFreeLock: "yes" }) && !v({ autoResumeOnFreeLock: 1 }), "limits.autoResumeOnFreeLock must be a boolean");
      ok(/\/fl-resume` alone|\/fl-resume alone/.test(MANAGED_COMMANDS["fl-resume"].description) && /prefix of at least 6/.test(MANAGED_COMMANDS["fl-resume"].description), "the /fl-resume description explains the bare command and the prefix");
      ok(/line that starts with `\/fl-resume`/.test(MANAGED_AGENTS["fl-coordinator"].prompt), "the coordinator prompt says to relay the exact /fl-resume line");
      const bare = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=\n]");
      const noId = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=approve abcdefgh12\n]");
      const full = parseEnvelope("[FL-ORCHESTRATE v1\nop=resume\nrun=fl-1 approve abcdefgh12\n]");
      ok(bare.noRunId && !bare.decision && noId.noRunId && noId.decisionWithoutId === "approve" && !noId.decision && full.runId === "fl-1" && full.decision?.action === "approve",
        "envelope: no id, approve without id (not a decision), approve with id (a decision)");
    }

    // ---- /fl-resume target: none, one, many, prefix, consent -----------------------------------------------------------
    {
      const tree = mkTree();
      const foreign = make({ tree });
      const foreignLock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const r = make({ tree, limits: BUSY });
      const none = await resume(r.manager, "c0");
      ok(none.metadata.code === "NO_RESUMABLE_RUN" && /no run in this workspace can be resumed/.test(none.output), "/fl-resume with no run: says there is nothing to resume");

      const first = await start(r.manager, "c1");
      const id1 = first.metadata.runId;
      ok(first.metadata.state === "blocked" && recordOf(r, id1).workspaceBusy === true, "a write run behind a held write lock ends blocked with workspaceBusy");
      ok(first.output.split("\n").includes(`/fl-resume ${id1}`), "the blocked report carries the exact line /fl-resume <full runId>");

      const solo = await resume(r.manager, "c1");
      ok(solo.metadata.runId === id1 && solo.output.includes("/fl-resume " + id1), "/fl-resume without an id resumes the only resumable run of this chat");
      const other = await resume(r.manager, "c9");
      ok(other.metadata.code === "NO_RESUMABLE_RUN" && /1 resumable run of other chats/.test(other.output) && /use \/fl-resume <run-id> in that chat/.test(other.output) && !other.output.includes(id1), "the only resumable run belongs to another chat: it is only counted (no id, no list), nothing is resumed from here");

      const second = await start(r.manager, "c2");
      const id2 = second.metadata.runId;
      const third = await start(r.manager, "c1"); // a second blocked run in c1
      const list = await resume(r.manager, "c1");
      const lines = list.output.split("\n");
      ok(list.metadata.code === "SEVERAL_RESUMABLE_RUNS" && lines.some((l) => l.startsWith("1. ")) && lines.some((l) => l.startsWith("2. ")) && lines.includes(`   /fl-resume ${id1}`) && lines.includes(`   /fl-resume ${third.metadata.runId}`)
        && /state blocked/.test(list.output) && /updated \d{4}-\d\d-\d\dT/.test(list.output) && /task: change the file/.test(list.output), "several runs of this chat: a numbered list with id, state, task, updated and the exact commands");
      ok(!list.output.includes(id2) && /1 resumable run of other chats/.test(list.output), "the list holds only runs of this chat; the run of another chat is a count");
      ok((await resume(r.manager, "c2")).metadata.runId === id2, "one resumable run in this chat (others elsewhere): that one is resumed");
      const many = await resume(r.manager, "c1");
      ok(many.metadata.code === "SEVERAL_RESUMABLE_RUNS" && many.output.includes(third.metadata.runId) && many.output.includes(id1), "two resumable runs in this chat: a list, nothing resumed");

      // ids: prefix, too short, unknown, ambiguous
      const short = await resume(r.manager, "c1", "fl-");
      ok(short.metadata.code === "OUT_OF_SCOPE" && /too short/.test(short.output), "an id prefix shorter than 6 characters is refused");
      const unknown = await resume(r.manager, "c1", "fl-zzzzzz-unknown");
      ok(unknown.metadata.code === "OUT_OF_SCOPE" && /unknown run id/.test(unknown.output), "an unknown id is refused");
      for (const suffix of ["a", "b"]) {
        const clone = { ...recordOf(r, id1), runId: `fl-amb001-${suffix}`, rootMessageID: `root-amb-${suffix}`, parentSessionID: `chat-amb-${suffix}` };
        r.store.save(r.manager._runKey(clone), clone);
      }
      const ambiguous = await resume(r.manager, "c1", "fl-amb001");
      ok(ambiguous.metadata.code === "AMBIGUOUS_RUN_ID" && ambiguous.output.includes("fl-amb001-a") && ambiguous.output.includes("fl-amb001-b"), "an ambiguous prefix lists the matches and resumes nothing");
      foreign.store.release(foreignLock);
      const byPrefix = await resume(r.manager, "c2", id2.slice(0, 8));
      ok(byPrefix.metadata.runId === id2 && byPrefix.metadata.state === "done", "a unique id prefix (>= 6 chars) resumes that run to the end");
      ok(recordOf(r, id2).state === "done", "the prefix-resumed run is done on disk");
    }

    // ---- consent still needs the id and the nonce -----------------------------------------------------------------------
    {
      const tree = mkTree();
      const cfg = { ...BASE, policy: "balanced", generation: { ...BASE.generation, lanes: { ...BASE.generation.lanes, paid: "paid" }, paidRoleLanes: { planner: "paid" } } };
      const snap = { ...SNAP, lanes: { ...SNAP.lanes, paid: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 32000, outputTokens: 4096 } } };
      const e = make({ tree, write: false, cfg, snap, tier: "premium_preferred" });
      const asked = await start(e.manager, "esc", false);
      const id = asked.metadata.runId;
      const stage = () => [...e.manager.runs.values()].find((run) => run.runId === id).stages[0];
      const nonce = stage().escalation?.nonce;
      ok(asked.metadata.state === "awaiting_escalation" && nonce, "a paid start waits for consent");
      const outLines = asked.output.split("\n").map((l) => l.trim());
      ok(outLines.includes(`/fl-resume ${id}`) && outLines.includes(`approve: /fl-resume ${id} approve ${nonce}`) && outLines.includes(`deny:    /fl-resume ${id} deny ${nonce}`), "the consent report has the plain resume line and the approve and deny lines");
      const noId = await resume(e.manager, "esc", `approve ${nonce}`);
      ok(noId.metadata.code === "OUT_OF_SCOPE" && /needs the run id/.test(noId.output) && stage().escalation?.nonce === nonce, "/fl-resume approve <nonce> without an id is refused and the request stays open");
      const denyNoId = await resume(e.manager, "esc", `deny ${nonce}`);
      ok(/needs the run id/.test(denyNoId.output) && stage().escalation?.nonce === nonce, "/fl-resume deny <nonce> without an id is refused and the request stays open");
      const prefixed = await resume(e.manager, "esc", `${id.slice(0, 8)} approve ${nonce}`);
      ok(/full run id/.test(prefixed.output) && stage().escalation?.nonce === nonce, "approve with an id prefix is refused: consent names the full id");
      const bareResume = await resume(e.manager, "esc");
      ok(bareResume.metadata.state === "awaiting_escalation" && stage().escalation?.nonce === nonce && bareResume.output.includes(`/fl-resume ${id} approve ${nonce}`), "a bare /fl-resume shows the open request again and approves nothing");
      ok(e.created.length === 0, "nothing paid was dispatched by any of these");
    }

    // ---- the continue block per state -----------------------------------------------------------------------------------
    {
      const h = make({ tree: mkTree() });
      const lines = (state, extra = {}) => h.manager._continueLines({ runId: "fl-x", state, stages: [], activeChildren: new Map(), ...extra });
      for (const [s, extra] of [["awaiting_answer", {}], ["awaiting_escalation", {}], ["interrupted", {}], ["blocked", { workspaceBusy: true }], ["failed", { _unconfirmed: ["c"] }]]) {
        ok(lines(s, extra)?.includes("/fl-resume fl-x"), `a ${s}${extra.workspaceBusy ? " (lock wait)" : extra._unconfirmed ? " with an unconfirmed child (recoverable)" : ""} report carries /fl-resume <full runId>`);
      }
      ok(lines("done") === null && lines("blocked") === null && lines("cancelled") === null, "finished runs and a plain blocked run get no resume line");
    }

    // ---- auto-resume ----------------------------------------------------------------------------------------------------
    {
      const tree = mkTree();
      const { gate, open } = gateOf();
      let entered; const inside = new Promise((r) => { entered = r; });
      const H = make({ tree, hold: async () => { entered(); await gate; }, limits: { stageTimeoutMs: 30000 } });
      const holding = start(H.manager, "h1");
      await inside;
      ok(lockOwner(H)?.owner && lockOwner(H).alive, "the holder run holds the workspace write lock");
      const B1 = make({ tree, limits: BUSY });
      const B2 = make({ tree, limits: BUSY });
      const b1 = await start(B1.manager, "b1");
      const b2 = await start(B2.manager, "b2");
      ok(b1.metadata.state === "blocked" && b2.metadata.state === "blocked", "two runs wait behind the holder and end blocked (workspaceBusy)");
      align(B1, b1.metadata.runId, H);
      align(B2, b2.metadata.runId, H);
      open();
      const held = await holding;
      ok(held.metadata.state === "done", "the holder finishes");
      await until(() => [b1, b2].every((b) => recordOf(H, b.metadata.runId)?.state === "done"), "both lock-waiting runs auto-resumed and done");
      const r1 = recordOf(H, b1.metadata.runId);
      const r2 = recordOf(H, b2.metadata.runId);
      ok(r1.updatedAt <= r2.updatedAt && r1.diagnostics.some((d) => /^auto-resumed: the workspace write lock is free again/.test(d)) && r2.diagnostics.some((d) => /^auto-resumed/.test(d)), "the oldest waiting run went first, each with an auto-resumed diagnostic line");
      ok(problemCodes(H).includes("lock/AUTO_RESUMED"), "the problems journal has lock/AUTO_RESUMED");
      ok(!lockOwner(H), "the write lock is free at the end");

      // opt-out
      const tree2 = mkTree();
      const g2 = gateOf();
      let in2; const inside2 = new Promise((r) => { in2 = r; });
      const H2 = make({ tree: tree2, hold: async () => { in2(); await g2.gate; }, limits: { stageTimeoutMs: 30000, autoResumeOnFreeLock: false } });
      const holding2 = start(H2.manager, "h1");
      await inside2;
      const W = make({ tree: tree2, limits: BUSY });
      const w = await start(W.manager, "w1");
      align(W, w.metadata.runId, H2);
      g2.open();
      await holding2;
      await sleep(1200);
      ok(recordOf(H2, w.metadata.runId).state === "blocked" && recordOf(H2, w.metadata.runId).workspaceBusy === true && !problemCodes(H2).includes("lock/AUTO_RESUMED"), "limits.autoResumeOnFreeLock=false: the waiting run stays blocked");
      const manual = await resume(H2.manager, "w1");
      ok(manual.metadata.state === "done", "... and the user's /fl-resume still resumes it");
    }
    {
      // who is NOT auto-resumed: answers, consent, cancelled, a plain block, a run being cancelled, a held lock
      const tree = mkTree();
      const h = make({ tree });
      const calls = [];
      h.manager.recover = async (runId) => { calls.push(runId); return { ok: true, state: "done" }; };
      const fake = (runId, state, startedAt, extra = {}) => {
        const run = { runId, workspace: h.workspace, parentSessionID: `chat-${runId}`, rootMessageID: `root-${runId}`, task: "t", mode: "write", state, stages: [], order: [], diagnostics: [], startedAt, updatedAt: Date.now(), activeChildren: new Map(), checkpointFingerprint: workspaceFingerprint(tree), ...extra };
        h.manager.runs.set(h.manager._runKey(run), run);
        return run;
      };
      fake("fl-ans", "awaiting_answer", 1, { workspaceBusy: false });
      fake("fl-esc", "awaiting_escalation", 2, { workspaceBusy: false });
      fake("fl-can", "cancelled", 3, { workspaceBusy: true });
      fake("fl-plain", "blocked", 4, { workspaceBusy: false });
      fake("fl-cancelling", "blocked", 5, { workspaceBusy: true, _cancelRequested: true });
      fake("fl-late", "blocked", 7, { workspaceBusy: true });
      fake("fl-early", "blocked", 6, { workspaceBusy: true });
      const lock = h.store.acquire("mutation", h.workspace, "someone-else");
      await h.manager._autoResumeLockWaiters("test");
      ok(calls.length === 0, "a held write lock: nothing is auto-resumed");
      h.store.release(lock);
      await h.manager._autoResumeLockWaiters("test");
      ok(JSON.stringify(calls) === JSON.stringify(["fl-early"]), `only the oldest run waiting for the lock alone is resumed, not answers/consent/cancelled/plain blocks (got ${JSON.stringify(calls)})`);
      h.manager.limits.autoResumeOnFreeLock = false;
      calls.length = 0;
      await h.manager._autoResumeLockWaiters("test");
      ok(calls.length === 0, "opt-out: nothing is auto-resumed");
    }
    {
      // startup: a fresh manager resumes the waiting run; a dead owner's lock is cleared first; a started write run on a changed tree is not
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "b1");
      ok(b.metadata.state === "blocked", "start-up scenario: a run is blocked on the lock");
      foreign.store.release(lock);
      const S = make({ tree });
      align(B, b.metadata.runId, S);
      await S.manager.startupRecovery();
      ok(recordOf(S, b.metadata.runId).state === "done" && recordOf(S, b.metadata.runId).diagnostics.some((d) => /^auto-resumed/.test(d)), "plugin start: the lock-waiting run is resumed when the lock is free");

      const lock2 = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer-2");
      const B2 = make({ tree, limits: BUSY });
      const b2 = await start(B2.manager, "b2");
      const file = join(lock2.path, "owner.json");
      writeFileSync(file, JSON.stringify({ ...JSON.parse(readFileSync(file, "utf8")), pid: deadPid }));
      const S2 = make({ tree });
      align(B2, b2.metadata.runId, S2);
      await S2.manager.startupRecovery();
      ok(recordOf(S2, b2.metadata.runId).state === "done" && problemCodes(S2).includes("lock/STALE_LOCK_CLEARED") && problemCodes(S2).includes("lock/AUTO_RESUMED"), "plugin start: a dead owner's lock is cleared (lock/STALE_LOCK_CLEARED) and the waiting run resumed");

      // write run that had started a stage: the changed tree is NOT adopted (the manual resume rule)
      const lock3 = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer-3");
      const B3 = make({ tree, limits: BUSY });
      const b3 = await start(B3.manager, "b3");
      const run3 = [...B3.manager.runs.values()].find((run) => run.runId === b3.metadata.runId);
      run3.stages[0].status = "passed";
      B3.manager._persist(run3);
      writeFileSync(join(tree, "README.md"), "changed by someone else");
      foreign.store.release(lock3);
      const S3 = make({ tree });
      align(B3, b3.metadata.runId, S3);
      await S3.manager.startupRecovery();
      const rec3 = recordOf(S3, b3.metadata.runId);
      ok(rec3.state === "blocked" && rec3.diagnostics.some((d) => /not resumed automatically: the workspace changed since this run was planned/.test(d)) && !lockOwner(S3), "a run that had started a stage on a tree that changed is left for the user (not auto-resumed)");
    }
    // ---- review fixes: what auto-resume must not redo, repeat, or write over ---------------------------------------------------
    {
      // 1a. the user already retried the task in the same chat: the older run is left alone (a manual /fl-resume stays possible)
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const older = await start(B.manager, "n1");
      const newer = await start(B.manager, "n1");
      ok(older.metadata.state === "blocked" && newer.metadata.state === "blocked", "a task retried in the same chat: both runs wait on the lock");
      foreign.store.release(lock);
      const S = make({ tree });
      align(B, older.metadata.runId, S);
      align(B, newer.metadata.runId, S);
      await S.manager.startupRecovery();
      const o = recordOf(S, older.metadata.runId);
      const n = recordOf(S, newer.metadata.runId);
      ok(n.state === "done" && o.state === "blocked" && o.workspaceBusy === true && !o.diagnostics.some((d) => /^auto-resumed/.test(d)), "the newer run of the chat is resumed, the older one is not redone");
      ok(o.diagnostics.some((d) => /not resumed automatically: a newer run of the same chat/.test(d)) && S.manager._continueLines(o).join("\n").includes(`/fl-resume ${o.runId}`) && /automatic resume is off for this run: a newer run/.test(S.manager._continueLines(o).join("\n")), "the older run says why (diagnostic and report) and still carries the /fl-resume line");
    }
    {
      // 1b. a write run on a tree that changed since it was planned: left for the user; changes of the run before it are not "changed"
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "w1");
      writeFileSync(join(tree, "README.md"), "edited by the user while the run waited");
      foreign.store.release(lock);
      const S = make({ tree });
      align(B, b.metadata.runId, S);
      await S.manager.startupRecovery();
      const rec = recordOf(S, b.metadata.runId);
      ok(rec.state === "blocked" && rec.workspaceBusy === true && rec.diagnostics.some((d) => /not resumed automatically: the workspace changed since this run was planned/.test(d)), "a write run whose tree changed since it was planned is not auto-resumed; the diagnostic says why");
      ok(/automatic resume is off for this run: the workspace changed/.test(S.manager._continueLines(rec).join("\n")), "the report line says why it was not resumed by itself");
      const manual = await resume(S.manager, "w1");
      ok(manual.metadata.state === "done", "... and the user's /fl-resume resumes it on the current tree");
    }
    {
      // 1c. a read-only run may still be auto-resumed on a changed tree
      const h = make({ tree: mkTree() });
      const calls = [];
      h.manager.recover = async (runId) => { calls.push(runId); return { ok: true, state: "done" }; };
      const run = { runId: "fl-readonly", workspace: h.workspace, parentSessionID: "chat-ro", rootMessageID: "root-ro", task: "t", mode: "read", state: "blocked", stages: [{ id: "s1", role: "planner", status: "pending" }], order: ["s1"], diagnostics: [],
        startedAt: 1, updatedAt: Date.now(), activeChildren: new Map(), workspaceBusy: true, checkpointFingerprint: "something-else" };
      h.manager.runs.set(h.manager._runKey(run), run);
      await h.manager._autoResumeLockWaiters("test");
      ok(JSON.stringify(calls) === '["fl-readonly"]', "a read-only run is auto-resumed although the tree differs from its plan-time fingerprint");
    }
    {
      // 2. a permanent refusal stops the attempts for good (also across plugin starts); the wait flag is cleared, one problems entry
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "p1");
      foreign.store.release(lock);
      const S = make({ tree, limits: { stageTimeoutMs: 123456 } }); // other settings than the run was planned under
      const failedBefore = (S.manager.problems.list({ limit: 100 }).find((e) => e.code === "RECOVER_FAILED" && /Routing\/settings changed/.test(e.message))?.count) ?? 0;
      let toasts = 0;
      S.manager.notify = () => { toasts++; };
      await S.manager.startupRecovery();
      const rec = recordOf(S, b.metadata.runId);
      ok(rec.state === "blocked" && rec.workspaceBusy === false && rec.autoResume?.tries === 1 && /Routing\/settings changed/.test(rec.autoResume.lastError) && Number.isFinite(rec.autoResume.at), "a settings change is a permanent refusal: the lock-wait flag is cleared and the attempt is saved on the run (autoResume {tries, lastError, at})");
      ok(toasts === 0 && !rec.diagnostics.some((d) => /^auto-resumed/.test(d)), "nothing says 'resumed automatically' when recover() refused");
      let again = 0;
      for (let i = 0; i < 3; i++) {
        const S2 = make({ tree, limits: { stageTimeoutMs: 123456 } });
        const orig = S2.manager.recover.bind(S2.manager);
        S2.manager.recover = async (...args) => { again++; return orig(...args); };
        await S2.manager.startupRecovery();
        S2.manager._sweepAutoResume();
      }
      const failedAfter = (S.manager.problems.list({ limit: 100 }).find((e) => e.code === "RECOVER_FAILED" && /Routing\/settings changed/.test(e.message))?.count) ?? 0;
      ok(again === 0 && failedAfter === failedBefore + 1, `three more plugin starts do not try again and add no problems entry (retries ${again}, RECOVER_FAILED entries +${failedAfter - failedBefore})`);
    }
    {
      // 2b. transient failures: at most 3 tries with a growing wait; success is announced only after recover() worked
      let clock = Date.now();
      const toasts = [];
      const h = make({ tree: mkTree(), now: () => clock, extra: { notify: (t) => toasts.push(t.message) } });
      const calls = [];
      let outcome = { ok: false, error: "Child termination is unconfirmed; workspace lock retained" };
      h.manager.recover = async (runId) => { calls.push(clock); return outcome; };
      const run = { runId: "fl-transient", workspace: h.workspace, parentSessionID: "chat-tr", rootMessageID: "root-tr", task: "t", mode: "read", state: "blocked", stages: [], order: [], diagnostics: [],
        startedAt: clock, updatedAt: clock, activeChildren: new Map(), workspaceBusy: true, checkpointFingerprint: workspaceFingerprint(h.tree) };
      h.manager.runs.set(h.manager._runKey(run), run);
      const tick = async (ms) => { clock += ms; await h.manager._autoResumeLockWaiters("test"); };
      await tick(0);
      await tick(1000);
      ok(calls.length === 1 && run.autoResume.tries === 1 && /not confirmed|unconfirmed/.test(run.autoResume.lastError) && run.workspaceBusy === true, "a transient failure is counted, the run keeps waiting (flag kept), and a second look 1 s later does not retry (backoff)");
      await tick(5000);
      await tick(10000);
      ok(calls.length === 2, "the second try comes after the first wait, not before the next one");
      await tick(30000);
      await tick(3600000 / 4);
      ok(calls.length === 3 && run.autoResume.tries === 3 && run.diagnostics.some((d) => /gave up after 3 tries/.test(d)) && run.workspaceBusy === true, "after 3 tries it gives up (diagnostic), the flag stays so the user's /fl-resume still works");
      ok(toasts.length === 0 && !run.diagnostics.some((d) => /^auto-resumed/.test(d)), "no 'resumed automatically' toast or diagnostic for the failed tries");

      const ok2 = { runId: "fl-fine", workspace: h.workspace, parentSessionID: "chat-fine", rootMessageID: "root-fine", task: "t", mode: "read", state: "blocked", stages: [], order: [], diagnostics: [],
        startedAt: clock, updatedAt: clock, activeChildren: new Map(), workspaceBusy: true, checkpointFingerprint: workspaceFingerprint(h.tree) };
      h.manager.runs.set(h.manager._runKey(ok2), ok2);
      h.manager.recover = async (runId) => { const r = [...h.manager.runs.values()].find((x) => x.runId === runId); r.state = "done"; r.workspaceBusy = false; return { ok: true, state: "done" }; };
      await h.manager._autoResumeLockWaiters("test");
      ok(ok2.diagnostics.some((d) => /^auto-resumed/.test(d)) && toasts.length === 1 && /fl-fine/.test(toasts[0]) && problemCodes(h).includes("lock/AUTO_RESUMED"), "after recover() succeeded: diagnostic, toast and lock/AUTO_RESUMED");
    }
    {
      // 6c. the race loser: the chat's run lock is held by another process/call -> not a failure, not a try, no RECOVER_FAILED
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "r1");
      foreign.store.release(lock);
      const S = make({ tree });
      align(B, b.metadata.runId, S);
      const key = `${S.workspace}|r1`;
      const runLock = foreign.store.acquire("run", key, "other-process-run");
      const before = (S.manager.problems.list({ limit: 100 }).find((e) => e.code === "RECOVER_FAILED" && /Another process owns this chat/.test(e.message))?.count) ?? 0;
      const lost = await S.manager._autoResumeLockWaiters("test");
      const rec = recordOf(S, b.metadata.runId);
      const after = (S.manager.problems.list({ limit: 100 }).find((e) => e.code === "RECOVER_FAILED" && /Another process owns this chat/.test(e.message))?.count) ?? 0;
      ok(lost?.code === "LOCK_HELD" && after === before && rec.autoResume?.tries === 0 && rec.workspaceBusy === true && !rec.diagnostics.some((d) => /^auto-resumed/.test(d)), "the loser of a two-process race logs no RECOVER_FAILED, uses no try and keeps waiting");
      foreign.store.release(runLock);
      await S.manager._autoResumeLockWaiters("test");
      ok(recordOf(S, b.metadata.runId).state === "done", "... and the run is resumed once the other side let go");
    }
    {
      // 6c. only a chat this host knows is auto-resumed
      const h = make({ tree: mkTree() });
      const calls = [];
      h.manager.recover = async (runId) => { calls.push(runId); return { ok: true, state: "done" }; };
      h.manager.v2.session.get = async ({ sessionID }) => { if (sessionID === "chat-gone") throw new Error("session not found"); return { data: { id: sessionID } }; };
      const fake = (runId, chat, startedAt) => {
        const run = { runId, workspace: h.workspace, parentSessionID: chat, rootMessageID: `root-${runId}`, task: "t", mode: "read", state: "blocked", stages: [], order: [], diagnostics: [], startedAt, updatedAt: Date.now(), activeChildren: new Map(), workspaceBusy: true };
        h.manager.runs.set(h.manager._runKey(run), run);
        return run;
      };
      const gone = fake("fl-gone", "chat-gone", 1);
      fake("fl-here", "chat-here", 2);
      await h.manager._autoResumeLockWaiters("test");
      ok(JSON.stringify(calls) === '["fl-here"]' && gone.diagnostics.some((d) => /its chat is not known/.test(d)), "a run of a chat the host does not know is skipped (with a diagnostic), a known one is resumed");
      h.manager._seenChats.add("chat-gone");
      gone.autoResume = undefined;
      await h.manager._autoResumeLockWaiters("test");
      ok(calls.includes("fl-gone"), "a chat this process has served is trusted without the host lookup");
    }

    // ---- settings binding survives an upgrade ----------------------------------------------------------------------------------
    {
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "u1");
      const S = make({ tree });
      align(B, b.metadata.runId, S);
      const run = [...B.manager.runs.values()].find((r) => r.runId === b.metadata.runId);
      for (const k of ["autoResumeOnFreeLock", "lockWaitMaxMs", "childRetryMaxWaitMs", "childRetryMaxAttempts"]) delete run.executionConfig.limits[k]; // the record of the previous version
      B.manager._persist(run);
      ok(!("autoResumeOnFreeLock" in recordOf(B, run.runId).executionConfig.limits), "fixture: the saved run has the previous config shape (no new limit keys)");
      foreign.store.release(lock);
      const done = await resume(S.manager, "u1");
      ok(done.metadata.state === "done" && !/Routing\/settings changed/.test(done.output), "a run saved before the new limit keys existed still resumes after the upgrade");
      ok(sameExecutionConfig(run.executionConfig, S.manager._executionConfig()) && !sameExecutionConfig(run.executionConfig, { ...S.manager._executionConfig(), limits: { ...S.manager._executionConfig().limits, stageTimeoutMs: 1 } }), "unit: the binding ignores the neutral keys and still sees a real limit change");
      const S2 = make({ tree, limits: { autoResumeOnFreeLock: false, lockWaitMaxMs: 3600000, childRetryMaxAttempts: 5, childRetryMaxWaitMs: 5000 } });
      ok(sameExecutionConfig(S.manager._executionConfig(), S2.manager._executionConfig()), "tuning autoResumeOnFreeLock, lockWaitMaxMs or childRetry* does not change the binding");
    }
    {
      const tree = mkTree();
      const cfg = { ...BASE, policy: "balanced", generation: { ...BASE.generation, lanes: { ...BASE.generation.lanes, paid: "paid" }, paidRoleLanes: { planner: "paid" } } };
      const snap = { ...SNAP, lanes: { ...SNAP.lanes, paid: { priceClass: "premium", band: "included", toolCall: true, contextTokens: 32000, outputTokens: 4096 } } };
      const e = make({ tree, write: false, cfg, snap, tier: "premium_preferred" });
      const asked = await start(e.manager, "esc-up", false);
      const id = asked.metadata.runId;
      const run = [...e.manager.runs.values()].find((r) => r.runId === id);
      const nonce = run.stages[0].escalation?.nonce;
      for (const k of ["autoResumeOnFreeLock", "lockWaitMaxMs", "childRetryMaxWaitMs", "childRetryMaxAttempts"]) delete run.executionConfig.limits[k];
      e.manager._persist(run);
      const approved = await resume(e.manager, "esc-up", `${id} approve ${nonce}`);
      ok(nonce && !/Routing\/settings changed|not applied/.test(approved.output) && !run.stages[0].escalation, "a pending paid approval is not refused after the upgrade (the saved binding has the old shape)");
    }

    // ---- the lock wait is paused time; its age is capped ------------------------------------------------------------------
    {
      const v = (limits) => validateConfig({ ...DEFAULT_OPTIONS, limits }).ok;
      ok(mergeLimits({}).lockWaitMaxMs === 7200000 && v({ lockWaitMaxMs: 7200000 }) && v({ lockWaitMaxMs: 60000 }) && !v({ lockWaitMaxMs: 59999 }) && !v({ lockWaitMaxMs: "2h" }) && !v({ lockWaitMaxMs: 1.5 }) && !v({ lockWaitMaxMs: 604800001 }), "limits.lockWaitMaxMs: default 2 h, validated integer 60000..604800000");
      ok(/lockWaitMaxMs/.test(readFileSync(new URL("../README.md", import.meta.url), "utf8")), "README has the limits.lockWaitMaxMs row");

      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: { ...BUSY, runTimeoutMs: 5000 } });
      const b = await start(B.manager, "t1");
      ok(b.metadata.state === "blocked" && Number.isFinite(recordOf(B, b.metadata.runId).pausedSince) && Number.isFinite(recordOf(B, b.metadata.runId).workspaceBusySince), "a run that ends blocked on the lock has its clock paused (pausedSince) and the wait start saved");
      foreign.store.release(lock);
      const skew = 10000; // the wait lasted longer than runTimeoutMs
      const S = make({ tree, limits: { runTimeoutMs: 5000 }, now: () => Date.now() + skew });
      align(B, b.metadata.runId, S);
      const out = await resume(S.manager, "t1");
      ok(out.metadata.state === "done", `a run resumed after a lock wait longer than runTimeoutMs is not cancelled at once (state ${out.metadata.state})`);
      ok(recordOf(S, b.metadata.runId).pausedMs >= skew - 1000 && recordOf(S, b.metadata.runId).pausedSince === undefined, "the wait was added to pausedMs");

      // a wait older than lockWaitMaxMs is not auto-resumed; the report says so; /fl-resume still works
      const lock2 = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer-2");
      const B2 = make({ tree, limits: BUSY });
      const b2 = await start(B2.manager, "t2");
      foreign.store.release(lock2);
      const late = make({ tree, now: () => Date.now() + 3 * 3600000 });
      align(B2, b2.metadata.runId, late);
      await late.manager.startupRecovery();
      const rec = recordOf(late, b2.metadata.runId);
      const lines = late.manager._continueLines(rec).join("\n");
      ok(rec.state === "blocked" && rec.workspaceBusy === true && /more than 2 h \(limits\.lockWaitMaxMs\)/.test(rec.diagnostics.join("\n")) && /more than 2 h/.test(lines) && lines.includes(`/fl-resume ${rec.runId}`), "a lock wait older than lockWaitMaxMs: not auto-resumed, the diagnostic and the report say so");
      ok((await resume(late.manager, "t2")).metadata.state === "done", "... and the user's /fl-resume still resumes it");
    }

    // ---- mid-plan safety: a run with passed stages does not write on a tree that changed while it queued -----------------------
    {
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "m1");
      const run = [...B.manager.runs.values()].find((r) => r.runId === b.metadata.runId);
      run.stages[0].status = "passed";
      run.checkpointFingerprint = workspaceFingerprint(tree);
      B.manager._persist(run);
      const S = make({ tree, limits: { stageTimeoutMs: 5000, autoResumeOnFreeLock: false } });
      align(B, b.metadata.runId, S);
      const going = S.manager.recover(b.metadata.runId);
      await sleep(700); // queued behind the foreign writer
      writeFileSync(join(tree, "README.md"), "changed by the other writer");
      foreign.store.release(lock);
      const result = await going;
      const rec = recordOf(S, b.metadata.runId);
      ok(rec.state === "blocked" && rec.lockWaitTreeChanged === true && rec.workspaceBusy === true && !lockOwner(S) && S.created.length === 0 && rec.diagnostics.some((d) => /workspace changed while this run waited for the write lock, after some stages had already passed; nothing more was written/.test(d)), `a run with passed stages stops when the tree changed during the queued lock wait (${result?.state})`);
      const lines = S.manager._continueLines(rec).join("\n");
      ok(lines.includes(`/fl-resume ${rec.runId}`) && /workspace changed/.test(lines) && problemCodes(S).includes("lock/TREE_CHANGED_DURING_LOCK_WAIT"), "the report names the reason and carries the /fl-resume line; the problems journal has it");
      const auto = make({ tree });
      align(S, b.metadata.runId, auto);
      await auto.manager.startupRecovery();
      ok(recordOf(auto, b.metadata.runId).state === "blocked" && !recordOf(auto, b.metadata.runId).diagnostics.some((d) => /^auto-resumed/.test(d)), "such a run is never auto-resumed (the user decides)");
      const decided = await resume(auto.manager, "m1");
      ok(decided.metadata.state !== "blocked" && !/Workspace changed/.test(decided.output) && recordOf(auto, b.metadata.runId).workspaceBusy !== true && recordOf(auto, b.metadata.runId).diagnostics.some((d) => /accepted by \/fl-resume/.test(d)), "the user's /fl-resume accepts the current tree and the run goes on");
    }

    // ---- the report of a finished run ------------------------------------------------------------------------------------------
    {
      const tree = mkTree();
      const foreign = make({ tree });
      const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
      const B = make({ tree, limits: BUSY });
      const b = await start(B.manager, "f1");
      foreign.store.release(lock);
      const S = make({ tree });
      align(B, b.metadata.runId, S);
      await S.manager.startupRecovery();
      ok(recordOf(S, b.metadata.runId).state === "done", "fixture: the run was resumed automatically and is done");
      const byId = await resume(S.manager, "f1", b.metadata.runId);
      const bare = await resume(S.manager, "f1");
      for (const [name, out] of [["with its id", byId], ["without an id", bare]]) {
        ok(out.metadata.state === "done" && out.output.includes(`FL-ORCHESTRATE run ${b.metadata.runId} - state: done`) && !/no actions replayed/.test(out.output) && out.metadata.code === undefined, `/fl-resume ${name} on the finished run shows its stored report, not the raw terminal error`);
      }
      const stale = await resume(S.manager, "f9");
      ok(stale.metadata.code === "NO_RESUMABLE_RUN", "another chat with nothing of its own gets the 'nothing to resume' answer");
    }

    // ---- @spec: the verified specification travels in the handoff; the fingerprint is re-checked on resume ----------------
    {
      const specText = "Keep the flag named --strict-mode in every output.\nThe loader must fail closed on an unknown shape.\n";
      const tree = mkTree();
      writeFileSync(join(tree, "spec.md"), specText);
      const prompts = [];
      const h = make({ tree, write: true, hold: (input) => { prompts.push(input.parts[0].text); } });
      const out = await h.manager.start(say("chat-spec", "[FL-ORCHESTRATE v1\nop=run\nargs=--write change the file\n@spec spec.md\n]"), { op: "start" });
      const rec = recordOf(h, out.metadata.runId);
      const sha = createHash("sha256").update(specText, "utf8").digest("hex");
      ok(rec.state === "done", "@spec: the run with the verified specification completes");
      ok(rec.briefFile?.path === "spec.md" && rec.briefFile?.sha256 === sha, "@spec: the run record carries the file path and its SHA-256");
      ok(rec.task === "change the file\n@spec spec.md", "@spec: the task keeps the short brief and the @spec line");
      ok(prompts.length === 3 && prompts.every((p) => p.includes(specText) && p.includes("Required task specification (spec.md, SHA-256")), "@spec: every child prompt (executor, tester, reviewer) carries the full specification text");
      const specStart = async (chat, args) => (await h.manager.start(say(chat, `[FL-ORCHESTRATE v1\nop=run\nargs=${args}\n]`), { op: "start" })).output;
      ok(/Put one @spec path on the last line/.test(await specStart("sr1", "--write fix\n@spec spec.md\ntail line")), "refused: an @spec line that is not the last line");
      ok(/Put one @spec path on the last line/.test(await specStart("sr2", "--write fix\n@spec a.md\n@spec b.md")), "refused: two @spec lines");
      ok(/Put one @spec path on the last line/.test(await specStart("sr3", "@spec spec.md")), "refused: an @spec without a brief above it");
      ok(/Cannot read @spec: the file is missing/.test(await specStart("sr4", "--write fix\n@spec missing.md")), "refused: a specification file that does not exist");
      ok(/Cannot read @spec: Use a workspace-relative/.test(await specStart("sr5", "--write fix\n@spec ../spec.md")), "refused: a specification path outside the workspace");
      writeFileSync(join(tree, "big.md"), "x".repeat(17 * 1024));
      ok(/Cannot read @spec: The @spec file exceeds 16 KiB/.test(await specStart("sr6", "--write fix\n@spec big.md")), "refused: a specification file over 16 KiB");
      ok(h.created.length === 3 && records(h).length === 1, "@spec: the refusals dispatched nothing and stored no run");
      // A plain brief is long enough to be a task, not a bare confirmation (BARE_TASK_MAX_CHARS).
      const plainBrief = "change the file to enforce the strict mode flag everywhere";
      const plainOut = await h.manager.start(sayPlain("chat-spec-plain", `--write ${plainBrief}\n@spec spec.md`), { op: "start" });
      const plainRec = recordOf(h, plainOut.metadata.runId);
      ok(plainRec.state === "done" && plainRec.briefFile?.path === "spec.md" && plainRec.briefFile?.sha256 === sha
        && plainRec.task === `${plainBrief}\n@spec spec.md`
        && prompts.length === 6 && prompts.slice(3).every((p) => p.includes(specText)), "@spec: a plain message with the @spec last line attaches the verified specification too");

      // resume re-checks the fingerprint: an unchanged file resumes, a changed one is refused without replay
      const tree2 = mkTree();
      writeFileSync(join(tree2, ".gitignore"), "spec.md\n"); // a spec edit is not a tree change: the auto-resume tree gate must not hide the fingerprint refusal
      writeFileSync(join(tree2, "spec.md"), "version one of the requirement");
      const foreign = make({ tree: tree2 });
      let lock;
      const takeLock = () => { lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer"); };
      const dropLock = () => { foreign.store.release(lock); };
      const B = make({ tree: tree2, write: true, limits: BUSY });
      const specRun = (chat) => B.manager.start(say(chat, "[FL-ORCHESTRATE v1\nop=run\nargs=--write change the file\n@spec spec.md\n]"), { op: "start" });
      takeLock();
      const b = await specRun("bs");
      dropLock();
      ok(b.metadata.state === "blocked" && recordOf(B, b.metadata.runId).workspaceBusy === true, "@spec: the write run waits for the foreign lock with the specification in its brief");
      const S = make({ tree: tree2, write: true, hold: (input) => { prompts.push(input.parts[0].text); } });
      align(B, b.metadata.runId, S);
      const clean = await S.manager.recover(b.metadata.runId, undefined, false, null, null, null);
      ok(clean?.ok === true && recordOf(S, b.metadata.runId).state === "done", "@spec: with the file unchanged, the lock-waiting run recovers and completes");
      ok(prompts.length === 9 && prompts.slice(6).every((p) => p.includes("version one of the requirement")), "@spec: the recovered run's child prompts carry the specification text");
      takeLock();
      const b2 = await specRun("bs2");
      dropLock();
      align(B, b2.metadata.runId, S);
      writeFileSync(join(tree2, "spec.md"), "version two of the requirement");
      const refused = await S.manager.recover(b2.metadata.runId, undefined, false, null, null, null);
      ok(refused?.ok === false && refused.code === "SPEC_CHANGED" && /@spec/.test(refused.error), "@spec: a file changed after the run was planned refuses the recovery instead of replaying the saved plan");
      ok(recordOf(S, b2.metadata.runId).state === "blocked" && recordOf(S, b2.metadata.runId).workspaceBusy === true && prompts.length === 9, "@spec: nothing was dispatched and the run keeps its blocked state (a stale 'queued' copy from a concurrent load does not mask it)");
      ok(recordOf(S, b2.metadata.runId).diagnostics.some((d) => /@spec file no longer matches the run's fingerprint/.test(d))
        && S.manager.problems.list({ limit: 100 }).some((e) => e.code === "RECOVER_FAILED" && /@spec/.test(e.message)), "@spec: the refusal is kept on the run's diagnostics and in the problems journal");
      const report = await resume(S.manager, "bs2", b2.metadata.runId);
      ok(report.metadata?.runId === b2.metadata.runId && report.metadata.state === "blocked" && /@spec file no longer matches/.test(report.output), "@spec: the user's /fl-resume reads the refusal as the run's report");
      const auto = await S.manager._autoResumeLockWaiters("test");
      const rec2 = recordOf(S, b2.metadata.runId);
      ok(auto?.code === "SPEC_CHANGED" && rec2.workspaceBusy === false && rec2.autoResume?.tries === 1 && rec2.state === "blocked"
        && !rec2.diagnostics.some((d) => /^auto-resumed/.test(d)), "@spec: the auto-resume refuses a changed file permanently: one try, the lock-wait flag cleared, no retry");
    }

  }

  // ---- stale locks ------------------------------------------------------------------------------------------------------
  {
    // stage timeout, abort acknowledged: the lock is released
    const a = make({ tree: mkTree(), hold: hang, limits: { stageTimeoutMs: 200, autoResumeOnFreeLock: false }, abortResult: true });
    const out = await start(a.manager, "t1");
    ok(out.metadata.state !== "done" && !lockOwner(a) && a.manager.writers.size === 0, `stage timeout, abort acknowledged: lock and writer slot released (state ${out.metadata.state})`);
  }
  {
    // stage timeout, abort NOT acknowledged: the lock stays (the child may still write), a second writer is refused, cancel releases it
    const tree = mkTree();
    const a = make({ tree, hold: hang, limits: { stageTimeoutMs: 200, autoResumeOnFreeLock: false }, abortResult: false });
    const out = await start(a.manager, "t2");
    const runId = out.metadata.runId;
    ok(out.metadata.state !== "done" && lockOwner(a)?.alive, "stage timeout, abort NOT acknowledged: the lock stays held (guard: the child may still write)");
    const b = make({ tree, limits: { stageTimeoutMs: 250, autoResumeOnFreeLock: false } });
    const blocked = await start(b.manager, "t2b");
    ok(blocked.metadata.state === "blocked" && lockOwner(a)?.owner === runId, "... and no second writer starts next to it");
    const cancelled = await a.manager.cancelRun(runId);
    ok(cancelled.ok && !lockOwner(a), "... the user's cancel (child confirmed stopped) releases it");
  }
  {
    // run timeout
    const a = make({ tree: mkTree(), hold: () => sleep(400), limits: { runTimeoutMs: 150, stageTimeoutMs: 5000, autoResumeOnFreeLock: false } });
    const out = await start(a.manager, "t3");
    ok(out.metadata.state === "cancelled" && !lockOwner(a) && a.manager.writers.size === 0, `run timeout: the run is cancelled and the lock released (state ${out.metadata.state})`);
  }
  {
    // cancelled run (the user's abort while the child works)
    const a = make({ tree: mkTree(), hold: hang, limits: { stageTimeoutMs: 5000, autoResumeOnFreeLock: false } });
    const ac = new AbortController();
    setTimeout(() => ac.abort(), 150);
    const out = await a.manager.start({ ...say("t4", runText()), abort: ac.signal }, { op: "start" });
    await until(() => !lockOwner(a), "the cancelled run's lock is released", 3000);
    ok(out.metadata.state === "cancelled" && a.manager.writers.size === 0, "cancelled run: the lock and the writer slot are released");
  }
  {
    // a thrown runner error, in start and in recover
    const a = make({ tree: mkTree(), limits: { autoResumeOnFreeLock: false } });
    a.manager._runStage = async () => { throw new Error("boom"); };
    const out = await start(a.manager, "t5");
    ok(out.metadata.state === "failed" && !lockOwner(a) && a.manager.writers.size === 0, "thrown runner error in start: run failed, lock released");

    const tree = mkTree();
    const foreign = make({ tree });
    const lock = foreign.store.acquire("mutation", foreign.workspace, "foreign-writer");
    const w = make({ tree, limits: BUSY });
    const blocked = await start(w.manager, "t6");
    foreign.store.release(lock);
    w.manager._runStage = async () => { throw new Error("boom in recover"); };
    await w.manager.recover(blocked.metadata.runId);
    ok(recordOf(w, blocked.metadata.runId).state === "failed" && !lockOwner(w), "thrown runner error in recover: run failed, lock released (it stayed held while the run was `running` before)");
  }
  {
    // a waiting run holds neither the lock nor the in-process writer slot
    const h = make({ tree: mkTree(), limits: { autoResumeOnFreeLock: false } });
    for (const s of ["awaiting_answer", "awaiting_escalation"]) {
      h.manager.writers.set(h.workspace, "fl-w");
      h.manager._releaseWriter({ runId: "fl-w", state: s, activeChildren: new Map(), stages: [] });
      ok(!h.manager.writers.has(h.workspace), `a run in ${s} gives up the in-process writer slot`);
    }
    h.manager.writers.set(h.workspace, "fl-ghost");
    ok(h.manager._clearStaleWriter("fl-ghost") && !h.manager.writers.has(h.workspace) && problemCodes(h).includes("lock/STALE_LOCK_CLEARED"), "a writer slot of an unknown run is cleared (lock/STALE_LOCK_CLEARED)");
  }
  {
    // a crashed plugin process: a lock file left with a dead owner pid
    const tree = mkTree();
    const x = make({ tree, limits: { autoResumeOnFreeLock: false } });
    const done = await start(x.manager, "d0");
    const finished = recordOf(x, done.metadata.runId);
    ok(done.metadata.state === "done" && !lockOwner(x), "a normal write run ends with the lock released");

    leakDeadLock(x, "fl-crashed-no-record");
    ok(lockOwner(x) && !lockOwner(x).alive, "simulated crash: the lock names a dead pid");
    const y = make({ tree, limits: { autoResumeOnFreeLock: false } });
    const taken = await start(y.manager, "d1");
    ok(taken.metadata.state === "done" && !lockOwner(y) && y.manager.runs.size > 0 && problemCodes(y).includes("lock/STALE_LOCK_CLEARED")
      && recordOf(y, taken.metadata.runId).diagnostics.some((d) => /stale workspace write lock of run fl-crashed-no-record cleared: its process \(pid \d+\) no longer exists/.test(d)), "dead owner pid: the next run takes the lock over (diagnostic + lock/STALE_LOCK_CLEARED) and finishes");

    // the dead owner's run still has a child that cannot be confirmed stopped: never taken over
    const holder = { ...finished, runId: "fl-crashed-with-child", rootMessageID: "root-crashed", parentSessionID: "chat-crashed", state: "running",
      stages: finished.stages.map((s, i) => (i === 0 ? { ...s, status: "running", childID: "child-orphan" } : s)), activeChildren: new Map(), activeChildIds: ["child-orphan"] };
    x.store.save(x.manager._runKey(holder), holder);
    leakDeadLock(x, holder.runId);
    const unsure = make({ tree, limits: BUSY, confirm: false });
    const kept = await start(unsure.manager, "d2");
    ok(kept.metadata.state === "blocked" && lockOwner(x)?.owner === holder.runId && recordOf(unsure, kept.metadata.runId).diagnostics.some((d) => /child-orphan is not confirmed stopped/.test(d)), "dead owner whose child is not confirmed stopped: the lock is kept (no two live writers)");
    const sure = make({ tree, limits: { autoResumeOnFreeLock: false }, confirm: true });
    const freed = await start(sure.manager, "d3");
    ok(freed.metadata.state === "done" && !lockOwner(sure), "dead owner whose child is confirmed stopped: the lock is taken over and the run finishes");

    // a lock whose run is terminal (a leak in a live process): not before the grace period, then taken over
    x.store.acquire("mutation", x.workspace, finished.runId);
    const early = make({ tree, limits: BUSY });
    const notYet = await start(early.manager, "d4");
    ok(notYet.metadata.state === "blocked" && lockOwner(x)?.owner === finished.runId, "a lock of a just-terminal run is not taken (the holder releases it a moment later)");
    const late = make({ tree, limits: { autoResumeOnFreeLock: false }, now: () => Date.now() + 120000 });
    const swept = await start(late.manager, "d5");
    ok(swept.metadata.state === "done" && !lockOwner(late) && problemCodes(late).includes("lock/STALE_LOCK_CLEARED"), "a lock of a terminal run older than the grace period is taken over");

    // this manager's own token of a terminal run is released at once
    const own = make({ tree, limits: { autoResumeOnFreeLock: false } });
    const ownRun = { ...finished, state: "done", activeChildren: new Map(), activeChildIds: [] };
    own.manager.runs.set(own.manager._runKey(ownRun), ownRun);
    own.manager._mutationTokens.set(ownRun.runId, own.store.acquire("mutation", own.workspace, ownRun.runId));
    ok(await own.manager._clearStaleMutation(null) && !lockOwner(own) && own.manager._mutationTokens.size === 0, "a terminal run's own unreleased token is released");

    // orphan lock folder: its holder died between mkdir and the owner file
    const orphan = x.store.acquire("mutation", x.workspace, "fl-orphan");
    rmSync(join(orphan.path, "owner.json"));
    ok(x.store.reapOrphan("mutation", x.workspace) === false, "a young ownerless lock folder is left alone");
    const old = new Date(Date.now() - 60000);
    utimesSync(orphan.path, old, old);
    ok(x.store.reapOrphan("mutation", x.workspace) === true && !lockOwner(x), "an old ownerless lock folder is reaped");

    // a lock folder whose owner file is of a lock version this build does not know is another version's live lock, not an ownerless folder
    const alien = x.store.acquire("mutation", x.workspace, "fl-alien");
    writeFileSync(join(alien.path, "owner.json"), JSON.stringify({ version: 99, pid: deadPid, owner: "fl-alien", nonce: "n", createdAt: 1 }));
    utimesSync(alien.path, old, old);
    ok(x.store.reapOrphan("mutation", x.workspace) === false && existsSync(alien.path) && lockOwner(x) === null, "an old lock folder with an owner.json of an unknown LOCK_VERSION is not reaped as ownerless");
    rmSync(alien.path, { recursive: true, force: true });
  }

  console.log(`all resume and lock tests passed (${passed} checks)`);
} finally {
  for (const m of managers) { try { await m.dispose(); } catch { /* best effort */ } }
  rmSync(root, { recursive: true, force: true });
}
