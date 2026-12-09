# -*- coding: utf-8 -*-
"""No hand-made day boundary outside `litellm/day_window.py`: the one place that knows where a provider's day starts and ends.

A reset, a pause or a "today" worked out where it is needed (a UTC midnight by `replace(hour=0)`, a `timedelta(days=1)` on a reset, an integer
division of an epoch by 86400, the host's local date, a fixed `+03`) is a second owner of the same decision, and it is wrong the day the clock
changes (Helsinki leaves summer time on 2026-10-25) or for a provider whose day is not the UTC one. Measured 2026-10-22: five readers, five
different ends of the same provider's day.

This reads every Python file of `litellm/` and `lib/` (the AST, so a comment or a docstring that talks about a boundary is not one) and counts,
per file, the constructs below. `day_window.py` is the owner and is not counted. Every other hit must be in ALLOWED with its reason; a count
that rises is a new hand-made boundary (ask `day_window`); a count that falls means the list is stale (lower it). `--list` prints the hits.

  midnight    `.replace(hour=...)`: a day boundary made by hand
  day-step    `timedelta(days=...)`: a calendar step on a date or an instant
  epoch-div   `// 86400` (or `// DAY`, `% 86400`): an epoch cut into days as if every day had 86400 seconds
  today       `date.today()`, `datetime.now(...).date()`, `strftime("%Y-%m-%d"...)`: a date key of "now" in the host's or the UTC calendar
  offset      `timezone(...)` with an offset, a `+03` / `UTC+3` / `AT TIME ZONE '+..'` in code (a string that is not a docstring)
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
OWNER = ("litellm/day_window.py", "litellm/day_calendar.py")      # the registry half and the zone arithmetic it is built on

# file -> {construct: (count, why it stays)}. A date label is not a boundary: these are dated notes, cadences and ages in whole days, where the
# date is a label written once and read back as a label, and no allowance renews on it.
ALLOWED = {
    "litellm/tool_probe.py": {"day-step": (1, "a retry backoff counted in whole days from the date a probe last refused: a label plus N, read back as a label")},
    "litellm/measured_rating.py": {"today": (1, "the age in whole days of a stored verdict date, against a retry window of days: a cadence, no allowance renews on it")},
    "litellm/model-context-bench": {"today": (2, "the age in whole days of a stored verdict date, and the same date handed to the candidate filter: a cadence")},
    "litellm/model-daily-cap": {"day-step": (10, "dates of the policy's own bookkeeping: a deny's probation, its re-check horizon, the evidence days a lift looks back over - "
                                                 "labels written once and compared as labels; the allowance boundary itself (the date a block or a pause ends) is day_window's")},
    "litellm/model-guard": {"day-step": (1, "the date a capability re-check falls due, 21 days after the verdict: a label written into the policy"),
                            "today": (4, "'written on' stamps in the comments of policy entries the guard writes: a note for a person, never read as a boundary")},
    "litellm/model-prune": {"today": (1, "the day label of the prune strikes state: a counter of days a model was seen failing, not an allowance")},
    "litellm/model-refusals": {"today": (1, "a 'written on' stamp in the comment of a policy entry")},
    "litellm/model-widen": {"today": (1, "the age in whole days of stored widen verdicts against RETRY_AFTER_DAYS: a cadence")},
    "litellm/modelplan/candidates.py": {"today": (1, "the same age in whole days of a stored verdict, for the planner's candidate filter: a cadence")},
    "litellm/modelplan/evidence.py": {"today": (2, "ages in whole days of the daily buckets of the reliability history (naive UTC `startTime` dates), weighted by a half-life: a statistic over past days, "
                                                  "not the boundary of any allowance")},
    "litellm/modelplan/writer.py": {"today": (1, "the 'since' stamp of a stepped-off subscription's stash: a label")},
    "litellm/openrouter-tools-declared": {"today": (1, "a 'written on' stamp in a generated file's header")},
    "litellm/plan_replay.py": {"today": (1, "the UTC date a replayed head change happened on, a key of the per-day count of a report: a label, no allowance renews on it")},
    "litellm/provider-apply": {"today": (7, "'written on' stamps in the comments of the policy lines the panel's changes write: a note for a person, never read as a boundary")},
    "litellm/quality-index-build": {"today": (1, "the date of an HTTP Last-Modified header of a downloaded catalogue, rewritten as a label")},
    "litellm/quota_state.py": {"today": (1, "the 'date' stamp of a learned allowance record (when it was learned, UTC): informational, the reset beside it is the epoch")},
}


def python_files():
    for folder in ("litellm", "lib"):
        for where, _dirs, names in sorted(os.walk(os.path.join(ROOT, folder))):
            for name in sorted(names):
                path = os.path.join(where, name)
                if name.endswith((".json", ".service", ".timer", ".tsv", ".md", ".pyc", ".txt")) or "__pycache__" in where or ".bak-" in name:   # `*.bak-*`: a local backup, gitignored (.gitignore), never shipped
                    continue
                with open(path, encoding="utf-8", errors="replace") as handle:
                    head = handle.read(200)
                if name.endswith(".py") or head.startswith("#!") and "python" in head.splitlines()[0]:
                    yield os.path.relpath(path, ROOT).replace(os.sep, "/"), path


def name_of(node):
    """The dotted tail of a call's function: `datetime.timedelta` -> `timedelta`."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                found.add(id(first.value))
    return found


OFFSET_TEXT = re.compile(r"UTC\s*[+-]\s*[1-9]|AT TIME ZONE\s+'[+-]?\d|(?<![\w:.-])[+-](0[1-9]|1[0-4]):?00\b")      # `+00:00` is UTC itself


def hits_of(tree):
    """`[(construct, line)]` of one parsed file."""
    skip = docstrings(tree)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = name_of(node.func)
            keys = {kw.arg for kw in node.keywords}
            if fn == "replace" and "hour" in keys:
                out.append(("midnight", node.lineno))
            elif fn == "timedelta" and ("days" in keys or (node.args and not keys)):
                out.append(("day-step", node.lineno))
            elif fn == "today" and name_of(getattr(node.func, "value", None)) in ("date", "datetime"):
                out.append(("today", node.lineno))
            elif fn == "date" and isinstance(getattr(node.func, "value", None), ast.Call) and name_of(node.func.value.func) == "now":
                out.append(("today", node.lineno))
            elif fn == "strftime" and node.args and isinstance(node.args[0], ast.Constant) and str(node.args[0].value).startswith("%Y-%m-%d") \
                    and "%H" not in str(node.args[0].value):
                out.append(("today", node.lineno))
            elif fn == "timezone" and node.args:
                out.append(("offset", node.lineno))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.FloorDiv, ast.Mod)):
            right = node.right
            if (isinstance(right, ast.Constant) and right.value in (86400, 86400.0)) or (isinstance(right, ast.Name) and right.id == "DAY"):
                out.append(("epoch-div", node.lineno))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip and OFFSET_TEXT.search(node.value):
            out.append(("offset", node.lineno))
    return out


def scan():
    counts, lines = {}, {}
    for rel, path in python_files():
        if rel in OWNER:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                source = handle.read()
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        rows = source.splitlines()
        for construct, line in hits_of(tree):
            counts.setdefault(rel, {}).setdefault(construct, 0)
            counts[rel][construct] += 1
            lines.setdefault((rel, construct), []).append("%d: %s" % (line, rows[line - 1].strip()[:150]))
    return counts, lines


def main():
    counts, lines = scan()
    if "--list" in sys.argv:
        for rel in sorted(counts):
            for construct in sorted(counts[rel]):
                print("%s  %s  %d" % (rel, construct, counts[rel][construct]))
                for line in lines[(rel, construct)]:
                    print("      " + line)
        return 0
    bad = []
    for rel in sorted(set(counts) | set(ALLOWED)):
        for construct in sorted(set(counts.get(rel, {})) | set(ALLOWED.get(rel, {}))):
            found = counts.get(rel, {}).get(construct, 0)
            allowed = ALLOWED.get(rel, {}).get(construct, (0, ""))[0]
            if found != allowed:
                bad.append("%s: %d `%s` hit(s), %d allowed%s" % (rel, found, construct, allowed,
                           " - a hand-made day boundary? ask day_window; if it is a label, allow it WITH a reason" if found > allowed
                           else " - the list is stale, lower it"))
                for line in lines.get((rel, construct), []):
                    bad.append("      " + line)
    for rel, kinds in ALLOWED.items():
        for construct, (count, why) in kinds.items():
            if len(why) < 30:
                bad.append("%s `%s`: an allowed hit needs a reason" % (rel, construct))
    if bad:
        print("\n".join(bad))
        print("FAILED: day-boundary-scan")
        return 1
    total = sum(sum(kinds.values()) for kinds in counts.values())
    print("day-boundary-scan: ok (%d allowed label(s) in %d file(s); day_window.py owns every boundary)" % (total, len(counts)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
