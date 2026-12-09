// fl-orchestrate tests: module shape. The V2 core decodes the default export
// as { id, setup } or { id, effect } and may reject unknown keys (measured
// 2026-11-18: Desktop 2.3.1 failed to load the plugin with an extra enumerable
// key on the module). The shape is guarded here; the legacy V1 `server` export no longer exists.
import assert from "node:assert/strict";
import mod from "../index.js";

const V2_ALLOWED = new Set(["id", "setup", "effect"]);
const enumerable = Object.keys(mod);
assert.ok(enumerable.length >= 1, "default export must not be empty");
for (const key of enumerable) {
  assert.ok(V2_ALLOWED.has(key), `enumerable key "${key}" would break the V2 module decode (allowed: ${[...V2_ALLOWED].join(", ")})`);
}
assert.equal(mod.id, "fl-orchestrate", "module id");
assert.ok(
  typeof mod.setup === "function" || typeof mod.effect === "function",
  "V2 entry point (setup or effect) must be present",
);
assert.equal(mod.server, undefined, "the V1 server entry is gone");
assert.ok(!Object.prototype.hasOwnProperty.call(mod, "server"), "no own `server` property");

// A strict decoder snapshotting only enumerable keys must see exactly the
// allowed shape, nothing else.
const entry = typeof mod.setup === "function" ? "setup" : "effect";
const expected = { id: "string", [entry]: "function" };
const decoded = {};
for (const key of enumerable) decoded[key] = typeof mod[key];
assert.deepEqual(decoded, expected, `strict V2 decode sees exactly { id, ${entry} }`);

console.log(`V2 module shape: enumerable keys are exactly { id, ${entry} }`);
