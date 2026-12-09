# -*- coding: utf-8 -*-
"""`litellm/catalogue_stamp.py`: every catalogue row carries who it is (`identity`: product, line, family, name) and what it costs (`price_class`), so a
reader with no gateway module (the orchestrator's panel host) takes both from the catalogue instead of working them out again.

Plain assertions, no pytest, no network: `python3 tests/catalogue-stamp.py`. The registry is the shipped one; the providers named are two of its entries.
Claims:
  1. a row gets `identity.model_key` of its id and the name a table shows, and the class `modelplan.quota.row_class` gives it
  2. rows of two providers that are one model in two spellings (a vendor directory, a `:free` tier tag, a precision tail) share a family and not a product
  3. a row of no known provider is stamped `unknown`, not left out and not free; a row with no id is left alone
  4. stamping twice changes nothing; the stamp reads the owner's free accounts it is given
  5. the writers of the catalogue call it (`model-catalog`, `provider-discover`)
"""
import atexit
import copy
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(tempfile.mkdtemp(prefix="catalogue-stamp-"), "none.json")
atexit.register(shutil.rmtree, os.path.dirname(os.environ["PROVIDER_REGISTRY_LOCAL"]), ignore_errors=True)

import catalogue_stamp                                       # noqa: E402
import identity                                              # noqa: E402
import provider_map                                          # noqa: E402
import rating_match                                          # noqa: E402

results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def catalogue():
    return {
        "openrouter": [{"id": "vendor/zed-7b:free", "provider": "openrouter", "price_in": 0, "price_out": 0, "free": True},
                       {"id": "vendor/zed-7b-fp8", "price_in": 1, "price_out": 2}],
        "xai": [{"id": "zed-7b-20261001"}, {"id": "zed-7b"}, {"note": "no id"}],
        "nobody": [{"id": "Qwen/Q-1"}],
    }


models = catalogue()
count = catalogue_stamp.stamp(models, set())
reg = provider_map.load().registry
free_row, fp8_row = models["openrouter"]
check("every row with an id is counted and stamped, a row with none is left alone", count == 5 and "identity" not in models["xai"][2] and "price_class" not in models["xai"][2], count)
key = identity.model_key(free_row["id"], identity.of_row(reg, free_row), reg)
check("identity is `model_key` of the id and the name a table shows",
      free_row["identity"] == {"product": key.product, "line": key.line, "family": key.family, "name": rating_match.display_name(free_row["id"])}, free_row["identity"])
check("the tier tag and the vendor directory stay in the product and go from the name", free_row["identity"]["product"] == "vendor/zed-7b:free" and free_row["identity"]["name"] == "zed-7b")
check("a stated zero is free", free_row["price_class"]["class"] == identity.FREE, free_row["price_class"])
check("a stated price is priced", fp8_row["price_class"]["class"] == identity.PRICED, fp8_row["price_class"])
families = {row["identity"]["family"] for row in (free_row, fp8_row, models["xai"][1])}
check("one model in three spellings at two providers is one family and three products", families == {"zed-7b"}
      and len({row["identity"]["product"] for row in (free_row, fp8_row, models["xai"][1])}) == 3, families)
check("a snapshot is its own family and the same line", models["xai"][0]["identity"]["family"] == "zed-7b-20261001" and models["xai"][0]["identity"]["line"] == "zed-7b")
nobody = models["nobody"][0]
check("a row of no known provider is stamped unknown, never free", nobody["price_class"]["class"] == identity.UNKNOWN and nobody["identity"]["family"], nobody)
again = copy.deepcopy(models)
catalogue_stamp.stamp(again, set())
check("stamping twice changes nothing", again == models)
check("a class that cannot be worked out is unknown", catalogue_stamp._row_class(None, ()) ["class"] == identity.UNKNOWN)
for tool in ("model-catalog", "provider-discover"):
    with open(os.path.join(ROOT, "litellm", tool), encoding="utf-8") as handle:
        check("%s stamps what it writes" % tool, "catalogue_stamp.stamp(" in handle.read())
json.dumps(models)
print("\n%d cases, %d failed" % (len(results), results.count(False)))
sys.exit(1 if False in results else 0)
