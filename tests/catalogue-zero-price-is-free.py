# -*- coding: utf-8 -*-
"""A model a provider's listing prices at zero is marked free, whatever shape the listing prints the price in.

Measured 2026-11-05 (live, one gateway): the catalogue held 223 models of an aggregator and none with `free: True`, although its listing
prices its free models at 0 / 0. The listing prints tiers, `pricings: {prompt: [{value, unit, currency, conditions?}], completion: [...]}`,
not the flat `pricing: {prompt, completion}` the discovery read, so no model carried a figure and none a `free`. The fragment below is
that listing, recorded; the code under test names no provider. Plain assertions: `python3 tests/catalogue-zero-price-is-free.py`.

  1. `listing_prices`: a zero tier is a stated zero (free), a paid tier is its price per million, a long-prompt tier does not hide
     a base price, a per-second / per-count unit is no token price, a flat per-token string still reads, no figure stays None
  2. `provider-discover`'s `normalise`: free: True comes out of a stated 0/0 (priced rows get the price fields, others neither)
  3. the account's 402 about ONE model ("only available to accounts with a balance greater than $0") refuses the model, while a plain
     "insufficient balance" 402 is still the account's
"""
import importlib.machinery
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
sys.modules["litellm"] = None

import listing_price                                         # noqa: E402
import plan_limits                                           # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-110s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:400] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def tier(value, unit="perMTokens", **conditions):
    one = {"value": value, "unit": unit, "currency": "USD"}
    if conditions:
        one["conditions"] = {"prompt_tokens": conditions}
    return one


# A recorded fragment: a free model (zero at every tier), a free model with long-prompt tiers, a paid one, a paid one with a free base
# tier, an image model priced per input only, a model priced per second, and one with no price at all.
LISTING = {"data": [
    {"id": "vendor-a/model-free", "context_length": 524288, "pricings": {
        "completion": [tier(0)], "input_cache_read": [tier(0)], "prompt": [tier(0)]}},
    {"id": "vendor-b/flash-free", "context_length": 200000, "pricings": {
        "completion": [tier(0, gte=0, lt=32), tier(0, gte=32)], "prompt": [tier(0, gte=0, lt=32), tier(0, gte=32)],
        "web_search": [{"value": 0, "unit": "perCount", "currency": "USD"}]}},
    {"id": "vendor-c/big", "context_length": 1000000, "pricings": {
        "completion": [tier(10, gte=0, lt=200), tier(15, gte=200)], "prompt": [tier(2, gte=0, lt=200), tier(4, gte=200)]}},
    {"id": "vendor-d/free-base", "pricings": {"completion": [tier(0, gte=0, lt=32), tier(3, gte=32)],
                                               "prompt": [tier(0, gte=0, lt=32), tier(1, gte=32)]}},
    {"id": "vendor-e/image", "pricings": {"prompt": [tier(5)], "input_cache_read": [tier(1.25)]}},
    {"id": "vendor-f/video", "pricings": {"completion": [tier(0.4, "perSecond")], "prompt": [tier(0.1, "perSecond")]}},
    {"id": "vendor-g/unpriced", "context_length": 8192},
    {"id": "vendor-h/flat-free", "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "vendor-i/flat-paid", "pricing": {"prompt": "0.000002", "completion": "0.00001"}},
]}
BY_ID = {m["id"]: m for m in LISTING["data"]}

print("1. what a listing says a model costs")
check("a zero tier prompt and completion is (0, 0)", listing_price.listing_prices(BY_ID["vendor-a/model-free"]) == (0.0, 0.0))
check("zero at every long-prompt tier is (0, 0)", listing_price.listing_prices(BY_ID["vendor-b/flash-free"]) == (0.0, 0.0))
check("a paid model is its base tier per million", listing_price.listing_prices(BY_ID["vendor-c/big"]) == (2.0, 10.0))
check("a zero base tier with a paid tier above it is not free: the cheapest paid tier",
      listing_price.listing_prices(BY_ID["vendor-d/free-base"]) == (1.0, 3.0), listing_price.listing_prices(BY_ID["vendor-d/free-base"]))
check("a price in input only leaves the output unknown", listing_price.listing_prices(BY_ID["vendor-e/image"]) == (5.0, None))
check("a per-second unit is no token price", listing_price.listing_prices(BY_ID["vendor-f/video"]) == (None, None))
check("no figure at all is None, None", listing_price.listing_prices(BY_ID["vendor-g/unpriced"]) == (None, None))
check("a flat per-token zero string is (0, 0)", listing_price.listing_prices(BY_ID["vendor-h/flat-free"]) == (0.0, 0.0))
check("a flat per-token price is per million", listing_price.listing_prices(BY_ID["vendor-i/flat-paid"]) == (2.0, 10.0))
check("a per-thousand-token unit converts", listing_price.tiered_price([tier(0.002, "perKTokens")]) == 2.0)

check("a tier bound printed as a string sorts with the numbers (no TypeError); unreadable is 0",
      listing_price.tiered_price([tier(4, gte="32"), tier(2), tier(3, gte="x")]) == 2.0)
check("string bounds and a missing bound mixed: the tier without a bound is the base",
      listing_price.tiered_price([tier(1, gte="200"), tier(5, gte=None), tier(3, gte="32")]) == 5.0)

print("2. discovery marks a stated zero free and files the price")
path = os.path.join(ROOT, "litellm", "provider-discover")
spec = importlib.util.spec_from_loader("discover_zero", importlib.machinery.SourceFileLoader("discover_zero", path))
discover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(discover)
rows = {r["id"]: r for r in discover.normalise(LISTING, "agg")}
for row in rows.values():
    if discover.stated_free(row):
        row.setdefault("free", True)
check("both zero-priced models are free", rows["vendor-a/model-free"].get("free") is True and rows["vendor-b/flash-free"].get("free") is True)
check("... with their price fields at 0", (rows["vendor-a/model-free"].get("price_in"), rows["vendor-a/model-free"].get("price_out")) == (0.0, 0.0))
check("a paid model is not free and carries its price",
      rows["vendor-c/big"].get("free") is None and (rows["vendor-c/big"].get("price_in"), rows["vendor-c/big"].get("price_out")) == (2.0, 10.0))
check("a model with a paid tier is not free", rows["vendor-d/free-base"].get("free") is None)
check("an input-only price is not free and states no output price", rows["vendor-e/image"].get("free") is None and "price_out" not in rows["vendor-e/image"])
check("a model with no price stays unknown", rows["vendor-g/unpriced"].get("free") is None and "price_in" not in rows["vendor-g/unpriced"])
check("the flat shape still marks its zero free", rows["vendor-h/flat-free"].get("free") is True)
check("the new fields are filled into an existing row", all(f in discover.FILLABLE for f in ("free", "price_in", "price_out")))

print("3. a 402 about one model is the model's, a plain balance 402 is the account's")
ONLY = '{"error":{"code":"reject_no_credit","message":"this model is only available to accounts with a balance greater than $0"}}'
PLAIN = '{"error":{"message":"Insufficient balance. Please top up your account."}}'
KEY = '{"error":{"message":"Invalid API key, balance unknown"}}'
check("'only available to accounts with a balance' refuses that model", bool(plan_limits.model_refusal(402, ONLY)))
check("'insufficient balance' is still the account's", plan_limits.model_refusal(402, PLAIN) == "")
check("a key refusal is still the account's", plan_limits.model_refusal(402, KEY) == "")

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("a listed price of zero is free, in every shape the listing prints it; a model-only 402 refuses the model")
sys.exit(0)
