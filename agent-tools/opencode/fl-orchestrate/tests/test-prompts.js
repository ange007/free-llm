// fl-orchestrate tests: the prompt texts module generated from prompts/fl-orchestrate/*.md (prompt, fill). Offline.
import { fill, prompt } from "../prompts.generated.js";

let failed = 0;
const ok = (cond, name) => {
  if (cond) console.log(`ok - ${name}`);
  else { failed++; console.error(`FAIL - ${name}`); }
};
const throws = (fn, part) => {
  try { fn(); } catch (e) { return String(e?.message).includes(part); }
  return false;
};

ok(throws(() => prompt("stage-rules.no-such-section"), "unknown prompt stage-rules.no-such-section"),
  "an unknown prompt key is an error, never an empty prompt");
{
  const text = fill("recut.intro", { stageId: "i9", reason: "every band failed" });
  ok(text.startsWith('The stage "i9" failed in every allowed band (every band failed).') && !text.includes("{{"),
    "fill puts every value into its placeholder");
}
ok(fill("revision.header", { escalation: "", runId: "r1", stageId: "s1" }) === "FL MANAGED STAGE REVISION - write mode. run r1 stage s1.",
  "fill accepts an empty value");
ok(throws(() => fill("recut.intro", { stageId: "i9" }), "no value for {{reason}}"),
  "a placeholder without a value is refused, the prompt never goes out with a hole");
ok(throws(() => fill("recut.intro", { stageId: "i9", reason: "r", band: "x" }), "unused values band"),
  "a value the section does not use is refused, a fact is never silently dropped");
ok(fill("stage-rules.contract-browser", { server: "a {{b}} c" }).includes('"a {{b}} c"'),
  "a value that looks like a placeholder is inserted as is, not filled again");

if (failed) { console.error(`${failed} prompt test(s) failed`); process.exit(1); }
console.log("all prompt tests passed");
