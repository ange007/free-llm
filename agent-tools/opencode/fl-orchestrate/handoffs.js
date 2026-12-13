// fl-orchestrate / handoffs.js
// Handoff text of managed child stages: stage rules, dialog-skill rule, stage contract rule, test-log / reference / skill blocks and the stage handoff itself.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { tierDifficulty } from "./routes.js";
import { QUESTION_LIMITS } from "./contracts.js";
import { readBriefFile } from "./brief-file.js";
import { FINDING_ROLES, PLANNING_ROLES, TEST_WRITE_ROLES } from "./roles.js";
import { prompt as promptText, fill as fillPrompt } from "./prompts.generated.js";

export function taskBriefLine(run) {
  const brief = `task: ${run.task}`;
  if (!run.briefFile) return brief;
  const { path, sha256 } = run.briefFile;
  if (!/^[a-f0-9]{64}$/.test(sha256)) throw new Error("The @spec fingerprint is missing or invalid.");
  const { text } = readBriefFile(run.workspace, path, sha256);
  return `${brief}\n\nRequired task specification (${path}, SHA-256 ${sha256}):\n${text}`;
}
const QUESTION_SHAPE = fillPrompt("stage-rules.question-shape", { maxChars: QUESTION_LIMITS.maxQuestionChars });

export const HANDOFF_MAX_CHARS = 2400;
// Keep each stage line whole and the NEWEST stages: drop the oldest lines first and say how many went.
// A single remaining line over the budget is cut at the budget (the newest stage is never dropped).
export function fitNewestStages(stageLines, budget = HANDOFF_MAX_CHARS) {
  const whole = stageLines.join("\n");
  if (whole.length <= budget) return whole;
  const omitted = (n) => `${n} earlier stages omitted`;
  if (stageLines.length === 1) return stageLines[0].slice(0, budget);
  let from = 1;
  while (from < stageLines.length - 1 && [omitted(from), ...stageLines.slice(from)].join("\n").length > budget) from++;
  const kept = stageLines.slice(from);
  const head = omitted(from);
  if (kept.length === 1) kept[0] = kept[0].slice(0, Math.max(0, budget - head.length - 1));
  return [head, ...kept].join("\n");
}
export const TEST_LOG_TAIL_BYTES = 4096;
export const TEST_LOG_MAX_ENTRIES = 16;
const HANDOFF_LOG_MAX_CHARS = 12000;
// P7-1: plan steps, evidence refs and open findings of passed dependency stages travel in their own bounded block.
const HANDOFF_REFS_MAX_CHARS = 4000;
const HANDOFF_REFS_FOOTER = promptText("stage-rules.refs-footer");
// P1-9: stage agents have no custom prompt, so the stage rules ride in every child handoff.
const STAGE_RULES = promptText("stage-rules.base");
const REVIEWER_RULE = promptText("stage-rules.reviewer");
const TEST_DESIGNER_RULE = promptText("stage-rules.test-designer");
export const IMPLEMENTER_TESTS_RULE = promptText("stage-rules.implementer-tests");
const SECURITY_REVIEWER_RULE = promptText("stage-rules.security-reviewer");
const QA_EXPLORER_RULE = promptText("stage-rules.qa-explorer");
export const stageRules = (role) => (role === "reviewer" ? `${STAGE_RULES}\n${REVIEWER_RULE}` : role === "test-designer" ? `${STAGE_RULES}\n${TEST_DESIGNER_RULE}` : role === "qa-explorer" ? `${STAGE_RULES}\n${QA_EXPLORER_RULE}` : role === "security-reviewer" ? `${STAGE_RULES}\n${SECURITY_REVIEWER_RULE}` : STAGE_RULES);
// Last `maxBytes` bytes of a string without splitting a multi-byte UTF-8 character.
export function tailUtf8(text, maxBytes) {
  const buf = Buffer.from(String(text ?? ""), "utf8");
  if (buf.length <= maxBytes) return buf.toString("utf8");
  let start = buf.length - maxBytes;
  while (start < buf.length && (buf[start] & 0xc0) === 0x80) start++;
  return buf.subarray(start).toString("utf8");
}
// Plan detail by difficulty (planner/architect handoff). The StageResult schema is unchanged: the detail goes into the
// existing steps / scope / acceptance / evidence / findings / unverified fields. A planner is never "light" (the core
// labels only executing roles light), so there are two texts: normal and heavy.
export function planDetailInstruction(difficulty) {
  if (difficulty === "heavy") {
    return promptText("stage-rules.plan-detail-heavy");
  }
  return promptText("stage-rules.plan-detail-normal");
}
// Appended to the "Load these skills first" line of a stage whose role has stageSkills (dialog-style skills).
export const DIALOG_SKILL_RULE = promptText("stage-rules.dialog-skill");
// The stage contract wins over what a loaded skill says (superpowers skills commit specs, write docs, dispatch subagents).
// `browser` (the name of a browser MCP server) is given only to the qa-explorer stage: it alone may open a browser, and only through that server.
export const stageContractRule = (isWrite, browser = null) => fillPrompt("stage-rules.contract", {
  files: isWrite ? promptText("stage-rules.contract-files-write") : promptText("stage-rules.contract-files-read"),
  browser: browser ? fillPrompt("stage-rules.contract-browser", { server: browser }) : promptText("stage-rules.contract-no-browser"),
});

export const handoffMethods = {
  _languageLine() {
    if (this.language) {
      const name = this.language[0].toUpperCase() + this.language.slice(1);
      return `${fillPrompt("stage-rules.language-named", { name })} ${promptText("stage-rules.language-code")}`;
    }
    // Task text can mix languages (code, paths, English terms), so no detection
    // is attempted: the child mirrors the dominant language of the task itself.
    return `${promptText("stage-rules.language-default")} ${promptText("stage-rules.language-code")}`;
  },

  // P1-8: per configured command: command, exit code, last <=4096 bytes of native output, where the full output lives.
  // Oldest tails are shrunk first to fit the budget; the command/exit header of every entry is always kept.
  _testLogBlock(run, onlyPassed = true) {
    const entries = run.stages
      .filter((s) => s.role === "tester" && Array.isArray(s.testLogs) && s.testLogs.length && (!onlyPassed || s.status === "passed"))
      .flatMap((s) => s.testLogs.map((log) => ({ stageId: s.id, ...log })));
    if (!entries.length) return "";
    const head = (e) => `- [${e.stageId}] command: ${e.command.slice(0, 300)} | exit code: ${e.exit ?? "unknown"} | full output: ${e.ref}`;
    let room = HANDOFF_LOG_MAX_CHARS - entries.reduce((n, e) => n + head(e).length + 40, 0);
    const bodies = new Array(entries.length);
    for (let i = entries.length - 1; i >= 0; i--) {
      const e = entries[i];
      if (e.tail === null) { bodies[i] = "  output not captured"; continue; }
      let tail = tailUtf8(e.tail, TEST_LOG_TAIL_BYTES);
      if (tail.length > room) tail = room > 0 ? tailUtf8(tail, room) : "";
      room -= tail.length;
      bodies[i] = tail ? `  output (last ${Buffer.byteLength(tail)} bytes):\n${tail}` : "  output omitted to fit the handoff budget";
    }
    return `tester check results:\n${entries.map((e, i) => `${head(e)}\n${bodies[i]}`).join("\n")}`;
  },

  // P7-1: from passed (transitive) dependency stages only. Over budget, the least important (evidence, then
  // steps, then findings) and oldest items are dropped first; the block never exceeds HANDOFF_REFS_MAX_CHARS.
  _refsBlock(run, stage) {
    const byId = new Map(run.stages.map((s) => [s.id, s]));
    const deps = new Set();
    const walk = (s) => { for (const d of s.depends_on ?? []) if (!deps.has(d) && byId.has(d)) { deps.add(d); walk(byId.get(d)); } };
    walk(stage);
    const items = [];
    const clip = (v, n) => String(v ?? "").replace(/\s+/g, " ").trim().slice(0, n);
    let idx = 0;
    const add = (sec, pri, text) => { if (text) items.push({ sec, pri, idx: idx++, text }); };
    let steps = 0, evidence = 0, findings = 0;
    for (const s of run.stages) {
      if (!deps.has(s.id) || s.status !== "passed" || !s.result) continue;
      const r = s.result;
      // File refs the read-only research scouts found for a passed planning stage (at most 4, they share the evidence cap).
      for (const scout of Array.isArray(s.research) ? s.research : []) {
        for (const e of scout.evidence ?? []) {
          if (evidence >= 4 || !clip(e.ref, 200)) continue;
          evidence++;
          add("evidence", 1, `- research ${clip(e.ref, 200)} - ${clip(e.observation, 120)}`);
        }
      }
      if (["planner", "architect"].includes(s.role) && Array.isArray(r.steps)) {
        for (const x of r.steps) if (steps < 12 && clip(x, 200)) { steps++; add("steps", 2, `- ${clip(x, 200)}`); }
      }
      if (Array.isArray(r.evidence)) {
        for (const e of r.evidence) {
          if (evidence >= 12 || !e || typeof e !== "object" || !clip(e.ref, 200)) continue;
          evidence++;
          add("evidence", 1, `- ${clip(e.kind, 20)} ${clip(e.ref, 200)} - ${clip(e.observation, 120)}`);
        }
      }
      if (Array.isArray(r.findings)) {
        for (const f of r.findings) {
          if (findings >= 6 || !f || !["warning", "critical"].includes(f.severity) || !clip(f.message, 160)) continue;
          findings++;
          add("findings", 3, `- [${f.severity}] ${clip(f.message, 160)}`);
        }
      }
    }
    if (!items.length) return "";
    const titles = { steps: "plan steps:", evidence: "evidence references:", findings: "unresolved findings:" };
    const render = (list) => [
      ...["steps", "evidence", "findings"].flatMap((sec) => {
        const mine = list.filter((i) => i.sec === sec);
        return mine.length ? [titles[sec], ...mine.map((i) => i.text)] : [];
      }),
      HANDOFF_REFS_FOOTER,
    ].join("\n");
    let kept = items.slice();
    while (kept.length && render(kept).length > HANDOFF_REFS_MAX_CHARS) {
      const drop = kept.reduce((w, i) => (i.pri < w.pri || (i.pri === w.pri && i.idx < w.idx) ? i : w));
      kept = kept.filter((i) => i !== drop);
    }
    return kept.length ? render(kept) : "";
  },

  // What the plan planned for tests, for the test-designer (the planner's verification only: an author's own is not shown).
  _testDesignerLine(run) {
    const pv = this._planVerification(run);
    const planned = pv?.source === "planner" && pv.testsToAdd?.length ? ` ${fillPrompt("stage-rules.test-designer-planned", { files: JSON.stringify(pv.testsToAdd.slice(0, 12)) })}` : "";
    return `${promptText("stage-rules.test-designer-intro")}${planned}`;
  },

  _skillsFor(role) {
    const list = this.stageSkills?.[role];
    return Array.isArray(list) ? list.filter((name) => typeof name === "string") : [];
  },

  _handoff(run, stage, role, isWrite) {
    if (stage.side) return this._sideHandoff(run, stage, role); // plan critic / recut planner: its own task text
    const compact = stage.compressHandoff === true; // P6-4: plan, references and the last failure tail only
    const mode = isWrite ? "write" : "read-only";
    const checks = role === "tester" ? promptText("stage-rules.tester") : "";
    const reviewPaths = stage.requiredReview
      ? "Read every changed file before reporting the review: " +
        JSON.stringify([...new Set(run.stages.flatMap((entry) => entry.verifiedChangedPaths ?? []))])
      : "";
    // The test-designer sees the plan, never an author's result: only passed planning stages reach it.
    const designer = TEST_WRITE_ROLES.has(role);
    // The qa-explorer is blind to the author like the test-designer, and gets the changed file names only.
    const qa = role === "qa-explorer";
    const security = role === "security-reviewer";
    const priorLines = run.stages
      .filter((s) => s.status === "passed" && s.result && ((!designer && !qa) || PLANNING_ROLES.has(s.role)) && !(security && FINDING_ROLES.has(s.role)))
      .map((s) => {
        const r = s.result;
        // The reviewer judges the artifact and the contract, not the author's claim: no implementer or tester narrative.
        const claim = role === "reviewer" && (s.role === "implementer" || s.role === "tester");
        const parts = [claim ? `${s.id} [${s.role}] pass` : `${s.id} [${s.role}] pass: ${String(r.summary ?? "").slice(0, 300)}`];
        if (Array.isArray(r.scope)) parts.push(`scope: ${r.scope.slice(0, 8).join(", ")}`);
        if (Array.isArray(r.acceptance)) parts.push(`acceptance: ${r.acceptance.slice(0, 8).join("; ")}`);
        if (Array.isArray(r.changedPaths) && r.changedPaths.length) parts.push(`changed: ${r.changedPaths.slice(0, 8).join(", ")}`);
        return parts.join(" | ");
      });
    const prior = fitNewestStages(priorLines);
    const lines = [
      checks,
      reviewPaths,
      qa ? `${stageContractRule(false, stage.browserServer)} ${fillPrompt("stage-rules.qa-walk", { server: stage.browserServer, files: JSON.stringify([...new Set(run.stages.flatMap((entry) => entry.verifiedChangedPaths ?? []))].slice(0, 40)) })}` : "",
      role === "implementer" && stage.optionalWrites ? promptText("stage-rules.implementer-optional-writes") : "",
      role === "implementer" && run.stages.some((s) => s.role === "test-designer" && s.status === "passed") ? IMPLEMENTER_TESTS_RULE : "",
      designer ? this._testDesignerLine(run) : "",
      role === "implementer" && !stage.optionalWrites ? promptText("stage-rules.implementer") : "",
      ...this._verificationLines(run, stage, role, isWrite),
      fillPrompt("stage-rules.managed-stage", { mode }),
      this._skillsFor(role).length
        ? fillPrompt("stage-rules.skills-enabled", { skills: this._skillsFor(role).join(", "), dialog: DIALOG_SKILL_RULE, contract: stageContractRule(isWrite, qa ? stage.browserServer : null) })
        : promptText("stage-rules.skills-disabled"),
      `run: ${run.runId} | stage: ${stage.id} | role: ${role}`,
      this._languageLine(),
      taskBriefLine(run),
      `stage purpose: ${String(stage.purpose ?? "").slice(0, 600)}`,
      stage.validation ? `required validation: ${String(stage.validation).slice(0, 400)}` : "",
      this._answersBlock(run, role),
      stage.carry?.problems?.length ? fillPrompt("stage-rules.attempt-rejected", { problems: stage.carry.problems.join("; ").slice(0, 600) }) : "",
      !compact && Array.isArray(stage.research) && stage.research.length ? this._researchBlock(stage) : "",
      stage.criticFindings?.length ? fillPrompt("stage-rules.critic-revise", { findings: stage.criticFindings.join("\n").slice(0, 1800) }) : "",
      compact ? promptText("stage-rules.compressed-context") : "",
      prior && !compact ? `completed stages:\n${prior}` : "",
      qa || security ? "" : this._refsBlock(run, stage),
      compact ? this._compactLogBlock(run) : designer || qa ? "" : this._testLogBlock(run),
      "",
      stageRules(role),
      promptText("stage-rules.result-return"),
      promptText("stage-rules.status-meanings"),
      promptText("stage-rules.summary-limit"),
      fillPrompt("stage-rules.result-shape", { stageId: stage.id }),
      QUESTION_SHAPE,
      promptText("stage-rules.environment-issues"),
      role === "implementer" || designer ? fillPrompt("stage-rules.changed-paths", { note: designer ? promptText("stage-rules.changed-paths-designer") : promptText("stage-rules.changed-paths-implementer") }) : "",
      role === "implementer" && isWrite && this._planVerification(run)?.source !== "planner" ? promptText("stage-rules.verification-field") : "",
      role === "planner" && stage.role === "planner" ? `${promptText("stage-rules.verification-field")} (expected)` : "",
      ["planner", "architect", "researcher", "analyst", "reporter", "scout", "explorer"].includes(role)
        ? promptText("stage-rules.plan-fields")
        : "",
      role === "planner" && stage.role === "planner" ? this._plannerQuestionsRule(run, stage) : "",
      role !== "planner" && this._skillsFor(role).length ? this._stageQuestionsRule(run, stage) : "",
      (role === "planner" || role === "architect") && this.config?.generation?.planDetailByDifficulty !== false
        ? planDetailInstruction(tierDifficulty(stage))
        : "",
      qa ? promptText("stage-rules.qa-skipped") : "",
      role === "tester" ? promptText("stage-rules.tester-tests") : "",
      promptText("stage-rules.final-rules"),
    ].filter(Boolean);
    return lines.join("\n");
  },
};
