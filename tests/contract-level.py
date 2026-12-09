# -*- coding: utf-8 -*-
"""The contract has one level number and one table: docs/contract.md section 0 names the level and the `version` of every file in it.

Each producer's own constant must equal the table, and `release.toml` must carry the same level. Pure file reads, no host:
`python3 tests/contract-level.py`. (A doc that nobody compared with the code is how `usage.json` came to be called version 1 in the text and 2 in the
producer.)
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
failed = []


def check(name, ok, detail=""):
    print(("ok:   " if ok else "FAIL: ") + name + ("" if ok else "  " + detail))
    if not ok:
        failed.append(name)


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def table(text):
    """Section 0's rows -> {file: (version, [source path, ...])}; a source is a backticked path in the producer or consumer cell."""
    block = text.split("## 0. The contract level", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in block.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 4 and re.fullmatch(r"\d+", cells[1]):
            rows[cells[0].replace("`", "")] = (int(cells[1]), re.findall(r"`([\w./-]+/[\w./-]+)`", cells[2] + " " + cells[3]))
    return rows


# the constant each producer states, by path: the first number it writes after the name
CONSTANT = {
    "litellm/model-usage-json": r"^CONTRACT_VERSION = (\d+)",
    "litellm/model-guard": r'^        "version": (\d+),',
    "litellm/model-health": r"^VERSION = (\d+)",
    "litellm/model-watch": r"^REPORT_VERSION = (\d+)",
}

doc = read("docs/contract.md")
rows = table(doc)
check("the table names every file of the contract with its version",
      {k: v[0] for k, v in rows.items()} == {"usage.json": 2, "guard.json": 1, "health.json": 2, "model-watch report": 2},
      str({k: v[0] for k, v in rows.items()}))

checked = 0
for name, (version, sources) in rows.items():
    check("%s has exactly one producer in the table" % name, len(sources) == 1, str(sources))
    for path in sources:
        found = re.findall(CONSTANT.get(path, r"^\Z"), read(path), re.M)
        check("%s: %s states version %d" % (name, path, version), bool(found) and int(found[0]) == version,
              "states %s" % (found[:1] or "no constant"))
        checked += 1
check("every row was checked against a producer", checked == 4, str(checked))

level = int(re.search(r"^contract\s*=\s*(\d+)", read("release.toml"), re.M).group(1))
check("release.toml `contract` is the level section 0 states", re.search(r"\*\*level %d\*\*" % level, doc) is not None, "level %d" % level)
check("the table's heading names the same level", re.search(r"^\| level %d \|" % level, doc, re.M) is not None)
check("no copy of the document still calls usage.json version 1", not re.search(r"version 1\*\* for `usage\.json`", doc))
check("section 2 names the fields version 2 renamed", "lane_on" in doc and "auto_routed" in doc)

print("\n%s" % ("%d failed" % len(failed) if failed else "all passed"))
sys.exit(1 if failed else 0)
