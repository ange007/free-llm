# -*- coding: utf-8 -*-
"""`model-policy`: the policy writers run as stages of one loop - one write of the policy and one planner run for what they decided.

Measured 2026-11-07..10 on a live gateway: nine timers each wrote `providers.yaml` and asked the planner on its own clock; model-repair alone
re-planned four times in five days for a head that answered prose, quota-replan once a night per provider back, each with its own proxy restart.
The loop runs them in a fixed order in one process; `gateway_store` hands their writes and plan requests to it (`open_door`). Plain assertions,
offline: `python3 tests/policy-loop.py`. Fake stage tools and a fake planner in a temporary directory; nothing touches /etc/litellm.

  1. the deciders' policy changes land in ONE write, each checked against the policy as the earlier stages left it (a change already kept reads
     "nothing to change", an unparseable one is refused at once and never written)
  2. ONE planner run answers every decider that asked, merged (lanes, urgent heads, an urgent restart), after the write; each gets its REAL exit code
  3. a measurer that asks twice gets a planner run each time, and its first one sees the deciders' write already on disk
  4. a stage that raises or outruns its budget fails alone: the others run, the run exits 1, the state says who
  5. a stage runs with its own arguments and environment file, and both are gone after it; its lines carry its name
  6. outside the loop (no door) a write and a plan request go straight through, as before
  7. cadence: an `every` stage is due once its period is over, a clock stage only after its time of day, a covering stage runs instead of the covered
  8. merge_plan_asks: the whole plan when any asked for it, "" (the lane is dead) wins, verify and urgent restart when any asked
"""
import atexit
import importlib.machinery
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
TMP = tempfile.mkdtemp(prefix="policy-loop-")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
TOOLS = os.path.join(TMP, "tools")
OUT = os.path.join(TMP, "out")
os.makedirs(TOOLS)
os.makedirs(OUT)
POLICY = os.path.join(TMP, "providers.yaml")
os.environ.update({"LITELLM_CONFIG": os.path.join(TMP, "config.yaml"), "LITELLM_POLICY": POLICY,
                   "LITELLM_PLAN_LOCK": os.path.join(TMP, "plan.lock"), "MODEL_POLICY_TOOLS": TOOLS, "MODEL_POLICY_DIR": TMP,
                   "MODEL_POLICY_LOCK": os.path.join(TMP, "loop.lock"), "OUT": OUT})
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def write(path, text, mode=0o644):
    with io.open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, mode)


def read(path, default=""):
    try:
        return io.open(path, encoding="utf-8").read()
    except OSError:
        return default


loader = importlib.machinery.SourceFileLoader("model_policy", os.path.join(ROOT, "litellm", "model-policy"))
mp = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(mp)
gs = mp.gateway_store
check("the loop and the stages share one gateway_store, from this checkout",
      os.path.realpath(gs.__file__) == os.path.realpath(os.path.join(ROOT, "litellm", "gateway_store.py")), gs.__file__)

PLAN = os.path.join(TMP, "model-plan")
write(PLAN, "#!/bin/bash\n"
      'echo "ARGS $* URGENT=${FREE_LLM_RELOAD_URGENT:-0} A=$(grep -c route-a "$LITELLM_POLICY") B=$(grep -c route-b "$LITELLM_POLICY")'
      ' M=$(grep -c route-m "$LITELLM_POLICY")" >> "$OUT/plan.log"\n'
      'exit "$(cat "$OUT/plan.exit" 2>/dev/null || echo 0)"\n', 0o755)
gs.PLAN = PLAN
write(os.path.join(OUT, "plan.exit"), "3")          # a planner that fails with 3: a stage must see 3, not a "deferred" 0

STAGE_HEAD = "import io, os, sys, time\nimport gateway_store as gs\nOUT = os.environ['OUT']\n" \
             "def deny(name):\n" \
             "    return lambda text: None if name in text else text.replace('deny:\\n', 'deny:\\n  %s: refused\\n' % name, 1)\n" \
             "def note(name, text):\n" \
             "    io.open(os.path.join(OUT, name), 'w').write(str(text))\n"
TOOL_TEXT = {
    "decider-a": "def main():\n"
                 "    said = gs.update_policy(deny('route-a'), 'a')\n"
                 "    print('a kept the deny')\n"
                 "    done = gs.request_plan(lanes=('code',), reload_urgent=True)\n"
                 "    note('a', '%r %s' % (said, done.returncode))\n"
                 "    return 0\n",
    "decider-b": "def main():\n"
                 "    said = gs.update_policy(deny('route-b'), 'b')\n"
                 "    done = gs.request_plan(lanes=('review',), urgent={'review': 'openai/x'})\n"
                 "    note('b', '%r %s' % (said, done.returncode))\n"
                 "    return 0\n",
    "decider-same": "def main():\n"
                    "    note('same', repr(gs.update_policy(deny('route-a'), 'same')))\n"
                    "    return 0\n",
    "decider-bad": "def main():\n"
                   "    note('bad', repr(gs.update_policy(lambda text: text + 'deny: [unclosed\\n', 'bad')))\n"
                   "    raise RuntimeError('a stage that raises')\n",
    "decider-env": "def main():\n"
                   "    note('env', '%s|%s' % (os.environ.get('STAGE_SETTING'), ' '.join(sys.argv[1:])))\n"
                   "    sys.stdout.write('half a line')\n"
                   "    print(' and the rest')\n"
                   "    print('hello from env', file=sys.stderr)\n"
                   "    said = gs.update_policy(lambda text: text.replace('tiers: {}', 'tiers: {}  # env was here'), 'env')\n"
                   "    note('env-said', repr(said))\n"
                   "    return 0\n",
    "decider-slow": "def main():\n"
                    "    time.sleep(4)\n"
                    "    return 0\n",
    "measurer": "def main():\n"
                "    first = gs.request_plan(lanes=('plan',))\n"
                "    on_disk = io.open(gs.POLICY).read()\n"
                "    said = gs.update_policy(deny('route-m'), 'm')\n"
                "    second = gs.request_plan(lanes=('plan',), urgent={'plan': ''})\n"
                "    note('m', '%s %s %s %r' % (first.returncode, second.returncode, 'route-a' in on_disk and 'route-b' in on_disk, said))\n"
                "    return 0\n",
}
for name, body in TOOL_TEXT.items():
    write(os.path.join(TOOLS, name), STAGE_HEAD + body, 0o755)
write(os.path.join(TMP, "stage.env"), "STAGE_SETTING=from-the-env-file\n")
write(POLICY, "tiers: {}\ndeny:\n  old-route: written by hand\nenabled: {}\n")

S = mp.Stage
STAGES = (
    S("a", "decider-a", (), (), 300, None, (), mp.DECIDERS, 60),
    S("b", "decider-b", (), (), 300, None, (), mp.DECIDERS, 60),
    S("same", "decider-same", (), (), 300, None, (), mp.DECIDERS, 60),
    S("bad", "decider-bad", (), (), 300, None, (), mp.DECIDERS, 60),
    S("env", "decider-env", ("--rotate", "--x"), ("stage.env",), 300, None, (), mp.DECIDERS, 60),
    S("slow", "decider-slow", (), (), 300, None, (), mp.DECIDERS, 1),
    S("m", "measurer", (), (), 300, None, (), mp.MEASURERS, 60),
)

writes = []
_atomic = gs._fs.atomic_write


def counting(path, *args, **kwargs):
    if os.path.realpath(path) == os.path.realpath(POLICY):
        writes.append(time.time())
    return _atomic(path, *args, **kwargs)


gs._fs.atomic_write = counting
STATE = os.path.join(TMP, "policy-loop.json")
captured = io.StringIO()
real_out, real_err = sys.stdout, sys.stderr
sys.stdout = sys.stderr = captured
try:
    code = mp.run(STAGES, now=time.time(), where=STATE)
finally:
    sys.stdout, sys.stderr = real_out, real_err
log = captured.getvalue()
plans = [line for line in read(os.path.join(OUT, "plan.log")).splitlines() if line.strip()]
policy = read(POLICY)

print("1. one write of the deciders' changes")
check("the deciders' changes are all in the policy, the hand-written entry kept",
      all(x in policy for x in ("route-a", "route-b", "old-route", "# env was here")), policy)
check("each stage was told its change is kept (\"\")", read(os.path.join(OUT, "a")).startswith("'' ") and read(os.path.join(OUT, "b")).startswith("'' ")
      and read(os.path.join(OUT, "env-said")) == "''", (read(os.path.join(OUT, "a")), read(os.path.join(OUT, "b"))))
check("a change an earlier stage already kept reads 'nothing to change'", "nothing to change" in read(os.path.join(OUT, "same")),
      read(os.path.join(OUT, "same")))
check("an unparseable change is refused at once and never written", "would not parse" in read(os.path.join(OUT, "bad")) and "unclosed" not in policy,
      read(os.path.join(OUT, "bad")))
check("the policy was written twice in the whole run: once for the deciders, once for the measurer's own change", len(writes) == 2, len(writes))

print("2. one planner run for the deciders, merged, after the write, with its real result")
check("three planner runs in all: the deciders' one and the measurer's two", len(plans) == 3, plans)
first = plans[0] if plans else ""
check("the deciders' run plans the lanes they named, with the urgent head and the urgent restart",
      "--lanes code,review" in first and "--urgent review=openai/x" in first and "URGENT=1" in first, first)
check("it ran after the write: the planner saw both denies", "A=1 B=1" in first, first)
check("every decider got the planner's real exit code (3), not a deferred 0",
      read(os.path.join(OUT, "a")).endswith(" 3") and read(os.path.join(OUT, "b")).endswith(" 3"), (read(os.path.join(OUT, "a")), read(os.path.join(OUT, "b"))))

print("3. a measurer asks, measures, asks again")
m = read(os.path.join(OUT, "m")).split()
check("both its requests were answered by a planner run of their own, its first already reading the deciders' write",
      m[:3] == ["3", "3", "True"], m)
check("its own change was written before its second run", len(plans) == 3 and "M=0" in plans[1] and "M=1" in plans[2], plans)
check("its second run names only its lane, wholly dead", len(plans) == 3 and "--lanes plan" in plans[2] and "--urgent plan=" in plans[2], plans)

print("4. a failing stage fails alone")
state = gs.read_json(STATE, {})
rows = state.get("stages") or {}
check("the run exits 1", code == 1, code)
check("the raising stage exits 1 and the one past its budget 124; the others 0",
      {n: (rows.get(n) or {}).get("exit") for n in ("a", "b", "same", "bad", "env", "slow", "m")}
      == {"a": 0, "b": 0, "same": 0, "bad": 1, "env": 0, "slow": 124, "m": 0}, rows)
check("the run's record counts its writes and planner runs and names who failed",
      (state.get("last") or {}).get("writes") == 2 and (state.get("last") or {}).get("plans") == 3
      and sorted((state.get("last") or {}).get("failed") or []) == ["bad", "slow"], state.get("last"))
check("the stage that raised left its traceback under its own name", "bad: RuntimeError: a stage that raises" in log, log[-2000:])

print("5. a stage's arguments, environment and lines")
check("the stage ran with its own arguments and its environment file", read(os.path.join(OUT, "env")) == "from-the-env-file|--rotate --x",
      read(os.path.join(OUT, "env")))
check("neither is left behind after it", "STAGE_SETTING" not in os.environ and sys.argv[1:2] != ["--rotate"], sys.argv)
check("its lines carry its name, a line written in two parts as one", "env: half a line and the rest" in log and "env: hello from env" in log
      and "a: a kept the deny" in log, log[:1500])
check("the loop says what it wrote and planned", "model-policy: the policy: one write for" in log and "one planner run for a, b" in log, log[-1500:])

print("6. outside the loop nothing changes")
before = len(writes)
said = gs.update_policy(lambda text: text.replace("old-route", "old-route-2"), "by hand")
done = gs.request_plan(lanes=("fast",))
plans_after = [line for line in read(os.path.join(OUT, "plan.log")).splitlines() if line.strip()]
check("a write by hand is written at once", said == "" and len(writes) == before + 1 and "old-route-2" in read(POLICY), said)
check("a plan request by hand runs the planner at once", done.returncode == 3 and len(plans_after) == 4 and "--lanes fast" in plans_after[-1], plans_after)

print("7. cadence")
now = time.mktime((2026, 11, 10, 12, 0, 0, 0, 0, -1))
every = S("e", "t", (), (), 600, None, (), 1, 60)
nightly = S("n", "t", (), (), None, "04:20", ("e",), 1, 60)
check("an `every` stage never run is due", mp.is_due(every, None, now))
check("an `every` stage is due once its period is over (less the slack), not before",
      mp.is_due(every, now - 600 + mp.SLACK, now) and not mp.is_due(every, now - 300, now))
seeded = mp.first_state((every, nightly), {}, now)
check("a clock stage never seen counts as run at its last slot: not due by day",
      not mp.is_due(nightly, seeded["stages"]["n"]["at"], now), seeded)
check("it is due once the clock passed its time again", mp.is_due(nightly, now - 86400, now) and not mp.is_due(nightly, now - 3600, now))
chosen, covered = mp.due_stages((every, nightly), {"stages": {"e": {"at": now - 900}, "n": {"at": now - 86400}}}, now)
check("a covering stage runs instead of the one it covers", [s.name for s in chosen] == ["n"] and covered == ["e"], (chosen, covered))
chosen, covered = mp.due_stages(mp.STAGES, {}, now, only={"guard"})
check("--only runs the named stage", [s.name for s in chosen] == ["guard"] and covered == [], chosen)
check("the real table names each tool the loop replaced, every one in this checkout",
      sorted({s.tool for s in mp.STAGES}) == ["last-chance-scrub", "litellm-unpin", "model-daily-cap", "model-guard", "model-refusals", "model-repair",
                                              "quota-replan", "quota-watch"]
      and all(os.path.isfile(os.path.join(ROOT, "litellm", s.tool)) for s in mp.STAGES))

print("8. merge_plan_asks")
merge = gs.merge_plan_asks
base = {"lanes": (), "urgent": {}, "verify": None, "reprobe": False, "probe_timeout": None, "timeout": 1800, "plan": None, "reload_urgent": False}
one = dict(base, lanes=("code",), urgent={"code": "a/x"}, timeout=900)
two = dict(base, lanes=("review",), urgent={"code": ""}, verify=True, reload_urgent=True, probe_timeout=20)
got = merge([one, two])
check("lanes are the union, a wholly dead lane wins, verify and urgent restart when any asked, the longest timeout",
      got["lanes"] == ("code", "review") and got["urgent"] == {"code": ""} and got["verify"] is True and got["reload_urgent"]
      and got["timeout"] == 1800 and got["probe_timeout"] == 20, got)
check("an ask for the whole plan makes the run whole", merge([one, base])["lanes"] == (), merge([one, base]))
check("the first dead head named stays", merge([one, dict(base, urgent={"code": "b/y"})])["urgent"] == {"code": "a/x"})
check("no verification when every ask said no", merge([dict(base, verify=False)])["verify"] is False and merge([base, dict(base, verify=False)])["verify"] is None)

print("9. compat: the old environment variable names are still read")
for new, old in gs.LEGACY_ENV.items():
    for name in (new, old):
        os.environ.pop(name, None)
    check("%s unset and %s unset gives the default" % (new, old), gs.legacy_env(new, "dflt") == "dflt")
    os.environ[old] = "old"
    check("a host that still sets %s is read" % old, gs.legacy_env(new, "dflt") == "old")
    os.environ[new] = "new"
    check("%s wins over %s" % (new, old), gs.legacy_env(new, "dflt") == "new")
    for name in (new, old):
        os.environ.pop(name, None)

print()
if failed:
    print("%d claim(s) failed" % len(failed))
    sys.exit(1)
print("all ok")
