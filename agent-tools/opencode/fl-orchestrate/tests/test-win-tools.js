import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { winSystemTool } from "../win-tools.js";
import { RunStore } from "../run-store.js";

const env = { SystemRoot: "C:\\Windows" };
assert.equal(winSystemTool("whoami.exe", { env, exists: () => true }), "C:\\Windows\\System32\\whoami.exe");
assert.equal(winSystemTool("icacls.exe", { env: { windir: "D:\\WIN" }, exists: () => true }), "D:\\WIN\\System32\\icacls.exe");
assert.equal(winSystemTool("powershell.exe", { env, exists: () => true }), "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe");
assert.equal(winSystemTool("whoami.exe", { env: {}, exists: () => true }), "C:\\Windows\\System32\\whoami.exe");
assert.throws(() => winSystemTool("whoami.exe", { env, exists: () => false }), /not found: C:\\Windows\\System32\\whoami\.exe/);

// A PATH directory holding fake whoami.exe/icacls.exe (Git usr/bin) must never be used.
const temp = mkdtempSync(join(tmpdir(), "fl-win-tools-"));
const savedPath = process.env.PATH;
try {
  const fake = join(temp, "usr-bin");
  mkdirSync(fake);
  writeFileSync(join(fake, "whoami.exe"), "");
  writeFileSync(join(fake, "icacls.exe"), "");
  process.env.PATH = fake + delimiter + (savedPath ?? "");
  const calls = [];
  const exec = (cmd, args) => {
    calls.push(cmd);
    return /whoami/i.test(cmd) ? '"HOST\\user","S-1-5-21-1-2-3-1001"\r\n' : "";
  };
  const store = new RunStore({ root: join(temp, "state"), workspace: "w", directory: temp });
  store._secureWindowsRoot({ exec, resolveTool: (n) => winSystemTool(n, { env, exists: () => true }) });
  assert.deepEqual(calls, ["C:\\Windows\\System32\\whoami.exe", "C:\\Windows\\System32\\icacls.exe"]);
  assert.ok(calls.every((c) => /^C:\\Windows\\System32\\/.test(c)), "never resolved through PATH");
  // Missing tool yields a clear ACL error.
  assert.throws(() => store._secureWindowsRoot({ exec, resolveTool: (n) => winSystemTool(n, { env, exists: () => false }) }), /could not secure run store ACL: Windows system tool not found/);
  console.log("ok - windows system tools use absolute System32 paths");
} finally {
  process.env.PATH = savedPath;
  rmSync(temp, { recursive: true, force: true });
}
