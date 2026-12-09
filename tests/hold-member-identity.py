# -*- coding: utf-8 -*-
"""A live lane member is held as the row of the provider it really is, so the planner never proposes what its own last-chance guard refuses.

Measured 2026-10-26 on one gateway: every `model-plan --apply --write` from 01:10 on was refused - "2 last-chance deployment(s) sit in a lane other
than `last-chance`: review-fb1, plan-fb5: openai/Qwen/Qwen3.8-27B" - and the live config froze for twelve hours. The live `review-fb1` was a FREE
provider's deployment (its `api_base` names it); a provider the owner marks `strong_last` serves the same id under the same `openai/` prefix. Its row,
spent for the day, sat in `state.SPENT_ROWS` - taken out of the pool before the last-chance split, so never split - and `stability.hold_members` keyed
the rows it may put back by the route string alone: the marked provider's spent row answered for the free provider's live link, "stayed" in its place,
and the writer wrote it with the marked provider's endpoint, which the guard (`last_chance.violations`, identity from `litellm_params`) refused.

The fix, one rule on both sides: a live member is matched to a row of the provider its `litellm_params` name (`ordering.live_owners`, by
`provider_map.names_of_params` - the guard's own resolver; `ordering.member_rows`, used by both holds), and the spent rows pass the same doors as the
pool (`preview.build_pool`: scarce, lead-only, last-chance). Plain assertions, nothing under /etc/litellm: `python3 tests/hold-member-identity.py`.

  1. the live member's provider is read from its deployment, not its route string
  2. the hold puts back the free provider's row, never the marked provider's row with the same route; the old route-only keying put back the marked one
  3. the writer's row of what the hold kept passes the last-chance guard; the old one is exactly the refusal measured
  4. the spent rows pass the last-chance split in `build_pool`
"""
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/head-failing.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_hold_identity_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)

    def put(attr, filename):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)

    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"),
                           ("HEALTH_FILE", "health.json"), ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        put(attr, filename)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module


def model(provider, id_, overall, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall}, "bench": None,
           "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


SHARED_ID = "Qwen/Qwen3.8-27B"
FREE, MARKED = "hetzner", "modelscope"           # two registry providers that share the `openai/` prefix
POLICY = {"enabled": ["nim", FREE, MARKED], "last_chance": {MARKED: 1}, "paid": {}, "tiers": {}}

scratch = tempfile.mkdtemp(prefix="hold-identity-")
try:
    module = load_model_plan(scratch)
    import yaml
    provider_map = importlib.import_module("provider_map")
    state, ordering = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.ordering")
    writer, marked = importlib.import_module("modelplan.writer"), importlib.import_module("modelplan.marked")
    plan_gate = importlib.import_module("plan_gate")
    route = provider_map.route_prefix(FREE) + SHARED_ID
    check("the two providers write the same route string for the shared id", route == provider_map.route_prefix(MARKED) + SHARED_ID, route)

    head = model("nim", "vendor/head", 80.0)
    free_row = model(FREE, SHARED_ID, 70.0, _spent=True)
    marked_row = model(MARKED, SHARED_ID, 70.0, _spent=True)
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(POLICY)
    live_head = writer.as_entry("review", head)
    live_link = writer.as_entry("review", free_row, link=True)
    live_link["model_name"] = "review-fb1"
    live = {"model_list": [live_head, live_link], "router_settings": {"fallbacks": [{"review": ["review-fb1"]}]}}
    with open(module.gateway_store.CONFIG, "w", encoding="utf-8") as fh:
        yaml.safe_dump(live, fh)

    # ---- 1. identity -------------------------------------------------------------------------------------------------------------------
    print("1. the live member's provider")
    state._PREVIOUS.clear()
    owners = ordering.live_owners("review")
    key = ordering._route_of(free_row)
    check("the live chain is keyed per deployment (`limits.row_key`): one route string of two providers is two keys, the live link's is the free provider's",
          key != ordering._route_of(marked_row) and key.startswith(FREE + "|") and [member for member, _since in ordering.live_members("review")][1] == key,
          (key, ordering._route_of(marked_row), ordering.live_members("review")))
    check("the live link is read as the free provider's (its endpoint), not as every provider of its route string",
          FREE in (owners.get(key) or ()) and MARKED not in (owners.get(key) or ()), owners)
    rows = ordering.member_rows("review", [head, marked_row, free_row])
    check("`member_rows` gives the live route the free provider's row, whatever order the rows come in",
          rows.get(key) is free_row and ordering.member_rows("review", [head, free_row, marked_row]).get(key) is free_row, rows.get(key))
    check("with only the marked provider's row in sight, the live route has no row (the member leaves; it is not swapped for another provider)",
          key not in ordering.member_rows("review", [head, marked_row]))

    # ---- 2. the hold -------------------------------------------------------------------------------------------------------------------
    print("2. plan_gate.hold_members over those rows")
    said = []
    rules = plan_gate.policy(POLICY)
    members = ordering.live_members("review")

    def hold(pool):
        return plan_gate.hold_members([head], members, pool, ordering._route_of, lambda row: "", lambda a, b: "", rules, time.time(),
                                      said.append, spent=lambda row: bool(row.get("_spent")))

    kept = hold(ordering.member_rows("review", [head, free_row, marked_row]))
    old = hold({ordering._route(row): row for row in [head, free_row, marked_row]})          # the keying before the fix: the route string, last row wins
    check("the spent live link stays listed as the FREE provider's row", [r["provider"] for r in kept] == ["nim", FREE], [r["provider"] for r in kept])
    check("a pool keyed by the route string (the measured fault: the marked provider's row took the place) matches no live member any more",
          [r["provider"] for r in old] == ["nim"], [r["provider"] for r in old])

    # ---- 3. the guard agrees ------------------------------------------------------------------------------------------------------------
    print("3. the writer's guard")

    def proposed(chain):
        rows_out = [writer.as_entry("review", chain[0])]
        for place, row in enumerate(chain[1:], 1):
            entry = writer.as_entry("review", row, link=True)
            entry["model_name"] = "review-fb%d" % place
            rows_out.append(entry)
        return {"model_list": rows_out}

    check("the config the fixed hold proposes passes the last-chance guard", marked.last_chance_violations(proposed(kept), POLICY) == [],
          marked.last_chance_violations(proposed(kept), POLICY))
    check("the chain the old hold proposed (the marked provider's row in the live link's place) is exactly the refusal measured (review-fb1: openai/Qwen/Qwen3.8-27B)",
          marked.last_chance_violations(proposed([head, marked_row]), POLICY) == [("review-fb1", route)], marked.last_chance_violations(proposed([head, marked_row]), POLICY))

    # ---- 4. the spent rows pass the pool's doors -----------------------------------------------------------------------------------------
    print("4. build_pool")
    check("a spent row of a marked provider is split off like any of its rows (`split_by_last_chance`)",
          marked.split_by_last_chance([free_row, marked_row], POLICY)[0] == [free_row])
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "preview.py"), encoding="utf-8") as fh:
        source = fh.read()
    check("`build_pool` passes `SPENT_ROWS` through that split, and through the scarce and lead-only doors, after it splits the pool",
          "_state.SPENT_ROWS[:] = _marked.split_by_last_chance(spent, pol)[0]" in source
          and source.index("_state.SPENT_ROWS[:] = _marked.split_by_last_chance") > source.index("models, lc_models = _marked.split_by_last_chance(models, pol)"))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
