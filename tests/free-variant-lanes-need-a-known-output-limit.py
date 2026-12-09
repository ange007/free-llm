# -*- coding: utf-8 -*-
"""A `<lane>-free` variant admits only rows whose output limit is known; the base lanes keep every row.

Measured problem (2026-11-21, live gateway): a lane card's `outputTokens` is the guaranteed minimum over the lane's whole fallback chain and 0 when any
row's limit is unknown. Six of the seven external `<lane>-free` variants reported 0 because two tail rows (a dated snapshot whose catalogue row has no
`max_output`, and a model no provider publishes a limit for) stood in them, so an orchestrator that needs output >= 2048 refused the lanes. The variant is the
strict-free external lane: a row with no known output limit is not eligible for it (`eligibility.lane_pool`, via `capability_carry.output_limit`, the same
definition the card uses). Base lanes and orchestrator-facing lanes are untouched; no limit is copied across snapshots or lines.

Plain assertions, offline: `python3 tests/free-variant-lanes-need-a-known-output-limit.py`.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
_TMP = tempfile.TemporaryDirectory(prefix="free-output-limit-")      # removed on exit, pass or fail
WORK = _TMP.name
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import capability_carry  # noqa: E402
from modelplan import eligibility  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def row(ident, klass="free", **fields):
    out = {"provider": "acct-free", "id": ident, "_price_class": klass, "context": 131072}
    out.update(fields)
    return out


def ids(rows):
    return [m["id"] for m in rows]


ROWS = [row("known", max_output=8192), row("unknown"), row("zero", max_output=0), row("configured", max_tokens=4096),
        row("configured-nested", litellm_params={"max_completion_tokens": 2048}), row("priced-known", "priced", max_output=8192)]

print("1. the strict-free variant drops a free row with no known output limit")
free_pool = eligibility.lane_pool("code-free", ROWS, {})
check("the free row with a limit stays, the free rows without one go", "known" in ids(free_pool) and "unknown" not in ids(free_pool) and "zero" not in ids(free_pool), ids(free_pool))
check("a configured max_tokens (on the row or in its litellm_params) counts as known", {"configured", "configured-nested"} <= set(ids(free_pool)), ids(free_pool))
check("price still decides first: a known limit does not let a priced row in", "priced-known" not in ids(free_pool), ids(free_pool))

print("2. the base lane keeps both")
base_pool = eligibility.lane_pool("code", ROWS, {})
check("`code` keeps the rows with and without a limit", {"known", "unknown", "zero"} <= set(ids(base_pool)), ids(base_pool))

print("3. one definition for the card and the pool")
check("catalogue figure alone", capability_carry.output_limit(8192) == 8192)
check("unknown, zero, negative, bool and text are None", all(capability_carry.output_limit(v) is None for v in (None, 0, -1, True, "8192")))
check("a configured figure fills a missing catalogue figure", capability_carry.output_limit(None, {"max_tokens": 4096}) == 4096)
check("the smallest positive figure wins", capability_carry.output_limit(8192, {"max_tokens": 4096}, {"max_completion_tokens": 2048}) == 2048)

print("")
_TMP.cleanup()
if failed:
    print("FAILED: %d" % len(failed))
    sys.exit(1)
print("all checks passed")
