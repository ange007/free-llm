// fl-orchestrate tests: offline smoke.
// A manual installation smoke, not a unit test: it reads the user's real global opencode.jsonc, so it is
// not part of `npm test` (a machine without that file fails with ENOENT). Run it after `npm run setup`.
// 1) the plugin module loads in the V2 shape (default export { id, setup })
// 2) the real global opencode.jsonc is JSONC-valid, its plugin entry points to an
//    existing file, its options pass validation, and agents/commands are wired
// Exits non-zero on first failure.
import { readFileSync, existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { validateConfig } from "../contracts.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}

// --- JSONC: strip comments outside strings, then parse ---
function parseJsonc(text) {
  let out = "";
  let inStr = false;
  let esc = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    const next = text[i + 1];
    if (inStr) {
      out += ch;
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') {
      inStr = true;
      out += ch;
      continue;
    }
    if (ch === "/" && next === "/") {
      while (i < text.length && text[i] !== "\n") i++;
      out += " ";
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < text.length && !(text[i] === "*" && text[i + 1] === "/")) i++;
      i++;
      out += " ";
      continue;
    }
    out += ch;
  }
  return JSON.parse(out);
}

// The deployment config lives in the host profile; a runner on another
// platform (e.g. WSL checking a Windows profile) names it with FL_SMOKE_CONFIG,
// and drive letters in the file map to /mnt/<letter>.
const winOnPosix = (p) => {
  const m = /^([A-Za-z]):[\\/](.*)$/.exec(String(p));
  return m && process.platform !== "win32" ? `/mnt/${m[1].toLowerCase()}/${m[2].replace(/\\/g, "/")}` : p;
};
const exists = (p) => existsSync(p) || existsSync(winOnPosix(p));
const CONFIG_PATH = process.env.FL_SMOKE_CONFIG ?? join(homedir(), ".config", "opencode", "opencode.jsonc");
ok(existsSync(CONFIG_PATH), `smoke: global config exists at ${CONFIG_PATH}`);
let cfg;
try {
  cfg = parseJsonc(readFileSync(CONFIG_PATH, "utf8"));
  ok(true, "smoke: global config is valid JSONC");
} catch (e) {
  ok(false, `smoke: global config parsed (${String(e.message).slice(0, 120)})`);
  throw e;
}

// --- plugin entry ---
const entries = cfg?.plugin ?? [];
const flEntry = entries.find((e) => Array.isArray(e) ? String(e[0]).includes("fl-orchestrate") : String(e).includes("fl-orchestrate"));
ok(!!flEntry, "smoke: global config registers the fl-orchestrate plugin");
const flPath = Array.isArray(flEntry) ? flEntry[0] : flEntry;
ok(flPath && exists(flPath), `smoke: plugin path exists (${flPath ?? "n/a"})`);
const flOptions = Array.isArray(flEntry) ? flEntry[1] : undefined;
const v = validateConfig(flOptions ?? null);
ok(v.ok, `smoke: plugin options pass validation (${v.errors.join("; ")})`);
ok(flOptions?.enabled === true, "smoke: integration enabled in global config");

// --- agents ---
for (const agent of ["fl-coordinator", "fl-planner", "fl-implementer", "fl-reviewer"]) {
  const a = cfg?.agent?.[agent];
  ok(!!a && typeof a.prompt === "string" && a.prompt.length > 20, `smoke: agent ${agent} defined with a prompt`);
}
ok(!!cfg?.agent?.["fl-coordinator"]?.tools?.fl_orchestrate === true, "smoke: fl-coordinator has the fl_orchestrate tool enabled");
for (const agent of ["fl-planner", "fl-implementer", "fl-reviewer"]) {
  const t = cfg?.agent?.[agent]?.tools ?? {};
  ok(t.fl_orchestrate === false && t.task === false, `smoke: agent ${agent} cannot re-enter orchestration`);
}

// --- commands ---
for (const cmd of ["fl-run", "fl-resume"]) {
  const c = cfg?.command?.[cmd];
  ok(!!c?.template, `smoke: command /${cmd} defined`);
  ok(typeof c?.template === "string" && c.template.includes("[FL-ORCHESTRATE v1"), `smoke: /${cmd} template carries the envelope marker`);
  ok(c?.agent === "fl-coordinator", `smoke: /${cmd} runs the fl-coordinator agent`);
}
ok(/args=\{\{args\}\}/.test(cfg?.command?.["fl-run"]?.template ?? ""), "smoke: /fl-run template passes user args into the envelope");
ok(/run=\{\{args\}\}/.test(cfg?.command?.["fl-resume"]?.template ?? ""), "smoke: /fl-resume template passes the run id into the envelope");

// --- plugin module loads in the V2 shape ---
const mod = (await import("../index.js")).default;
ok(mod && typeof mod.setup === "function", "smoke: plugin default export has setup()");
ok(mod.id === "fl-orchestrate", "smoke: plugin id exported (required for path plugins)");

if (failed) {
  console.error(`\n${failed} smoke test(s) FAILED`);
  process.exit(1);
}
console.log("\nall smoke tests passed");
