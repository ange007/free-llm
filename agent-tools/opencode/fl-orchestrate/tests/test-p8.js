// P8-2 (stage journal), P8-3 (/fl-run --dry), P8-4 (toast on a consent request).
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { RunManager } from "../runner.js";
import { cacheShare, cacheSavings, cacheLine, addUsage } from "../paid-policy.js";
import { legacyConfig, legacyStages } from "./legacy-policy.js";
import { catalogPrices, resolveModelRoutes } from "../model-routes.js";
import { createV2RunnerAdapter } from "../v2-adapter.js";
import { RunStore } from "../run-store.js";
import { parseEnvelope } from "../contracts.js";
import { canonicalDirectory } from "../workspace-state.js";
import { assessmentDocument } from "./assessment-fixture.js";
import { DEFAULT_OPTIONS } from "../default-config.js";

const root = mkdtempSync(join(tmpdir(), "fl-p8-"));
const managers = [];
let child = 0;
let stateN = 0;
const freshState = () => join(root, `state${++stateN}`);
const mkTree = (name) => { const t = join(root, name); mkdirSync(t); execFileSync("git", ["init", t], { stdio: "ignore" }); writeFileSync(join(t, "README.md"), "fixture"); return t; };
const lane = (extra = {}) => ({ priceClass: "free", toolCall: true, contextTokens: 32000, outputTokens: 4096, ...extra });
const baseConfig = (mode = "ask", extra = {}) => ({ ...DEFAULT_OPTIONS, policy: "balanced",
  generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "plan", code: "code", review: "review", paid: "paid" }, paidRoleLanes: { planner: "paid" }, escalation: { mode }, researchers: { enabled: false } },
  ...extra });
const snapshot = { schemaVersion: 1, gatewayOrigin: "fixture", generatedAt: new Date().toISOString(),
  lanes: { plan: lane(), code: lane(), review: lane(), paid: lane({ priceClass: "premium", band: "included" }) } };
const TASK = "inspect project SECRETWORD-4711 in /home/secret/path";

function make({ tree, state = freshState(), cfg = baseConfig(), stages, args = TASK, tokens = null, notify, modelVariants, lanePrices, messages }) {
  const created = [];
  const store = new RunStore({ root: state, workspace: canonicalDirectory(tree), directory: tree });
  const v2 = { app: { agents: async () => ["fl-planner", "fl-reviewer", "fl-implementer"].map((name) => ({ name, permission: [] })) }, session: {
    create: async (input) => { created.push(input); return { id: `p8-child-${++child}` }; },
    prompt: async (input) => {
      const id = input.parts[0].text.match(/stage: ([^ ]+)/)[1];
      const result = { stageId: id, status: "pass", summary: "verified", evidence: [{ kind: "file", ref: "README.md", observation: "read" }], scope: ["project"], steps: ["inspect"], acceptance: ["verified"] };
      return { info: { parentID: "child-user" }, parts: [{ type: "text", text: JSON.stringify(result) }] };
    },
    messages: messages ?? (async ({ sessionID }) => [{ info: { role: "assistant", sessionID, cost: 0, ...(tokens ? { tokens } : {}) }, parts: [] }]),
    diff: async () => [], abort: async () => true, confirmStopped: async () => true,
  } };
  const manager = new RunManager({ store, directory: tree, worktree: tree, config: legacyConfig(cfg, stages), capabilitySnapshot: snapshot, notify, modelVariants, lanePrices,
    client: { session: { message: async ({ path }) => path.messageID === "assistant" ? { info: { parentID: "user" } } : { parts: [{ type: "text", text: `[FL-ORCHESTRATE v1\nop=run\nargs=${args}\n]` }] } } },
    v2client: v2, assessment: { assess: async () => ({ ok: true, doc: assessmentDocument(legacyStages(cfg, stages)) }) } });
  managers.push(manager);
  return { manager, store, created, v2 };
}
const free = (id, deps = []) => ({ id, role: "planner", purpose: "inspect", recommended_lane: "plan", model_tier: "free", depends_on: deps });
const ctx = (suffix) => ({ sessionID: `p8-${suffix}`, messageID: "assistant", agent: "fl-coordinator" });
const journalFiles = (store) => readdirSync(store.base).filter((n) => /^journal-.*\.jsonl$/.test(n)).sort();
const journalLines = (store) => journalFiles(store).flatMap((n) => readFileSync(join(store.base, n), "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)));

try {
  // ---- envelope parsing
  const env = (args) => parseEnvelope(`[FL-ORCHESTRATE v1\nop=run\nargs=${args}\n]`);
  assert.deepEqual([env("--dry fix x").dry, env("--dry fix x").write, env("--dry fix x").task], [true, false, "fix x"]);
  assert.deepEqual([env("--write --dry fix x").dry, env("--write --dry fix x").write, env("--dry --write fix x").task], [true, true, "fix x"]);
  assert.deepEqual([env("--write fix x").dry, env("fix x").write], [false, false]);

  // ---- P8-2: one journal line per attempt, with the documented fields and no task text
  {
    const m = make({ tree: mkTree("j1"), stages: [free("s1"), free("s2", ["s1"])], tokens: { input: 100, output: 20, cache: { read: 7, write: 3 } } });
    const out = await m.manager.start(ctx("j1"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    const lines = journalLines(m.store);
    assert.equal(lines.length, 2, "one line per finished attempt");
    const l = lines[0];
    assert.deepEqual(Object.keys(l).sort(), ["assessment", "attempt", "band", "cache", "costUnknown", "costUsd", "difficulty", "durationMs", "lane", "outcome", "qualityFailures", "revision", "role", "runId", "stageId", "tokens", "ts", "variant", "workspace"]);
    assert.equal(l.variant, null, "P8-7: no variant chosen -> null");
    assert.equal(l.stageId, "s1"); assert.equal(l.role, "planner"); assert.equal(l.band, "free"); assert.equal(l.lane, "plan");
    assert.equal(l.attempt, 1); assert.equal(l.outcome, "pass"); assert.equal(l.qualityFailures, 0);
    assert.equal(l.costUsd, 0); assert.equal(l.costUnknown, false);
    assert.deepEqual(l.tokens, { input: 100, output: 20, cacheRead: 7, cacheWrite: 3, reasoning: null });
    assert.deepEqual(l.cache, { share: 7 / 107, savedUsd: null }, "no catalog prices -> savings unknown");
    assert.deepEqual(l.assessment, { complexity: 3, scope: 2, risk: 2, strategy: "direct" });
    assert.match(l.workspace, /^[0-9a-f]{16}$/);
    const raw = readFileSync(join(m.store.base, journalFiles(m.store)[0]), "utf8");
    assert.ok(!raw.includes("SECRETWORD") && !raw.includes("/home/secret") && !raw.includes(m.store.directory), "no task text or paths in the journal");
  }
  // unknown tokens and cost are null, never 0
  {
    const m = make({ tree: mkTree("j2"), stages: [free("s1")] });
    m.v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [] }];
    await m.manager.start(ctx("j2"), { op: "start" });
    const [l] = journalLines(m.store);
    assert.deepEqual(l.tokens, { input: null, output: null, reasoning: null, cacheRead: null, cacheWrite: null });
    assert.deepEqual(l.cache, { share: null, savedUsd: null });
    assert.equal(l.costUsd, null); assert.equal(l.costUnknown, true);
  }
  // a journal that cannot be written does not fail the run and is logged once
  {
    const logs = [];
    const m = make({ tree: mkTree("j3"), stages: [free("s1"), free("s2", ["s1"])] });
    m.manager.log = (x) => logs.push(x);
    m.store.appendJournal = (e, n, onError) => { onError(new Error("disk full")); return false; };
    const out = await m.manager.start(ctx("j3"), { op: "start" });
    assert.equal(out.metadata.state, "done");
    assert.equal(logs.filter((x) => /journal/.test(x)).length, 1, "logged once");
  }
  // month rotation and the size cap
  {
    const tree = mkTree("j4");
    const store = new RunStore({ root: freshState(), workspace: canonicalDirectory(tree), directory: tree });
    const at = (y, mo) => Date.UTC(y, mo, 15);
    assert.ok(store.appendJournal({ runId: "a", n: 1 }, at(2026, 0)));
    assert.ok(store.appendJournal({ runId: "a", n: 2 }, at(2026, 0)));
    assert.ok(store.appendJournal({ runId: "b", n: 3 }, at(2026, 1)));
    assert.deepEqual(journalFiles(store), ["journal-2026-01.jsonl", "journal-2026-02.jsonl"]);
    assert.equal(readFileSync(join(store.base, "journal-2026-01.jsonl"), "utf8").trim().split("\n").length, 2);
    store.journalMaxBytes = 420;
    for (let i = 0; i < 6; i++) store.appendJournal({ runId: "c", n: i }, at(2026, 2 + (i % 2)));
    const total = journalFiles(store).reduce((s, n) => s + readFileSync(join(store.base, n)).length, 0);
    assert.ok(total <= 420, `total ${total} within cap`);
    assert.ok(!journalFiles(store).includes("journal-2026-01.jsonl"), "oldest month dropped first");
    store.journalMaxBytes = 10;
    assert.equal(store.appendJournal({ runId: "d" }, at(2026, 5)), false, "a line larger than the cap is dropped");
  }

  // ---- P8-3: dry run
  {
    const m = make({ tree: mkTree("d1"), args: `--dry ${TASK}`, stages: [free("s1"), free("s2", ["s1"]), { id: "s3", role: "planner", purpose: "x", recommended_lane: "plan", model_tier: "premium_required", depends_on: ["s2"] }] });
    const out = await m.manager.start(ctx("d1"), { op: "start" });
    assert.equal(m.created.length, 0, "dry run creates zero sessions");
    assert.equal(out.metadata.dry, true);
    assert.equal(journalLines(m.store).length, 0);
    assert.equal(readdirSync(m.store.records).length, 0, "a dry run is not persisted");
    assert.match(out.output, /DRY RUN: nothing was dispatched/);
    assert.match(out.output, /s1 role=\w+ depends_on=\[\]/);
    assert.match(out.output, /s2 role=\w+ depends_on=\["s1"\]/);
    assert.match(out.output, /band free: plan \(.*\) - admissible/);
    assert.match(out.output, /consent points:[\s\S]*stage s3: paid start start -> included/);
    assert.match(out.output, /paid sessions per run 4, per UTC day 8/);
    assert.match(out.output, /cost caps: run off, day off/);
    assert.match(out.output, /No dollar estimate/);
    assert.ok(!/\$\d/.test(out.output), "no dollar figures");
    assert.ok(![...m.manager.runs.values()][0].stages.some((s) => s.escalation), "no consent request or nonce is opened by a dry run");
  }
  // an ordinary run is unchanged by the same stages
  {
    const m = make({ tree: mkTree("d2"), stages: [free("s1")] });
    assert.equal((await m.manager.start(ctx("d2"), { op: "start" })).metadata.state, "done");
    assert.equal(m.created.length, 1);
  }

  // ---- P8-4: toast once per opened consent request; an absent or failing API never fails the run
  {
    const toasts = [];
    const stages = [{ id: "s1", role: "planner", purpose: "x", recommended_lane: "plan", model_tier: "premium_required", depends_on: [] }];
    const m = make({ tree: mkTree("t1"), stages, notify: (t) => { toasts.push(t); } });
    const out = await m.manager.start(ctx("t1"), { op: "start" });
    assert.equal(out.metadata.state, "awaiting_escalation", out.output);
    assert.equal(m.created.length, 0);
    assert.equal(toasts.length, 1, "one toast per opened request");
    const run = [...m.manager.runs.values()][0];
    assert.match(toasts[0].message, new RegExp(run.runId));
    assert.match(toasts[0].message, /stage s1/);
    assert.match(toasts[0].message, /start -> included/);
    assert.match(toasts[0].message, new RegExp(`/fl-resume ${run.runId} approve ${run.stages[0].escalation.nonce} or in Settings`));
    // no API
    const n = make({ tree: mkTree("t2"), stages });
    assert.equal((await n.manager.start(ctx("t2"), { op: "start" })).metadata.state, "awaiting_escalation");
    // throwing and rejecting APIs
    for (const [name, notify] of [["t3", () => { throw new Error("no tui"); }], ["t4", async () => { throw new Error("rejected"); }]]) {
      const x = make({ tree: mkTree(name), stages, notify });
      assert.equal((await x.manager.start(ctx(name), { op: "start" })).metadata.state, "awaiting_escalation");
    }
    // a dry run opens no request and shows no toast
    const d = [];
    const z = make({ tree: mkTree("t5"), stages, args: `--dry ${TASK}`, notify: (t) => d.push(t) });
    await z.manager.start(ctx("t5"), { op: "start" });
    assert.equal(d.length, 0);
  }
  // ---- P8-7: the chosen reasoning variant is recorded in the journal line (and unavailable ones are not)
  {
    const cfg = baseConfig("ask", { generation: { ...baseConfig().generation, roleRoutes: { planner: { free: [{ lane: "plan", variant: "high" }] } } } });
    const stages = [{ ...free("s1"), difficulty: "heavy" }];
    const withVariant = make({ tree: mkTree("v1"), stages, cfg, modelVariants: { plan: ["low", "high"] } });
    assert.equal((await withVariant.manager.start(ctx("v1"), { op: "start" })).metadata.state, "done");
    assert.equal(withVariant.created[0].model.variant, "high");
    assert.equal(journalLines(withVariant.store)[0].variant, "high");
    const without = make({ tree: mkTree("v2"), stages, cfg, modelVariants: { plan: ["low"] } });
    assert.equal((await without.manager.start(ctx("v2"), { op: "start" })).metadata.state, "done");
    assert.equal(without.created[0].model.variant, undefined);
    assert.equal(journalLines(without.store)[0].variant, null);
  }
  // ---- prompt-cache accounting
  {
    // pure helpers
    assert.equal(cacheShare({ input: 7_300, cacheRead: 12_400 }), 12_400 / 19_700);
    assert.equal(cacheShare({ input: 0, cacheRead: 0 }), null, "zero base guarded");
    assert.equal(cacheShare({ input: 5 }), null);
    assert.equal(cacheSavings({ input: 3, cacheRead: 0.3 }, 1_000_000), 2.7);
    assert.equal(cacheSavings({ input: 3 }, 1000), null, "unknown cache price -> n/a");
    assert.equal(cacheSavings(undefined, 1000), null);
    assert.equal(cacheSavings({ input: 0, cacheRead: 0 }, 1000), null, "free lane -> n/a");
    assert.deepEqual(catalogPrices({ cost: { input: 3, output: 15, cache_read: 0.3 } }), { input: 3, cacheRead: 0.3 }, "V1 catalog shape");
    assert.deepEqual(catalogPrices({ cost: { input: 3, output: 15, cache: { read: 0.3, write: 3.75 } } }), { input: 3, cacheRead: 0.3 }, "V2 catalog shape");
    assert.equal(catalogPrices({}), null);
    const routes = resolveModelRoutes({ generation: { planCritic: { enabled: false }, providerId: "gateway", lanes: { plan: "m1", code: "m2" } } },
      [{ id: "m1", providerID: "gateway", cost: { input: 2, output: 8, cache: { read: 0.5 } } }, { id: "m2", providerID: "gateway" }]);
    assert.deepEqual(routes.lanePrices, { plan: { input: 2, cacheRead: 0.5 } }, "price only for lanes whose model states one");
    // line format and totals
    const u = { input: 7_300, cacheRead: 12_400, savedUsd: 0.0210 };
    assert.equal(cacheLine(u), "cache 63% (12.4k of 19.7k input), saved ≈ $0.0210");
    assert.equal(cacheLine({ input: 100, cacheRead: 0 }), "cache 0% (0 of 100 input), saved n/a");
    assert.equal(cacheLine({ input: 100, cacheRead: 50, savedUnknown: true }), "cache 33% (50 of 150 input), saved n/a");
    assert.equal(cacheLine(undefined), "no usage data");
    const total = addUsage(addUsage(null, { input: 10, cacheRead: 30, savedUsd: 0.5, output: 2 }), { input: 20, cacheRead: 0, output: 3, cost: 0.1 });
    assert.deepEqual(total, { input: 30, cacheRead: 30, output: 5, cost: 0.1, savedUsd: 0.5 });
    assert.equal(addUsage(total, { input: 1, cacheRead: 5 }).savedUnknown, true, "cache read with unknown price poisons the savings total");
    // V2 adapter maps step tokens
    const ctxMsgs = [{ type: "assistant", cost: 0.01, tokens: { input: 5, output: 6, reasoning: 7, cache: { read: 8, write: 9 } } }, { type: "assistant" }, { type: "user" }];
    const adapter = createV2RunnerAdapter({ session: { context: async () => ctxMsgs } }, "/x");
    const got = (await adapter.v2client.session.messages({ sessionID: "s" })).data;
    assert.deepEqual(got[0].info.tokens, { input: 5, output: 6, reasoning: 7, cache: { read: 8, write: 9 } });
    assert.equal(got[1].info.tokens, undefined, "absent stays absent");
  }
  {
    // several assistant messages aggregate; stage.usage persists through the run store; report lines and run total
    const messages = async ({ sessionID }) => [
      { info: { role: "assistant", sessionID, cost: 0.02, tokens: { input: 1000, output: 100, reasoning: 10, cache: { read: 3000, write: 200 } } }, parts: [] },
      { info: { role: "assistant", sessionID, cost: 0.03, tokens: { input: 500, output: 50, reasoning: 5, cache: { read: 1000, write: 0 } } }, parts: [] }];
    const m = make({ tree: mkTree("c1"), stages: [free("s1"), free("s2", ["s1"])], messages, lanePrices: { plan: { input: 3, cacheRead: 0.3 } } });
    const out = await m.manager.start(ctx("c1"), { op: "start" });
    assert.equal(out.metadata.state, "done", out.output);
    const [l] = journalLines(m.store);
    assert.deepEqual(l.tokens, { input: 1500, output: 150, reasoning: 15, cacheRead: 4000, cacheWrite: 200 });
    assert.equal(l.cache.share, 4000 / 5500);
    assert.ok(Math.abs(l.cache.savedUsd - 4000 * 2.7 / 1e6) < 1e-12);
    const stored = m.store.load()[0].stages[0].usage;
    assert.deepEqual(stored, { input: 1500, output: 150, reasoning: 15, cacheRead: 4000, cacheWrite: 200, cost: 0.05, savedUsd: 0.0108 });
    assert.ok(out.output.includes("cache 73% (4.0k of 5.5k input), saved ≈ $0.0108"), out.output);
    assert.ok(out.output.includes("cache total: cache 73% (8.0k of 11.0k input), saved ≈ $0.0216"), out.output);
  }
  {
    // no usage data: fields absent, report says so
    const m = make({ tree: mkTree("c2"), stages: [free("s1")] });
    m.v2.session.messages = async ({ sessionID }) => [{ info: { role: "assistant", sessionID }, parts: [] }];
    const out = await m.manager.start(ctx("c2"), { op: "start" });
    assert.equal(m.store.load()[0].stages[0].usage, undefined);
    assert.match(out.output, /no usage data/);
    assert.ok(!/cache total/.test(out.output));
  }
  console.log("all P8 tests passed");
} finally {
  await Promise.all(managers.map((manager) => manager.dispose()));
  rmSync(root, { recursive: true, force: true });
}
