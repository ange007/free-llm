"""`modelplan.settings` - what the planner is configured with: the gateway's directories, the path of every store it reads or writes (all derived
from `gateway_store`, which honours the environment of the process), and its tunables. Level 0: it imports no other `modelplan` module.

Read a path through the module at call time (`_settings.CATALOG`), never bind it with `from modelplan.settings import`: a test that patches
the name reaches every caller (tests/test_modelplan_layers.py). Design: 2.1 of the planner split.
"""

import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIB_FOUND = []     # the library directory found on first use (a one-item cache: [] = not looked for yet, [None] = looked, none holds env.py)


def find_lib():
    """The directory holding `lib/env.py`, put on `sys.path` the first time it is asked for (None when none holds it). A module of this
    package may not run a loop or read the environment at import, so what used to run here at import runs on first use: `$FREE_LLM_LIB`,
    then `lib/` beside the package, `lib/` beside the tools' directory, the tools' directory, then the installed library."""
    if not _LIB_FOUND:
        found = None
        for lib in (os.environ.get("FREE_LLM_LIB"), os.path.join(_HERE, "lib"), os.path.join(os.path.dirname(_HERE), "lib"), os.path.dirname(_HERE),
                    "/usr/local/lib/free-llm"):
            if lib and os.path.isfile(os.path.join(lib, "env.py")):
                if lib not in sys.path:
                    sys.path.append(lib)
                found = lib
                break
        _LIB_FOUND.append(found)
    return _LIB_FOUND[0]


def env_module():
    """`lib/env.py`, the one reader of `.env`, imported on first use after `find_lib` has put its directory on the path."""
    find_lib()
    import env
    return env


import gateway_store
import provider_map


LITELLM_DIR = "/etc/litellm"        # the gateway's config directory: its stores, its installed modules and its .env. The one place this file names it
LIB_DIR = "/usr/local/lib/free-llm"  # the shared library directory: the `modelplan` package (this file is its `_entry` once installed), tool_probe, ...
CATALOG = gateway_store.store_path("model-catalog")
# Weight sets per role. A tier may override any of these in providers.yaml.
# Our own bench is deliberately absent here: it is a check on the shortlist, not a ranking signal.
# Four small tasks cannot order models that a capability index already separates.
DEFAULT_WEIGHTS = {
    "quality":    {"rating": 1.0, "speed": 0.05, "capacity": 0.3, "price": 0.2, "reliability": 0.4},
    "balance":    {"rating": 0.8, "speed": 0.30, "capacity": 0.5, "price": 0.2, "reliability": 0.6},
    "speed":      {"rating": 0.3, "speed": 1.00, "capacity": 0.4, "price": 0.2, "reliability": 0.5},
    "throughput": {"rating": 0.3, "speed": 0.50, "capacity": 1.0, "price": 0.4, "reliability": 0.6},
}
USAGE = gateway_store.store_path("usage")
BEST_INDEX = 61.0          # the strongest model on the leaderboard we read; the scale, not a target
BEST_SCORE = 100.0          # BenchLM scores run 0..100; the scale, not a target
RELIABILITY = gateway_store.store_path("reliability")
TOKENS = gateway_store.store_path("tokens")
# What the reliability figure is an average of, stated once, here.
#
# It used to be a flat seven-day success rate per provider, inherited by every deployment that
# provider sells. Measured 2026-09-13: openrouter read 0.407 while its last five days ran 97.9, 92.0,
# 100, 97.1, 100 - the mean was almost entirely one two-day incident in nemotron-3-ultra-550b, a model
# that failed on nvidia_nim in the same hours, so it was never an openrouter property at all.
#
# A day is one observation, not `calls` of them. A failing route retries, so failures manufacture
# their own weight: openrouter took 5,321 calls on 09-08 at 18% against 55-81 a day once it was
# healthy, and decaying the calls still left the incident in charge (0.494 at this half-life).
# Weighting days instead reads 0.902 - and moves ollama the other way, 0.944 -> 0.696, because its
# two broken days were quiet ones a call-weighted mean had buried. That is the point: an intermittent
# provider becomes more visible here, not less, which is why this needs no shorter window.
#
# The window says which evidence is admissible; the half-life says how fast it stops being about now.
# Shortening the window only moves the cliff to where the next outage will land. At a two-day
# half-life yesterday keeps 71%, five days back 18%, seven 8% - so the window's own edge is harmless.
RELIABILITY_WINDOW_DAYS = 7
RELIABILITY_HALF_LIFE_DAYS = 2.0
RELIABILITY_VOLUME_FLOOR = 20.0     # calls below which a day speaks proportionally more quietly
RELIABILITY_PRIOR_WEIGHT = 0.5      # how much provider to mix into a route we barely know
RELIABILITY_MIN_EVIDENCE = 0.5      # below this the figure is the provider's, and says so
# the-planner-reads-a-heads-latency-tail >>
# How long a lane head (or its `-fb1`, which is also the head group's standby) may take at its 95th
# percentile, measured on real traffic, before an equally-qualified route that answers inside it takes the
# position. From the room's patience, not from taste:
#   * a room's LLM client waits 300 s per attempt (openhands-sdk 1.49.3 `timeout` default, read from the
#     running room client container); chain_deadline.py gives one request 240 s of that (300 less
#     30 s that rpm_gate once held back and 30 s of margin; lane_wait now waits inside that budget), and an
#     agent-lane link is cut at its row's timeout (120 s base, moved by `--adapt` with the deployment's latency).
#   * 60 s is half a link timeout and a quarter of the chain: at p95 60 s, 19 steps in 20 hand back at least
#     180 s of the chain - the standby at its full 120 s timeout plus a 20 s minimum link and margin - so a
#     slow step can still fall through to an answer inside the room's patience.
# Measured 2026-09-24, three days, successful rows: `openrouter/openrouter/free` (head of `plan`) p95 107.4 s,
# `nvidia_nim/deepseek-ai/deepseek-v4.1-flash` (`plan-fb1` and standby) p95 198.5 s, while
# `nvidia_nim/nvidia/nemotron-3-super-120b-a12b` (head of code, review, reasoning) p95 56.7 s.
# `head_p95_seconds` in the policy overrides it. Never a quality floor: the slow tail only breaks a tie
# between routes whose `lead_penalty` is already equal.
#
# A second, coarser step: a p95 over the agent lanes' 120 s link timeout means one step in twenty is cut at
# that timeout (or, for a head, which stream_deadline leaves uncut, runs toward the room's 300 s). Measured
# the same day, `z-ai/glm-5.3` on nim: p95 314 s. When no fit candidate is inside 60 s - `plan` had none -
# a route inside 120 s still leads before one beyond it, again only among equal lead_penalty.
HEAD_P95_SECONDS = 60.0
LINK_TIMEOUT_SECONDS = 120.0
LATENCY_MIN_CALLS = 20           # fewer successful calls than this and the tail is not known
# A head that hangs costs timeout x (1 + timeout retries) of the chain's wall clock (chain_deadline.CHAIN_SECONDS), and
# that cost must stay within HEAD_BUDGET_SHARE of it so a fallback is always opened. TIMEOUT_RETRIES mirrors config.yaml
# `router_settings.retry_policy.TimeoutErrorRetries` (0 since 2026-10-13: a timeout moves the walk to the next link). The lane `lead` has
# its own budget and is exempt.
CHAIN_BUDGET_SECONDS = 240.0
TIMEOUT_RETRIES = 0
HEAD_BUDGET_SHARE = 0.5
# A time-box (`evidence.timebox`): a route whose p95 is over the head bound only because of a tail may still lead a lane when its link is cut at
# T seconds and the calls over T are few, so a step is never held on it for longer than T and falls to the next link. T is the shortest of
# TIMEBOX_GRID that fits (45-60 s: under the head bound, over the route's typical call, `model-reliability` counts the calls over each);
# the cut share is bounded by TIMEBOX_MAX_CUT_SHARE (policy `timebox_max_cut_share`; 0 turns the rule off); the route's own p50 times
# TIMEBOX_PACE_RATIO must fit inside T (a route that is slow at its pace has no tail to cut); a step that falls pays T plus the next link's answer, taken as
# TIMEBOX_FALL_SECONDS (measured on one gateway: the standby answered at p50 4.1 s, p95 22 s) and that sum must stay inside the head bound. Fewer than
# TIMEBOX_MIN_CALLS calls is no evidence of a share. TIMEBOX_STALL_RATIO (policy `timebox_min_stall_ratio`, 0 = not asked) is the p95 of the
# short half of the route's outputs over the p95 of the long half: at 1.0 a route is boxed only when short answers are as slow as long ones (a stall,
# not a long generation).
TIMEBOX_GRID = (45, 50, 55, 60)
TIMEBOX_MAX_CUT_SHARE = 0.15
TIMEBOX_MIN_CALLS = 100
TIMEBOX_PACE_RATIO = 4.0
TIMEBOX_FALL_SECONDS = 10.0
TIMEBOX_STALL_RATIO = 0.0
# A head bound is soft by BOUND_TOLERANCE (policy `bound_tolerance`; 0 = the strict bound): a route whose p95 as the lane reads it is at most that
# share over the lane's bound counts as inside it and is ranked by its rating like any other. Only the p95 leg (not the p50 leg, not the link-timeout
# class) and only for a route with TIMEBOX_MIN_CALLS timed calls. Measured 2026-10-31 on one gateway: the one-sided 95% sampling error of a 3-day p95
# is 7.5-9.4% for routes with 700+ calls and 17-35% under 650, and the same steady route moved 1-15% between adjacent windows; a band under ~10%
# flips on noise, and a thin record is not given one. The cost stays bounded: no row timeout moves, so a head in the band is still cut at the lane's cut.
BOUND_TOLERANCE = 0.2
# A route whose calls mostly came back late (timeout, 408, 504 - `model-refusals` `failure_class`) is
# slow, not refusing: it is written to slow-routes.json beside the config and read here as a slow tail, never as a deny.
SLOW_ROUTES_MAX_AGE = 6 * 3600
BIG_BENCH = gateway_store.store_path("bench-big")
# agent-lanes-survive-one-provider >>
BIG_TOOL_FIELDS = ("tools_ok", "tools_rate", "tools_note", "tools_path", "tools_when", "tools_forced",
                   "tools_fixture", "tools_served", "tools_floor")
BIG_DIRECT_FIELDS = ("tools_ok_direct", "tools_direct_note", "tools_direct_rate", "tools_direct_when", "tools_direct_path")
BIG_SIZE_FIELDS = ("big_ok", "big_tries", "big_correct", "big_latency", "big_worst", "big_error", "chars",
                   "when")
POOL_KEYS = ("rating", "bench", "speed", "capacity", "reliability", "price")
HEALTH_FILE = gateway_store.store_path("health")
# Lanes every install has unless the policy names one itself (data, merged under the policy's own `tiers:`;
# `default_lanes: false` turns them off). `condense` is the lane for SHORT calls - the room client condenser's summary request (measured 2026-10-11:
# 7.8-11.1k tokens, not the 1.5-3.5k once assumed), scouts, splits, commit messages - which no agent lane should carry: a fast model with
# allowance to spare, chosen by the planner's own rules (latency, rating, daily allowance) from the catalogue, never named. The lane's
# call size (`request_tokens`, and `step_tokens` for the tokens-a-minute rule) is NOT typed here: `condense_window` decides it once per
# run (`resolve_lane_rules`) from the measured size of the lane's own calls, so a link that cannot hold a summary never enters the chain.
# `min_capacity` is the requests a day its head must afford, `tool_calls: false` that no tool call is made.
# `interactive` is the lane a person's own client calls (an IDE agent, a browser assistant: role `interactive` in `lane_roles`, which says how it is
# judged - tools, the agentic floor, latency first above it, a 60 s clock, no room). Its tier only says what the scorer wants before the role's own
# order takes over (`quality`: the rating ranks the shortlist), and that a person's few calls a minute are not a room's three steps of tokens.
DEFAULT_TIERS = {
    "condense": {"want": "speed", "min_steps_per_minute": 1, "min_quality": 45, "min_capacity": 800,
                 "rating_category": "overall", "tool_calls": False, "weights": {"rating": 0.6}},
    "interactive": {"want": "quality", "min_steps_per_minute": 1},
}
# One completion per call, a few a day (role `few_calls`): a small learned daily limit is no reason to rank a smart model down there,
# so these lanes do not weigh capacity and keep a model whose capacity is low. A room lane makes hundreds of calls and does both.
# Role `strict_rating` (arbiter alone) never admits an unrated model; on
# review-static the same rule cut its pool from 19 candidates to 2 on one provider.
OTHER_MODALITY = ("-image", "-vision", "-tts", "-embed", "-rerank", "-guard", "-ocr")
# a-fim-only-model-headed-the-fast-chat-lane >>
# A fill-in-the-middle model completes text around a cursor; it does not hold a chat turn. Measured
# 2026-09-27: `mistral-code-fim-latest` (`quality: null`, `categories: {}` in the catalogue — nothing
# ever rated it) led `fast` anyway, because `eligible()`'s unranked-but-measured-at-our-size branch
# only asks whether the model *answered*, and "Reply with exactly: OK" is itself completable text - a
# FIM model can echo it back without ever holding a conversation. `wrong_modality` catches an image or
# embed suffix, but only on the lanes of agent steps; `fast` and `bulk` are chat lanes too and were not covered,
# and the snippet/FIM lane those models actually belong on is hand-written in config.yaml, never
# planned here - so no lane this file manages should ever seat one.
FIM_MARK_RE = re.compile(r"(?:^|[-_/])fim(?:[-_]|$)", re.IGNORECASE)
PROVIDER_STATE_FILE = gateway_store.store_path("providers-state")
# The refusals a provider cannot recover from without a person: a card, a plan, a key.
PERMANENT_PROVIDER = (("402", "payment required"), ("401", "the key is refused"),
                      ("403", "not available on this plan"))
# The one answer to "where does a local runtime answer". Before it the address was written in four
# places and the panel's "set endpoint" wrote a fifth that nothing read. The same function is written in model-plan,
# model-catalog and model-bootstrap - three standalone tools with no module in common - and the copies must stay identical.
# Which providers are local, and what a runtime needs (`env`, `adapter`), is the registry's (`access: local`).
LOCAL_ENV_FILE = os.path.join(LITELLM_DIR, ".env")


def local_window():
    """(num_ctx, output_reserve) of the local floor: the smallest window any local registry entry's `adapter` declares,
    (None, 0) when none does. Read when asked (it was read once, at import: an import reads no registry)."""
    found = [(int(a["num_ctx"]), int(a.get("output_reserve") or 0))
             for a in ((e.get("adapter") or {}) for e in provider_map.local_entries()) if a.get("num_ctx")]
    return min(found) if found else (None, 0)
LOCAL_WINDOW_MODULE = os.path.join(LITELLM_DIR, "local_window.py")
LOCAL_WINDOW_CALLBACK = "local_window.handler"
# provider-limits >>
STREAM_DEADLINE_MODULE = os.path.join(LITELLM_DIR, "stream_deadline.py")
STREAM_DEADLINE_CALLBACK = "stream_deadline.handler"
# a-chain-has-no-wall-clock >>
CHAIN_DEADLINE_MODULE = os.path.join(LITELLM_DIR, "chain_deadline.py")
CHAIN_DEADLINE_CALLBACK = "chain_deadline.handler"
# gateway-p2 >>
LANE_WAIT_MODULE = os.path.join(LITELLM_DIR, "lane_wait.py")
LANE_WAIT_CALLBACK = "lane_wait.handler"
ROOM_STICKY_MODULE = os.path.join(LITELLM_DIR, "room_sticky.py")
ROOM_STICKY_CALLBACK = "room_sticky.handler"
SESSION_HEADER_MODULE = os.path.join(LITELLM_DIR, "session_header.py")
SESSION_HEADER_CALLBACK = "session_header.handler"
RPM_GATE_CALLBACK = "rpm_gate.handler"
# room-lanes-collapsed-to-one-deployment >>
QUOTA_GATE_MODULE = os.path.join(LITELLM_DIR, "quota_gate.py")
QUOTA_GATE_CALLBACK = "quota_gate.handler"
LAST_CHANCE_LANE = "last-chance"
LAST_CHANCE_GATE_MODULE = os.path.join(LITELLM_DIR, "last_chance_gate.py")
# The queue's own request size is a room lane's: `room_window` (`last_chance_tier` sets it; the queue is a room lane).
# `providers.yaml` may override any key under `last_chance_tier:`.
LAST_CHANCE_TIER = {"want": "quality", "rating_category": "agentic",
                    "min_quality": 50}
LAST_CHANCE_PER_PROVIDER = 3          # models taken from one provider before the next provider's turn
LEAD_LANE = "lead"
LEAD_GATE_MODULE = os.path.join(LITELLM_DIR, "lead_gate.py")
ROOM_GATE_MODULE = os.path.join(LITELLM_DIR, "room_gate.py")          # no room calls a lane whose role says `rooms: false` (`interactive`)
ROOM_GATE_CALLBACK = "room_gate.handler"
PAID_VARIANT_GATE_MODULE = os.path.join(LITELLM_DIR, "paid_variant_gate.py")    # only the paid client key calls a `<lane>-paid` variant
PAID_VARIANT_GATE_CALLBACK = "paid_variant_gate.handler"
# One single-shot request is about 80k tokens in; a slow strong model gets 300 s per call. `providers.yaml`
# may override any key under `lead_tier:`.
LEAD_TIER = {"want": "quality", "rating_category": "overall", "request_tokens": 80000, "min_quality": 40,
             "timeout": 300, "exclude_providers": ["cloudflare", "opencode-go"]}
LEAD_PER_PROVIDER = 3          # models taken from one marked provider before the next provider's turn
LEAD_FREE_PER_PROVIDER = 2     # models taken from one provider for the free part of the chain
# The Task Analysis Engine's door: an alias, not a lane (it must never compete with one for a
# head or a measurement), written into `router_settings.model_group_alias` beside `lane` and
# the `claude-*` names, and answered by the `task_analysis` callback before the router walks
# any chain. It points at `fast` on purpose: a host where the callback is not installed
# (an older core, a partial install) answers the name as a cheap single-shot completion -
# a degrade, not a refusal - and a client that only wants a small completion finds a lane.
TASK_ANALYSIS_ALIAS = "task-analysis"
TASK_ANALYSIS_LANE = "fast"
TASK_ANALYSIS_MODULE = os.path.join(LITELLM_DIR, "task_analysis.py")
TASK_ANALYSIS_CALLBACK = "task_analysis.handler"
LEAD_CHAIN_MAX = 8
HEAD_PROBES = 3                  # heads a marked lane (`lead`, `last-chance`) may ask once per run (`marked.head_answers`)
TAIL_PER_LANE = 2                # models of the scarce members taken into one lane (policy `tail_per_lane`)
WINDOW_ROOM_SHARE = 0.5
PROBE_STORE_FILE = gateway_store.store_path("probe")
PROBE_TRUST_HOURS = 36          # after this a verdict is silence, and silence is not evidence
# The refusals a route cannot recover from on its own. A 429 or a timeout is a busy minute; these are a
# decision somebody has to make - a card, a key, a catalogue entry.
PERMANENT_PROBE = (("402", "payment required: the account needs money"),
                   ("401", "authentication refused: the key is wrong or missing"),
                   ("404", "the provider does not serve this model"),
                   ("410", "the provider has removed this model"))
# The environment the proxy will actually run in. `model-plan` writes `api_key: os.environ/NAME` lines,
# and until 2026-09-09 nothing checked that NAME exists: `CLINE_API_KEY` was named by three deployments
# and was in no environment, so `plan`'s head and its first fallback could only answer
# "500 ... Missing credentials". Only the names are read, never a value.
ENV_FILE = os.path.join(LITELLM_DIR, ".env")
# What the /providers page shows beside each provider's lane
# switches - the lanes the written config really gives it, and for one with none, why, as a code from a fixed list
# (the page words it). Written by a write only, from the FINAL model_list, in one step; a preview writes nothing.
# The file is PLAN_MEMBERSHIP_FILE, else `plan-membership.json` beside the config (/etc/litellm/plan-membership.json).
WHY_NONE_CODES = ("paused", "needs_owner", "failing", "not_enabled", "quota_spent", "no_key", "scarce_not_member",
                  "no_eligible_model", "refused_by_plan")
# the-planner-heads-room-lanes-with-weak-or-unrated-models >>
# Quality first on the room lanes. Measured 2026-10-01 on one gateway: `strong` was headed by an unrated
# `nemotron-3-super:free`, `reasoning`/`code` by `nemotron-3-super` and `gpt-oss-20b` (23 of 55 bad rooms in
# 14 days), while `qwen3.8-27b` (agentic 82.1) and `glm-5.3` (75.0) stood behind them: a "proven but
# unrated" bypass and a penalty that counts only evidence let habit beat a rating, and habit feeds itself
# (more use, more evidence). The rule here: a published rating at or above the lane's floor comes before
# a rating under it, which comes before no rating; evidence (`lead_penalty`) only separates models within
# TIE_WINDOW points of the best rated one, so it can never lift a model across a wider gap.
# The prompt-cache class (`evidence.cache_held_class`) is no evidence of that kind: it only orders routes of EQUAL rating, after the rating.
QUALITY_INDEX = gateway_store.store_path("quality-index")
TIE_WINDOW = 5.0
APART_PENALTY_SLACK = 4        # policy `apart_penalty_slack`: a head that keeps a lane apart from another lane's head may carry this much more lead penalty than the head it replaces (one weak-tools' worth)
INDEX_META = ("overall", "source", "updated", "evidence", "released", "family_key", "as_of", "stale",
              "sources", "names", "arena", "overall_raw", "scale")
# vendor directories an index key may carry in front of the family name, and a leading word an id drops
INDEX_VENDORS = ("nvidia", "meta", "google", "openai", "qwen", "mistralai", "deepseekai", "moonshotai",
                 "zaiorg", "zai", "minimaxai", "microsoft", "ibm", "cohere", "xai", "anthropic")
_NOISE_TAIL = re.compile(r"(?:-(?:bf16|fp16|fp8|fp4|nvfp4|int4|int8|awq|gptq|gguf|instruct|it|chat|latest|"
                         r"free|preview))+$")
# a flagship's parameter count (three digits or more) and its active-parameter tail: `-120b-a12b`. A small
# count (`20b`) is never stripped - `gpt-oss-20b` is not `gpt-oss-120b`.
_SIZE_TAIL = re.compile(r"-?\d{3,}(?:\.\d+)?b(?:-?a\d+(?:\.\d+)?b)?$")
_FLAT_SIZE_TAIL = re.compile(r"\d{3,}(?:\.\d+)?b(?:a\d+(?:\.\d+)?b)?$")
_FLAT_QUANT = re.compile(r"(?:nvfp4|fp8|fp4|bf16|fp16|int4|int8|awq|gptq|gguf)+$")
# The tail an index key carries when it rates the same weights in another precision or packaging. DATA, not logic: a new format is one more
# word here. Read by `scoring.quantization_variants`, which treats index keys that differ ONLY by such a tail (and share a `family_key`) as one
# model rather than as an ambiguous match. Flat (lower-case, no separators), because index keys are matched flat. Wider than `_FLAT_QUANT` on
# purpose: that one only shortens a stem for matching, this one decides a rating, and is applied to keys already known to be one family.
QUANT_VARIANT_SUFFIXES = ("nvfp4", "mxfp4", "fp4", "fp8", "fp16", "bf16", "int4", "int8", "w4a16", "w8a8", "awq", "gptq", "gguf", "mlx",
                          "q4km", "q4ks", "q5km", "q6k", "q80", "q8", "q4")
_FLAT_QUANT_VARIANT = re.compile(r"(?:%s)+$" % "|".join(sorted(QUANT_VARIANT_SUFFIXES, key=len, reverse=True)))
# a-room-lane-head-has-a-day-and-a-provider-has-headroom >>
ROOM_LANE_MIN_DAILY = 300
# docs/plans/PLAN-code-lane-by-coding-evidence.md (first version) >>
# What a lane is judged on, and by what bar, is decided ONCE per run, here, and written into the lane's tier (`lane_tier` returns it):
# `rating_category`, `min_quality` and `request_tokens`. Every reader (`eligible`, `clears_strict_floor`, `quality_class`, `below_floor_head`,
# `floor_reason`, `may_lead`, the chain cut, `rating_of`, `published_rating`) reads those keys and nothing else decides them.
FLOOR_POOL_MIN = 3             # fewer rated routes than this are not a distribution: the lane gets no derived floor and nothing is refused
OUTCOMES_FRESH_HOURS = 24      # model-outcomes is rewritten every ~3 h; a file older than this is no evidence (policy `outcomes_fresh_hours`)
CANVAS_MIN_WINDOW = 16384      # the room client SDK refuses a model whose context is under this (LLMContextWindowTooSmallError); policy `canvas_min_window`
OUTCOMES_FILE = gateway_store.store_path("model-outcomes")
# Rating by outcomes >> what a route's rooms achieved orders routes of EQUAL rating
# (`outcome_rank`): merged rooms per lane (`model-outcomes.json`) and first-round review verdicts per model (`route-verdicts.json`), each judged
# against the rest of the same lane / the same store, from `OUTCOME_MIN_ROOMS` rooms on. Policy: `outcome_rank` (off | shadow | apply),
# `outcome_min_rooms`, `route_verdicts_fresh_hours`. Shadow is the default: the table and the would-be heads are printed, no lane moves.
ROUTE_VERDICTS_FILE = os.path.join(os.path.dirname(OUTCOMES_FILE), "route-verdicts.json")      # carried beside model-outcomes.json (litellm-usage-push)
OUTCOME_RANK_MODES = ("off", "shadow", "apply")
OUTCOME_RANK_MODE = "shadow"
OUTCOME_MIN_ROOMS = 8          # fewer rooms of a route on a lane say nothing yet: its class stays the middle one ("collecting (n/8)")
OUTCOME_Z = 1.96               # the Wilson interval a route must clear the rest of its lane by: one lucky room never counts
VERDICTS_FRESH_HOURS = 48      # route-verdicts is rewritten with model-outcomes; a file older than this is no evidence (the store's own `FRESH_HOURS`)
ROOM_WINDOW_FILE = gateway_store.store_path("room-window")
CONDENSE_LANE = "condense"
CONDENSE_HEADROOM = 1.25       # a summary grows with the view it summarises: the lane's window is the measured p90 and a quarter more
HEAD_EVIDENCE_HOURS = gateway_store.HEAD_EVIDENCE_HOURS   # one window for the planner and the guard
BILLING_WORDS = re.compile(r"insufficient[ _]?(?:quota|funds|credit)|payment|billing|\b402\b|\b401\b", re.I)
INCAPACITY_WORDS = re.compile(r"\b(?:404|410)\b|\bno tools?\b|tools? (?:are |is )?(?:not|un)supported|"
                              r"does not support (?:tool|function)|context (?:length|window)|maximum context|"
                              r"not found|no longer available|does not exist", re.I)
BUSY_WORDS = re.compile(r"rate[ _-]?limit|too many requests|quota|resource[ _]?exhausted|"
                        r"requests? per (?:minute|day)|try again (?:later|in)|daily (?:limit|band)", re.I)
# agent-lanes-survive-one-provider >>
LANE_FLAGS = ("_below_room_floor", "_low_capacity","_low_tpm", "_weak_tools", "_tools_unknown", "_unproven", "_reserve",
              "_reserve_strength", "_busy")
LANE_BOOKING_SHARE = 0.5      # one lane books at most this share of its head's daily band (policy `lane_booking_share`)
# A subscription that stepped off paid used to leave six routes behind it. Where the
# hand-written ones wait for the subscription to come back, and what their names resolve to meanwhile.
STEPPED_OFF = gateway_store.store_path("stepped-off")
# How a lane group divides its traffic between the head and the standby under `simple-shuffle`. The standby copy is there so the group is never
# empty (a cooled-down head would otherwise answer "No deployments available" instead of falling through the chain); it is not there to take
# traffic. At weight 1 against 20 it took one request in 21 with no failure at all, so a room talked to a second model about every twentieth
# step and lost its prompt cache on each switch. Weight 0 takes none while the head is healthy and all of it when the head is cooled down
# (measured on the gateway's own router, litellm 1.99.0, 300 calls each: 20/1 gave 287 head and 13 standby, 20/0 gave 300 and 0; with the head
# refusing, both gave 298 standby and 2 on the first link - the group is never empty).
HEAD_WEIGHT = 20
STANDBY_WEIGHT = 0
# Who really answers a lane (`lane_served`, read from the spend log): a head that served under half of a lane's successful
# calls in the last 24 h is not the head (`modelplan.served`). How many successes a lane needs before its figure counts, and what share makes a
# model "the one that serves it", is `lane_served.MIN_OK` / `MIN_SHARE` (one definition, also the one the room ladder reads). The
# head must have been tried SERVED_MIN_ATTEMPTS times (a model out of the head position gets no attempts, so it is not judged on
# silence), and the model that serves at least half of a lane must be published at or over the lane's own floor (`min_quality`, the number the plan admits
# a head by: the policy's, else derived from the pool) or the lane is marked degraded. There is no second bar for the flag.
SERVED_MIN_ATTEMPTS = 5
# ...and a head whose own calls mostly succeed is not failing: its low share is a limit on its volume (a daily allowance, a pace, a cooldown), and moving it
# behind a model that serves the rest changes nobody's answers while leaving its allowance unspent. It gives way only when it answers fewer than this share of its attempts.
SERVED_MIN_ANSWERED = 0.5
# Hysteresis: a live head is demoted below SERVED_MIN_ANSWERED, but a model that is not the live head (one a demotion put behind another, or a
# challenger) takes the head only when it answers at least SERVED_MIN_ANSWERED + this margin of its attempts, so a ratio near the line does not flip the
# head every run (each flip is a proxy restart and a lost prompt cache).
SERVED_RESTORE_MARGIN = 0.15
# A lane's head that fails its calls is held out of its candidate list by the same numbers, live (`answering`, policy `head_failing:`; `quota_gate.failing_filter`): `model-plan --adapt` marks a (lane, deployment)
# `failing` when it answered under SERVED_MIN_ANSWERED of at least SERVED_MIN_ATTEMPTS calls in the last HEAD_FAILING_WINDOW_MINUTES, and clears the mark only after
# HEAD_FAILING_DWELL_MINUTES and at SERVED_MIN_ANSWERED + SERVED_RESTORE_MARGIN; a mark with no calls to judge it by is let go after HEAD_FAILING_MAX_AGE_HOURS.
HEAD_FAILING_WINDOW_MINUTES = 60
HEAD_FAILING_DWELL_MINUTES = 120
HEAD_FAILING_MAX_AGE_HOURS = 6
# A route that is asked seldom on a lane never reaches SERVED_MIN_ATTEMPTS calls in the window: a room pins the link that answered after a few falls (`room_sticky`), so a
# head that fails gets two or three calls an hour. Measured 2026-10-24: a review lane's head failed 2 calls of 2 in one reviewer while two links answered 28 and 27, and it stayed
# head. With fewer calls than that, its last HEAD_FAILING_STREAK calls all failing (and under SERVED_MIN_ANSWERED of the window answered) mark it too; the last
# HEAD_FAILING_STREAK all answering (at the restore share, after the dwell) clear it. A lane with SERVED_MIN_ATTEMPTS calls in the window is judged by its share alone.
HEAD_FAILING_STREAK = 2
# ...and a lane asked only a few times a day (a lead lane's head gets 2 to 8 calls a day) has fewer than HEAD_FAILING_STREAK calls in any hour, so the hour could never mark it and the mark was
# let go at HEAD_FAILING_MAX_AGE_HOURS: measured 2026-11-10, a head with 0 of 8 and 0 of 6 calls answered on two days headed `lead` again. With fewer than the streak in the hour, its last
# HEAD_FAILING_STREAK calls over this many hours are read instead (the spend log holds a day); the mark is let go at max age only when that window has no streak of failures either.
HEAD_FAILING_STREAK_HOURS = 24
# ...and a head that answers but runs out its time on too many of the rest is failing as well (policy `head_failing.timeout_max`; 0 turns the leg off): with
# SERVED_MIN_ATTEMPTS calls in the window, the Wilson lower bound of the share that ran out their time with no answer (a stream with no first token by its row's
# timeout, a timeout, a call held until the client hung up) over this. 0.10, under the time-box's cut share (TIMEBOX_MAX_CUT_SHARE, 0.15) on purpose: a cut here costs the whole timeout, and measured 2026-11-03 on one gateway a head cut on 14 to 18 percent of its calls never had a bound over 0.15 (0.112 over 12 h of 368 calls, 0.150 over 24 h of 836) and led its lanes all day; at 0.10 the replay of the day marked it for 8 to 11 of 12 h and left healthy busy heads (1 to 2 percent) alone. One number for how often a head may be cut before its answer starts is no longer shared with the box:
# one number for "how often may a head be cut before its answer starts", whether the cut is the box's or the row's timeout. Measured 2026-11-02 on one gateway:
# a review head answered 46 of its 77 calls in three hours (over SERVED_MIN_ANSWERED, never marked) and ran out its 120 s on the other 31.
HEAD_FAILING_TIMEOUT_MAX = 0.10
# ...judged over this many hours of the lane's calls (policy `head_failing.timeout_hours`; 0 = the window alone): a head a lane asks a few times an hour has too few calls in one hour for a bound to clear the
# line. Measured 2026-11-03 on one gateway: a head cut on 21 of its 141 review calls in 12 h (14.9%), at most 46 in an hour and under 15 in half of them. Six hours is HEAD_FAILING_MAX_AGE_HOURS: a
# mark rests on what the head did lately, so a head that has answered in time since it was marked is let go within hours, not a day. One route is not judged by its calls on another lane: the same route
# was cut on 2.6% of 266 code calls and 25.9% of 81 plan calls.
HEAD_FAILING_TIMEOUT_HOURS = 6
# ...and a boxed head that is cut at its box on too many of its calls just now is failing as well (policy `head_failing.cut_share`, `cut_minutes`, `cut_min_calls`; `cut_share` 0 turns
# the leg off). The box is a trade the planner made on the day's evidence (TIMEBOX_MAX_CUT_SHARE over 24 h) and its own cuts feed neither the share nor the timeout leg above, so a
# provider that starts hanging mid-day kept the head for as long as the day's tail stayed small: measured 2026-11-20 on one gateway, a boxed head went from 0 cuts an hour to 29 of
# about 70 calls in the hour, every probe on the lane took 51 s (the box, then the next link), and the lane read ok. The short window is what makes it react: with CUT_MIN_CALLS calls
# (its answers, its failures and its cuts) in the last CUT_MINUTES, a cut share over CUT_SHARE marks it, and it stays marked while the share is over it.
HEAD_FAILING_CUT_SHARE = 0.25
HEAD_FAILING_CUT_MINUTES = 30
HEAD_FAILING_CUT_MIN_CALLS = 8
# room-lanes-collapsed-to-one-deployment >>
# Every room lane keeps a chain. Each rule the planner applies is reasonable alone (quality-first heads, twins
# obey lane rules, no google mid-chain, request caps, a paused band) and together they left `code`, `review`
# and `reasoning` ONE deployment each - nvidia_nim nemotron-3-super - with no fallbacks, on a provider that
# answers 429 above ~40 requests a minute for the whole account (926 in 30 minutes, 2026-10-04). A lane that is
# short is widened here, one rule at a time and in this order, and every rule relaxed is said in the output:
#   1. an unrated model may sit behind the rated ones;
#   2. a `midchain_unsafe` provider may be the LAST link;
#   3. a lower quality floor (10, then 20 points under the lane's).
# What is never relaxed: a deny, the lane's own exclusions, a missing key, a measured failure, a context or a
# request cap under the lane's `request_tokens`, the price ceiling, and money (paid providers stay out).
WIDEN_LINKS = 3
WIDEN_PROVIDERS = 2
WIDEN_FLOOR_STEPS = (10, 20)
# Widening adds a link only on positive evidence that it works on THIS account. A listed model is not evidence:
# measured 2026-10-04, `deep-research-max-preview` (its probe answered 429 "quota exceeded") and `antigravity-preview`
# (its probe answered 400 "only supports Interactions API") were each placed as the fb2 of four lanes. Three sources
# count, and they are files, so a preview and a write read the same ones:
#   * a successful call in the spend log within WIDEN_EVIDENCE_DAYS (`reliability.json`'s per-deployment days; the
#     provider's own rate does not count - its other models' calls say nothing about this one);
#   * a passed probe (`probe.json`, `ok: true`, inside PROBE_TRUST_HOURS);
#   * a learned limit row (plan_limits.py) with `usable: true`.
WIDEN_EVIDENCE_DAYS = 7
WHY_NO_TOOLS = "no measured or declared tool calls"
WHY_TOOLS_NOT_SHOWN = "tool calling is not shown for it here (no claim, no measurement, no confirming probe)"
NO_EVIDENCE = ("no evidence it works on this plan (no successful call in %d days, no passed probe, no learned usable limit)"
               % WIDEN_EVIDENCE_DAYS)
# only-two-providers-can-lead-an-agent-lane (M4) >>
# Evidence beats a declared guess in capacity. A declared daily number (a blanket per-provider figure, a family pattern) is a guess about a
# model that nobody ever measured one by one; the spend log is the model's own record. Measured 2026-10-11: declared 20 a day, served 309
# at 94 percent, so `below_room_floor` kept a model that carried a lane out of every head pool. What the route served raises the capacity
# the plan books and heads against - never lowers a declared one, never exceeds a cap, and fades when the traffic stops.
OBSERVED_CAPACITY_CAP = 1000          # requests a day an observation may raise a capacity to (policy `observed_capacity_cap`; 0 switches it off)
OBSERVED_CAPACITY_HALF_LIFE = 2.0     # days: yesterday's served count counts half as much as today's (`observed_capacity_half_life_days`)
# only-two-providers-can-lead-an-agent-lane (M3) >>
# An audition path for the unmeasured. A gateway tool verdict needs a deployment and a deployment needs a lane, so a route that no lane carries
# can never be measured, never lead, and the loop is closed. A room lane therefore gives each provider none of whose routes has been measured
# (a gateway tool verdict AND a served call) one late link to its best rated candidate for the lane. The head requirements (`head_gaps`)
# keep it from ever leading; once it is measured the provider competes by the ordinary rules and the link is no longer written as an audition.
AUDITIONS_PER_LANE = 1                # policy `audition_per_lane`: auditioned links one lane carries (0 switches auditions off)
AUDITIONS_PER_PROVIDER_DAY = 2        # policy `audition_per_provider_day`: lanes that may audition one provider in one plan (a plan is the day's standing state)


def plan_membership_path():
    return gateway_store.store_path("plan-membership", gateway_store.CONFIG)


def answer_seen_path():
    return gateway_store.store_path("answer-seen", plan_membership_path())      # ANSWER_SEEN_FILE, else beside the plan-membership file

__all__ = ['APART_PENALTY_SLACK', 'AUDITIONS_PER_LANE', 'AUDITIONS_PER_PROVIDER_DAY', 'BEST_INDEX', 'BEST_SCORE', 'BIG_BENCH', 'BIG_DIRECT_FIELDS', 'BIG_SIZE_FIELDS', 'BIG_TOOL_FIELDS', 'BILLING_WORDS', 'BOUND_TOLERANCE', 'BUSY_WORDS', 'CANVAS_MIN_WINDOW', 'CATALOG', 'CHAIN_DEADLINE_CALLBACK', 'CHAIN_DEADLINE_MODULE', 'CONDENSE_HEADROOM', 'CONDENSE_LANE', 'DEFAULT_TIERS', 'DEFAULT_WEIGHTS', 'ENV_FILE', 'FIM_MARK_RE', 'FLOOR_POOL_MIN', 'HEAD_EVIDENCE_HOURS', 'HEAD_FAILING_DWELL_MINUTES', 'HEAD_FAILING_MAX_AGE_HOURS', 'HEAD_FAILING_STREAK', 'HEAD_FAILING_TIMEOUT_HOURS', 'HEAD_FAILING_TIMEOUT_MAX', 'HEAD_FAILING_WINDOW_MINUTES', 'HEAD_P95_SECONDS', 'HEAD_PROBES', 'HEAD_WEIGHT', 'HEALTH_FILE', 'INCAPACITY_WORDS', 'INDEX_META', 'INDEX_VENDORS', 'LANE_BOOKING_SHARE', 'LANE_FLAGS', 'LANE_WAIT_CALLBACK', 'LANE_WAIT_MODULE', 'LAST_CHANCE_GATE_MODULE', 'LAST_CHANCE_LANE', 'LAST_CHANCE_PER_PROVIDER', 'LAST_CHANCE_TIER', 'LATENCY_MIN_CALLS', 'CHAIN_BUDGET_SECONDS', 'TIMEOUT_RETRIES', 'HEAD_BUDGET_SHARE', 'LEAD_CHAIN_MAX', 'LEAD_FREE_PER_PROVIDER', 'LEAD_GATE_MODULE', 'LEAD_LANE', 'LEAD_PER_PROVIDER', 'LEAD_TIER', 'LIB_DIR', 'LINK_TIMEOUT_SECONDS', 'LITELLM_DIR', 'LOCAL_ENV_FILE', 'LOCAL_WINDOW_CALLBACK', 'LOCAL_WINDOW_MODULE', 'NO_EVIDENCE', 'OBSERVED_CAPACITY_CAP', 'OBSERVED_CAPACITY_HALF_LIFE', 'OTHER_MODALITY', 'OUTCOMES_FILE', 'OUTCOMES_FRESH_HOURS', 'OUTCOME_MIN_ROOMS', 'OUTCOME_RANK_MODE', 'OUTCOME_RANK_MODES', 'OUTCOME_Z', 'ROUTE_VERDICTS_FILE', 'VERDICTS_FRESH_HOURS', 'PERMANENT_PROBE', 'PERMANENT_PROVIDER', 'POOL_KEYS', 'PROBE_STORE_FILE', 'PROBE_TRUST_HOURS', 'PROVIDER_STATE_FILE', 'QUALITY_INDEX', 'QUANT_VARIANT_SUFFIXES', 'QUOTA_GATE_CALLBACK', 'QUOTA_GATE_MODULE', 'RELIABILITY', 'RELIABILITY_HALF_LIFE_DAYS', 'RELIABILITY_MIN_EVIDENCE', 'RELIABILITY_PRIOR_WEIGHT', 'RELIABILITY_VOLUME_FLOOR', 'RELIABILITY_WINDOW_DAYS', 'ROOM_LANE_MIN_DAILY', 'ROOM_STICKY_CALLBACK', 'ROOM_STICKY_MODULE', 'ROOM_WINDOW_FILE', 'ROOM_GATE_CALLBACK', 'ROOM_GATE_MODULE', 'PAID_VARIANT_GATE_CALLBACK', 'PAID_VARIANT_GATE_MODULE', 'RPM_GATE_CALLBACK', 'SESSION_HEADER_CALLBACK', 'SESSION_HEADER_MODULE', 'SERVED_MIN_ANSWERED', 'SERVED_MIN_ATTEMPTS', 'SERVED_RESTORE_MARGIN', 'SLOW_ROUTES_MAX_AGE', 'STANDBY_WEIGHT', 'STEPPED_OFF', 'STREAM_DEADLINE_CALLBACK', 'STREAM_DEADLINE_MODULE', 'TAIL_PER_LANE', 'TIE_WINDOW', 'TIMEBOX_FALL_SECONDS', 'TIMEBOX_GRID', 'TIMEBOX_MAX_CUT_SHARE', 'TIMEBOX_MIN_CALLS', 'TIMEBOX_PACE_RATIO', 'TIMEBOX_STALL_RATIO', 'TOKENS', 'USAGE', 'WHY_NONE_CODES', 'WHY_NO_TOOLS', 'WHY_TOOLS_NOT_SHOWN', 'WIDEN_EVIDENCE_DAYS', 'WIDEN_FLOOR_STEPS', 'WIDEN_LINKS', 'WIDEN_PROVIDERS', 'WINDOW_ROOM_SHARE', '_FLAT_QUANT', '_FLAT_QUANT_VARIANT', '_FLAT_SIZE_TAIL', '_NOISE_TAIL', '_SIZE_TAIL', 'answer_seen_path', 'local_window', 'plan_membership_path']
