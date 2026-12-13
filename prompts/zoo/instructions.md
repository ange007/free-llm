# Zoo Code / Roo Code: custom instructions

Instructions every mode reads, for Zoo Code or Roo Code connected to a free-llm gateway (and optionally a local
model). `agent-tools/zoo/build-import.py` puts them into the settings import file; a section of the same name in an
overlay directory replaces this one.

## custom

LANGUAGE: write every message to the user in the language the user writes in. Code, code comments, commit messages
and identifiers stay in English.

TOOL ERRORS: if a tool fails twice with the same error, do not call it again. Tell the user what failed and continue
with what you already have.

FINISHING: deliver the final answer only through the attempt_completion tool.

RETRIES: after 3 failed attempts at the same goal, even with different errors, stop trying variants. Find the cause
first; if it is still unclear, report what you tried and ask the user. Never replace an official install method with
a hand-made one without asking.

LARGE FILES: search_files first, then read_file with offset/limit.

MODELS: modes run on different models. A local model (code, ask) has a small context and no quota; free-llm lanes
(orchestrator, architect, debug, review) are free models behind the gateway. On 429, quota or a timeout from a lane:
wait and retry, or report it; never ask to switch to a paid model.

PROJECT RULES: if AGENTS.md exists in the project root, follow it.
