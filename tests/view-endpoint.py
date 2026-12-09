# -*- coding: utf-8 -*-
"""`provider_map.View.at` / `entry_serving`: an endpoint names its entry through `identity.Registry.endpoint`, so the host a request URL spells (capitals, the
scheme's default port, a trailing slash, the request suffix) is the host the registry lists, and a port that is not the default is another provider.

Plain assertions, no pytest, no network: `python3 tests/view-endpoint.py`. The registry is a small one written to a temporary file (two providers on one
host, three local runtimes on one address by port, a base built from a variable), and it declares what the shipped one declares (`endpoint`).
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
    {"id": "alpha", "prefix": "openai", "api_base": "https://alpha.example/v1", "hosts": ["api.alpha.example"]},
    {"id": "beta", "prefix": "openai", "api_base": "https://shared.example/one/v1", "host_owner": True},
    {"id": "gamma", "prefix": "openai", "api_base": "https://shared.example/two/v1"},
    {"id": "local_a", "prefix": "ollama_chat/", "api_base": "http://127.0.0.1:11434", "access": "local"},
    {"id": "local_b", "prefix": "lmstudio/", "api_base": "http://127.0.0.1:1234/v1", "access": "local"},
    {"id": "delta", "api_base": "os.environ/DELTA_API_BASE", "env_derived": {"DELTA_API_BASE": "https://delta.example/accounts/{DELTA_ACCOUNT}/v1"}}]}
TMP = tempfile.mkdtemp()
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
with open(os.path.join(TMP, "providers-registry.json"), "w", encoding="utf-8") as handle:
    json.dump(REGISTRY, handle)
os.environ["PROVIDER_REGISTRY"] = os.path.join(TMP, "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(TMP, "none.json")

import provider_map                                          # noqa: E402

provider_map.reset()
results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def at(url):
    entry = provider_map.load().at(url)
    return entry["id"] if entry else None


check("the exact base", at("https://alpha.example/v1") == "alpha")
check("a request URL under it", at("https://alpha.example/v1/chat/completions") == "alpha")
check("capitals in the host and the scheme", at("HTTPS://Alpha.Example/v1/") == "alpha")
check("the scheme's default port is dropped", at("https://alpha.example:443/v1") == "alpha" and at("alpha.example:443") == "alpha")
check("a listed sub-domain, and a look-alike that is not", at("https://api.alpha.example/anything") == "alpha" and at("https://api.alpha.example.evil.test/v1") is None
      and at("https://beta.alpha.example/v1") is None)
check("a host with no path is its entry's host", at("alpha.example") == "alpha")
check("a shared host with a plan's own path is that plan's", at("https://shared.example/one/v1") == "beta" and at("https://shared.example/two/v1/chat/completions") == "gamma")
check("a shared host with no plan of its own is the host owner's", at("https://shared.example/other") == "beta" and at("shared.example") == "beta")
check("two local runtimes on one address are told apart by port", at("http://127.0.0.1:11434/api/chat") == "local_a" and at("http://127.0.0.1:1234/v1") == "local_b"
      and at("http://127.0.0.1:8080/v1") is None)
check("a base built from a variable: the template and the written form", at("https://delta.example/accounts/abc123/v1/chat/completions") == "delta"
      and at("os.environ/DELTA_API_BASE") == "delta")
check("an address of nobody, an empty one, and a word that is no address", at("https://nobody.example/v1") is None and at("") is None and at(None) is None and at("gpt-4o:free") is None)
view = provider_map.load()
check("an entry found by name and by endpoint is one object", view.by_name["alpha"] is view.at("https://alpha.example/v1") is provider_map.entry_of("alpha"))
check("`entry_serving` is the same answer", provider_map.entry_serving("HTTPS://ALPHA.EXAMPLE:443/v1/chat/completions")["id"] == "alpha" and provider_map.entry_serving("") is None)
check("the answers are cached, not recomputed (the same object comes back)", view.at("https://alpha.example/v1") is view.at("https://alpha.example/v1"))
check("the table of hosts is the registry's now (`View` keeps no copy)", not hasattr(view, "by_host"))

print("\n%d of %d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
