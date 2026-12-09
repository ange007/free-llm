# -*- coding: utf-8 -*-
"""A provider's model listing is read as its registry entry describes it (`adapter.listing` / `adapter.catalog`, `provider_map.listing`), by one
reader (`listing_price.listed_items`): `model-catalog`, `model-audit` (and the orchestrator's `oh-model-audit`) and `provider-discover` hold no parser of
one provider (provider-map slice 7).

The payloads beside `fixtures/listings/` were recorded on a live gateway on 2026-11-10 (one listing call per provider, keys never
written; each list cut to at most 60 models). `expected.json` is what the hand-written parsers made of them before they were deleted.

Plain assertions: `python3 tests/registry-listing.py`. Claims:
  1. `model-catalog` lists nim, openrouter, google, mistral and groq from the registry alone, row for row what the hand parsers made
     (`price_source` aside: a row now says where a stated price came from); groq's listing prints its paid tier's prices, which are not
     the free account's terms (`prices: false`)
  2. `model-audit` lists the ids the old audit listed, and the ids `provider-discover` reads from the same payload
  3. where and with which key: the description's url, auth and key parameter; an account with no description is listed by nobody
  4. a provider added to the registry with a listing description is listed with no code: an overlay entry is enough
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
FIX = os.path.join(HERE, "fixtures", "listings")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
SCRATCH = tempfile.mkdtemp(prefix="registry-listing-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "registry.local.json")

import provider_map                                          # noqa: E402
import listing_price                                         # noqa: E402

failed = []
PROVIDERS = ("nim", "openrouter", "google", "mistral", "groq")
EXPECTED = json.load(open(os.path.join(FIX, "expected.json"), encoding="utf-8"))
HOSTS = {"integrate.api.nvidia.com": "nim", "openrouter.ai": "openrouter", "generativelanguage.googleapis.com": "google",
         "api.mistral.ai": "mistral", "api.groq.com": "groq", "models.example.test": "nim"}
ASKED = []


def check(claim, ok, detail=""):
    print("  %-128s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:600] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def payload(url, headers=()):
    ASKED.append((url, dict(headers)))
    name = next((n for host, n in HOSTS.items() if host in url), None)
    return json.load(open(os.path.join(FIX, name + ".json"), encoding="utf-8")) if name else {"__error__": "no fixture"}


def tool(name):
    path = os.path.join(ROOT, "litellm", name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


print("1. model-catalog")
catalog = tool("model-catalog")
catalog.get = payload
catalog.key = lambda name: "k-" + name
listers = catalog.registry_listings()
check("the five providers whose functions were deleted are listed by the registry", all(name in listers for name in PROVIDERS), sorted(listers))
check("... and no function of one provider is left", not any(hasattr(catalog, name) for name in ("nim", "openrouter", "google", "mistral", "groq"))
      and set(catalog.PROVIDERS) == {"ollama"})
for name in PROVIDERS:
    rows = [{k: v for k, v in row.items() if k != "price_source"} for row in listers[name]()]
    check("%s: row for row what the hand parser made of the recorded payload (%d models)" % (name, len(rows)), rows == EXPECTED["catalog"][name],
          [r for r in rows if r not in EXPECTED["catalog"][name]][:2])
check("groq's listing prints prices; the registry says they are not the free account's terms: no row is priced",
      any((m.get("pricing") or {}) for m in payload("https://api.groq.com/x")["data"]) and all(r["free"] is None for r in listers["groq"]()))

print("2. model-audit and provider-discover")
audit = tool("model-audit")
audit.get = lambda url, headers=(): payload(url, headers)
audit.key = lambda name: "k-" + name
found = {name: fn()[0] for name, fn in audit.providers().items()}
check("model-audit lists the ids the old audit listed", all(found.get(name) == EXPECTED["audit"][name] for name in PROVIDERS),
      {name: (len(found.get(name) or []), len(EXPECTED["audit"][name])) for name in PROVIDERS})
discover = tool("provider-discover")
for name, rid in (("nim", "nvidia_nim"), ("google", "google"), ("mistral", "mistral"), ("openrouter", "openrouter")):
    ids = sorted(row["id"] for row in discover.normalise(payload(provider_map.listing(name)["url"]), rid, provider_map.listing(name)))
    check("%s: provider-discover reads the same ids from the payload as the audit" % name, ids == found[name], (len(ids), len(found[name])))

print("3. where and with which key")
ASKED.clear()
listers["google"]()
listers["mistral"]()
listers["openrouter"]()
google, mistral, router = ASKED
check("google: its own url, the key as the `key` query parameter, no bearer", google[0].endswith("pageSize=200&key=k-GEMINI_API_KEY")
      and "Authorization" not in google[1])
check("mistral: its chat base + /models, the key as a bearer", mistral[0] == "https://api.mistral.ai/v1/models" and mistral[1].get("Authorization") == "Bearer k-MISTRAL_API_KEY")
check("openrouter: no key at all", "Authorization" not in router[1] and "key=" not in router[0])
check("an account with no description is listed by nobody", provider_map.listing("groq") and provider_map.listing("cerebras") is None
      and "cerebras" not in provider_map.listed_accounts())
catalog.key = lambda name: ""
check("a description that names a key and no key is held: `no key`, nothing asked", catalog.registry_listing("mistral") == {"__error__": "no key"})
catalog.key = lambda name: "k-" + name

print("4. a provider added by registry data alone")
with open(os.environ["PROVIDER_REGISTRY_LOCAL"], "w", encoding="utf-8") as handle:
    json.dump({"providers": [{"id": "fixture-listing", "allowance": "fixture-listing", "class": "openai_compatible", "prefix": "openai",
                              "api_base": "https://models.example.test/v1", "env": ["FIXTURE_LISTING_KEY"], "adapter": {"listing": {}}}]}, handle)
provider_map.reset()
listers = catalog.registry_listings()
rows = listers["fixture-listing"]() if "fixture-listing" in listers else []
check("an overlay entry with `adapter.listing` is listed by model-catalog with no code", len(rows) == len(EXPECTED["catalog"]["nim"])
      and all(r["provider"] == "fixture-listing" for r in rows) and ASKED[-1][0] == "https://models.example.test/v1/models", len(rows))
check("... and by model-audit", "fixture-listing" in audit.providers())
os.remove(os.environ["PROVIDER_REGISTRY_LOCAL"])
provider_map.reset()

check("listed_items: a strip prefix and a method filter apply (an item that names no method is kept)", listing_price.listed_items(
    {"models": [{"name": "models/b", "supportedGenerationMethods": ["embedContent"]}, {"name": "models/c"}]},
    {"root": "models", "id": "name", "strip": "models/", "methods": {"field": "supportedGenerationMethods", "any": ["generateContent"]}})
      == [("c", {"name": "models/c"})])
check("... a plain string is an id, and a payload that is no listing is None", listing_price.listed_items({"data": ["a"]}) == [("a", {"id": "a"})]
      and listing_price.listed_items({"error": "x"}) is None)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall ok")
