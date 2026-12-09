# -*- coding: utf-8 -*-
"""How much of a room's prompt each served model answers from its prompt cache, read from the spend log.

A room re-sends 30-47k tokens per step. Whether the provider serves most of them from its cache differs by model from
nothing to nearly all of it (measured 2026-10-18, seven days of successful agent-lane calls over 20k tokens: from 0% to
93% cached). Nothing in the gateway read that figure per model, so a zero could not be told apart from three different
things, and they have three different owners:

  provider_no_cache  the call before it, in the same room on the same model, had no cache either: the provider does not
                     report (or does not keep) a cache for this model. Not ours to fix; the planner can avoid the route.
  layer_prefix       our layer broke the prefix: the room's previous call was answered by another model, or this is the
                     room's first call, or the room was idle past `GAP_MINUTES` (a resume). Ours.
  replica_miss       the previous call of the same room on the same model DID hit: the provider's cache missed in the
                     middle of a room (another replica answered). Not ours either, and not avoidable by routing.

This module is the one reader of that figure. It has no side effects at import:

  * `sql(lanes, hours)`   the query: per served model and per call kind (hit, or which kind of zero) the calls, prompt
                          tokens and cached tokens (`startTime` is UTC, so the window is taken from `now() AT TIME ZONE 'UTC'`);
  * `parse(text)`         psql's `-A -F|` output as rows;
  * `summarise(rows)`     per model: volume, `cached_share`, `zero_share`, the zero tokens split by cause, `held_share`
                          (the cached share of the calls our layer did NOT break) and, for a model that carries
                          `CAUSE_MIN_TOKEN_SHARE` of the tokens with a zero share over `CAUSE_MIN_ZERO_SHARE`, its `cause`;
  * `fetch(lanes, hours)` sql + psql, or None when the log cannot be read: an unreadable log is "no data", never "all warm";
  * `agent_lanes(pol)`    the lanes a room runs its steps on, read from the lane roles (a role, never a lane name);
  * `held_class(row)`     the coarse class the planner breaks a tie of EQUAL ratings by (never above a rating), only on a route
                          whose price or limit counts tokens (`modelplan.limits.token_bound`).

The room is the spend log's `user_api_key_alias` (a room's key is minted `room-<id>-<task>`); a call with no alias has no
room, so its previous call is unknown and it counts as a first call.
"""
import os
import subprocess
import sys

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "lane_roles.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import lane_roles                                                  # noqa: E402  (what a lane is for: the loop roles are the room lanes)

DB = "litellm"
WINDOW_HOURS = 168               # seven days
MIN_PROMPT_TOKENS = 20000        # a room-sized call; a small one has too little prefix for the cache to matter
GAP_MINUTES = 10                 # a room idle longer than this lost its cache for any model: a resume, not a switch
CAUSE_MIN_TOKEN_SHARE = 0.05     # a model needs this share of the agent-lane tokens to be classified...
CAUSE_MIN_ZERO_SHARE = 0.30      # ...and this share of its calls with no cache at all
TOP_MODELS = 40

# the call kinds the query yields; the first is a hit, the others are zero-cache calls told apart by the room's previous call
HIT, GAP, SWITCH, MISS, STREAK = "hit", "zero_gap", "zero_switch", "zero_miss", "zero_streak"
KINDS = (HIT, GAP, SWITCH, MISS, STREAK)
CAUSE_OF = {GAP: "layer_prefix", SWITCH: "layer_prefix", MISS: "replica_miss", STREAK: "provider_no_cache"}

# the planner's coarse class of a measured held share: five buckets of 20 points, so two routes a few points apart
# are one class and a re-plan on its own output gives the same order. A route with fewer than MIN_CALLS measured calls
# is unmeasured and counts as the middle class: neither preferred over a measured-good route nor behind a measured-poor one.
# So does a route where a cached prefix saves nothing (billed or limited per request: `modelplan.limits.token_bound`).
HELD_BUCKETS = 5
HELD_UNKNOWN = HELD_BUCKETS // 2
MIN_CALLS = 100


def agent_lanes(pol=None):
    """The lanes a room runs its steps on: every loop role a room may run on (`lane_roles.loop_lanes`), in the roles table's order."""
    return lane_roles.loop_lanes(pol or {})


def sql(lanes, hours=WINDOW_HOURS, min_prompt=MIN_PROMPT_TOKENS, gap_minutes=GAP_MINUTES):
    """One row per (served model, call kind). The window functions see the room's previous call inside the window."""
    quoted = ",".join("'%s'" % str(lane).replace("'", "") for lane in lanes) or "''"
    return (
        "WITH c AS (SELECT model, coalesce(api_base, '') AS b, "
        "coalesce(nullif(metadata->>'user_api_key_alias',''), 'call-' || request_id) AS room, "
        "\"startTime\" AS t, prompt_tokens AS p, "
        "coalesce((metadata->'usage_object'->'prompt_tokens_details'->>'cached_tokens')::numeric, 0) AS cached "
        "FROM \"LiteLLM_SpendLogs\" "
        "WHERE \"startTime\" > (now() AT TIME ZONE 'UTC') - interval '%(hours)d hours' AND status = 'success' "
        "AND prompt_tokens > %(min)d AND model <> '' "
        "AND split_part(coalesce(nullif(model_group,''), model), '-fb', 1) IN (%(lanes)s)), "
        "l AS (SELECT *, lag(model) OVER w AS pm, lag(cached) OVER w AS pc, lag(t) OVER w AS pt "
        "FROM c WINDOW w AS (PARTITION BY room ORDER BY t)), "
        "k AS (SELECT *, CASE WHEN cached > 0 THEN '%(hit)s' "
        "WHEN pm IS NULL OR t - pt > interval '%(gap)d minutes' THEN '%(zgap)s' "
        "WHEN pm <> model THEN '%(zswitch)s' WHEN pc > 0 THEN '%(zmiss)s' ELSE '%(zstreak)s' END AS kind FROM l) "
        "SELECT model, kind, count(*), sum(p), sum(cached), b FROM k GROUP BY 1, 2, 6 ORDER BY 1, 2;"
        % {"hours": int(hours), "min": int(min_prompt), "lanes": quoted, "gap": int(gap_minutes),
           "hit": HIT, "zgap": GAP, "zswitch": SWITCH, "zmiss": MISS, "zstreak": STREAK})


def parse(text):
    """psql `-A -F'|' -t` output as `(model, kind, calls, tok_in, cached[, api_base])` rows; a malformed line is dropped."""
    rows = []
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) not in (5, 6) or parts[1] not in KINDS:
            continue
        try:
            rows.append((parts[0], parts[1], int(parts[2]), int(float(parts[3] or 0)), int(float(parts[4] or 0))) + tuple(parts[5:]))
        except ValueError:
            continue
    return rows


def _share(part, whole, digits=3):
    return round(part / float(whole), digits) if whole else None


def summarise(rows, min_token_share=CAUSE_MIN_TOKEN_SHARE, min_zero_share=CAUSE_MIN_ZERO_SHARE, key_of=None):
    """`{"models": [...], "calls": n, "tok_in": n}` from the query's rows, the model with the most tokens first.

    Per model: `calls`, `tok_in`, `cached_tokens`, `cached_share` (cached tokens over prompt tokens), `zero_calls`, `zero_share`
    (calls with no cache at all over calls), `token_share` (of every model's tokens), `causes` (tokens of the zero-cache calls,
    by what the room's previous call says), `held_share` (cached tokens over the prompt tokens of the calls our layer did not
    break - what the route delivers when it is given a warm prefix), and `cause`: set only for a model with at least
    `min_token_share` of the tokens and a `zero_share` over `min_zero_share`: `provider_no_cache`, `layer_prefix` or `replica_miss`,
    whichever holds the most zero-cache tokens; `never_reports` is True when no call of the model had any cache. `key_of(model, api_base)` (the
    gateway passes `provider_map.store_key`'s answer) files a row under its deployment, `key`, so two providers serving one string are two rows."""
    by_model, served = {}, {}
    for model, kind, calls, tok_in, cached, *base in rows or []:
        key = (key_of(model, base[0]) if key_of and base else None) or model
        served.setdefault(key, model)
        row = by_model.setdefault(key, {"calls": 0, "tok_in": 0, "cached_tokens": 0, "zero_calls": 0, "layer_calls": 0,
                                        "layer_tokens": 0, "kinds": {k: [0, 0] for k in KINDS}})
        row["calls"] += calls
        row["tok_in"] += tok_in
        row["cached_tokens"] += cached
        row["kinds"][kind][0] += calls
        row["kinds"][kind][1] += tok_in
        if kind != HIT:
            row["zero_calls"] += calls
        if kind in (GAP, SWITCH):
            row["layer_calls"] += calls
            row["layer_tokens"] += tok_in
    total_tokens = sum(r["tok_in"] for r in by_model.values())
    total_calls = sum(r["calls"] for r in by_model.values())
    models = []
    for model, r in by_model.items():
        by_cause = {}
        for kind in (GAP, SWITCH, MISS, STREAK):
            by_cause[kind] = r["kinds"][kind][1]
        grouped = {}
        for kind, tokens in by_cause.items():
            grouped[CAUSE_OF[kind]] = grouped.get(CAUSE_OF[kind], 0) + tokens
        out = {"model": served[model], "key": model, "calls": r["calls"], "tok_in": r["tok_in"], "cached_tokens": r["cached_tokens"],
               "cached_share": _share(r["cached_tokens"], r["tok_in"]),
               "zero_calls": r["zero_calls"], "zero_share": _share(r["zero_calls"], r["calls"]),
               "token_share": _share(r["tok_in"], total_tokens, 4),
               "held_share": _share(r["cached_tokens"], r["tok_in"] - r["layer_tokens"]),
               "held_calls": r["calls"] - r["layer_calls"],
               "never_reports": r["cached_tokens"] == 0,
               "causes": dict(by_cause)}
        zero = out["zero_share"] or 0
        if (out["token_share"] or 0) >= min_token_share and zero > min_zero_share:
            ranked = sorted(grouped.items(), key=lambda kv: (-kv[1], kv[0]))
            out["cause"] = "provider_no_cache" if out["never_reports"] else ranked[0][0]
        models.append(out)
    models.sort(key=lambda m: (-m["tok_in"], m["model"]))
    return {"calls": total_calls, "tok_in": total_tokens, "models": models}


def fetch(lanes, hours=WINDOW_HOURS, runner=None):
    """`summarise` of the last `hours` hours, or None when the log cannot be read or no lane is named."""
    if not lanes:
        return None
    command = ["su", "postgres", "-c", "psql -d %s -X -P pager=off -A -F'|' -t -c \"%s\""
               % (DB, sql(lanes, hours).replace('"', '\\"'))]
    try:
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=180)
    except Exception:                                             # noqa: BLE001 - no log is no data
        return None
    if getattr(result, "returncode", 1):
        return None
    return summarise(parse(getattr(result, "stdout", "")), key_of=_store_key)


def _store_key(model, api_base):
    """`provider_map.store_key` of a served model at its address, None without the module (the row stays under its served string)."""
    try:
        import provider_map
        return provider_map.store_key({"model": model, "api_base": api_base})
    except Exception:                                             # noqa: BLE001 - no identity is the legacy key, never a guess
        return None


def section(lanes, hours=WINDOW_HOURS, runner=None):
    """usage.json `cache_share`: the summary with the window it covers, or `{error}` when the log could not be read."""
    summary = fetch(lanes, hours, runner)
    if summary is None:
        return {"error": "the spend log could not be read for the cache share"}
    summary["models"] = summary["models"][:TOP_MODELS]
    summary.update({"window_hours": int(hours), "min_prompt_tokens": MIN_PROMPT_TOKENS, "gap_minutes": GAP_MINUTES,
                    "lanes": list(lanes)})
    return summary


def held_class(row, min_calls=MIN_CALLS, buckets=HELD_BUCKETS):
    """The planner's class of one `models[]` row, 0 (holds nothing) to `buckets - 1` (holds nearly all); `HELD_UNKNOWN` for no row
    or too few calls to be believed."""
    if not isinstance(row, dict) or int(row.get("held_calls") or 0) < min_calls or row.get("held_share") is None:
        return HELD_UNKNOWN
    return min(buckets - 1, max(0, int(float(row["held_share"]) * buckets)))


def row_of(snapshot, names):
    """The `models[]` row filed under the first of `names` (its deployment's store key, then the spellings of its route) that one is filed
    under: a row's `key` (written since 2026-11-10), else its served-model string. None when none is."""
    models = snapshot.get("models") if isinstance(snapshot, dict) else None
    rows = [row for row in (models if isinstance(models, list) else ()) if isinstance(row, dict)]
    for name in (n for n in names if n):
        found = next((row for row in rows if row.get("key", row.get("model")) == name), None)
        if found is not None:
            return found
    return None
