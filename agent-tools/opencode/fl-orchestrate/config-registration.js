import { mkdirSync, readFileSync, existsSync, writeFileSync, renameSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { DEFAULT_OPTIONS } from "./default-config.js";

// Token offsets allow append-only edits while preserving comments and all
// existing options. Validate the entire JSONC document before writing anything.
function document(text) {
  const tokens = [];
  const pattern = /\s+|\/\/[^\r\n]*|\/\*[\s\S]*?\*\/|"(?:\\[\s\S]|[^"\\])*"|[{}\[\],:]|true\b|false\b|null\b|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/gy;
  let at = 0;
  while (at < text.length) {
    pattern.lastIndex = at;
    const match = pattern.exec(text);
    if (!match) throw new Error("OpenCode config is not valid JSONC; no changes written");
    at = pattern.lastIndex;
    if (/^\s|^\/\//.test(match[0]) || match[0].startsWith("/*")) continue;
    tokens.push({ text: match[0], start: match.index, end: at });
  }
  const json = tokens.filter((t, i) => !(t.text === "," && ["}", "]"].includes(tokens[i + 1]?.text))).map((t) => t.text).join("");
  const value = JSON.parse(json);
  let cursor = 0;
  function node() {
    const first = tokens[cursor++];
    if (!first) throw new Error("Incomplete JSONC");
    const n = { start: first.start, end: first.end, properties: Object.create(null), items: [] };
    if (!["{", "["].includes(first.text)) return n;
    const close = first.text === "{" ? "}" : "]";
    while (tokens[cursor]?.text !== close) {
      let child;
      const beforeCommaStart = tokens[cursor - 1]?.text === "," ? tokens[cursor - 1].start : undefined;
      if (first.text === "{") {
        const keyToken = tokens[cursor++];
        const key = JSON.parse(keyToken.text);
        if (Object.hasOwn(n.properties, key)) throw new Error("Duplicate config property; no changes written");
        if (tokens[cursor++].text !== ":") throw new Error("Invalid config property");
        child = n.properties[key] = node();
        child.memberStart = keyToken.start;
      } else { child = node(); n.items.push(child); }
      child.beforeCommaStart = beforeCommaStart;
      if (tokens[cursor]?.text === ",") child.afterCommaEnd = tokens[cursor++].end;
    }
    n.close = tokens[cursor].start;
    n.trailingComma = tokens[cursor - 1]?.text === ",";
    n.end = tokens[cursor++].end;
    return n;
  }
  const root = node();
  if (!value || Array.isArray(value) || typeof value !== "object") throw new Error("OpenCode config root must be an object");
  return { root, value };
}

function append(text, container, key, value) {
  const count = key === undefined ? container.items.length : Object.keys(container.properties).length;
  const insert = `${count && !container.trailingComma ? "," : ""}\n${key === undefined ? "" : JSON.stringify(key) + ": "}${JSON.stringify(value, null, 2)}\n`;
  return text.slice(0, container.close) + insert + text.slice(container.close);
}

export function registerConfigText(original, pluginPath) {
  let text = original;
  let parsed = document(text);
  if (parsed.value.plugin !== undefined && !Array.isArray(parsed.value.plugin)) throw new Error("OpenCode plugin setting must be an array");
  const entries = parsed.value.plugin ?? [];
  const normalized = normalizePluginPath;
  const present = entries.some((entry) => normalized(Array.isArray(entry) ? entry[0] : entry) === normalized(pluginPath));
  if (!present) {
    text = parsed.root.properties.plugin
      ? append(text, parsed.root.properties.plugin, undefined, [pluginPath, DEFAULT_OPTIONS])
      : append(text, parsed.root, "plugin", [[pluginPath, DEFAULT_OPTIONS]]);
  }
  // The fl-* agents and commands are NOT written here: the plugin owns them and sets them in the native config on
  // every start, through the 2.x agent and command registry transforms (default-config.js applyManagedAgentsV2, v2.js).
  document(text);
  return text;
}

function normalizePluginPath(path) {
  if (typeof path !== "string") return "";
  let canonical = resolve(path);
  try { canonical = realpathSync(canonical); } catch {}
  const result = canonical.replaceAll("\\", "/");
  return process.platform === "win32" ? result.toLowerCase() : result;
}

function removeNode(text, node) {
  const start = node.afterCommaEnd === undefined && node.beforeCommaStart !== undefined ? node.beforeCommaStart : node.memberStart ?? node.start;
  return text.slice(0, start) + text.slice(node.afterCommaEnd ?? node.end);
}

export function readConfigText(text) { return document(text).value; }

export function updateConfigValue(text, path, value) {
  let node = document(text).root;
  for (const key of path) node = node?.properties[key];
  if (!node) throw new Error("Requested config setting does not exist");
  const next = value === undefined ? removeNode(text, node) : text.slice(0, node.start) + JSON.stringify(value, null, 2) + text.slice(node.end);
  document(next);
  return next;
}

export function unregisterConfigText(original, pluginPath) {
  let text = original;
  let parsed = document(text);
  for (let index = (parsed.value.plugin?.length ?? 0) - 1; index >= 0; index--) {
    parsed = document(text);
    const entry = parsed.value.plugin[index];
    if (normalizePluginPath(Array.isArray(entry) ? entry[0] : entry) === normalizePluginPath(pluginPath)) {
      text = removeNode(text, parsed.root.properties.plugin.items[index]);
    }
  }
  // fl-* agent/command entries an older setup wrote are left in place: the plugin overrides them at runtime and they
  // are inert once the plugin entry is gone (documented in docs/orchestration/02-plugin.md).
  document(text);
  return text;
}

export function uninstallGlobalConfig({ home = homedir(), pluginPath }) {
  const dir = join(home, ".config", "opencode");
  const file = existsSync(join(dir, "opencode.jsonc")) ? join(dir, "opencode.jsonc") : join(dir, "opencode.json");
  if (!existsSync(file)) return { changed: false, file };
  const original = readFileSync(file, "utf8");
  return writeConfig(file, original, unregisterConfigText(original, pluginPath));
}

export function installGlobalConfig({ home = homedir(), pluginPath }) {
  const dir = join(home, ".config", "opencode");
  mkdirSync(dir, { recursive: true });
  const file = existsSync(join(dir, "opencode.jsonc")) ? join(dir, "opencode.jsonc") : join(dir, "opencode.json");
  const original = existsSync(file) ? readFileSync(file, "utf8") : "{}\n";
  const next = registerConfigText(original, pluginPath);
  return writeConfig(file, original, next);
}

function writeConfig(file, original, next) {
  if (next === original) return { changed: false, file };
  const backup = `${file}.backup-${Date.now()}`;
  if (existsSync(file)) writeFileSync(backup, original, { mode: 0o600, flag: "wx" });
  const temp = `${file}.${process.pid}.tmp`;
  writeFileSync(temp, next, { mode: 0o600, flag: "wx" });
  renameSync(temp, file);
  return { changed: true, file, backup: existsSync(backup) ? backup : undefined };
}
