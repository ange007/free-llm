// Windows system tools must be called by absolute System32 path: PATH may put Git for Windows'
// usr/bin first, where GNU whoami/etc. shadow the Windows binaries of the same name.
import { existsSync } from "node:fs";
import { win32 } from "node:path";

const defaultExists = (p) => process.platform !== "win32" || existsSync(p);

export function winSystemTool(name, { env = process.env, exists = defaultExists } = {}) {
  const root = env.SystemRoot || env.windir || "C:\\Windows";
  const parts = name.toLowerCase() === "powershell.exe" ? ["System32", "WindowsPowerShell", "v1.0", name] : ["System32", name];
  const full = win32.join(root, ...parts);
  if (!exists(full)) throw new Error(`Windows system tool not found: ${full}`);
  return full;
}
