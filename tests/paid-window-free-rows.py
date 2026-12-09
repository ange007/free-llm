# -*- coding: utf-8 -*-
"""A spent window of MONEY (or of a share of a paid or subscription budget) holds the priced and included rows of its account, not the free ones.

Measured on the gateway 2026-10-20: a subscription's pace window (3 of 2.48 percent of the day's share of a month) was spent, the gate said
`opencode-go is out of the candidate lists until ...` and the planner said `35 model(s) left out of every lane`, while the owner used the vendor's
`-free` model through the vendor's own client with no limit hit: a call that costs nothing does not move a meter of money. The gate already kept the
rows the vendor marks free; this holds the rule in one place (`quota_state.holds`) for every free row (a price of zero, the vendor's marker, a `:free`
id), for the gate at call time, for `deployment_links` (the cooldowns the panel shows) and for the planner's pool, and it reads the scope off the window
(`quota_state.paid_only`), never off a provider's name.

Plain assertions, no pytest, no litellm, no network: `python3 tests/paid-window-free-rows.py`. Checked here:

  1. which window is "paid only": dollars, a share of a budget with a dollar figure on a billed account, the registry's own word; not a count of
     requests, not a free account's dollar allowance, never a free band;
  2. a spent money window holds the priced rows of the account and not the free ones (price zero, the vendor's marker, a `:free` id); a price that is
     absent is unknown, not free;
  3. a free band (`free_only`) still holds only the free rows, a window of requests still holds the whole account but the vendor-marked rows;
  4. a rate-limit hold (a model after a 429) still holds the free rows, with a spent money window beside it or alone;
  5. the cooldowns view (`deployment_links`) and a direct call (`provider_spent`) agree with the filter;
  6. the planner's pool (`modelplan.quota.holds_model`) agrees: a free row stays in the pool, a priced one leaves it, a free flag on a row that has a list
     price is not free (free credits are charged at list).
  7. the planner writes the vendor's own free rows with `model_info.free`, which the gate reads (a price of zero alone is also what an included row of a
     subscription is written at, and that one moves the window), and marks every row with its `price_class` (free | included | priced | unknown) and the
     lane's `client` role.
  8. `provider-state` tells the panel what a spent record holds out (`quota.spent_scope`), so a chip is drawn from the same rule.
"""
import atexit
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="paid-window-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH                       # the gate reads its files here: none, so no other verdict
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: []\n")
sys.modules["litellm"] = None

import provider_map                                          # noqa: E402
import quota_gate                                            # noqa: E402
import quota_state as qs                                     # noqa: E402

failed = []
NOW = time.time()
LATER = NOW + 6 * 3600


def check(claim, ok, detail=""):
    print("  %-122s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


# an account of the registry that states a free marker and has a host: whatever the first one is, nothing here names it
entry = next(e for e in provider_map.load().entries
             if ((e.get("adapter") or {}).get("catalog") or {}).get("free_marker") and provider_map.host_of(e.get("api_base")))
BASKET = str(entry.get("allowance") or entry["id"])
BASE = entry["api_base"]
MARKER = entry["adapter"]["catalog"]["free_marker"]
PROVIDER = quota_gate._name(BASKET)


def window(**fields):
    base = {"kind": "monthly", "unit": "percent", "usd": 60, "percent": 100.0, "left": None, "limit": None, "reset": LATER, "status": "ok",
            "free_only": False, "hold": None, "hold_until": None, "hold_why": "", "stop_percent": 100.0, "floor_share": 0.0}
    base.update(fields)
    return base


def row(*windows, billing="flat"):
    return {"basket": BASKET, "billing": billing, "windows": list(windows)}


def dep(model, free=None, cost=None, base=BASE):
    params = {"model": "openai/" + model, "api_base": base}
    if cost is not None:
        params["input_cost_per_token"] = params["output_cost_per_token"] = cost
    row = {"model_name": "lane", "litellm_params": params}
    if free is not None:
        row["model_info"] = {"free": free}                  # what `modelplan.writer.as_entry` writes for the vendor's own free row
    return row


PRICED, ZERO, MARKED, FREE_ID, UNKNOWN, INCLUDED = (dep("a-priced-model"), dep("a-plain-free-model", free=True, cost=0), dep("a-marked-model" + MARKER), dep("a-band-model:free"),
                                                           dep("an-unpriced-model"), dep("an-included-model", cost=0))      # an included row is written at zero too, with no `free` flag
LABELS = (("priced", PRICED), ("price zero", ZERO), ("vendor marker", MARKED), (":free id", FREE_ID), ("price absent", UNKNOWN), ("included", INCLUDED))


def kept(rows, deployments=LABELS):
    spent = quota_gate.spent_now(NOW, quota={BASKET: rows}, policy=os.environ["LITELLM_POLICY"], pstate={}, state={})
    return {label: quota_gate.keep(d, spent, NOW) for label, d in deployments}, spent


print("1. which window is paid only")
money = window(unit="usd", usd=None, percent=100.0)
check("a window in dollars is", qs.paid_only(money, row(money)))
share = window()
check("a share of a budget with a dollar figure, on a billed account, is", qs.paid_only(share, row(share)))
check("a share with no dollar figure is not", not qs.paid_only(window(usd=None), row()))
check("a count of requests is not (a free row counts too)", not qs.paid_only(window(unit="requests", usd=None), row()))
check("a count of neurons is not", not qs.paid_only(window(unit="neurons", usd=None), row()))
check("a dollar window of an account that is free is its free allowance, not money: it is not", not qs.paid_only(money, row(money, billing="free")))
check("the registry's own word wins, both ways", qs.paid_only(window(unit="requests", usd=None, paid_only=True), row()) and not qs.paid_only(window(paid_only=False), row()))
check("a free band is never paid only", not qs.paid_only(window(unit="usd", free_only=True, paid_only=True), row()))
spent_both = qs.spent(row(window(free_only=True, unit="requests", usd=None, status="exhausted"), window(status="exhausted")), NOW)
check("the account's record is paid only when EVERY spent window is, and free only when every one is", spent_both[2] is False and spent_both[3] is False, spent_both)
check("a record of three fields (a hold, a 402, a pause) has no paid scope", qs.scope((LATER, "x", False)) == "all" and qs.scope((LATER, "x", True)) == "free")

print("2. a spent money window holds the priced rows and not the free ones")
now_kept, spent = kept(row(window(status="exhausted")))
check("the record names the account and its scope is paid", PROVIDER in spent and qs.scope(spent[PROVIDER]) == "paid", spent)
check("the priced row is out", not now_kept["priced"], now_kept)
check("a row the planner wrote as the vendor's own free row (a price of zero, `model_info.free`) stays", now_kept["price zero"], now_kept)
check("an included row written at zero too, with no free flag, moves the subscription's window: it is out", not now_kept["included"], now_kept)
check("a row the vendor marks free stays", now_kept["vendor marker"], now_kept)
check("a `:free` id stays", now_kept[":free id"], now_kept)
check("a row with no price stated is unknown, not free: it is out", not now_kept["price absent"], now_kept)
pace = window(hold=True, hold_kind="pace", hold_until=LATER, hold_why="today's pace: 3 of 2.48 percent used")
now_kept, spent = kept(row(pace))
check("the same for a pace hold (today's share of a month used)", not now_kept["priced"] and now_kept["price zero"] and now_kept["vendor marker"], now_kept)
now_kept, _spent = kept(row(window(unit="usd", usd=None, left=0.0, limit=10.0, percent=100.0)))
check("the same for a window in dollars", not now_kept["priced"] and now_kept["price zero"] and now_kept["vendor marker"], now_kept)

print("3. the other scopes are as they were")
now_kept, spent = kept(row(window(free_only=True, unit="requests", usd=None, status="exhausted")))
check("a free band holds the free rows only: the priced one stays", now_kept["priced"] and not now_kept[":free id"] and not now_kept["price zero"], now_kept)
now_kept, spent = kept(row(window(unit="requests", usd=None, status="exhausted")))
check("a window of requests holds the account but the rows the vendor marks free", not now_kept["priced"] and not now_kept["price zero"] and now_kept["vendor marker"], now_kept)
check("... and a `:free` id", not now_kept[":free id"], now_kept)
now_kept, spent = kept(row(window(status="exhausted"), window(unit="requests", usd=None, status="exhausted"), window(kind="weekly", status="ok")))
check("a money window and a window of requests spent together hold the whole account (but the marker)", not now_kept["priced"] and not now_kept["price zero"], now_kept)
now_kept, spent = kept(row(window(status="ok", percent=10.0)))
check("nothing spent holds nothing", all(now_kept.values()) and PROVIDER not in spent, now_kept)

print("4. a rate limit still holds the free rows")
quota_gate.HOLDS.clear()
pool = quota_gate.deployment_pool(ZERO)[0]
quota_gate.HOLDS[pool] = (NOW + 120, 60)                      # a 429 on that model
now_kept, spent = kept(row(window(status="ok", percent=10.0)))
check("a model held after a 429 is out, its price is zero", not now_kept["price zero"] and now_kept["vendor marker"] and now_kept["priced"], now_kept)
quota_gate.HOLDS.clear()
quota_gate.HOLDS[quota_gate.deployment_pool(MARKED)[0]] = (NOW + 120, 60)
now_kept, spent = kept(row(window(status="exhausted")))
check("with a spent money window beside it, the held free row is out and the other free rows stay", not now_kept["vendor marker"] and now_kept["price zero"] and not now_kept["priced"], now_kept)
quota_gate.HOLDS.clear()
check("a hold holds a free row whatever the scope of the window (`holds(..., hold=True)`)", qs.holds((LATER, "x", False, True), False, True, True, True) and qs.holds((LATER, "x", True, False), False, True, True, True))

print("5. the cooldowns view and a direct call agree with the filter")
now_kept, spent = kept(row(window(status="exhausted")))
config = [dict(d, model_name="lane") for _label, d in LABELS]
links = quota_gate.deployment_links(config, now=NOW, holds=[], spent=spent)["lane"]
by_label = {label: link["kind"] for (label, _d), link in zip(LABELS, links)}
check("`deployment_links` calls the priced and the included rows spent and no free row", by_label["priced"] == "spent" and by_label["included"] == "spent" and not by_label["price zero"] and not by_label["vendor marker"] and not by_label[":free id"], by_label)
direct = {label: quota_gate.provider_spent(BASKET, d["litellm_params"]["model"].split("/", 1)[1], spent=spent, now=NOW) for label, d in LABELS}
check("a direct call (`provider_spent`) is refused for the priced model and passes for the marked and the `:free` ones", direct["priced"] and not direct["vendor marker"] and not direct[":free id"], direct)

print("6. the planner's pool")
sys.path.insert(0, os.path.join(ROOT, "litellm"))
from modelplan import quota as plan_quota                    # noqa: E402

hit = qs.spent(row(window(status="exhausted")), NOW)
check("the planner reads the same scope", plan_quota.spent_scope(hit) == "paid")
rows = {"priced": {"id": "a-priced", "price_in": 0.15, "price_out": 0.6, "free": False},
        "free flag, no price": {"id": "a-free", "price_in": None, "price_out": None, "free": True},
        "price zero": {"id": "a-zero", "price_in": 0, "price_out": 0, "free": False},
        "marker": {"id": "a-marked" + MARKER, "price_in": None, "price_out": None, "free": False},
        "id :free": {"id": "a-band:free", "price_in": None, "price_out": None, "free": False},
        "free credits at list price": {"id": "a-credit", "price_in": 0.15, "price_out": 0.6, "free": True},
        "no price, no flag": {"id": "a-unknown", "price_in": None, "price_out": None, "free": False},
        "included in the subscription (the planner marks it free and prepaid)": {"id": "a-included", "price_in": None, "price_out": None, "free": True, "_prepaid": True}}
held = {label: plan_quota.holds_model(hit, BASKET, m) for label, m in rows.items()}
check("a money window leaves the free rows in the pool and takes the priced ones out",
      held == {"priced": True, "free flag, no price": False, "price zero": False, "marker": False, "id :free": False,
               "free credits at list price": True, "no price, no flag": True,
               "included in the subscription (the planner marks it free and prepaid)": True}, held)
band = qs.spent(row(window(free_only=True, unit="requests", usd=None, status="exhausted")), NOW)
held = {label: plan_quota.holds_model(band, BASKET, m) for label, m in rows.items()}
check("a free band takes the free rows out of the pool and leaves the priced ones", held["priced"] is False and held["price zero"] and held["marker"] and held["id :free"], held)
whole = qs.spent(row(window(unit="requests", usd=None, status="exhausted")), NOW)
held = {label: plan_quota.holds_model(whole, BASKET, m) for label, m in rows.items()}
check("any other window takes the account out but its vendor-marked rows", held["priced"] and held["price zero"] and not held["marker"], held)

print("7. the planner writes the flag the gate reads")
from modelplan import writer as plan_writer                  # noqa: E402

written = {label: plan_writer.as_entry("lane", dict(item, provider=entry["id"], context=1000))
           for label, item in (("free row", {"id": "a-free", "free": True}), ("included row", {"id": "an-included", "free": True, "_prepaid": True}),
                               ("priced row", {"id": "a-priced", "free": False}))}
check("a free row of the vendor is written with price zero and `model_info.free`", written["free row"]["litellm_params"]["input_cost_per_token"] == 0 and written["free row"]["model_info"].get("free") is True, written["free row"])
check("an included row is written at price zero (the lane's cost) but without the flag: it moves the subscription's window",
      written["included row"]["litellm_params"]["input_cost_per_token"] == 0 and not written["included row"]["model_info"].get("free"), written["included row"])
check("a priced row has neither", "input_cost_per_token" not in written["priced row"]["litellm_params"] and not written["priced row"]["model_info"].get("free"), written["priced row"])
check("the gate keeps what the planner wrote as free and holds the rest, under a spent money window",
      [quota_gate.keep(written[label], spent, NOW) for label in ("free row", "included row", "priced row")] == [True, False, False])
marks = {label: (written[label]["model_info"].get("price_class"), written[label]["model_info"].get("client")) for label in written}
check("every written row carries its price class (`model_info.price_class`, `identity.price_class`): the vendor's own free row is free, and every other row of a subscription account is included",
      [marks[label][0] for label in ("free row", "included row", "priced row")] == ["free", "included", "included"], marks)


import json                                                  # noqa: E402

# A fixed account that bills by use, named by this test: an overlay of the registry (the host's own `providers-registry.local.json`, here `PROVIDER_REGISTRY_LOCAL`).
with open(os.path.join(SCRATCH, "registry.local.json"), "w", encoding="utf-8") as handle:
    json.dump({"providers": [{"id": "fixture-metered", "name": "Fixture metered", "env": ["FIXTURE_METERED_KEY"], "prefix": "openai", "api_base": "https://metered.fixture.example/v1",
                              "free": False, "allowance": "fixture-metered", "class": "openai_compatible", "access": "usage_based", "limits": {"rpm": 5}}]}, handle)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "registry.local.json")
provider_map.reset()
metered = {label: plan_writer.as_entry("lane", dict({"id": "a-model", "provider": "fixture-metered", "context": 1000, "free": False}, **row))["model_info"].get("price_class")
           for label, row in (("stated price", {"price_in": 0.15, "price_out": 0.6}), ("no price", {}))}
check("on an account that bills by use a row with a stated price is `priced`, and one nobody priced is `unknown` - never free (it is not sent to a client)",
      metered == {"stated price": "priced", "no price": "unknown"}, metered)
del os.environ["PROVIDER_REGISTRY_LOCAL"]
provider_map.reset()
check("a row of a lane no client may call is marked `client: no`", all(mark[1] == "no" for mark in marks.values()) and plan_writer.as_entry("code", {"id": "a-free", "free": True, "provider": entry["id"]})["model_info"]["client"] == "agent")

print("8. the panel is told the scope")
import importlib.machinery                                      # noqa: E402
import importlib.util                                            # noqa: E402

path = os.path.join(ROOT, "litellm", "provider-state")
loaded = importlib.util.module_from_spec(importlib.util.spec_from_loader("provider_state_under_test", importlib.machinery.SourceFileLoader("provider_state_under_test", path)))
loaded.__spec__.loader.exec_module(loaded)
for word, windows, scope in (("a money window", [window(status="exhausted")], "paid"), ("a free band", [window(free_only=True, unit="requests", usd=None, status="exhausted")], "free"),
                             ("a window of requests", [window(unit="requests", usd=None, status="exhausted")], "all")):
    rows_now = {BASKET: row(*windows)}
    said = loaded.quota_of({"id": entry["id"], "allowance": BASKET}, rows_now, NOW,
                           quota_gate.spent_now(NOW, quota=rows_now, policy=os.environ["LITELLM_POLICY"], pstate={}, state={}))
    check("provider-state says what %s holds out (`quota.spent_scope`), for the panel to draw the chips" % word, said["spent"] and said["spent_scope"] == scope, said.get("spent_scope"))
check("and nothing when nothing is spent", loaded.quota_of({"id": entry["id"], "allowance": BASKET}, {BASKET: row(window(percent=1.0))}, NOW, {})["spent_scope"] is None)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall ok")
