import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, readdir, rm, symlink, writeFile, lstat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { disconnect, enroll, install, pathsFor, check, uninstall, validateConnection } from "../setup.js";

const root = await mkdtemp(join(tmpdir(), "fl-setup-test-"));
try {
  const source = join(root, "checkout");
  const paths = pathsFor({ home: join(root, "home"), configHome: join(root, "home", ".config"), pluginRoot: source });
  await mkdir(join(source, "dist"), { recursive: true });
  await writeFile(join(source, "dist", "gui-experimental.cjs"), "bundle");
  await writeFile(join(source, "dist", "index.js"), "bundle");
  await mkdir(paths.profile, { recursive: true });
  await writeFile(paths.config, '{\n  // Keep this user comment\n  "plugin": [],\n  "agent": {"user-agent": {"prompt": "Keep"}},\n  "command": {"user-command": {"template": "Keep"}}\n}\n');

  const commands = [];
  const executor = (command, args) => { commands.push({ command, args }); return ""; };
  const installed = await install({ paths, platform: process.platform, execute: executor });
  assert.equal(installed.ok, true, "install path succeeds through platform installer");
  if (process.platform === "win32") {
    assert.match(commands[0].command, /powershell/i, "Windows uses the existing PowerShell linker");
    assert.ok(commands[0].args.some((arg) => arg.endsWith("link-opencode.ps1")));
  } else {
    assert.equal(installed.registration, "registered", "installer registers plugin while preserving JSONC comments");
    assert.deepEqual(commands.map((entry) => entry.args[0]), ["install", "run", "test"], "installer invokes dependency install, the package build, and full test suite");
    assert.equal(resolve(paths.pluginLink, ".."), resolve(join(paths.profile, "plugins")), "link stays in global plugin discovery directory");
    assert.equal(await lstat(paths.pluginLink).then((info) => info.isSymbolicLink()), true, "plugin source is symlinked");
  }
  assert.equal((await readFile(paths.config, "utf8")).includes("Keep this user comment"), true, "existing JSONC remains unchanged");

  if (process.platform !== "win32") {
    const olderLink = join(paths.profile, "plugins", "another-target");
    await symlink(source, olderLink, "dir");
    const unowned = await uninstall({ paths: { ...paths, pluginLink: olderLink } });
    assert.equal(unowned.ok, false, "uninstall refuses a non-managed link");
    await rm(olderLink);
  }

  const now = Date.now();
  const assessmentDoc = {
    schema_version: "1.1", policy_version: "1.1",
    analysis: { complexity: 1, risk: 1, scope: 1, uncertainty: 1, verifiability: 1, confidence: 0.9, task_type: "edit", decomposition: "none" },
    metadata: { analysis_mode: "heuristic", llm_used: false, fallback_used: false, classifier_selection: null, classifier_lane: null, classifier_model: null, classifier_seconds: null },
    reassessment_triggers: [], signals: ["small"], limitations: [],
    explanations: { decomposition: "One step", strategy: "Direct", premium_checkpoint: "No escalation" },
    findings: [], missing_information: [], recommendation: {
      strategy: "direct", premium_checkpoint: "none", stages: [{ id: "implement", purpose: "Make the change", role: "implementer", depends_on: [], recommended_lane: "free", model_tier: "free", required_capabilities: [], validation: "Run checks", escalation_conditions: [] }],
    },
  };
  const snapshot = { schemaVersion: 1, gatewayOrigin: "https://gateway.example", generatedAt: new Date(now).toISOString(), lanes: { free: { priceClass: "free" } } };
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url: String(url), authorization: options.headers.Authorization });
    const capabilities = String(url).endsWith("task-capabilities");
    assert.equal(options.method, capabilities ? "GET" : "POST");
    if (!capabilities) assert.equal(JSON.parse(options.body).mode, "heuristic");
    return new Response(JSON.stringify(capabilities ? snapshot : assessmentDoc));
  };
  const verified = await validateConnection({ url: "https://gateway.example/v1/task-assessment", token: "do-not-print-this", fetchImpl, nowMs: now });
  assert.equal(verified.assessment, "ok", "assessment schema and heuristic mode are validated");
  assert.equal(verified.capabilities, "ok", "fresh capability snapshot is validated");
  assert.equal(calls.length, 2, "both Assessment and capabilities are checked");

  const enrolled = await enroll({ paths, host: "operator@gateway", url: "https://gateway.example/v1/task-assessment", sudo: true,
    platform: process.platform, execute: (command, args) => {
      if (command === "ssh") { assert.ok(args.includes("BatchMode=yes")); assert.ok(args.includes("StrictHostKeyChecking=yes")); return "do-not-print-this\n"; }
      assert.match(command, /icacls/i);
      assert.ok(args.includes("/inheritance:r"));
      return "";
    }, fetchImpl });
  assert.equal(enrolled.ok, true, "successful SSH credential fetch verifies before saving");
  const saved = JSON.parse(await readFile(paths.connection, "utf8"));
  assert.equal(saved.token, "do-not-print-this", "credential is saved in assessment.js compatible version 1 schema");
  if (process.platform !== "win32") assert.equal((await lstat(paths.connection)).mode & 0o777, 0o600, "Unix connection file is owner-only");

  if (process.platform !== "win32") {
    const sshCalls = [];
    const tunnelEnrolled = await enroll({ paths, host: "operator@gateway", url: "http://127.0.0.1:44100/v1/task-assessment", tunnel: true,
      platform: "linux", execute: (command, args) => {
        sshCalls.push(args);
        if (args.includes("--export-token")) return "do-not-print-this\n";
        if (args.includes("-O") && args.includes("check")) throw new Error("no existing master");
        return "";
      }, ensureTunnel: async (transport, port) => {
        assert.deepEqual(transport, { kind: "ssh", host: "operator@gateway" });
        assert.equal(port, "44100");
      }, fetchImpl });
    assert.equal(tunnelEnrolled.ok, true, "local loopback connection can be verified through native SSH forwarding");
    assert.equal(JSON.parse(await readFile(paths.connection, "utf8")).transport.kind, "ssh", "transport is persisted in assessment.js compatible form");
    assert.equal(sshCalls.length, 2, "credential export and control-master readiness are separate SSH operations");
  }

  const states = await check({ paths, fetchImpl, nowMs: now });
  assert.equal(states.plugin, process.platform === "win32" ? "not-linked" : "linked");
  assert.equal(states.registration, "registered", "check verifies the JSONC plugin, agents, and commands are present");
  assert.equal(states.assessment, "ok");
  assert.equal(JSON.stringify(states).includes("do-not-print-this"), false, "check output/status does not expose credentials");
  const disconnected = await disconnect({ paths, platform: "linux", execute: executor });
  assert.equal(disconnected.status, "disconnected", "disconnect removes only saved managed connection");
  assert.equal((await readdir(paths.profile)).includes("fl-orchestrate-assessment.json"), false);
  if (process.platform !== "win32") {
    const removed = await uninstall({ paths });
    assert.equal(removed.status, "uninstalled", "uninstall removes this checkout link and its unchanged managed config");
    assert.equal(await lstat(paths.pluginLink).then(() => true, () => false), false);
    const remainingConfig = await readFile(paths.config, "utf8");
    assert.equal(remainingConfig.includes("user-agent"), true, "uninstall preserves user agents");
    assert.equal(remainingConfig.includes("user-command"), true, "uninstall preserves user commands");
    assert.equal(remainingConfig.includes(paths.pluginRoot), false, "uninstall removes only its own plugin registration");
  }

  const broken = await enroll({ paths, host: "operator@gateway", url: "https://gateway.example/v1/task-assessment", execute: () => "", fetchImpl });
  assert.equal(broken.ok, false);
  assert.equal(JSON.stringify(broken).includes("do-not-print-this"), false, "enrollment errors do not expose token material");
} finally {
  await rm(root, { recursive: true, force: true });
}
console.log("setup tests passed");
