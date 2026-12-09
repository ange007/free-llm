# -*- coding: utf-8 -*-
"""The opt-in lane `vision` (P4-3): only models whose catalogue row states image input stand in it; it exists only where the policy has `tiers: vision`; a group of
the same name that the operator wrote is never overwritten.

Plain assertions, offline: `python3 tests/vision-lane-admits-only-image-models.py`.
"""
import atexit
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="vision-lane-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import lane_roles  # noqa: E402
from modelplan import eligibility, preview  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def row(ident, modalities="absent", klass="free"):
    out = {"provider": "acct-free", "id": ident, "_price_class": klass, "max_output": 4096, "context": 131072}
    if modalities != "absent":
        out["input_modalities"] = modalities
    return out


def ids(rows):
    return [m["id"] for m in rows]


ROWS = [row("sees", ["text", "image"]), row("blind", ["text"]), row("unknown"), row("odd", "image"), row("empty", []), row("upper", ["Text", "IMAGE"]),
        row("sees-priced", ["image"], "priced")]

print("1. only rows that state image input")
pool = eligibility.lane_pool("vision", ROWS, {})
check("image-stating rows stand, in either case", {"sees", "upper", "sees-priced"} <= set(ids(pool)), ids(pool))
check("a row that states text only is out", "blind" not in ids(pool))
check("unknown modalities (absent, empty, not a list) are refused: fail-closed", not ({"unknown", "odd", "empty"} & set(ids(pool))), ids(pool))
check("`eligible`'s deny check says why", "image" in eligibility.denied(dict(ROWS[1]), "vision", {}) and eligibility.denied(dict(ROWS[0]), "vision", {}) != eligibility.denied(dict(ROWS[1]), "vision", {}))
check("a lane that does not need an image is untouched", ids(eligibility.lane_pool("code", ROWS, {})) == ids(ROWS))

print("2. the role")
spec = lane_roles.role_of("vision", {})
check("loop, tools, paid tail, no rooms, no client, external, needs_image, prefer_vision",
      (spec["shape"], spec["tools"], spec["paid"], spec["rooms"], spec["client"], spec["external"], spec["needs_image"], spec["prefer_vision"])
      == ("loop", True, "tail", False, "no", True, True, True), spec)
check("BASE says needs_image False", lane_roles.BASE["needs_image"] is False and lane_roles.role_of("code", {})["needs_image"] is False)
legacy = {"paid_fallback_only": ["review"], "require_tool_calls": ["code"], "smart_first_tiers": ["code"]}
check("a legacy policy (`paid_fallback_only` without `paid_tiers`) says nothing about it: paid stays `tail`, not `any`",
      lane_roles.role_of("vision", legacy)["paid"] == "tail" and lane_roles.role_of("code", {"paid_fallback_only": ["review"]})["paid"] == "any"
      and lane_roles.role_of("vision", legacy)["tools"] is True and "vision" in lane_roles.AFTER_LEGACY)
check("no room may run on it", not lane_roles.room_may_run(spec) and "vision" not in lane_roles.loop_lanes({}))
check("a client key never lists it", "vision" not in lane_roles.client_lanes({}))

print("3. `vision-free` derives and holds only free rows with an image")
free = lane_roles.role_of("vision-free", {})
check("derived: strict_free, paid no, no rooms, not external, needs_image kept", (free["strict_free"], free["paid"], free["rooms"], free["external"], free["needs_image"])
      == (True, "no", False, False, True), free)
check("it is in the table, after `vision`", "vision-free" in lane_roles.table({}) and lane_roles.variant_base("vision-free", {}) == "vision")
fpool = eligibility.lane_pool("vision-free", ROWS, {})
check("only free rows with image input", set(ids(fpool)) == {"sees", "upper"}, ids(fpool))

print("4. no `tiers: vision`, no group")
tiers = {"code": {"want": "quality"}}
lane_roles.variant_tiers({"tiers": tiers}, tiers)
check("a ROLES row alone makes no tier (the planner plans a lane per tier)", "vision" not in tiers and "vision-free" not in tiers, sorted(tiers))
tiers = {"code": {"want": "quality"}, "vision": {"want": "quality"}}
lane_roles.variant_tiers({"tiers": tiers}, tiers)
check("with the tier, the variant takes it", "vision-free" in tiers)

print("5. an operator group named `vision` is refused and kept")
own = {"model_list": [{"model_name": "vision", "litellm_params": {"model": "vendor/model-x"}}, {"model_name": "code", "litellm_params": {"model": "a/b"}}]}
before = repr(own)
said = preview.foreign_group("vision", own)
check("refused, with a sentence that names the lane and the way out", "vision" in said and "did not write" in said and "Rename or remove" in said, said)
check("the operator's config is not touched", repr(own) == before)
ours = {"model_list": [{"model_name": "vision", "litellm_params": {"model": "a/b"}, "model_info": {"client": "no", "price_class": "free"}},
                       {"model_name": "vision-fb1", "litellm_params": {"model": "a/c"}, "model_info": {"client": "no", "price_class": "free"}}]}
check("a group the planner wrote (every row stamped) is its own to rewrite", preview.foreign_group("vision", ours) == "")
check("one hand-written row among them keeps the lane refused", preview.foreign_group("vision", {"model_list": ours["model_list"] + [{"model_name": "vision-fb2"}]}) != "")
check("no group at all: nothing to refuse", preview.foreign_group("vision", {"model_list": []}) == "" and preview.foreign_group("vision", None) == "")

print("6. the literal POOLS are unchanged")
check("POOLS literal", lane_roles.POOLS == {
    "work": ("reasoning", "code", "plan", "review"), "start": ("code",), "escalation": ("strong",), "resolver": ("reasoning",), "presiding": ("lead",),
    "review": ("lead", "strong", "reasoning", "review", "plan", "code", "review-static"), "static_review": ("review-static", "review", "reasoning"),
    "paid_rung": ("plan-paid",), "last_resort": ("last-chance",)})

print()
if failed:
    print("FAILED: %d" % len(failed))
    sys.exit(1)
print("all ok")
