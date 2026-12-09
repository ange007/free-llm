# The watchdogs: what runs, what it reads, what it is allowed to change

Nobody watches a free model list for you. These are the timers that do. The policy writers are stages of one of them,
`model-policy.timer`, so they decide in a fixed order and the planner runs once for what they decided. Each timer's
service is `Type=oneshot` (the two `.service` watchers in it are loops), each writes to the journal, and
each of the ones that changes something takes `--dry-run`.

`systemctl list-timers` says what is next. `install.sh` enables them *after* the gateway has
answered once, because a timer firing into a proxy that is not up yet writes an alarming journal entry for
nothing.

## The schedule

| unit | when | what it is allowed to change |
|---|---|---|
| `model-policy.timer` | every 5 min | nothing itself: it runs the stages below that are due, in this order, as one process; their changes to the policy are ONE write and their plan requests ONE `model-plan --apply --write`, whose real result each of them gets (`model-guard` and `model-repair` measure after their repair, so each repair they make is a planner run of its own); `model-policy --status` says when each stage last ran |
| stage `quota-watch` (`quota-watch`) | every 5 min | read every provider's allowance into one state; pause a spent free band, switch a paid purse off before it runs out |
| stage `quota-replan` (`quota-replan`) | every 5 min | nothing in the policy: when a spent or paused provider is due back it runs `model-plan --apply --write` once; the same tick runs `model-plan --adapt` (each row's timeout and slow mark follow its last 30 minutes in the spend log (a slow mark changes no order and asks for no replan), and a deployment that fails most of its calls on a lane in the last hour is marked failing there and held out of that lane's candidate lists by the gateway at call time, with no replan: `docs/policy.md`) |
| stage `daily-cap` (`model-daily-cap`) | every 30 min | turn a spent daily allowance into a `deny`, and clear it the next day |
| stage `deny-recheck` (`model-daily-cap --recheck --recheck-max 3`) | daily, 03:50 (instead of that night's daily-cap pass) | re-measure a `structural` deny whose `recheck_after` has arrived (up to three probes a night) and lift it if it has earned that; put a `capability` deny to a tool-call bench at the lanes' request size (up to two a night) and lift it as a fallback only if it calls a tool |
| stage `refusals` (`model-refusals`) | every 10 min | `deny` a route that refuses our request size; lift that deny when a padded probe answers |
| stage `unpin` (`litellm-unpin`) | daily, 04:20 | lift a pin whose free window has closed |
| stage `last-chance-scrub` (`last-chance-scrub`) | every 10 min | nothing itself: if a last-chance provider stands in another lane it asks the planner to take it out |
| stage `guard` (`model-guard --rotate`) | every 45 min, one lane | `deny` a model; lower a quality floor one step; re-point the `lane` alias; declare a pause |
| stage `guard-sweep` (`model-guard`) | daily, 04:55, all lanes (instead of that pass's guard) | the same, over all four agent lanes at full size |
| stage `repair` (`model-repair`) | every 2 h | re-plan a lane whose head stopped answering with tool calls; pin a substitute with an expiry |
| `model-health.timer` | every 10 min | nothing in the policy — it writes `health.json` and rests a broken route |
| `model-widen.timer` | nightly, 03:20 | add measured models to the chains |
| `model-prune.timer` | daily, 10:20 | remove models the provider has removed |
| `model-autoroute-check.timer` | daily, 04:40 | nothing in the policy: `model-autoroute --refresh` collects the evidence the planner ranks on (usage, reliability, quality index, catalogue, registry merge) |
| `model-autoroute-refresh.timer` | weekly, Sun 06:00 | nothing in the policy: the same refresh plus the 30k-prompt context bench (`bench-big.json`) |
| `model-autoroute-apply.timer` | not enabled by the install | a manual install of a proposal, verified lane by lane and rolled back on failure; the planner already writes the routing, so enable it only for a deliberate run |
| `model-watch.timer` | daily, 09:20 | nothing: it measures and writes a report |
| `litellm-reload-recheck.timer` | every 5 min | nothing while no restart is held and no live row waits for removal; otherwise lets a held restart go once its limit (lazy hold, daily budget) has passed, and takes live rows the config dropped out of the proxy |
| `litellm-memory-watch.service` | a loop, every 30 s | reloads the proxy, drained, at 70% of the unit's `MemoryMax`; with no `MemoryMax` it does nothing |
| `litellm-engine-watch.service` | a loop, every 5 s | writes a snapshot under `/var/log/litellm-engine-watch/` when the Prisma engine passes 1 GB; changes nothing |
| `measured-rating.timer` | hourly, **off by default** | measures free models with no public rating and records it; the planner ignores the record until `measured_rating_shadow` is switched off in the policy |
| `ollama-watchdog.timer` | by hand | restart the local fallback if it stops answering |
| `task-assessment-http.service` | optional, **not enabled by the install** (`enable` is `no` in the manifest) | nothing: a long-running HTTP door to the task-analysis engine for a client that cannot use the proxy's `task-analysis` model (the OpenCode plugin); it generates a private `assessment-token` on first start; see [SETUP-CORE.md](../SETUP-CORE.md#connecting-opencode-task-assessment) and [task-analysis.md](task-analysis.md) |

Which of these `install.sh` turns on is the `enable` column of [`install/manifest.tsv`](../install/manifest.tsv):
`yes` is enabled once the gateway has answered, `no` is laid down and left off. The services of the policy stages
are `no` because `model-policy.timer` runs them; four units are opt-in: `task-assessment-http` (above),
`model-autoroute-apply`, `ollama-watchdog` and `measured-rating`.
`ollama-watchdog` because the installer does not install Ollama: if you want a local model as the floor
everything falls back to — never rate-limited, always slow — install Ollama yourself, put `local_floor` in the
policy, then `systemctl enable --now ollama-watchdog.timer`. `measured-rating` because it spends a little of
each provider's free allowance on models nobody has rated, which is yours to decide.

Two of these are not on the list above because they are not timers here:
`model-usage-json` writes `usage.json` for whatever reads it (15 minutes is a sane interval), and
`litellm-snapshot` commits `/etc/litellm` and shouts if a file stopped parsing.

## The three rules they all obey

Each one was written after its own first run went wrong.

**Never act on one sample.** `plan` answered with a fenced ` ```json ` block, and ninety seconds later the
same lane and the same model answered with a real tool call. A bad verdict is re-asked once; only a repeat
counts. A single sample is noise.

**A 429 is not a broken model.** It is a spent allowance, and the two need opposite actions — one leaves the
pool, the other is waited for. The sweep that denies refusing models once denied the only working head in a
lane, on 90 rate-limited failures during a provider outage.

**Lower once, restore once a day.** The first version of the floor logic re-tried on every healthy pass: it
raised 60 to 65, hit a 429, put it back, and charged eight full-size probes and two proxy restarts for a
round trip to where it started.

## Measure, then act — and the measurement is the interesting half

`model-guard` is the one to understand, because it measures what nothing else does. Every other automation
here watched the wrong thing:

* `model-repair` asks each lane a **200-token** question. A route that answers that and dies on a 25k one
  passes — which is how one model stayed at the head of `reasoning` through 489 calls and 21.5M wasted
  tokens;
* `model-refusals` counts **failures**. A model answering `HTTP 200` with `<unk><unk>…` is a success by
  that measure;
* `model-daily-cap` counts allowances; `model-autoroute --refresh` runs once a day (and weekly with the 30k bench).

So the guard asks each lane the question an agent asks — a request the size of a real step, with tools
offered — judges the answer the way an agent needs it, and acts on what comes back. The step size is
measured rather than assumed: on one gateway, 13,547 requests over seven days gave a median of 46,745 prompt
tokens (a dated measurement, not a constant; the guard reads the current figure from the spend log), so that is
what it asks. A lane that carried real traffic in the last 40 minutes is skipped, so the probe is
only ever paid for on an idle lane.

## Quota: reading, pacing and waiting

**Quota is read, not guessed.** `quota-watch` reads every provider's allowance where its registry entry says (an
endpoint, a file, or an estimate from the spend log) into one state file, `quota-state.json`. A provider whose
window is spent is not asked until its reset (`quota_gate`, a proxy callback), and `quota-replan` brings it back,
and re-plans once, when the reset has passed.

**A long window is paced.** A window longer than a day is held until the next day starts once today's share of it
is used, so a monthly allowance is not spent in an afternoon.

**A lane out of capacity waits, within a bound** (`lane_wait`). A non-streaming request whose whole lane is out of
capacity waits for the earliest return instead of failing at once. Which callers may wait, and for how long, is
the caller's class (`litellm/caller_classes.py`): every class is covered (`agent` and `service` wait the chain,
`client` at most 20 s, `other` the chain unless the policy's `callers:` block says `wait: 0`); the keys that
select a class are `AGENT_CALLERS`, `SERVICE_CALLERS` and `CLIENT_CALLERS` (see `install/hooks.env.example`).

**A room keeps its link** (`room_sticky`). A key of the `agent` class (`AGENT_CALLERS`, default `room-*`) keeps being
served by the link of its lane that answered last, so it does not move between models and lose the provider's
prompt cache, until that link fails; the numbers are `ROOM_STICKY_IDLE_SECONDS`, `ROOM_STICKY_RETURN_SECONDS` and
`ROOM_STICKY_FALLS`.

## Why each one exists: measured incidents

First written on 2026-09-10 from one night on one gateway. They are dated measurements, not properties of today's
providers, and each is the reason a piece of this exists.

* **One allowance behind everything.** NIM served 81 of 248 catalogue models on a single quota. When it was spent,
  three lanes with three different names stopped at once. That is what fallbacks and capacity accounting are for.
* **A model that "works" can be useless.** `gemma-4-26b:free` passed every small probe and died on a 25k request:
  489 calls, 21.5M tokens, nothing to show. `nemotron-3-nano-omni` answered 200 with `<unk><unk>...` for six hours
  while every counter read success.
* **A model that answers can still not do the work.** `codestral-2508` returns a real tool call in 1.4 s and
  abandons a task in four minutes; three long tasks proved it in one evening. A probe cannot see that, so the policy
  carries it as knowledge: `agent_unfit`.
* **A rate limit is not a refusal.** The sweep that denies refusing models once denied the only working head on 90
  rate-limited failures during an outage. The two need opposite actions: one leaves the pool, the other is waited for.

## Tools

What each command in `litellm/` is for (the timers above run most of them).

| tool | what it does |
|---|---|
| `model-catalog` | every model we can reach, with what it claims and what we measured |
| `model-plan` | builds the chains: primary plus fallbacks, never the same provider twice in a row, and the same model through a different provider first ([tiers.md](tiers.md)) |
| `model-plan-replay` | judges a planner change on a past week: steps a planner tree through the gateway's own history (snapshots, spend log as of each step), counts head changes, A-B-A returns, head life and hours lost to failed links, and diffs two trees (several in one run, on one input pass); head quality by exposure; read-only |
| `model-guard` | asks each lane a full-size question with tools every pass; denies what answers rubbish, lowers a floor once per window, waits for a reset and resumes by itself |
| `model-refusals`, `model-health` | deny routes that refuse our request size, and rest routes that break; a rate limit is neither |
| `model-daily-cap`, `quota-watch`, `quota-replan` | allowances, free bands and paid purses, each with its own clock |
| `provider-discover`, `provider-audit`, `provider-apply` | what a provider serves; whether every entry is configured right; apply a provider request a front end left in the spool directory |
| `model-setup` | add providers from the console ([SETUP-CORE.md](../SETUP-CORE.md#adding-providers-from-the-console)) |
| `litellm-reload` and its watchers | a changed lane member goes in live through the proxy's model API (`/model/new`, needs `STORE_MODEL_IN_DB`); restart only for what cannot, drained, coalesced and at most `RELOAD_DAILY_RESTARTS` (default 6) a day unless urgent; `litellm-memory-watch` reloads before the kernel does; `litellm-engine-watch` photographs the Prisma engine when it grows |
| `workstation-key` | a virtual key for a laptop: the free lanes only, its own rate limit and budget ([SETUP-PC.md](../SETUP-PC.md)) |
| `model-favour` | the owner's dated favour for one deployment ([tiers.md](tiers.md#the-planner-and-its-owner-inputs)) |
| `task-analysis`, `task-assessment-http` | the task-analysis engine as a command, and its HTTP door ([task-analysis.md](task-analysis.md)) |

## What they write

Four files, all versioned, all described in [contract.md](contract.md):

| file | written by | for |
|---|---|---|
| `/etc/litellm/guard.json` | `model-guard` | the lanes as an agent experiences them, and whether to hold |
| `/etc/litellm/usage.json` | `model-usage-json` | what was spent, against which ceilings, and when each resets |
| `/etc/litellm/health.json` | `model-health` | failures by cause, per route, with a yield and a blame figure |
| `/var/lib/model-watch/report.json` | `model-watch` | does each lane still answer with its own primary |

**None of them sends anything itself.** A tool with something worth saying prints it — under systemd, the journal — and calls the notice hook (`lib/notify.py`):
it runs the command `FREE_LLM_NOTIFY` names (in the environment or in `/etc/litellm/hooks.env`), and with none it appends the notice to `/var/lib/free-llm/notices.jsonl`. Unset is a complete setup; see
[contract.md](contract.md) §5 for why that is deliberate.

## The measurements in this repository

[`../measurements/model-catalog.json`](../measurements/model-catalog.json) is a small synthetic example of the
catalogue's shape (invented model names and numbers, nothing measured): per provider, the models reachable through it,
what each claims about itself, and what a bench and a probe add. It is there to be read, not installed — `model-catalog` regenerates it into
`/etc/litellm/model-catalog.json` from your own providers on the first `install.sh` run, and a catalogue
inherited from somebody else's keys would be worse than none.
