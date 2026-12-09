# -*- coding: utf-8 -*-
"""A `<lane>-free` variant drops a row whose context window is unknown or under the policy's floor; the base lanes keep every row.

Measured problem (2026-11-21, live gateway): after rows with no output limit left the `<lane>-free` variants, four of the six still reported `contextTokens` 6000
(a small-window row at the tail) and an external orchestrator that needs a window of 8192 refused them. A card's `contextTokens` is the minimum over the lane's
whole chain and 0 when one row's window is unknown. The variant therefore keeps only rows whose effective window (`capability_carry.context_limit`: the catalogue
`context` min'd with a configured `max_input_tokens` box, the figure the card uses) is known and at least the policy's `free_variant_min_context` (default 8192).
Base lanes, orchestrator-only lanes and non-strict roles are untouched.

Plain assertions, offline: `python3 tests/free-variant-lanes-need-a-known-context.py`.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
_TMP = tempfile.TemporaryDirectory(prefix="free-context-floor-")      # removed on exit, pass or fail
WORK = _TMP.name
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import capability_carry  # noqa: E402
from modelplan import eligibility, limits  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def row(ident, **fields):
    out = {"provider": "acct-free", "id": ident, "_price_class": "free", "max_output": 8192}
    out.update(fields)
    return out


def ids(rows):
    return [m["id"] for m in rows]


ROWS = [row("big", context=131072), row("small", context=6000), row("edge", context=8192), row("unknown"), row("zero", context=0),
        row("boxed", context=131072, model_info={"max_input_tokens": 6000}), row("boxed-ok", context=131072, max_input_tokens=65536)]

print("1. the floor (default 8192)")
check("the default is 8192", limits.free_variant_min_context({}) == 8192 and limits.free_variant_min_context(None) == 8192)
pool = eligibility.lane_pool("code-free", ROWS, {})
check("a 6000 row goes, a 131072 row and an exact-floor row stay", "small" not in ids(pool) and {"big", "edge"} <= set(ids(pool)), ids(pool))
check("a configured box under the floor drops a row with a big catalogue window; a box over it keeps it", "boxed" not in ids(pool) and "boxed-ok" in ids(pool), ids(pool))
check("unknown context (absent or zero) is dropped", "unknown" not in ids(pool) and "zero" not in ids(pool), ids(pool))

print("2. the policy overrides the floor")
raised = eligibility.lane_pool("code-free", ROWS, {"free_variant_min_context": 100000})
check("a higher floor drops the exact-floor row", set(ids(raised)) == {"big"}, ids(raised))
lowered = eligibility.lane_pool("code-free", ROWS, {"free_variant_min_context": 4096})
check("a lower floor keeps the 6000 rows", {"small", "boxed"} <= set(ids(lowered)) and "unknown" not in ids(lowered), ids(lowered))

print("3. the base lane keeps every row")
base = eligibility.lane_pool("code", ROWS, {})
check("`code` keeps small, unknown and boxed rows", {"small", "unknown", "zero", "boxed"} <= set(ids(base)), ids(base))

print("4. the box the writer settles later counts")
capped = {"provider_request_cap": {"acct-free": 6000}}
cpool = eligibility.lane_pool("code-free", ROWS, capped)
check("a provider's per-request cap makes the box 6000 though the catalogue window is large: dropped from the variant", ids(cpool) == [], ids(cpool))
check("the base lane keeps those rows", {"big", "edge", "small"} <= set(ids(eligibility.lane_pool("code", ROWS, capped))))
check("the effective window is the cap", eligibility.effective_window(ROWS[0], capped) == 6000, eligibility.effective_window(ROWS[0], capped))
by_model = {"model_request_cap": {"small-window": 6000}}
mpool = eligibility.lane_pool("code-free", [row("small-window-9b", context=131072), row("wide", context=131072)], by_model)
check("a per-model cap drops only that model", ids(mpool) == ["wide"], ids(mpool))
check("a cap over the floor keeps the row", ids(eligibility.lane_pool("code-free", [row("a", context=131072)], {"provider_request_cap": {"acct-free": 70000}})) == ["a"])
check("a policy floor under the cap keeps the capped row", ids(eligibility.lane_pool("code-free", [row("a", context=131072)], dict(capped, free_variant_min_context=4096))) == ["a"])

import provider_map  # noqa: E402
from modelplan import local  # noqa: E402
local_entries = provider_map.local_entries()
window = local.local_row_window(local_entries[0]) if local_entries else None
if window:
    prov = str(local_entries[0]["id"])
    lrow = row("local-model", provider=prov, context=262144)
    check("a local runtime's window (num_ctx less the reserve) is the box: %d" % window, eligibility.effective_window(lrow, {}) == window, eligibility.effective_window(lrow, {}))
    check("a local row under the floor is out of the variant and in the base lane", ("local-model" in ids(eligibility.lane_pool("code-free", [lrow], {}))) == (window >= 8192)
          and "local-model" in ids(eligibility.lane_pool("code", [lrow], {})))

print("5. one definition for the card and the pool")
check("catalogue window alone", capability_carry.context_limit(131072) == 131072)
check("unknown, zero, negative, bool and text are None", all(capability_carry.context_limit(v) is None for v in (None, 0, -1, True, "8192")))
check("the smallest positive figure wins", capability_carry.context_limit(131072, None, 6000, 65536) == 6000)

print("")
_TMP.cleanup()
if failed:
    print("FAILED: %d" % len(failed))
    sys.exit(1)
print("all checks passed")
