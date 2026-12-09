# -*- coding: utf-8 -*-
"""Every row the planner writes says what a call on it may cost: the rows it did not generate are stamped by the rule its own rows are.

Measured 2026-10-22 on one gateway: `model_info.price_class` was on 77 of 123 deployments and missing on 46 - a lane written by hand (7 rows of one,
6 of another), the pay-as-you-go queue (8 rows) and two dozen single-row aliases. A reader that finds no class reads `unknown`, which is money: a
free hand-written lane was offered only where money may be spent. The zero-cost rule before the class read the queue's rows, written at cost 0, as
free. `modelplan.writer.stamp_price_class` (called by `write.assemble` on the config it is about to write) stamps every row that has no class with
`quota.price_class_of` (`identity.price_class`), from the catalogue row of the same deployment when the run planned from one, else from the
account alone, and never from the row's own cost fields.

Plain assertions, offline: `python3 tests/price-class-every-row.py`.
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SCRATCH = tempfile.mkdtemp(prefix="price-class-")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")          # every store the class reads (quota kinds, provider state) is under here: none
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: []\n")
# Two accounts named by this test, laid over the registry as a host's own overlay: one the owner lists as free, one that bills by use.
with open(os.path.join(SCRATCH, "registry.local.json"), "w", encoding="utf-8") as handle:
    json.dump({"providers": [
        {"id": "fixture-free", "name": "Fixture free", "env": ["FIXTURE_FREE_KEY"], "prefix": "fixturefree/", "api_base": "https://free.fixture.example/v1",
         "free": True, "allowance": "fixture-free", "class": "openai_compatible", "access": "free_tier", "limits": {"rpm": 5}},
        {"id": "fixture-metered", "name": "Fixture metered", "env": ["FIXTURE_METERED_KEY"], "prefix": "openai", "api_base": "https://metered.fixture.example/v1",
         "free": False, "allowance": "fixture-metered", "class": "openai_compatible", "access": "usage_based", "limits": {"rpm": 5}}]}, handle)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "registry.local.json")
sys.modules["litellm"] = None

import provider_map                                          # noqa: E402
from modelplan import state as plan_state                    # noqa: E402
from modelplan import writer as plan_writer                  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-130s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


FREE_BASE, METERED_BASE = "https://free.fixture.example/v1", "https://metered.fixture.example/v1"
POL = {"free_providers": ["fixture-free", "fixture-metered"]}


def row(name, model, base=None, cost=None, info=None):
    params = {"model": model}
    if base:
        params["api_base"] = base
    if cost is not None:
        params.update(input_cost_per_token=cost, output_cost_per_token=cost)
    out = {"model_name": name, "litellm_params": params}
    if info is not None:
        out["model_info"] = info
    return out


try:
    provider_map.reset()
    plan_state.POLICY_CACHE = POL
    listed = {"provider": "fixture-free", "id": "m-listed", "price_in": 0.1, "price_out": 0.3, "free": False, "context": 1000}
    paygo_listed = {"provider": "fixture-metered", "id": "m-paygo-listed", "price_in": 0.15, "price_out": 0.6, "free": False, "context": 1000}
    models = [listed, paygo_listed]
    cfg = {"model_list": [
        row("fast", "fixturefree/m-hand", FREE_BASE, cost=0),                         # a hand-written lane of a free account
        row("fast-fb1", "fixturefree/m-hand-2", info={}),                              # ...by its prefix alone, with an empty model_info
        row("listed-alias", "fixturefree/m-listed", FREE_BASE, cost=0),                # a hand alias of a model the catalogue prices
        row("last-chance", "openai/m-paygo", METERED_BASE, cost=0),                    # the pay-as-you-go queue, written at cost 0
        row("last-chance-fb1", "openai/m-paygo-listed", METERED_BASE),                 # ...a row of it the catalogue prices
        row("loose", "openai/m-anywhere"),                                             # a generic route with no endpoint: nobody's
        row("kept", "fixturefree/m-hand", FREE_BASE, info={"price_class": "included"}),   # a class already there is the writer's, not ours
    ]}
    stamped = plan_writer.stamp_price_class(cfg, models, POL)
    got = {r["model_name"]: (r.get("model_info") or {}).get("price_class") for r in cfg["model_list"]}
    check("every row carries a class after the pass", all(got.values()), got)
    check("a hand-written row of a free account (in `free_providers`, not metered) is free, by its endpoint or by its prefix",
          got["fast"] == "free" and got["fast-fb1"] == "free", got)
    check("a hand alias of a model the catalogue prices is priced: the catalogue row decides, not the cost 0 written on the alias", got["listed-alias"] == "priced", got)
    generated = plan_writer.as_entry("lane", dict(listed))["model_info"]["price_class"]
    check("...the class `as_entry` gives the same deployment when the planner writes it (one rule for both)", generated == got["listed-alias"], (generated, got["listed-alias"]))
    check("the pay-as-you-go queue written at cost 0 is never free: `unknown` with no price, `priced` where the catalogue prices it",
          got["last-chance"] == "unknown" and got["last-chance-fb1"] == "priced", got)
    check("a generic route with no endpoint names no provider and is `unknown`", got["loose"] == "unknown", got)
    check("a row that has a class keeps it, and is not listed as stamped", got["kept"] == "included" and "kept" not in stamped, stamped)
    check("the stamped rows are named for the plan log", sorted(stamped) == sorted(["fast", "fast-fb1", "listed-alias", "last-chance", "last-chance-fb1", "loose"]), stamped)
    check("the cost fields of a row are left as written (the pass reads past them, it does not change them)",
          cfg["model_list"][0]["litellm_params"].get("input_cost_per_token") == 0 and "input_cost_per_token" not in cfg["model_list"][4]["litellm_params"])
    again = plan_writer.stamp_price_class(cfg, models, POL)
    check("a second pass stamps nothing (idempotent: a plan run twice writes the same config)", again == [], again)
    with open(os.path.join(ROOT, "litellm", "modelplan", "write.py"), encoding="utf-8") as fh:
        source = fh.read()
    check("`write.assemble` runs the pass on the config it writes", "_writer.stamp_price_class(cfg, models, pol)" in source)
finally:
    del os.environ["PROVIDER_REGISTRY_LOCAL"]
    provider_map.reset()
    shutil.rmtree(SCRATCH, ignore_errors=True)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall price-class checks hold")
sys.exit(0)
