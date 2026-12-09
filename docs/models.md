# Models

> **Historical snapshot (dated 2026-08-04).** The figures below were true then and are not kept up to date; the registry [`litellm/providers-registry.json`](../litellm/providers-registry.json) is current.

## Quality index

Source: <https://artificialanalysis.ai/leaderboards/models>, read 2026-08-04.
Higher is better. **Bold** = we can use it for free right now.

| Model | Index | Free for us? |
|---|---|---|
| Claude Opus 5 (max) | 61 | paid only |
| GPT-5.6 Sol (max) | 59 | paid only |
| GPT-5.6 Terra (max) | 55 | paid only |
| **GLM-5.2 (max)** | **51** | yes, NVIDIA NIM — but unstable, see log |
| **Gemini 3.5 Flash** | **50** | yes, Google direct |
| **Gemini 3.6 Flash** | 50 | yes on paper — **hangs, do not use** |
| Qwen3.7 Max | 46 | no |
| Qwen3.6 Plus | 40 | no |
| **Nemotron 3 Ultra 550B** | **38** | yes, NVIDIA NIM + OpenRouter |
| GLM-5.2 (non-reasoning) | 34 | — |
| Qwen3.5 122B A10B | 32 | no |
| **Mistral Medium 3.5** | **30** | yes, Mistral |
| **Gemma 4 31B** | **29** | yes, Google (14,400/day) + OpenRouter |
| Ling-2.6-1T | 26 | — |
| **Nemotron 3 Super 120B** | 25 | yes, OpenRouter/NVIDIA |
| gpt-oss-120b (high) | 24 | Cerebras only (needs card) |
| **Gemma 4 12B** | 22 | yes |
| **Mistral Small 4** | 20 | yes |
| **Devstral 2** | 19 | yes, Mistral |
| Nemotron Cascade 2 30B | 18 | — |
| **Mistral Large 3** | **16** | yes — but weaker than Mistral *Medium*, don't be fooled by the name |
| **gpt-oss-20b** | 15 | yes, OpenRouter |
| Ling 2.6 Flash | 14 | — |
| **Llama 3.3 70B** | **9** | yes, Groq — near-useless for agent work |

Not on the leaderboard: Poolside Laguna, Codestral, Ling 3.0, DeepSeek V4
(V4 Pro is priced like a mid-tier paid model on OpenRouter: $0.435/$0.87 per
1M, so presumably capable — unmeasured by AA).

## Our own measurements

Latency through the LiteLLM proxy at <gateway>:4000, trivial prompt
("say ok"), 2026-08-04. These are end-to-end including fallback hops.

| Alias / model | Latency | Note |
|---|---|---|
| `bulk` → gemma-4-31b-it (Google) | **1.4s** | fastest usable tier |
| `smart-reserve` → nemotron-3-ultra (NVIDIA) | **1.4s** | vs 10-21s for the same model via OpenRouter |
| `reasoning` → nemotron-3-ultra (NVIDIA) | 3.1s | |
| `review` → Gemini 3.5 → nemotron | 4.5s | includes the Gemini 503 failover |
| `mistral` → mistral-medium-latest | 1s | |
| `devstral` → devstral-medium-latest | 4s | |
| `agent` → local qwen3:8b | 14s | CPU inference |
| `deep-review` → deepseek-v4-pro (NVIDIA) | **75-85s** | same warm and cold; NVIDIA was unstable |
| `glm` → GLM-5.2 (NVIDIA) | **timeout 130s** | never answered; retry later |
| gemini-3.6-flash (direct) | **timeout 60s ×2** | consistently hangs — removed from config |

Before this rework a smart-tier call cost **30-60s** (18-37s waiting on a
Gemini 503, then 10-21s on OpenRouter nemotron). Now 1.4-4.5s.

## Tool-calling — verified with a real `tools` payload

Never trust the advertised capability. A model that emits JSON-shaped text in
`content` instead of a structured `tool_calls` / `functionCall` is useless for
an agent.

| Model | Tool-calling | How verified |
|---|---|---|
| nemotron-3-ultra-550b | **yes** | `tool_calls` array, via both NVIDIA and OpenRouter |
| gemma-4-31b-it | **yes** | `functionCall`, Google native API |
| gemma-4-26b-a4b-it | **yes** | `functionCall` |
| mistral-medium-latest | **yes** | `tool_calls` |
| mistral-large-latest | **yes** | `tool_calls` |
| codestral-latest | **yes** | `tool_calls` |
| devstral-medium-latest | **yes** | `tool_calls` |
| deepseek-v4-pro | **yes** | `tool_calls`, 2 runs |
| qwen3:8b (local) | yes | tested earlier |
| **qwen2.5-coder:7b (local)** | **NO — broken** | returns JSON as plain text. Known upstream Ollama template bug, not fixable by config. |
| llama-3.3-70b (Groq) | untested | endpoint returns 200; index 9 so not worth wiring up |

Also: all free OpenRouter models advertise `tools` + `reasoning` in
`supported_parameters`. That flag is not evidence — test it.

## Free OpenRouter catalogue snapshot (17 models, 2026-08-04)

Ordered by context length. All share the same 50/day (1000/day with credit) cap.

```
nvidia/nemotron-3-ultra-550b-a55b:free              1,000,000  tools+reasoning
inclusionai/ling-3.0-flash:free                       262,144
poolside/laguna-s-2.1:free                            262,144  code-focused
poolside/laguna-xs-2.1:free                           262,144  code-focused
google/gemma-4-26b-a4b-it:free                        262,144  multimodal (text+image+video)
google/gemma-4-31b-it:free                            262,144  multimodal
nvidia/nemotron-3-super-120b-a12b:free                262,144
cohere/north-mini-code:free                           256,000  code-focused
nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free    256,000  multimodal incl. audio
nvidia/nemotron-3-nano-30b-a3b:free                   256,000
openrouter/free                                       200,000  auto-router over free models
openai/gpt-oss-20b:free                               131,072
nvidia/nemotron-nano-12b-v2-vl:free                   128,000  multimodal
nvidia/nemotron-nano-9b-v2:free                       128,000
nvidia/nemotron-3.5-content-safety:free               128,000  no tools
google/lyria-3-pro-preview                          1,048,576  audio output, not chat
google/lyria-3-clip-preview                         1,048,576  audio output, not chat
```

Untried and possibly interesting: `openrouter/free` (auto-router),
`poolside/laguna-*` (code-specialised, absent from the leaderboard),
`cohere/north-mini-code`, `inclusionai/ling-3.0-flash`.

### Quality measured per model, not per alias

`model-score` runs the same four tasks as the older alias bench did, but **straight at the provider and one model
at a time**, so the score belongs to the model rather than to whatever chain an alias resolves to. Keys
in `bench.json` are `service|model`, and the catalogue reads exactly those. `node` was installed on the
proxy host for the code task — without it the task was honestly marked "nothing to check with" instead
of counting as a failure.

Measured 2026-08-07 — score / four tasks / total time:

    codestral-2508                4/4  ++++   1397 ms
    gemini-3.5-flash-lite         4/4  ++++   2190 ms
    gemini-3.5-flash              4/4  ++++   8534 ms
    nemotron-3-super-120b @nim    4/4  ++++  14144 ms
    gemini-3.6-flash              4/4  ++++  18639 ms
    nemotron-3-ultra @openrouter  4/4  ++++  26005 ms
    deepseek-v4-pro               4/4  ++++  27281 ms
    nemotron-3-ultra @nim         4/4  ++++  29553 ms
    mistral-medium-3.5            3/4  +++-   2091 ms
    gemma-4-31b-it                1/4  ---+  30738 ms

Two conclusions, the second more important than the first.

**gemma-4-31b-it scores 1/4.** It failed the code task, the off-by-one hunt and the JSON format, and
passed only the logic one — while being the primary model of the `bulk` tier in the live config. The
bench veto was extended to every tier: mechanical work also has to come out correct, or somebody redoes it.

**Our bench cannot rank strong models.** Eight of ten scored 4/4 — the tasks are too easy to separate the
top. So it is a filter (it catches the weak: gemma 1/4, mistral 3/4), not a ranking. For an algorithm to
genuinely pick "the best", a harder set is needed: multi-step tasks with tool calls, long context, real
tasks from a repository. Until then, human judgement and an external index stay necessary for the top
tier, and the algorithm does well what it is good at: dropping the unavailable, the dead and the weak,
and picking the faster provider for the same model.

### A quality index from BenchLM instead of a hand-typed table

A machine-readable source: **BenchLM.ai** — `https://benchlm.ai/data/models.json`, no key (licence: see *Third-party data* in the README),
380 models, synced 7 August 2026. The important part: **scores per category** — coding, reasoning,
agentic, knowledge, math, instructionFollowing — plus context, prices, speed and a provenance marker
(official / verified / reported / estimated), and a separate "verified" rating from a stricter source.
Collected by `quality-index-build` into `/etc/litellm/quality-index.json`.

What it changed against the 23-row table typed by hand from artificialanalysis (which has no API):

    Nemotron 3 Ultra    overall 54   reasoning 79.8   coding 48.4   agentic 27.3
    Gemini 3.6 Flash    overall 69   coding 61.9      agentic 82.3
    GLM-5.2             overall 70   coding 50.3      agentic 81.0   (unavailable)
    DeepSeek V4 Pro     overall 49   coding 43.3      agentic 49.4
    Ling 3.0 Flash      overall 53   coding 42.2      agentic 54.0
    Gemma 4 31B         overall 46   coding 18.5                     (our bench: 1/4 — agrees)

Each tier is now judged by **its own** category: `plan` on reasoning, `code` and `review` on coding,
`reasoning` on agentic (our loop is multi-step tool calling), the rest on the overall score. Overridden
per tier with `tiers.<tier>.rating_category`. Thresholds were rescaled to 0..100.

And the point of it: after that, the selection **converged on the config we already had** for `plan` —
nemotron-3-ultra @nim, reasoning 80%, score 0.83. The human choice had data behind it that the index had
not been able to see.

Five mistakes found along the way, all mine:

1. The catalogue normalised names to `gemini-3.6-flash` and the collector to `gemini3.6flash` — the keys
   never met, so coverage would have been zero and invisible.
2. The hand-typed rows used the artificialanalysis scale (max 61), the new ones 0..100. Mixed in one
   file, a typed "38" meant 38% instead of 62%. They are rescaled on import now.
3. The hand-typed rows **overrode** the source, so one number typed once beat "reasoning 79.8, coding
   48.4". They only fill gaps now — and 4 of 23 remain.
4. Their keys were not normalised, so the filter from point 3 could not see them.
5. The quality threshold was compared against the overall score while ranking used the category. Because
   of that, nemotron-3-ultra with reasoning 79.8 failed to qualify for `plan`, on an overall of 54.

From practice: `min_quality: 65` for `review` is unreachable — the best coding score among available free
models is 61.9 (gemini-3.6-flash), so the threshold was lowered to 55. And `minimaxai/minimax-m3`
(agentic 63) wins `reasoning` over nemotron-3-ultra precisely because the latter is agentic **27.3** with
reasoning 79.8. Different categories, different models; a single number never showed that.

Source: BenchLM.ai (https://benchlm.ai), retrieved 2026-08-07. The data was published as MIT then;
as read on 2026-09-23 it is CC BY-NC 4.0. See *Third-party data* in the README.

### An empty category is not "no data"

BenchLM leaves a category empty when there are too few benchmarks to average, while the raw results are
still in the record. That made `gemma-4-26b` look acceptable for `reasoning` (agentic empty) when its raw
numbers — `aaAgenticIndex 10.97`, `tau2Bench 43.6` — say the opposite.

`quality-index-build` now fills empty categories from the raw benchmarks: for each candidate benchmark a
least-squares line is fitted across models that have both the benchmark and a published category, and a
model takes the first benchmark it actually has. A single "widest coverage" predictor does not work: for
agentic the best coverage was `terminalBench2`, while the models missing the category have
`aaAgenticIndex` and `tau2Bench`.

    agentic    imputed for 84 models
    coding     78
    knowledge  77
    reasoning  111

Results for the contested models (anything imputed is marked `imputed` in the index):

    gemma-4-26b      agentic 21.9 (imputed)  ← was empty, which is why it kept winning `reasoning`
    minimax-m3       agentic 63.3 (published), reasoning 81.7 (imputed)
    nemotron-3-ultra agentic 27.3, reasoning 79.8 — both published
    ling-3.0-flash   agentic 54.0, coding 42.2

Useful in the raw data and absent from the summaries: `mistral-medium-3.5` has **SWE-bench Verified 77.6**
and `tau2Bench 94.2` — stronger on real code and tool tasks than its overall score of 59 suggests.

A known wrinkle still to fix: the report sometimes shows a fallback scoring higher than the primary
(`reasoning`: 0.74 against 0.67). The shortlist is re-scored after probing, but the provider order used
for round-robin is taken before that. Fixed by re-sorting after the measurements.

### EvalPlus as a second source, and a wider code bench

**EvalPlus is wired in** — `evalplus.github.io/results.json`, 120 models with `humaneval / humaneval+ /
mbpp / mbpp+`. The raw value is stored in the index as `evalplus`. Rescaling it onto the main rating is
**deliberately not done**: only 7 models overlap, and the fit gave `coding = 0.96*x − 43.48` — a line
through noise. Below ten shared models the raw score stays and does not overwrite the coding category.
This is the case where the right answer is "not enough data", not "here is a number".

Another limit worth remembering: EvalPlus has `Codestral-22B-v0.1` (May 2024) while we run
`codestral-2508`. Coverage is worst exactly where it is needed most — on fresh code models.

**The code half of the bench grew** from one task to four, all verified by running them in node:

    code   a function with edge cases
    algo   merging intervals — an almost-right answer does not pass
    fim    fill in the missing middle of an existing function
    patch  given a buggy function and a failing case, return the whole fixed version

With `bug`, `json` and `logic` that is seven tasks. Results:

    codestral-2508          7/7 in 3.4 s
    gemini-3.5-flash-lite   7/7 in 4.3 s
    gemma-4-31b-it          1/7 in 97.9 s

So it still does not separate the strong — both leaders scored full marks. It catches the weak more
reliably though: gemma is now 1/7 instead of 1/4, and it is visible that what it fails is code and format.

To get separation at the top, the tasks have to be substantially harder: multi-file changes, long
context, subtle bugs. That is the next step if it is ever needed.

Two defects found during this work, both mine: EvalPlus names were not stripped of parentheses
("DeepSeek-V3 (Nov 2024)"), so the overlap was zero at first; and an empty `node` output after the code
crashed read as "nothing to check with" rather than "failed" — broken answers were getting a pass.
