# -*- coding: utf-8 -*-
"""A provider's quirk is registry data with ONE reader (owner, 2026-11-10: close every "decided in more than one place" spot).

What was decided in tools before and is now the registry's, read through `identity` / `provider_map`:
  1. paid is one rule (`identity.paid_row`), next to the price class it reads
  2. a free band is the registry's `free_tier` of an account with a `free_only` meter: its ids (`in_free_band`), the tag an id carries
     (`free_tags`, `without_free_tag`) and the words of its spent 429 (`spent_words`) - no `:free` suffix or wording in a tool
  3. the endpoint a direct call uses and its key variable (`chat_endpoints`): the same URLs and keys the hand tables of the probes held
  4. the sign-in of a connected account (`signin`), a model family's quirk (`model_rules`), a provider's body rules (`body_rules`)
  5. a pool's upstream id (`identity.upstream_id`): its provider's prefix, or a generic one, taken off once - the quota gate's pools as before

Plain assertions, offline: `python3 tests/registry-data-one-reader.py`. The providers named below are the shipped registry's entries used as
fixtures; the code under test names none.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import identity                                              # noqa: E402
import provider_map                                          # noqa: E402
import free_tier                                             # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %s %s%s" % ("ok   " if ok else "FAIL ", claim, "" if ok else "  -> " + str(detail)[:400]))
    if not ok:
        failed.append(claim)


REG = provider_map.load().registry
assert os.path.abspath(identity.__file__).startswith(os.path.abspath(os.path.join(ROOT, "lib"))), identity.__file__   # this checkout's library, not a host's

print("1. paid is one rule")
check("a paid account's free row is not paid; its included, priced and unknown rows are",
      identity.paid_row(True, identity.FREE) is False and all(identity.paid_row(True, c) for c in (identity.INCLUDED, identity.PRICED, identity.UNKNOWN)))
check("a row of an account that is not paid is never paid", not any(identity.paid_row(False, c) for c in (identity.FREE, identity.PRICED, None)))

print("2. a free band is registry data")
band = next(e for e in REG.entries if provider_map.free_band_meters(e))
other = next(e for e in REG.entries if not provider_map.free_band_meters(e) and e.words and e.words[0] not in REG.generic)
route = str(band.get("prefix") or "")
check("an id of the band's own `free_tier` pattern is in the band", provider_map.in_free_band({"model": route + "vendor/model-x:free"}))
check("...so is the band's router id", provider_map.in_free_band({"model": route + "openrouter/free"}))
check("a priced id of the same account is not", not provider_map.in_free_band({"model": route + "vendor/model-x"}))
check("the same suffix at an account with no free band is not a band", not provider_map.in_free_band({"model": other.words[0] + "/vendor/model-x:free"}))
check("...but it is a free route there, as it always was: the band's tag is the vendor's word (`free_route`)",
      provider_map.free_route({"model": other.words[0] + "/vendor/model-x:free"}) and not provider_map.free_route({"model": other.words[0] + "/vendor/x"}))
check("by an account's name, as a probe asks", provider_map.in_free_band_of(band.allowance, "vendor/model-x:free")
      and not provider_map.in_free_band_of(other.allowance, "vendor/model-x:free"))
check("the band's tag is read from its pattern", provider_map.free_tags() == [":free"], provider_map.free_tags())
check("an id meets its priced twin without the tag; any other id is left as it is",
      provider_map.without_free_tag("vendor/model-x:free") == "vendor/model-x" and provider_map.without_free_tag("vendor/model-x") == "vendor/model-x")
words = provider_map.spent_words()
check("the spent band's words are the registry's, for the account and for every account",
      words and provider_map.spent_words(band.allowance) == words and provider_map.spent_words(other.allowance) == [], words)
import re                                                    # noqa: E402
check("...and they match both spellings the aggregator answers", all(any(re.search(w, text, re.I) for w in words) for text in (
    'Rate limit exceeded: free-models-per-day. Add 10 credits', '{"limit_source":"openrouter_free_tier_daily"}')))
check("`free_tier.covers` is `identity.tier_covers`", free_tier.covers(band["free_tier"], "x:free") and not free_tier.covers(band["free_tier"], "x"))

print("3. the endpoint of a direct call")
table = provider_map.chat_endpoints(lambda name: "")
WAS = {"nim": ("https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_NIM_API_KEY"),
       "google": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
       "mistral": ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
       "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
       "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY")}
check("the URLs and key variables the probes' hand tables held come from the registry", all(table.get(k) == v for k, v in WAS.items()),
      {k: table.get(k) for k in WAS})
check("a local runtime is reached at its OpenAI-compatible path, with no key", table.get("ollama") == ("http://127.0.0.1:11434/v1/chat/completions", ""),
      table.get("ollama"))
check("a cloud account (no OpenAI-compatible path) is not in the table", not any(e.get("class") == "cloud_account" and e.allowance in table for e in REG.entries))

print("4. sign-in, a family's quirk, a provider's body")
signed = [e for e in REG.entries if provider_map.signin(e["id"])]
check("the sign-in providers are the entries with `adapter.signin`, each with its verbs",
      signed and all(set(provider_map.signin(e["id"])["verbs"]) >= {"start", "forget", "status"} for e in signed), [e["id"] for e in signed])
check("a keyed provider has no sign-in", provider_map.signin(other["id"]) == {})
check("a registry entry passed as itself is read the same", provider_map.signin(dict(signed[0])) == provider_map.signin(signed[0]["id"]))
quirk = (REG.data.get("model_quirks") or [{}])[0]
check("a family's quirk is found in any deployment string, any case", provider_map.model_rules("x/Vendor/%s-9b" % str(quirk.get("pattern", "?")).upper()) == [quirk])
bodied = [e for e in REG.entries if (e.get("adapter") or {}).get("body")]
check("a provider's body rules are its adapter's, through its route", bodied and provider_map.body_rules({"model": bodied[0].words[0] + "/m"}) == bodied[0]["adapter"]["body"])
check("...and a generic route nobody proves has none", provider_map.body_rules({"model": "openai/m"}) == {})

print("5. a pool's upstream id")
nim = REG.entry("nim")
hetzner = REG.entry("hetzner")
check("a named prefix is taken off once", provider_map.upstream_id({"model": nim.words[0] + "/vendor/x"}) == "vendor/x")
check("a generic prefix at a known endpoint is taken off once, the id's own word stays",
      provider_map.upstream_id({"model": "openai/openai/gpt-oss-x", "api_base": hetzner["api_base"]}) == "openai/gpt-oss-x")
check("a generic prefix nobody proves is taken off too (it names no provider)", provider_map.upstream_id({"model": "openai/x"}) == "x")
check("by an account's name", provider_map.upstream_of("nim", nim.words[0] + "/vendor/x") == "vendor/x" and provider_map.upstream_of("", "vendor/x") == "vendor/x")

print()
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("registry-data-one-reader: all checks hold")
