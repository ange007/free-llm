# -*- coding: utf-8 -*-
"""`provider_map` asks `identity` which provider a deployment, a spend row or a name is: the wrappers keep their old names and return shapes, and the
answers are the one rule's (an endpoint first, then a non-generic prefix; a generic prefix nobody proved names nobody; a shared host is the owner's and
never filed).

Plain assertions, no pytest, no network: `python3 tests/provider-map-identity.py`. The registry is a small one written to a temporary file (a provider with
its own prefix, two providers behind the generic prefix, two plans of one vendor on one host with an owner, a base built from a variable).
"""
import atexit
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

with open(os.path.join(ROOT, "litellm", "providers-registry.json"), encoding="utf-8") as handle:
    SHIPPED = json.load(handle)
REGISTRY = {"endpoint": SHIPPED["endpoint"], "providers": [
    {"id": "named", "allowance": "named-free", "prefix": "named_sdk/", "api_base": "https://named.example/v1", "store_basket": "named-store", "aliases": ["named-old"]},
    {"id": "alpha", "prefix": "openai", "api_base": "https://alpha.example/v1"},
    {"id": "beta", "prefix": "openai", "api_base": "https://shared.example/one/v1", "host_owner": True},
    {"id": "gamma", "prefix": "openai", "api_base": "https://shared.example/two/v1"},
    {"id": "delta", "prefix": "openai", "api_base": "os.environ/DELTA_API_BASE", "env_derived": {"DELTA_API_BASE": "https://delta.example/accounts/{DELTA_ACCOUNT}/v1"}}]}
TMP = tempfile.mkdtemp()
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
with open(os.path.join(TMP, "providers-registry.json"), "w", encoding="utf-8") as handle:
    json.dump(REGISTRY, handle)
os.environ["PROVIDER_REGISTRY"] = os.path.join(TMP, "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(TMP, "none.json")

import provider_map as pm                                    # noqa: E402

pm.reset()
results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def params(model, base=None):
    return {"model": model, "api_base": base} if base else {"model": model}


ALPHA, ONE, TWO, SHARED = "https://alpha.example/v1", "https://shared.example/one/v1", "https://shared.example/two/v1", "https://shared.example/other"
DELTA = "https://delta.example/accounts/abc123/v1"

# ---------------------------------------------------------------------------------------------- C5b: entry_of_params, basket_of_params
print("-- entry_of_params, basket_of_params")
ident = lambda entry: entry["id"] if entry else None                                          # noqa: E731
check("a generic prefix at an endpoint is the endpoint's provider", ident(pm.entry_of_params(params("openai/x", ALPHA))) == "alpha" and pm.basket_of_params(params("openai/x", ALPHA)) == "alpha")
check("an endpoint beats a prefix that names another provider", pm.basket_of_params(params("named_sdk/x", ALPHA)) == "alpha")
check("a prefix that names one provider is that provider's (its basket is the allowance), with or without an endpoint",
      pm.basket_of_params(params("named_sdk/x")) == "named-free" and pm.basket_of_params(params("named_sdk/x", "https://unlisted.example/v1")) == "named-free")
check("a generic prefix nobody proved names nobody: no endpoint, an endpoint the registry does not list", pm.basket_of_params(params("openai/x")) is None
      and pm.entry_of_params(params("openai/x", "https://unlisted.example/v1")) is None)
check("a host that two providers share is its owner's (an answer, if only a guess), here and on a request URL", pm.basket_of_params(params("openai/x", SHARED)) == "beta"
      and pm.basket_of_params(params("openai/x", TWO + "/chat/completions")) == "gamma")
check("a router deployment (`litellm_params` inside) is read the same way", pm.basket_of_params({"litellm_params": params("openai/x", ALPHA), "model_name": "code"}) == "alpha")
check("nothing, or a non-mapping, names nobody", pm.basket_of_params(None) is None and pm.basket_of_params({}) is None)

# ---------------------------------------------------------------------------------------------- C5c: deployment_basket
print("-- deployment_basket")
check("the endpoint a hand-written deployment is at names it, whatever its model string: a plan of a shared host by its own path",
      (pm.deployment_basket(params("openai/x", ONE)), pm.deployment_basket(params("openai/x", TWO))) == ("beta", "gamma"))
check("a base built from a variable is told by its written form and by the resolved URL (the router's)", pm.deployment_basket(params("openai/x", "os.environ/DELTA_API_BASE")) == "delta"
      and pm.deployment_basket(params("openai/x", DELTA + "/chat/completions")) == "delta")
check("a prefix that names one provider is its basket; one the registry does not know stays as written", pm.deployment_basket(params("named_sdk/x")) == "named-free"
      and pm.deployment_basket(params("somevendor/x")) == "somevendor")
check("a generic prefix nobody proved gives '' - no endpoint, an unlisted one, and a host that is only the owner's guess",
      [pm.deployment_basket(params("openai/x", base)) for base in (None, "https://unlisted.example/v1", SHARED)] == ["", "", ""])

# ---------------------------------------------------------------------------------------------- C5d: names_of_params
print("-- names_of_params")
named = pm.names_of_params(params("named_sdk/x"))
check("a prefix that names one provider gives every spelling of it (basket, id, former name, prefix word)", {"named-free", "named", "named-old", "named_sdk"} <= named and "alpha" not in named, named)
check("the endpoint decides, not the prefix", pm.names_of_params(params("named_sdk/x", ALPHA)) >= {"alpha"} and not pm.names_of_params(params("named_sdk/x", ALPHA)) & {"named", "named-free"})
check("a host that two providers share is every provider that could be meant (a guard fails closed)", pm.names_of_params(params("openai/x", SHARED)) >= {"beta", "gamma"})
check("a plan of that host by its own path is that provider's alone", pm.names_of_params(params("openai/x", TWO)) >= {"gamma"} and "beta" not in pm.names_of_params(params("openai/x", TWO)))
check("a generic prefix nobody proved names nobody, and neither does an unknown prefix", pm.names_of_params(params("openai/x")) == set() and pm.names_of_params(params("somevendor/x")) == set())
check("the result is a plain set of names, for the guards that intersect it", isinstance(named, set) and all(isinstance(n, str) for n in named))

# ---------------------------------------------------------------------------------------------- C5e: no owner of a bare prefix
print("-- no bare owner; spend rows")
import inspect                                               # noqa: E402

check("a generic prefix names nobody by name: `entry_of`, `basket_of`", pm.entry_of("openai/x") is None and pm.basket_of("openai/x") is None and pm.basket_of("openai") is None)
check("`bare=` is gone from every reader of a name or a deployment", all("bare" not in inspect.signature(getattr(pm, fn)).parameters
                                                                          for fn in ("entry_of", "entry_of_params", "basket_of", "basket_of_params")))
check("`store_basket_of` (a string reader of the store name) is gone; the store name of a deployment stays, for a proven provider only",
      not hasattr(pm, "store_basket_of") and pm.store_basket_of_params(params("named_sdk/x")) == "named-store" and pm.store_basket_of_params(params("openai/x", ALPHA)) == "alpha"
      and pm.store_basket_of_params(params("openai/x", SHARED)) is None and pm.store_basket_of_params(params("openai/x")) is None)
spent = lambda **row: pm.basket_of_spend(dict({"api_base": "", "provider": "", "model": "m"}, **row))      # noqa: E731
check("a spend row is its endpoint's, else its own non-generic provider field, else the head of its route",
      spent(api_base=ALPHA + "/chat/completions", provider="openai") == "alpha" and spent(provider="named_sdk") == "named-free" and spent(model="named_sdk/x") == "named-free")
check("`openai` in the provider field is never explicit: a row with nothing else is nobody's (the caller keeps the field as written)",
      spent(provider="openai") is None and spent(provider="openai", model="x") is None)
check("a spend row joins the router's deployment by its `model_id`",
      pm.basket_of_spend({"model_id": "dep-1", "provider": "openai", "model": "x", "api_base": ""},
                         [{"model_info": {"id": "dep-1"}, "litellm_params": params("openai/x", ALPHA)}]) == "alpha")

# ---------------------------------------------------------------------------------------------- the registry breaks after it was read
print("-- a registry that breaks later")
pm.RECHECK_SECONDS = 0
good = pm.load()
overlay = os.environ["PROVIDER_REGISTRY_LOCAL"]
for broken in (["not", "a", "registry"], {"providers": 5}, {"providers": [{"id": "x"}], "endpoint": {"default_ports": {"https": "not a number"}}}):
    with open(overlay, "w", encoding="utf-8") as handle:
        json.dump(broken, handle)
    check("an overlay that breaks the new view (%s) leaves the last good one in use" % json.dumps(broken)[:40],
          pm.load() is good and pm.basket_of_params(params("openai/x", ALPHA)) == "alpha")
os.remove(overlay)
check("... and the view is built again once the file is whole", pm.basket_of_params(params("openai/x", ALPHA)) == "alpha")

# ---------------------------------------------------------------------------------------------- one reading for every reader (C6: the exact one is gone)
print("-- deployment_basket: one reading")
check("the exact reading is gone: `deployment_basket` takes no `exact`", "exact" not in pm.deployment_basket.__code__.co_varnames)
check("a request URL, the resolved form of an `os.environ/` base and a default port name the provider, as the base written does",
      [pm.deployment_basket(params("openai/x", base)) for base in (ALPHA, ALPHA + "/", ALPHA + "/chat/completions", DELTA, "https://alpha.example:443/v1",
                                                                  "os.environ/DELTA_API_BASE")] == ["alpha", "alpha", "alpha", "delta", "alpha", "delta"])
check("a prefix that names one provider names it, an unknown prefix stays as written, a generic one with no endpoint names nobody",
      pm.deployment_basket(params("named_sdk/x")) == "named-free" and pm.deployment_basket(params("somevendor/x")) == "somevendor"
      and pm.deployment_basket(params("openai/x")) == "")

print("\n%d of %d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
