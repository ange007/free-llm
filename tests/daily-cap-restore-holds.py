# -*- coding: utf-8 -*-
"""`model-daily-cap` restores a model it parked for a day once the provider's day has turned, and parks none by a learned per-day limit any more.

Until 2026-11-04 the pass parked a model whose count of the day reached the per-day limit its provider's 429s named, and re-planned the lanes (an urgent
reload); measured 2026-10-24 on a live gateway, the restore and the park of the same model alternated over 14 passes and 11 gateway restarts. That
limit is now the gateway's: it counts the model in its provider's day and holds it there, paced (`call_meter.day_next`, tests/day-pace.py). What is left
here is the restore of a block written before. Plain assertions, offline: `python3 tests/daily-cap-restore-holds.py`.

  1. a pass whose day has turned restores the dated block once and re-plans once;
  2. a pass parks nothing by a count: no `removed`, no re-plan, when no block is dated and the model was sent more than its limit.
"""
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
WORK = tempfile.mkdtemp(prefix="daily-cap-restore-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK

PATH = os.path.join(HERE, "..", "litellm", "model-daily-cap")
spec = importlib.util.spec_from_file_location("daily_cap_restore", PATH,
                                              loader=importlib.machinery.SourceFileLoader("daily_cap_restore", PATH))
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


PARKED = """enabled: [prov]
tiers: {}
deny:
  vendor/model-x:
    reason: "daily limit (2026-10-23), spent 21 of 20"
    kind: temporal
    exact: true
    until: '2026-10-24'
"""
EMPTY = """enabled: [prov]
tiers: {}
"""


def run_pass(policy_text):
    """main() on `policy_text`; returns (what it printed, whether it re-planned)."""
    policy = os.path.join(WORK, "providers.yaml")
    with open(policy, "w", encoding="utf-8") as handle:
        handle.write(policy_text)
    cap.POLICY = policy
    planned, notes = [], []
    cap.block_day = lambda name, now=None: "2026-10-24"          # the date it is read in: a day after the block's own
    cap.check_pauses = lambda text, today, dry_run=False, now=None: (text, [])
    cap.check_relapse = lambda text, today, dry_run=False: (text, [])
    cap.probe_primaries = lambda text, today, dry_run=False: (text, [])
    cap.refusal_storms = lambda text, today, dry_run=False: (text, [])
    cap.owner_cap_pauses = lambda text, now, dry_run=False: (text, [])
    cap.tokens_today = lambda: {}
    cap.probe_tokens_today = lambda: {}
    cap.token_caps = lambda text: {}
    cap.route_for = lambda name: None
    cap._psql_lines = lambda query: ["prov/model-x|500"]          # whatever the log counts: nothing reads it to park
    cap.save = lambda text, original: notes.append(text) or True
    cap.rebuild = lambda: planned.append(1) or "Proxy restart: ok"
    cap.hook.notify = lambda *a, **k: None
    cap.subprocess.run = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    printed = []
    cap.print = lambda *a, **k: printed.append(" ".join(str(x) for x in a))     # the module's own name shadows the builtin
    sys.argv = ["model-daily-cap"]
    try:
        cap.main()
    finally:
        del cap.print
    return printed, planned


print("1. a block whose day has turned is restored")
printed, planned = run_pass(PARKED)
check("restored and re-planned once", any(p.startswith("restored vendor/model-x") for p in printed) and planned == [1], printed)

print("2. nothing is parked by a learned per-day limit")
printed, planned = run_pass(EMPTY)
check("no 'removed', no re-plan", not any("removed" in p for p in printed) and not planned, printed)
check("the helpers that parked by it are gone", not any(hasattr(cap, name) for name in ("still_spent", "learned_day_limits", "day_limit_reached", "counts_today")))

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
