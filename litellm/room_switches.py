# -*- coding: utf-8 -*-
"""How often a room's next call is answered by another model than its last one, and what that costs, read from the spend log.

A room is one long conversation re-sending 30-47k tokens a step; the provider answers most of them from the prefix it cached for the
model that served the previous step, so a call served by another model starts with a cold cache. `room_sticky.py` keeps a room on the
link of its lane that holds its prefix; this module is the measurement that says whether it does, so the same query gives the figure
before and after. It has no side effects at import:

  * `sql(lanes, hours)`   one row per (lane, kind of call): the calls, those over `MIN_PROMPT_TOKENS` prompt tokens, and the prompt and
                          cached tokens of those. The kind is told from the room's previous successful call, the room being the key
                          alias (a call with none has no room and is left out):
        first / gap       no previous call, or idle over `GAP_MINUTES` (a resume: no cache to lose);
        same              the previous call was answered by the same model;
        cross             the previous call was on another lane (an escalation, not the lane's choice);
        failed            another model, and a failed request of the room lies between the two calls;
        fallback          another model, no failed request logged, and this call was answered by a fallback link (`<lane>-fbN`): the
                          lane's own group failed this request and the router did not log it as a failure;
        lane              another model, no failure and the lane's own group answered: the router's choice between its deployments.
  * `rooms_sql(lanes, hours)`  per room the distinct served models and the calls of its most used one;
  * `summarise(rows, rooms)`   per lane and in total: `switches` (failed + fallback + lane), `switch_share` of the calls that had a previous
                          call in the window, each kind, and the cached share of the calls over the size floor after a switch against
                          after a call on the same model; and the rooms' median and p90 of distinct models and the share of calls
                          answered by a room's non-dominant model;
  * `fetch(lanes, hours)` sql + psql, or None when the log cannot be read: an unreadable log is "no data", never "no switches";
  * `section(lanes, hours)`    the usage.json `room_switches` value.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cache_share                                           # noqa: E402  (the lanes a room runs on, the size floor, the idle gap)

DB = cache_share.DB
WINDOW_HOURS = cache_share.WINDOW_HOURS
MIN_PROMPT_TOKENS = cache_share.MIN_PROMPT_TOKENS
GAP_MINUTES = cache_share.GAP_MINUTES
MIN_ROOM_CALLS = 10                  # a room with fewer calls says nothing about how often it moves

FIRST, GAP, SAME, CROSS, FAILED, FALLBACK, LANE = "first", "gap", "same", "cross", "failed", "fallback", "lane"
KINDS = (FIRST, GAP, SAME, CROSS, FAILED, FALLBACK, LANE)
SWITCHES = (FAILED, FALLBACK, LANE)              # the kinds that are a change of model inside one lane


def _quoted(lanes):
    return ",".join("'%s'" % str(lane).replace("'", "") for lane in lanes) or "''"


def sql(lanes, hours=WINDOW_HOURS, min_prompt=MIN_PROMPT_TOKENS, gap_minutes=GAP_MINUTES):
    """One row per (lane, kind): `lane|kind|calls|big_calls|big_prompt_tokens|big_cached_tokens`."""
    return (
        "WITH a AS (SELECT request_id, \"startTime\" AS t, metadata->>'user_api_key_alias' AS room, model, status, "
        "split_part(coalesce(nullif(model_group,''), model), '-fb', 1) AS lane, "
        "coalesce(model_group,'') LIKE '%%-fb%%' AS isfb, prompt_tokens AS p, "
        "coalesce((metadata->'usage_object'->'prompt_tokens_details'->>'cached_tokens')::numeric, 0) AS cached "
        "FROM \"LiteLLM_SpendLogs\" WHERE \"startTime\" > (now() AT TIME ZONE 'UTC') - interval '%(hours)d hours' "
        "AND coalesce(metadata->>'user_api_key_alias','') <> '' "
        "AND split_part(coalesce(nullif(model_group,''), model), '-fb', 1) IN (%(lanes)s)), "
        "f AS (SELECT *, sum((status <> 'success')::int) OVER (PARTITION BY room ORDER BY t, request_id) AS cumf FROM a), "
        "s AS (SELECT *, lag(model) OVER w AS pm, lag(lane) OVER w AS pl, lag(cumf) OVER w AS pf, lag(t) OVER w AS pt "
        "FROM f WHERE status = 'success' AND model <> '' WINDOW w AS (PARTITION BY room ORDER BY t, request_id)), "
        "k AS (SELECT *, CASE WHEN pm IS NULL THEN '%(first)s' WHEN t - pt > interval '%(gap)d minutes' THEN '%(gapk)s' "
        "WHEN pm = model THEN '%(same)s' WHEN pl <> lane THEN '%(cross)s' WHEN cumf - pf > 0 THEN '%(failed)s' "
        "WHEN isfb THEN '%(fallback)s' ELSE '%(lane)s' END AS kind FROM s) "
        "SELECT lane, kind, count(*), count(*) FILTER (WHERE p > %(min)d), "
        "coalesce(sum(p) FILTER (WHERE p > %(min)d), 0), coalesce(sum(cached) FILTER (WHERE p > %(min)d), 0) "
        "FROM k GROUP BY 1, 2 ORDER BY 1, 2;"
        % {"hours": int(hours), "lanes": _quoted(lanes), "gap": int(gap_minutes), "min": int(min_prompt), "first": FIRST, "gapk": GAP,
           "same": SAME, "cross": CROSS, "failed": FAILED, "fallback": FALLBACK, "lane": LANE})


def rooms_sql(lanes, hours=WINDOW_HOURS, min_calls=MIN_ROOM_CALLS):
    """One row: `rooms|median distinct models|p90 distinct models|calls|calls of the rooms' non-dominant models`."""
    return (
        "WITH r AS (SELECT metadata->>'user_api_key_alias' AS room, model, count(*) AS n FROM \"LiteLLM_SpendLogs\" "
        "WHERE \"startTime\" > (now() AT TIME ZONE 'UTC') - interval '%(hours)d hours' AND status = 'success' AND model <> '' "
        "AND coalesce(metadata->>'user_api_key_alias','') <> '' "
        "AND split_part(coalesce(nullif(model_group,''), model), '-fb', 1) IN (%(lanes)s) GROUP BY 1, 2), "
        "t AS (SELECT room, count(*) AS models, sum(n) AS calls, max(n) AS top FROM r GROUP BY 1 HAVING sum(n) >= %(min)d) "
        "SELECT count(*), coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY models), 0), "
        "coalesce(percentile_cont(0.9) WITHIN GROUP (ORDER BY models), 0), coalesce(sum(calls), 0), coalesce(sum(calls - top), 0) FROM t;"
        % {"hours": int(hours), "lanes": _quoted(lanes), "min": int(min_calls)})


def parse(text):
    """psql `-A -F'|' -t` output of `sql` as `(lane, kind, calls, big_calls, big_tokens, big_cached)`; a malformed line is dropped."""
    rows = []
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 6 or parts[1] not in KINDS:
            continue
        try:
            rows.append((parts[0], parts[1], int(parts[2]), int(parts[3]), int(float(parts[4] or 0)), int(float(parts[5] or 0))))
        except ValueError:
            continue
    return rows


def parse_rooms(text):
    """The one row of `rooms_sql` as `{rooms, models_median, models_p90, calls, off_dominant_calls}`, or None."""
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 5:
            continue
        try:
            return {"rooms": int(parts[0]), "models_median": round(float(parts[1]), 2), "models_p90": round(float(parts[2]), 2),
                    "calls": int(float(parts[3])), "off_dominant_calls": int(float(parts[4]))}
        except ValueError:
            continue
    return None


def _share(part, whole, digits=3):
    return round(part / float(whole), digits) if whole else None


def _lane_row(kinds):
    """`{kind: [calls, big_calls, big_tokens, big_cached]}` as the lane's summary."""
    switches = sum(kinds[k][0] for k in SWITCHES)
    based = switches + kinds[SAME][0]                  # calls whose previous call was inside the window and the idle gap
    after = [sum(kinds[k][i] for k in SWITCHES) for i in (1, 2, 3)]
    same = kinds[SAME]
    return {"calls": sum(v[0] for v in kinds.values()), "based": based, "switches": switches, "switch_share": _share(switches, based),
            "kinds": {k: kinds[k][0] for k in KINDS},
            "cache_after_switch": _share(after[2], after[1]), "cache_after_same": _share(same[3], same[2]),
            "big_calls_after_switch": after[0], "big_calls_after_same": same[1]}


def summarise(rows, rooms=None):
    """`{"lanes": {lane: row}, "total": row, "rooms": {...} | None}`; a row is built by `_lane_row`."""
    by_lane = {}
    for lane, kind, calls, big, tokens, cached in rows or []:
        kinds = by_lane.setdefault(lane, {k: [0, 0, 0, 0] for k in KINDS})
        for i, value in enumerate((calls, big, tokens, cached)):
            kinds[kind][i] += value
    total = {k: [sum(kinds[k][i] for kinds in by_lane.values()) for i in range(4)] for k in KINDS}
    out = {"lanes": {lane: _lane_row(kinds) for lane, kinds in sorted(by_lane.items())}, "total": _lane_row(total), "rooms": None}
    if rooms:
        out["rooms"] = dict(rooms, off_dominant_share=_share(rooms["off_dominant_calls"], rooms["calls"]))
    return out


def _psql(statement, runner=None):
    command = ["su", "postgres", "-c", "psql -d %s -X -P pager=off -A -F'|' -t -c \"%s\"" % (DB, statement.replace('"', '\\"'))]
    try:
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=180)
    except Exception:                                             # noqa: BLE001 - no log is no data
        return None
    return None if getattr(result, "returncode", 1) else getattr(result, "stdout", "")


def fetch(lanes, hours=WINDOW_HOURS, runner=None):
    """`summarise` of the last `hours` hours, or None when the log cannot be read or no lane is named."""
    if not lanes:
        return None
    switches = _psql(sql(lanes, hours), runner)
    if switches is None:
        return None
    return summarise(parse(switches), parse_rooms(_psql(rooms_sql(lanes, hours), runner)))


def section(lanes, hours=WINDOW_HOURS, runner=None):
    """usage.json `room_switches`: the summary with the window it covers, or `{error}` when the log could not be read."""
    summary = fetch(lanes, hours, runner)
    if summary is None:
        return {"error": "the spend log could not be read for the room switches"}
    summary.update({"window_hours": int(hours), "min_prompt_tokens": MIN_PROMPT_TOKENS, "gap_minutes": GAP_MINUTES,
                    "lanes_read": list(lanes)})
    return summary
