"""What each lane is asked for, measured from the spend log: the one demand reading the planner's booking reads (`lane-demand.json`).

Per lane (the alias a caller asked for, `-fbN` link suffix removed) and per call SHAPE, over a window (7 days):

  * shape `loop`    a room's steps: the call carries a room in the spend log's `spend_logs_metadata` (`room`),
  * shape `single`  everything else: one completion per call (a scout, a reviewer bundle, a probe, a sub-agent).

For each (lane, shape): calls, calls a day, prompt tokens p50 / p90, latency p50 / p95 (seconds, successful calls), the answer rate
(`status = success`), the callers by `spend_logs_metadata.caller` (who asks) and how many distinct rooms asked. The spend log of the
gateway does not keep a request's tools or a response (`messages`, `response` and `mcp_namespaced_tool_name` are empty), so whether a
call carried tool calls is not measurable here and is not guessed: a lane's tool need stays the policy's `require_tool_calls`.

Read-only on Postgres (`default_transaction_read_only`), one SQL per question, no model or provider name anywhere: a lane is a name the
log holds. The store is `gateway_store.STORES["lane-demand"]`; this module is its owner (the rules and the two queries), the bytes go
through `gateway_store`. `quota-watch` publishes it every few hours (`publish`), `lane-demand --print` (this file run as a script) shows it
without writing.

    python3 lane_demand.py            measure and print, write nothing
    python3 lane_demand.py --write    measure and write the store
"""
import os
import subprocess
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        sys.path.insert(0, _base)
        break
import gateway_store as store                                      # noqa: E402  (the one door to every JSON store)

STORE = "lane-demand"
VERSION = 1
WINDOW_DAYS = 7
FRESH_HOURS = 6                      # `publish` measures again only when the store is older than this
TOP_CALLERS = 6
LANE_SQL = "regexp_replace(coalesce(nullif(model_group, ''), model), '-fb[0-9]+$', '')"
ROOM_SQL = "coalesce(metadata->'spend_logs_metadata'->>'room', '') <> ''"
CALLER_SQL = "coalesce(nullif(metadata->'spend_logs_metadata'->>'caller', ''), '-')"
TAG = "D"                            # every data line starts with it: `su -` may print a login banner before them

SHAPE_SQL = (
    "SELECT '" + TAG + "', " + LANE_SQL + " AS lane, CASE WHEN " + ROOM_SQL + " THEN 'loop' ELSE 'single' END AS shape, "
    "count(*), count(*) FILTER (WHERE status = 'success'), "
    "coalesce(percentile_disc(0.5) WITHIN GROUP (ORDER BY prompt_tokens) FILTER (WHERE status = 'success' AND prompt_tokens > 0), 0), "
    "coalesce(percentile_disc(0.9) WITHIN GROUP (ORDER BY prompt_tokens) FILTER (WHERE status = 'success' AND prompt_tokens > 0), 0), "
    "coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY request_duration_ms) FILTER (WHERE status = 'success') / 1000, 0), "
    "coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY request_duration_ms) FILTER (WHERE status = 'success') / 1000, 0), "
    "count(DISTINCT metadata->'spend_logs_metadata'->>'room') FILTER (WHERE " + ROOM_SQL + "), "
    "coalesce(extract(epoch FROM min(\"startTime\")), 0) "
    "FROM \"LiteLLM_SpendLogs\" WHERE \"startTime\" > now() - interval '%d days' GROUP BY 2, 3;")
CALLER_ROWS_SQL = (
    "SELECT '" + TAG + "', " + LANE_SQL + " AS lane, CASE WHEN " + ROOM_SQL + " THEN 'loop' ELSE 'single' END AS shape, "
    + CALLER_SQL + " AS caller, count(*) FROM \"LiteLLM_SpendLogs\" "
    "WHERE \"startTime\" > now() - interval '%d days' GROUP BY 2, 3, 4;")


def psql(sql):
    """The data lines of one read-only query, each split on `|`, without the tag; `None` when it could not be run."""
    try:                                       # the query goes in on stdin: no shell quoting of a regular expression
        done = subprocess.run(["su", "-", "postgres", "-c", "PGOPTIONS='-c default_transaction_read_only=on' psql -d litellm -P pager=off -A -F'|' -t"],
                              input=sql, capture_output=True, text=True, timeout=180)
    except Exception:                                              # noqa: BLE001 - a reading that cannot be made is no reading
        return None
    if done.returncode:
        return None
    return [line.split("|")[1:] for line in (done.stdout or "").splitlines() if line.startswith(TAG + "|")]


def _int(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _round(text, places=1):
    try:
        return round(float(text), places)
    except (TypeError, ValueError):
        return 0.0


def build(shape_rows, caller_rows, now, window_days=WINDOW_DAYS):
    """`{lane: {shape: row}}` from the two queries' rows. A day is the days the log actually covers inside the window (a young log is not
    averaged over days it does not have), at least one."""
    callers = {}
    for lane, shape, caller, calls in caller_rows:
        callers.setdefault((lane, shape), {})[caller] = _int(calls)
    lanes = {}
    for lane, shape, calls, ok, p50, p90, lat50, lat95, rooms, first in shape_rows:
        calls = _int(calls)
        if not lane or not calls:
            continue
        covered = min(float(window_days), max(1.0, (now - float(first or now)) / 86400.0))
        who = sorted(callers.get((lane, shape), {}).items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_CALLERS]
        lanes.setdefault(lane, {})[shape] = {
            "calls": calls, "calls_per_day": round(calls / covered, 1), "answer_rate": round(_int(ok) / calls, 3),
            "prompt_p50": _int(p50), "prompt_p90": _int(p90), "latency_p50_s": _round(lat50), "latency_p95_s": _round(lat95),
            "rooms": _int(rooms), "callers": dict(who), "days": round(covered, 1)}
    return lanes


def measure(now=None, window_days=WINDOW_DAYS, ask=psql):
    """The demand reading as a dict, or `None` when the spend log could not be read. `ask(sql)` is the one door to Postgres."""
    now = time.time() if now is None else now
    shapes, callers = ask(SHAPE_SQL % window_days), ask(CALLER_ROWS_SQL % window_days)
    if shapes is None or callers is None:
        return None
    return {"version": VERSION, "written": now, "window_days": window_days,
            "lanes": build([row for row in shapes if len(row) == 10], [row for row in callers if len(row) == 4], now, window_days)}


def load(path=None):
    """The stored reading as a dict; `{}` when there is none. The planner's booking pass reads it through here."""
    data = store.read_json(path or store.store_path(STORE), {})
    return data if isinstance(data, dict) else {}


def publish(path=None, now=None, window_days=WINDOW_DAYS, ask=psql, fresh_hours=FRESH_HOURS):
    """Measure and write the store unless the one there is younger than `fresh_hours`. Returns the payload written, else None (fresh, or
    the log could not be read: the last file stays as it was)."""
    now = time.time() if now is None else now
    path = path or (store.store_path(STORE) if STORE in store.STORES else None)
    if path is None:                               # a gateway_store that predates the store: nothing is written to a guessed path
        return None
    written = load(path).get("written")
    if isinstance(written, (int, float)) and now - written < fresh_hours * 3600:
        return None
    payload = measure(now, window_days, ask)
    if payload is not None:
        store.write_json(path, payload)
    return payload


def table(payload):
    """The reading as lines a person reads: one line per (lane, shape), busiest first."""
    rows = [(lane, shape, row) for lane, shapes in (payload.get("lanes") or {}).items() for shape, row in shapes.items()]
    rows.sort(key=lambda item: -item[2]["calls_per_day"])
    out = ["%-14s %-6s %8s %7s %9s %9s %7s %7s %6s  %s" % ("lane", "shape", "calls/d", "ok", "prompt50", "prompt90", "lat50", "lat95", "rooms", "callers")]
    for lane, shape, row in rows:
        out.append("%-14s %-6s %8.1f %6.0f%% %9d %9d %6.1fs %6.1fs %6d  %s" % (
            lane, shape, row["calls_per_day"], row["answer_rate"] * 100, row["prompt_p50"], row["prompt_p90"],
            row["latency_p50_s"], row["latency_p95_s"], row["rooms"], ", ".join("%s %d" % kv for kv in row["callers"].items())))
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    payload = measure()
    if payload is None:
        print("the spend log could not be read")
        return 1
    print("\n".join(table(payload)))
    if "--write" in argv:
        store.write_json(store.store_path(STORE), payload)
        print("written: %s" % store.store_path(STORE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
