# -*- coding: utf-8 -*-
"""A route-keyed store and the planner's live chain file a deployment under its STORE KEY (`identity.store_key`: `<store name>|<deployment key>`,
the account its address proves), never under a route string two providers share (design 2026-10-20, C7 and C10).

Measured 2026-10-20 and 2026-10-26 on one gateway: `openai/Qwen/Qwen3.8-27B` is served by a free provider and by a last-chance one under one route
string; the planner's pools keyed by that string put the last-chance provider's spent row in the free provider's live link, and every write after it was
refused. The stores the planner reads (the orchestrator's outcomes, the latency and cache-share rows the gateway derives from its log) were keyed the same way.

Plain assertions: `python3 tests/store-keys-identity.py`. Claims:
  1. two providers serving one route string are two store keys; two spellings of one deployment are one; nothing unproven is keyed by guess
  2. the live chain (`ordering._read_live_lanes`) and a candidate row (`limits.row_key`) meet on the store key; a record set by route still matches
  3. the readers: outcomes and merged-room evidence read the store key and the legacy route while it remains (summed, the sign worked out on the sum;
     the store counts 30 days of rooms), latency and cache share the store key alone (their writers rebuild them each run)
  4. the writers: `cache_share.summarise` files a row under its deployment; `plan_gate.stamp_since` keeps a deployment's `since` per store key
  5. ratchet: no planner reader looks a store up by the legacy route alone
"""
import atexit
import json
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
SCRATCH = tempfile.mkdtemp(prefix="store-keys-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "none.json")
sys.modules["litellm"] = None

import provider_map                                          # noqa: E402
import identity                                              # noqa: E402
import plan_gate                                             # noqa: E402
import cache_share                                           # noqa: E402
from modelplan import evidence, limits, ordering, outcome_rank, settings, state      # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-130s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


SHARED = "Qwen/Qwen3.8-27B"
A, B = "hetzner", "modelscope"                      # two registry providers that write the shared id under one route string
row_a, row_b = {"provider": A, "id": SHARED}, {"provider": B, "id": SHARED}

print("1. the key")
route = provider_map.route_prefix(A) + SHARED
key_a, key_b = limits.row_key(row_a), limits.row_key(row_b)
check("the two providers write one route string", route == provider_map.route_prefix(B) + SHARED, route)
check("... and are two store keys, each its own account's", key_a != key_b and key_a.startswith(provider_map.entry_of(A)["id"]) and "|" in key_b, (key_a, key_b))
check("the key a deployment is written with is the key of its row", provider_map.store_key(provider_map.written_params(A, SHARED)) == key_a)
check("two spellings of one deployment are one key (a directory that repeats the family)",
      limits.row_key({"provider": A, "id": "Qwen3.8-27B"}) == key_a, (limits.row_key({"provider": A, "id": "Qwen3.8-27B"}), key_a))
check("a route nobody is proven to serve has no store key (`limits.row_key` falls back to the route as written, never a guess)",
      provider_map.store_key({"model": "openai/x"}) is None and limits.row_key({"provider": "nobody", "id": "x"}) == provider_map.route_prefix("nobody") + "x")
check("the keys a store is read by: the store key first, then the legacy route", limits.store_keys(row_a) == [key_a, limits.route_key(row_a)], limits.store_keys(row_a))

print("2. the live chain")
cfg = {"model_list": [{"model_name": "review", "litellm_params": provider_map.written_params(A, SHARED), "model_info": {"since": 100}},
                      {"model_name": "review-fb1", "litellm_params": provider_map.written_params(B, SHARED), "model_info": {"since": 200}}],
       "router_settings": {"fallbacks": [{"review": ["review-fb1"]}]}}
config = os.path.join(SCRATCH, "config.yaml")
import yaml                                                  # noqa: E402
with open(config, "w", encoding="utf-8") as handle:
    yaml.safe_dump(cfg, handle)
ordering.gateway_store.CONFIG = config
state._PREVIOUS.clear()
check("the live chain is keyed per deployment: one route string of two providers is two members",
      ordering.live_members("review") == [(key_a, 100), (key_b, 200)], ordering.live_members("review"))
check("a row finds its own live position and `since`, not the other provider's",
      (ordering.previous_position("review", row_a), ordering.previous_position("review", row_b)) == (0, 1)
      and ordering.live_since("review", row_b) == 200)
check("`member_rows` gives each live member its own provider's row", ordering.member_rows("review", [row_b, row_a]) == {key_a: row_a, key_b: row_b})
state._PREVIOUS.clear()
state._PREVIOUS.update({"map": {"review": {route: 0}}, "live": {"review": [(route, 7)]}})
check("a live record set by the route string (an older reader, a test) still matches the row", ordering.previous_position("review", row_a) == 0
      and ordering.key_of("review")(row_a) == route and ordering.live_since("review", row_a) == 7)
state._PREVIOUS.clear()

print("3. the readers")
state.OUTCOME_RANK.clear()
state.OUTCOME_RANK.update({"mode": "shadow", "min_rooms": 2, "lanes": {"code": {"rooms": 10, "merged": 5, "routes": {
    key_a: {"rooms": 2, "merged": 2, "left": 0}, limits.route_key(row_a): {"rooms": 3, "merged": 3, "left": 0}}}}})
check("outcomes: the cell under the store key and the legacy route's are summed (no room is lost while the store moves)",
      outcome_rank.outcome_counts(row_a, "code") == (5, 5, 10, 5), outcome_rank.outcome_counts(row_a, "code"))
check("... the sign is worked out on the sum", outcome_rank.outcome_signs(row_a, "code")[0] is not None and outcome_rank.outcome_share(row_a, "code") == 1.0)
state.OUTCOME_RANK.clear()
check("a stored key is kept as written, a legacy route made canonical", limits.stored_key(key_a) == key_a and limits.stored_key(route) == limits.canonical_route(route))
reliability = os.path.join(SCRATCH, "reliability.json")
with open(reliability, "w", encoding="utf-8") as handle:
    json.dump({"_latency": {"deployments": {key_b: {"n": 9, "p95": 40.0}, route: {"n": 99, "p95": 10.0}}}}, handle)
settings.RELIABILITY = reliability
state._JSON_CACHE.clear()
check("latency: the store key alone (the shared route's row is no proven deployment's, so neither provider reads it)", evidence.latency_record(row_b)["p95"] == 40.0
      and evidence.latency_record(row_a) is None, (evidence.latency_record(row_b), evidence.latency_record(row_a)))
nobody = {"provider": "nobody", "id": "x"}
with open(reliability, "w", encoding="utf-8") as handle:
    json.dump({"_latency": {"deployments": {limits.row_key(nobody): {"n": 9, "p95": 33.0}}}}, handle)
state._JSON_CACHE.clear()
check("... a route nothing proves is read by its route as written: the unproven case, how the writer files it",
      evidence._store_names(nobody) == [limits.row_key(nobody)] and (evidence.latency_record(nobody) or {}).get("p95") == 33.0, evidence._store_names(nobody))
snapshot = {"models": [{"model": route, "key": key_b, "held_share": 0.95, "held_calls": 500}, {"model": route, "held_share": 0.1, "held_calls": 500}]}
check("cache share: a row filed under its store key answers for its own deployment; the route row answers for no proven one",
      cache_share.held_class(cache_share.row_of(snapshot, evidence._store_names(row_b))) == 4
      and cache_share.row_of(snapshot, evidence._store_names(row_a)) is None)
check("the latency and cache-share keys of a proven deployment are its store keys only, never a route spelling",
      evidence._store_names(row_a) == [key_a] and all("|" in k for k in evidence._store_names(row_b)), (evidence._store_names(row_a), evidence._store_names(row_b)))

print("4. the writers")
rows = [(route, cache_share.HIT, 300, 300000, 290000, provider_map.base_of(A)), (route, cache_share.HIT, 300, 300000, 10000, provider_map.base_of(B))]
summary = cache_share.summarise(rows, key_of=lambda model, base: provider_map.store_key({"model": model, "api_base": base}))
check("`cache_share.summarise` files two providers of one served string as two rows, each under its store key",
      sorted(m["key"] for m in summary["models"]) == sorted([key_a, key_b]) and all(m["model"] == route for m in summary["models"]), summary["models"])
check("... and with no key function (no identity on the host) under the served string, as before",
      [m["key"] for m in cache_share.summarise(rows)["models"]] == [route])
before = {"model_list": [dict(cfg["model_list"][0], model_name="review"), dict(cfg["model_list"][1], model_name="review")]}
after = {"model_list": [{"model_name": "review-fb2", "litellm_params": provider_map.written_params(B, SHARED)}]}
plan_gate.stamp_since(before, after, 999, provider_map.store_key)
check("`stamp_since` keeps the `since` of the deployment itself, not the first of its route string", after["model_list"][0]["model_info"]["since"] == 200,
      after["model_list"][0].get("model_info"))

print("5. ratchet")
lookups = []
for name in sorted(os.listdir(os.path.join(ROOT, "litellm", "modelplan"))):
    if name.endswith(".py"):
        text = open(os.path.join(ROOT, "litellm", "modelplan", name), encoding="utf-8").read()
        lookups += ["%s: %s" % (name, hit) for hit in re.findall(r"\.get\(_limits\.route_key\([^)]*\)\)", text)]
check("no planner reader looks a route-keyed store up by the legacy route alone (`limits.store_keys` / `stored` / `stored_sum`)", not lookups, lookups)
import inspect                                               # noqa: E402
ev = inspect.getsource(evidence._store_names)
spelled = re.findall(r"prefix_word\(|route_prefix\(provider\) \+ model", ev)
check("the latency and cache-share reader builds no legacy route spelling (`evidence._store_names`: the store key, else the route as written)", not spelled, spelled)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall ok")
