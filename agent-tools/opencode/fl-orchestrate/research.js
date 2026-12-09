// fl-orchestrate / research.js
// Parallel read-only research scouts: before a planning stage (planner, architect, researcher, analyst) starts - in a run that
// has a planner stage or two or more stages, never in a single-stage run - up to
// generation.researchers.max read-only children run in parallel on fast free lanes, each with ONE narrow question about
// the repository. Their compact findings ride in the planning stage's handoff (and its evidence refs reach the implementer
// through the references block). The scouts are not stages of the plan: free band only, tools of a non-writing planner
// (rulesetFor denies shell, edit, execute and subagent), counted in limits.maxChildSessionsPerRun and journalled/costed
// like any child. The methods are installed on RunManager.prototype (see the end of runner.js).

import { tierDifficulty } from "./routes.js";

export const RESEARCH_DEFAULT = Object.freeze({ enabled: true, max: 2 });
export const RESEARCH_MAX_SCOUTS = 3;
export const RESEARCH_BLOCK_MAX_CHARS = 3000;
// Preferred lanes of a scout, in order: the fast/code free variants first, then the base lanes (the free-band route search
// turns a base lane into its `-free` variant when a card exists).
export const RESEARCH_LANES = Object.freeze(["fast-free", "code-free", "fast", "code"]);
const PLANNING = new Set(["planner", "architect", "researcher", "analyst"]);

// One narrow angle per scout, in the order they are used (max 3 scouts).
export const RESEARCH_ANGLES = Object.freeze([
  { id: "locate", question: "Which files, functions and symbols does this task touch or depend on? Locate them with glob/grep and read the relevant parts; report paths with one line each on what they do." },
  { id: "tests", question: "How is the affected area tested and what conventions apply? Find the existing tests next to it, the commands that run them (package.json scripts, Makefile, pytest/tox config) and the project instruction files (AGENTS.md, CLAUDE.md, README, CONTRIBUTING) that matter for this change." },
  { id: "callers", question: "Who uses the code this task touches? Find its direct callers, importers, configuration and documentation references, so the plan knows what else a change could affect." },
]);

const clip = (value, n) => String(value ?? "").replace(/\s+/g, " ").trim().slice(0, n);
const PATH_HINT = /(?<![\w./@:-])((?:[\w.-]+\/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,5}|(?:[\w.-]+\/)+[\w.-]*)(?![\w-])/g;

// Path-like tokens of the task text (at most 6): where a scout may start. Hints only, never a scope.
export function taskPathHints(task) {
  const out = [];
  for (const match of String(task ?? "").matchAll(PATH_HINT)) {
    const p = match[1].replace(/[.,;:]+$/, "");
    if (!p || p.length > 120 || /^\d+(\.\d+)*$/.test(p) || /^(?:e\.g|i\.e|etc)\.?$/i.test(p) || p.includes("..")) continue;
    if (!out.includes(p)) out.push(p);
    if (out.length >= 6) break;
  }
  return out;
}

export function researchConfig(config) {
  const cfg = { ...RESEARCH_DEFAULT, ...(config?.generation?.researchers ?? {}) };
  const max = Number.isInteger(cfg.max) ? Math.min(Math.max(cfg.max, 0), RESEARCH_MAX_SCOUTS) : RESEARCH_DEFAULT.max;
  return { enabled: cfg.enabled !== false, max };
}

export const researchMethods = {
  // A planning stage that has not had its scouts yet. Without a classification only a heavy stage gets them; a classified
  // task gets them unless it is light.
  _researchApplies(run, stage) {
    const cfg = researchConfig(this.config);
    if (!cfg.enabled || cfg.max < 1 || run._dry || run._cancelRequested || stage.researchDone || stage.side || stage.dialog?.childID) return false;
    if (!PLANNING.has(stage.role) || stage.status === "passed") return false;
    // Scouts only pay off when the run has a plan to feed: a planner stage, or two or more stages. A run of a single stage
    // (one research stage answering a question, --direct) gets none: the stage reads the repository itself.
    const own = run.stages.filter((s) => !s.side);
    if (!own.some((s) => s.role === "planner") && own.length < 2) return false;
    const info = run.taskInfo;
    if (info) return info.difficulty !== "light";
    return tierDifficulty(stage) === "heavy";
  },

  _researchText(run, stage, angle) {
    const hints = taskPathHints(run.task);
    return [
      "You are a read-only research scout for the planner of this run. Answer ONE narrow question about the repository. Do not plan, do not propose or make changes, do not run commands; use only read, glob and grep.",
      `question (${angle.id}): ${angle.question}`,
      `stage the findings are for: ${clip(stage.purpose, 300)}`,
      hints.length ? `start from (hints from the task text, may be wrong): ${hints.join(", ")}` : "",
      "Be brief: at most 8 file references. Put the answer in the StageResult: summary = one sentence, evidence = the file refs with what you saw, steps = the key findings (one short line each, max 6), scope = the files/directories you actually examined, acceptance = [\"answered: <the question in a few words>\"], unverified = what you could not find.",
    ].filter(Boolean).join("\n");
  },

  // Runs the scouts in parallel; stores the compact findings on the stage. Never fails the stage: a missing route, a refused
  // dispatch (child cap, budget) or a scout that does not deliver is skipped with a diagnostic.
  async _researchFanout(run, stage) {
    stage.researchDone = true;
    const cfg = researchConfig(this.config);
    // One child session is kept for the planner itself.
    const room = this._childCap() - (run.childSessions ?? 0) - 1;
    const count = Math.min(cfg.max, room, RESEARCH_ANGLES.length);
    if (count < 1) { run.diagnostics.push(`stage ${stage.id}: research scouts skipped (child session cap)`); return; }
    const angles = RESEARCH_ANGLES.slice(0, count);
    const results = await Promise.all(angles.map((angle, i) => this._sideChild(
      run, stage,
      { id: `${stage.id}-scout${i + 1}`, role: "researcher", purpose: `Research: ${angle.id}`, text: this._researchText(run, stage, angle) },
      [() => true],
      { prefer: RESEARCH_LANES },
    ).catch((error) => ({ skipped: clip(error?.message ?? error, 100) }))));
    if (run._cancelRequested) return;
    const research = [];
    const lanes = new Set();
    results.forEach((res, i) => {
      if (res.skipped) { run.diagnostics.push(`stage ${stage.id}: research scout ${angles[i].id} skipped (${res.skipped})`.slice(0, 400)); return; }
      const r = res.side.result;
      if (res.outcome?.kind !== "pass" || !r) {
        run.diagnostics.push(`stage ${stage.id}: research scout ${angles[i].id} did not deliver (${res.outcome?.kind}${res.outcome?.message ? `: ${clip(res.outcome.message, 80)}` : ""})`.slice(0, 400));
        return;
      }
      lanes.add(this._routeName(res.side.lane));
      research.push({
        angle: angles[i].id,
        summary: clip(r.summary, 300),
        evidence: (Array.isArray(r.evidence) ? r.evidence : []).filter((e) => e && typeof e.ref === "string" && e.ref).slice(0, 6)
          .map((e) => ({ ref: clip(e.ref, 160), observation: clip(e.observation, 120) })),
        findings: (Array.isArray(r.steps) ? r.steps : []).slice(0, 6).map((s) => clip(s, 160)).filter(Boolean),
        unverified: (Array.isArray(r.unverified) ? r.unverified : []).slice(0, 3).map((s) => clip(s, 120)).filter(Boolean),
      });
    });
    if (research.length) stage.research = research;
    run.diagnostics.push(`stage ${stage.id}: research fan-out: ${research.length}/${angles.length} read-only scout(s) delivered (${[...lanes].join(", ") || "no route"})`.slice(0, 400));
    this._persist(run);
  },

  // The scouts' findings for the planning stage's handoff, within RESEARCH_BLOCK_MAX_CHARS (the longest scout loses its last
  // line first, so every scout keeps its summary).
  _researchBlock(stage) {
    const list = Array.isArray(stage.research) ? stage.research.map((s) => ({ ...s, lines: [
      ...s.evidence.map((e) => `  - ${e.ref}${e.observation ? `: ${e.observation}` : ""}`),
      ...s.findings.map((f) => `  - ${f}`),
    ] })) : [];
    if (!list.length) return "";
    const head = "research findings from read-only scouts (leads from cheap models, not verified facts: check what you rely on before it goes into the plan):";
    const render = () => [head, ...list.flatMap((s) => [`- [${s.angle}] ${s.summary}`, ...s.lines])].join("\n");
    while (render().length > RESEARCH_BLOCK_MAX_CHARS) {
      const longest = list.reduce((w, s) => (s.lines.length > w.lines.length ? s : w));
      if (!longest.lines.length) break;
      longest.lines.pop();
    }
    return render().slice(0, RESEARCH_BLOCK_MAX_CHARS);
  },
};
