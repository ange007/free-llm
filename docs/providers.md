# Providers

> **Historical snapshot (dated 2026-08-04).** The figures below were true then and are not kept up to date; the registry [`litellm/providers-registry.json`](../litellm/providers-registry.json) is current.

Verified 2026-08-04. "Card?" = does getting the free tier require a credit card.

## In use

| Provider | Free limits | Card? | Status | Verdict |
|---|---|---|---|---|
| **Google AI Studio** | Gemini Flash family ~500 req/day, 250k TPM. **Gemma 4: 14,400 req/day**, 16k TPM | no | Gemini **503 "high demand"** under load (~37s then fail); Gemma reliable | Best free quality (Gemini index 50) but unreliable → keep for `review` with an 18s cap. Gemma is the workhorse. |
| **NVIDIA NIM** | 40 req/min, phone verification | no | **platform unstable when measured** — nemotron fine (1.4-3s), GLM-5.2 hung 130s, DeepSeek V4 Pro 75-85s | Best model catalog of any free provider (GLM-5.2 index 51, DeepSeek V4 Pro). Nemotron via NVIDIA is 5-10x faster than via OpenRouter and doesn't spend OpenRouter budget. Retry GLM when stable. |
| **OpenRouter** | **50 req/day shared across ALL free models**, 20 req/min → **1000/day after a one-time $10 credit purchase** (credits are NOT spent on `:free` models) | $10 optional, paid | working; $10 added 2026-08-04 | The 50/day shared cap is the single biggest trap — it is not per-model. With $10 it becomes usable. Also the only path to paid Claude/GPT/DeepSeek. |
| **Mistral La Plateforme** | free tier, phone verification; Codestral 30 req/min + 2000 req/day | no | working, 1-4s | `mistral-medium-latest` (index 30) is much stronger than `mistral-large-latest` (index **16**) — counter-intuitive, verify before trusting names. |
| **Groq** | llama-3.3-70b: 1000 req/day, 12k TPM; llama-3.1-8b: 14,400 req/day | no | working | Very fast hardware, but llama-3.3-70b scores **9**. Too weak for agent work; left out of all chains. |
| **Local Ollama** (on the gateway host itself) | unlimited | n/a | working, slow on CPU (~14s) | The floor everything falls back to. Never rate-limited. `qwen2.5-coder:7b` tool-calling is **broken** (known upstream template bug) — use `qwen3:8b`. |

## Rejected

| Provider | Why |
|---|---|
| **Cerebras** | Advertised 1M tokens/day free, no card. Reality: key authenticates and lists models, but every inference call returns `HTTP 402 payment_required` (`param: "quota"`). **Requires a card.** Also does NOT have GLM-5.2 — only `zai-glm-4.7`, `gemma-4-31b` (same as Google), `gpt-oss-120b` (index 24). |
| **GitHub Models** | **Fully retired 2026-07-30.** Playground, catalog, inference API and BYOK all shut down. Docs point to Azure AI Foundry / Copilot instead. |
| **GitHub Copilot Pro** (as an API) | Subscription has no official OpenAI-compatible API. Only works through official clients (VS Code, JetBrains, `gh copilot`). Reverse-proxy wrappers violate ToS and risk the account. Keep Copilot for interactive editor use, not for the agent pipeline. |
| **Kilo Gateway** | 200 req/hour per IP, but it proxies OpenRouter — adds no model or quota we don't already have. |

## Not yet tested — open leads

| Provider | Free limits | Card? | Why it might help |
|---|---|---|---|
| **Cloudflare Workers AI** | 10,000 "neurons"/day | no | Independent daily budget. Catalog is small open models (Llama 8B, Gemma, Mistral 7B) — likely below our `bulk` tier (index 29), so low priority. |
| **Cohere** | 20 req/min, **1000 req/month** | no | Has `north-mini-code`. Monthly (not daily) cap fits the "scarce but smart, use for review only" pattern the tiering skill already supports. |
| **NVIDIA NIM — other models** | same key we already have | no | Catalog has 102 models. Only 4 were tested. `moonshotai/kimi-k2.6` is listed but returns 404. Worth re-scanning when the platform stabilises. |

### NIM: warm and cold models (measured 2026-08-07)

"Why is GLM so slow" was answered by measuring directly — same key, same NVIDIA endpoint, same trivial
question, 100 s limit:

    z-ai/glm-5.2                        timed out at 100 s
    google/gemma-4-31b-it (via NIM)     timed out at 100 s
    nvidia/nemotron-3-super-120b-a12b   4.0 s, 41 tokens, 97 ms/token

So it is neither GLM nor our routing: on NIM, **NVIDIA's own models are warm and third-party ones are
cold**. GLM's quality index of 51 is real and the 40 req/min limit is real; the serving is not. Gemma is
cold there too, while measuring 1.4 s at Google directly — so Gemma's right route is Google, not NIM.

The second half of the answer was our own config: the `glm` entry carried `timeout: 240`. One attempt
eats up to four minutes before the fallback even starts (`review` at 150 s, then its own chain). That is
what "very slow" actually felt like: not token speed, but waiting on a model that never began answering.

What this implies for routing:

- a cold model needs a short timeout (25–30 s): if nothing has started in half a minute it will not, and
  waiting 240 s costs an agent step;
- put mostly NVIDIA's own models on NIM, and take third-party ones from their home provider;
- and above all: a rating without a latency measurement misleads. The planner wanted GLM in `plan`
  precisely because it saw 51 and did not see 100 s. That led to the tool which measures candidates
  **directly at the provider** with a short timeout and writes latency into `bench.json`.

Whether GLM's thinking can be turned off (`chat_template_kwargs: {thinking: false}`, `reasoning_effort`)
could not be established: the endpoint does not answer at all, so there is nothing to test the
parameters against.
