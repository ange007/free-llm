# -*- coding: utf-8 -*-
"""The owner's daily money ceiling (`paid_daily_usd`) is written, measured and enforced - never shown and ignored.

Plain assertions, no pytest, no litellm, no database: `python3 tests/money-ceiling.py` runs it directly, the spend log faked by a function.
What it cannot show - that the hold reaches the real router and that `psql` answers on a gateway host - is shown there: set a ceiling of
0.01 on an account that has spent today, run `quota-watch`, read `quota-state.json` and the journal line `quota_gate: <account> is out of
the candidate lists until ...`.

  1. the policy block is read as `{basket: usd}` (a bad value is no ceiling),
  2. `provider-apply` writes it, replaces it, takes it away, refuses a figure outside the registry's range, and leaves the other limits alone,
  3. `quota-watch` turns it into a window that is spent exactly when today's list-price spend reaches it, and keeps today's reading when the
     spend log cannot be read,
  4. the quota gate then drops the account's deployments, and brings them back when the ceiling is taken away.
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
WORK = tempfile.mkdtemp(prefix="money-ceiling-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_PLAN_LOCK"] = os.path.join(WORK, "plan.lock")   # not /run/model-plan.lock: a user who cannot open it waits LITELLM_PLAN_LOCK_WAIT (300 s) in every policy write
os.environ["QUOTA_GATE_DIR"] = WORK                          # the gate reads its files here: none, so no other verdict


def tool(name, module):
    path = os.path.join(ROOT, "litellm", name)
    spec = importlib.util.spec_from_file_location(module, path, loader=importlib.machinery.SourceFileLoader(module, path))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


import lane_policy                                           # noqa: E402
import provider_map                                          # noqa: E402
import quota_state as qs                                     # noqa: E402
import quota_gate                                            # noqa: E402
watch = tool("quota-watch", "quota_watch_under_test")
apply_tool = tool("provider-apply", "provider_apply_under_test")
told = []
watch.notify = lambda severity, kind, text: told.append((severity, kind, text))
watch.say = lambda text: None

# an account of the registry that has a host: whatever the first one is, nothing here names it
entry = next(e for e in provider_map.load().entries if provider_map.host_of(e.get("api_base")))
BASKET = str(entry.get("allowance") or entry["id"])
NOW = 1_700_000_000.0                                        # 2023-11-14 22:13:20 UTC
MIDNIGHT = float((int(NOW) // 86400 + 1) * 86400)

# ------------------------------------------------------------------------------------------------ 1. the reader
doc = {"paid_daily_usd": {BASKET: 0.5, "x-bad": "much", "x-neg": -1, "x-zero": 0, "x-bool": True}}
assert lane_policy.money_ceilings(doc) == {BASKET: 0.5}, lane_policy.money_ceilings(doc)
assert lane_policy.money_ceilings({}) == {} and lane_policy.money_ceilings({"paid_daily_usd": None}) == {}
assert lane_policy.money_ceilings({"paid_daily_usd": {entry["id"]: "0.25"}}) == {BASKET: 0.25}, "an id is the same account; a string number is a number"

# ------------------------------------------------------------------------------------------------ 2. the writer
policy = os.path.join(WORK, "providers.yaml")
with open(policy, "w", encoding="utf-8") as handle:
    handle.write("# the owner's policy\ncapacity:\n  other: 100\n\npaid:\n  %s: true\n" % BASKET)
apply_tool.POLICY = policy
caps_spec = provider_map.read_registry(os.environ["PROVIDER_REGISTRY"])["caps"]
assert caps_spec["usd_day"]["min"] > 0, "a ceiling of zero is not a ceiling: the registry's range starts above it"


def read():
    with open(policy, encoding="utf-8") as handle:
        return handle.read()


said = apply_tool.caps_write(BASKET, {"usd_day": 0.5, "capacity": 300}, caps_spec)
assert any(line.startswith("usd_day=0.5") and "00:00 UTC" in line for line in said), said
assert any(line == "capacity=300" for line in said), said
parsed = yaml.safe_load(read())
assert lane_policy.money_ceilings(parsed) == {BASKET: 0.5} and parsed["capacity"][BASKET] == 300 and parsed["capacity"]["other"] == 100
assert "# the owner's policy" in read(), "the comments of the policy stay"
apply_tool.caps_write(BASKET, {"usd_day": 0.25}, caps_spec)
assert lane_policy.money_ceilings(yaml.safe_load(read())) == {BASKET: 0.25} and read().count("paid_daily_usd:") == 1, "a second value replaces the first"
for bad in (0, -1, 0.001, 101):
    try:
        apply_tool.caps_write(BASKET, {"usd_day": bad}, caps_spec)
    except ValueError:
        continue
    raise AssertionError("usd_day=%s was accepted" % bad)
assert lane_policy.money_ceilings(yaml.safe_load(read())) == {BASKET: 0.25}, "a refused figure changed nothing"

# ------------------------------------------------------------------------------------------------ 3. the measurement
CEILING = {BASKET: 0.25}


def run(spent, ceilings=CEILING, before=None, baskets=None, dry=False):
    baskets = {} if baskets is None else baskets
    costs = None if spent is None else (lambda hosts, since: (spent, 0))
    assert spent is None or watch.hosts_of(entry), "the account has a host to match the spend log by"
    watch.money_rows(baskets, ceilings, provider_map.load().entries, before or {}, NOW, costs, dry)
    return baskets


under = run(0.10)[BASKET]
window = [w for w in under["windows"] if w["kind"] == watch.MONEY_KIND][0]
assert window["unit"] == "usd" and window["used"] == 0.10 and window["limit"] == 0.25 and window["reset"] == MIDNIGHT, window
assert qs.spent(under, NOW) is None and not told, "below the ceiling nothing is held and nobody is told"

told[:] = []
over = run(0.25)[BASKET]
hit = qs.spent(over, NOW)
assert hit and hit[0] == MIDNIGHT and hit[2] is False and watch.MONEY_KIND in hit[1], hit
assert len(told) == 1 and told[0][1] == "money-ceiling" and BASKET in told[0][2], told
again = run(0.30, before={BASKET: over})[BASKET]
assert qs.spent(again, NOW) and len(told) == 1, "the owner is told once a day, not once an interval"
assert qs.spent(over, MIDNIGHT + 1) is None, "a hold ends at the account's own reset: the next 00:00 UTC"

told[:] = []
assert qs.spent(run(5.0, dry=True)[BASKET], NOW) and not told, "a dry run holds in the picture and tells nobody"

# the spend log cannot be read: today's reading is kept (a hold is not lifted by a failed read), and with none there is nothing to hold
kept = run(None, before={BASKET: over})[BASKET]
assert qs.spent(kept, NOW), "the failed read kept the hold"
assert BASKET not in run(None), "no reading and no earlier one: nothing is invented"
assert BASKET not in run(None, before={BASKET: over}, ceilings={BASKET: 9.0}), "a reading made for another ceiling is not kept"

# an account with a quota row of its own keeps its windows and gets the money one beside them; a ceiling taken away takes its window
other = {"kind": "rolling", "unit": "percent", "percent": 10.0, "limit": 100.0, "left": 90.0, "used": 10.0, "reset": MIDNIGHT, "stop_percent": 100.0}
rows = run(0.30, baskets={BASKET: {"basket": BASKET, "billing": "metered", "windows": [dict(other)], "told": {}}})
assert [w["kind"] for w in rows[BASKET]["windows"]] == ["rolling", watch.MONEY_KIND]
rows = run(0.30, ceilings={}, baskets=rows)
assert [w["kind"] for w in rows[BASKET]["windows"]] == ["rolling"] and qs.spent(rows[BASKET], NOW) is None
assert not run(0.30, ceilings={"no-such-account": 1.0}), "a ceiling for an account the registry does not know holds nothing"

# ------------------------------------------------------------------------------------------------ 4. the gate
params = {"model": "%s/some-model" % (entry.get("route_prefix") or entry.get("prefix") or entry["id"]), "api_base": entry["api_base"]}
deployment = {"model_name": "lane", "litellm_params": params}
holds = qs.spent_all(NOW, {BASKET: over})
assert holds, "the quota state of an account over its ceiling is a spent allowance"
provider = quota_gate._name(BASKET)
assert quota_gate.provider_of(deployment)[0] == provider
assert not quota_gate.keep(deployment, {provider: holds[BASKET]}), "an account over its ceiling is out of the lane's candidates"
assert quota_gate.keep(deployment, {}), "and back in when the ceiling is taken away"

print("money-ceiling: all checks passed")
