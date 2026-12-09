# -*- coding: utf-8 -*-
"""`lib/spend_window.py`, the one reader of the spend log, and the readers moved onto it. Plain assertions: `python3 tests/spend-window.py`;
on the gateway host (DATABASE_URL readable) `python3 tests/spend-window.py --live` also replays the moved readers' old statements on the
recorded log and compares their answers with the new ones.

  1. the read: one index range on "startTime" in start order, only the named columns, a key alias as a filter; the database read and the
     management route (`/spend/logs/v2`, paged) give the same rows for the same calls
  2. (the plan replay's narrow copy is made of the same definitions: tests/model-plan-replay.py)
  3. model-health counts from one read of the widest window what its eight statements counted, rule for rule: SQL's NULL logic, `->>` text
     of a JSON value, the gateway's own cuts, the held link, round half away from zero
  4. --live, on the gateway host: for several instants and every window, model-health's old statements (as-of the instant) and the new
     counting give the same groups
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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="spend-window-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
import spend_window as sw                                          # noqa: E402
import datetime                                                    # noqa: E402
import re                                                          # noqa: E402


class pr:                                                          # noqa: N801 - the few helpers of the plan replay this test needs, standing alone
    @staticmethod
    def parse_time(text):
        return datetime.datetime.fromisoformat(text).replace(tzinfo=datetime.timezone.utc).timestamp()

    @staticmethod
    def iso(epoch):
        return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def asof_sql(sql, now):
        """`sql` as the log stood at `now`: its clock is that instant, the log the rows that had ended (plan_replay.asof_sql's rule)."""
        stamp = sw.stamp(now)[:-3]
        text = re.sub(r"\(\s*now\(\)\s+at\s+time\s+zone\s+'UTC'\s*\)", "(TIMESTAMP '%s')" % stamp, sql, flags=re.I)
        cte = ('"LiteLLM_SpendLogs" AS NOT MATERIALIZED (SELECT * FROM "LiteLLM_SpendLogs" WHERE "startTime" <= TIMESTAMP \'%s\' '
               'AND "endTime" <= TIMESTAMP \'%s\')' % (stamp, stamp))
        return "WITH %s %s" % (cte, text)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


loader = importlib.machinery.SourceFileLoader("model_health_sw", os.path.join(ROOT, "litellm", "model-health"))
health = importlib.util.module_from_spec(importlib.util.spec_from_loader("model_health_sw", loader))
loader.exec_module(health)

T0 = pr.parse_time("2026-11-03T12:00")

# ------------------------------------------------------------------------------------------------------------------ 1. the read
print("1. one read: an index range, the named columns, in start order")
sql = sw.select_sql(["model", "status", "start_us"], T0 - 3600, T0, key_alias="room-o'1")
check("the window is a range on \"startTime\" (the index), to the microsecond, the end open",
      '"startTime" >= TIMESTAMP \'2026-11-03 11:00:00.000000\' AND "startTime" < TIMESTAMP \'2026-11-03 12:00:00.000000\'' in sql)
check("only the named columns, in start order, a key alias quoted as a value", "json_build_array(model, status, (extract(epoch from \"startTime\") * 1000000)::bigint)" in sql
      and 'ORDER BY "startTime", request_id' in sql and "metadata->>'user_api_key_alias' = 'room-o''1'" in sql and "messages" not in sql)
try:
    sw.select_sql(["messages"], T0)
    check("a column the module does not name is refused", False)
except ValueError:
    check("a column the module does not name is refused", True)
check("no reader of the log is handed the wide columns", not set(sw.NOT_COPIED) & set(sw.COLUMNS))

route_rows = [  # what /spend/logs/v2 answers: the wide row, its metadata a dict
    {"request_id": "b", "startTime": "2026-11-03T11:30:00.250000", "endTime": "2026-11-03T11:30:03.500000", "model": "p/a", "status": "success",
     "metadata": {"user_api_key_alias": "room-1", "spend_logs_metadata": {"room": "r"}, "error_information": None}},
    {"request_id": "a", "startTime": "2026-11-03T11:30:00.250000Z", "endTime": "2026-11-03T11:30:01.000000", "model": "p/b", "status": "failure",
     "metadata": {"user_api_key_alias": "room-1", "error_information": {"error_class": "Timeout"}}},
    {"request_id": "c", "startTime": "2026-11-03T10:59:59.999999", "model": "p/c", "status": "success", "metadata": {}},          # before the window
    {"request_id": "d", "startTime": "2026-11-03T11:10:00", "model": "p/d", "status": "success", "metadata": {"user_api_key_alias": "room-2"}},
]
asked = []


def call(query, timeout=60):
    asked.append(query)
    page = int(query.split("page=")[1].split("&")[0])
    return {"data": route_rows[:2] if page == 1 else route_rows[2:], "total_pages": 2}


got = sw.spend_window(["request_id", "model", "start_us", "end_us", "key_alias", "spend_logs_metadata", "error_information"], T0 - 3600, T0,
                      source="http", call=call)
check("the management route is paged to its last page, with the window's bounds", len(asked) == 2 and "page=2" in asked[1] and "start_date=2026-11-03%2011%3A00%3A00" in asked[0])
check("its rows come back in start order (ties by request id), outside the window dropped, mapped to the same columns",
      [r["request_id"] for r in got] == ["d", "a", "b"] and got[2]["end_us"] - got[2]["start_us"] == 3250000
      and got[2]["spend_logs_metadata"] == {"room": "r"} and got[1]["error_information"] == {"error_class": "Timeout"})
asked.clear()
got = sw.spend_window(["request_id"], T0 - 3600, T0, key_alias="room-1", source="http", call=call)
check("a key alias is asked of the route and held to", "key_alias=room-1" in asked[0] and [r["request_id"] for r in got] == ["a", "b"])
check("an instant of the route is read to the microsecond, with or without a zone", sw._stamp_us("2026-11-03T11:30:00.250000Z") == sw._stamp_us("2026-11-03 11:30:00.250000")
      == int(round((T0 - 1800 + 0.25) * 1e6)))

# ------------------------------------------------------------------------------------------------------ 3. model-health's counting
print("3. model-health: one read of the day, counted per window as its statements counted")
US = 1000000


def row(at, model="openai/acme-1", status="success", prompt=100, completion=50, seconds=2.0, alias="room-1", info=None, meta=None, group="code", base="https://x/v1"):
    start = int(round((T0 - at) * US))
    return {"start_us": start, "end_us": start + int(round(seconds * US)), "api_base": base, "custom_llm_provider": "openai", "model": model,
            "model_group": group, "status": status, "prompt_tokens": prompt, "completion_tokens": completion, "key_alias": alias,
            "error_information": info, "spend_logs_metadata": meta}


calls = [
    row(60), row(120, completion=51), row(180, completion=None),                                               # avg(50, 51) = 50.5 -> 51
    row(240, prompt=3000, completion=2), row(300, prompt=0, completion=0),                                      # tiny; nothing; min(nullif(prompt, 0))
    row(360, status="failure", completion=None, info={"error_class": "Timeout", "error_code": 408}),            # a code that is a JSON number
    row(420, status="failure", info={"error_class": "Timeout"}, meta={"rig_capped": "true"}),                   # the chain's own cap: not counted
    row(480, status="failure", info={"error_class": "Timeout"}, meta={"rig_box_cuts": [{"model": "openai/acme-1"}]}),   # cut at the box: not counted
    row(540, status="failure", info={"error_class": "BadRequestError", "error_message": "Request too LARGE for model"}),
    row(600, alias="litellm-internal-health-check"),                                                             # the proxy's own liveness: not counted
    row(660, completion=1, seconds=120.0, info={"error_class": "ClientDisconnected"}, meta={"rig_link_start": str(T0 - 660 + 30)}),   # held: 90 s of 120
    row(720, completion=1, seconds=120.0, info={"error_class": "ClientDisconnected"}, meta={"rig_link_start": str(T0 - 720 + 100)}),  # 20 s: not held
    row(780, meta={"rig_text_tool_call": "true"}),
    row(840, status=None, info={"error_class": "Timeout"}, meta={"rig_capped": "true"}),                       # NULL status: SQL drops it with the cut
    row(900, status=None, info={"error_class": "Timeout"}),                                                     # ...and keeps it without
    row(960, status="failure", info={"error_class": "Timeout"}, meta={"rig_failed_links": [
        {"model": "openai/acme-2", "group": "code-fb1", "api_base": "https://y/v1", "error": "Timeout", "code": "408"},
        {"model": "openai/acme-1", "group": "code", "error": "Timeout", "capped": "true"},                      # capped: not counted
        {"model": "openai/acme-3", "error": "RateLimitError", "code": 429}, "not an object"]}),
    row(7200),                                                                                                   # only in the 360-minute window and the day
]
reads = []


def read(columns, since):
    reads.append(since)
    return [dict(item) for item in calls if item["start_us"] >= int(round(since * US))]


health._CALLS.update(at=None, since=None, rows=None, error="")
by_window = {minutes: health.rows_from_log(minutes, now=T0, read=read) for minutes in (30, 120, 360, health.SLOW_HOURS * 60)}
check("one read for every window of a run, of the widest (the day)", len(reads) == 1 and reads[0] == T0 - health.SLOW_HOURS * 3600, str(reads))
rows30, error = by_window[30]
groups = {(r["model"], r["status"], r["class"], r["code"], r["size_fault"], r.get("stamped", False)): r for r in rows30}
ok = groups[("openai/acme-1", "success", "", "", False, False)]
check("successes: their count, the smallest non-zero prompt, round(avg(completion)) half away from zero over the rows that have one",
      ok["count"] == 6 and ok["min_prompt"] == 100 and ok["mean_completion"] == 31.0, str(ok))
check("... a short answer to a long question, every short answer, the tool call written as text", ok["tiny"] == 1 and ok["chat"] == 1 and ok["nothing"] == 2 and ok["texted"] == 1)
gone = groups[("openai/acme-1", "success", "ClientDisconnected", "", False, False)]
check("a client gone: its own link held one (90 s of 120), not the other (20 s)", gone["count"] == 2 and gone["nothing"] == 2 and gone["held"] == 1, str(gone))
check("a code that is a JSON number reads as its text", ("openai/acme-1", "failure", "Timeout", "408", False, False) in groups)
check("the gateway's own cuts (capped, cut at the box) are not the route's failures", groups[("openai/acme-1", "failure", "Timeout", "", False, False)]["count"] == 1
      if ("openai/acme-1", "failure", "Timeout", "", False, False) in groups else False, str(sorted(groups)))
check("a refusal of the request's size is its own group", groups[("openai/acme-1", "failure", "BadRequestError", "", True, False)]["count"] == 1)
check("a NULL status is dropped with a cut of the gateway's and kept without, as SQL's NOT (NULL AND ...) does",
      groups[("openai/acme-1", "", "Timeout", "", False, False)]["count"] == 1)
check("the proxy's liveness calls are no one's", sum(r["count"] for r in rows30 if not r.get("stamped")) == 12, str(sum(r["count"] for r in rows30 if not r.get("stamped"))))
check("a failed link stamped on a row is counted for its own route; a capped one and a non-object are not",
      groups.get(("openai/acme-2", "failure", "Timeout", "408", False, True), {}).get("count") == 1 and ("openai/acme-1", "failure", "Timeout", "", False, True) not in groups
      and groups.get(("openai/acme-3", "failure", "RateLimitError", "429", False, True), {}).get("count") == 1)
check("a wider window holds the older call", sum(r["count"] for r in by_window[360][0] if not r.get("stamped")) == 13)
health._CALLS.update(at=None, since=None, rows=None, error="")
rows_err, error = health.rows_from_log(30, now=T0, read=lambda c, s: (_ for _ in ()).throw(RuntimeError("psql failed (exit 2)")))
check("a log that cannot be read is said, not raised", rows_err == [] and "psql failed" in error)
health._CALLS.update(at=None, since=None, rows=None, error="")
health.rows_from_log(30, now=T0, read=read)
health.rows_from_log(30, now=T0 + 600, read=read)
check("another instant is read again (a replay moves the clock between runs)", len(reads) == 3)

# ------------------------------------------------------------------------------------------------------ 5. the narrow route
print("5. the narrow route: the gateway serves the module's own read, a host with no database reads through it")
served = []


def local_read(columns, since, until, alias):
    served.append((list(columns), since, until, alias))
    return [{"model": "p/a", "start_us": 5, "spend_logs_metadata": {"room": "r"}}, {"model": "p/b", "start_us": 6, "spend_logs_metadata": None}]


status, answer = sw.serve({"columns": ["model", "start_us", "spend_logs_metadata"], "since": T0 - 3600, "until": T0, "key_alias": "room-1"}, read=local_read)
check("a request of the module's own columns over a window is answered from this host's read, as compact rows",
      status == 200 and answer == {"ok": True, "columns": ["model", "start_us", "spend_logs_metadata"], "rows": [["p/a", 5, {"room": "r"}], ["p/b", 6, None]]}
      and served[-1] == (["model", "start_us", "spend_logs_metadata"], T0 - 3600, T0, "room-1"))
bad = [{"columns": ["messages"], "since": T0}, {"columns": [], "since": T0}, {"columns": ["model"]}, {"columns": ["model"], "since": "x"},
       {"columns": ["model"], "since": T0, "until": T0 - 1}, {"columns": ["model"], "since": T0 - 40 * 86400, "until": T0},
       {"columns": ["model"], "since": T0, "key_alias": 7}, "not a dict"]
check("a wide column, no columns, no or a bad window, a window over %d days, a bad alias, a body that is no object: 400, nothing read" % sw.ROUTE_MAX_DAYS,
      all(sw.serve(item, read=local_read)[0] == 400 for item in bad) and len(served) == 1)
check("a database that cannot be read is a 503 with no detail", sw.serve({"columns": ["model"], "since": T0 - 60, "until": T0},
                                                                         read=lambda *a: (_ for _ in ()).throw(RuntimeError("psql failed: host x")))
      == (503, {"ok": False, "error": "the spend log could not be read"}))
posted = []


def post(url, headers, body):
    posted.append((url, headers, json.loads(body.decode("utf-8"))))
    return sw.serve(json.loads(body.decode("utf-8")), read=local_read)


rows = sw.read_route(["model", "spend_logs_metadata"], T0 - 60, T0, "room-1", config=("http://gw.example:4010/spend-window", "t0ken"), post=post)
check("the reader posts the window with the route's token and gets the same rows as dicts",
      posted[-1][0] == "http://gw.example:4010/spend-window" and posted[-1][1]["X-Rig-Api-Token"] == "t0ken"
      and posted[-1][2] == {"columns": ["model", "spend_logs_metadata"], "since": T0 - 60, "until": T0, "key_alias": "room-1"}
      and rows == [{"model": "p/a", "spend_logs_metadata": {"room": "r"}}, {"model": "p/b", "spend_logs_metadata": None}])
check("the route's token is sent under X-Free-Llm-Api-Token and, as compat, under X-Rig-Api-Token", posted[-1][1]["X-Free-Llm-Api-Token"] == "t0ken"
      and posted[-1][1]["X-Rig-Api-Token"] == "t0ken")
os.environ["SPEND_WINDOW_TOKEN_HEADER"] = "X-Custom-Token"
try:
    sw.read_route(["model"], T0 - 60, T0, config=("http://gw.example", "t0ken"), post=post)
    custom = posted[-1][1]
finally:
    del os.environ["SPEND_WINDOW_TOKEN_HEADER"]
check("SPEND_WINDOW_TOKEN_HEADER names the header of the token, in place of the default", custom.get("X-Custom-Token") == "t0ken"
      and "X-Free-Llm-Api-Token" not in custom)
asked = []
check("the management route is read through the caller's own `call`, which the module does not look up when it is given",
      sw.read_http(["model"], T0 - 60, T0, call=lambda query, timeout=0: asked.append(query) or {"data": [], "total_pages": 1}) == [] and len(asked) == 1
      and asked[0].startswith("/spend/logs/v2?"))
try:
    sw.read_http(["model"], T0 - 60, T0)
    check("without a `call` and without a compat caller installed, the management route says what to pass", False)
except RuntimeError as error:
    check("without a `call` and without a compat caller installed, the management route says what to pass", "pass `call=`" in str(error), error)
try:
    sw.read_route(["model"], T0 - 60, T0, config=("http://gw.example", "t"), post=lambda u, h, b: (401, {"ok": False}))
    check("a refused route raises (the reader says the log could not be read)", False)
except RuntimeError:
    check("a refused route raises (the reader says the log could not be read)", True)
conf = tempfile.mkdtemp(prefix="spend-route-")
atexit.register(shutil.rmtree, conf, ignore_errors=True)
url_file, token_file = os.path.join(conf, "url"), os.path.join(conf, "token")
sw.ROUTE_URL_FILE, sw.ROUTE_TOKEN_FILE = url_file, token_file
saved_url = os.environ.pop("SPEND_WINDOW_URL", None)
check("no address or no token: no route", sw.route_config() is None)
with open(url_file, "w") as handle:
    handle.write("http://gw.example:4010/spend-window\n")
with open(token_file, "w") as handle:
    handle.write("t0ken\n")
os.chmod(token_file, 0o644)
check("a token another user can read is not used", sw.route_config() is None)
os.chmod(token_file, 0o600)
check("an address and a root-only token: the route", sw.route_config() == ("http://gw.example:4010/spend-window", "t0ken"))
saved_env = os.environ.pop("DATABASE_URL", None)
real_env, real_route, sw.ENV_FILE = sw.ENV_FILE, sw.read_route, os.path.join(conf, "no.env")
sw.read_route = lambda *a, **k: ["route"]
check("with no database here and a route configured, the route is read, not /spend/logs/v2", sw.spend_window(["model"], T0 - 60, T0) == ["route"])
sw.read_route, sw.ENV_FILE = real_route, real_env
for name, value in (("SPEND_WINDOW_URL", saved_url), ("DATABASE_URL", saved_env)):
    if value is not None:
        os.environ[name] = value

# ------------------------------------------------------------------------------------------------------ 4. live, on the gateway
OLD_ROWS_SQL = (   # model-health 048b20e `rows_from_log`: the reference
    "select coalesce(api_base,''), coalesce(custom_llm_provider,''), coalesce(model,''), coalesce(model_group,''), status, "
    "coalesce(metadata->'error_information'->>'error_class',''), coalesce(metadata->'error_information'->>'error_code',''), "
    "count(*), coalesce(min(nullif(prompt_tokens,0)),0), coalesce(round(avg(completion_tokens)), 0), "
    "count(*) filter (where completion_tokens <= 3 and prompt_tokens >= 2000), count(*) filter (where prompt_tokens >= 2000), "
    "(case when coalesce(metadata->'error_information'->>'error_message','') ~* '(too large|too long|reduce the length|maximum context|context length"
    "|tokens per request|max_tokens%s)' then 1 else 0 end), count(*) filter (where completion_tokens <= 3), "
    "count(*) filter (where completion_tokens <= 3 and %s), count(*) filter (where %s) from \"LiteLLM_SpendLogs\" "
    "where \"startTime\" >= (now() at time zone 'UTC') - interval '%d minutes' and coalesce(metadata->>'user_api_key_alias','') <> 'litellm-internal-health-check' "
    "and not (status <> 'success' and coalesce(metadata->'error_information'->>'error_class','') in (%s) and %s) group by 1, 2, 3, 4, 5, 6, 7, 13;")
OLD_LINKS_SQL = (  # model-health 048b20e `failed_links_from_log`
    "select coalesce(link->>'api_base',''), '', coalesce(link->>'model',''), coalesce(link->>'group',''), 'failure', coalesce(link->>'error',''), "
    "coalesce(link->>'code',''), count(*) from %s where \"startTime\" >= (now() at time zone 'UTC') - interval '%d minutes' "
    "and coalesce(metadata->>'user_api_key_alias','') <> 'litellm-internal-health-check' and not (coalesce(link->>'error','') in (%s) and %s) "
    "group by 1, 2, 3, 4, 5, 6, 7;")


def live():
    env = sw.database_env()
    if env is None:
        print("4. --live: no DATABASE_URL readable here: skipped")
        return
    print("4. --live: model-health's old statements and the new counting, as of recorded instants of the log")
    lp = health.latency_plan

    def psql(text):
        done = subprocess.run(["psql", "-X", "-At", "-c", text], capture_output=True, text=True, timeout=300, env=dict(os.environ, **env))
        if done.returncode:
            raise RuntimeError("psql failed (exit %d)" % done.returncode)
        return done.stdout

    latest = float(psql('select extract(epoch from max("startTime")) from "LiteLLM_SpendLogs"').strip())
    for back in (3600, 6 * 3600, 26 * 3600):
        at = int(latest - back)
        health._CALLS.update(at=None, since=None, rows=None, error="")

        def read(columns, since, _at=at):
            out = psql(pr.asof_sql(sw.select_sql(columns, since), _at))
            return [dict(zip(columns, values)) for values in json.loads(out.strip() or "[]")]

        for minutes in (30, 120, 360, health.SLOW_HOURS * 60):
            new, error = health.rows_from_log(minutes, now=at, read=read)
            old = []
            text = OLD_ROWS_SQL % (health.size_markers_sql(), lp.HELD_SQL, lp.TEXT_CALL_SQL, minutes, lp.TIMEOUT_CLASSES_SQL, lp.OWN_CUT_ROW_SQL)
            for line in psql(pr.asof_sql(text, at)).splitlines():
                p = line.split("|")
                old.append({"base": p[0], "provider": p[1], "model": p[2], "group": p[3], "status": p[4], "class": p[5], "code": p[6], "count": int(p[7]),
                            "min_prompt": int(p[8] or 0), "mean_completion": float(p[9] or 0), "tiny": int(p[10] or 0), "chat": int(p[11] or 0),
                            "size_fault": p[12].strip() in ("1", "t", "true"), "nothing": int(p[13] or 0), "held": int(p[14] or 0), "texted": int(p[15] or 0)})
            text = OLD_LINKS_SQL % (lp.FAILED_LINKS_FROM, minutes, lp.TIMEOUT_CLASSES_SQL, lp.OWN_CUT_LINK_SQL)
            for line in psql(pr.asof_sql(text, at)).splitlines():
                p = line.split("|")
                old.append({"base": p[0], "provider": p[1], "model": p[2], "group": p[3], "status": p[4], "class": p[5], "code": p[6], "count": int(p[7]),
                            "min_prompt": 0, "mean_completion": 0.0, "tiny": 0, "chat": 0, "size_fault": False, "nothing": 0, "held": 0, "stamped": True})
            key = lambda r: json.dumps(r, sort_keys=True)                     # noqa: E731
            same = sorted(map(key, old)) == sorted(map(key, new))
            check("as of %s, %4d minutes: %d groups, %d calls - the same" % (pr.iso(at), minutes, len(old), sum(r["count"] for r in old)), same and not error,
                  "" if same else "only old: %s | only new: %s" % (sorted(set(map(key, old)) - set(map(key, new)))[:2], sorted(set(map(key, new)) - set(map(key, old)))[:2]))


if "--live" in sys.argv:
    live()

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
