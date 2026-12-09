// fl-orchestrate / questions.js
// Question and answer rounds: recording answers, round markers, routing planner/stage questions to the user, reading the native question tool result.
// Moved out of runner.js unchanged: the methods are installed on RunManager.prototype (see the end of runner.js), so `this` is the RunManager.

import { ERR, QUESTION_LIMITS, classificationConflict, classificationFromAnswers, classificationNotesFor, normalizeQuestion, questionField, readClassificationAnswers } from "./contracts.js";
import { PLANNING_ROLES, REVIEWER_ROLES, WRITE_ROLES } from "./roles.js";

// Questions: how a free-text answer and a no-option assumption are recorded and bounded.
const ANSWER_MAX_CHARS = 2000;
const NO_OPTION_ASSUMPTION = "proceed with the task as written; most conservative reading";
const ANSWERS_BLOCK_MAX_CHARS = 2400;
const RECOMMENDED_SUFFIX = /\s*\(Recommended\)\s*$/i;
// Per-round marker added to the question text shown to the user: ties a question tool call to one round of one run.
const ROUND_MARKER = /\s*\[fl [a-f0-9]{6}\.(\d+)\]\s*$/;
export const roundMarker = (run) => `[fl ${String(run.runId ?? "").replace(/^fl-/, "").replace(/[^a-f0-9]/g, "").slice(0, 6).padEnd(6, "0")}.${run.roundSeq ?? 0}]`;
// Creation time (ms) of a tool part: its own state time, else its message's; null when the host shows none.
function partTime(part, message) {
  const at = [part?.state?.time?.start, part?.state?.time?.end, part?.time?.start, message?.info?.time?.created, message?.time?.created]
    .find((value) => typeof value === "number" && Number.isFinite(value));
  return at ?? null;
}
// Same question despite small rewording by the coordinator: equal, or one is a (>= 20 chars) prefix of the other.
function sameQuestion(a, b) {
  const norm = (v) => String(v ?? "").replace(/\s+/g, " ").trim().toLowerCase();
  const x = norm(a);
  const y = norm(b);
  if (!x || !y) return false;
  if (x === y) return true;
  const [short, long] = x.length <= y.length ? [x, y] : [y, x];
  return short.length >= 20 && long.startsWith(short);
}
// Which question of a question tool call answers each open question (indexes into the call's questions), or null. The tool
// returns no question id, so the coordinator's own wording decides first (equal, or a long prefix); a coordinator that
// translated or paraphrased the text is then matched by header, by the set of option labels and, last, by position (the same
// number of questions, each with the same number of options). No word of any language is read. The fallbacks only apply when
// the call asks exactly the open questions; nothing is matched twice.
function matchAsked(open, rawAsked) {
  const asked = rawAsked.map((q) => ({ text: String(q?.question ?? "").replace(ROUND_MARKER, "").trim(), header: String(q?.header ?? "").trim().toLowerCase(), labels: labelSet(q), count: (Array.isArray(q?.options) ? q.options : []).length }));
  const found = open.map(() => -1);
  const taken = new Set();
  const pass = (test) => open.forEach((question, i) => {
    if (found[i] >= 0) return;
    const at = asked.findIndex((entry, j) => !taken.has(j) && test(question, entry));
    if (at >= 0) { found[i] = at; taken.add(at); }
  });
  pass((question, entry) => sameQuestion(entry.text, question.question));
  if (found.some((i) => i < 0) && asked.length === open.length) {
    pass((question, entry) => entry.header && entry.header === String(question.header ?? "").trim().toLowerCase());
    pass((question, entry) => entry.labels && entry.labels === labelSet(question));
    const at = (list, item) => list.indexOf(item);
    pass((question, entry) => at(open, question) === at(asked, entry) && entry.count === (question.options ?? []).length);
  }
  return found.every((i) => i >= 0) ? found : null;
}
const labelOf = (o) => String(typeof o === "string" ? o : o?.label ?? "").replace(RECOMMENDED_SUFFIX, "").trim();
const labelSet = (q) => {
  const labels = (Array.isArray(q?.options) ? q.options : []).map((o) => labelOf(o).toLowerCase()).filter(Boolean);
  return labels.length ? [...labels].sort().join("|") : "";
};
// A returned answer label in the coordinator's wording -> the label of the open question (same position), when it is not one already.
function openLabel(question, rawQuestion, label) {
  const mine = (question.options ?? []).map((o) => o.label);
  if (mine.some((l) => l.toLowerCase() === label.toLowerCase())) return label;
  const theirs = (Array.isArray(rawQuestion?.options) ? rawQuestion.options : []).map(labelOf);
  const at = theirs.findIndex((l) => l.toLowerCase() === label.toLowerCase());
  return at >= 0 && theirs.length === mine.length ? mine[at] : label;
}

// Best-effort parse of the question tool's output text: User has answered your questions: "<q>"="<a1>, <a2>", "<q2>"="...".
function parseQuestionOutput(text, asked) {
  if (!asked.length || !text) return null;
  const marks = [];
  let from = 0;
  for (const question of asked) {
    const mark = `"${question}"="`;
    const at = text.indexOf(mark, from);
    if (at < 0) return null;
    marks.push({ at, start: at + mark.length });
    from = at + mark.length;
  }
  return asked.map((_, i) => {
    const end = i + 1 < marks.length ? marks[i + 1].at : text.length;
    const value = text.slice(marks[i].start, end).replace(/\.\s*You can now continue[\s\S]*$/, "").replace(/"[,\s]*$/, "").trim();
    if (!value || value === "Unanswered") return [];
    return value.split(", ").map((x) => x.trim()).filter(Boolean);
  });
}
// A COMPLETED native `question` tool part -> { asked: [question text], answers: Array<Array<string>> } or null.
// 2.x part.state: { status: "completed", input: { questions }, content: [{type:"text", text}], metadata }; 1.x:
// { status, input, output, metadata }. The structured answers are state.metadata.answers (one string array per question);
// when absent the output/content text is parsed.
export function readQuestionToolPart(part) {
  const state = part?.state;
  if (!state || state.status !== "completed") return null;
  const asked = Array.isArray(state.input?.questions) ? state.input.questions.map((q) => String(q?.question ?? "")) : [];
  let answers = state.metadata?.answers;
  if (!(Array.isArray(answers) && answers.every((entry) => Array.isArray(entry) && entry.every((x) => typeof x === "string")))) {
    const text = typeof state.output === "string" ? state.output
      : Array.isArray(state.content) ? state.content.filter((c) => c?.type === "text" && typeof c.text === "string").map((c) => c.text).join("\n") : "";
    answers = parseQuestionOutput(text, asked);
  }
  return answers ? { asked, answers } : null;
}


// The kind question again, for a kept "change files: no" answer (the only answer a kind can contradict: a change needs files
// to change): only the read-only kinds, a compatible recommended kind (the assessment's own when it fits, else research) and
// one short sentence saying why it is asked again. With "change files: yes" every kind fits and the question is unchanged.
const READ_ONLY_KINDS = Object.freeze(["research", "review", "plan", "debug"]);
const KIND_HINT = Object.freeze({ research: "read and report, no edits", review: "review existing work, no edits", plan: "plan only, no edits", debug: "find the cause of a problem" });
const KIND_WHY = "Asked again: you said the task must not change files, so only kinds that do not change files are offered.";
export function compatibleKindQuestion(original, writes) {
  if (writes !== false) return original;
  let options = (original.options ?? []).filter((option) => READ_ONLY_KINDS.includes(option.value));
  if (!options.length) options = READ_ONLY_KINDS.map((kind) => ({ label: kind, value: kind, description: KIND_HINT[kind] }));
  const preferred = options.find((option) => option.value === "research");
  const recommended = options.find((option) => option.label === original.recommended)?.label ?? preferred?.label ?? options[0].label;
  const base = String(original.question).slice(0, Math.max(40, QUESTION_LIMITS.maxQuestionChars - KIND_WHY.length - 1));
  return { ...original, question: `${base} ${KIND_WHY}`, options, recommended };
}
// Every text the kind question of a run can have shown (original, narrowed): to find its old answers.
const kindQuestionTexts = (original) => [original.question, compatibleKindQuestion(original, false).question];

export const questionMethods = {
  _questionMode() {
    return this.config?.questions?.mode === "recommended" ? "recommended" : "ask";
  },

  _awaitingAnswerRun(sessionID) {
    return [...this.runs.values()].find((run) => run.parentSessionID === sessionID && run.state === "awaiting_answer") ?? null;
  },

  _assumptionFor(question, run) {
    const recommended = question.recommended ? [question.recommended] : null;
    return {
      id: question.id, question: question.question, answer: recommended ?? [NO_OPTION_ASSUMPTION], source: "assumption",
      via: recommended ? "recommended" : "no_option", askedBy: question.source, round: run.questionRounds ?? 0,
    };
  },

  // A question round opens (or re-opens): only question tool calls created after this moment (or, when the host shows no
  // time, carrying this round's marker) can answer it. Answers of earlier rounds or earlier runs never match.
  _openRound(run) {
    run.roundSeq = (run.roundSeq ?? 0) + 1;
    run.roundOpenedAt = Date.now();
  },

  // The question as it must be asked now: a kind question is narrowed to the kinds that fit the user's "change files" answer.
  _kindFit(run, question) {
    const writes = run.classificationPartial?.writes;
    return questionField(question) === "kind" && typeof writes === "boolean" ? compatibleKindQuestion(question, writes) : question;
  },

  _pushClassificationQuestion(run, question) {
    (run.questions ??= []).push({ ...question, id: `q${(run.questionSeq = (run.questionSeq ?? 0) + 1)}`, round: run.questionRounds ?? 1 });
  },

  // A kind question that stays open while the writes answer is known: narrow it (the user must not be offered a kind that
  // contradicts what they already said).
  _narrowOpenKind(run) {
    if (run.classificationPartial?.writes !== false) return;
    const original = (run.classificationQuestions ?? []).find((question) => questionField(question) === "kind");
    if (!original) return;
    const texts = new Set(kindQuestionTexts(original));
    if (!(run.questions ?? []).some((question) => question.source === "assessment" && texts.has(question.question))) return;
    const narrowed = compatibleKindQuestion(original, run.classificationPartial.writes);
    // In place: the questions keep their order (kind, writes, difficulty).
    run.questions = run.questions.map((question) => (question.source === "assessment" && texts.has(question.question)
      ? { ...narrowed, id: `q${(run.questionSeq = (run.questionSeq ?? 0) + 1)}`, round: run.questionRounds ?? 1 } : question));
  },

  // Re-asks the given classification questions: reopens them, drops their earlier answers, says why. A kind question comes
  // back narrowed to the kinds that fit a known "change files" answer (which is only dropped when `fields` has writes).
  _reaskClassification(run, fields, why) {
    run.classificationReasks = (run.classificationReasks ?? 0) + 1;
    const partial = { ...(run.classificationPartial ?? {}) };
    for (const field of fields) delete partial[field];
    run.classificationPartial = partial;
    if (run.classificationNotes) for (const field of fields) delete run.classificationNotes[field];
    const originals = (run.classificationQuestions ?? []).filter((question) => fields.includes(questionField(question)));
    const dropTexts = new Set(originals.flatMap((question) => (questionField(question) === "kind" ? kindQuestionTexts(question) : [question.question])));
    run.answers = (run.answers ?? []).filter((entry) => !(entry.askedBy === "assessment" && dropTexts.has(entry.question)));
    run.questions = (run.questions ?? []).filter((question) => !(question.source === "assessment" && dropTexts.has(question.question)));
    for (const question of originals) this._pushClassificationQuestion(run, this._kindFit(run, question));
    run.awaitingClassification = true;
    if (run.classificationReasks > 3) {
      run.state = "blocked";
      run.questions = [];
      run.diagnostics.push("the classification answers stayed unreadable or contradictory after several tries");
      return { report: this._report(run, `your answers could not be turned into a classification (${why}); start a new run with a clearer brief`) };
    }
    this._openRound(run);
    run.state = "awaiting_answer";
    this._startPause(run);
    run.updatedAt = this.now();
    this._persist(run);
    return { report: this._report(run, `the classification is not settled: ${why}. Answer the open question(s) again`) };
  },

  // The classification questions were answered (one plain message applies to all open questions): an offered option or a
  // canonical token gives the field's value; anything else is free text, kept in run.classificationNotes for the classifier
  // model (nothing is parsed by words). Returns the answers that count, the fields that stay open and the conflict, if any.
  _readClassificationRound(run, answered) {
    const read = readClassificationAnswers(answered.map(({ question }) => question), answered.map(({ question, answer }) => ({ question: question.question, answer })));
    const partial = { ...(run.classificationPartial ?? {}), ...read.values };
    const notes = { ...(run.classificationNotes ?? {}) };
    for (const field of Object.keys(read.values)) delete notes[field];
    for (const [field, text] of Object.entries(read.notes)) { notes[field] = text; delete partial[field]; }
    const conflict = classificationConflict(partial);
    const keep = [];
    const stillOpen = [];
    for (const entry of answered) {
      const field = questionField(entry.question);
      if (!field) keep.push(entry);
      else if (read.values[field] !== undefined && !(conflict && field === "kind")) keep.push(entry);
      else if (read.notes[field] !== undefined) keep.push(entry);
      else stillOpen.push(field);
    }
    // The user's own "change files" answer is their intent and sticks; only the kind is asked again (narrowed to fit).
    if (conflict) delete partial.kind;
    run.classificationPartial = partial;
    run.classificationNotes = notes;
    return { keep, stillOpen, conflict };
  },

  // What the door is asked after the classification answers: all three fields settled -> context.classification; otherwise the
  // user's answers as context.classification_notes (an offered option with its value, free text without): the classifier reads them.
  _classificationRequest(run, answers) {
    const partial = run.classificationPartial;
    const classification = partial && partial.kind && typeof partial.writes === "boolean" && partial.difficulty && !classificationConflict(partial)
      ? { kind: partial.kind, writes: partial.writes, difficulty: partial.difficulty }
      : classificationFromAnswers(run.classificationQuestions, answers);
    return { classification, notes: classification ? [] : classificationNotesFor(partial, run.classificationNotes) };
  },

  // The free text needs the classifier and there is none: those fields stay unresolved and their questions come back with
  // their options (nothing is parsed by words).
  _reaskFreeText(run) {
    return this._reaskClassification(run, Object.keys(run.classificationNotes), "the classifier that reads free-text answers is not available, so choose one of the offered options");
  },

  _recordAnswers(run, entries) {
    run.answers = [...(run.answers ?? []), ...entries].slice(-64);
  },

  // Routes freshly raised questions (normalized, without ids). "wait": the run is now awaiting_answer. "proceed": the
  // questions were answered by assumptions (mode recommended, or the per-run question rounds are used up) and recorded.
  // always: the questions are asked even in questions.mode recommended (classification); when they cannot be asked
  // (rounds used up) the verdict is "exhausted", never an assumption.
  // stage + strict (dialog): the rounds of a stage whose role has stageSkills count per STAGE against
  // limits.maxSkillQuestionRounds; a dialog (status needs_input, or a skill stage) in mode ask that has used its rounds is
  // "exhausted" - never an assumption.
  _routeQuestions(run, questions, { always = false, stage = null, strict = false } = {}) {
    const fresh = questions.slice(0, QUESTION_LIMITS.maxQuestions)
      .map((question) => ({ ...question, id: `q${(run.questionSeq = (run.questionSeq ?? 0) + 1)}` }));
    if (!fresh.length) return "proceed";
    if (stage) stage.dialogQids = fresh.map((question) => question.id);
    const skillStage = stage && this._skillsFor(stage.role).length > 0;
    const used = skillStage ? (stage.dialogRounds ?? 0) : (run.questionRounds ?? 0);
    const cap = skillStage ? this.limits.maxSkillQuestionRounds : this.limits.maxQuestionRounds;
    const askable = (always || this._questionMode() === "ask") && used < cap;
    if (!askable) {
      if (always || ((strict || skillStage) && this._questionMode() === "ask")) return "exhausted";
      this._recordAnswers(run, fresh.map((question) => this._assumptionFor(question, run)));
      return "proceed";
    }
    if (skillStage) stage.dialogRounds = (stage.dialogRounds ?? 0) + 1;
    if (run.state === "awaiting_answer") {
      // Another stage of the same batch asked meanwhile: same round.
      run.questions = [...(run.questions ?? []), ...fresh.map((question) => ({ ...question, round: run.questionRounds }))].slice(0, 8);
      return "wait";
    }
    run.questionRounds = (run.questionRounds ?? 0) + 1;
    run.questions = fresh.map((question) => ({ ...question, round: run.questionRounds }));
    this._openRound(run);
    run.state = "awaiting_answer";
    this._startPause(run);
    run.updatedAt = this.now();
    return "wait";
  },

  // A stage (any role) returned questions (or status needs_input). "wait" -> the run is awaiting_answer and the stage
  // continues in the same child session once answered; "proceed" -> assumed; "exhausted" -> the rounds are used up.
  _stageQuestions(run, stage, role, asked, needsInput = false) {
    const source = role === "planner" ? "planner" : role;
    const questions = asked.map((raw) => normalizeQuestion(raw, source, "")).filter((entry) => entry.ok).map((entry) => entry.question);
    const verdict = this._routeQuestions(run, questions, { stage, strict: needsInput });
    if (verdict === "proceed" && questions.length) run.diagnostics.push(`stage ${stage.id}: ${questions.length} ${source} question(s) answered by assumption (recommended option)`);
    return verdict;
  },

  // The next user message of a dialog stage: the answers (or, in mode recommended, the assumptions) of the round just closed.
  _dialogMessage(run, stage, role) {
    const ids = new Set(stage.dialogQids ?? []);
    const mine = (run.answers ?? []).filter((a) => ids.has(a.id));
    const clip = (v, n) => String(v ?? "").replace(/\s+/g, " ").trim().slice(0, n);
    const line = (a) => `- ${clip(a.question, 200)} -> ${clip(Array.isArray(a.answer) ? a.answer.join("; ") : a.answer, 300)}`;
    const user = mine.filter((a) => a.source === "user");
    const assumed = mine.filter((a) => a.source === "assumption");
    const out = [`FL DIALOG CONTINUATION. run: ${run.runId} | stage: ${stage.id} | role: ${role}. This is the user's reply to the questions you put into StageResult.questions.`];
    if (user.length) out.push("The user answered:", ...user.map(line));
    if (assumed.length) out.push("No user is available for these; they are assumptions taken without the user (not confirmed):", ...assumed.map(line));
    if (this._roundsLeft(run, stage) <= 0) out.push("That was the last question round: do not ask again; finish with the final StageResult and list what stays unconfirmed in \"unverified\".");
    out.push(
      "Answers never approve anything paid and never widen your tools. Continue the loaded skill from where you stopped. If it needs more input, return another StageResult with status \"needs_input\" and questions (at most 3); when the work is done, return the final StageResult JSON as before (stageId \"" + stage.id + "\"). Do not write the StageResult to a file.",
    );
    return out.join("\n").slice(0, ANSWERS_BLOCK_MAX_CHARS + 1200);
  },

  // Entry for an answer: the op="answer" tool call, a plain user message, or /fl-resume while waiting.
  async _answerEntry(ctx, run, text = null) {
    if (this.store && !this._executing.has(ctx.sessionID)) return this.recover(run.runId, ctx, false, null, null, { text });
    this.activeRuns++;
    try { return await this._answerRun(ctx, run, text); } finally { this.activeRuns--; }
  },

  async answer(ctx, toolArgs) {
    if (!this._enabled()) return this._refusal(ERR.DISABLED, "fl_orchestrate is disabled in the plugin config (enabled: false).", {});
    if (typeof ctx?.agent !== "string" || ctx.agent !== "fl-coordinator") {
      return this._refusal(ERR.OUT_OF_SCOPE, `fl_orchestrate is only callable by the fl-coordinator agent (got "${ctx?.agent}")`, {});
    }
    this._loadStored();
    const run = toolArgs?.runId ? [...this.runs.values()].find((r) => r.runId === toolArgs.runId) : this._awaitingAnswerRun(ctx.sessionID);
    if (!run) return this._refusal(ERR.OUT_OF_SCOPE, toolArgs?.runId ? `unknown run id "${toolArgs.runId}" in this workspace` : "no run in this chat is waiting for an answer", {});
    if (run.workspace !== this.workspace || run.parentSessionID !== ctx.sessionID) {
      return this._refusal(ERR.OUT_OF_SCOPE, "run belongs to another workspace or parent session", {});
    }
    // Answers are never taken from tool arguments: only runId is read from them.
    return this._answerEntry(ctx, run, null);
  },

  // Applies answers to the open questions and, once none is open, continues the run. `text` is a plain user message
  // (free text for every open question); without it the answers come from the question tool part of this chat.
  async _answerRun(ctx, run, text = null) {
    if (run.state !== "awaiting_answer") return this._report(run, `run is not waiting for an answer (state ${run.state})`);
    if (run.activeChildren.size) return this._report(run, "waiting for child termination confirmation");
    let answered;
    let via;
    if (typeof text === "string" && text.trim()) {
      const free = text.trim().slice(0, ANSWER_MAX_CHARS);
      answered = (run.questions ?? []).map((question) => ({ question, answer: [free] }));
      via = "message";
    } else {
      const read = await this._readQuestionAnswers(ctx, run);
      if (!read.ok) return this._report(run, read.note);
      answered = read.answered;
      via = "question_tool";
      (run.answeredCalls ??= []).push(read.callID);
      run.answeredCalls = run.answeredCalls.slice(-32);
    }
    let classificationNote = null;
    let reopened = false;
    if (run.awaitingClassification && answered.length) {
      const round = this._readClassificationRound(run, answered);
      if (round.conflict) {
        const again = this._reaskClassification(run, ["kind"], round.conflict);
        if (run.state === "blocked") return again.report;
        reopened = true;
        classificationNote = `the classification is not settled: ${round.conflict}`;
      } else if (round.stillOpen.length) {
        this._narrowOpenKind(run);
        classificationNote = `could not read ${round.stillOpen.join(", ")} from your answer (nothing is guessed); answer ${round.stillOpen.length === 1 ? "that question" : "those questions"} again`;
        run.classificationReasks = (run.classificationReasks ?? 0) + 1;
        if (run.classificationReasks > 3) {
          run.state = "blocked";
          run.questions = [];
          run.diagnostics.push("the classification answers stayed unreadable after several tries");
          return this._report(run, "your answers could not be turned into a classification; start a new run with a clearer brief");
        }
      }
      answered = round.keep;
    }
    if (!answered.length && !classificationNote) return this._report(run, "no answer was recorded");
    this._recordAnswers(run, answered.map(({ question, answer }) => ({
      id: question.id, question: question.question, answer, source: "user", via, askedBy: question.source, round: question.round ?? run.questionRounds ?? 0,
    })));
    const done = new Set(answered.map(({ question }) => question.id));
    run.questions = (run.questions ?? []).filter((question) => !done.has(question.id));
    run.updatedAt = this.now();
    if (run.questions.length) {
      if (!reopened) this._openRound(run);
      this._persist(run);
      return this._report(run, `${answered.length} answer(s) recorded; ${run.questions.length} question(s) still open${classificationNote ? ` - ${classificationNote}` : ""}`);
    }
    this._endPause(run);
    run.state = "running";
    if (run.awaitingClassification) {
      // These were the classification questions: the plan does not exist yet. Ask the door again with the answers.
      const again = await this._reassess(run);
      if (again.report) { this._releaseWriter(run); return again.report; }
      run.state = "running";
    }
    try {
      await this._executePlan(run);
    } catch (e) {
      run.state = "failed";
      run.diagnostics.push(`runner error: ${String(e?.message ?? e).slice(0, 300)}`);
      this._problem(run, null, { kind: "runner_error", code: "RUNNER_ERROR", message: `runner error: ${String(e?.message ?? e)}` });
    }
    this._releaseWriter(run);
    return this._report(run, "answers recorded; continuing");
  },

  // Reads the answers from the newest unused question tool part of THIS chat whose questions are the open ones.
  async _readQuestionAnswers(ctx, run) {
    const fail = (note) => ({ ok: false, note });
    let messages;
    try {
      const response = await this.v2.session.messages({ sessionID: ctx.sessionID, directory: this.directory, limit: 64 });
      messages = response?.data ?? response;
    } catch {
      return fail("could not read this chat to find the answers; answer by typing a plain message instead");
    }
    const open = run.questions ?? [];
    const used = new Set(run.answeredCalls ?? []);
    const marker = roundMarker(run);
    const openedAt = Number.isFinite(run.roundOpenedAt) ? run.roundOpenedAt : null;
    // Only a question tool call created AFTER this round opened counts (its own time, else its message's; with no time at
    // all the round marker in the question text must match): the same questions asked in an earlier run or round never match.
    const parts = (Array.isArray(messages) ? messages : [])
      .flatMap((message) => (message?.info?.role === "assistant" && Array.isArray(message.parts)
        ? message.parts.map((part) => ({ part, at: partTime(part, message) })) : []))
      .filter(({ part }) => part?.type === "tool" && part.tool === "question" && part.sessionID === ctx.sessionID && !used.has(part.callID))
      .map(({ part, at }) => ({ part, at, texts: Array.isArray(part.state?.input?.questions) ? part.state.input.questions.map((q) => String(q?.question ?? "")) : [] }))
      .filter(({ at, texts }) => {
        if (texts.some((text) => ROUND_MARKER.test(text))) return texts.some((text) => text.includes(marker)); // marked for another round or run: not ours
        return openedAt !== null && at !== null && at >= openedAt;
      })
      .map(({ part }) => part)
      .reverse();
    for (const part of parts) {
      const rawAsked = Array.isArray(part.state?.input?.questions) ? part.state.input.questions : [];
      const indexes = open.length ? matchAsked(open, rawAsked) : null;
      if (!indexes) continue;
      const status = part.state?.status;
      if (status === "error") return fail("the question was dismissed or rejected, so no answer was recorded; the user can answer by typing a plain message");
      if (status !== "completed") return fail("the question has not been answered yet");
      const read = readQuestionToolPart(part);
      if (!read) return fail("the question tool result could not be read; the user can answer by typing a plain message");
      const answered = [];
      open.forEach((question, i) => {
        const answer = (read.answers[indexes[i]] ?? []).map((a) => openLabel(question, rawAsked[indexes[i]], String(a).replace(RECOMMENDED_SUFFIX, "").trim().slice(0, 500))).filter(Boolean).slice(0, 6);
        if (answer.length) answered.push({ question, answer });
      });
      if (!answered.length) return fail("the question tool returned no answers; the user can answer by typing a plain message");
      return { ok: true, answered, callID: part.callID };
    }
    return fail("no answered question tool call matching the open questions was found in this chat; call the question tool once with the listed questions, then op=\"answer\" again, or answer by typing a plain message");
  },

  // Question rounds still open for this stage: per stage against limits.maxSkillQuestionRounds when its role has skills, else
  // per run against limits.maxQuestionRounds.
  _roundsLeft(run, stage) {
    if (this._questionMode() !== "ask") return 0;
    if (stage && this._skillsFor(stage.role).length) return Math.max(0, this.limits.maxSkillQuestionRounds - (stage.dialogRounds ?? 0));
    return Math.max(0, this.limits.maxQuestionRounds - (run.questionRounds ?? 0));
  },

  _stageQuestionsRule(run, stage) {
    return [
      'plus optional "questions": [{"question":"...","header":"<=30 chars","options":[{"label":"...","description":"..."}],"recommended":"<label of one option>"}] (max 3 per round; status "needs_input" when you stop to ask).',
      this._roundsLeft(run, stage) > 0
        ? `Question rounds left for this stage: ${this._roundsLeft(run, stage)}.`
        : "No further questions will be put to the user: do not ask; finish with the answers you have.",
    ].join(" ");
  },

  _plannerQuestionsRule(run, stage = null) {
    const left = this._roundsLeft(run, stage) > 0;
    return [
      'plus optional "questions": [{"question":"...","header":"<=30 chars","options":[{"label":"...","description":"..."}],"recommended":"<label of one option>"}] (max 4).',
      left
        ? "Ask ONLY what blocks a correct plan; give 2-4 options and mark exactly one recommended. Still fill scope, steps and acceptance with the plan under your recommended options; the user's answers come back as the next message in this same conversation. Do not ask what is already answered above."
        : "No further questions will be put to the user: do not ask; decide using the answers and assumptions above, and state what you assumed in \"unverified\".",
    ].join(" ");
  },

  // Answers of the user (binding) and assumptions (not confirmed by the user) for a stage handoff. The reviewer gets the
  // assumptions as challengeable, not as requirements.
  _answersBlock(run, role) {
    const answers = Array.isArray(run.answers) ? run.answers : [];
    if (!answers.length) return "";
    const showsAnswers = PLANNING_ROLES.has(role) ? !["scout", "explorer"].includes(role) : WRITE_ROLES.has(role) || REVIEWER_ROLES.has(role);
    if (!showsAnswers) return "";
    const clip = (v, n) => String(v ?? "").replace(/\s+/g, " ").trim().slice(0, n);
    const line = (a) => `- ${clip(a.question, 200)} -> ${clip(Array.isArray(a.answer) ? a.answer.join("; ") : a.answer, 300)}`;
    const user = answers.filter((a) => a.source === "user");
    const assumed = answers.filter((a) => a.source === "assumption");
    const out = [];
    if (user.length) out.push(REVIEWER_ROLES.has(role) ? "Confirmed by the user (binding requirements):" : "Confirmed by the user:", ...user.map(line));
    if (assumed.length) {
      out.push(REVIEWER_ROLES.has(role)
        ? "These assumptions were taken without the user; do not treat them as requirements. If an assumption leads to a poor or wrong solution, report it as a finding (severity by impact)."
        : "Assumptions (not confirmed by the user):", ...assumed.map(line));
    }
    return out.join("\n").slice(0, ANSWERS_BLOCK_MAX_CHARS);
  },
};
