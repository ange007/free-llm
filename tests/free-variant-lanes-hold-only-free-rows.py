# -*- coding: utf-8 -*-
"""A `<lane>-free` variant holds only rows whose price class is `free`; the base lanes stay exactly as they were.

Measured problem (docs/orchestration/01-free-llm.md, 1): the `paid: no` filter of `eligibility.lane_pool` removes only the rows of PAID accounts
(`quota.row_paid`), so a row of an account that is not paid, whose class is `unknown` or `priced`, stands in a lane that says `paid: no`. A lane an
external agent's key calls must be free for certain, so the variant (`lane_roles`, P3-2) keeps ONLY class `free`.

Plain assertions, offline: `python3 tests/free-variant-lanes-hold-only-free-rows.py`.
"""
import atexit
import copy
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="free-variant-")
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
    return {"provider": provider, "id": ident, "_price_class": klass, "max_output": 4096, "context": 131072}


ROWS = [row("acct-free", "a", "free"), row("acct-free", "b", "unknown"), row("acct-free", "c", "priced"), row("acct-free", "d", "included"),
        row("acct-paid", "e", "free"), row("acct-paid", "f", "priced")]
BASE_NO_PAID = {"roles": {"code": {"paid": "no"}}, "paid": {"acct-paid": True}}


def ids(rows):
    return [m["id"] for m in rows]


print("1. the lane keeps only class free")
base_pool = eligibility.lane_pool("code", ROWS, BASE_NO_PAID)
free_pool = eligibility.lane_pool("code-free", ROWS, BASE_NO_PAID)
check("today's `paid: no` filter keeps an unknown and a priced row of an account that is not paid (the measured gap)", {"b", "c", "d"} <= set(ids(base_pool)), ids(base_pool))
check("`code-free` holds the free rows and nothing else, whatever the account", ids(free_pool) == ["a", "e"], ids(free_pool))
anyp = {"roles": {"code": {"paid": "any"}}, "paid": {"acct-paid": True}}
check("a policy that gives the base `paid: any` does not reach the variant", ids(eligibility.lane_pool("code-free", ROWS, anyp)) == ["a", "e"]
      and lane_roles.role_of("code-free", anyp)["paid"] == "no")
legacy = {"paid_tiers": ["code"], "paid_fallback_only": ["review"], "paid": {"acct-paid": True}}
check("a legacy paid list does not alter the variant", lane_roles.role_of("code-free", legacy)["paid"] == "no" and lane_roles.role_of("review-free", legacy)["paid"] == "no")

print("2. what the variant is")
spec = lane_roles.role_of("review-free", {})
check("the base role plus strict_free, no rooms, paid no", (spec["strict_free"], spec["rooms"], spec["paid"], spec["shape"], spec["floor_q"], spec["category"])
      == (True, False, "no", "loop", 0.5, "overall"), str(spec))
check("a variant is not itself external, and a base lane is not strict_free", spec["external"] is False and lane_roles.role_of("review", {})["strict_free"] is False)
check("a client key's lanes (`client_lanes`) are the base lanes only, as before", not any(lane.endswith(("-free", "-paid")) for lane in lane_roles.client_lanes({"paid_variants": ["code"]}) if lane not in lane_roles.ROLES))
check("`apart_from` is translated to the variant's counterpart, never extended", spec["apart_from"] == ("strong-free",), spec["apart_from"])
off_strong = {"roles": {"strong-free": {"disabled": True}}}
check("...and stays the base lane's name where the counterpart does not exist", lane_roles.role_of("review-free", off_strong)["apart_from"] == ("strong",))
only_code = {"roles": {"code-free": {"disabled": True}}}
check("the opt-out `roles: {code-free: {disabled: true}}` removes the variant, and only that one",
      "code-free" not in lane_roles.table(only_code) and "review-free" in lane_roles.table(only_code))
explicit = lane_roles.role_of("code-free", {"roles": {"code-free": {"strict_free": False, "paid": "any", "rooms": True}}})
check("an explicit `roles:` entry of the same name wins field by field",
      (explicit["strict_free"], explicit["paid"], explicit["rooms"]) == (False, "any", True), str(explicit))
check("a row of the same name in ROLES is never derived over", lane_roles.role_of("plan-paid", {"paid_variants": ["plan"]})["paid"] == "any"
      and lane_roles.role_of("plan-paid", {"paid_variants": ["plan"]})["paid_by_design"] is True and lane_roles.role_of("plan-paid", {})["strict_free"] is False)
check("every external lane has one in the table, after the shipped roles", all(lane + "-free" in lane_roles.table({}) for lane in lane_roles.external_lanes({}))
      and list(lane_roles.table({}))[:len(lane_roles.ROLES)] == list(lane_roles.ROLES))
check("no room may call a variant: it is not a loop lane of rooms", not any(lane.endswith("-free") for lane in lane_roles.loop_lanes({})))

print("3. the planner gives the variant its base lane's tier")
tiers = {"code": {"want": "speed", "request_tokens": 40000, "min_quality": 30}, "review": {"want": "quality"}, "plan-free": {"want": "own"}, "odd": {"want": "x"}}
added = lane_roles.variant_tiers({}, tiers)
check("a copy of the tier (`want`, `request_tokens`, `min_quality`)", tiers["code-free"] == tiers["code"] and tiers["code-free"] is not tiers["code"], str(tiers.get("code-free")))
check("a tier the policy wrote for the variant is kept; a lane without a base tier gets none", tiers["plan-free"] == {"want": "own"} and "plan-free" not in added
      and "reasoning-free" not in tiers and "odd-free" not in tiers)

print("4. base lanes are identical")
POLICIES = [{}, BASE_NO_PAID, anyp, legacy, {"require_tool_calls": ["code", "strong"], "smart_first_tiers": ["plan"], "volume_reserve": {"tiers": ["review"]}},
            {"roles": {"code-free": {"disabled": True}, "review": {"floor_q": 0.3}}, "paid_variants": ["code", "review"]}]
NEW_FIELDS = ("external", "strict_free")
for number, pol in enumerate(POLICIES):
    # what a base lane's role was before the variants: BASE and ROLES without the two new fields, the legacy rules and the roles block laid over as they were
    before = {}
    for lane in lane_roles.ROLES:
        out = {k: v for k, v in lane_roles.BASE.items() if k not in NEW_FIELDS}
        out.update({k: v for k, v in lane_roles.ROLES[lane].items() if k not in NEW_FIELDS})
        for field, rule in (lane_roles._legacy(pol).items() if lane not in lane_roles.AFTER_LEGACY else ()):
            out[field] = rule(lane, out[field])
        out.update({k: v for k, v in lane_roles.own_roles(pol).get(lane, {}).items() if k not in NEW_FIELDS})
        before[lane] = out
    tab = lane_roles.table(pol)
    now = {lane: {k: v for k, v in tab[lane].items() if k not in NEW_FIELDS} for lane in lane_roles.ROLES}
    check("policy %d: every base lane's role is what it was" % number, now == before, [lane for lane in before if now.get(lane) != before[lane]])
before_rows = copy.deepcopy(ROWS)
eligibility.lane_pool("code-free", ROWS, BASE_NO_PAID)
check("the pool of a base lane is not changed by asking for the variant's", ROWS == before_rows and ids(eligibility.lane_pool("code", ROWS, BASE_NO_PAID)) == ids(base_pool))

POOLS = {
    "work": ("reasoning", "code", "plan", "review"),
    "start": ("code",),
    "escalation": ("strong",),
    "resolver": ("reasoning",),
    "presiding": ("lead",),
    "review": ("lead", "strong", "reasoning", "review", "plan", "code", "review-static"),
    "static_review": ("review-static", "review", "reasoning"),
    "paid_rung": ("plan-paid",),
    "last_resort": ("last-chance",),
}
check("the POOLS literal is unchanged", lane_roles.POOLS == POOLS, lane_roles.POOLS)
check("no variant is in any literal pool", all(not lane.endswith(("-free", "-paid")) for lanes in lane_roles.POOLS.values() for lane in lanes
                                                              if lane not in lane_roles.ROLES))

print()
print(("%d failed: %s" % (len(failed), "; ".join(failed))) if failed else "all passed")
sys.exit(1 if failed else 0)
