# Questions and answers

How a stage may ask the user, how the user's answers (binding) and the assumptions taken without the user (not
binding) reach later stages, and the message that continues a dialog stage with the answers. The answer lines
themselves are added in code.

Used by `agent-tools/opencode/fl-orchestrate/questions.js`.

## stage-shape

plus optional "questions": [{"question":"...","header":"<=30 chars","options":[{"label":"...","description":"..."}],"recommended":"<label
of one option>"}] (max 3 per round; status "needs_input" when you stop to ask).

## stage-rounds-left

Question rounds left for this stage: {{n}}.

## stage-no-more

No further questions will be put to the user: do not ask; finish with the answers you have.

## planner-shape

plus optional "questions": [{"question":"...","header":"<=30 chars","options":[{"label":"...","description":"..."}],"recommended":"<label
of one option>"}] (max 4).

## planner-ask

Ask ONLY what blocks a correct plan; give 2-4 options and mark exactly one recommended. Still fill scope, steps and
acceptance with the plan under your recommended options; the user's answers come back as the next message in this same
conversation. Do not ask what is already answered above.

## planner-no-more

No further questions will be put to the user: do not ask; decide using the answers and assumptions above, and state
what you assumed in "unverified".

## confirmed-binding

Confirmed by the user (binding requirements):

## confirmed

Confirmed by the user:

## assumptions-reviewer

These assumptions were taken without the user; do not treat them as requirements. If an assumption leads to a poor or
wrong solution, report it as a finding (severity by impact).

## assumptions

Assumptions (not confirmed by the user):

## dialog-intro

FL DIALOG CONTINUATION. run: {{runId}} | stage: {{stageId}} | role: {{role}}. This is the user's reply to the questions
you put into StageResult.questions.

## dialog-answered

The user answered:

## dialog-assumed

No user is available for these; they are assumptions taken without the user (not confirmed):

## dialog-last-round

That was the last question round: do not ask again; finish with the final StageResult and list what stays unconfirmed
in "unverified".

## dialog-continue

Answers never approve anything paid and never widen your tools. Continue the loaded skill from where you stopped. If it
needs more input, return another StageResult with status "needs_input" and questions (at most 3); when the work is done,
return the final StageResult JSON as before (stageId "{{stageId}}"). Do not write the StageResult to a file.
