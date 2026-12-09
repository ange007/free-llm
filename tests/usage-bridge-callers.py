# -*- coding: utf-8 -*-
"""usage.json `room_share.bridge` counts the host's own service callers (`SERVICE_CALLERS`), and nothing is assumed when it is not set.

The count used to be a fixed alias pattern of one private product. Now the aliases a host lists as its service class are the `bridge` bucket, apart from
`other`; with no `SERVICE_CALLERS` the bucket is 0. The patterns come from hooks.env and end up in a statement run through a shell, so a value that
is not plainly a pattern must be dropped, never spelled into the SQL.

`python3 tests/usage-bridge-callers.py`. `model-usage-json` runs on import, so its own functions are taken out of it. The condition it builds is evaluated by
a real SQL engine (sqlite3, in memory) over a table of aliases; only the Postgres spend log is replaced.
"""
import ast
import os
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="tmp-usage-bridge-")
os.environ["FREE_LLM_ETC"] = SCRATCH                         # an empty etc: no hooks.env unless a check writes one
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.pop("SERVICE_CALLERS", None)

import callers                                               # noqa: E402

path = os.path.join(ROOT, "litellm", "model-usage-json")
tree = ast.parse(open(path, encoding="utf-8").read())
WANTED = ("like_of", "room_share_sql", "bridge_patterns")
keep = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in WANTED)
        or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in ("ALIAS", "LIKE_ESCAPE") for t in n.targets))]
space = {}
exec(compile(ast.Module(keep, []), path, "exec"), space)     # noqa: S102 - the repository's own functions, nothing else of the script
like_of, room_share_sql, bridge_patterns = space["like_of"], space["room_share_sql"], space["bridge_patterns"]

ALIASES = ["room-ab12cd34-t1", "svc-chat-42", "svc-chat-7", "svcXchat-1", "client-ide", "litellm-internal-health-check", "sched_nightly", "schedXnightly"]


def counted(condition):
    """The aliases the SQL condition fits, evaluated by sqlite over one row per alias (`alias` stands for the spend-log column)."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE log (alias TEXT)")
    db.executemany("INSERT INTO log VALUES (?)", [(a,) for a in ALIASES])
    found = [row[0] for row in db.execute("SELECT alias FROM log WHERE " + condition)]
    assert db.execute("SELECT count(*) FROM log").fetchone()[0] == len(ALIASES), "the table must be intact"
    return found


def check(claim, ok, detail=""):
    print("  %-100s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


def with_setting(value):
    os.environ["SERVICE_CALLERS"] = value
    callers.reset()


try:
    print("usage.json room_share.bridge")
    check("a host that sets no SERVICE_CALLERS has no bridge pattern", bridge_patterns() == ())
    check("... and the condition fits no alias, so `bridge` counts 0", counted(like_of(bridge_patterns(), "alias")) == [])
    check("... and its statement carries no alias pattern but the room one", room_share_sql(bridge_patterns()).count("LIKE") == 2)

    with_setting("svc-chat-*, sched_nightly")
    patterns = bridge_patterns()
    check("SERVICE_CALLERS from the environment gives the patterns, split on commas and white space", patterns == ("svc-chat-*", "sched_nightly"), str(patterns))
    check("the aliases that fit a pattern are counted as bridge, and only those",
          counted(like_of(patterns, "alias")) == ["svc-chat-42", "svc-chat-7", "sched_nightly"], str(counted(like_of(patterns, "alias"))))
    check("a `_` in a pattern is a literal underscore, not a wildcard", "schedXnightly" not in counted(like_of(patterns, "alias")))
    check("`?` fits exactly one character, as in a shell", counted(like_of(["svc?chat-1"], "alias")) == ["svcXchat-1"])
    check("a bridge alias is not left in `other`: the statement excludes the same condition from it", room_share_sql(patterns).count("NOT (") == 1)
    check("the statement still takes the window's hours with `%`, and a pattern's `*` survives it",
          "interval '24 hours'" in room_share_sql(patterns) % 24 and "svc-chat-%'" in room_share_sql(patterns) % 24)

    os.environ.pop("SERVICE_CALLERS")
    with open(os.path.join(SCRATCH, "hooks.env"), "w", encoding="utf-8") as handle:
        handle.write("# the host's file\nSERVICE_CALLERS=svc-chat-*\n")
    callers.reset()
    check("hooks.env gives the same setting when the environment does not", bridge_patterns() == ("svc-chat-*",), str(bridge_patterns()))

    print("a value that is not plainly a pattern is never spelled into the SQL")
    clean = room_share_sql([])
    for evil in ("x'||(SELECT 1)||'", "*' OR '1'='1", "a';DROP-TABLE-log;--", "$(id)", "`id`", "svc-\\", "svc-[0-9]", "ü*", 'q"q'):
        check("dropped, the statement is the one with no setting: %s" % evil, room_share_sql([evil, ""]) == clean and like_of([evil], "alias") == "FALSE")
    check("a dropped value among good ones leaves the good ones",
          counted(like_of(["x'; DROP TABLE log; --", "svc-chat-7"], "alias")) == ["svc-chat-7"])
    print("all checks passed")
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)
