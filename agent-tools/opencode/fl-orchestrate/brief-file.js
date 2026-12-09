import { createHash } from "node:crypto";
import { closeSync, constants, fstatSync, openSync, readSync, realpathSync } from "node:fs";
import { isAbsolute, relative, resolve, sep } from "node:path";

const MAX_SPEC_BYTES = 16 * 1024;

export function loadTaskBriefFile(workspace, task) {
  const lines = task.split(/\r?\n/);
  const specs = lines.filter((line) => /^@spec(?:\s|$)/.test(line));
  if (!specs.length) return undefined;
  if (specs.length !== 1 || specs[0] !== lines.at(-1) || lines.length < 2) {
    throw new Error("Put one @spec path on the last line after the short brief.");
  }
  const path = specs[0].slice(5).trim();
  try {
    const { sha256 } = readBriefFile(workspace, path);
    return { path, sha256 };
  } catch (error) {
    throw new Error(`Cannot read @spec: ${briefFileError(error)}. Nothing was dispatched.`);
  }
}

export function briefFileError(error) {
  if (error?.code === "ENOENT") return "the file is missing";
  if (error instanceof TypeError && error.code === "ERR_ENCODING_INVALID_ENCODED_DATA") return "invalid UTF-8";
  return error?.code ? String(error.code) : error.message;
}

export function readBriefFile(workspace, path, expected) {
  if (!path || isAbsolute(path) || !/\.md$/i.test(path) ||
      path.split(/[/\\]/).some((part) => !part || part.startsWith("."))) {
    throw new Error("Use a workspace-relative Markdown path after @spec.");
  }
  const root = realpathSync(workspace);
  const file = realpathSync(resolve(root, path));
  const within = relative(root, file);
  if (!within || within.startsWith(`..${sep}`) || isAbsolute(within) ||
      within.split(sep).some((part) => part.startsWith("."))) {
    throw new Error("The @spec file must resolve inside the workspace, outside hidden directories.");
  }
  const fd = openSync(file, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0));
  try {
    if (!fstatSync(fd).isFile()) throw new Error("The @spec path must name a regular file.");
    const bytes = Buffer.alloc(MAX_SPEC_BYTES + 1);
    let length = 0;
    while (length < bytes.length) {
      const count = readSync(fd, bytes, length, bytes.length - length, null);
      if (!count) break;
      length += count;
    }
    if (length > MAX_SPEC_BYTES) throw new Error("The @spec file exceeds 16 KiB.");
    const body = bytes.subarray(0, length);
    const sha256 = createHash("sha256").update(body).digest("hex");
    if (expected && expected !== sha256) throw new Error("The @spec file changed. Start a new run to use the new version.");
    const text = new TextDecoder("utf-8", { fatal: true }).decode(body);
    if (!text.trim() || text.includes("\0")) throw new Error("The @spec file must contain non-empty UTF-8 Markdown.");
    return { sha256, text };
  } finally {
    closeSync(fd);
  }
}
