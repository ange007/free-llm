# -*- coding: utf-8 -*-
"""`litellm/identity-shadow`: its pure comparison functions on small inline fixtures, no gateway, no database, no network.

Plain assertions, no pytest: `python3 tests/identity-shadow.py`. The registry is a small one written to a temporary file (two providers
behind the generic prefix, two plans of one vendor on one host), so the old readers (`provider_map`) and the new ones (`lib/identity.py`)
read the same data. What it cannot show - the live numbers - is what the tool prints on a gateway host.
"""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

with open(os.path.join(ROOT, "litellm", "providers-registry.json"), encoding="utf-8") as handle:
    SHIPPED = json.load(handle)
REGISTRY = {"endpoint": SHIPPED["endpoint"], "model_words": SHIPPED["model_words"], "providers": [
    {"id": "alpha", "prefix": "openai", "api_base": "https://alpha.example/v1"},
    {"id": "beta", "prefix": "openai", "api_base": "https://beta.example/v1", "adapter": {"catalog": {"free_marker": ":gratis"}}},
    {"id": "gamma", "prefix": "openai", "api_base": "https://shared.example/one/v1", "host_owner": True},
    {"id": "delta", "prefix": "openai", "api_base": "https://shared.example/two/v1"}]}
TMP = tempfile.mkdtemp()
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
with open(os.path.join(TMP, "providers-registry.json"), "w", encoding="utf-8") as handle:
    json.dump(REGISTRY, handle)
os.environ["PROVIDER_REGISTRY"] = os.path.join(TMP, "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(TMP, "none.json")

import identity                                              # noqa: E402
import provider_map                                          # noqa: E402

provider_map.reset()
path = os.path.join(ROOT, "litellm", "identity-shadow")
spec = importlib.util.spec_from_file_location("identity_shadow", path, loader=importlib.machinery.SourceFileLoader("identity_shadow", path))
shadow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shadow)

REG = identity.Registry(REGISTRY)
results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def deployment(lane, model, base, **info):
    return {"model_name": lane, "model_info": dict({"id": "id-" + lane}, **info), "litellm_params": {"model": model, "api_base": base}}


def spend(provider, model, base="", calls=3, cost=0.5, mid=""):
    return {"api_base": base, "provider": provider, "custom_llm_provider": provider, "model": model, "model_id": mid, "calls": calls, "spend": cost}


print("-- which provider")
at_alpha, at_beta = deployment("code", "openai/x", "https://alpha.example/v1"), deployment("code-fb1", "openai/x", "https://beta.example/v1")
for found, want in ((at_alpha, "alpha"), (at_beta, "beta")):
    who, diffs = shadow.compare_provider(REG, found["litellm_params"])
    check("`openai/x` at %s: the endpoint names it and no old reader disagrees" % want, who.entry["id"] == want and not diffs, diffs)

row = spend("openai", "m", "https://beta.example/v1")
check("a spend row at a known endpoint agrees with every old reader", not shadow.compare_provider(REG, shadow.spend_params(row), row, [])[1], shadow.compare_provider(REG, shadow.spend_params(row), row, [])[1])
bare = spend("openai", "m")
who, diffs = shadow.compare_provider(REG, shadow.spend_params(bare), bare, [])
check("a spend row with provider `openai` and no base: new says nothing, `service_of` still says the owner of the bare prefix (C6 moves it)",
      who.entry is None and any(kind.startswith("service_of: entry -> nothing") for kind, _ in diffs) and not any(kind.startswith("store_basket_of_params") for kind, _ in diffs), diffs)
owned = spend("openai", "m", "https://shared.example/elsewhere/v1")
who, diffs = shadow.compare_provider(REG, shadow.spend_params(owned), owned, [])
check("a base on a shared host without a path of its own is `host_owner`, with both entries as candidates",
      (who.by, who.entry["id"], sorted(e["id"] for e in who.candidates)) == ("host_owner", "gamma", ["delta", "gamma"]), (who, diffs))
joined = spend("openai", "m", "", mid="id-code")
check("a `model_id` joins the router's deployment", shadow.compare_provider(REG, shadow.spend_params(joined), joined, [at_alpha])[0].entry["id"] == "alpha")

lines, data = shadow.provider_report(REG, [("spend rows", [(shadow.spend_params(r), r, "row") for r in (row, bare, owned)], []),
                                           ("config deployments", shadow.labelled([at_alpha, at_beta]), [at_alpha, at_beta])])
check("the report counts rows and groups differences", data["spend rows"]["rows"] == 3 and data["config deployments"]["kinds"] == {} and
      any("service_of" in kind for kind in data["spend rows"]["kinds"]), data)

lines, data = shadow.store_report(REG, {"bench": ["alpha|m", "nobody|m"]}, {"outcomes": ["openai/x", "alpha/y"]}, [at_alpha, at_beta, deployment("other", "openai/x", "https://alpha.example/v1")])
check("a store key whose basket names no entry is listed", data["store keys"] == {"bench: the basket names no entry": {"n": 1, "calls": 1, "spend": 0.0}}, data)
check("a route with a generic head carried by two providers is counted as such", data["route keys outcomes"] == {"generic head, 2 providers in the config": 1, "named head": 1}, data)

print("-- what is printed")
masked = shadow.mask_url("https://api.example/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1?key=1")
check("an account id in an endpoint is masked, the query dropped", masked == "api.example/client/v4/accounts/<id>/ai/v1", masked)
check("an `os.environ/` base stays as written, a port is kept", shadow.mask_url("os.environ/X_BASE") == "os.environ/X_BASE" and shadow.mask_url("http://127.0.0.1:1234/v1") == "127.0.0.1:1234/v1")

print("-- spend by attribution")
lines, data = shadow.attribution(REG, [row, bare, owned, spend("openai", "n", "https://alpha.example/v1", 1, 2.0)], [])
check("calls and dollars are summed per `Who.by`", data["endpoint"] == {"calls": 4, "dollars": 2.5, "rows": 2} and data["host_owner"]["rows"] == 1 and data["None"]["rows"] == 1, data)
check("the biggest unproven rows are listed, the host only", any("shared.example/elsewhere/v1" in line for line in lines) and not any("?" in line for line in lines), lines)

print("-- price class")
none = types.SimpleNamespace(quota=None, measured=None, free_tier=None)
catalogue = {"models": {"beta": [{"provider": "beta", "id": "m:gratis"}, {"provider": "beta", "id": "m", "price_in": 1, "price_out": 2}]}}
free_zero = deployment("code", "openai/x", "https://alpha.example/v1")
free_zero["litellm_params"].update(input_cost_per_token=0, output_cost_per_token=0)
lines, data = shadow.price_report(REG, none, catalogue, [free_zero, at_beta], {"free_providers": []}, 1.0e9)
check("`row_is_free` reads the class since the switch: the provider's own marker is free to both, no rule differs",
      data["tally"]["last_chance.row_is_free (settled row)"] == [2, 0] and not data["kinds"], (data["tally"], data["kinds"]))
check("a written zero price is free to both, so the two rules agree on it", data["tally"]["last_chance.entry_is_free"] == [2, 0], data["tally"])
check("the quota gate's spent-hold inputs are compared too, and agree", data["tally"]["quota_gate.holds_row free row"] == [2, 0]
      and data["tally"]["quota_gate.holds_row marker"] == [2, 0], data["tally"])
check("a rule whose module is missing is not faked", "last_chance.row_is_free (settled row)" in data["tally"] and "quota.settled_free" not in data["tally"])

print("-- last-chance membership")
cfg = {"model_list": [at_alpha, deployment("code", "openai/y", "https://shared.example/elsewhere/v1")]}
lines, data = shadow.membership_report(REG, cfg, {"last_chance": {"alpha": 1}})
check("a provider marked alone: the exact endpoint agrees", data["live"]["old"] == data["live"]["new"] == 1 and "alpha" not in data["differ"], data)
check("a host-owner deployment is a violation of every entry on the host for the new names and of none for the old rule (frozen in the shadow: `provider_map` is the new one now)",
      set(data["differ"]) >= {"gamma", "delta"} and data["differ"]["gamma"] == [0, 1], data)
check("... and `provider_map.names_of_params` agrees with the new names: the same deployment is every entry of its host",
      {"gamma", "delta"} <= provider_map.names_of_params(cfg["model_list"][1]["litellm_params"]) and shadow.old_names_of_params(cfg["model_list"][1]["litellm_params"]) == set())
check("the frozen old rule still names an exact endpoint's account, and the prefix word of a named route",
      shadow.old_names_of_params({"model": "openai/x", "api_base": "https://alpha.example/v1"}) >= {"alpha"} and shadow.old_names_of_params({"model": "openai/x"}) == set())

print("-- chip keys")
check("the front end's key drops path, tag, `-free`, a date and a precision tail",
      {shadow.chip_key(m, ("fp8",)) for m in ("vendor/Model-X-free", "model-x:free", "Model-X-FP8", "model-x-20260731")} == {"modelx"})
lines, data = shadow.chip_report(REG, {"models": {"alpha": [{"provider": "alpha", "id": "m"}, {"provider": "alpha", "id": "m-free"}]}}, ("fp8",))
check("a model and its `-free` twin are one chip to the front end and two products to the new key", (data["alpha"]["old"], data["alpha"]["new"], data["alpha"]["merged"], data["causes"]) == (1, 2, 1, {"a -free twin": 1}), data)

print("-- registry hash")
lines, data = shadow.hash_report(REGISTRY, None, REGISTRY, {})
check("the gateway's merged registry and `identity.merge_registry` of its file agree; no carried copy is said so", data["merge_equal"] and lines[-1] == "carried copy: not yet published", lines)
lines, data = shadow.hash_report(REGISTRY, None, REGISTRY, dict(REGISTRY, _hash="0" * 64))
check("a carried copy with a wrong hash is DIFFERENT", lines[-1].endswith("DIFFERENT"), lines)

lines, data = shadow.hash_report(REGISTRY, None, REGISTRY, dict(REGISTRY, _hash=identity.registry_hash(REGISTRY), _written=1000), "/elsewhere/copy.json", now=1000 + 3 * 86400)
check("a registry copy written more than a day ago is said to be STALE, and its hash still compares", any("STALE" in line for line in lines) and lines[-1].endswith("equal") and "/elsewhere/copy.json" in lines[-1], lines)
lines, data = shadow.hash_report(REGISTRY, None, REGISTRY, dict(REGISTRY, _hash=identity.registry_hash(REGISTRY), _written=1000), now=1000 + 3600)
check("... a fresh one is not, and the stamp is no part of its hash", not any("STALE" in line for line in lines) and lines[-1].endswith("equal"), lines)
lines, data = shadow.hash_report(REGISTRY, None, REGISTRY, {}, missing="carried copy: not configured")
check("with no registry copy configured the copy is not read from the gateway's own file: the report says so", lines[-1] == "carried copy: not configured" and not data["carried"], lines)

print("-- registry copy setting")
copy_file = os.path.join(TMP, "registry-copy.json")
with open(copy_file, "w", encoding="utf-8") as handle:
    json.dump(dict(REGISTRY, _hash=identity.registry_hash(REGISTRY), _written=1000), handle)
saved = {name: os.environ.pop(name, None) for name in ("IDENTITY_SHADOW_REGISTRY_COPY", "LITELLM_MIRROR")}
os.environ["FREE_LLM_ETC"] = TMP                       # no hooks.env here: only the environment answers


def section_six():
    import contextlib
    import io
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        shadow.main(["--section", "6"])
    return buffer.getvalue()


try:
    check("with no registry copy configured section 6 skips the copy with a note that names the setting",
          shadow.registry_copy_path() == "" and "carried copy: not configured - skipped" in section_six()
          and "IDENTITY_SHADOW_REGISTRY_COPY" in section_six(), section_six())
    os.environ["IDENTITY_SHADOW_REGISTRY_COPY"] = copy_file
    check("IDENTITY_SHADOW_REGISTRY_COPY names the copy that section 6 reads and compares",
          shadow.registry_copy_path() == copy_file and "carried copy %s: stated hash" % copy_file in section_six(), section_six())
    del os.environ["IDENTITY_SHADOW_REGISTRY_COPY"]
    os.environ["LITELLM_MIRROR"] = TMP
    check("compat: LITELLM_MIRROR alone still names the directory the copy is read from",
          shadow.registry_copy_path() == shadow.gateway_store.store_path("providers-registry-merged", directory=TMP), shadow.registry_copy_path())
finally:
    for name, value in saved.items():
        os.environ.pop(name, None)
        if value is not None:
            os.environ[name] = value
    os.environ.pop("FREE_LLM_ETC", None)
print()
print("%d cases, %d failed" % (len(results), results.count(False)))
sys.exit(1 if False in results else 0)
