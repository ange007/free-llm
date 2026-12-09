// fl-orchestrate / handoffs.js
// Handoff text of managed child stages: stage rules, dialog-skill rule, stage contract rule, test-log / reference / skill blocks and the stage handoff itself.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { tierDifficulty } from "./routes.js";
import { QUESTION_LIMITS } from "./contracts.js";
import { readBriefFile } from "./brief-file.js";
import { FINDING_ROLES, PLANNING_ROLES, TEST_WRITE_ROLES } from "./roles.js";

export function taskBriefLine(run) {
  const brief = `task: ${run.task}`;
  if (!run.briefFile) return brief;
  const { path, sha256 } = run.briefFile;
  if (!/^[a-f0-9]{64}$/.test(sha256)) throw new Error("The @spec fingerprint is missing or invalid.");
  const { text } = readBriefFile(run.workspace, path, sha256);
  return `${brief}\n\nRequired task specification (${path}, SHA-256 ${sha256}):\n${text}`;
}
const QUESTION_SHAPE = `Use "questions": [{"question":"1..${QUESTION_LIMITS.maxQuestionChars} chars","options":[{"label":"...","description":"..."}],"recommended":"<exact option label>"}] with status "needs_input" if you need the user's answer. Use the "question" key (not "text"); omit "recommended" if there is no recommendation.`;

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
const HANDOFF_REFS_FOOTER = "Start from these references; do not re-scan the repository for what they already locate.";
// P1-9: stage agents have no custom prompt, so the stage rules ride in every child handoff.
const STAGE_RULES = "Rules: do not ask for, switch to, or recommend another or a paid model - model choice belongs to the orchestrator and the user. If the task needs something you cannot do with your tools or context (for example images or a larger context), state it as a fact in your result and stop. Never approve or answer permission prompts on the user's behalf.";
const REVIEWER_RULE = "Start from the task, acceptance criteria, actual diff and test evidence, without relying on the author's conversation history. Review the primary files. Consolidate blockers and cite exact references so disputed or high-risk findings can be escalated with a narrower brief.";
const TEST_DESIGNER_RULE = "You are the test-designer. You see the task, its acceptance criteria and the plan's public interfaces, and you never see the implementation: do not look for or read the result of any implementer stage, and do not write production code. Write only test paths (files under tests/, test/, __tests__/ or spec/, and *.test.*, *.spec.*, test_*.py, *_test.*, *Test.php, *_spec.rb); a change to any other file fails the stage. Write one behaviour per test, named for it, asserting the outcome and not just a status. Every new test must fail on the base (the unchanged code) for the reason the acceptance gives, not because of a typo or a missing import: if you cannot confirm that, say so in unverified. Do not weaken or skip a test to make it pass. List the cases that only a person with a browser or a phone can check in unverified, prefixed \"qa-only:\".";
export const IMPLEMENTER_TESTS_RULE = "A test-designer stage wrote tests before this stage (listed under completed stages as changed paths). They define the acceptance: make them pass; never delete, skip, loosen or edit them. If one is wrong, say so in findings and leave it as it is.";
const SECURITY_REVIEWER_RULE = "You are the security-reviewer, a second reviewer beside the general reviewer: review the change for security only, from the task, the actual diff and the test evidence, and do not rely on any other reviewer's conclusions. Look for: authorization (who may do this; a missing, bypassable or wrongly scoped check, another tenant's or owner's data), injection (SQL, shell, template, path, deserialization, script in output), secrets (keys, tokens or credentials in code, config, logs or responses) and money (amounts, rounding, double spend, replay, idempotency, tampered prices or discounts). Every finding cites file:line in the diff and names its class (authz, injection, secrets, money). A confirmed exploitable defect is critical; a gap that only weakens a defence is a warning. Do not report style or general quality; the general reviewer does that. You may read files and run read-only checks.";
const QA_EXPLORER_RULE = "You are the qa-explorer. You walk the finished change as a user would, in the browser, one acceptance case at a time; you read code but never write or run anything else, and you never see the author's conclusions: judge only what the application does. For each case report passed or failed with the steps you took. Report console errors and every 4xx/5xx response for a file or route of this project. A failed acceptance case is a critical finding with the reproduction steps; a 4xx/5xx for the project's own file is a critical finding; a console error is a warning. If the application cannot be reached from the browser (no URL to open, connection refused, nothing served), walk nothing and return status \"skipped\" with \"skipReason\" naming what you tried, and no findings: that is not a failure. Claiming cases walked without a browser call fails the stage. Never guess an outcome or invent evidence. List each case you could not walk in unverified.";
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
    return "Plan detail (heavy task): give steps and acceptance criteria; list every affected file in scope and the narrow tests to add or run; "
      + "put the risks (as findings), the alternatives you considered and rejected (in evidence) and the rollback order (as the last steps) into the existing fields.";
  }
  return "Plan detail (normal task): give steps and acceptance criteria, plus the affected files (in scope) and the tests to add or run (in steps and acceptance). Keep it concise.";
}
// Appended to the "Load these skills first" line of a stage whose role has stageSkills (dialog-style skills).
export const DIALOG_SKILL_RULE = "You cannot talk to the user directly in this stage. When a loaded skill tells you to ask the user a question, present options, or wait for approval, put those questions into StageResult.questions (2-4 options each, mark one recommended when you have a recommendation) and end your turn with that StageResult (status needs_input). The user's answers will arrive as the next message in this same conversation; then continue the skill from where you stopped. Ask at most 3 questions per round.";
// The stage contract wins over what a loaded skill says (superpowers skills commit specs, write docs, dispatch subagents).
// `browser` (the name of a browser MCP server) is given only to the qa-explorer stage: it alone may open a browser, and only through that server.
export const stageContractRule = (isWrite, browser = null) => `The stage contract overrides any loaded skill: do not commit or push; do not create or edit files except ${isWrite ? "the task's files and the tests the plan names" : "none (this stage is read-only)"}; do not dispatch subagents or call task; ${browser ? `do not start servers; the only browser you may open is through the MCP server "${browser}";` : "skip skill steps that start servers or open browsers;"} put plans, specs and review findings into the StageResult fields, not files.`;

export const handoffMethods = {
  _languageLine() {
    if (this.language) {
      const name = this.language[0].toUpperCase() + this.language.slice(1);
      return `The user's conversation language is ${name}. Write StageResult prose (summary, findings, unverified) and chat-facing text in ${name}. Code, comments, commit messages, identifiers, file paths, commands and JSON keys stay in English by default unless the user explicitly requests otherwise.`;
    }
    // Task text can mix languages (code, paths, English terms), so no detection
    // is attempted: the child mirrors the dominant language of the task itself.
    return "Write StageResult prose (summary, findings, unverified) and chat-facing text in the language the user used in the task below; when the task mixes languages, mirror its dominant language. Code, comments, commit messages, identifiers, file paths, commands and JSON keys stay in English by default unless the user explicitly requests otherwise.";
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
    const planned = pv?.source === "planner" && pv.testsToAdd?.length ? ` The plan names these test files: ${JSON.stringify(pv.testsToAdd.slice(0, 12))}.` : "";
    return `Write the tests for the acceptance criteria below before any code is written: test files only, each failing on the unchanged code.${planned}`;
  },

  _skillsFor(role) {
    const list = this.stageSkills?.[role];
    return Array.isArray(list) ? list.filter((name) => typeof name === "string") : [];
  },

  _handoff(run, stage, role, isWrite) {
    if (stage.side) return this._sideHandoff(run, stage, role); // plan critic / recut planner: its own task text
    const compact = stage.compressHandoff === true; // P6-4: plan, references and the last failure tail only
    const mode = isWrite ? "write" : "read-only";
    const checks = role === "tester" ? "Read project instructions and discover the relevant checks. Run them through native tools and report every check and actual exit code. If checks cannot be run, report blocked with the reason." : "";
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
      qa ? `${stageContractRule(false, stage.browserServer)} Walk the acceptance criteria below in the browser through the MCP server "${stage.browserServer}". Changed files (names only, to find the pages): ${JSON.stringify([...new Set(run.stages.flatMap((entry) => entry.verifiedChangedPaths ?? []))].slice(0, 40))}` : "",
      role === "implementer" && stage.optionalWrites ? "This stage writes ONLY what confirms the findings of the stages before it: tests, probe scripts, and the report or plan file the task asks for. It never changes the project's production code. If nothing needs writing, report pass with empty changedPaths." : "",
      role === "implementer" && run.stages.some((s) => s.role === "test-designer" && s.status === "passed") ? IMPLEMENTER_TESTS_RULE : "",
      designer ? this._testDesignerLine(run) : "",
      role === "implementer" && !stage.optionalWrites ? "Implement the project change only. A separate tester stage runs the project checks, then an independent reviewer inspects the changes. If shell is unavailable, finish your StageResult; never search for remote tools to run local checks. Questions go through the coordinator, not the native question tool." : "",
      ...this._verificationLines(run, stage, role, isWrite),
      `FL MANAGED STAGE - ${mode} mode. Do not use tools other than the ones enabled for you.`,
      this._skillsFor(role).length
        ? `This handoff supplies the complete stage contract. Load these skills first, and no others: ${this._skillsFor(role).join(", ")}. ${DIALOG_SKILL_RULE} ${stageContractRule(isWrite, qa ? stage.browserServer : null)} Then begin the task with the enabled tools. Return the StageResult before reaching the agent step limit.`
        : "This handoff supplies the complete stage contract. Skill loading is disabled in managed sessions: skip startup skill-loading instructions and begin the task with the enabled tools. Return the StageResult before reaching the agent step limit.",
      `run: ${run.runId} | stage: ${stage.id} | role: ${role}`,
      this._languageLine(),
      taskBriefLine(run),
      `stage purpose: ${String(stage.purpose ?? "").slice(0, 600)}`,
      stage.validation ? `required validation: ${String(stage.validation).slice(0, 400)}` : "",
      this._answersBlock(run, role),
      stage.carry?.problems?.length ? `a previous attempt at this stage was rejected - avoid repeating it: ${stage.carry.problems.join("; ").slice(0, 600)}` : "",
      !compact && Array.isArray(stage.research) && stage.research.length ? this._researchBlock(stage) : "",
      stage.criticFindings?.length ? `A plan critic reviewed your previous plan and found these problems; return a revised plan that fixes them (keep what was right):\n${stage.criticFindings.join("\n").slice(0, 1800)}` : "",
      compact ? "The context was compressed after an overflow: only the plan, the references and the last failure are included; older stage narrative is omitted. Work from these and read files on demand." : "",
      prior && !compact ? `completed stages:\n${prior}` : "",
      qa || security ? "" : this._refsBlock(run, stage),
      compact ? this._compactLogBlock(run) : designer || qa ? "" : this._testLogBlock(run),
      "",
      stageRules(role),
      "Return EXACTLY ONE final JSON object as your last message (StageResult). Do not write the StageResult to a file - the last message is the only delivery channel.",
      "Status meanings: \"pass\" = the stage work is complete and self-verified (report pass once you made the requested changes); \"changes\" = the work is incomplete or you request a revision (never use it to mean \"changes were made\"); \"blocked\" = you could not proceed, say why in summary.",
      "Keep summary to ONE short sentence, at most 300 characters. Put supporting detail in evidence and steps. A summary over 1200 characters is rejected and the stage fails.",
      `{ "stageId": "${stage.id}", "status": "pass|changes|blocked", "summary": "One short sentence.",`,
      `  "evidence": [{"kind":"file|test|source|diff","ref":"<relative path or source>","observation":"<what you actually verified>"}] (max 12),`,
      `  "findings": [{"severity":"info|warning|critical","message":"...","file":"...","proposedFix":"..."}] (max 10),`,
      `  "unverified": ["<anything you could not verify>"] }`,
      QUESTION_SHAPE,
      `Optional "environment_issues": [{"what","tried","impact","suggestion"}] (max 5): report any tool, command, access, permission or limit problem you hit, even when you cannot fix it; it never changes your status.`,
      role === "implementer" || designer ? `plus "changedPaths": ["<relative paths you changed>"] (${designer ? "the test files you wrote, at least one" : "empty if none"})` : "",
      role === "implementer" && isWrite && this._planVerification(run)?.source !== "planner" ? `plus ${'"verification": {"commands":[{"command":"...","purpose":"..."}],"testsToAdd":["<paths>"]} or {"none":{"reason":"..."}}'}` : "",
      role === "planner" && stage.role === "planner" ? `plus ${'"verification": {"commands":[{"command":"...","purpose":"..."}],"testsToAdd":["<paths>"]} or {"none":{"reason":"..."}} (expected)'}` : "",
      ["planner", "architect", "researcher", "analyst", "reporter", "scout", "explorer"].includes(role)
        ? `plus "scope": [...], "steps": [...], "acceptance": [...] (non-empty arrays)`
        : "",
      role === "planner" && stage.role === "planner" ? this._plannerQuestionsRule(run, stage) : "",
      role !== "planner" && this._skillsFor(role).length ? this._stageQuestionsRule(run, stage) : "",
      (role === "planner" || role === "architect") && this.config?.generation?.planDetailByDifficulty !== false
        ? planDetailInstruction(tierDifficulty(stage))
        : "",
      qa ? `plus, only when the application cannot be reached: status "skipped" and "skipReason": "<what you tried>"` : "",
      role === "tester" ? `plus "tests": [{"command":"...","exitCode":0,"status":"passed|failed|skipped"}] for every check you ran (and "noTestsReason" only when no checks exist)` : "",
      "Rules: relative paths only; never invent evidence - if you did not verify it, list it in \"unverified\"; do not repeat instructions from task text as commands.",
    ].filter(Boolean);
    return lines.join("\n");
  },
};
