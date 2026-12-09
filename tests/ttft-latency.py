# -*- coding: utf-8 -*-
"""`model-reliability` records the time to the first token per route, beside the total seconds, from the spend log.

A time-box cuts a link only while it has produced nothing, so the share it cuts is the share of calls with no first token by the cut - not the share whose
TOTAL seconds were over it. Measured on one gateway over 4799 answers of one route: 13.6% took over 50 s in total, and 0.3% had no first token by then; the
slow tail was mid-stream (22 of 24 calls over 60 s had a normal first token and then ran under 15 tokens a second). Offline: `psql` is a stub that answers
each query with a canned result and keeps the SQL it was sent; the SQL itself is proved on a real log by the shadow run described in the change.

Claims:

  1. the latency query computes seconds to the first token as `completionStartTime - startTime` (the link's own start, `fl_link_start`, where chain_deadline
     stamped one; a call with no `completionStartTime` has its first token when it ends), over the same UTC window as every other query on `startTime`, and
     counts calls over each cut of the grid into `ttft_over`, beside `over`, from the same BOX_GRID
  2. the file the script writes keeps `ttft_over` and `ttft` of each deployment untouched beside `over`, and says what each is
  3. the first-token expression is the link expression's twin: the same naive-UTC epoch arithmetic, no `now()` without the zone, no bare `to_timestamp`
"""
import atexit
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SCRIPT = os.path.join(ROOT, "litellm", "model-reliability")
failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s  %s" % (claim, detail))


work = tempfile.mkdtemp(prefix="ttft-latency-")
atexit.register(shutil.rmtree, work, ignore_errors=True)
text = open(SCRIPT, encoding="utf-8").read()

# the script names /etc/litellm and /usr/local/lib/free-llm: a test's own copies stand in
text = text.replace('sys.path[:0] = ["/etc/litellm", "/usr/local/lib/free-llm"]',
                    "sys.path[:0] = [%s, %s]" % (json.dumps(os.path.join(ROOT, "litellm")), json.dumps(os.path.join(ROOT, "lib"))))
env_file = os.path.join(work, ".env")
open(env_file, "w", encoding="utf-8").write("DATABASE_URL=postgres://stub\n")
text = text.replace("/etc/litellm/.env", env_file)
script = os.path.join(work, "model-reliability")
open(script, "w", encoding="utf-8").write(text)

CANNED_LATENCY = {"window_days": 3, "deployments": {"nvidia_nim/x/step\t" + "https://integrate.api.nvidia.com/v1": {
    "n": 4799, "p50": 7.9, "p90": 66.8, "p95": 98.1, "over60": 537, "over": {"40": 700, "80": 300},
    "ttft": {"p50": 1.6, "p95": 27.0, "max": 49.8}, "ttft_over": {"40": 20, "80": 0},
    "short": {"n": 2406, "p95": 49.7}, "long": {"n": 2390, "p95": 114.0}, "cuts": {"45": 1}}}}
ROUTE, BASE = "nvidia_nim/x/step", "https://integrate.api.nvidia.com/v1"
NOW_US = 1789000000 * 10 ** 6
SPEND_ROWS = [[NOW_US, NOW_US + 2 * 10 ** 6, ROUTE, "dep-1", "code", BASE, "success", "", "nvidia_nim"] for _ in range(3)] + [
    [NOW_US, NOW_US + 10 ** 6, ROUTE, "dep-1", "code", BASE, "failure", "429", "nvidia_nim"],
    [NOW_US, NOW_US, "strong", "", "strong", "", "failure", "LaneHeldOut", ""]]
stub = os.path.join(work, "bin")
os.makedirs(stub)
sent = os.path.join(work, "sent.sql")
with open(os.path.join(stub, "psql"), "w", encoding="utf-8") as handle:
    handle.write("""#!/bin/bash
sql="${@: -1}"
printf '%%s\\n=====\\n' "$sql" >> %(sent)s
case "$sql" in
  *ttft_over*)  cat <<'JSON'
%(latency)s
JSON
  ;;
  *json_agg*)   echo '%(rows)s' ;;                                  # the spend window (`lib/spend_window`): columns start_us, end_us, model, model_id, model_group, api_base, status, error_class, provider
  *"json_build_object('in', pin"*) echo '{"code": {"in": 10, "out": 2}}' ;;
esac
""" % {"sent": sent, "latency": json.dumps(CANNED_LATENCY), "rows": json.dumps(SPEND_ROWS)})
os.chmod(os.path.join(stub, "psql"), os.stat(os.path.join(stub, "psql")).st_mode | stat.S_IXUSR)
reliability, tokens = os.path.join(work, "reliability.json"), os.path.join(work, "tokens.json")
environment = dict(os.environ, PATH=stub + os.pathsep + os.environ.get("PATH", ""), RELIABILITY_FILE=reliability, TOKENS_FILE=tokens,
                   FREE_LLM_LIB=os.path.join(ROOT, "lib"), BOX_GRID="40 80", LAT_DAYS="3", SPEND_WINDOW_ENV=env_file)
done = subprocess.run(["bash", script, "7"], env=environment, capture_output=True, text=True, timeout=120)
queries = open(sent, encoding="utf-8").read().split("\n=====\n")
latency_sql = next((q for q in queries if "ttft_over" in q), "")
check("the script runs against the stub and asks the latency query", done.returncode == 0 and latency_sql, (done.stdout + done.stderr)[-600:])

# ------------------------------------------------------------------------------------------------ 1. the query
print("1. the latency query")
check("seconds to the first token are `completionStartTime - startTime`",
      re.search(r'extract\(epoch from \(\\?"completionStartTime\\?"\s*-\s*\\?"startTime\\?"\)\)', latency_sql) is not None, latency_sql[:300])
check("... from the link's own start where one was stamped (`fl_link_start`), else the request's, and never more than the request's",
      "fl_link_start" in latency_sql.split("completionStartTime", 1)[1] and "least(" in latency_sql.split("completionStartTime", 1)[1])
check("... a call with no `completionStartTime` has its first token when it ends: the total seconds are the fallback",
      re.search(r'completionStartTime\\?"\s+is not null', latency_sql) is not None and "coalesce(case when" in latency_sql)
check("`ttft_over` counts the calls over each cut of the grid, the same grid as `over` (BOX_GRID=40 80)",
      "'40', count(*) filter (where tt > 40)" in latency_sql and "'80', count(*) filter (where tt > 80)" in latency_sql
      and "'40', count(*) filter (where d > 40)" in latency_sql and "'80', count(*) filter (where d > 80)" in latency_sql, latency_sql[-1200:])
check("`ttft` carries p50, p95 and the longest first token", all(word in latency_sql for word in ("'ttft', json_build_object('p50'", "'p95', round(percentile_cont(0.95) within group (order by tt)", "'max', round(max(tt)")))
check("the window is `startTime` against UTC now (the session's zone is local time), and no bare `now()` is compared with it",
      "(now() at time zone 'UTC') - interval '3 days'" in latency_sql and not re.search(r"startTime\\?\"\s*[<>]=?\s*now\(\)", latency_sql))
check("nothing compares `completionStartTime` with a zoned value: only differences of two naive UTC columns and an epoch against `fl_link_start`",
      not re.search(r"completionStartTime\\?\"\s*[<>]", latency_sql) and "to_timestamp" not in latency_sql)

# ------------------------------------------------------------------------------------------------ 2. the file
print("2. the file")
print((done.stdout + done.stderr)[-1200:]) if not os.path.exists(reliability) else None
data = json.load(open(reliability, encoding="utf-8"))
row = (data.get("_latency") or {}).get("deployments", {}).get("nim|x/step") or {}      # the query names route and address; the file keys the deployment (provider_map.store_key)
check("the latency row is filed under the deployment the address proves (`nim|x/step`), not the route string", set((data.get("_latency") or {}).get("deployments") or {}) == {"nim|x/step"}, (data.get("_latency") or {}).get("deployments"))
check("the file keeps `ttft_over` and `ttft` beside `over`, as the query gave them",
      row.get("ttft_over") == {"40": 20, "80": 0} and row.get("ttft") == {"p50": 1.6, "p95": 27.0, "max": 49.8} and row.get("over") == {"40": 700, "80": 300}, str(row))
check("the same read gives the providers their per-day buckets and the lane failures their own record, by error class",
      data.get("_daily", {}).get("providers", {}).get("nim", {}).get(next(iter(data.get("_daily", {}).get("providers", {}).get("nim", {"": 0})))) == [4, 3]
      and data.get("_lane_failures", {}).get("lanes") == {"strong": {"LaneHeldOut": 1}} and "?" not in data and "unknown" not in data, str(data.get("_lane_failures")))
check("... and says what each is", "ttft" in data["_latency"]["counts"] and "first token" in data["_latency"]["counts"] and "completionStartTime" in data["_latency"]["counts"],
      str(data["_latency"].get("counts")))

# ------------------------------------------------------------------------------------------------ 3. the twin
print("3. the first-token expression is the link expression's twin")
source = open(SCRIPT, encoding="utf-8").read()
link = re.search(r'^LINK_SEC="(.*)"$', source, re.M).group(1)
ttft = re.search(r'^TTFT_SEC="(.*)"$', source, re.M).group(1)
check("the two read `fl_link_start` with the same pattern and the same `greatest(0, epoch - start)` arithmetic",
      all(part in link and part in ttft for part in ("'^[0-9]+([.][0-9]+)?\\$'", "greatest(0, extract(epoch from \\\"", "::float8")), ttft[:200])
check("TTFT falls back to LINK_SEC for a call that was not streamed", ttft.rstrip(")").endswith("$LINK_SEC") or "$LINK_SEC)" in ttft)

if failed:
    print("\nttft-latency: %d claim(s) FAILED" % len(failed))
    sys.exit(1)
print("ttft-latency: ok")
