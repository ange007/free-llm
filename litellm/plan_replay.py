# -*- coding: utf-8 -*-
"""The pure half of `model-plan-replay`: what a replay needs that is not a process, a database or a clock of its own.

`model-plan-replay` steps the planner through a window of history and asks, at every step, who heads each lane. This module holds
the parts that can be tested without a gateway: the step grid, the as-of rewrite of a spend-log query, the as-of lookup in a list of
config snapshots, the guard that keeps a replay from writing or calling anything outside its scratch directory, and the numbers a
replay is judged by (head changes per lane per day, A->B->A returns, head life, head share, hours lost to failed links) with the
diff of two runs.

Standard library only (the tool that uses it brings PyYAML). Nothing here names a provider, a model or a lane.
"""
import bisect
import datetime
import json
import os
import re
import statistics
import sys

for _lib in (os.environ.get("FREE_LLM_LIB"), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"), "/usr/local/lib/free-llm"):
    if _lib and os.path.isfile(os.path.join(_lib, "spend_window.py")):
        if _lib not in sys.path:
            sys.path.append(_lib)
        break
import spend_window                                                # noqa: E402  (the one spend reader: the narrow copy's columns)

STEP_MINUTES = 5                      # the quota-replan timer: the cadence `--adapt` runs at on a gateway
DAY = 86400.0
SHORT_LIFE_SECONDS = 90 * 60          # a head that lived under this long is a flap, not a placement

# ----------------------------------------------------------------------------------------------------------------- the grid


def grid(start, end, step_seconds):
    """Epoch seconds `start`, `start + step`, ... below `end`."""
    out, at = [], float(start)
    while at < end - 1e-6:
        out.append(at)
        at += step_seconds
    return out


def iso(epoch):
    """`2026-11-03T17:50:00Z` for an epoch."""
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text, default_zone_utc=True):
    """Epoch seconds of `2026-11-03`, `2026-11-03T17:50`, `2026-11-03 17:50:04` or `...Z` (UTC when no zone is written), or a bare number."""
    text = str(text).strip()
    try:
        return float(text)
    except ValueError:
        pass
    text = text.replace("Z", "+00:00").replace(" ", "T")
    when = datetime.datetime.fromisoformat(text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.timestamp()


def utc_day(epoch):
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).strftime("%Y-%m-%d")


# ------------------------------------------------------------------------------------------------------- the as-of spend log
# The spend log is read by many tools, each with its own `now() at time zone 'UTC'` window and a lower bound only. A replay answers
# each of those questions as the log stood at a past instant `T`: the clock the query reads is `T`, and the table it reads holds only
# the rows that had ended by `T` (a row is written when its request ends). One rewrite serves every reader, so none of them is copied.
_NOW_UTC_PAREN = re.compile(r"\(\s*now\(\)\s+at\s+time\s+zone\s+'UTC'\s*\)", re.I)
_NOW_UTC = re.compile(r"now\(\)\s+at\s+time\s+zone\s+'UTC'", re.I)
_NOW = re.compile(r"\bnow\(\)", re.I)
_OTHER_CLOCKS = re.compile(r"\b(current_date|current_timestamp|localtimestamp|localtime|clock_timestamp|statement_timestamp|"
                           r"transaction_timestamp|timeofday)\b", re.I)
_LEAD = re.compile(r"(?:\s+|--[^\n]*(?:\n|$))*")
_WITH = re.compile(r"with(\s+recursive)?\b", re.I)
SPEND_TABLE = '"LiteLLM_SpendLogs"'


def sql_stamp(epoch):
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def asof_sql(sql, now, source=None):
    """`sql` as it would have read at epoch `now`: its `now()` is that instant and `"LiteLLM_SpendLogs"` holds the rows that had ended.

    A CTE of the table's own name shadows the table for the whole statement (and, not materialised, keeps the `startTime` index in use).
    `source` is the table the CTE reads (the run's narrow copy of the window, `scratch_copy_sql`); the real table when None.
    A query that asks the clock another way (`current_date`, `clock_timestamp()`) is refused: it would silently read the real time."""
    if _OTHER_CLOCKS.search(sql):
        raise ValueError("a query that reads the clock by another name than now() cannot be replayed as of a past instant")
    stamp = sql_stamp(now)
    text = _NOW_UTC_PAREN.sub("(TIMESTAMP '%s')" % stamp, sql)
    text = _NOW_UTC.sub("(TIMESTAMP '%s')" % stamp, text)
    text = _NOW.sub("(TIMESTAMPTZ '%s+00')" % stamp, text)
    if SPEND_TABLE not in text:
        return text
    cte = ('%s AS NOT MATERIALIZED (SELECT * FROM %s WHERE "startTime" <= TIMESTAMP \'%s\' AND "endTime" <= TIMESTAMP \'%s\')'
           % (SPEND_TABLE, source or SPEND_TABLE, stamp, stamp))
    lead = _LEAD.match(text)
    head, body = text[:lead.end()], text[lead.end():]
    found = _WITH.match(body)
    if found:
        return head + body[:found.end()] + " " + cte + "," + body[found.end():]
    return head + "WITH " + cte + " " + body


_INTERVAL = re.compile(r"interval\s+'\s*(\d+(?:\.\d+)?)\s*(second|minute|hour|day|week)s?\s*'", re.I)
_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}


def longest_interval(sql):
    """The longest literal `interval 'N unit'` a statement names, in seconds (0 when it names none): how far back a reader looks."""
    return max([float(n) * _UNIT_SECONDS[unit.lower()] for n, unit in _INTERVAL.findall(sql)] or [0.0])


# ------------------------------------------------------------------------------------------------- the narrow copy of the window
# 14 days of the log are ~73,000 rows but the table is ~914 MB: the message, response and metadata JSON. A replay asks every step's
# questions again, so it first copies its window (plus the readers' longest look-back) with only what the readers read into one small
# table of its own schema, and the as-of CTE reads that. The readers' SQL is not touched: a column it names that the copy does not hold
# is an error of the statement, not a silent zero (`tests/model-plan-replay.py` greps every reader for what it reads from the log).
COPIED_COLUMNS, NOT_COPIED = spend_window.COPIED_COLUMNS, spend_window.NOT_COPIED        # what the copy holds: the one spend reader's definitions
METADATA_KEYS, METADATA_PATHS = spend_window.METADATA_KEYS, spend_window.METADATA_PATHS
SCRATCH_PREFIX = "model_plan_replay_"         # schema of a run: SCRATCH_PREFIX + the pid of the run that made it
LOOKBACK_SECONDS = 7 * DAY                    # the longest window a reader of the log asks (model-usage, model-reliability, lane_demand: 7 days)


def scratch_schema(pid):
    return "%s%d" % (SCRATCH_PREFIX, int(pid))


def scratch_table(pid):
    return '"%s".spend' % scratch_schema(pid)


def stale_scratch(names, alive):
    """The names (`model_plan_replay_<pid>` schemas, `model-plan-replay-<pid>-...` directories) whose run is gone (`alive(pid)` False)."""
    out = []
    for name in names:
        found = re.match(r"model[_-]plan[_-]replay[_-](\d+)(?:$|-)", str(name))
        if found and not alive(int(found.group(1))):
            out.append(name)
    return out


def scratch_copy_sql(pid, start, end):
    """The statements that make a run's narrow copy of the rows that started in [start, end]: schema, table, index, statistics."""
    schema, table = scratch_schema(pid), scratch_table(pid)
    return ('CREATE SCHEMA "%s"; CREATE TABLE %s AS %s; CREATE INDEX ON %s ("startTime"); ANALYZE %s;'
            % (schema, table, spend_window.copy_select_sql(start, end, SPEND_TABLE), table, table))


def scratch_drop_sql(schemas):
    return " ".join('DROP SCHEMA IF EXISTS "%s" CASCADE;' % name for name in schemas if re.fullmatch(SCRATCH_PREFIX + r"\d+", name))


def psql_sql_positions(args):
    """Indexes in a psql argument list that hold SQL: the value of `-c` (or a cluster ending in c, `-Atc`), `--command X`, `--command=X`."""
    found = []
    for i, arg in enumerate(args):
        if arg in ("--command",) or (re.fullmatch(r"-[A-Za-z]*c", arg) and not arg.startswith("--")):
            if i + 1 < len(args):
                found.append(i + 1)
        elif arg.startswith("--command="):
            found.append(i)
    return found


def asof_psql_args(args, now, source=None):
    """A psql command line with every SQL argument made as-of `now` (reading `source`, `asof_sql`); the rest untouched."""
    out = list(args)
    for i in psql_sql_positions(args):
        if out[i].startswith("--command="):
            out[i] = "--command=" + asof_sql(out[i][len("--command="):], now, source)
        else:
            out[i] = asof_sql(out[i], now, source)
    return out


def psql_sql_texts(args):
    """The SQL arguments of a psql command line."""
    return [args[i][len("--command="):] if args[i].startswith("--command=") else args[i] for i in psql_sql_positions(args)]


# --------------------------------------------------------------------------------------------------------- snapshots as of
def parse_commit_log(text):
    """`git log --format=%x01%H %ct --name-only` -> [(epoch, hash, [paths])] oldest first. A commit with no path has an empty list."""
    commits = []
    for block in text.split("\x01"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        head = lines[0].split()
        if len(head) < 2:
            continue
        try:
            commits.append((float(head[1]), head[0], [line.strip() for line in lines[1:]]))
        except ValueError:
            continue
    commits.sort(key=lambda row: row[0])
    return commits


def commit_at(commits, when):
    """The newest commit at or before `when` (the snapshot in force at that instant), or None."""
    times = [row[0] for row in commits]
    i = bisect.bisect_right(times, float(when)) - 1
    return commits[i] if i >= 0 else None


def changed_between(commits, after, upto):
    """{path: hash of the last commit that touched it} over the commits with `after` < time <= `upto`."""
    out = {}
    for when, sha, paths in commits:
        if after < when <= upto:
            for path in paths:
                out[path] = sha
    return out


def needed_blobs(commits, start_names, first, after, upto, keep):
    """[(hash, path)] a run over (after, upto] reads from the snapshot repository: `start_names` at the commit `first`, and every path
    `keep(path)` accepts of every commit in the window. One read of each, for every tree of the run."""
    out = [(first, name) for name in start_names]
    for when, sha, paths in commits:
        if after < when <= upto:
            out += [(sha, path) for path in paths if keep(path)]
    return sorted(set(out))


def iter_cat_file(stream, specs):
    """(spec, bytes or None) for each of `specs`, read from the output of `git cat-file --batch` fed them one a line (None: the path did not
    exist at that commit). One at a time: a week of snapshots is not held in memory."""
    for spec in specs:
        header = stream.readline().decode("utf-8", "replace").rstrip("\n")
        if not header:
            raise RuntimeError("git cat-file ended before %s" % spec)
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            yield spec, None
            continue
        size = int(header.split()[2])
        body = stream.read(size)
        stream.read(1)                                                  # the newline after the content
        yield spec, body


_IMPORT = re.compile(r"^\s*(?:from\s+([A-Za-z_]\w*)[\w.]*\s+import\b|import\s+([A-Za-z_][\w, .]*))", re.M)


def local_imports(path, dirs):
    """The files of `dirs` that `path` imports, transitively (`import a, b`, `import a as b`, `from a import x`): what a script runs on."""
    seen, todo = set(), [path]
    while todo:
        current = todo.pop()
        try:
            with open(current, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        for found in _IMPORT.finditer(text):
            names = [found.group(1)] if found.group(1) else [part.split()[0].split(".")[0] for part in found.group(2).split(",") if part.strip()]
            for name in names:
                for folder in dirs:
                    candidate = os.path.join(folder, name + ".py")
                    if os.path.isfile(candidate) and candidate not in seen:
                        seen.add(candidate)
                        todo.append(candidate)
    return sorted(seen)


# ------------------------------------------------------------------------------------------------------------ heads of lanes
def lanes_of(cfg, chain_links):
    """The lanes of a config: model groups that are not a `-fbN` link and have a chain (`gateway_store.chain_links` says which)."""
    names = {str(row.get("model_name")) for row in (cfg or {}).get("model_list") or [] if isinstance(row, dict)}
    return sorted(name for name in names if not re.search(r"-fb\d+$", name) and chain_links(cfg, name))


def route_of(row):
    return str(((row or {}).get("litellm_params") or {}).get("model") or "")


def heads_of(cfg, lane_chain, chain_links):
    """{lane: route of the row that heads it} for a config; `lane_chain` and `chain_links` are the gateway store's own."""
    heads = {}
    for lane in lanes_of(cfg, chain_links):
        chain, _mirrors = lane_chain(cfg, lane)
        if chain:
            heads[lane] = route_of(chain[0])
    return heads


# ------------------------------------------------------------------------------------------------------------ the metrics
def timeline(samples):
    """{lane: [[t, head], ...]} from [(t, {lane: head})] in time order: the first sight of each lane and every later change."""
    out = {}
    for when, heads in samples:
        for lane, head in (heads or {}).items():
            if not head:
                continue
            row = out.setdefault(lane, [])
            if not row or row[-1][1] != head:
                row.append([float(when), head])
    return out


def intervals(transitions, end):
    """[(start, end, head)] from a lane's transitions; the last head runs to `end`."""
    out = []
    for i, (when, head) in enumerate(transitions):
        stop = transitions[i + 1][0] if i + 1 < len(transitions) else end
        out.append((when, max(stop, when), head))
    return out


def lane_changes(transitions, start, end):
    """Head changes, per UTC day, A->B->A returns, lives and the distinct heads of one lane over [start, end]."""
    heads = [head for _when, head in transitions]
    days = max((end - start) / DAY, 1e-9)
    per_day = {}
    for when, _head in transitions[1:]:
        per_day[utc_day(when)] = per_day.get(utc_day(when), 0) + 1
    spans = intervals(transitions, end)
    whole = [stop - begin for begin, stop, _h in spans[1:-1]]          # the first began before the window, the last has not ended
    changes = max(len(heads) - 1, 0)
    return {
        "changes": changes,
        "changes_per_day": round(changes / days, 2),
        "per_day": dict(sorted(per_day.items())),
        "aba": sum(1 for i in range(len(heads) - 2) if heads[i] == heads[i + 2] and heads[i] != heads[i + 1]),
        "heads": len(set(heads)),
        "life_median_h": round(statistics.median(whole) / 3600.0, 2) if whole else None,
        "life_mean_h": round(sum(whole) / len(whole) / 3600.0, 2) if whole else None,
        "short_lives": sum(1 for length in whole if length < SHORT_LIFE_SECONDS),
        "lives": len(whole),
        "time_share": _time_share(spans, end - start),
    }


def _time_share(spans, window):
    held = {}
    for begin, stop, head in spans:
        held[head] = held.get(head, 0.0) + (stop - begin)
    return {head: round(seconds / window, 3) for head, seconds in sorted(held.items(), key=lambda item: -item[1])[:6]} if window > 0 else {}


class HeadAt:
    """Who headed a lane at an instant: a step function over the lane's transitions."""

    def __init__(self, transitions):
        self.times = [row[0] for row in transitions]
        self.heads = [row[1] for row in transitions]

    def __call__(self, when):
        i = bisect.bisect_right(self.times, when) - 1
        return self.heads[i] if i >= 0 else None


TIMEOUT_CLASSES = ("Timeout", "APITimeoutError", "ReadTimeout", "TimeoutError")


def spend_metrics(lines, rows, start, end):
    """What the spend log says about the heads of `lines` ({lane: transitions}).

    `rows` is [[t, lane, model, status, seconds, links]] (a request that started at `t`, its lane without the `-fbN` suffix, the route
    that ended it, its status, its seconds, and the links that failed before it as [group, model, seconds, error]).

    Head share: of the lane's successful requests in the window, the share the route that headed the lane at that time ended. It is an
    AGREEMENT with what happened, not a prediction of what the head would have served: a head that was not the head then was
    reached as a fallback or by a room's pin, and a head that would have been the head would also have taken the calls its predecessor's
    failures sent down the chain. Failed-link hours: the seconds the failed links of a request cost where the failed link is the route
    that headed the request's lane at that time (a request that failed outright counts its own seconds on the route that failed it).
    """
    heads = {lane: HeadAt(rows_) for lane, rows_ in lines.items()}
    out = {lane: {"successes": 0, "head_successes": 0, "failed_head_s": 0.0, "failed_head_timeout_s": 0.0,
                  "failed_head_links": 0, "failed_all_s": 0.0, "failed_all_links": 0} for lane in lines}
    for when, lane, model, status, seconds, links in rows:
        if lane not in out or not (start <= when < end):
            continue
        head = heads[lane](when)
        row = out[lane]
        if status == "success":
            row["successes"] += 1
            row["head_successes"] += 1 if head is not None and model == head else 0
        else:
            links = list(links or []) + [[lane, model, seconds, "final"]]
        for link in links or []:
            try:
                group, route, took, error = str(link[0]), str(link[1]), float(link[2] or 0), str(link[3])
            except (IndexError, TypeError, ValueError):
                continue
            if base_lane(group) != lane and error != "final":
                continue
            row["failed_all_s"] += took
            row["failed_all_links"] += 1
            if head is not None and route == head:
                row["failed_head_s"] += took
                row["failed_head_links"] += 1
                if error in TIMEOUT_CLASSES:
                    row["failed_head_timeout_s"] += took
    result = {}
    for lane, row in out.items():
        result[lane] = {
            "head_share": round(row["head_successes"] / row["successes"], 3) if row["successes"] else None,
            "successes": row["successes"], "head_successes": row["head_successes"],
            "failed_head_hours": round(row["failed_head_s"] / 3600.0, 2),
            "failed_head_timeout_hours": round(row["failed_head_timeout_s"] / 3600.0, 2),
            "failed_head_links": row["failed_head_links"],
            "failed_all_hours": round(row["failed_all_s"] / 3600.0, 2),
        }
    return result


def base_lane(group):
    return re.sub(r"-fb\d+$", "", str(group or ""))


# ------------------------------------------------------------------------------------------------ head quality by exposure
# Failed-link hours are inherited: a replayed head earns them only where the real gateway sent calls to the same route, so a head the
# real one never used looks clean. Scored by exposure instead: every lane call of the window is charged what a call to the head the
# replay had at that instant cost in that hour - the route's failure share and failed seconds per attempt, from that lane's attempts on
# it when there are EVIDENCE_MIN_CALLS of them in the hour, else from every lane's attempts on it. A head with no attempt in the hour is
# unknown, never 0, and the unknown share of the calls is the confidence of the figure.
EVIDENCE_MIN_CALLS = 5


def route_hour_rates(rows):
    """({(lane, route, hour): [attempts, failures, failed seconds]}, {(route, hour): [...]}) over every attempt of `rows`: each failed
    link of a request and the request's own last route (failed or answered)."""
    per_lane, per_all = {}, {}
    for when, lane, model, status, seconds, links in rows:
        hour = int(float(when) // 3600)
        attempts = []
        for link in links or []:
            try:
                attempts.append((base_lane(link[0]), str(link[1]), float(link[2] or 0), False))
            except (IndexError, TypeError, ValueError):
                continue
        attempts.append((lane, str(model), float(seconds or 0), status == "success"))
        for alane, route, took, ok in attempts:
            for key, table in (((alane, route, hour), per_lane), ((route, hour), per_all)):
                row = table.setdefault(key, [0, 0, 0.0])
                row[0] += 1
                if not ok:
                    row[1] += 1
                    row[2] += max(took, 0.0)
    return per_lane, per_all


def exposure_metrics(lines, rows, start, end, rates=None):
    """{lane: exposure figures} of the heads of `lines` against every call of the lane in [start, end) (`rates`: `route_hour_rates`)."""
    per_lane, per_all = rates if rates is not None else route_hour_rates(rows)
    heads = {lane: HeadAt(rows_) for lane, rows_ in lines.items()}
    out = {lane: {"exp_calls": 0, "exp_known_calls": 0, "exp_lane_evidence": 0, "exp_failures": 0.0, "exp_failed_s": 0.0} for lane in lines}
    for when, lane, _model, _status, _seconds, _links in rows:
        if lane not in out or not (start <= when < end):
            continue
        row = out[lane]
        row["exp_calls"] += 1
        head = heads[lane](when)
        if head is None:
            continue
        hour = int(float(when) // 3600)
        evidence = per_lane.get((lane, head, hour))
        if evidence and evidence[0] >= EVIDENCE_MIN_CALLS:
            row["exp_lane_evidence"] += 1
        else:
            evidence = per_all.get((head, hour))
        if not evidence or not evidence[0]:
            continue
        row["exp_known_calls"] += 1
        row["exp_failures"] += evidence[1] / evidence[0]
        row["exp_failed_s"] += evidence[2] / evidence[0]
    return {lane: dict(row, **exposure_rates(row)) for lane, row in out.items()}


def exposure_rates(row):
    """The figures of summed exposure counts: failure rate and failed seconds per call over the known calls, failed hours, unknown share."""
    known, calls = row.get("exp_known_calls") or 0, row.get("exp_calls") or 0
    return {"exp_fail_rate": round(row["exp_failures"] / known, 4) if known else None,
            "exp_failed_s_per_call": round(row["exp_failed_s"] / known, 2) if known else None,
            "exp_failed_hours": round(row["exp_failed_s"] / 3600.0, 2),
            "exp_unknown_share": round(1 - known / calls, 3) if calls else None}


def lane_report(lines, rows, start, end):
    """The per-lane figures of one history of heads: changes, returns, life, share, failed-link hours, exposure, and the transitions."""
    spend = spend_metrics(lines, rows, start, end) if rows is not None else {}
    exposure = exposure_metrics(lines, rows, start, end) if rows is not None else {}
    lanes = {}
    for lane, transitions in sorted(lines.items()):
        row = lane_changes(transitions, start, end)
        row.update(spend.get(lane) or {})
        row.update(exposure.get(lane) or {})
        row["timeline"] = [[iso(when), head] for when, head in transitions]
        lanes[lane] = row
    return lanes


EXPOSURE_SUMS = ("exp_calls", "exp_known_calls", "exp_lane_evidence", "exp_failures", "exp_failed_s")


def totals(lanes):
    """The sums over lanes that make one run comparable with another (and with the review's 224 head changes in 7 days)."""
    out = {"changes": 0, "aba": 0, "failed_head_hours": 0.0, "failed_head_timeout_hours": 0.0, "failed_all_hours": 0.0,
           "successes": 0, "head_successes": 0, "short_lives": 0}
    for row in lanes.values():
        for key in out:
            out[key] += row.get(key) or 0
    for key in ("failed_head_hours", "failed_head_timeout_hours", "failed_all_hours"):
        out[key] = round(out[key], 2)
    out["head_share"] = round(out["head_successes"] / out["successes"], 3) if out["successes"] else None
    if any("exp_calls" in row for row in lanes.values()):
        sums = {key: sum(row.get(key) or 0 for row in lanes.values()) for key in EXPOSURE_SUMS}
        out.update(exposure_rates(sums))
        out["exp_calls"], out["exp_known_calls"] = sums["exp_calls"], sums["exp_known_calls"]
    return out


# ------------------------------------------------------------------------------------------------------------ the diff
DIFF_FIELDS = (("changes", "head changes"), ("changes_per_day", "changes/day"), ("aba", "A>B>A"), ("short_lives", "lives <90m"),
               ("life_median_h", "life med h"), ("head_share", "head share"), ("failed_head_hours", "failed-head h"),
               ("failed_head_timeout_hours", "of it timeouts h"), ("exp_fail_rate", "exposure fail rate"), ("exp_unknown_share", "unknown share"))
TOTAL_FIELDS = ("changes", "aba", "short_lives", "head_share", "failed_head_hours", "failed_head_timeout_hours", "failed_all_hours",
                "exp_fail_rate", "exp_failed_s_per_call", "exp_failed_hours", "exp_unknown_share")


def resolution(doc):
    """{total: |replay - real|} of one run: how far the replay of a tree is from what the gateway really did over the same window. For the
    installed tree it is the replay's own error, and a delta between two trees inside it says nothing."""
    mine, real = doc.get("totals") or {}, (doc.get("real") or {}).get("totals") or {}
    out = {}
    for key in TOTAL_FIELDS:
        try:
            out[key] = round(abs(mine[key] - real[key]), 4)
        except (KeyError, TypeError):
            out[key] = None
    return out


def diff_runs(a, b):
    """{lane: {field: [a, b, b - a]}} and the totals, for two result documents. A lane only one run has is listed with None for the other.
    `resolution` is |A - real| per total (A is the installed tree by convention); a total whose |B - A| is inside it is `unresolved`."""
    out = {"lanes": {}, "totals": {}}
    lanes = sorted(set((a.get("lanes") or {})) | set((b.get("lanes") or {})))
    for lane in lanes:
        left, right = (a.get("lanes") or {}).get(lane) or {}, (b.get("lanes") or {}).get(lane) or {}
        out["lanes"][lane] = {key: _delta(left.get(key), right.get(key)) for key, _label in DIFF_FIELDS}
    left, right = a.get("totals") or {}, b.get("totals") or {}
    out["totals"] = {key: _delta(left.get(key), right.get(key)) for key in TOTAL_FIELDS}
    out["resolution"] = resolution(a)
    out["unresolved"] = sorted(key for key, trio in out["totals"].items()
                               if trio[2] is not None and out["resolution"].get(key) is not None and abs(trio[2]) <= out["resolution"][key])
    out["observations"] = [{"what": label, "a": one, "b": two, "change": change} for label, one, two, change in diff_observations(a, b)]
    return out


def _delta(left, right):
    try:
        return [left, right, round(right - left, 3)]
    except TypeError:
        return [left, right, None]


def _cell(value, width=8):
    return str("-" if value is None else value).rjust(width)


def render_report(doc):
    """The text of one result document."""
    win = doc.get("window") or {}
    lines = ["model-plan-replay: %s  (%s)" % (doc.get("label") or doc.get("kind") or "run", doc.get("kind", "replay")),
             "window %s .. %s  (%s days)%s" % (win.get("since"), win.get("until"), win.get("days"),
                                                  ("  step %s min" % win.get("step_minutes")) if win.get("step_minutes") else ""), ""]
    lines.append(_table(doc.get("lanes") or {}, doc.get("totals") or {}))
    lines.append(render_observations(doc))
    for note in doc.get("notes") or []:
        lines.append("note: " + note)
    return "\n".join(lines)


def _table(lanes, tot):
    form = "%-14s %7s %6s %5s %6s %8s %6s %7s %9s %9s %8s %8s %7s"
    head = form % ("lane", "changes", "/day", "A>B>A", "heads", "life med", "<90m", "share", "fail-head", "of which", "exposure", "failed", "unknown")
    unit = form % ("", "", "", "", "", "hours", "", "", "hours", "timeouts h", "fail rate", "s/call", "share")
    rows = [head, unit]
    for lane, row in sorted(lanes.items()):
        rows.append(form % (
            lane[:14], row.get("changes"), row.get("changes_per_day"), row.get("aba"), row.get("heads"), _n(row.get("life_median_h")),
            row.get("short_lives"), _n(row.get("head_share")), _n(row.get("failed_head_hours")), _n(row.get("failed_head_timeout_hours")),
            _n(row.get("exp_fail_rate")), _n(row.get("exp_failed_s_per_call")), _n(row.get("exp_unknown_share"))))
    rows.append(form % (
        "TOTAL", tot.get("changes"), "", tot.get("aba"), "", "", tot.get("short_lives"), _n(tot.get("head_share")),
        _n(tot.get("failed_head_hours")), _n(tot.get("failed_head_timeout_hours")), _n(tot.get("exp_fail_rate")),
        _n(tot.get("exp_failed_s_per_call")), _n(tot.get("exp_unknown_share"))))
    return "\n".join(rows)


def _n(value):
    return "-" if value is None else str(value)


def render_diff(a, b, delta):
    lines = ["model-plan-replay diff: A = %s   B = %s" % (a.get("label") or "A", b.get("label") or "B"), ""]
    cols = [key for key, _label in DIFF_FIELDS]
    lines.append("%-14s " % "lane" + " ".join("%-26s" % label for _key, label in DIFF_FIELDS))
    for lane, row in sorted(delta["lanes"].items()):
        lines.append("%-14s " % lane[:14] + " ".join("%-26s" % _trio(row.get(key)) for key in cols))
    lines.append("")
    lines.append("TOTALS (A, B, B-A)   resolution |A - real| (a B-A inside it is unresolved):")
    for key, trio in delta["totals"].items():
        res = (delta.get("resolution") or {}).get(key)
        lines.append("  %-28s %-34s %s%s" % (key, _trio(trio), "" if res is None else "res %s" % res,
                                            "  unresolved" if key in (delta.get("unresolved") or []) else ""))
    observed = diff_observations(a, b)
    if observed:
        lines.append("")
        lines.append("WHAT THE REPLAYED CONFIGS SHOWED (A, B, B-A):")
        for label, one, two, change in observed:
            lines.append("  %-62s %s" % (label, _trio([one, two, change])))
    return "\n".join(lines)


def _trio(trio):
    if not trio:
        return "-"
    left, right, change = trio
    return "%s -> %s (%s%s)" % (_n(left), _n(right), "+" if isinstance(change, (int, float)) and change > 0 else "", _n(change))


# ------------------------------------------------------------------------------------------------------------- the guard
# A replay runs the planner's own code, which writes the live config, calls the proxy and notifies. It must do none of that, and
# "it was told to use a scratch directory" is not a guarantee: the guard is the guarantee. It is a Python audit hook, so it sees
# every open, rename, remove, subprocess and socket of the process whoever asks, and refuses what is outside the scratch
# directory. What it refuses is recorded: that list is also the list of inputs the replay could not reconstruct.
DENY_READ = ("/etc/litellm", "/usr/local/bin", "/usr/local/lib/free-llm", "/run/litellm", "/var/lib/free-llm", "/run/model-plan")
SAFE_PATHS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/urandom")
READ_ONLY_GIT = ("log", "show", "cat-file", "diff-tree", "rev-list", "rev-parse", "ls-tree", "ls-files", "diff")


def under(path, roots):
    path = os.path.abspath(os.fsdecode(path))
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


def write_allowed(path, roots):
    return os.fsdecode(path) in SAFE_PATHS or under(path, roots)


def read_denied(path, deny=DENY_READ, allow_exact=()):
    """True for a read of a live gateway file the replay must not use (the as-of copy in the scratch directory is what it reads)."""
    full = os.path.abspath(os.fsdecode(path))
    return full not in allow_exact and under(full, deny)


def subprocess_allowed(argv, allow_exe=(), allow_scripts=()):
    """A subprocess the replay may start: psql (the spend log, read-only, as-of), a read-only git, diff, the interpreter itself, and a script by path."""
    if not argv:
        return False
    argv = [os.fsdecode(part) for part in argv]
    name = os.path.basename(argv[0])
    if name in ("psql", "diff"):
        return True
    if name == "git":
        rest = [part for i, part in enumerate(argv[1:]) if not part.startswith("-") and (i == 0 or argv[i] != "-C")]
        return bool(rest) and rest[0] in READ_ONLY_GIT
    if argv[0] in allow_exe:
        return True
    return any(part in allow_scripts for part in argv[1:3])


_WRITE_EVENTS = {"os.rename": (0, 1), "os.remove": (0,), "os.rmdir": (0,), "os.mkdir": (0,), "os.chmod": (0,), "os.chown": (0,),
                 "os.truncate": (0,), "os.link": (0, 1), "os.symlink": (1,), "os.utime": (0,), "os.mkfifo": (0,),
                 "shutil.copyfile": (1,), "shutil.copymode": (1,), "shutil.copystat": (1,), "shutil.rmtree": (0,),
                 "shutil.move": (1,), "os.setxattr": (0,), "os.removexattr": (0,)}


def install_guard(write_roots, allow_exe=(), allow_scripts=(), allow_read=(), refused=None, deny_read=DENY_READ):
    """Refuse, for the rest of this process, every write outside `write_roots`, every read of a live gateway directory (but `allow_read`),
    every subprocess `subprocess_allowed` does not name, and every network connection. Returns the list refusals are appended to."""
    import os as _os
    refused = [] if refused is None else refused
    roots = [os.path.abspath(r) for r in write_roots]
    exact = {os.path.abspath(p) for p in allow_read}
    write_flags = _os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_TRUNC | _os.O_APPEND

    def refuse(kind, what):
        note = "%s %s" % (kind, what)
        if note not in refused:
            refused.append(note)
        raise PermissionError("model-plan-replay guard: %s refused" % note)

    def hook(event, args):
        try:
            if event == "open":
                path, mode, flags = args
                if isinstance(path, int) or path is None:
                    return
                writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & write_flags)
                if writes:
                    if not write_allowed(path, roots):
                        refuse("write", _os.fsdecode(path))
                elif read_denied(path, deny_read, exact):
                    refuse("read", _os.fsdecode(path))
            elif event in _WRITE_EVENTS:
                for i in _WRITE_EVENTS[event]:
                    if i < len(args) and isinstance(args[i], (str, bytes, os.PathLike)) and not write_allowed(args[i], roots):
                        refuse(event, _os.fsdecode(args[i]))
            elif event == "subprocess.Popen":
                _exe, argv = args[0], args[1]
                if not subprocess_allowed(argv, allow_exe, allow_scripts):
                    refuse("subprocess", " ".join(_os.fsdecode(part) for part in argv)[:100])
            elif event in ("os.system", "os.exec", "os.spawn", "os.fork"):
                if event != "os.fork":
                    refuse(event, str(args[0])[:100])
            elif event == "socket.connect":
                refuse("connect", str(args[1])[:60])
        except PermissionError:
            raise
        except Exception:                                               # noqa: BLE001 - a hook that cannot judge says nothing
            return

    sys.addaudithook(hook)
    return refused


# ------------------------------------------------------------------------------------------------------------- the clock
class Clock:
    """The replay's `now`: one mutable instant that `time.time`, `time.gmtime`, `datetime.now` and friends read, so the planner's own
    code (dwell, tenure, windows, day keys) sees the replayed instant. `set(epoch)` moves it."""

    def __init__(self, epoch):
        self.epoch = float(epoch)

    def set(self, epoch):
        self.epoch = float(epoch)

    def install(self):
        import time as _time
        clock, real = self, _time
        real_gmtime, real_localtime, real_strftime = _time.gmtime, _time.localtime, _time.strftime
        _time.time = lambda: clock.epoch
        _time.gmtime = lambda secs=None: real_gmtime(clock.epoch if secs is None else secs)
        _time.localtime = lambda secs=None: real_localtime(clock.epoch if secs is None else secs)
        _time.strftime = lambda fmt, tup=None: real_strftime(fmt, real_localtime(clock.epoch) if tup is None else tup)
        real_datetime = datetime.datetime
        real_date = datetime.date

        class FakeDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.fromtimestamp(clock.epoch, tz) if tz else real_datetime.fromtimestamp(clock.epoch)

            @classmethod
            def utcnow(cls):
                return real_datetime.fromtimestamp(clock.epoch, datetime.timezone.utc).replace(tzinfo=None)

            @classmethod
            def today(cls):
                return real_datetime.fromtimestamp(clock.epoch)

        class FakeDate(real_date):
            @classmethod
            def today(cls):
                return real_date.fromtimestamp(clock.epoch)

        datetime.datetime = FakeDateTime
        datetime.date = FakeDate
        return clock


# --------------------------------------------------------------------------------------------------------- fidelity
def agreement(replay_lines, real_lines, start, end, step_seconds):
    """{lane: share of the steps at which the replayed head is the head the gateway really had} and the mean over lanes.

    This is the replay's fidelity to history for a planner tree that IS the installed one: a replay that disagrees with the gateway's own
    heads half the time says more about its inputs than about the planner."""
    out, sums = {}, []
    for lane, transitions in replay_lines.items():
        real = HeadAt(real_lines.get(lane) or [])
        mine = HeadAt(transitions)
        steps = grid(start, end, step_seconds)
        known = [t for t in steps if real(t) is not None]
        if not known:
            continue
        share = sum(1 for t in known if mine(t) == real(t)) / len(known)
        out[lane] = round(share, 3)
        sums.append(share)
    return {"lanes": out, "mean": round(sum(sums) / len(sums), 3) if sums else None}


# ----------------------------------------------------------------------------------------- what the config shows besides its heads
_LETTERS, _PARTS = re.compile(r"[a-z]{4,}"), re.compile(r"[^a-z0-9]+")
TRICKLE_SECONDS = 300.0         # a held link is let through for one call per this many seconds (quota_gate.TRICKLE_SECONDS of a tree that holds)


def _repeats(org, name):
    """A directory that only repeats the family its name starts with (`acme/acme3-7b`): `identity.deployment_key`'s rule."""
    lead, words = _LETTERS.match(name), [word for word in _PARTS.split(org) if word]
    return bool(lead and words) and words[0].startswith(lead.group()) and len(words[0]) <= len(lead.group()) + 2 and all(len(w) <= 2 for w in words[1:])


def deployment_key(route):
    """The id one endpoint accepts for one deployment, from a route string: the SDK prefix off, lower-cased, a directory that only repeats the
    family off (`openai/Acme/Acme3-7B` and `openai/Acme3-7B` are one). The same rule `identity.deployment_key` applies, kept here so every tree is
    judged by one yardstick."""
    parts = str(route or "").lower().split("/")[1:] or [str(route or "").lower()]
    if len(parts) > 1 and _repeats(parts[-2], parts[-1]):
        del parts[-2]
    return "/".join(parts)


def observe_config(cfg, lane_chain, chain_links, marks):
    """What one config shows about the lanes' chains: `marks` is {(lane, route)} of the links marked failing.

    dups       {lane: [[routes of one deployment]]}  two rows of a chain that one endpoint and key answer as one (the same base, the same key
               variable, the same deployment id): a fallback that is no fallback
    nolive     [lane]                                 every row of the lane's chain is marked failing: no live link to hold the others out for
    effective  {lane: route}                          the first link not marked failing (the head when all are) - who answers first where the
               gateway holds a failing link at call time instead of the planner reordering the chain"""
    dups, nolive, effective = {}, [], {}
    for lane in lanes_of(cfg, chain_links):
        chain, _mirrors = lane_chain(cfg, lane)
        if not chain:
            continue
        routes = [route_of(row) for row in chain]
        seen = {}
        for row in chain:
            params = row.get("litellm_params") or {}
            seen.setdefault((str(params.get("api_base") or ""), str(params.get("api_key") or ""), deployment_key(route_of(row))), []).append(route_of(row))
        twice = [sorted(routes_) for routes_ in seen.values() if len(routes_) > 1]
        if twice:
            dups[lane] = twice
        held = {route for (where, route) in marks if where == lane}
        live = [route for route in routes if route not in held]
        if not live:
            nolive.append(lane)
        effective[lane] = live[0] if live else routes[0]
    return {"dups": dups, "nolive": nolive, "effective": effective, "marks": set(marks)}


class Observer:
    """Adds up, step by step, what `observe_config` saw: failing holds (a mark appearing is a hold starting), chains holding one deployment
    twice, lanes with no live link, and the effective head of each lane."""

    def __init__(self, step_seconds):
        self.step = float(step_seconds)
        self.previous, self.events, self.held = set(), {}, {}
        self.dup_steps, self.dup_examples, self.nolive_steps, self.effective = {}, {}, {}, []

    def add(self, when, obs):
        for mark in obs["marks"]:
            self.held[mark] = self.held.get(mark, 0) + 1
            if mark not in self.previous:
                self.events[mark] = self.events.get(mark, 0) + 1
        self.previous = set(obs["marks"])
        for lane, groups in obs["dups"].items():
            self.dup_steps[lane] = self.dup_steps.get(lane, 0) + 1
            self.dup_examples.setdefault(lane, groups[0])
        for lane in obs["nolive"]:
            self.nolive_steps[lane] = self.nolive_steps.get(lane, 0) + 1
        self.effective.append((when, obs["effective"]))

    def _hours(self, steps):
        return round(steps * self.step / 3600.0, 2)

    def report(self):
        by_lane = {}
        for (lane, _route), count in self.events.items():
            by_lane.setdefault(lane, {"events": 0, "hours": 0.0})["events"] += count
        for (lane, _route), steps in self.held.items():
            by_lane.setdefault(lane, {"events": 0, "hours": 0.0})["hours"] += self._hours(steps)
        held_seconds = sum(self.held.values()) * self.step
        routes = sorted(({"lane": lane, "route": route, "events": self.events.get((lane, route), 0), "hours": self._hours(steps)}
                         for (lane, route), steps in self.held.items()), key=lambda row: -row["hours"])[:8]
        return {
            "failing_holds": {"events": sum(self.events.values()), "hours": round(held_seconds / 3600.0, 2),
                              "trickle_probes": int(held_seconds // TRICKLE_SECONDS), "by_lane": {k: {"events": v["events"], "hours": round(v["hours"], 2)} for k, v in sorted(by_lane.items())},
                              "routes": routes},
            "duplicate_deployment_chains": {"lane_hours": round(sum(self._hours(n) for n in self.dup_steps.values()), 2),
                                            "lanes": {k: self._hours(v) for k, v in sorted(self.dup_steps.items())}, "examples": dict(sorted(self.dup_examples.items()))},
            "lanes_without_live_link": {"lane_hours": round(sum(self._hours(n) for n in self.nolive_steps.values()), 2),
                                        "lanes": {k: self._hours(v) for k, v in sorted(self.nolive_steps.items())}},
        }


OBSERVATION_FIELDS = (("failing_holds", "events", "failing holds started"), ("failing_holds", "hours", "failing-hold hours"),
                      ("failing_holds", "trickle_probes", "trickle probes (1 per 5 min per held link)"),
                      ("duplicate_deployment_chains", "lane_hours", "lane-hours with two routes of one deployment in a chain"),
                      ("lanes_without_live_link", "lane_hours", "lane-hours with no live link (every link marked failing)"))


def diff_observations(a, b):
    """[(label, A, B, B - A)] for what the two runs saw in their configs, and for their effective heads when both hold failing links at call time."""
    out = []
    left, right = a.get("observations") or {}, b.get("observations") or {}
    for section, key, label in OBSERVATION_FIELDS:
        one, two = (left.get(section) or {}).get(key), (right.get(section) or {}).get(key)
        out.append((label,) + tuple(_delta(one, two)))
    for key, label in (("changes", "effective-head changes"), ("aba", "effective-head A>B>A"), ("short_lives", "effective-head lives <90m"),
                       ("head_share", "effective-head share"), ("failed_head_hours", "failed-link hours on the effective head"),
                       ("exp_fail_rate", "effective-head exposure fail rate"), ("exp_failed_s_per_call", "effective-head exposure failed s/call"),
                       ("exp_unknown_share", "effective-head exposure unknown share")):
        one, two = ((a.get("effective_heads") or {}).get("totals") or {}).get(key), ((b.get("effective_heads") or {}).get("totals") or {}).get(key)
        if one is not None or two is not None:
            out.append((label,) + tuple(_delta(one, two)))
    return out


def render_observations(doc):
    obs = doc.get("observations")
    if not obs:
        return ""
    holds, dup, live = obs["failing_holds"], obs["duplicate_deployment_chains"], obs["lanes_without_live_link"]
    lines = ["", "what the replayed configs showed:",
             "  failing marks (a gateway that holds a failing link at call time holds one per mark): %s started, %s hours held, about %s trickle probes (1 per 5 min per link)"
             % (holds["events"], holds["hours"], holds["trickle_probes"])]
    for row in holds["routes"][:5]:
        lines.append("    %-14s %-48s %3s holds %6s h" % (row["lane"], row["route"][:48], row["events"], row["hours"]))
    lines.append("  chains holding two routes of one deployment: %s lane-hours %s" % (dup["lane_hours"], dup["lanes"] or ""))
    for lane, groups in list(dup["examples"].items())[:4]:
        lines.append("    %-14s %s" % (lane, groups))
    lines.append("  lanes with no live link (every link marked failing): %s lane-hours %s" % (live["lane_hours"], live["lanes"] or ""))
    eff = doc.get("effective_heads")
    if eff:
        lines += ["", "effective heads (the first link not held failing: who answers first where the gateway holds at call time):", _table(eff["lanes"], eff["totals"])]
    return "\n".join(lines)
