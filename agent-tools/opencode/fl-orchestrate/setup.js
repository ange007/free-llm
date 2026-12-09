#!/usr/bin/env node
// Cross-platform global installer and safe readiness checks for fl-orchestrate.
// Managed JSONC additions preserve existing comments and user settings.
import { spawnSync } from "node:child_process";
import { winSystemTool } from "./win-tools.js";
import { randomUUID } from "node:crypto";
import { chmod, lstat, mkdir, readFile, rename, rm, symlink, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { validateAssessmentDocument, validateCapabilitySnapshot } from "./contracts.js";
import { ensureAssessmentTunnel } from "./assessment.js";
import { readBoundedJson } from "./capabilities.js";
import { installGlobalConfig, registerConfigText, uninstallGlobalConfig } from "./config-registration.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const PLUGIN_NAME = "fl-orchestrate";

function safeMessage(error) {
  if (error?.code === "ENOENT") return "Required command or file was not found.";
  if (typeof error?.code === "string" && /^[A-Z0-9_]{1,24}$/.test(error.code)) return `Operation failed (${error.code}); details withheld.`;
  if (typeof error?.name === "string" && /^[A-Za-z]{1,32}$/.test(error.name) && error.name !== "Error") return `Operation failed (${error.name}); details withheld.`;
  return "Operation failed; details were withheld to protect credentials.";
}

export function pathsFor({ home = homedir(), configHome = join(home, ".config"), pluginRoot = HERE } = {}) {
  const profile = join(configHome, "opencode");
  const config = existsSync(join(profile, "opencode.jsonc")) ? join(profile, "opencode.jsonc") :
    existsSync(join(profile, "opencode.json")) ? join(profile, "opencode.json") : join(profile, "opencode.jsonc");
  return { home, profile, pluginRoot: resolve(pluginRoot), pluginLink: join(profile, "plugins", PLUGIN_NAME),
    connection: join(profile, "fl-orchestrate-assessment.json"), config };
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { encoding: "utf8", windowsHide: true, ...options });
  if (result.error || result.status !== 0) throw Object.assign(new Error("command failed"), { code: result.error?.code });
  return result.stdout;
}

async function isCheckoutLink(link, root) {
  try {
    const info = await lstat(link);
    if (!info.isSymbolicLink()) return false;
    const { readlink } = await import("node:fs/promises");
    return resolve(dirname(link), await readlink(link)) === resolve(root);
  } catch { return false; }
}

export async function install({ paths = pathsFor(), platform = process.platform, execute = run } = {}) {
  if (platform === "win32") {
    let linkerCompleted = false;
    try {
      await mkdir(dirname(paths.pluginLink), { recursive: true });
      execute(process.env.POWERSHELL_EXE || winSystemTool("powershell.exe"), ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", join(paths.pluginRoot, "link-opencode.ps1")]);
      linkerCompleted = true;
      const config = installGlobalConfig({ home: paths.home, pluginPath: paths.pluginRoot });
      return { ok: true, plugin: "linked", registration: "registered", configUpdated: config.changed, backupCreated: Boolean(config.backup) };
    } catch (error) {
      return { ok: false, plugin: linkerCompleted ? "linked-registration-failed" : "not-linked", registration: linkerCompleted ? "failed" : "not-installed", message: safeMessage(error) };
    }
  }
  let backup = null;
  try {
    execute("npm", ["install", "--legacy-peer-deps"], { cwd: paths.pluginRoot });
    execute("npm", ["run", "build"], { cwd: paths.pluginRoot });
    execute("npm", ["test"], { cwd: paths.pluginRoot });
    await lstat(join(paths.pluginRoot, "dist", "index.js"));
    await lstat(join(paths.pluginRoot, "dist", "gui-experimental.cjs"));
    await mkdir(dirname(paths.pluginLink), { recursive: true });
    if (await isCheckoutLink(paths.pluginLink, paths.pluginRoot)) {
      const config = installGlobalConfig({ home: paths.home, pluginPath: paths.pluginRoot });
      return { ok: true, plugin: "already-linked", registration: "registered", configUpdated: config.changed, backupCreated: Boolean(config.backup) };
    }
    try {
      const old = await lstat(paths.pluginLink);
      if (old.isSymbolicLink()) return { ok: false, plugin: "different-link-preserved", message: "An existing plugin symlink points elsewhere; remove or move it explicitly." };
      const backups = join(paths.profile, "plugin-backups");
      await mkdir(backups, { recursive: true });
      backup = join(backups, `${PLUGIN_NAME}.backup-${new Date().toISOString().replace(/[:.]/g, "-")}-${randomUUID().slice(0, 8)}`);
      await rename(paths.pluginLink, backup);
    } catch (error) { if (error?.code !== "ENOENT") throw error; }
    try { await symlink(paths.pluginRoot, paths.pluginLink, "dir"); }
    catch (error) {
      if (backup) await rename(backup, paths.pluginLink).catch(() => {});
      throw error;
    }
    const config = installGlobalConfig({ home: paths.home, pluginPath: paths.pluginRoot });
    return { ok: true, plugin: "linked", backup: Boolean(backup), registration: "registered", configUpdated: config.changed, backupCreated: Boolean(config.backup) };
  } catch (error) {
    const linked = await isCheckoutLink(paths.pluginLink, paths.pluginRoot);
    return { ok: false, plugin: linked ? "linked-registration-failed" : "not-installed", registration: linked ? "failed" : "not-installed", message: safeMessage(error) };
  }
}

export async function registrationStatus(paths) {
  try {
    const config = await readFile(paths.config, "utf8");
    return registerConfigText(config, paths.pluginRoot) === config ? "registered" : "registration-required";
  } catch (error) { return error?.code === "ENOENT" ? "registration-required" : "config-invalid"; }
}

function validAssessmentUrl(input) {
  const url = new URL(input);
  const loopback = ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname);
  if ((url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) || url.username || url.password ||
      url.search || url.hash || url.pathname !== "/v1/task-assessment") throw new Error("Use HTTPS or a loopback HTTP Task Assessment URL.");
  return url;
}

async function authorizedFetch(url, token, fetchImpl, path) {
  const target = new URL(url);
  target.pathname = path;
  target.search = "";
  target.hash = "";
  const assessment = path === "/v1/task-assessment";
  const response = await fetchImpl(target, { method: assessment ? "POST" : "GET",
    headers: { Authorization: `Bearer ${token}`, Accept: "application/json", ...(assessment ? { "Content-Type": "application/json" } : {}) },
    ...(assessment ? { body: JSON.stringify({ task: "Check the spelling of a heading", mode: "heuristic" }) } : {}),
    redirect: "error", signal: AbortSignal.timeout(8000) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return readBoundedJson(response);
}

export async function validateConnection({ url, token, fetchImpl = globalThis.fetch, nowMs = Date.now() }) {
  validAssessmentUrl(url);
  if (typeof token !== "string" || !/^[\x21-\x7e]{1,1024}$/.test(token)) throw new Error("Assessment credential is unavailable.");
  const assessment = await authorizedFetch(url, token, fetchImpl, "/v1/task-assessment");
  if (!validateAssessmentDocument(assessment).ok || assessment.metadata?.llm_used !== false) throw new Error("Assessment heuristic check failed.");
  const capabilities = await authorizedFetch(url, token, fetchImpl, "/v1/task-capabilities");
  const check = validateCapabilitySnapshot(capabilities, { maxAgeSec: 86400, nowMs });
  if (!check.ok) throw new Error("Gateway capabilities are missing, stale, or invalid.");
  return { assessment: "ok", capabilities: "ok", laneCount: Object.keys(check.lanes).length };
}

async function saveConnection(path, record, platform, execute) {
  await mkdir(dirname(path), { recursive: true });
  const temp = `${path}.${process.pid}.${randomUUID()}.tmp`;
  try {
    await writeFile(temp, "", { encoding: "utf8", mode: 0o600, flag: "wx" });
    if (platform !== "win32") await chmod(temp, 0o600);
    else {
      const user = [process.env.USERDOMAIN, process.env.USERNAME].filter(Boolean).join("\\");
      if (!user) throw new Error("Windows user identity unavailable");
      execute(winSystemTool("icacls.exe"), [temp, "/inheritance:r", "/grant:r", `${user}:F`]);
    }
    await writeFile(temp, JSON.stringify(record), { encoding: "utf8", flag: "w" });
    await rename(temp, path);
  } finally { await rm(temp, { force: true }); }
}

function tunnelControlPath(port) { return `~/.ssh/fl-assessment-${port}-%C`; }

async function openTunnel(host, port, execute, ensureTunnel) {
  const control = tunnelControlPath(port);
  const base = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10", "-S", control];
  try { execute("ssh", [...base, "-O", "check", "--", host]); return false; }
  catch {
    await ensureTunnel({ kind: "ssh", host }, port);
    return true;
  }
}

async function closeTunnel(host, port, execute) {
  const control = tunnelControlPath(port);
  execute("ssh", ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-S", control, "-O", "exit", "--", host]);
}

export async function enroll({ paths = pathsFor(), host, url, sudo = false, tunnel = false, execute = run, fetchImpl = globalThis.fetch, platform = process.platform, ensureTunnel = ensureAssessmentTunnel } = {}) {
  if (!host || !/^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$/.test(host)) return { ok: false, status: "invalid-ssh-host" };
  let startedTunnel = false;
  let tunnelUrl;
  try {
    const assessmentUrl = validAssessmentUrl(url);
    if (tunnel && (platform === "win32" || assessmentUrl.protocol !== "http:" || assessmentUrl.hostname !== "127.0.0.1"))
      throw new Error("Native SSH tunnel requires a non-Windows client and HTTP at 127.0.0.1.");
    const args = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10", "--", host];
    if (sudo) args.push("sudo", "-n");
    args.push("/usr/local/bin/task-assessment-http", "--export-token");
    const output = execute("ssh", args);
    if (typeof output !== "string" || !/^[\x21-\x7e]{1,1024}\r?\n?$/.test(output)) throw new Error("SSH did not return one credential line.");
    const token = output.trim();
    tunnelUrl = assessmentUrl;
    if (tunnel) startedTunnel = await openTunnel(host, assessmentUrl.port || "80", execute, ensureTunnel);
    const verified = await validateConnection({ url, token, fetchImpl });
    const record = { version: 1, url: assessmentUrl.href, token };
    if (tunnel) record.transport = { kind: "ssh", host };
    await saveConnection(paths.connection, record, platform, execute);
    return { ok: true, status: "connected", assessment: verified.assessment, capabilities: verified.capabilities, laneCount: verified.laneCount };
  } catch (error) {
    if (startedTunnel && tunnelUrl) await closeTunnel(host, tunnelUrl.port || "80", execute).catch(() => {});
    return { ok: false, status: "enrollment-failed", message: safeMessage(error) };
  }
}

async function readConnection(path) {
  try {
    const record = JSON.parse(await readFile(path, "utf8"));
    return record?.version === 1 && typeof record.url === "string" && typeof record.token === "string" ? record : null;
  } catch { return null; }
}

export async function check({ paths = pathsFor(), fetchImpl = globalThis.fetch, nowMs = Date.now() } = {}) {
  const pluginLinked = await isCheckoutLink(paths.pluginLink, paths.pluginRoot);
  let bundle = false;
  try { await lstat(join(paths.pluginRoot, "dist", "gui-experimental.cjs")); bundle = true; } catch {}
  const registration = await registrationStatus(paths);
  const connection = await readConnection(paths.connection);
  let assessment = "not-connected", capabilities = "not-checked", laneCount = 0;
  if (connection) {
    try {
      const result = await validateConnection({ ...connection, fetchImpl, nowMs });
      assessment = result.assessment; capabilities = result.capabilities; laneCount = result.laneCount;
    } catch { assessment = "unavailable-or-invalid"; capabilities = "unavailable-or-invalid"; }
  }
  return { plugin: pluginLinked ? "linked" : "not-linked", guiBundle: bundle ? "present" : "missing", registration,
    assessment, capabilities, laneCount, generationCredentials: "not-verified-by-setup" };
}

export async function disconnect({ paths = pathsFor(), platform = process.platform, execute = run } = {}) {
  const record = await readConnection(paths.connection);
  try { await rm(paths.connection, { force: true }); }
  catch { return { ok: false, status: "connection-not-removed" }; }
  if (record?.transport?.kind === "ssh" && platform !== "win32") {
    try { await closeTunnel(record.transport.host, new URL(record.url).port || "80", execute); } catch {}
  } else if (record?.transport?.kind === "wsl-ssh" && platform === "win32") {
    try { execute("wsl.exe", ["-d", record.transport.distribution, "--", "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-S", `~/.ssh/fl-assessment-${new URL(record.url).port || "80"}-%C`, "-O", "exit", "--", record.transport.host]); } catch {}
  }
  return { ok: true, status: record ? "disconnected" : "already-disconnected" };
}

export async function uninstall({ paths = pathsFor() } = {}) {
  if (basename(paths.pluginLink) !== PLUGIN_NAME) return { ok: false, status: "not-managed-link" };
  if (!await isCheckoutLink(paths.pluginLink, paths.pluginRoot)) return { ok: false, status: "not-managed-link" };
  try {
    const config = uninstallGlobalConfig({ home: paths.home, pluginPath: paths.pluginRoot });
    await rm(paths.pluginLink);
    return { ok: true, status: "uninstalled", configUpdated: config.changed };
  } catch { return { ok: false, status: "uninstall-incomplete" }; }
}

function parseArgs(argv) {
  const [command, ...rest] = argv, options = {};
  for (let i = 0; i < rest.length; i++) {
    if (rest[i] === "--ssh") options.host = rest[++i];
    else if (rest[i] === "--url") options.url = rest[++i];
    else if (rest[i] === "--sudo") options.sudo = true;
    else if (rest[i] === "--tunnel") options.tunnel = true;
    else throw new Error("Unknown setup option.");
  }
  return { command: command || "check", options };
}

export async function main(argv = process.argv.slice(2)) {
  try {
    const { command, options } = parseArgs(argv);
    const result = command === "install" ? await install() : command === "check" ? await check() :
      command === "disconnect" ? await disconnect() : command === "uninstall" ? await uninstall() :
      command === "connect" ? await enroll(options) : null;
    if (!result) { process.stderr.write("Usage: setup.js <install|check|connect|disconnect|uninstall> [--ssh HOST] [--url URL] [--sudo] [--tunnel]\n"); return 2; }
    process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
    return result.ok === false ? 1 : 0;
  } catch { process.stderr.write("Setup failed; details were withheld to protect credentials.\n"); return 1; }
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) process.exitCode = await main();
