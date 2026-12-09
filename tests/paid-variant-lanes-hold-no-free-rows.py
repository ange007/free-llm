# -*- coding: utf-8 -*-
"""A `<lane>-paid` variant (opt-in: policy `paid_variants`) holds no free row; without the opt-in there is none, and `plan-paid` is as it was.

Plain assertions, offline: `python3 tests/paid-variant-lanes-hold-no-free-rows.py`.
"""
import atexit
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="paid-variant-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import lane_roles  # noqa: E402
from modelplan import eligibility  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def row(provider, ident, klass):
    return {"provider": provider, "id": ident, "_price_class": klass}


def paid_variants(pol):
    return [lane for lane in lane_roles.table(pol) if lane.endswith("-paid") and lane != "plan-paid"]


ROWS = [row("acct-free", "a", "free"), row("acct-free", "b", "unknown"), row("acct-paid", "c", "free"), row("acct-paid", "d", "priced"),
        row("acct-paid", "e", "included")]
OPT = {"paid_variants": ["code", "review"], "paid": {"acct-paid": True}}

print("1. opt-in only")
check("absent without the key", paid_variants({}) == [], paid_variants({}))
check("only the lanes named, and only external ones", paid_variants(OPT) == ["code-paid", "review-paid"]
      and paid_variants({"paid_variants": ["lead", "nonsense", 3, "last-chance"]}) == [])
check("a policy key that is not a list names none", paid_variants({"paid_variants": "code"}) == [])
legacy = {"paid_tiers": ["code", "review"], "paid_fallback_only": ["review"], "require_tool_calls": ["code"], "smart_first_tiers": ["code"], "volume_reserve": {"tiers": ["code"]}}
check("legacy keys do not create a variant", paid_variants(legacy) == [], paid_variants(legacy))
check("...and do not alter one", lane_roles.role_of("code-paid", dict(legacy, paid_variants=["code"])) == lane_roles.role_of("code-paid", {"paid_variants": ["code"]}))
named = {"paid_tiers": ["code-paid"], "paid_fallback_only": ["code-paid"], "require_tool_calls": ["code-paid"]}
check("a legacy list that names `code-paid` without the opt-in is a plain row, not the variant",
      lane_roles.role_of("code-paid", named)["paid"] != "only" and lane_roles.role_of("code-paid", named)["paid_by_design"] is False)
check("...and with the opt-in the variant ignores that list", lane_roles.role_of("code-paid", dict(named, paid_variants=["code"])) == lane_roles.role_of("code-paid", {"paid_variants": ["code"]}))
check("`plan-paid` is unchanged, with or without `paid_variants: [plan]`", lane_roles.role_of("plan-paid", {}) == lane_roles.role_of("plan-paid", {"paid_variants": ["plan"]})
      and lane_roles.role_of("plan-paid", {})["paid"] == "any")
check("`lead` and `last-chance` are unchanged", lane_roles.role_of("lead", OPT) == lane_roles.role_of("lead", {}) and lane_roles.role_of("last-chance", OPT) == lane_roles.role_of("last-chance", {}))

print("2. the variant holds no free row")
spec = lane_roles.role_of("code-paid", OPT)
check("paid only, paid by design, no rooms, no client, not external", (spec["paid"], spec["paid_by_design"], spec["rooms"], spec["client"], spec["external"], spec["strict_free"])
      == ("only", True, False, "no", False, False), str(spec))
pool = eligibility.lane_pool("code-paid", ROWS, OPT)
check("no free row in `code-paid`: not a free account's, not a paid account's free-class one", [m["id"] for m in pool] == ["b", "d", "e"] and all(m["_price_class"] != "free" for m in pool),
      [m["id"] for m in pool])
check("the base lane `code` still draws on the free rows", {"a", "c"} <= {m["id"] for m in eligibility.lane_pool("code", ROWS, OPT)})
check("`paid: only` may be written in `roles:`, and a typo may not", lane_roles.role_of("fast", {"roles": {"fast": {"paid": "only"}}})["paid"] == "only"
      and lane_roles.role_of("fast", {"roles": {"fast": {"paid": "yes"}}})["paid"] == "no")
view = lane_roles.pools(OPT)
check("the variant is in the paid pools of the published view and not in the client or loop pools",
      "code-paid" in view["paid"] and "code-paid" in view["paid_by_design"] and "code-paid" not in view["client"] and "code-paid" not in view["loop"])
check("`lanes_where(pol, paid, tail)` still names the base lanes only", lane_roles.lanes_where(OPT, "paid", "tail") == lane_roles.lanes_where({}, "paid", "tail"))
check("`apart_from` of a paid variant points at a paid counterpart where one exists",
      lane_roles.role_of("review-paid", {"paid_variants": ["review", "strong"]})["apart_from"] == ("strong-paid",) and lane_roles.role_of("review-paid", OPT)["apart_from"] == ("strong",))
tiers = {"code": {"want": "speed"}, "review": {"want": "quality"}}
lane_roles.variant_tiers(OPT, tiers)
check("the planner gives it the base lane's tier", tiers["code-paid"] == tiers["code"] and tiers["review-paid"] == tiers["review"] and "plan-paid" not in tiers)

print()
print(("%d failed: %s" % (len(failed), "; ".join(failed))) if failed else "all passed")
sys.exit(1 if failed else 0)
