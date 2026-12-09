# -*- coding: utf-8 -*-
"""`provider_map.publish`: the merged registry (shipped + the host's overlay) written once, with its hash, for the one reader that cannot see the overlay.

Plain assertions, no pytest, no network: `python3 tests/registry-publish.py`. A shipped registry and an overlay are written to a temporary
directory; `read_registry` must be `identity.merge_registry` of the two, `publish` must write that merge plus `_hash` (`identity.registry_hash`)
through the store door (beside the gateway config), say "unchanged" when nothing moved, follow an overlay change, and refuse (loudly) a registry it cannot read - a stale copy
is never written over a good one by a half-read.
"""
import atexit
import json
import os
import shutil
import sys
import time
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
TMP = tempfile.mkdtemp(prefix="registry-publish-")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["PROVIDER_REGISTRY"] = os.path.join(TMP, "providers-registry.json")
os.environ["LITELLM_CONFIG"] = os.path.join(TMP, "config.yaml")        # the gateway store door puts the merged copy beside the config
os.environ.pop("PROVIDER_REGISTRY_LOCAL", None)
os.environ.pop("PROVIDER_REGISTRY_MERGED", None)

import identity                                              # noqa: E402
import provider_map                                          # noqa: E402
import gateway_store                                         # noqa: E402,F401  (the store door `publish` writes through: provider_map finds it loaded, it does not import it)

results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def write(name, data):
    with open(os.path.join(TMP, name), "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def read(name):
    with open(os.path.join(TMP, name), encoding="utf-8") as handle:
        return json.load(handle)


with open(os.path.join(ROOT, "litellm", "providers-registry.json"), encoding="utf-8") as handle:
    SHIPPED = json.load(handle)
write("providers-registry.json", SHIPPED)
OVERLAY = {"providers": [{"id": "fixture_x", "api_base": "https://x.example/v1", "prefix": "fixture_x/"}], "caps": {"extra": 1}}
MERGED = os.path.join(TMP, "providers-registry.merged.json")

check("the merged file is the store door's: beside the gateway config", provider_map.merged_path() == MERGED, provider_map.merged_path())
check("only the registry in the gateway's own directory is the live one (a checkout's or a test's is not published)",
      provider_map.is_live_registry() and provider_map.is_live_registry(os.path.join(TMP, "providers-registry.json")) and not provider_map.is_live_registry("/somewhere/else/providers-registry.json"))
check("with no overlay, `read_registry` is the shipped file", provider_map.read_registry() == SHIPPED)
check("the first publish writes", provider_map.publish() is True and os.path.isfile(MERGED))
first = read("providers-registry.merged.json")
check("... the shipped registry, its hash and the stamp of when", first.pop("_hash") == identity.registry_hash(SHIPPED) and abs(first.pop("_written") - time.time()) < 60 and first == SHIPPED)
check("publishing the same registry again changes nothing", provider_map.publish() is False)
stale = read("providers-registry.merged.json")
stale["_written"] = int(time.time()) - 2 * provider_map.REFRESH_SECONDS
write("providers-registry.merged.json", stale)
check("a copy whose stamp is older than the refresh time is written again, unchanged in content, so its age says the publisher is alive",
      provider_map.publish() is True and time.time() - read("providers-registry.merged.json")["_written"] < 60 and provider_map.publish() is False)

write("providers-registry.local.json", OVERLAY)
check("`read_registry` lays the overlay over the shipped file with `identity.merge_registry`",
      provider_map.read_registry() == identity.merge_registry(SHIPPED, OVERLAY))
check("an overlay change is published", provider_map.publish() is True)
second = read("providers-registry.merged.json")
check("... the merge, with a hash the panel can check", second["_hash"] == identity.registry_hash(second) == identity.registry_hash(identity.merge_registry(SHIPPED, OVERLAY))
      and any(row.get("id") == "fixture_x" for row in second["providers"]) and second["caps"]["extra"] == 1)
check("... and it names the overlay-only provider to a reader that has only this file",
      identity.Registry(second).endpoint("https://x.example/v1/chat/completions").entry["id"] == "fixture_x")
check("the store door wrote it: valid JSON, no temporary file left", not [n for n in os.listdir(TMP) if ".tmp" in n])

os.environ["PROVIDER_REGISTRY_MERGED"] = os.path.join(TMP, "elsewhere.json")
check("`PROVIDER_REGISTRY_MERGED` moves it", provider_map.merged_path() == os.path.join(TMP, "elsewhere.json") and provider_map.publish() is True
      and read("elsewhere.json")["_hash"] == second["_hash"])
del os.environ["PROVIDER_REGISTRY_MERGED"]

write("providers-registry.local.json", ["not", "a", "registry"])
try:
    provider_map.publish()
    check("an overlay that is not a registry is refused, not skipped", False)
except ValueError:
    check("an overlay that is not a registry is refused, not skipped", True)
check("... and the last good copy is left as it was", read("providers-registry.merged.json") == second)

print("\n%d of %d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
