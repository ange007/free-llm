# -*- coding: utf-8 -*-
"""`lib/identity.py`: which provider, which model and which price class a written route, an endpoint, a spend row, a catalogue row or a store
key names - the corpus every reader of those must agree on.

Plain assertions, no pytest, no network, no files but the repository's own: `python3 tests/identity-corpus.py`. The registry is the shipped
`litellm/providers-registry.json`; a case the shipped data cannot show (a budget account, an overlay-only provider, a listed sub-domain, a
second free marker) is shown with a small registry built in the test. Rows are written in the shape the readers see: a deployment's
`litellm_params`, a router deployment with its `model_info`, a spend-log row (`api_base`, `provider`, `model_id`), a catalogue row
(`provider`, `id`, `price_in`, `price_out`, `free`, `included`), a store key `basket|model`.

It also pins the registry's `model_words` to the lists still written in code (read from the source, so no import has side effects), and that
`lib/identity.py` itself holds no provider name and no word list.
"""
import ast
import copy
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import identity                                              # noqa: E402
import provider_map                                          # noqa: E402
import rating_match                                          # noqa: E402

REGISTRY_PATH = os.path.join(ROOT, "litellm", "providers-registry.json")
with open(REGISTRY_PATH, encoding="utf-8") as handle:
    REGISTRY = json.load(handle)
REG = identity.Registry(REGISTRY)
results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def ident(who):
    return who.entry["id"] if who.entry is not None else None


def deployment(name, model, base, mid=None):
    return {"model_name": name, "model_info": {"id": mid or "id-" + name}, "litellm_params": {"model": model, "api_base": base}}


def small(*rows, **top):
    return identity.Registry(dict({"endpoint": REGISTRY["endpoint"], "providers": list(rows)}, **top))


def base_of(entry_id):
    return REG.entry(entry_id)["api_base"]


NIM, HETZNER, MODELSCOPE = base_of("nim"), base_of("hetzner"), base_of("modelscope")
GO, ZEN = base_of("opencode-go"), base_of("opencode-zen")

# ---------------------------------------------------------------------------------------------- the shipped data
print("-- the registry data")
check("`host_owner` is on one entry, and no entry carries the retired `owns_bare_prefix`",
      len([e for e in REGISTRY["providers"] if e.get("host_owner")]) == 1 and not [e for e in REGISTRY["providers"] if "owns_bare_prefix" in e])
check("`endpoint`: default ports, request suffixes, generic prefixes",
      REGISTRY["endpoint"]["default_ports"] == {"https": 443, "http": 80} and "/chat/completions" in REGISTRY["endpoint"]["request_suffixes"]
      and REGISTRY["endpoint"]["generic_prefixes"] == ["openai"])
check("`model_words` has the eight roles, each a non-empty list",
      sorted(REGISTRY["model_words"]) == sorted(("weights_tail", "serving_tags", "snapshot", "dash_noise", "flat_stem", "rating_variant", "inline_noise", "mode_tail"))
      and all(isinstance(v, list) and v for v in REGISTRY["model_words"].values()))
try:
    identity.Registry({"providers": []})
    check("a registry with no provider is a loud error", False)
except ValueError:
    check("a registry with no provider is a loud error", True)
unique = {}
for entry in REGISTRY["providers"]:
    if entry.get("api_base"):
        unique.setdefault(entry["api_base"], []).append(entry["id"])
broken = []
for base, owners in unique.items():
    who = REG.endpoint(base)
    if len(owners) == 1 and not (ident(who) == owners[0] and who.by in ("endpoint", "env_template") and who.sure):
        broken.append((base, ident(who), who.by))
    if len(owners) > 1 and who.sure:
        broken.append((base, "shared", who.by))
check("every entry's own api_base names it, and a base two entries share names neither", not broken, broken)
check("the generic prefix is `openai`, and a word two entries share is generic too", REG.generic >= {"openai"} and "nvidia_nim" not in REG.generic)

# ---------------------------------------------------------------------------------------------- which provider
print("-- which provider")
route = "openai/Qwen/Qwen3.8-27B"
at_hetzner = identity.of_params(REG, {"model": route, "api_base": HETZNER})
at_modelscope = identity.of_params(REG, {"model": route, "api_base": MODELSCOPE})
check("`openai/Qwen/Qwen3.8-27B` at two bases is two providers, each sure by its endpoint",
      (ident(at_hetzner), ident(at_modelscope)) == ("hetzner", "modelscope") and at_hetzner.sure and at_modelscope.sure and at_hetzner.by == "endpoint")
key_h, key_m = REG.model_key(route, at_hetzner), REG.model_key(route, at_modelscope)
check("... one product `qwen/qwen3.8-27b` and one family", key_h.product == key_m.product == "qwen/qwen3.8-27b" and key_h.family == key_m.family == "qwen3.8-27b", (key_h, key_m))
pools = {(identity.store_name(w), REG.model_key(route, w).product) for w in (at_hetzner, at_modelscope)}
check("... and a pool keyed (store name, product) keeps both", len(pools) == 2, pools)

check("`openai/x` with an unknown base names no provider", identity.of_params(REG, {"model": "openai/x", "api_base": "https://unknown.example/v1"}).entry is None)
check("`openai/x` with no base names none either (there is no bare owner)", identity.of_params(REG, {"model": "openai/x"}) == identity.NONE)
check("a non-generic head names its entry by prefix",
      (lambda w: (ident(w), w.by, w.sure))(identity.of_params(REG, {"model": "nvidia_nim/meta/x"})) == ("nvidia_nim", "prefix", True))
check("a router deployment is read through its `litellm_params`", ident(identity.of_params(REG, deployment("code", route, HETZNER))) == "hetzner")
in_lane, elsewhere = deployment("code-fb1", "openai/x", HETZNER), deployment("chat", "openai/x", MODELSCOPE)
check("a route with no base joins the config: the one provider that carries it", (lambda w: (ident(w), w.by, w.sure))(identity.of_route(REG, "openai/x", [in_lane], "code")) == ("hetzner", "config", True))
check("... the lane's own links first", ident(identity.of_route(REG, "openai/x", [elsewhere, in_lane], "code")) == "hetzner")
ambiguous = identity.of_route(REG, "openai/x", [elsewhere, in_lane], "other")
check("... two providers and no lane to tell them: none, with both as candidates", ambiguous.entry is None and sorted(e["id"] for e in ambiguous.candidates) == ["hetzner", "modelscope"], ambiguous)
check("... no deployment carries it: none", identity.of_route(REG, "openai/x", [], "code").entry is None)
check("... a carrier at an unknown base proves nothing", identity.of_route(REG, "openai/x", [deployment("code", "openai/x", "https://unknown.example/v1")], "code").entry is None)
check("a written route with a non-generic head", ident(identity.of_route(REG, "openrouter/x/y", [], None)) == "openrouter")

row = identity.of_row(REG, {"provider": "openrouter", "id": "xai/grok-x"})
check("an OpenRouter catalogue row `xai/grok-x` is openrouter's, not the direct account's", ident(row) == "openrouter" and row.by == "named" and identity.store_name(row) == "openrouter")
check("the store key `openrouter|deepseek/x` is openrouter's", ident(identity.of_key(REG, "openrouter|deepseek/x")) == "openrouter")
check("a row of the direct account is that account's", ident(identity.of_row(REG, {"provider": "xai", "id": "grok-x"})) == "xai")
check("a row or key with a generic or unknown provider names none", identity.of_row(REG, {"provider": "openai"}).entry is None and identity.of_key(REG, "nobody|m").entry is None)

check("a spend row with provider `openai` and nothing else is not explicit", identity.of_spend(REG, {"provider": "openai", "model": "m"}).entry is None)
check("... with an unknown base, still none", identity.of_spend(REG, {"provider": "openai", "api_base": "https://unknown.example/v1/chat/completions"}).entry is None)
check("... its request URL names the endpoint", ident(identity.of_spend(REG, {"provider": "openai", "api_base": HETZNER + "/chat/completions"})) == "hetzner")
check("... a `model_id` joins the config", ident(identity.of_spend(REG, {"provider": "openai", "model_id": "id-code"}, [deployment("code", route, HETZNER)])) == "hetzner")
check("... an unknown `model_id` joins nothing", identity.of_spend(REG, {"provider": "openai", "model_id": "nope"}, [deployment("code", route, HETZNER)]).entry is None)
routed = next(e for e in REG.entries if identity._word(e.get("prefix")) and identity._word(e.get("prefix")) not in REG.generic)
failed = identity.of_spend(REG, {"model": identity._word(routed["prefix"]) + "/some-model:free", "api_base": "", "provider": ""})
check("a failed call that logged only its route is filed by the route's head", (ident(failed), failed.by) == (routed["id"], "prefix"))
check("... a generic head names nobody", identity.of_spend(REG, {"model": "openai/some-model"}).entry is None)
mixed = identity.of_spend(REG, {"model": identity._word(routed["prefix"]) + "/x", "api_base": HETZNER + "/chat/completions", "provider": "openai"})
check("a failed link's row with one provider's route and another's endpoint is no one's: not sure, both kept as candidates",
      mixed.entry is None and not mixed.sure and sorted(e["id"] for e in mixed.candidates) == sorted([routed["id"], "hetzner"]), mixed)
check("... a route and an endpoint of one provider are sure as before", identity.of_spend(REG, {"model": "nvidia_nim/x", "api_base": NIM + "/chat/completions"}).sure)
check("... a generic head says nothing against the endpoint", identity.of_spend(REG, {"model": "openai/x", "api_base": HETZNER + "/chat/completions"}).sure)
named = identity.of_spend(REG, {"custom_llm_provider": "gemini", "model": "m"})
check("a spend row's own provider field names an entry when it is no generic word", (ident(named), named.by) == ("google", "named"))

CLOUDFLARE = REG.entry("cloudflare")
resolved = "https://api.cloudflare.com/client/v4/accounts/0123abcd/ai/v1"
check("Cloudflare written as `os.environ/...`", (lambda w: (ident(w), w.by, w.sure))(identity.of_params(REG, {"model": "openai/x", "api_base": "os.environ/CLOUDFLARE_API_BASE"})) == ("cloudflare", "endpoint", True))
check("... and as the resolved base (the account id is any one segment)", (lambda w: (ident(w), w.by, w.sure))(identity.of_params(REG, {"model": "openai/x", "api_base": resolved})) == ("cloudflare", "env_template", True))
check("... and as the spend log's request URL", (lambda w: (ident(w), w.by))(identity.of_spend(REG, {"provider": "openai", "api_base": resolved + "/chat/completions"})) == ("cloudflare", "env_template"))
check("... but another API version of that host is only a host guess", (lambda w: (ident(w), w.by, w.sure))(REG.endpoint("https://api.cloudflare.com/client/v4/accounts/0123abcd/ai/v2")) == ("cloudflare", "host", False))

print("-- host spellings")
for what, url in (("capitals and the default port", "https://INTEGRATE.api.nvidia.com:443/v1/"), ("a trailing slash", NIM + "/"), ("the request path", NIM + "/chat/completions"),
                  ("another request path", NIM + "/embeddings"), ("a query", NIM + "?x=1")):
    check("`%s` names nim by its endpoint" % what, (ident(REG.endpoint(url)), REG.endpoint(url).by) == ("nvidia_nim", "endpoint"), REG.endpoint(url))
bare = REG.endpoint("integrate.api.nvidia.com:443")
check("a bare host with the default port is only a host guess", (ident(bare), bare.by, bare.sure) == ("nvidia_nim", "host", False), bare)
check("a path off the base's boundary is a host guess", (REG.endpoint("https://integrate.api.nvidia.com/v1beta").by, REG.endpoint("https://integrate.api.nvidia.com/v1beta").sure) == ("host", False))
for what, url in (("an unlisted `api.` sub-domain", "https://api.integrate.api.nvidia.com/v1"), ("a look-alike domain", "https://integrate.api.nvidia.com.evil.example/v1"),
                  ("the host in a path", "https://evil.example/integrate.api.nvidia.com/v1"), ("443 on http, which is no default", "http://integrate.api.nvidia.com:443/v1"),
                  ("another port", "https://integrate.api.nvidia.com:8443/v1"), ("nothing", ""), ("no address", "https://")):
    check("%s names nobody" % what, REG.endpoint(url).entry is None, REG.endpoint(url))
listed = small({"id": "alpha", "api_base": "https://alpha.example/v1", "hosts": ["api.alpha.example"]}, {"id": "beta", "api_base": "http://beta.example/v1"})
check("a sub-domain matches when an entry's `hosts` lists it", (ident(listed.endpoint("https://api.alpha.example/x")), listed.endpoint("https://api.alpha.example/x").by) == ("alpha", "host"))
check("... and an unlisted one does not", listed.endpoint("https://api.other.alpha.example/x").entry is None)
check("the scheme's default port is dropped (http 80) and only that", ident(listed.endpoint("http://beta.example:80/v1")) == "beta" and listed.endpoint("https://beta.example:80/v1").entry is None)

print("-- local endpoints")
local = {name: REG.endpoint(url) for name, url in (("lmstudio", "http://127.0.0.1:1234/v1"), ("llamacpp", "http://127.0.0.1:8080/v1"), ("ollama", "http://127.0.0.1:11434"))}
check(":1234, :8080 and :11434 are three entries, each sure", all(ident(w) == n and w.sure for n, w in local.items()), local)
check("a request URL under one of them names it", ident(REG.endpoint("http://127.0.0.1:11434/api/chat")) == "ollama" and ident(REG.endpoint("http://127.0.0.1:8080/v1/chat/completions")) == "llamacpp")
check("another port, or another path on a local port, is no endpoint", REG.endpoint("http://127.0.0.1:9999/v1").entry is None and REG.endpoint("http://127.0.0.1:1234/v2").by == "host")
check("`localhost` is only what the entry's `hosts` lists", (ident(REG.endpoint("http://localhost:11434/v1")), REG.endpoint("http://localhost:11434/v1").by) == ("ollama", "host") and REG.endpoint("http://localhost:1234/v1").entry is None)

print("-- two plans on one host")
zen, go = REG.endpoint(ZEN + "/chat/completions"), REG.endpoint(GO)
check("`zen/v1` is the metered plan and `inference/go/openai/v1` the flat one, each by its endpoint", (ident(zen), ident(go), zen.sure, go.sure) == ("opencode_zen", "opencode", True, True), (zen, go))
for url in ("https://opencode.ai/zen/v1beta", "https://opencode.ai/zen/go/v1", "https://OpenCode.ai:443/x", "opencode.ai:443"):
    shared = REG.endpoint(url)
    check("%s is the host owner's, not sure, with both plans as candidates" % url,
          (ident(shared), shared.by, shared.sure, sorted(e["id"] for e in shared.candidates)) == ("opencode", "host_owner", False, ["opencode", "opencode_zen"]), shared)
check("... and a guard sees both names of the shared host", {"opencode-go", "opencode-zen"} <= identity.names_of(REG.endpoint("https://opencode.ai/zen/v1beta")))
check("... but names_of of a sure answer is that one account's", identity.names_of(zen) >= {"opencode-zen", "opencode_zen"} and "opencode-go" not in identity.names_of(zen))
check("a hand-written `openai/x` at `zen/go/v1` is the host owner's, not sure",
      (lambda w: (ident(w), w.by, w.sure))(identity.of_params(REG, {"model": "openai/x", "api_base": "https://opencode.ai/zen/go/v1"})) == ("opencode", "host_owner", False))

print("-- spellings of one account")
nim, nvidia_nim = identity.of_key(REG, "nim|m"), identity.of_key(REG, "nvidia_nim|m")
check("`nim` and `nvidia_nim` are one account", identity.same(nim, nvidia_nim) and identity.account_of(nim) == identity.account_of(nvidia_nim) == "nim")
check("... with every spelling, and the generic prefix is none of them", {"nim", "nvidia_nim"} <= identity.names_of(nim) and "openai" not in identity.names_of(nim))
check("`openrouter-free` is openrouter's", REG.entry("openrouter-free") is REG.entry("openrouter") and ident(identity.of_key(REG, "openrouter-free|m")) == "openrouter")
check("two providers are not one account", not identity.same(nim, identity.of_key(REG, "groq|m")) and not identity.same(nim, identity.NONE))
check("a store name is only given for a sure answer", identity.store_name(nim) == "nim" and identity.store_name(REG.endpoint("opencode.ai:443")) is None)

print("-- the overlay and the hash")
shipped = copy.deepcopy(REGISTRY)
local_file = {"providers": [{"id": "fixture_x", "api_base": "https://x.example/v1", "prefix": "fixture_x/"}, {"id": "hetzner", "api_base": "https://other.example/v1"}],
              "caps": {"extra": 1}}
merged = identity.merge_registry(shipped, local_file)
check("... and leaves its inputs alone", shipped == REGISTRY)
check("an overlay-only provider is seen, and a corrected field replaces the shipped one",
      ident(identity.Registry(merged).endpoint("https://x.example/v1/chat/completions")) == "fixture_x" and ident(identity.Registry(merged).endpoint("https://other.example/v1")) == "hetzner"
      and identity.Registry(REGISTRY).endpoint("https://x.example/v1").entry is None)
published = dict(merged, _hash=identity.registry_hash(merged))
panel = json.loads(json.dumps(published))
check("the panel reads the published file: the hash holds and the answers are the gateway's",
      identity.registry_hash(panel) == panel["_hash"] == identity.registry_hash(merged)
      and ident(identity.Registry(panel).endpoint("https://x.example/v1")) == "fixture_x")
check("the hash does not depend on key order, on `_hash` or on the `_written` stamp", identity.registry_hash(json.loads(json.dumps(merged, sort_keys=True))) == identity.registry_hash(merged)
      == identity.registry_hash(dict(merged, _hash="x", _written=12345)))
check("... and changes with the data", identity.registry_hash(merged) != identity.registry_hash(REGISTRY))

# ---------------------------------------------------------------------------------------------- price
print("-- price class")


def priced(model, base, row=None, **more):
    who = identity.of_params(REG, {"model": "openai/" + model, "api_base": base})
    return identity.price_class(model, who, row, **more)


check("at Go, `minimax-m3.1-flash` is included", priced("minimax-m3.1-flash", GO, {"id": "minimax-m3.1-flash"}) == ("included", "account"))
check("... and its `-free` twin is free (the vendor's marker)", priced("minimax-m3.1-flash-free", GO, {"id": "minimax-m3.1-flash-free"}) == ("free", "marker"))
check("... a prepaid row with `free=True` is included", priced("minimax-m3.1-flash", GO, {"free": True, "_prepaid": True}) == ("included", "row"))
check("... the twin stays free as a prepaid row", priced("minimax-m3.1-flash-free", GO, {"free": True, "_prepaid": True}) == ("free", "marker"))
check("... a stated zero does not make a flat account's model free: it is included, rated at nothing (a call moves no window)", priced("minimax-m3.1-flash", GO, {"price_in": 0, "price_out": 0}) == ("included", "zero_rated")
      and identity.costs_nothing(*priced("minimax-m3.1-flash", GO, {"price_in": 0, "price_out": 0})) and not identity.costs_nothing("included", "account"))
check("a Zen row with a stated price is priced", priced("m", ZEN, {"price_in": 0.4, "price_out": 1.6, "free": False}) == ("priced", "price"))
check("... with no price it is unknown, which policy treats as priced", priced("m", ZEN, {}) == ("unknown", "none"))
check("... its own `-free` marker is free", priced("m-free", ZEN, {}) == ("free", "marker"))
check("... a stated zero is free", priced("m", ZEN, {"price_in": 0, "price_out": 0, "free": True}) == ("free", "price"))
check("a Zen row whose spend is zero is still priced", priced("m", ZEN, {"price_in": 0.4, "price_out": 1.6, "spend": 0}) == ("priced", "price"))
check("a planner-written zero cost pair is a statement unless the row is prepaid",
      priced("m", ZEN, {"litellm_params": {"input_cost_per_token": 0, "output_cost_per_token": 0}}) == ("free", "price")
      and priced("m", ZEN, {"_prepaid": True, "litellm_params": {"input_cost_per_token": 0, "output_cost_per_token": 0}}) == ("included", "row"))
check("a listing's `pricing` pair is read like the catalogue's", priced("m", ZEN, {"pricing": [0, 0]}) == ("free", "price") and priced("m", ZEN, {"pricing": [1, 2]}) == ("priced", "price"))
# 2026-11-10 part two: every free rule reads this function (owner: Copilot's 0x models are `included`, a free flag beside a list price is priced)
check("a free flag beside a stated price above zero is priced (free credits are charged at list); a flag alone decides where nothing is stated, "
      "and a row settled not free stays so on a free account (unknown, never free)",
      priced("m", ZEN, {"price_in": 0.4, "price_out": 1.6, "free": True}) == ("priced", "price") and priced("m", ZEN, {"free": True}) == ("free", "flag")
      and priced("m", ZEN, {"free": False}) == ("unknown", "flag") and priced("m", "https://integrate.api.nvidia.com/v1", {"free": False},
                                                                             free_accounts=("nim",)) == ("unknown", "flag"))
check("a subscription's row flagged free (its 0x model) is included, rated at nothing; it costs nothing, it is never free",
      priced("minimax-m3.1-flash", GO, {"free": True}) == ("included", "zero_rated") and priced("minimax-m3.1-flash", GO, {"free": True, "price_in": 1, "price_out": 1})
      == ("included", "account") and priced("minimax-m3.1-flash", GO, {"model_info": {"free": True}}) == ("included", "zero_rated"))
check("a free band's tag is free at any account (the registry's `free_tier` patterns of a `free_only` meter)",
      REG.free_tags and priced("vendor/m" + REG.free_tags[0], ZEN, {}) == ("free", "tag"))
check("a written deployment's stamped class answers for what a gateway cannot know (kinds, the free accounts), after the facts every reader has",
      priced("m", ZEN, {"model_info": {"price_class": "free"}}) == ("free", "stamped") and priced("m-free", ZEN, {"model_info": {"price_class": "priced"}}) == ("free", "marker"))
check("`store_key`: the account and the deployment's id, two providers of one route string are two, an unsure answer none",
      identity.store_key(identity.of_params(REG, {"model": "opencode_zen/Acme/Acme3-7B", "api_base": ZEN}), "opencode_zen/Acme/Acme3-7B").endswith("|acme3-7b")
      and identity.store_key(identity.NONE, "openai/x") is None)
beyond = identity.of_params(REG, {"model": "openai/m", "api_base": "https://opencode.ai/zen/v1beta"})
check("a row reached through a shared host or no provider is unknown, whatever it says",
      identity.price_class("m-free", beyond, {"free": True}) == ("unknown", "unsure") and identity.price_class("m", identity.NONE, {"price_in": 1, "price_out": 1}) == ("unknown", "unsure"))

budget = small({"id": "budgeted", "api_base": "https://budget.example/v1", "free": False, "adapter": {"quota": {"billing": "free", "meters": [{"unit": "usd"}]}}},
               {"id": "paying", "api_base": "https://paying.example/v1", "free": False, "adapter": {"quota": {"billing": "metered"}}})
who_budget, who_paying = budget.endpoint("https://budget.example/v1"), budget.endpoint("https://paying.example/v1")
check("a budget account's row with spend 0 is free (budget), with or without a list price",
      identity.price_class("m", who_budget, {"price_in": 1, "price_out": 2, "spend": 0}) == ("free", "budget") and identity.price_class("m", who_budget, {}) == ("free", "budget"))
check("a priced account's row with spend 0 is priced", identity.price_class("m", who_paying, {"price_in": 1, "price_out": 2, "spend": 0}) == ("priced", "price"))

SAMBA = REG.entry("sambanova")
covered, other = SAMBA["free_tier"]["models"][0], "not-in-the-tier"
who_samba = REG.endpoint(SAMBA["api_base"])
above = {"price_in": 0.5, "price_out": 1.0, "free": False}
check("a free-tier row above a stated price is free while the tier is open", identity.price_class(covered, who_samba, above, tier_open=True) == ("free", "free_tier"))
check("... and priced when it is closed or unknown", identity.price_class(covered, who_samba, above, tier_open=False) == ("priced", "price") and identity.price_class(covered, who_samba, above) == ("priced", "price"))
check("... a model the tier does not cover stays priced", identity.price_class(other, who_samba, above, tier_open=True) == ("priced", "price"))

marked = identity.Registry(identity.merge_registry(REGISTRY, {"providers": [
    {"id": "openrouter", "adapter": dict(REG.entry("openrouter")["adapter"], catalog={"free_marker": ":free"})}]}))
who_or = marked.endpoint(REG.entry("openrouter")["api_base"])
check("an aggregator's `:free` marker, where its entry states one, is free", identity.price_class("vendor/m:free", who_or, {}) == ("free", "marker") and identity.price_class("vendor/m", who_or, {}) == ("unknown", "none"))
check("... and its free tier covers the same ids while the tier is open", identity.price_class("vendor/m:free", identity.of_key(REG, "openrouter|x"), {"price_in": 1, "price_out": 1}, tier_open=True) == ("free", "free_tier"))

GROQ = REG.entry("groq")
env, who_groq = GROQ["env"][0], REG.endpoint(GROQ["api_base"])
check("a learned kind decides an unpriced row, by the key and the exact id",
      identity.price_class("m", who_groq, {}, kinds={env + "|m": "paid"}) == ("priced", "kind") and identity.price_class("m", who_groq, {}, kinds={env + "|m": {"kind": "free"}}) == ("free", "kind")
      and identity.price_class("other", who_groq, {}, kinds={env + "|m": "free"}) == ("unknown", "none") and identity.price_class("vendor/m", who_groq, {}, kinds={env + "|m": "free"}) == ("unknown", "none"))
check("... and a stated price outranks it", identity.price_class("m", who_groq, {"price_in": 1, "price_out": 1}, kinds={env + "|m": "free"}) == ("priced", "price"))
check("a free account of the owner's list is free, unless the registry calls it metered",
      identity.price_class("m", who_groq, {}, free_accounts=("groq",)) == ("free", "account") and identity.price_class("m", who_groq, {}) == ("unknown", "none")
      and identity.price_class("m", REG.endpoint(ZEN), {}, free_accounts=("opencode-zen",)) == ("unknown", "none"))
check("a local runtime is free", identity.price_class("m", REG.endpoint("http://127.0.0.1:1234/v1"), {}) == ("free", "local"))
check("a row may be passed as the subject", identity.price_class({"id": "m-free", "price_in": 1}, zen) == ("free", "marker"))

# ---------------------------------------------------------------------------------------------- model
print("-- which model")


def key(model, who=None):
    return REG.model_key(model, who)


check("`x:online` and `x` are two products and one family", key("x:online").product != key("x").product and key("x:online").family == key("x").family == "x")
check("`vendor/x` and `x` at one provider are two products, one family", key("vendor/x", who_groq).product == "vendor/x" and key("x", who_groq).product == "x" and key("vendor/x").family == key("x").family)
check("`x-2.5` and `x-25` are two families (flat alone would merge them)", key("x-2.5").family != key("x-25").family and key("x-2.5").flat() == key("x-25").flat())
check("`x-20261001` and `x` are one line, two products", key("x-20261001").line == key("x").line == "x" and key("x-20261001").product != key("x").product)
check("... the tier tag stays on the line", key("x-20261001:free").line == "x:free" != key("x").line)
check("`x`, `x-fp8`, `x-nvfp4`, `x-mxfp4` are one family", {key(m).family for m in ("x", "x-fp8", "x-nvfp4", "x-mxfp4", "x-q4km", "x-fp8-instruct")} == {"x"})
check("`x-70b-instruct-fp8-fast` and `x-70b-instruct-turbo` are the weights of `x-70b`", {key(m).family for m in ("x-70b", "x-70b-instruct-fp8-fast", "x-70b-instruct-turbo", "x-70b-it-turbo")} == {"x-70b"})
check("... but a mode or a bare `fast`/`turbo` is another line: `x-thinking`, `x-fast`, `x-turbo` keep their word", len({key(m).family for m in ("x", "x-thinking", "x-fast", "x-turbo")}) == 4)
check("`x-8b` and `x-70b` are two families", key("x-8b").family != key("x-70b").family)
check("a model and its `-free` twin are two products, two lines and one family", key("m").product != key("m-free").product and key("m").line != key("m-free").line and key("m").family == key("m-free").family)
check("the route prefix the entry writes is taken off the product, and no other",
      key("opencode_go/m", REG.endpoint(GO)).product == "m" and key("openai/m", REG.endpoint(GO)).product == "m" and key("xai/grok-x", row).product == "xai/grok-x")
check("`flat()` is for index matching: letters and digits of the family", key("Vendor/X-1.5-FP8").flat() == "x15")
check("with no registry only `canon` applies", identity.model_key("x-fp8").family == "x-fp8" and identity.model_key("X:Online").product == "x:online")

# ---------------------------------------------------------------------------------------------- the words still in code
print("-- model_words against the lists in code")


def source_value(path, name, func=None):
    """The literal assigned to `name` in a source file (the first argument of `re.compile(...)` when it is one), or the tuple of `func`'s `in (...)` test."""
    with open(os.path.join(ROOT, path), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    if func:
        node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == func)
        return next(ast.literal_eval(c.comparators[0]) for c in ast.walk(node) if isinstance(c, ast.Compare) and isinstance(c.ops[0], ast.In) and isinstance(c.comparators[0], ast.Tuple))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            value = node.value
            return ast.literal_eval(value.args[0] if isinstance(value, ast.Call) else value)
    raise KeyError(name)


WORDS = REGISTRY["model_words"]
check("`weights_tail` is rating_match.QUANT", source_value("litellm/rating_match.py", "QUANT") == "^(-(%s))+$" % "|".join(WORDS["weights_tail"]) and rating_match.QUANT.pattern == "^(-(%s))+$" % "|".join(WORDS["weights_tail"]))
check("`snapshot` is rating_match.SNAPSHOT", rating_match.SNAPSHOT.pattern == "(-(%s))+$" % "|".join(WORDS["snapshot"]))
check("`serving_tags` is the tuple `canon` drops", tuple(source_value("litellm/rating_match.py", None, "canon")) == tuple(WORDS["serving_tags"]), source_value("litellm/rating_match.py", None, "canon"))
check("`dash_noise` is the planner's _NOISE_TAIL", source_value("litellm/modelplan/settings.py", "_NOISE_TAIL") == "(?:-(?:%s))+$" % "|".join(WORDS["dash_noise"]))
check("`flat_stem` is the planner's _FLAT_QUANT", source_value("litellm/modelplan/settings.py", "_FLAT_QUANT") == "(?:%s)+$" % "|".join(WORDS["flat_stem"]))
check("`rating_variant` is QUANT_VARIANT_SUFFIXES", tuple(source_value("litellm/modelplan/settings.py", "QUANT_VARIANT_SUFFIXES")) == tuple(WORDS["rating_variant"]))
check("`rating_variant` is rating_match.RATING_VARIANT (the tags an index key carries for the same weights)",
      tuple(source_value("litellm/rating_match.py", "RATING_VARIANT")) == tuple(WORDS["rating_variant"]))
check("`inline_noise` is rating_match.INLINE and `mode_tail` is rating_match.MODE",
      tuple(source_value("litellm/rating_match.py", "INLINE")) == tuple(WORDS["inline_noise"]) and tuple(source_value("litellm/rating_match.py", "MODE")) == tuple(WORDS["mode_tail"]))
check("`inline_noise` words are weights-tail words too, and no `mode_tail` word is one (a mode is not the same weights)",
      set(WORDS["inline_noise"]) <= set(WORDS["weights_tail"]) and not set(WORDS["mode_tail"]) & set(WORDS["weights_tail"]))
check("the roles are kept apart: `preview` is noise but not a weights tail, `it` is no flat stem",
      "preview" in WORDS["dash_noise"] and "preview" not in WORDS["weights_tail"] and "it" in WORDS["dash_noise"] and "it" not in WORDS["flat_stem"] and "it" not in WORDS["rating_variant"])

# ---------------------------------------------------------------------------------------------- one deployment, several spellings
print("-- deployment_key: the ids one endpoint accepts for one deployment")
dkey = identity.deployment_key
check("a directory that only repeats the family is no part of the deployment", dkey("Qwen/Qwen3.8-27B") == dkey("Qwen3.8-27B") == "qwen3.8-27b", dkey("Qwen/Qwen3.8-27B"))
check("... with a one- or two-letter word after it (`-ai`)", dkey("deepseek-ai/DeepSeek-V4-Pro") == "deepseek-v4-pro")
check("... or those letters run on to the family's (`mistralai/mistral-large`: the review of 2026-11-04 found it missed)",
      dkey("mistralai/mistral-large-4-0") == dkey("mistral-large-4-0") == "mistral-large-4-0" and dkey("openai/mistralai/Mistral-Large-4-0") == "openai/mistral-large-4-0")
check("... but not three or more (`stepfun/step-5`, `acmefun/acme3`: another owner)", dkey("stepfun/step-5-preview") == "stepfun/step-5-preview" and dkey("acmefun/acme3") == "acmefun/acme3")
check("a directory that names another owner stays: another family, a longer word after the family, another word first",
      (dkey("google/gemma-3-27b"), dkey("openai/gpt-oss-120b"), dkey("unsloth/Qwen3-8B"), dkey("Qwen-Ambassador/Qwen3.8-27B"), dkey("meta-llama/Llama-3.3-70B"), dkey("stepfun-ai/step-5-preview")) ==
      ("google/gemma-3-27b", "openai/gpt-oss-120b", "unsloth/qwen3-8b", "qwen-ambassador/qwen3.8-27b", "meta-llama/llama-3.3-70b", "stepfun-ai/step-5-preview"))
check("a family of less than four letters is no repeat", dkey("ab/abc-1") == "ab/abc-1" and dkey("abc/abc-1") == "abc/abc-1")
check("the precision, a snapshot and the tier tag stay: those are other deployments",
      len({dkey("Qwen/Qwen3.6-35B-A3B"), dkey("Qwen/Qwen3.6-35B-A3B-FP8"), dkey("acme/acme3-0731"), dkey("acme/acme3"), dkey("acme/acme3:free")}) == 5)
check("a route as written is read the same way, its prefix a directory of its own", dkey("openai/Qwen/Qwen3.8-27B") == dkey("openai/Qwen3.8-27B") == "openai/qwen3.8-27b")
hz = identity.of_params(REG, {"model": "openai/Qwen/Qwen3.8-27B", "api_base": HETZNER})
check("with the entry it names, the route prefix it writes comes off first", dkey("openai/Qwen/Qwen3.8-27B", hz) == dkey("Qwen3.8-27B", hz) == "qwen3.8-27b")
check("only the directory next to the name is looked at", dkey("a/b/Qwen/Qwen3-8B") == "a/b/qwen3-8b" and dkey("Qwen/x/Qwen3-8B") == "qwen/x/qwen3-8b")
check("nothing to take off in a bare id or an empty one", dkey("") == "" and dkey(None) == "" and dkey("model") == "model")

# ---------------------------------------------------------------------------------------------- the module holds no names
print("-- lib/identity.py holds no provider name and no word list")
with open(os.path.join(ROOT, "lib", "identity.py"), encoding="utf-8") as handle:
    source = handle.read()
tree = ast.parse(source)
docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body
        and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
names = set()
for entry in REGISTRY["providers"]:
    names |= {str(entry["id"]), str(entry.get("allowance") or ""), str(entry.get("store_basket") or "")} | set(entry.get("aliases") or [])
    names |= {str(entry.get(k) or "").strip("/") for k in ("prefix", "route_prefix")}
names -= {""}
check("no string literal is a provider's id, basket, alias or prefix", not [s for s in literals if s in names], [s for s in literals if s in names])
words = {w for role in WORDS.values() for w in role}
lists = [n for n in ast.walk(tree) if isinstance(n, (ast.List, ast.Tuple, ast.Set))]
word_lists = [[e.value for e in n.elts if isinstance(e, ast.Constant)] for n in lists]
check("no list, tuple or set literal holds two of the model words", not [w for w in word_lists if len([x for x in w if x in words]) >= 2], word_lists)
check("no string is an alternation of words", not [s for s in literals if len(re.findall(r"[A-Za-z0-9]+(?:\|[A-Za-z0-9]+){2,}", s))], [s for s in literals if "|" in s])
imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
check("stdlib and key_slots only, no file, environment or process", imported <= {"collections", "fnmatch", "hashlib", "json", "re", "urllib.parse", "key_slots"}
      and not re.search(r"\bopen\(|\bos\.|subprocess|getenv", source.replace("os.environ/", "")), imported)       # `os.environ/X` is how a config writes a value, not a read
check("the module stays small (625 since paid_row, tier_covers and upstream_id moved in; 708 since the free band's tags, the zero-rated class, "
      "`costs_nothing` and `store_key` moved in, 2026-11-10 part two; 716 since `set_names` took the place of the import of `rating_match`, 2026-11-21)", len(source.splitlines()) <= 716, len(source.splitlines()))

print()
print("%d cases, %d failed" % (len(results), results.count(False)))
sys.exit(1 if False in results else 0)
