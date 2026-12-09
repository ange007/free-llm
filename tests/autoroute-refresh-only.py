# -*- coding: utf-8 -*-
"""Prove `model-autoroute --refresh` collects evidence and does nothing else, with no gateway anywhere near it.

The weekly apply installed a proposal next to the planner that already writes the routing, verified every tier, and on a
failed probe restored a whole-file snapshot over whatever the planner had written meanwhile. What nothing else schedules is
the evidence half: usage, reliability, the quality index, the catalogue, the registry merge and the 30k context bench.
`--refresh` is that half alone.

Claims, all offline (every subprocess is replaced by a recorder):

  1. `--refresh` runs `model-refresh` with SCORE=0 and PLAN=0, and never asks for a plan, a reload, a snapshot or a restore
  2. `--refresh --bench` adds exactly the 30k bench, `--from-config`; without `--bench` it does not run
  3. a failed `model-refresh` (or a failed bench) is exit 1 and a notice; the bench is not run after a failed refresh
  4. `model-refresh` stops after its fourth step with PLAN=0 and still runs the planner step by default
  5. the daily and weekly units run `--refresh`, the weekly one with `--bench`, and the install enables the weekly refresh
     timer and not the apply timer
"""
import importlib.machinery                              # the tool has no .py suffix, so the loader is named
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
TOOL = os.path.join(ROOT, "litellm", "model-autoroute")
spec = importlib.util.spec_from_file_location(
    "autoroute", TOOL, loader=importlib.machinery.SourceFileLoader("autoroute", TOOL))
autoroute = importlib.util.module_from_spec(spec)
spec.loader.exec_module(autoroute)

failed = []


def check(claim, got, want):
    if got != want:
        failed.append("%s: got %r, wanted %r" % (claim, got, want))
        print("  FAIL  %s: got %r, wanted %r" % (claim, got, want))
    else:
        print("  ok    %s" % claim)


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


calls, notices = [], []
answers = {}


def fake_run(cmd, timeout=3600, env=None):
    calls.append((list(cmd), dict(env or {})))
    return answers.get(os.path.basename(cmd[0]), (0, "ok\n"))


def forbidden(name):
    def refuse(*args, **kwargs):
        calls.append(([name], {}))
        raise AssertionError("%s must not be called by --refresh" % name)
    return refuse


autoroute.run = fake_run
autoroute.say = lambda text: None
autoroute.notify = lambda title, body: notices.append(title)
autoroute.registry_is_readable = lambda: (True, "17 providers")
autoroute.duplicate_routes = lambda path="/etc/litellm/config.yaml": {}
autoroute.aliases = lambda path: {}
for door in ("settle", "verify_tiers"):
    setattr(autoroute, door, forbidden(door))
for door in ("request_plan", "restore_config", "copy_config"):
    setattr(autoroute.gateway_store, door, forbidden("gateway_store." + door))


def main_with(*argv):
    calls.clear()
    notices.clear()
    saved = sys.argv
    sys.argv = ["model-autoroute"] + list(argv)
    try:
        return autoroute.main()
    finally:
        sys.argv = saved


def names():
    return [os.path.basename(c[0][0]) for c in calls]


print("1. --refresh gathers the evidence and stops")
check("exit 0", main_with("--refresh"), 0)
check("only model-refresh ran", names(), ["model-refresh"])
check("with SCORE=0 and PLAN=0", (calls[0][1].get("SCORE"), calls[0][1].get("PLAN")), ("0", "0"))
check("no plan, reload, snapshot or restore was asked", any(c[0][0].startswith("gateway_store") or c[0][0] in
      ("settle", "verify_tiers") for c in calls), False)
check("no notice on success", notices, [])

print("2. --bench adds the 30k bench")
check("exit 0 with --bench", main_with("--refresh", "--bench"), 0)
check("model-refresh then the bench", names(), ["model-refresh", "model-context-bench"])
check("the bench reads the config", "--from-config" in calls[1][0], True)

print("3. a failure is exit 1, a notice, and nothing after it")
answers["model-refresh"] = (3, "provider-discover failed\n")
check("a failed refresh is exit 1", main_with("--refresh", "--bench"), 1)
check("the bench did not run after it", names(), ["model-refresh"])
check("and it said so", notices, ["Autoroute: gathering the data failed"])
del answers["model-refresh"]
answers["model-context-bench"] = (1, "boom\n")
check("a failed bench is exit 1", main_with("--refresh", "--bench"), 1)
check("and it said so too", notices, ["Autoroute: the 30k bench failed"])
del answers["model-context-bench"]
check("a bare run is the refresh", (main_with(), names()), (0, ["model-refresh"]))

print("4. model-refresh honours PLAN=0")
script = read("litellm", "model-refresh")
stop = script.index('if [ "$PLAN" = "0" ]')
check("the PLAN=0 exit comes after step 4 and before step 5",
      script.index('step "4/5') < script.index("provider-discover --all --merge") < stop < script.index('step "5/5'), True)
check("PLAN defaults to 1 (the planner step still runs by default)", 'PLAN=${PLAN:-1}' in script, True)

print("5. the units")
check("the daily service runs --refresh", "ExecStart=/usr/local/bin/model-autoroute --refresh\n"
      in read("systemd", "model-autoroute-check.service"), True)
check("the weekly service runs --refresh --bench", "ExecStart=/usr/local/bin/model-autoroute --refresh --bench\n"
      in read("systemd", "model-autoroute-refresh.service"), True)
check("the weekly timer is weekly", bool(re.search(r"^OnCalendar=Sun ", read("systemd", "model-autoroute-refresh.timer"), re.M)), True)
rows = {}
for line in read("install", "manifest.tsv").splitlines():
    cells = line.split("\t")
    if len(cells) == 5 and not line.startswith("#"):
        rows[cells[0]] = cells
check("the apply timer is laid and not enabled", rows["systemd/model-autoroute-apply.timer"][4], "no")
check("the weekly refresh timer is enabled", rows["systemd/model-autoroute-refresh.timer"][4], "yes")
check("the weekly refresh service is a timer's service", rows["systemd/model-autoroute-refresh.service"][4], "timer")
check("the daily check timer is still enabled", rows["systemd/model-autoroute-check.timer"][4], "yes")

print("" if failed else "\nall claims hold")
if failed:
    print("\n%d check(s) failed" % len(failed))
sys.exit(1 if failed else 0)
