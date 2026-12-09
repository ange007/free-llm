# -*- coding: utf-8 -*-
"""One route per deployment: two ids one endpoint and one key accept for one model are one route of the planner.

A provider's own `/v1/models` listed `Qwen3.8-27B` and `Qwen/Qwen3.8-27B` (the second only repeats the family in a directory), so the catalogue held both,
the planner wrote both into the same chains, and the rooms' outcomes were filed in two rows (88 and 67 rooms of one model). A chain with both has one link
fewer than it looks: the same endpoint and the same key answer the same call the same way, and its limit is shared. The identity layer says when two ids are
one deployment (`identity.deployment_key`); the planner then keeps one row per (endpoint, key, deployment) in its pool (`limits.one_per_deployment`), reads the
evidence of every spelling together (outcomes, bench, probe, reliability, latency) and removes a repeat a later pass brings in (`chain._one_per_model`).

Plain assertions, no pytest: `python3 tests/one-route-per-deployment.py`. Nothing under /etc/litellm is read.
"""
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import datetime
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")
import identity                                              # noqa: E402  (the checkout's: `model-plan` puts the installed library ahead of it on the path)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with the store paths redirected under `scratch` (as tests/keep-apart-peer-outside-chain.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_one_route_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    paths = {}
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"), ("HEALTH_FILE", "health.json"),
                           ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"), ("BIG_BENCH", "bench-big.json"),
                           ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"), ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        path = paths[attr] = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module, paths


def row(provider, id_, **more):
    return dict({"provider": provider, "id": id_, "quality": 70.0, "context": 262144, "latency": 1000, "capacity": 2000, "free": True, "tool_call": True,
                 "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}, **more)


scratch = tempfile.mkdtemp(prefix="one-route-")
try:
    module, paths = load_model_plan(scratch)
    limits, chain, evidence = (importlib.import_module("modelplan." + n) for n in ("limits", "chain", "evidence"))
    outcome_rank, state, stores = (importlib.import_module("modelplan." + n) for n in ("outcome_rank", "state", "stores"))

    print("-- the pool keeps one row per (endpoint, key, deployment)")
    bare, repeated = row("hetzner", "Qwen3.8-27B"), row("hetzner", "Qwen/Qwen3.8-27B")
    other = row("hetzner", "Qwen/Qwen3.6-35B-A3B-FP8")
    elsewhere = row("nim", "Qwen3.8-27B")
    pool, said = [repeated, other, bare, elsewhere], []
    kept = limits.one_per_deployment(pool, said.append)
    check("the spelling with no repeated directory stands for both", [r["id"] for r in kept if r["provider"] == "hetzner" and "27B" in r["id"]] == ["Qwen3.8-27B"],
          str([(r["provider"], r["id"]) for r in kept]))
    check("... the other is filed in `_same_as`, and the report says so", bare.get("_same_as") == ["Qwen/Qwen3.8-27B"] and len(said) == 1, str((bare.get("_same_as"), said)))
    check("a different model of the same account stays", other in kept)
    check("the same id at another provider (another endpoint and key) stays", elsewhere in kept and "_same_as" not in elsewhere)
    check("the pool's order is kept (the first row of a group holds its place)", [r["id"] for r in kept] == ["Qwen3.8-27B", "Qwen/Qwen3.6-35B-A3B-FP8", "Qwen3.8-27B"],
          str([r["id"] for r in kept]))
    alone = row("hetzner", "Qwen/Qwen3.8-27B")
    check("a row whose only spelling repeats the directory is kept as listed", limits.one_per_deployment([alone]) == [alone] and "_same_as" not in alone)
    free, paid = row("openrouter", "acme/acme3:free"), row("openrouter", "acme/acme3")
    check("a model and its free twin are two routes", len(limits.one_per_deployment([free, paid])) == 2)
    check("a directory of another owner that starts with the family is not a repeat (a community copy is its own model)",
          len(limits.one_per_deployment([row("modelscope", "Qwen/Qwen3.8-27B"), row("modelscope", "Qwen-Ambassador/Qwen3.8-27B")])) == 2)
    check("a route's own prefix is never a repeated directory in the outcome key",
          limits.canonical_route("gemini/gemini-3.5-flash-lite") == "gemini/gemini-3.5-flash-lite"
          and limits.canonical_route("openai/Qwen/Qwen3.8-27B:free") == "openai/qwen3.8-27b")

    print("-- the rooms' outcomes are one row")
    state.OUTCOME_RANK.clear()
    now = 1_000_000.0
    lanes = {"code": {"openai/Qwen3.8-27B": {"rooms": 88, "merged_rooms": 50, "left_rooms": 5},
                      "openai/Qwen/Qwen3.8-27B": {"rooms": 67, "merged_rooms": 40, "left_rooms": 4},
                      "openai/other-model": {"rooms": 60, "merged_rooms": 20, "left_rooms": 3}}}
    with open(paths["OUTCOMES_FILE"], "w", encoding="utf-8") as handle:
        json.dump({"written": now, "since": {"lane_routes": lanes}}, handle)
    settings = importlib.import_module("modelplan.settings")
    settings.OUTCOMES_FILE = paths["OUTCOMES_FILE"]
    built = outcome_rank.outcome_build({"outcome_rank": "shadow"}, now)
    cells = built["lanes"]["code"]["routes"]
    check("the two spellings are one cell of 155 rooms", cells.get(limits.canonical_route("openai/Qwen3.8-27B"), {}).get("rooms") == 155, str(cells))
    check("... and the lane holds two cells, not three", len(cells) == 2, str(sorted(cells)))
    state.OUTCOME_RANK.update(built)
    check("a row is read by either spelling's key", limits.route_key(bare) == limits.route_key(repeated), "%s %s" % (limits.route_key(bare), limits.route_key(repeated)))
    check("... the share of merged rooms counts both (90 of 155)", outcome_rank.outcome_share(bare, "code") == 90 / 155.0, str(outcome_rank.outcome_share(bare, "code")))
    state.OUTCOME_RANK.clear()
    with open(paths["OUTCOMES_FILE"], "w", encoding="utf-8") as handle:
        json.dump({"written": now, "since": {"lane_routes": {"code": {"openai/Qwen3.8-27B": {"merged_rooms": 2}, "openai/Qwen/Qwen3.8-27B": {"merged_rooms": 3}}}}}, handle)
    lane_rules = importlib.import_module("modelplan.lane_rules")
    check("the merged-room evidence of a lane sums them", list(lane_rules.outcomes_evidence("code", {}, now).values()) == [5], str(lane_rules.outcomes_evidence("code", {}, now)))

    print("-- the evidence of every spelling is read with the row's own")
    kept_row = dict(row("hetzner", "Qwen3.8-27B"), _same_as=["Qwen/Qwen3.8-27B"])
    evidence._big_bench.cache = {"hetzner|Qwen/Qwen3.8-27B": {"tools_ok": True, "tools_path": "proxy:code", "tools_when": "2026-11-01", "tools_rate": 1.0}}
    check("the bench's verdict filed under the other spelling is found", evidence.big_for(kept_row).get("tools_ok") is True, str(evidence.big_for(kept_row)))
    check("... and a row with no sibling does not borrow it", evidence.big_for(row("hetzner", "Qwen3.8-27B")).get("tools_ok") is None)
    yesterday = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1)).isoformat()
    state._JSON_CACHE[settings.RELIABILITY] = {"_meta": {"as_of": "x"}, "_daily": {"providers": {}, "deployments": {"%s/Qwen/Qwen3.8-27B" % stores.prefix_word("hetzner"): {yesterday: [400, 380]}}},
                                               "_latency": {"deployments": {(lambda pm: pm.store_key(pm.written_params("hetzner", "Qwen/Qwen3.8-27B")))(importlib.import_module("provider_map")): {"n": 10, "p50": 4.0, "p95": 9.0, "over60": 0}}}}
    check("its latency is read from the other spelling's row", (evidence.latency_record(kept_row) or {}).get("p95") == 9.0, str(evidence.latency_record(kept_row)))
    check("... and its reliability counts the other spelling's calls", evidence.reliability_record(kept_row)["evidence"] > 0, str(evidence.reliability_record(kept_row)))
    check("`same_ids` lists the row's id first", stores.same_ids(kept_row) == ["Qwen3.8-27B", "Qwen/Qwen3.8-27B"])

    print("-- a chain never holds two links of one deployment")
    lane = types.SimpleNamespace(name="code")
    out = chain._one_per_model(lane, [dict(bare), dict(other), dict(repeated), dict(elsewhere)])
    check("the second spelling is taken out and the rest keeps its order", [(r["provider"], r["id"]) for r in out] ==
          [("hetzner", "Qwen3.8-27B"), ("hetzner", "Qwen/Qwen3.6-35B-A3B-FP8"), ("nim", "Qwen3.8-27B")], str(out))
    check("the pass is the last of `PASSES`", chain.PASSES[-1] is chain._one_per_model)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all one-route-per-deployment checks hold")
sys.exit(0)
