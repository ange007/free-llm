# -*- coding: utf-8 -*-
"""`latency_plan` reads its evidence from one `spend_window` read of the last day and counts it in Python, rule for rule as its three statements did.
Plain assertions: `python3 tests/latency-plan-window.py`; on the gateway host (DATABASE_URL readable) `--live` also replays the three old statements on the
recorded log, as of several instants, and compares the stats they gave with the new ones, and `--timing` measures the database's time for both.

  1. the counting: one hand-made log holds every rule (a link's own seconds, a short or text answer, a client that hung up and a link that held it, the
     gateway's own cuts, rows that name no route, the failed links stamped on a row, NULL status, the two windows) and the stats come out as listed
  2. the read: one call, the narrow columns of `LOG_COLUMNS`, from a day (or the policy's longer window) back; a log that cannot be read raises
  3. --live: for several instants, the old statements (as of the instant) and the new counting give the same stats, to the last float
  4. --timing: the database's time for the old statements and the new read
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="latency-plan-window-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
import latency_plan as lp                                          # noqa: E402
import spend_window as sw                                          # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


US = 1000000
NOW = 1_800_000_000.0


def call(age, model="p/a", model_id="id-a", group="strong-fb1", status="success", prompt=100, completion=50, seconds=10.0, info=None, meta=None):
    start = int(round((NOW - age) * US))
    return {"start_us": start, "end_us": start + int(round(seconds * US)), "model": model, "model_id": model_id, "model_group": group, "status": status,
            "prompt_tokens": prompt, "completion_tokens": completion, "error_information": info, "spend_logs_metadata": meta}


def same(a, b):
    return abs(a - b) < 1e-9


# ---------------------------------------------------------------------------------------------------------------------- 1. the counting
print("1. the counting: every rule of the three statements, over one hand-made log")
log = [
    call(60),                                                                                                           # an answer: its request's seconds
    call(120, seconds=20.0, meta={"fl_link_start": str(NOW - 120 + 5)}),                                             # the link's own seconds (15 of 20)
    call(180, prompt=3000, completion=2),                                                                               # a short answer to a long question: empty
    call(240, meta={"fl_text_tool_call": True}),                                                                       # a tool call written as text: empty
    call(300, model="p/whisper-1", prompt=3000, completion=1),                                                          # a model whose answers are not text: no empty answer
    call(360, seconds=120.0, completion=1, info={"error_class": "ClientDisconnected"}, meta={"fl_link_start": str(NOW - 360 + 30)}),   # its link held it (90 of 120)
    call(420, seconds=120.0, completion=1, info={"error_class": "ClientDisconnected"}, meta={"fl_link_start": str(NOW - 420 + 100)}),  # another held it: no sample
    call(480, status="failure", completion=0, seconds=60.0, info={"error_class": "Timeout"}),                           # a timeout
    call(540, status="failure", completion=0, info={"error_class": "Timeout"}, meta={"fl_capped": "true"}),            # the chain's own cap: not the deployment's
    call(600, status="failure", completion=0, info={"error_class": "Timeout"}, meta={"fl_box_cuts": [{"model": "p/a"}]}),   # cut at the box: not the deployment's
    call(630, status="failure", completion=0, info={"error_class": "Timeout"}, meta={"fl_box_cuts": [{"model": "p/other"}]}),   # another route's cut: the timeout is its own
    call(660, model="alias", model_id=""),                                                                              # an alias row: no route
    call(700, model_id=""),                                                                                             # no deployment named
    call(780, model="p/b", model_id="id-b", group="code", meta={"fl_failed_links": [
        {"model": "p/a", "group": "code-fb2", "error": "Timeout"}, {"model": "p/c", "error": "RateLimitError"},
        {"model": "p/d", "error": "Timeout", "capped": "true"}, {"model": "noslash", "error": "Timeout"}, "junk"]}),      # the links that failed before it
    call(840, status=None, completion=None, info={"error_class": "Timeout"}),                                           # a NULL status with a timeout class: counted
    call(900, status=None, completion=None, info={"error_class": "Timeout"}, meta={"fl_capped": "true"}),              # ...and not when the gateway capped it (NULL AND ... is no row)
    call(7200, seconds=30.0),                                                                                           # outside the failing mark's window, inside the day
    call(90000),                                                                                                        # outside both
]
recent, medians, by_lane = lp.stats_rows(log, NOW)
want = [("p/a", NOW - 60, 10.0, "strong", "ok"), ("p/a", NOW - 120, 15.0, "strong", "ok"), ("p/a", NOW - 180, None, "strong", "empty"),
        ("p/a", NOW - 240, None, "strong", "empty"), ("p/whisper-1", NOW - 300, 10.0, "strong", "ok"), ("p/a", NOW - 360, None, "strong", "timeout"),
        ("p/a", NOW - 480, None, "strong", "timeout"), ("p/a", NOW - 630, None, "strong", "timeout"), ("p/b", NOW - 780, 10.0, "code", "ok"),
        ("p/a", NOW - 780, None, "code", "timeout"), ("p/a", NOW - 840, None, "strong", "timeout")]
key = lambda entry: (entry[0], entry[1], str(entry[2]), entry[3], entry[4])                       # noqa: E731
check("the failing mark's rows: answers with the link's own seconds, an empty answer, a hung call, the timeouts that are the deployment's, the stamped failed links",
      sorted(map(key, recent)) == sorted(map(key, want)), "only got: %s | only wanted: %s" % (
          sorted(set(map(key, recent)) - set(map(key, want))), sorted(set(map(key, want)) - set(map(key, recent)))))
check("a call that ended long ago is no recent row but one of the day's answers",
      all(entry[1] > NOW - lp.QUIET - 60 for entry in recent) and medians["p/a"][0] == 3)
check("the medians are over the answers only (not an empty answer, a client gone, a failure, a row naming no route): 10, 15 and 30 s, p90 by interpolation",
      sorted(medians) == ["p/a", "p/b", "p/whisper-1"] and medians["p/a"][0] == 3 and same(medians["p/a"][1], 15.0) and same(medians["p/a"][2], 27.0), medians)
check("the per-lane p90s strip the link suffix (`strong-fb1` is `strong`) and need a lane", by_lane["p/a"].keys() == {"strong"} and by_lane["p/a"]["strong"][0] == 3
      and same(by_lane["p/a"]["strong"][1], 27.0) and by_lane["p/b"] == {"code": [1, 10.0]}, by_lane)
stats = lp.build_stats(recent, medians, by_lane)
check("the stats the adapt reads: the model's timeouts are the held call, the timeout, the other route's cut, the stamped link and the NULL-status one",
      sorted(stats["p/a"]["timeouts"]) == sorted([NOW - 360, NOW - 480, NOW - 630, NOW - 780, NOW - 840]), stats["p/a"]["timeouts"])
check("... the two empty answers are failures of the lane's mark and no timeouts",
      {NOW - 180, NOW - 240} <= set(stats["p/a"]["lanes"]["strong"]["fail"]) and not {NOW - 180, NOW - 240} & set(stats["p/a"]["timeouts"]))
old_log = [dict(row, spend_logs_metadata={"rig_" + key[3:]: value for key, value in row["spend_logs_metadata"].items()}) if row["spend_logs_metadata"] else row for row in log]
check("rows stored with the old `rig_` stamp names (up to 30 days old) are counted as the new ones, every rule of them",
      sum(1 for row in old_log if row["spend_logs_metadata"] and not any(key.startswith("fl_") for key in row["spend_logs_metadata"])) >= 8
      and lp.stats_rows(old_log, NOW) == (recent, medians, by_lane))
nulls = [call(10, seconds=0.0)]
nulls[0]["end_us"] = None
check("a call with no end is no sample of the day and no failure of the mark (SQL's NULL), and breaks nothing", lp.stats_rows(nulls, NOW)[0] == [["p/a", NOW - 10, None, "strong", "ok"]]
      and lp.stats_rows(nulls, NOW)[1] == {"p/a": [1, None, None]})
check("no calls: nothing", lp.stats_rows([], NOW) == ([], {}, {}))

# ---------------------------------------------------------------------------------------------------------------------- 2. the read
print("2. one read of the day's narrow columns")
asked = []


def read(columns, since):
    asked.append((tuple(columns), since))
    return log


got = lp.load_stats(now=NOW, read=read)
check("one read, the columns of LOG_COLUMNS, from a day and a minute back", asked == [(lp.LOG_COLUMNS, NOW - 86400 - 60)], asked)
counted_cuts = []
counted, counted_medians, counted_lanes = lp.stats_rows(log, NOW, 0, counted_cuts)
check("the stats are the counting's (its rows and the box's own cuts, which `stats_rows` keeps apart)", got == lp.build_stats(counted + counted_cuts, counted_medians, counted_lanes))
check("every column is one the spend reader names, and none is a wide one", all(name in sw.COLUMNS for name in lp.LOG_COLUMNS) and not set(sw.NOT_COPIED) & set(lp.LOG_COLUMNS))
asked.clear()
lp.load_stats(now=NOW, window=30 * 3600, read=read)
check("a policy's window longer than the day is read as far back", asked[0][1] == NOW - 30 * 3600 - 60, asked)
recent30 = lp.stats_rows(log, NOW, window=100)[0]
check("a window under the slow flag's own (QUIET) changes nothing", recent30 == recent)


def broken(columns, since):
    raise RuntimeError("psql failed (exit 2)")


try:
    lp.load_stats(now=NOW, read=broken)
    check("a log that cannot be read raises (the caller leaves the config as it was)", False)
except RuntimeError:
    check("a log that cannot be read raises (the caller leaves the config as it was)", True)

# ---------------------------------------------------------------------------------------------------------------------- the old statements
OLD_RECENT = """
select coalesce(json_agg(json_build_array(model, at, seconds, lane, kind)), '[]'::json) from (
  select model, extract(epoch from "startTime")::float8 at,
         case when status = 'success' and not <gone> and not <empty> then (<link>)::float8 end seconds,
         regexp_replace(coalesce(model_group, ''), '-fb[0-9]+$', '') lane,
         case when status = 'success' and <empty> then 'empty' when status = 'success' and not <gone> then 'ok' else 'timeout' end kind
  from "LiteLLM_SpendLogs"
  where "startTime" > (now() at time zone 'UTC') - interval '%(seconds)d seconds'
    and coalesce(model_id, '') <> '' and position('/' in model) > 0
    and ((status = 'success' and not (<gone> and not <held>))
         or (metadata->'error_information'->>'error_class' in (%(classes)s)
             and not <own_cut_row>))
  union all
  select link->>'model', extract(epoch from "startTime")::float8, null::float8,
         regexp_replace(coalesce(link->>'group', ''), '-fb[0-9]+$', ''), 'timeout'
  from <failed_links>
  where "startTime" > (now() at time zone 'UTC') - interval '%(seconds)d seconds'
    and link->>'error' in (%(classes)s) and not <own_cut_link> and position('/' in coalesce(link->>'model', '')) > 0
) t
"""
OLD_MEDIAN = """
select coalesce(json_object_agg(model, json_build_array(n, med, p90)), '{}'::json) from (
  select model, count(*) n,
         percentile_cont(0.5) within group (order by <link>) med,
         percentile_cont(0.9) within group (order by <link>) p90
  from "LiteLLM_SpendLogs"
  where "startTime" > (now() at time zone 'UTC') - interval '24 hours' and status = 'success' and not <gone> and not <empty>
    and coalesce(model_id, '') <> '' and position('/' in model) > 0
  group by 1) t
"""
OLD_LANE = """
select coalesce(json_object_agg(model, lanes), '{}'::json) from (
  select model, json_object_agg(lane, json_build_array(n, p90)) lanes from (
    select model, regexp_replace(model_group, '-fb[0-9]+$', '') lane, count(*) n,
           percentile_cont(0.9) within group (order by <link>) p90
    from "LiteLLM_SpendLogs"
    where "startTime" > (now() at time zone 'UTC') - interval '24 hours' and status = 'success' and not <gone> and not <empty>
      and coalesce(model_id, '') <> '' and position('/' in model) > 0 and coalesce(model_group, '') <> ''
    group by 1, 2) t
  group by 1) u
"""


def old_sql(text, window=0):
    """One of the old statements, its placeholders filled by the rule constants the counting mirrors."""
    text = text % {"seconds": int(max(lp.QUIET, window)) + 60, "classes": lp.TIMEOUT_CLASSES_SQL} if "%(" in text else text
    for name, value in (("<gone>", lp.GONE_EMPTY_SQL), ("<held>", lp.HELD_SQL), ("<empty>", lp.EMPTY_SQL), ("<failed_links>", lp.FAILED_LINKS_FROM),
                        ("<own_cut_row>", lp.OWN_CUT_ROW_SQL), ("<own_cut_link>", lp.OWN_CUT_LINK_SQL), ("<link>", lp.LINK_SECONDS)):
        text = text.replace(name, value)
    return text


def normal(stats):
    """The stats with their lists in one order, to compare them."""
    out = {}
    for model, row in stats.items():
        out[model] = dict(row, ok=sorted(row["ok"]), timeouts=sorted(row["timeouts"]),
                          lanes={lane: dict(info, **{name: sorted(info[name]) for name in ("ok", "fail", "timeouts") if name in info})
                                 for lane, info in (row.get("lanes") or {}).items()})
    return json.dumps(out, sort_keys=True)


# ---------------------------------------------------------------------------------------------------------------------- 3. live, 4. timing
def psql(env, text):
    done = subprocess.run(["psql", "-X", "-At", "-c", text], capture_output=True, text=True, timeout=300, env=dict(os.environ, **env))
    if done.returncode:
        raise RuntimeError("psql failed (exit %d)" % done.returncode)
    return done.stdout


def live():
    env = sw.database_env()
    if env is None:
        print("3. --live: no DATABASE_URL readable here: skipped")
        return
    import plan_replay as pr                                      # noqa: PLC0415
    print("3. --live: the old statements (as of the instant) and the new counting, as of recorded instants of the log")
    latest = float(psql(env, 'select extract(epoch from max("startTime")) from "LiteLLM_SpendLogs"').strip())
    for back, window in ((600, 0), (3600, 0), (6 * 3600, 10 * 3600), (26 * 3600, 0), (50 * 3600, 0)):
        at = int(latest - back)
        recent_old = json.loads(psql(env, pr.asof_sql(old_sql(OLD_RECENT, window), at)).strip() or "null")
        old = lp.build_stats(recent_old, json.loads(psql(env, pr.asof_sql(old_sql(OLD_MEDIAN), at)).strip()),
                             json.loads(psql(env, pr.asof_sql(old_sql(OLD_LANE), at)).strip()))
        new = lp.load_stats(now=at, window=window, read=lambda columns, since, _at=at: [
            dict(zip(columns, values)) for values in json.loads(psql(env, pr.asof_sql(sw.select_sql(columns, since), _at)).strip() or "[]")])
        calls = sum(len(row["ok"]) + len(row["timeouts"]) for row in old.values())
        check("as of %s, window %2d h: %3d deployments, %4d samples - the same stats" % (pr.iso(at), max(window, 0) // 3600, len(old), calls),
              normal(old) == normal(new), "" if normal(old) == normal(new) else "differs")


def timing():
    env = sw.database_env()
    if env is None:
        print("4. --timing: no DATABASE_URL readable here: skipped")
        return
    print("4. --timing: the database's own time, EXPLAIN ANALYZE of each statement, and the wall time of the whole read")
    window = 4 * 3600
    old = [("recent", old_sql(OLD_RECENT, window)), ("median", old_sql(OLD_MEDIAN)), ("lane", old_sql(OLD_LANE))]
    since = time.time() - max(lp.DAY, lp.QUIET, window) - 60
    new = [("window", sw.select_sql(lp.LOG_COLUMNS, since))]

    def explain(sql):
        text = psql(env, "explain (analyze, summary on) " + sql)
        done = [line for line in text.splitlines() if "Execution Time" in line]
        return float(done[0].split(":")[1].split("ms")[0]) if done else None, ("Seq Scan" in text), ("Index" in text or "Bitmap" in text)

    for label, group in (("old", old), ("new", new)):
        total = 0.0
        for name, sql in group:
            ms, seq, index = explain(sql)
            total += ms or 0.0
            print("    %s %-6s %9.1f ms  %s" % (label, name, ms or -1, "sequential scan" if seq else "index range" if index else "?"))
        print("    %s total  %9.1f ms in the database" % (label, total))
    for label, run in (("old", lambda: [psql(env, sql) for _name, sql in old]),
                       ("new", lambda: lp.load_stats(now=time.time(), window=window, read=lambda columns, since: [
                           dict(zip(columns, values)) for values in json.loads(psql(env, sw.select_sql(columns, since)).strip() or "[]")]))):
        walls = []
        for _ in range(3):
            began = time.perf_counter()
            run()
            walls.append(time.perf_counter() - began)
        print("    %s wall time of the whole read (psql start, transfer, the counting): %s s" % (label, ", ".join("%.2f" % w for w in walls)))


if "--live" in sys.argv:
    live()
if "--timing" in sys.argv:
    timing()

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
