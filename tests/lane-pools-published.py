# -*- coding: utf-8 -*-
"""What a lane is for, the order a lane is written in, the owner's paid switch and the end of a money ceiling's day: each decided in ONE core place and
published, so no reader holds its own copy (owner, 2026-11-11: close every "decided in more than one place" spot).

Plain assertions, offline: `python3 tests/lane-pools-published.py`. Claims:
  1. lane pools: `lane_roles.pools` names every purpose (`POOLS`) and the pools the role fields decide; guard.json `lane_roles` publishes them and each
     lane's fields as `role_of` has them, so the published set IS lane_roles; `lead` may hold a priced row (`paid: any`)
  2. the paid switch: `lane_policy.paid_accounts` / `paid_switches` read `lanes:` (a policy with no `paid:` block, as the live one), the old block, and a
     policy `normalise` read, the same way; every core reader calls them
  3. the written order: `lane_rules.written_order` is the config's order (head, then `-fb1`, ...); `publish_order` puts it into guard.json `lane_order`;
     `lane_policy.written_queue` (usage.json `lead.queue`) lists the providers in that order, then a marked provider with nothing written
  4. a money ceiling's end: `lane_policy.money_ceiling` gives the end of the provider's own day (`day_window`), which `provider-state` publishes
  5. ratchets: no core module outside `lane_roles.py` holds a literal pool of lane names; no core reader reads the raw `paid:` block but its two writers
"""
import atexit
import json
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
SCRATCH = tempfile.mkdtemp(prefix="lane-pools-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "none.json")
sys.modules["litellm"] = None

import lane_roles                                            # noqa: E402
import lane_policy                                           # noqa: E402
import provider_map                                          # noqa: E402
import day_window                                            # noqa: E402
from modelplan import lane_rules                             # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %s %s%s" % ("ok   " if ok else "FAIL ", claim, "" if ok else "  -> " + str(detail)[:400]))
    if not ok:
        failed.append(claim)


print("1. lane pools")
pools, table = lane_roles.pools(), lane_roles.table()
check("every purpose of `POOLS` is published, in its own order, with lanes the table holds",
      all(pools[name] == [lane for lane in lanes if lane in table] for name, lanes in lane_roles.POOLS.items()) and all(
          lane in table for lanes in pools.values() for lane in lanes), pools)
check("the pools the role fields decide are those fields' answers: loop, client, paid, paid_by_design",
      pools["loop"] == lane_roles.loop_lanes() and pools["client"] == lane_roles.client_lanes()
      and pools["paid"] == [lane for lane, spec in table.items() if spec["paid"] != "no"]
      and pools["paid_by_design"] == [lane for lane, spec in table.items() if spec["paid_by_design"]], pools)
check("`agent_review` is the review lanes a room runs steps on, in the review pool's order",
      pools["agent_review"] == [lane for lane in pools["review"] if lane_roles.room_runs(table[lane])] and "review-static" not in pools["agent_review"]
      and "lead" not in pools["agent_review"], pools["agent_review"])
check("a work lane is never the escalation rung, and the rung is a loop lane a room runs steps on",
      not set(pools["work"]) & set(pools["escalation"]) and all(lane_roles.room_runs(table[lane]) for lane in pools["work"] + pools["escalation"]),
      (pools["work"], pools["escalation"]))
check("`lead` may hold a priced row (its marked providers' priced rows lead it), it is not paid by design, and it is the presiding lane",
      table["lead"]["paid"] == "any" and not table["lead"]["paid_by_design"] and pools["presiding"] == ["lead"] and "lead" in pools["paid"])
check("the last resort and the paid rung are the lanes paid by design", sorted(pools["paid_rung"] + pools["last_resort"]) == sorted(pools["paid_by_design"]),
      (pools["paid_rung"], pools["last_resort"], pools["paid_by_design"]))
guard = os.path.join(SCRATCH, "guard.json")
with open(guard, "w", encoding="utf-8") as handle:
    json.dump({"version": 1, "served": {"day": {}}}, handle)
pol = {"roles": {"code": {"client": "no"}}}
written = lane_rules.publish_roles(pol, path=guard, now=5000)
with open(guard, encoding="utf-8") as handle:
    stored = json.load(handle)
check("guard.json `lane_roles` holds the pools and the lanes of `lane_roles` under the same policy, and keeps the other keys",
      stored["lane_roles"] == written and written["pools"] == lane_roles.pools(pol) and written["lanes"] == lane_roles.client_view(pol)
      and stored["served"] == {"day": {}}, str(written)[:300])
check("each published lane carries the role's own fields (paid, paid_by_design, steps, few_calls) and the pools it is in",
      all(view[f] == lane_roles.role_of(lane, pol)[f] for lane, view in written["lanes"].items() for f in ("paid", "paid_by_design", "steps", "few_calls", "client"))
      and all(lane in written["pools"][p] for lane, view in written["lanes"].items() for p in view["pools"])
      and all(p in written["lanes"][lane]["pools"] for p, lanes in written["pools"].items() for lane in lanes), str(written["lanes"]["code"]))
check("the policy's `roles:` moves a lane out of a pool the fields decide (`code` closed to clients)", "code" not in written["pools"]["client"], written["pools"]["client"])

print("2. the paid switch")
lanes_only = {"lanes": {"vercel": {"free": "all", "paid": "last"}, "openrouter": {"free": "all", "paid": "off"}}}
check("a policy that holds only `lanes:` (no `paid:` block, as the live one) has its paid accounts", lane_policy.paid_accounts(lanes_only) == {"vercel"},
      lane_policy.paid_accounts(lanes_only))
check("... and `paid_switches` says off for the one whose priced class is off", lane_policy.paid_switches(lanes_only) == {"vercel": True, "openrouter": False},
      lane_policy.paid_switches(lanes_only))
old = {"paid": {"vercel": True, "openrouter": False, "together": None}}
check("the old `paid:` block reads as it did", lane_policy.paid_accounts(old) == {"vercel"} and lane_policy.paid_switches(old)["together"] is False)
mixed = {"paid": {"together": True, "vercel": True}, "lanes": {"vercel": {"free": "all", "paid": "off"}}}
check("`lanes:` wins for an account it names, the old block keeps the others", lane_policy.paid_accounts(mixed) == {"together"}, lane_policy.paid_accounts(mixed))
check("a policy `normalise` read gives the same answer", lane_policy.paid_accounts(lane_policy.normalise(json.loads(json.dumps(mixed)))) == {"together"}
      and lane_policy.paid_accounts(lane_policy.normalise(json.loads(json.dumps(lanes_only)))) == {"vercel"})
check("nothing is no paid account", lane_policy.paid_accounts(None) == set() and lane_policy.paid_accounts({}) == set())
from modelplan import quota as _quota                         # noqa: E402
check("the planner's `quota.paid_accounts` is this reading", _quota.paid_accounts(lanes_only) == lane_policy.paid_accounts(lanes_only))

print("3. the written order")
A, B = "hetzner", "modelscope"
cfg = {"model_list": [
    {"model_name": "lead-fb1", "litellm_params": provider_map.written_params(B, "Qwen/Qwen3.8-27B")},
    {"model_name": "lead", "litellm_params": provider_map.written_params(A, "Qwen/Qwen3.8-27B")},
    {"model_name": "lead-fb2", "litellm_params": provider_map.written_params(A, "Qwen3.6-35B-A3B")},
    {"model_name": "review-static", "litellm_params": provider_map.written_params(B, "x/y")}]}
order = lane_rules.written_order(cfg)
basket_a, basket_b = provider_map.deployment_basket(cfg["model_list"][1]["litellm_params"]), provider_map.deployment_basket(cfg["model_list"][0]["litellm_params"])
check("each lane's links are in the config's order: the lane's own row, then -fb1, -fb2 (whatever order the file lists them in)",
      [row["alias"] for row in order["lead"]] == ["lead", "lead-fb1", "lead-fb2"] and [row["alias"] for row in order["review-static"]] == ["review-static"], order)
check("a link names the account it is filed under and the model it calls", order["lead"][0]["provider"] == basket_a and order["lead"][1]["provider"] == basket_b
      and order["lead"][0]["model"] == cfg["model_list"][1]["litellm_params"]["model"], order["lead"])
view = lane_rules.publish_order(cfg, path=guard, now=6000)
with open(guard, encoding="utf-8") as handle:
    stored = json.load(handle)
check("guard.json `lane_order` is {version, written, lanes} and the roles beside it stay", stored["lane_order"] == view and view["lanes"] == order
      and view["written"] == 6000 and stored["lane_roles"]["written"] == 5000)
queue = lane_policy.written_queue(order["lead"], {basket_b: 1, basket_a: True, "orcarouter": True})
check("the queue is the written order: the head's provider first though the policy puts another first, each provider once",
      [row["provider"] for row in queue][:2] == [basket_a, basket_b] and [row["place"] for row in queue][:2] == [1, 2] and queue[1]["order"] == 1, queue)
check("... then a marked provider with nothing written, `place` None", queue[2] == {"provider": "orcarouter", "order": None, "place": None, "model": None}, queue)
check("with nothing published the queue is the policy's marks by their order, as before",
      [row["provider"] for row in lane_policy.written_queue([], {"b": 2, "a": 1, "c": True, "d": False})] == ["a", "b", "c"])
usage = open(os.path.join(ROOT, "litellm", "model-usage-json"), encoding="utf-8").read()
check("usage.json's `lead` and `last_chance` queues are built by `written_queue` from the published order", usage.count("lane_policy.written_queue(written_links(") == 2)
guard_tool = open(os.path.join(ROOT, "litellm", "model-guard"), encoding="utf-8").read()
check("model-guard carries `lane_order` through its rewrite of guard.json", re.search(r'^PLANNER_KEYS = \(.*"lane_order"', guard_tool, re.M) is not None)

print("4. a money ceiling's end")
entries = provider_map.load().entries
zoned = next((e for e in entries if ((e.get("adapter") or {}).get("day_zone") or "") and "rolling" not in str((e.get("adapter") or {}).get("day_zone"))), None)
plain = next(e for e in entries if not (e.get("adapter") or {}).get("day_zone"))
now = 1794400000
for entry in [plain] + ([zoned] if zoned else []):
    basket = str(entry.get("allowance") or entry.get("id"))
    ceiling = lane_policy.money_ceiling({"paid_daily_usd": {basket: 0.5}}, basket, now, entry=entry)
    end = day_window.day_window(entry, now)[1]
    check("%s: the ceiling, the end of the provider's own day and its label" % basket,
          ceiling == {"usd": 0.5, "resets_at": int(end), "reset_label": day_window.label(entry, now), "day_zone": day_window.zone_of(entry)}, ceiling)
check("a provider of no stated zone resets at 00:00 UTC", lane_policy.money_ceiling({"paid_daily_usd": {"x": 1}}, "x", now)["reset_label"] == "00:00 UTC"
      and lane_policy.money_ceiling({"paid_daily_usd": {"x": 1}}, "x", now)["resets_at"] % 86400 == 0)
check("no ceiling is None", lane_policy.money_ceiling({}, "x", now) is None and lane_policy.money_ceiling({"paid_daily_usd": {"x": 0}}, "x", now) is None)
state_tool = open(os.path.join(ROOT, "litellm", "provider-state"), encoding="utf-8").read()
check("provider-state publishes it per provider (`money_ceiling`)", '["money_ceiling"] = ceiling' in state_tool and "lane_policy.money_ceiling(" in state_tool)

print("5. ratchets")
names = set(lane_roles.ROLES)
quoted = r"[\"'](%s)[\"']" % "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
pool_literal = re.compile(r"[\(\[\{]\s*%s\s*,\s*%s" % (quoted, quoted))
found = []
for base in ("litellm", "lib"):
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, base)):
        if "__pycache__" in dirpath:
            continue
        for name in files:
            path = os.path.join(dirpath, name)
            if name.endswith((".json", ".yaml", ".md", ".service", ".timer", ".lock", ".pyc", ".tsv")) or ".bak" in name or name == "lane_roles.py":
                continue
            try:
                text = open(path, encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pool_literal.search(line) and not line.lstrip().startswith("#"):
                    found.append("%s:%d" % (os.path.relpath(path, ROOT), number))
# The ones left, each a reading that is not a pool of what a lane is for (a test fixture list of lane NAMES the code does not branch on is not here: tests are
# not scanned). Lower it as they go; a new one fails.
POOL_LITERALS_LEFT = 12              # measured 2026-11-11: model-repair, strip_thinking, chain-audit, model-context-bench, model-daily-cap, measured_rating (2), model-watch, model-autoroute, model-guard, llm-verify, model-refusals
check("no core module outside lane_roles.py holds a new literal pool of lane names (%d left, may only fall)" % POOL_LITERALS_LEFT,
      len(found) <= POOL_LITERALS_LEFT, found)
raw = []
for base in ("litellm", "lib"):
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, base)):
        if "__pycache__" in dirpath:
            continue
        for name in files:
            if name == "lane_policy.py" or ".bak" in name or name.endswith((".json", ".yaml", ".md", ".pyc", ".tsv")):
                continue
            try:
                text = open(os.path.join(dirpath, name), encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue
            raw += ["%s:%d" % (name, n) for n, line in enumerate(text.splitlines(), 1) if re.search(r"\.get\([\"']paid[\"']\) or \{\}", line)]
# The two left are the WRITERS of the raw block (provider-apply registering a paid account, model-setup's wizard asking it), which edit that text as written.
check("no core reader reads the raw `paid:` block: it asks `lane_policy.paid_accounts` / `paid_switches` (the block's two writers excepted)",
      sorted(r.split(":")[0] for r in raw) == ["model-setup", "provider-apply"], raw)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall ok")
