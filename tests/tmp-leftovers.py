# -*- coding: utf-8 -*-
"""Every test of `tests/*.py` leaves /tmp exactly as it found it.

Rule 12: a test builds its fixtures in a temporary directory and deletes them, pass or fail. This guard
measures that instead of trusting it. Each test is run on its own, from the repository root, with a
listing of /tmp taken before and after: a name that appears during the run is the test's own leftover,
whether it exited 0 or not, because the fixtures do not become more disposable after a green exit.

    python3 tests/tmp-leftovers.py              the whole suite (this file excepted)
    python3 tests/tmp-leftovers.py bench-key    a subset, by name or prefix

It exits non-zero when a test leaves an entry behind or exits non-zero itself, and it names every
offender with the entries it left, beside the exit code and the wall time of every test it ran. The
three tests that need Python 3.11 (`tomllib`) print `skip:` and exit 0 on 3.10; nothing else is
expected to skip, and a skip is not a leftover. It leaves nothing of its own behind: it runs tests and
lists a directory, and writes nothing anywhere.

What it catches and what it does not: a name a test creates - a `mkdtemp` it never removes, a fixed
`/tmp` path it opens - is a leftover on a clean /tmp (as in CI). A fixed path that already exists when
the run starts and the test only rewrites is seen as a mtime change, not a new name, and so passes here;
on this host that is the audit's `ta-test`, which predates the guard. The attribution is the owner plus
an mtime inside the run, so a session working in /tmp at the same time is not blamed for this one.

The run subtracts the prints of the tests themselves, so the whole pass is slower than the suite alone
(about a minute); the per-test half of it is the same run CI does in its loop.
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = "/tmp"
TIMEOUT = 180
# The child is spawned after `started` and reaped before `finished`, so every entry it creates carries
# an mtime inside (started, finished). But /tmp mtimes are wall clock, and the wall clock can step:
# measured on this host, a step of 0.21 s put a genuine leftover's mtime 0.07 s before its run's start
# (tests/day-pace, red run 2026-11-29), and the tight bound attributed it to nobody. The lower bound
# therefore absorbs such a step (0.5 s); the upper bound stays tight, because a name born after the run
# finished is another session's, not the test's.
STEP = 0.5
EPS = 0.005


def listing():
    """Every name in /tmp, with its mtime and owner: the state a test is judged against."""
    names = {}
    for name in os.listdir(TMP):
        try:
            st = os.lstat(os.path.join(TMP, name))
        except OSError:                       # a name that vanished between the two calls is nobody's
            continue
        names[name] = (st.st_mtime, st.st_uid)
    return names


def targets(wanted):
    """The test files to run: plain Python scripts of tests/, this file excluded, by name or prefix."""
    self_name = os.path.basename(__file__)
    return sorted(f for f in os.listdir(HERE)
                  if f.endswith(".py") and f != self_name and os.path.isfile(os.path.join(HERE, f))
                  and (not wanted or any(f.startswith(w) for w in wanted)))


def main():
    wanted = set(sys.argv[1:])
    files = targets(wanted)
    if not files:
        print("no test matches %s" % sorted(wanted)); return 2
    mine = os.getuid()
    guilty, crashed = {}, []
    t0 = time.monotonic()
    for name in files:
        where = os.path.join(HERE, name)
        before, started, began = listing(), time.time(), time.monotonic()
        try:
            ran = subprocess.run([sys.executable, where], cwd=ROOT,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, timeout=TIMEOUT)
            rc, out = ran.returncode, ran.stdout or ""
        except subprocess.TimeoutExpired as expired:
            rc, out = 124, "timed out after %ss\n%s" % (TIMEOUT, expired.stdout or "")
        finished, wall = time.time(), time.monotonic() - began
        after = listing()
        fresh = [n for n in after if n not in before]
        gone = [n for n in before if n not in after]
        # A leftover is a name the run created: absent before, present after, owned by this user, with
        # an mtime inside the run (the lower bound absorbs a wall-clock step; the upper one is tight).
        leftovers = [n for n in fresh
                     if after[n][1] == mine and after[n][0] >= started - STEP and after[n][0] <= finished + EPS]
        leftovers = sorted(leftovers)
        print("%-56s rc=%-3d %6.2fs  new=%d gone=%d%s" % (
            "tests/" + name, rc, wall, len(fresh), len(gone),
            "  <- " + ", ".join(leftovers) if leftovers else ""), flush=True)
        if leftovers:
            guilty[name] = leftovers
        if rc != 0:
            crashed.append((name, rc, (out or "").splitlines()[-3:]))
    print("%d test(s) run in %.1fs, %d left a /tmp entry, %d exited non-zero" % (
        len(files), time.monotonic() - t0, len(guilty), len(crashed)))
    for name, entries in sorted(guilty.items()):
        print("  OFFENDER tests/%s: left %d entr%s: %s" % (
            name, len(entries), "y" if len(entries) == 1 else "ies", ", ".join(sorted(entries))))
    for name, rc, tail in crashed:
        print("  FAILED  tests/%s: rc=%d, its last lines:" % (name, rc))
        for line in tail:
            print("    | %s" % line)
    return 1 if guilty or crashed else 0


if __name__ == "__main__":
    raise SystemExit(main())