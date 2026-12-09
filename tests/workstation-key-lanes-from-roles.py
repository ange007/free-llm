# -*- coding: utf-8 -*-
"""`workstation-key` builds its list of lanes from the roles (`lane_roles.external_lanes`), not from a constant of its own (AUD-03, AUD-18).

Plain assertions, offline: `python3 tests/workstation-key-lanes-from-roles.py`.
"""
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="ws-key-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import lane_roles  # noqa: E402

path = os.path.join(ROOT, "litellm", "workstation-key")
loader = importlib.machinery.SourceFileLoader("workstation_key", path)
module = importlib.util.module_from_spec(importlib.util.spec_from_loader("workstation_key", loader))
loader.exec_module(module)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


names = module.lane_names({})
print("1. the shipped roles")
check("the aliases come first", names[:2] == ["lane", "agent"], names)
check("`plan`, `review` and `bulk` stay granted (and the rest of what the constant held)", set(module.MODELS) <= set(names), set(module.MODELS) - set(names))
plain = [lane for lane in lane_roles.external_lanes({}) if not lane_roles.table({})[lane].get("needs_image")]
check("a `-free` variant of each external lane is granted", all(lane + "-free" in names for lane in plain) and "code-free" in names, names)
check("`lead`, `last-chance`, `plan-paid`, `review-static`, `arbiter` and `condense` are never granted",
      not ({"lead", "last-chance", "plan-paid", "review-static", "arbiter", "condense"} & set(names)), names)
check("no duplicate", len(names) == len(set(names)))

print("2. the policy")
opt = {"paid_variants": ["code", "review", "plan"]}
check("a `-paid` variant is never granted, opted in or not", not any(n.endswith("-paid") for n in module.lane_names(opt)), module.lane_names(opt))
without = module.lane_names({"roles": {"code-free": {"disabled": True}}})
check("an opted-out variant is not granted, its base is", "code-free" not in without and "code" in without)
check("a new external lane is granted without a change here, with its variant", {"scout", "scout-free"} <= set(module.lane_names({"roles": {"scout": {"external": True}}})))
check("a lane that is not external is not granted", "scout" not in module.lane_names({"roles": {"scout": {"shape": "loop"}}}))

for lane in ("lead", "plan-paid", "last-chance"):
    granted_names = module.lane_names({"roles": {lane: {"external": True}}})
    check("a policy `roles: {%s: {external: true}}` does not grant it, nor a variant of it" % lane,
          not any(n == lane or n.startswith(lane + "-") for n in granted_names) and lane not in lane_roles.external_lanes({"roles": {lane: {"external": True}}}), granted_names)
paid_by_design = module.lane_names({"roles": {"burst": {"external": True, "paid": "only", "paid_by_design": True}}})
check("a new external lane that is paid by design is not granted", "burst" not in paid_by_design, paid_by_design)

print("2b. an opt-in image lane (M2)")
ours = {"model_list": [{"model_name": "vision", "model_info": {"client": "agent"}}, {"model_name": "vision-fb1", "model_info": {"client": "agent"}}]}
theirs = {"model_list": [{"model_name": "vision", "model_info": {"price_class": "free"}}]}
check("`vision` is not granted without `tiers: vision`, nor `vision-free`", not ({"vision", "vision-free"} & set(module.lane_names({}, ours))))
with_tier = module.lane_names({"tiers": {"vision": {}}}, ours)
check("`vision` and `vision-free` are granted with `tiers: vision` and a group the planner wrote", {"vision", "vision-free"} <= set(with_tier), with_tier)
check("`tiers: vision` with no group yet still grants it", {"vision", "vision-free"} <= set(module.lane_names({"tiers": {"vision": {}}}, {})))
foreign = module.lane_names({"tiers": {"vision": {}}}, theirs)
check("an operator's own `vision` group is never granted, nor `vision-free`", not ({"vision", "vision-free"} & set(foreign)), foreign)
check("other lanes are untouched by the image check", "code" in foreign and "code-free" in foreign)

print("3. the fallback")
module.POLICY = os.path.join(WORK, "no-such-policy.yaml")
saved = sys.stderr
sys.stderr = open(os.devnull, "w")
try:
    fallback = module.lane_names()
finally:
    sys.stderr = saved
check("a policy that cannot be read gives the documented `MODELS`", fallback == module.MODELS, fallback)

print()
print(("%d failed: %s" % (len(failed), "; ".join(failed))) if failed else "all passed")
sys.exit(1 if failed else 0)
