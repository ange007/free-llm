# -*- coding: utf-8 -*-
"""The vision lane may name the rooms that use it (`room_roles`), without becoming a lane any room routes to: the policy opt-in publishes `room_roles`, `rooms` stays
false, the published pools do not move, an unknown role is refused with its reason.

Plain assertions, offline: `python3 tests/vision-room-roles.py`.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="vision-room-roles-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import lane_roles  # noqa: E402
from modelplan import lane_rules  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


OPT_IN = {"roles": {"vision": {"room_roles": ["ui-reviewer"]}}}
_RUNS = []


def published(pol):
    path = os.path.join(WORK, "guard-%d.json" % len(_RUNS))
    _RUNS.append(path)
    lane_rules.publish_roles(pol, path=path, now=1.0)
    with open(path) as fh:
        return json.load(fh)["lane_roles"]


print("1. with the opt-in the vision entry names its room roles")
doc = published(OPT_IN)
check("lanes.vision.room_roles is [ui-reviewer]", doc["lanes"]["vision"].get("room_roles") == ["ui-reviewer"], doc["lanes"]["vision"])
check("rooms stays false, so no room routes there as a first attempt",
      doc["lanes"]["vision"]["rooms"] is False and not lane_roles.room_may_run(lane_roles.role_of("vision", OPT_IN)))

print("2. the published pools are byte-identical to the run without the opt-in")
base = published({})
check("pools equal", json.dumps(doc["pools"], sort_keys=True) == json.dumps(base["pools"], sort_keys=True), (doc["pools"], base["pools"]))
check("vision is not in the loop pool", "vision" not in doc["pools"]["loop"])

print("3. without the opt-in no entry carries room_roles")
check("no lane entry has the key", not [lane for lane, entry in base["lanes"].items() if "room_roles" in entry], base["lanes"].get("vision"))
check("the shipped default is empty", lane_roles.BASE.get("room_roles") == () and lane_roles.role_of("vision", {}).get("room_roles") == ())

print("4. a role outside the catalogue is refused with its reason")
bad = {"roles": {"vision": {"room_roles": ["ui-reviewer", "no-such-role"]}}}
check("the value is not taken", lane_roles.role_of("vision", bad).get("room_roles") == (), lane_roles.role_of("vision", bad).get("room_roles"))
why = lane_roles.room_roles_refused(bad).get("vision", "")
check("the refusal names the lane and the role", "vision" in why and "no-such-role" in why, why)
check("a valid opt-in has no refusal", lane_roles.room_roles_refused(OPT_IN) == {})
check("a published entry carries nothing for the refused value", "room_roles" not in published(bad)["lanes"]["vision"])

print()
if failed:
    print("FAILED: %d" % len(failed))
    sys.exit(1)
print("all ok")
