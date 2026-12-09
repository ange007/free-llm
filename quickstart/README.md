# Quickstart — one container, five minutes

This is the smallest thing in the repository that answers: the proxy, one config file, one provider key.
No systemd, no database, no watchdogs. It exists so a reader can see both protocols working before
deciding whether the rest is worth installing.

If you want the measured routing — the part that makes a free model usable — you want
[../SETUP-CORE.md](../SETUP-CORE.md) on a host instead. The difference is not cosmetic; see the bottom of
this page.

## What you need

* Docker with Compose, Bash, OpenSSL, and curl 7.76 or later;
* one Google AI Studio API key (`GEMINI_API_KEY`). See [../docs/providers.md](../docs/providers.md)
  for provider limits and costs.

## Run it

From the repository root, create a private `.env` with a generated gateway master key. The command
refuses any existing `.env`, including a broken symlink.

```bash
cd quickstart
(
  set +ax
  unset key
  if [[ -e .env || -L .env ]]; then
    printf '%s\n' 'Refusing to replace the existing .env.' >&2
    exit 1
  fi
  umask 077
  set -o noclobber
  key=$(openssl rand -hex 16) || exit
  printf 'LITELLM_MASTER_KEY=sk-%s\nGEMINI_API_KEY=\n' "$key" > .env
)
```

Open `.env` in your editor and fill in `GEMINI_API_KEY`. Keep the generated `LITELLM_MASTER_KEY`
on its own line, without quotes or spaces. Leave other provider keys unset for this run.
Compose gives exported variables priority over an env file. This block clears the credential
variables in a subshell and explicitly selects the `.env` you edited:

```bash
(
  unset LITELLM_MASTER_KEY GEMINI_API_KEY NVIDIA_NIM_API_KEY MISTRAL_API_KEY OPENROUTER_API_KEY || exit
  docker compose --env-file .env up -d &&
    docker compose --env-file .env logs --tail=20 litellm
)
```

Once the proxy has started, run both inference requests from the same directory. Both use `plan`,
whose primary model in `litellm.config.yaml` uses the Google key. The snippet reads the master key
from `.env` as text and reuses it via curl's header stdin, keeping it out of shell history, tracing,
and curl's arguments and environment.

```bash
(
  set +ax
  unset master_key
  master_key=$(sed -n 's/^LITELLM_MASTER_KEY=//p' .env)
  master_key=${master_key%$'\r'}
  if [[ ! $master_key =~ ^sk-[[:xdigit:]]{32}$ ]]; then
    printf '%s\n' 'Set the generated LITELLM_MASTER_KEY in quickstart/.env first.' >&2
    exit 1
  fi

  # OpenAI Chat Completions
  printf 'Authorization: Bearer %s\n' "$master_key" |
    curl --disable --noproxy '*' --fail-with-body --silent --show-error --write-out '\n' \
      http://127.0.0.1:4000/v1/chat/completions \
      -H @- -H 'Content-Type: application/json' \
      -d '{"model":"plan","max_tokens":256,"messages":[{"role":"user","content":"Reply with only the word ready."}]}' ||
    exit

  # Anthropic Messages
  printf 'x-api-key: %s\n' "$master_key" |
    curl --disable --noproxy '*' --fail-with-body --silent --show-error --write-out '\n' \
      http://127.0.0.1:4000/v1/messages \
      -H @- -H 'anthropic-version: 2023-06-01' -H 'Content-Type: application/json' \
      -d '{"model":"plan","max_tokens":256,"messages":[{"role":"user","content":"Reply with only the word ready."}]}'
)
```

Look for the answer in `choices[0].message.content` (OpenAI) or in a `text` block in `content`
(Anthropic). The Anthropic reply may start with a `thinking` block.

## The three things that go wrong first

**A `plan` request fails.** Check `docker compose --env-file .env logs litellm` for the error.
The gateway master key authenticates the client to LiteLLM; `GEMINI_API_KEY` authenticates the primary
route to Google. If you edited `.env` after startup, rerun the Compose command above to apply the
changes. The NVIDIA fallback for `plan` needs its own key.

**`Invalid model`.** The lane you asked for is not in `litellm.config.yaml`. It has four: `plan`, `code`,
`review`, `reasoning`. The full setup has more, and a `lane` alias that follows the measurements.

**A model answers `404` or `410`.** It was withdrawn. Here you edit the file; on a host,
`model-prune` removes it and `model-plan` re-plans without it. That is the whole argument for the full
setup.

## What this leaves out, deliberately

`litellm.config.yaml` here is hand-written and static, and that is the one difference that matters:

* **nothing measures.** `model-guard` asks each lane the question an agent asks — a full-size request with
  tools offered — and denies what answers prose or non-text tokens. Without it, a model that answers
  `HTTP 200` with rubbish stays at the head of a lane, which is a failure every counter reads as a success;
* **nothing counts an allowance.** `model-daily-cap` and `quota-watch` know when a
  free band is spent and when it resets. Without them, a spent quota looks like a broken gateway;
* **nothing re-plans.** `model-plan` builds the chains from measurements — never the same provider twice in
  a row — and `model-prune` removes what the providers removed;
* **there are no per-agent keys.** Those are rows in LiteLLM's database, which this compose file has no
  Postgres for. Here the master key is the only key, and it opens everything.

One command on a Debian or Ubuntu host gets all of it: `bash install.sh`, in
[../SETUP-CORE.md](../SETUP-CORE.md).
