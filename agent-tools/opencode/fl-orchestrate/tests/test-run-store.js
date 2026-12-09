import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RunStore, migrateRun } from "../run-store.js";

const keyHash = (v) => createHash("sha256").update(String(v)).digest("hex");
const temp = mkdtempSync(join(tmpdir(), "fl-run-store-"));
try {
  const root = join(temp, "state");
  const a = new RunStore({ root, workspace: "workspace-A", directory: temp });
  const b = new RunStore({ root, workspace: "workspace-A", directory: temp });
  const c = new RunStore({ root, workspace: "workspace-B", directory: temp });
  const run = {
    runId: "fl-test", state: "running", workspace: temp, startedAt: 100, updatedAt: 200,
    activeChildren: new Map([["child-1", { stop() {} }]]), _abort: new AbortController(),
    stages: [{ id: "s1", status: "failed", result: { summary: "fixture" }, errors: ["expected failure"] }],
  };
  a.save("stable-key", run);
  const loaded = b.load();
  assert.equal(loaded.length, 1);
  assert.equal(loaded[0].runKey, "stable-key");
  assert.deepEqual(loaded[0].activeChildIds, ["child-1"]);
  assert.deepEqual(loaded[0].stages[0].errors, ["expected failure"]);
  assert.equal(Object.hasOwn(loaded[0], "_abort"), false);
  assert.equal(Object.hasOwn(loaded[0], "activeChildren"), false);
  assert.equal(c.load().length, 0, "workspace records are isolated");
  assert.equal(a.list()[0].stageCount, 1);
  assert.ok(a.reportPath("stable-key"));
  const artifactReport = readFileSync(a.reportPath("stable-key"), "utf8");
  assert.match(artifactReport, /Run fl-test/);
  const stageArtifact = join(a.artifacts, createHash("sha256").update("fl-test").digest("hex"), "stages", createHash("sha256").update("s1").digest("hex"), "result.json");
  assert.deepEqual(JSON.parse(readFileSync(stageArtifact, "utf8")).errors, ["expected failure"]);

  if (process.platform !== "win32") {
    const mode = (path) => statSync(path).mode & 0o777;
    assert.equal(mode(a.root), 0o700);
    assert.equal(mode(a.records), 0o700);
    assert.equal(mode(a.locks), 0o700);
    assert.equal(mode(join(a.records, readdirSync(a.records).find((name) => name.endsWith(".json")))), 0o600);
  }

  a.requestCancel("stable-key", "fl-test");
  assert.equal(a.cancelRequested("stable-key", "fl-test"), true, "cancel request is tied to its run ID");
  assert.equal(a.cancelRequested("stable-key", "different-run"), false, "cancel request does not cross run IDs");

  const record = readdirSync(a.records).find((name) => name.endsWith(".json"));
  const recordPath = join(a.records, record);
  assert.throws(() => a.save("too-large", { state: "done", diagnostics: ["x".repeat(2 * 1024 * 1024)] }), /2 MiB/);
  writeFileSync(recordPath, "{");
  assert.deepEqual(a.load(), [], "garbage record is skipped, not thrown");
  assert.match(a.skipped[0].reason, /cannot load run record/);
  assert.equal(a.skipped[0].file, record);
  writeFileSync(recordPath, "x".repeat(2 * 1024 * 1024 + 1));
  assert.deepEqual(a.load(), []);
  assert.match(a.skipped[0].reason, /exceeds 2 MiB/);
  rmSync(recordPath);

  {
    // v1 migration, bad neighbours, and secret-key rule.
    const m = new RunStore({ root: join(temp, "state-mig"), workspace: "workspace-M", directory: temp });
    m.save("good", { runId: "fl-good", state: "done", updatedAt: 5, stages: [] });
    m.save("old", { runId: "fl-old1", state: "done", updatedAt: 6, stages: [
      { id: "f", priceClass: "free" }, { id: "p", priceClass: "premium" }, { id: "x", priceClass: "other" }] });
    const oldPath = m._recordPath("old");
    const env = JSON.parse(readFileSync(oldPath, "utf8"));
    env.version = 1; delete env.run.pausedMs;
    writeFileSync(oldPath, JSON.stringify(env));
    m.save("v3", { runId: "fl-v3", state: "done", stages: [] });
    const v3Path = m._recordPath("v3");
    const e3 = JSON.parse(readFileSync(v3Path, "utf8")); e3.version = 3; writeFileSync(v3Path, JSON.stringify(e3));
    m.save("junk", { runId: "fl-junk", state: "done", stages: [] });
    writeFileSync(m._recordPath("junk"), "not json");
    const loaded = m.load();
    assert.deepEqual(loaded.map((r) => r.runKey).sort(), ["good", "old"]);
    assert.equal(m.skipped.length, 2);
    assert.deepEqual(m.skipped.map((x) => x.file).sort(), [`${keyHash("v3")}.json`, `${keyHash("junk")}.json`].sort());
    const migrated = loaded.find((r) => r.runKey === "old");
    assert.equal(migrated.pausedMs, 0);
    assert.deepEqual(migrated.stages.map((s) => s.band), ["free", "priced", undefined]);
    assert.deepEqual(migrated.stages[0].qualityFailures, {});
    assert.equal(JSON.parse(readFileSync(oldPath, "utf8")).version, 1, "load does not rewrite the file");
    assert.equal(m.list().length, 2);
    m.save("old", migrated);
    assert.equal(JSON.parse(readFileSync(oldPath, "utf8")).version, 2, "next save writes v2");
    assert.equal(migrateRun({ stages: [] }, 2).pausedMs, undefined, "v2 is not touched");

    m.save("tokens", { runId: "fl-tok", state: "done", stages: [{ id: "s", contextTokens: 12, outputTokens: 3, headContextTokens: 4,
      token: "t", apiKey: "k", authorization: "Bearer x", password: "p", Secret: "s", refresh_token: "r", cookie: "c" }] });
    const stage = m.load().find((r) => r.runKey === "tokens").stages[0];
    assert.deepEqual(stage, { id: "s", contextTokens: 12, outputTokens: 3, headContextTokens: 4 });
  }

  const token = a.acquire("mutation", "workspace", "test-owner");
  assert.ok(token);
  assert.equal(b.acquire("mutation", "workspace", "other"), null, "mutation locks are exclusive across store instances");
  assert.equal(b.release({ ...token, nonce: "wrong" }), false, "foreign token cannot release lock");
  assert.equal(a.release(token), true);
  const runLock = b.acquire("run", "run-key", "test-owner");
  assert.ok(runLock);
  const crossProcess = spawnSync(process.execPath, ["--input-type=module", "-e", `import {RunStore} from ${JSON.stringify(new URL("../run-store.js", import.meta.url).href)}; const s=new RunStore({root:${JSON.stringify(root)},workspace:"workspace-A"}); process.stdout.write(String(s.acquire("run","run-key","child")===null));`], { encoding: "utf8" });
  assert.equal(crossProcess.status, 0);
  assert.equal(crossProcess.stdout, "true", "run lock is exclusive across processes");
  assert.equal(b.release(runLock), true);

  const staleKey = "stale-run";
  a.save(staleKey, { runId: "fl-stale", state: "running", startedAt: 1, updatedAt: 2, stages: [] });
  const stalePath = join(a.locks, `run-${createHash("sha256").update(staleKey).digest("hex")}`);
  mkdirSync(stalePath);
  writeFileSync(join(stalePath, "owner.json"), JSON.stringify({ version: 1, pid: 2147483647, owner: "stale-owner", nonce: "stale-nonce", createdAt: 1 }));
  assert.equal(a.owner("run", staleKey)?.alive, false);
  assert.equal(a.reclaim("run", staleKey, "wrong-nonce"), false, "reclaim checks expected nonce");
  assert.equal(a.reclaim("run", staleKey, "stale-nonce"), true, "dead run lock is quarantined and reaped");
  assert.equal(a.load().find((item) => item.runKey === staleKey).state, "interrupted", "reclaimed runs require reconciliation before repeat");

  a.save("pending-expiry", { runId: "fl-pending", state: "done", updatedAt: 1, activeChildIds: ["child-live"], stages: [] });
  assert.equal(a.cleanup({ now: 40 * 24 * 60 * 60 * 1000 }), 0, "active child prevents retention deletion");
  a.save("old", { runId: "fl-old", state: "done", updatedAt: 1, stages: [] });
  assert.equal(a.cleanup({ now: 40 * 24 * 60 * 60 * 1000 }), 1, "explicit cleanup expires eligible finished records");

  {
    // Daily paid counter: shared by every store instance of EVERY workspace, capped, reset per UTC day, fail closed.
    const day1 = Date.UTC(2026, 10, 18, 12);
    assert.equal(a.paidDispatchesToday(day1), 0);
    assert.deepEqual([a.reservePaidDispatch(2, day1).ok, b.reservePaidDispatch(2, day1).ok, a.reservePaidDispatch(2, day1).ok], [true, true, false], "two instances share one cap");
    assert.equal(c.reservePaidDispatch(2, day1).ok, false, "M3: another workspace shares the same daily limit (no N x limit)");
    assert.equal(c.paidDispatchesToday(day1), 2, "M3: the counter is the same number for every workspace");
    assert.equal(b.paidDispatchesToday(day1), 2);
    assert.equal(a.reservePaidDispatch(2, Date.UTC(2026, 10, 19, 0, 0, 1)).ok, true, "a new UTC day starts at zero");
    assert.equal(a.reservePaidDispatch(0, day1).ok, false, "limit 0 disables paid dispatch");
    writeFileSync(join(a.base, "paid-dispatches.json"), "{ not json");
    assert.equal(a.reservePaidDispatch(5, day1).ok, false, "an unreadable counter refuses instead of resetting");
  }
  {
    // L1: a stale counter lock is reclaimed by quarantine + owner check; a lock another process just created survives.
    const base = join(temp, "state-l1");
    const s1 = new RunStore({ root: base, workspace: "w1", directory: temp });
    const s2 = new RunStore({ root: base, workspace: "w2", directory: temp });
    const lock = join(s1.base, "paid-dispatches.lock");
    const day = Date.UTC(2026, 10, 18, 12);
    const takeLock = (nonce, createdAt) => {
      mkdirSync(lock);
      writeFileSync(join(lock, "owner.json"), JSON.stringify({ version: 1, pid: process.pid, owner: "paid-counter", nonce, createdAt }));
    };
    takeLock("dead-holder", Date.now() - 60_000);
    assert.equal(s2.reservePaidDispatch(3, day).ok, true, "L1: a stale lock of a dead holder is reclaimed and the reservation succeeds");
    assert.deepEqual(readdirSync(base).filter((n) => n.startsWith(".reaped-") || n === "paid-dispatches.lock"), [], "L1: no quarantine or lock directory is left behind");
    assert.equal(s1.paidDispatchesToday(day), 1);
    // Race: the reaper inspected the stale holder, but before its rename the holder released and a new holder B took
    // the lock and is writing. The reaper must not delete B's lock.
    takeLock("holder-b", Date.now());
    assert.equal(s1._reapLock(lock, s1.base, "paid-dispatches", "dead-holder"), false, "L1: a reclaim based on the old owner nonce does not take a new holder's lock");
    assert.equal(JSON.parse(readFileSync(join(lock, "owner.json"), "utf8")).nonce, "holder-b", "L1: the concurrent holder's lock is intact");
    assert.equal(s1._reapStaleCounterLock(lock), false, "L1: a fresh lock is not stale");
    writeFileSync(join(s1.base, "paid-dispatches.json"), JSON.stringify({ day: "2026-11-18", count: 2 }));
    rmSync(lock, { recursive: true });
    assert.equal(s1.paidDispatchesToday(day), 2, "L1: the concurrent holder's write is not lost");
    assert.equal(readdirSync(base).some((n) => n.startsWith(".reaped-")), false, "L1: the put-back leaves no quarantine directory");
  }
  console.log("ok - durable run store");
} finally {
  rmSync(temp, { recursive: true, force: true });
}

