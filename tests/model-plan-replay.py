# -*- coding: utf-8 -*-
"""`model-plan-replay`: the step grid, the as-of rewrite of a spend-log query, the snapshot lookup, the head metrics, the diff of two runs and
the guard that keeps a replay read-only - none of it touching /etc/litellm, a database or a gateway. Plain assertions:
`python3 tests/model-plan-replay.py`.

A change to the planner used to be judged live, over days. The replay steps a planner tree through a past window and counts what the review
counted by hand (224 head changes in 7 days, 23 A->B->A on a lane, a head that lives 3 hours). What it must get right, and what this holds:

  1. the grid and the times (`grid`, `parse_time`)
  2. `asof_sql`: `now()` is the replayed instant; the log table is a CTE of the rows that had ended by then, for a plain statement, one that
     already has a WITH, one that starts with a comment; a query that reads the clock another way is refused, not silently run live
  3. `asof_psql_args` finds the SQL of `-c`, `-Atc` and `--command=`; `su postgres -c "psql ..."` (how the gateway's readers reach the log) is
     read as the same statement
  4. the snapshot lookup: the newest commit at or before an instant, the files touched between two instants
  5. heads of a config (`heads_of`) and the metrics of a head history: changes, per day, A->B->A returns, life, flaps under 90 minutes
  6. head share and failed-link hours of the replayed heads against spend rows, and the diff of two results
  7. the guard: a write outside the scratch directory, a read of a live gateway directory, an unlisted subprocess and a connection are refused
     and listed; the clock moves `time.time` and `datetime.now`
  9. one input pass for every tree: the as-of CTE reads the run's narrow copy of the log, the copy holds every column and metadata key the
     readers read (grepped from their SQL), a dead run's schema and scratch are found by pid, the snapshot files are read once (one
     `git cat-file --batch`), trees whose generators are the same code share one making of the stores, no result cache
 10. head quality by exposure: each lane call charged its head's per-(route, hour) failure rate, unknown never 0, and the resolution
"""
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
import plan_replay as pr                                           # noqa: E402
import gateway_store                                               # noqa: E402

TOOL = os.path.join(HERE, "..", "litellm", "model-plan-replay")
failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_tool():
    loader = importlib.machinery.SourceFileLoader("model_plan_replay_tool", TOOL)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


# ------------------------------------------------------------------------------------------------------------- 1. the grid
print("1. the grid")
T0 = pr.parse_time("2026-11-03T12:00")
check("the grid starts at the start, steps by the step and stops below the end",
      pr.grid(T0, T0 + 900, 300) == [T0, T0 + 300, T0 + 600])
check("a window of a week at 5 minutes is 2016 steps", len(pr.grid(T0, T0 + 7 * 86400, 300)) == 2016)
check("times read as UTC with or without a zone mark, and a bare number is an epoch",
      pr.parse_time("2026-11-03 12:00:00") == T0 == pr.parse_time("2026-11-03T12:00:00Z") == pr.parse_time(str(T0)))
check("iso is the inverse", pr.iso(T0) == "2026-11-03T12:00:00Z")

# --------------------------------------------------------------------------------------------------------------- 2. as-of SQL
print("2. the spend log as of an instant")
sql = """select count(*) from "LiteLLM_SpendLogs" where "startTime" > (now() at time zone 'UTC') - interval '30 minutes'"""
out = pr.asof_sql(sql, T0)
check("`now() at time zone 'UTC'` is the replayed instant", "now()" not in out and "TIMESTAMP '2026-11-03 12:00:00.000')" in out)
check("the table is a CTE of the rows that had ended by then, named as the table, not materialised, so the index is still used",
      out.startswith('WITH "LiteLLM_SpendLogs" AS NOT MATERIALIZED (SELECT * FROM "LiteLLM_SpendLogs" WHERE "startTime" <= TIMESTAMP')
      and '"endTime" <= TIMESTAMP' in out)
check("a bare now() becomes a timestamp with zone", "TIMESTAMPTZ '2026-11-03 12:00:00.000+00'" in pr.asof_sql("select now()", T0))
with_sql = 'WITH b AS (select 1 from "LiteLLM_SpendLogs" where "startTime" > now()) select * from b'
out = pr.asof_sql(with_sql, T0)
check("a statement with its own WITH gets the CTE first, joined by a comma", out.startswith('WITH "LiteLLM_SpendLogs" AS NOT MATERIALIZED (') and "), b AS (" in out)
out = pr.asof_sql("-- per-lane\n" + sql, T0)
check("a leading comment stays where it was", out.startswith("-- per-lane\nWITH "))
check("a statement that does not read the log is only given the clock", "WITH" not in pr.asof_sql("select now()", T0))
for clock in ("select current_date", "select clock_timestamp()", "select current_timestamp"):
    try:
        pr.asof_sql(clock, T0)
        check("a query reading the clock by another name is refused: %s" % clock, False)
    except ValueError:
        check("a query reading the clock by another name is refused: %s" % clock, True)

# --------------------------------------------------------------------------------------------------------------- 3. psql args
print("3. psql arguments")
args = ["-X", "-At", "-c", sql]
check("-c: the SQL is rewritten, the rest is not", pr.asof_psql_args(args, T0)[:3] == ["-X", "-At", "-c"] and pr.asof_psql_args(args, T0)[3] == pr.asof_sql(sql, T0))
check("-Atc and a connection string before it", pr.asof_psql_args(["postgresql://u@h/d", "-Atc", sql], T0)[2] == pr.asof_sql(sql, T0))
check("--command=SQL", pr.asof_psql_args(["--command=" + sql], T0)[0] == "--command=" + pr.asof_sql(sql, T0))
check("an argument that only ends in c is no SQL (-d litellm stays)", pr.asof_psql_args(["-d", "litellm", "-P", "pager=off"], T0) == ["-d", "litellm", "-P", "pager=off"])
tool = load_tool()
words = tool.su_psql_words(["su", "postgres", "-c", "psql -d litellm -P pager=off -A -F'|' -t -c \"select \\\"startTime\\\" from \\\"LiteLLM_SpendLogs\\\"\""])
check("`su postgres -c psql ...` is read as its psql words, the quoted statement whole",
      words is not None and words[0] == "psql" and words[-1] == 'select "startTime" from "LiteLLM_SpendLogs"', repr(words))
check("`su - postgres` and a leading PGOPTIONS= assignment too",
      tool.su_psql_words(["su", "-", "postgres", "-c", "PGOPTIONS='-c default_transaction_read_only=on' psql -d x -t -c \"select 1\""]) is not None)
check("another command under su is not psql", tool.su_psql_words(["su", "postgres", "-c", "pg_dump litellm"]) is None)
check("`-d NAME` is dropped: the replay's own database names it", tool.without_database(["-d", "litellm", "-t", "-c", "x"]) == ["-t", "-c", "x"])

# --------------------------------------------------------------------------------------------------------------- 4. snapshots
print("4. the snapshots")
log = "\x01aaa 100\nconfig.yaml\nprobe.json\n\x01bbb 200\nproviders.yaml\n\x01ccc 300\nconfig.yaml\n"
commits = pr.parse_commit_log(log)
check("the log reads as (time, hash, files) oldest first", [c[1] for c in commits] == ["aaa", "bbb", "ccc"] and commits[0][2] == ["config.yaml", "probe.json"])
check("the snapshot in force is the newest at or before the instant", pr.commit_at(commits, 250)[1] == "bbb" and pr.commit_at(commits, 300)[1] == "ccc")
check("before the first there is none", pr.commit_at(commits, 50) is None)
check("what changed between two instants names the last commit that touched each file",
      pr.changed_between(commits, 100, 300) == {"providers.yaml": "bbb", "config.yaml": "ccc"})
check("what is staged: the gateway's own stores, not the config, the generated ones or a backup",
      tool.stagable("probe.json") and tool.stagable("providers.yaml") and not tool.stagable("config.yaml") and not tool.stagable("health.json")
      and not tool.stagable("providers.yaml.bak-x") and not tool.stagable("plan-membership.json") and not tool.stagable("sub/x.json"))

# ---------------------------------------------------------------------------------------------------------------- 5. heads
print("5. heads and their history")


def row(lane, route, weight=1):
    return {"model_name": lane, "litellm_params": {"model": route, "weight": weight}}


cfg = {"model_list": [row("plan", "p/a", 20), row("plan", "p/b", 1), row("plan-fb1", "p/b"), row("plan-fb2", "p/c"), row("solo", "p/z", 20)],
       "router_settings": {"fallbacks": [{"plan": ["plan-fb1", "plan-fb2"]}]}}
check("a lane is a group with a chain; its head is the heaviest row of the group",
      pr.heads_of(cfg, gateway_store.lane_chain, gateway_store.chain_links) == {"plan": "p/a"})
cfg2 = copy.deepcopy(cfg)
cfg2["model_list"][1]["litellm_params"]["weight"] = 30
check("the head follows the weight", pr.heads_of(cfg2, gateway_store.lane_chain, gateway_store.chain_links) == {"plan": "p/b"})

H = 3600.0
samples = [(T0, {"plan": "A"}), (T0 + 1 * H, {"plan": "B"}), (T0 + 1 * H + 600, {"plan": "B"}), (T0 + 2 * H, {"plan": "A"}),
           (T0 + 2 * H + 30 * 60, {"plan": "C"}), (T0 + 5 * H, {"plan": "C"})]
lines = pr.timeline(samples)
check("the timeline keeps the first sight and every change", lines["plan"] == [[T0, "A"], [T0 + H, "B"], [T0 + 2 * H, "A"], [T0 + 2.5 * H, "C"]])
stats = pr.lane_changes(lines["plan"], T0, T0 + 6 * H)
check("3 changes in a quarter of a day is 12 a day", stats["changes"] == 3 and stats["changes_per_day"] == 12.0)
check("A -> B -> A is one return", stats["aba"] == 1)
check("lives are the heads that began and ended inside the window: B 1 h, A 30 min; both are flaps under 90 minutes", stats["lives"] == 2 and stats["short_lives"] == 2 and stats["life_median_h"] == 0.75)
check("heads counted once each", stats["heads"] == 3)
check("the per-day count puts each change on its UTC day", stats["per_day"] == {"2026-11-03": 3})
check("the time share of the head that held longest", stats["time_share"]["C"] == round(3.5 / 6, 3))
check("a lane that never changed has no change and no life", pr.lane_changes([[T0, "A"]], T0, T0 + H)["changes"] == 0 and pr.lane_changes([[T0, "A"]], T0, T0 + H)["life_median_h"] is None)

# ------------------------------------------------------------------------------------------------------- 6. spend and the diff
print("6. head share, failed links, the diff")
rows = [  # [t, lane, model, status, seconds, links]
    [T0 + 60, "plan", "A", "success", 3.0, []],
    [T0 + 120, "plan", "B", "success", 3.0, [["plan", "A", 120.0, "Timeout"]]],          # A failed first (while A headed), B answered
    [T0 + H + 60, "plan", "B", "success", 3.0, []],
    [T0 + H + 120, "plan", "A", "success", 3.0, [["plan-fb1", "B", 10.0, "Timeout"]]],      # B failed first while it headed; A answered as a fallback
    [T0 + H + 180, "plan", "A", "failure", 60.0, []],                                      # failed outright on A, while B headed
    [T0 + 7 * H, "plan", "A", "success", 3.0, []],                                         # outside the window
]
short = pr.timeline([(T0, {"plan": "A"}), (T0 + H, {"plan": "B"})])
got = pr.spend_metrics(short, rows, T0, T0 + 2 * H)["plan"]
check("head share: the successes the head of the moment ended (A at 60 s, B at H+60) of the 4 in the window", got["successes"] == 4 and got["head_successes"] == 2 and got["head_share"] == 0.5)
check("failed-link hours: A's 120 s timeout while A headed, B's 10 s while B headed", got["failed_head_links"] == 2 and got["failed_head_hours"] == round(130 / 3600.0, 2))
check("... of which timeouts", got["failed_head_timeout_hours"] == round(130 / 3600.0, 2))
check("a request that failed outright counts its seconds on the route that failed it only when that route headed",
      got["failed_all_hours"] == round((120 + 10 + 60) / 3600.0, 2))
report = pr.lane_report(short, rows, T0, T0 + 2 * H)
check("the lane report carries the changes, the share and the timeline", report["plan"]["changes"] == 1 and report["plan"]["head_share"] == 0.5 and len(report["plan"]["timeline"]) == 2)
a = {"label": "A", "lanes": {"plan": {"changes": 10, "aba": 4, "head_share": 0.5, "failed_head_hours": 2.0}}, "totals": {"changes": 10, "aba": 4}}
b = {"label": "B", "lanes": {"plan": {"changes": 4, "aba": 1, "head_share": 0.7, "failed_head_hours": 1.0}, "new": {"changes": 1}}, "totals": {"changes": 5, "aba": 1}}
diff = pr.diff_runs(a, b)
check("the diff gives A, B and B - A per field", diff["lanes"]["plan"]["changes"] == [10, 4, -6] and diff["lanes"]["plan"]["head_share"] == [0.5, 0.7, 0.2])
check("a lane only B has is listed, its A side empty", diff["lanes"]["new"]["changes"] == [None, 1, None])
check("the totals are diffed too", diff["totals"]["aba"] == [4, 1, -3])
check("the text of a diff names both runs and the lane", "A = A" in pr.render_diff(a, b, diff) and "plan" in pr.render_diff(a, b, diff))
check("a window's real heads against a replay: agreement is the share of steps at which they are the same",
      pr.agreement({"plan": [[T0, "A"], [T0 + H, "B"]]}, {"plan": [[T0, "A"], [T0 + 1.5 * H, "B"]]}, T0, T0 + 2 * H, 300)["lanes"]["plan"] == 0.75)

# ------------------------------------------------------------------------------------------------- 8. what a config shows besides its heads
print("8. holds, duplicate deployments, lanes with no live link")
check("one endpoint's two spellings of a model are one deployment key (a directory that only repeats the family goes)",
      pr.deployment_key("openai/Acme/Acme3-7B") == pr.deployment_key("openai/Acme3-7B") == "acme3-7b")
check("another owner's directory is another deployment", pr.deployment_key("openai/acme-labs/acme3") != pr.deployment_key("openai/acme3"))


def deployed(lane, route, base="https://one.example/v1", key="os.environ/K", weight=1):
    return {"model_name": lane, "litellm_params": {"model": route, "api_base": base, "api_key": key, "weight": weight}}


chain_cfg = {"model_list": [deployed("code", "openai/Acme3-7B", weight=20), deployed("code", "openai/Acme3-7B", weight=1),
                            deployed("code-fb1", "openai/Acme/Acme3-7B"), deployed("code-fb2", "p/other", base="", key="os.environ/O"),
                            deployed("plan", "p/a", weight=20), deployed("plan", "p/a", weight=1), deployed("plan-fb1", "p/b", base="", key="os.environ/O")],
             "router_settings": {"fallbacks": [{"code": ["code-fb1", "code-fb2"]}, {"plan": ["plan-fb1"]}]}}
seen = pr.observe_config(chain_cfg, gateway_store.lane_chain, gateway_store.chain_links, {("code", "openai/Acme3-7B")})
check("two rows of one endpoint, key and deployment in a chain are reported, spelled either way", seen["dups"]["code"] == [["openai/Acme/Acme3-7B", "openai/Acme3-7B"]])
check("a chain of different deployments is clean", "plan" not in seen["dups"])
check("the effective head is the first link not marked failing; the planner's head when none is marked",
      seen["effective"]["code"] == "openai/Acme/Acme3-7B" and seen["effective"]["plan"] == "p/a")
none_live = pr.observe_config(chain_cfg, gateway_store.lane_chain, gateway_store.chain_links,
                              {("plan", "p/a"), ("plan", "p/b")})
check("a lane whose every link is marked has no live link to keep, and its effective head stays the head", none_live["nolive"] == ["plan"] and none_live["effective"]["plan"] == "p/a")
watch = pr.Observer(300)
step_a = {"dups": {}, "nolive": [], "effective": {"code": "x"}, "marks": {("code", "r1")}}
step_b = {"dups": {"code": [["a", "b"]]}, "nolive": ["code"], "effective": {"code": "y"}, "marks": {("code", "r1"), ("plan", "r2")}}
step_c = {"dups": {}, "nolive": [], "effective": {"code": "y"}, "marks": set()}
for when, obs in ((0, step_a), (300, step_a), (600, step_b), (900, step_c), (1200, step_a)):
    watch.add(when, obs)
rep = watch.report()
check("a mark appearing starts a hold: code r1 twice, plan r2 once", rep["failing_holds"]["events"] == 3)
check("hold time is the marked steps: 2 + 1 + 0 + 1 steps of 5 minutes for r1, 1 for r2 = 5 steps", rep["failing_holds"]["hours"] == round(5 * 300 / 3600.0, 2))
check("a trickle probe is one call per 5 minutes per held link", rep["failing_holds"]["trickle_probes"] == 5)
check("duplicate-deployment and no-live-link lane-hours follow the steps they were seen in", rep["duplicate_deployment_chains"]["lane_hours"] == round(300 / 3600.0, 2)
      and rep["lanes_without_live_link"]["lanes"] == {"code": round(300 / 3600.0, 2)})
check("the effective heads are kept per step", [row[1]["code"] for row in watch.effective] == ["x", "x", "y", "y", "x"])
doc_a = {"observations": rep, "effective_heads": {"totals": {"changes": 5}}}
doc_b = {"observations": {"failing_holds": {"events": 1, "hours": 0.5, "trickle_probes": 6}, "duplicate_deployment_chains": {"lane_hours": 0.0},
                          "lanes_without_live_link": {"lane_hours": 0.0}}, "effective_heads": {"totals": {"changes": 2}}}
seen_diff = {row[0]: row for row in pr.diff_observations(doc_a, doc_b)}
check("the diff of two runs carries the holds, the duplicates and the effective-head changes",
      seen_diff["failing holds started"][1:] == (3, 1, -2) and seen_diff["effective-head changes"][1:] == (5, 2, -3))

# ----------------------------------------------------------------------------------------------------------------- 7. the guard
print("7. the guard and the clock")
check("a write is allowed inside the scratch directory and nowhere else", pr.write_allowed("/tmp/s/a/b", ["/tmp/s"]) and not pr.write_allowed("/tmp/other", ["/tmp/s"])
      and not pr.write_allowed("/tmp/sx/a", ["/tmp/s"]))
check("a read of a live gateway directory is refused, but not the one file allowed", pr.read_denied("/etc/litellm/config.yaml")
      and not pr.read_denied("/etc/litellm/.env", allow_exact={"/etc/litellm/.env"}) and not pr.read_denied("/tmp/s/etc/config.yaml"))
check("psql, diff and a read-only git may run; a write command of git and a shell may not",
      pr.subprocess_allowed(["psql", "-c", "x"]) and pr.subprocess_allowed(["diff", "a", "b"]) and pr.subprocess_allowed(["git", "-C", "/x", "show", "a:b"])
      and not pr.subprocess_allowed(["git", "-C", "/x", "commit", "-m", "x"]) and not pr.subprocess_allowed(["bash", "-c", "x"])
      and not pr.subprocess_allowed(["systemctl", "restart", "x"]))
check("an interpreter or a script named at the start may run", pr.subprocess_allowed(["/usr/bin/python3", "w"], allow_exe=("/usr/bin/python3",))
      and pr.subprocess_allowed(["bash", "/t/model-reliability"], allow_scripts=("/t/model-reliability",)))

scratch = tempfile.mkdtemp(prefix="replay-guard-")
keep_dir = tempfile.mkdtemp(prefix="replay-guard-keep-")
keep = os.path.join(keep_dir, "keep.txt")
open(keep, "w").close()
outside = os.path.join(keep_dir, "outside")
child = textwrap.dedent("""
    import os, sys, json, socket, subprocess, time, datetime
    sys.path.insert(0, %(lib)r)
    import plan_replay as pr
    clock = pr.Clock(1793700000.0).install()
    refused = pr.install_guard([%(scratch)r], allow_read=[])
    out = {}
    def attempt(name, fn):
        try:
            fn()
            out[name] = "allowed"
        except PermissionError:
            out[name] = "refused"
        except Exception as error:
            out[name] = "error:" + type(error).__name__
    attempt("write_inside", lambda: open(os.path.join(%(scratch)r, "x"), "w").close())
    attempt("write_outside", lambda: open(%(outside)r, "w").close())
    attempt("rename_outside", lambda: os.rename(os.path.join(%(scratch)r, "x"), %(outside)r))
    attempt("remove_outside", lambda: os.remove(%(keep)r))
    attempt("read_live", lambda: open("/etc/litellm/config.yaml").close())
    attempt("subprocess", lambda: subprocess.run(["echo", "x"], capture_output=True))
    attempt("connect", lambda: socket.create_connection(("127.0.0.1", 9), timeout=1))
    out["time"] = time.time()
    out["now"] = datetime.datetime.now(datetime.timezone.utc).timestamp()
    out["refused"] = len(refused)
    print(json.dumps(out))
""") % {"lib": os.path.join(HERE, "..", "litellm"), "scratch": scratch, "outside": outside, "keep": keep}
done = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, timeout=60)
try:
    got = json.loads(done.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    got = {}
    print(done.stdout, done.stderr)
check("a write inside the scratch directory is allowed", got.get("write_inside") == "allowed")
check("a write, a rename into, and a removal outside it are refused", got.get("write_outside") == "refused" and got.get("rename_outside") == "refused"
      and got.get("remove_outside") == "refused")
check("... and nothing was created outside, nothing outside was removed", not os.path.exists(outside) and os.path.exists(keep))
check("a read of the live gateway directory is refused", got.get("read_live") == "refused")
check("a subprocess that is not listed and a network connection are refused", got.get("subprocess") == "refused" and got.get("connect") == "refused")
check("every refusal is listed", got.get("refused", 0) >= 6)
check("the clock moves time.time and datetime.now to the replayed instant", got.get("time") == 1793700000.0 and abs(got.get("now", 0) - 1793700000.0) < 1)
shutil.rmtree(scratch, ignore_errors=True)
shutil.rmtree(keep_dir, ignore_errors=True)
if os.path.exists(outside):
    os.remove(outside)

# ------------------------------------------------------------------------------------------------- 9. one input pass for every tree
print("9. one input pass for every tree: the narrow copy, one read of the snapshots, stores made once")
copy_table = pr.scratch_table(4242)
out = pr.asof_sql(sql, T0, copy_table)
check("with a copy named, the as-of CTE of the log's name reads the copy; the statement itself is untouched",
      'AS NOT MATERIALIZED (SELECT * FROM "model_plan_replay_4242".spend WHERE' in out and out.endswith(sql.replace("now() at time zone 'UTC'", "TIMESTAMP '2026-11-03 12:00:00.000'")))
check("without one it reads the log itself", 'SELECT * FROM "LiteLLM_SpendLogs" WHERE' in pr.asof_sql(sql, T0))
check("psql arguments carry the copy through", copy_table in pr.asof_psql_args(["-At", "-c", sql], T0, copy_table)[2])
made = pr.scratch_copy_sql(4242, T0 - 7 * pr.DAY, T0)
check("the copy is one schema of the run's pid, a table of the window by start time, an index and statistics",
      made.startswith('CREATE SCHEMA "model_plan_replay_4242";') and "TIMESTAMP '2026-10-27 12:00:00.000'" in made and "TIMESTAMP '2026-11-03 12:00:00.000'" in made
      and 'CREATE INDEX ON "model_plan_replay_4242".spend ("startTime")' in made and "ANALYZE" in made)
check("it holds the columns the readers read and not the wide ones", all(col in made for col in pr.COPIED_COLUMNS)
      and not any(re.search(r"\b%s\b" % col, made) for col in pr.NOT_COPIED))
check("of metadata it keeps the keys read and the one value of usage_object", all("'%s'" % key in made for key in pr.METADATA_KEYS)
      and "metadata->'usage_object'->'prompt_tokens_details'->'cached_tokens'" in made)
import spend_window                                                # noqa: E402
check("the copy is made of the one spend reader's definitions (`spend_window.copy_select_sql`)",
      pr.COPIED_COLUMNS is spend_window.COPIED_COLUMNS and spend_window.copy_select_sql(T0 - 7 * pr.DAY, T0) in made)
check("the clean-up drops only a replay's own schemas", pr.scratch_drop_sql(["model_plan_replay_12", "public", "model_plan_replay_x"])
      == 'DROP SCHEMA IF EXISTS "model_plan_replay_12" CASCADE;')
check("what a dead run left is found by its pid: schemas and scratch directories, a live run's and other names kept",
      pr.stale_scratch(["model_plan_replay_11", "model_plan_replay_12", "model-plan-replay-11-ab3", "model-plan-replay-12-x", "public", "other-11"],
                       lambda pid: pid == 12) == ["model_plan_replay_11", "model-plan-replay-11-ab3"])
check("a reader's look-back is the longest interval it names", pr.longest_interval("now() - interval '7 days' and x > interval '30 minutes'") == 7 * 86400
      and pr.longest_interval("select 1") == 0 and pr.longest_interval("interval '1440 minutes'") == 86400)
check("the copy reaches as far back as the longest window a reader asks", pr.LOOKBACK_SECONDS >= 7 * 86400)

commits = pr.parse_commit_log("\x01aaa 100\nconfig.yaml\nprobe.json\n\x01bbb 200\nproviders.yaml\nconfig.yaml.bak\n\x01ccc 300\nconfig.yaml\nprobe.json\n\x01ddd 400\nprobe.json\n")
want = pr.needed_blobs(commits, ["probe.json", "providers.yaml"], "aaa", 100, 300, lambda p: not p.endswith(".bak"))
check("the snapshot files a run reads: the start's at its commit, then every kept path of every commit in the window, once each",
      want == [("aaa", "probe.json"), ("aaa", "providers.yaml"), ("bbb", "providers.yaml"), ("ccc", "config.yaml"), ("ccc", "probe.json")], repr(want))
batch = io.BytesIO(b"1111 blob 5\nhello\nccc:gone.json missing\n2222 blob 0\n\n")
check("one `git cat-file --batch` answers them all, a path that did not exist there as None",
      list(pr.iter_cat_file(batch, ["aaa:a", "ccc:gone.json", "ddd:empty"])) == [("aaa:a", b"hello"), ("ccc:gone.json", None), ("ddd:empty", b"")])

trees = tempfile.mkdtemp(prefix="replay-trees-")


def make_tree(name, health_extra="", planner="x = 1\n"):
    root = os.path.join(trees, name)
    for sub in ("litellm", "lib"):
        os.makedirs(os.path.join(root, sub))
    files = {"litellm/model-health": "import os\nimport gateway_store\nimport latency_plan as lp\n", "litellm/model-reliability": "python3 - <<'PY'\nimport gateway_store\nPY\n",
             "litellm/gateway_store.py": "import json\n", "litellm/latency_plan.py": "from stores import x\n" + health_extra, "lib/stores.py": "x = 1\n",
             "litellm/providers-registry.json": "{}", "litellm/model-plan": "import planner_only\n", "litellm/planner_only.py": planner, "litellm/unused.py": ""}
    for rel, body in files.items():
        with open(os.path.join(root, rel), "w", encoding="utf-8") as handle:
            handle.write(body)
    return root


t1, t2, t3 = make_tree("one"), make_tree("two", planner="x = 2\n"), make_tree("three", health_extra="y = 2\n")
check("what a script runs on: the tree's modules it imports, transitively (`import a as b`, `from a import`)",
      [os.path.relpath(p, t1) for p in pr.local_imports(os.path.join(t1, "litellm", "model-health"), [os.path.join(t1, "litellm"), os.path.join(t1, "lib")])]
      == [os.path.join("lib", "stores.py"), os.path.join("litellm", "gateway_store.py"), os.path.join("litellm", "latency_plan.py")])
check("two trees that differ only in the planner share their generators; a change to a module model-health imports does not",
      tool.generator_key(t1) == tool.generator_key(t2) != tool.generator_key(t3))
plan = tool.generator_plan([{"usage": "u", "health": "x"}, {"usage": "u", "health": "x"}, {"usage": "u", "health": "y"}])
check("one generator per generator key, made from the first tree with it, handing its stores to every tree with the key; the first also makes the usage of all",
      plan == [(0, {"health": True, "reliability": True, "usage": True}, {"health": 2, "reliability": 2, "usage": 3}),
               (2, {"health": True, "reliability": True, "usage": False}, {"health": 1, "reliability": 1, "usage": 0})], repr(plan))
shutil.rmtree(trees, ignore_errors=True)
check("the processes that run at once are the cores, at least one, at most the processes", tool.default_jobs(1) == 1 and 1 <= tool.default_jobs(8) <= 8)
check("the replay keeps no result cache across runs", "--cache" not in open(TOOL, encoding="utf-8").read() and not hasattr(tool, "cache_key"))


def sql_constants(path):
    """The string constants of a Python file that read like SQL, with their own '...' literals (docstrings are prose, not SQL)."""
    import ast
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose
            and re.search(r"\bselect\b|\bfrom\b|->>?|coalesce\(", node.value, re.I)]


LIT, LIB = os.path.join(HERE, "..", "litellm"), os.path.join(HERE, "..", "lib")
readers = [os.path.join(LIT, "model-health")] + [os.path.join(folder, name) for folder in (LIT, os.path.join(LIT, "modelplan"), LIB)
                                                  for name in sorted(os.listdir(folder)) if name.endswith(".py")]
readers = [path for path in readers if "LiteLLM_SpendLogs" in open(path, encoding="utf-8").read() or path.endswith("latency_plan.py")]
covered = set(pr.METADATA_KEYS) | {path[0] for path in pr.METADATA_PATHS}
missing_cols, missing_keys, whole = [], [], []
for path in readers:
    for text in sql_constants(path):
        bare = re.sub(r"'[^']*'", "''", text)
        missing_cols += ["%s: %s" % (os.path.basename(path), col) for col in pr.NOT_COPIED if re.search(r"(?<![\w.])%s(?!\w)" % col, bare)]
        for found in re.finditer(r"metadata(?:::jsonb)?\)?\s*->>?\s*'(\w+)'((?:\s*->>?\s*'\w+')*)", text):
            key, rest = found.group(1), re.findall(r"'(\w+)'", found.group(2))
            if key not in covered or (key in {p[0] for p in pr.METADATA_PATHS} and tuple([key] + rest) not in pr.METADATA_PATHS):
                missing_keys.append("%s: %s" % (os.path.basename(path), "->".join([key] + rest)))
        if re.search(r"cast\(\s*metadata\s+as\s+text|metadata::text", text, re.I):
            whole.append(os.path.basename(path))
reliability = open(os.path.join(LIT, "model-reliability"), encoding="utf-8").read()
check("the readers a replay runs read no column the copy leaves out", not missing_cols and not any(
    re.search(r"(?<![\w.])%s(?!\w)" % col, re.sub(r"#.*", "", reliability)) for col in pr.NOT_COPIED), "; ".join(sorted(set(missing_cols))))
check("... and no metadata key it leaves out (%d readers)" % len(readers), not missing_keys and not whole, "; ".join(sorted(set(missing_keys + whole))))

print("10. head quality by exposure")
erows = [  # [t, lane, model, status, seconds, links]; hour 0: route A fails 1 of 4 attempts on plan (60 s), B answers everything
    [T0 + 60, "plan", "B", "success", 3.0, [["plan", "A", 60.0, "Timeout"]]],
    [T0 + 120, "plan", "A", "success", 3.0, []],
    [T0 + 180, "plan", "A", "success", 3.0, []],
    [T0 + 240, "plan", "A", "success", 3.0, []],
    [T0 + 300, "plan", "A", "success", 3.0, []],
    [T0 + 360, "code", "C", "success", 3.0, []],                                       # code: its head C has calls; D has none
    [T0 + H + 60, "code", "C", "success", 3.0, []],
]
per_lane, per_all = pr.route_hour_rates(erows)
hour0 = int(T0 // 3600)
check("attempts per (lane, route, hour): a failed link and the request's own route each count", per_lane[("plan", "A", hour0)] == [5, 1, 60.0]
      and per_lane[("plan", "B", hour0)] == [1, 0, 0.0] and per_all[("A", hour0)] == [5, 1, 60.0])
exp = pr.exposure_metrics({"plan": [[T0, "A"]], "code": [[T0, "C"], [T0 + H, "D"]]}, erows, T0, T0 + 2 * H)
check("every call of the lane is charged its head's rate that hour: plan's 5 calls on A at 1 in 5, 12 s a call",
      exp["plan"]["exp_calls"] == 5 and exp["plan"]["exp_known_calls"] == 5 and exp["plan"]["exp_fail_rate"] == 0.2 and exp["plan"]["exp_failed_s_per_call"] == 12.0)
check("a head with no attempt in the hour is unknown, not clean: code's second hour on D", exp["code"]["exp_unknown_share"] == 0.5 and exp["code"]["exp_fail_rate"] == 0.0)
check("the lane's own evidence counts from 5 attempts, every lane's otherwise", exp["plan"]["exp_lane_evidence"] == 5 and exp["code"]["exp_lane_evidence"] == 0)
check("a head the real traffic never used is scored by its exposure, not credited for having no failed links",
      pr.exposure_metrics({"plan": [[T0, "B"]]}, erows, T0, T0 + H)["plan"]["exp_fail_rate"] == 0.0
      and pr.spend_metrics({"plan": [[T0, "B"]]}, erows, T0, T0 + H)["plan"]["failed_head_hours"] == 0.0)
tot = pr.totals(pr.lane_report({"plan": [[T0, "A"]], "code": [[T0, "C"], [T0 + H, "D"]]}, erows, T0, T0 + 2 * H))
check("the totals carry the exposure over every lane: 7 calls, 6 known", tot["exp_calls"] == 7 and tot["exp_known_calls"] == 6 and tot["exp_unknown_share"] == round(1 - 6 / 7, 3))
ra = {"totals": {"changes": 30, "exp_fail_rate": 0.10}, "real": {"totals": {"changes": 24, "exp_fail_rate": 0.08}}, "lanes": {}}
rb = {"totals": {"changes": 20, "exp_fail_rate": 0.09}, "lanes": {}}
rd = pr.diff_runs(ra, rb)
check("the resolution is |A - real|; a B - A inside it is unresolved, one outside is not",
      rd["resolution"]["changes"] == 6 and rd["resolution"]["exp_fail_rate"] == 0.02 and "exp_fail_rate" in rd["unresolved"] and "changes" not in rd["unresolved"])

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
