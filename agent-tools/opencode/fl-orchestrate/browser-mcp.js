// fl-orchestrate / browser-mcp.js
// Is there a browser MCP server in the OpenCode config? The qa-explorer stage (07-roles 4.5) walks the result as a user, so
// it needs one; without it the role is not started (fail-closed). Offline: only the config files are read, nothing is started.

import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { readConfigText } from "./config-registration.js";

// A server counts as a browser when its name, command or URL says so.
const BROWSER_WORDS = /playwright|puppeteer|chrome[-_ ]?devtools|selenium|browser/i;

// `mcp` is the `mcp` object of an OpenCode config: { <server>: { type: "local"|"remote", command?, url?, enabled? } }.
// Returns { server } for the first enabled browser server, else null. Anything malformed is "no browser".
export function detectBrowserMcp(mcp) {
  if (!mcp || typeof mcp !== "object" || Array.isArray(mcp)) return null;
  for (const [name, entry] of Object.entries(mcp)) {
    if (!entry || typeof entry !== "object" || entry.enabled === false) continue;
    const command = Array.isArray(entry.command) ? entry.command.join(" ") : typeof entry.command === "string" ? entry.command : "";
    const url = typeof entry.url === "string" ? entry.url : "";
    if (!command && !url) continue; // nothing to start or reach
    if (BROWSER_WORDS.test(`${name} ${command} ${url}`)) return { server: name };
  }
  return null;
}

function mcpOf(file) {
  try {
    const value = readConfigText(readFileSync(file, "utf8"));
    return value?.mcp && typeof value.mcp === "object" && !Array.isArray(value.mcp) ? value.mcp : {};
  } catch { return {}; }
}

// The `mcp` objects of the global and the project OpenCode config, the project's entries winning. Unreadable file: skipped.
export function readOpencodeMcp({ directory, home = homedir() } = {}) {
  const pick = (dir) => [join(dir, "opencode.jsonc"), join(dir, "opencode.json")].find((file) => existsSync(file));
  const files = [pick(join(home, ".config", "opencode")), directory ? pick(directory) : undefined, directory ? pick(join(directory, ".opencode")) : undefined].filter(Boolean);
  return Object.assign({}, ...files.map(mcpOf));
}

// Does a tool name of a child session belong to the browser server? OpenCode names an MCP tool after its server; the
// separator differs by version, so both names are compared without punctuation.
export function isBrowserTool(tool, server) {
  const norm = (text) => String(text ?? "").toLowerCase().replace(/[^a-z0-9]/g, "");
  return typeof tool === "string" && Boolean(norm(server)) && norm(tool).includes(norm(server));
}
