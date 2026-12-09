# -*- coding: utf-8 -*-
"""Every timer that counts from its own service also counts from its own start.

A `.timer` whose only triggers are `OnBootSec=` and `OnUnitActiveSec=` / `OnUnitInactiveSec=` is left with no next run when the timer unit is
restarted in mid-uptime: its boot point is already behind it, and when the service has not run since there is no activation to count
`OnUnitActiveSec=` from (SubState=elapsed, no next elapse, never fires again). Measured 2026-10-25 on three timers of a live gateway host, which
sat elapsed for about five hours after a restart window. `OnActiveSec=` is relative to the timer's own activation, so the restart itself is a
usable base. Its value is the timer's `OnBootSec=` (the delay its first run already has), or 1min when it has none.
systemd.timer(5): "OnActiveSec= Defines a timer relative to the moment the timer unit itself is activated."

Plain assertions, offline: `python3 tests/timers-count-from-their-own-start.py`.

  1. the repo has timers, and most of those that count from their own service are the ones this holds for
  2. every timer with OnUnitActiveSec= / OnUnitInactiveSec= has OnActiveSec=
  3. OnActiveSec= is no later than OnBootSec= (1min when there is none): a restart waits no longer than a boot does
  4. the time-span reader agrees with systemd on the forms the repo uses
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
RELATIVE = ("OnUnitActiveSec", "OnUnitInactiveSec")
DEFAULT = 60.0
UNITS = {"us": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3, "s": 1.0, "sec": 1.0, "second": 1.0, "seconds": 1.0, "": 1.0,
         "m": 60.0, "min": 60.0, "minute": 60.0, "minutes": 60.0, "h": 3600.0, "hr": 3600.0, "hour": 3600.0, "hours": 3600.0,
         "d": 86400.0, "day": 86400.0, "days": 86400.0}

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def timers():
    done = subprocess.run(["git", "ls-files", "-z", "--", "*.timer"], cwd=ROOT, capture_output=True, check=True)
    return sorted(p for p in done.stdout.decode("utf-8").split("\0") if p)


def section(path):
    """{key: [values]} of the [Timer] section of a unit file."""
    keys, inside = {}, False
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("["):
                inside = line == "[Timer]"
            elif inside and "=" in line:
                key, value = line.split("=", 1)
                keys.setdefault(key.strip(), []).append(value.strip())
    return keys


def seconds(text):
    """A systemd time span ("5min", "1h 30min", "90s", "45") in seconds."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]*)", text)
    assert parts and all(unit in UNITS for _n, unit in parts), "unreadable time span %r" % text
    return sum(float(n) * UNITS[unit] for n, unit in parts)


all_timers = timers()
relative = [p for p in all_timers if any(k in section(p) for k in RELATIVE)]

print("1. the repo has timers that count from their own service")
# Four since 2026-11-10: model-policy.timer replaced the seven interval timers of the policy writers (each is a stage of its loop now).
check("at least four timers count from their own service", len(relative) >= 4, "%d of %d" % (len(relative), len(all_timers)))

print("2. each of them also counts from its own start")
bare = [p for p in relative if not section(p).get("OnActiveSec")]
check("no timer with OnUnitActiveSec/OnUnitInactiveSec lacks OnActiveSec (a restart mid-uptime would schedule nothing)", not bare, " ".join(bare))

print("3. a restart waits no longer than a boot")
late = []
for path in relative:
    sec = section(path)
    if not sec.get("OnActiveSec"):
        continue                                                      # (claim 2's)
    boot = min([seconds(v) for v in sec.get("OnBootSec", [])] or [DEFAULT])
    if min(seconds(v) for v in sec["OnActiveSec"]) > boot:
        late.append(path)
check("OnActiveSec= is no later than OnBootSec= (or 1min when there is none)", not late, " ".join(late))

print("4. the time-span reader agrees with systemd")
check("5min, 1h, 90s, 1h 30min, 30s, 2h, 45", [seconds(t) for t in ("5min", "1h", "90s", "1h 30min", "30s", "2h", "45")]
      == [300, 3600, 90, 5400, 30, 7200, 45])

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
