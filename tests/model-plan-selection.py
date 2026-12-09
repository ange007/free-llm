# -*- coding: utf-8 -*-
"""`model-plan`'s pure selection functions: given a fixture catalogue and a fixture policy, does the
planner pick what the lane actually needs - never load `/etc/litellm/*`, the real catalogue on a live
gateway.

Ported from the orchestrator's `tests/test_model_plan_selection.py`: `fast`
was headed by `mistral/mistral-code-fim-latest`, a fill-in-the-middle completion model with no chat
lane use at all; `bulk` (a throughput lane) was headed by the single largest model in the fleet with no
fallback. Every claim here targets one of the invariants that gap violated, on `model-plan`'s own
functions - `denied`, `chain_for` (via `plan_lane`), `is_fim_only` and `pinned_head` - imported from the
real file with `_load_model_plan` below (a fresh module per run, every `/etc/litellm/*` path constant
redirected under a scratch directory), so a change to the real selection logic is what this exercises.

Not every claim the orchestrator's suite makes is repeated here - this is the subset that fits one script,
following this repository's own test style (`tests/guard-state-machine.py`): plain assertions, no
pytest, `python3 tests/model-plan-selection.py` runs it directly.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
# The tools import their helpers by bare name: lib/ (tool_probe, budget_gate, ...) and the modules and
# package beside the tools. install.sh puts them where a host looks; a checkout names them here.
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))   # not whatever a host has at /etc/litellm
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module, every `/etc/litellm/*` path constant redirected under `scratch` -
    mostly to files that do not exist there, which every reader here treats as "nothing measured yet"."""
    # `model-plan` is the entry of the `modelplan` package: a path constant is read in the module that owns it
    # (`modelplan/moves.json` says which), so the redirect is set there as well as on the entry.
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_test_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)

    def put(attr, filename):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)

    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"),
                           ("TOKENS", "tokens.json"), ("HEALTH_FILE", "health.json"),
                           ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"),
                           ("ENV_FILE", ".env"), ("STEPPED_OFF", "stepped-off.json"),
                           ("QUALITY_INDEX", "quality-index.json"), ("OUTCOMES_FILE", "model-outcomes.json"),
                           ("ROOM_WINDOW_FILE", "room-window.json")):
        put(attr, filename)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module


def _model(provider, id_, quality=70.0, context=100000, latency=1000, capacity=1000,
           free=True, tool_call=True, categories=None, bench=None, checked=None, **extra):
    row = {
        "provider": provider, "id": id_, "quality": quality, "context": context, "latency": latency,
        "capacity": capacity, "free": free, "tool_call": tool_call, "categories": categories or {},
        "bench": bench, "checked": checked, "price_in": 0.0, "price_out": 0.0, "probe_slow": False,
    }
    row.update(extra)
    return row


def _pol(**overrides):
    pol = {
        "enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"],
        "paid": {}, "paid_tiers": [], "paid_fallback_only": [], "require_tool_calls": [],
        "midchain_unsafe": [],
        "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
        "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {},
        "tiers": {
            "fast": {"want": "speed", "request_tokens": 6000, "min_quality": 30},
            "bulk": {"want": "throughput", "request_tokens": 6000, "min_quality": 35},
        },
    }
    pol.update(overrides)
    return pol


FAST = {"want": "speed", "request_tokens": 6000, "min_quality": 30}
BULK = {"want": "throughput", "request_tokens": 6000, "min_quality": 35}


def _plan(module, name, tier, models, pol):
    picked, _full = module.plan_lane(name, tier, models, pol)
    return picked


scratch = tempfile.mkdtemp(prefix="model-plan-selection-")
try:
    # ---- FIM-only models never lead a chat lane -------------------------------------------------------
    module = load_model_plan(scratch)
    check("is_fim_only matches the measured model and its shape",
          module.is_fim_only({"id": "mistral-code-fim-latest"})
          and module.is_fim_only({"id": "some-vendor/other-fim-model"})
          and not module.is_fim_only({"id": "codestral-latest"})
          and not module.is_fim_only({"id": "infimum-7b"}))

    module = load_model_plan(scratch)
    fim = _model("mistral", "mistral-code-fim-latest", quality=None)
    for tier_name, tier in (("fast", FAST), ("bulk", BULK)):
        reason = module.denied(fim, tier_name, _pol())
        check("denied() refuses a FIM model on %s" % tier_name, bool(reason) and "FIM" in reason)

    module = load_model_plan(scratch)
    fim = _model("mistral", "mistral-code-fim-latest", quality=None, latency=200)
    chat = _model("mistral", "mistral-code-latest", quality=55, latency=900)
    picked = _plan(module, "fast", FAST, [fim, chat], _pol())
    ids = [m["id"] for m in picked]
    check("fast never seats a FIM model even as the only fast candidate measured ok",
          "mistral-code-fim-latest" not in ids and "mistral-code-latest" in ids, str(ids))

    # ---- deny / refusal: never chosen ------------------------------------------------------------------
    module = load_model_plan(scratch)
    banned = _model("nim", "banned-model", quality=99, latency=100, capacity=57600)
    ok = _model("mistral", "ok-model", quality=60, latency=900, capacity=2000)
    pol = _pol(deny={"banned-model": "measured refusing us"})
    picked = _plan(module, "bulk", BULK, [banned, ok], pol)
    ids = [m["id"] for m in picked]
    check("a policy-denied model is never the head even when it scores highest",
          "banned-model" not in ids and ids and ids[0] == "ok-model", str(ids))

    module = load_model_plan(scratch)
    refusing = _model("nim", "refusing-model", quality=95, latency=100, capacity=57600)
    ok = _model("mistral", "ok-model", quality=55, latency=900, capacity=2000)
    with open(module.PROBE_STORE_FILE, "w", encoding="utf-8") as fh:
        import time
        json.dump({"nim|refusing-model": {"ok": False, "error": "402 Payment required",
                                          "ts": time.time()}}, fh)
    picked = _plan(module, "bulk", BULK, [refusing, ok], _pol())
    ids = [m["id"] for m in picked]
    check("a model the last probe refused is never chosen",
          "refusing-model" not in ids and ids and ids[0] == "ok-model", str(ids))

    module = load_model_plan(scratch)
    mute = _model("nim", "no-tools", quality=95, latency=100, capacity=57600, tool_call=False)
    ok = _model("mistral", "ok-model", quality=55, latency=900, capacity=2000)
    picked = _plan(module, "bulk", BULK, [mute, ok], _pol())
    check("a model that cannot call tools is never chosen",
          "no-tools" not in [m["id"] for m in picked])

    # ---- the lane's own objective decides the head ------------------------------------------------------
    module = load_model_plan(scratch)
    slow_smart = _model("nim", "slow-smart-90b", quality=90, latency=8000, capacity=5000)
    fast_small = _model("mistral", "fast-small-8b", quality=55, latency=300, capacity=5000)
    picked = _plan(module, "fast", FAST, [slow_smart, fast_small], _pol())
    check("fast leads with the low-latency model, not the merely-higher-quality one",
          bool(picked) and picked[0]["id"] == "fast-small-8b",
          str([m["id"] for m in picked]))

    module = load_model_plan(scratch)
    giant_slow = _model("nim", "nemotron-3-ultra-550b-fake", quality=45, latency=5000, capacity=57600)
    small_fast = _model("nim", "nemotron-3-small-30b-fake", quality=45, latency=500, capacity=57600)
    picked = _plan(module, "bulk", BULK, [giant_slow, small_fast], _pol())
    check("bulk leads with the faster model when quality and capacity tie",
          picked[0]["id"] == "nemotron-3-small-30b-fake", str([m["id"] for m in picked]))

    # ---- every chat lane survives one provider -----------------------------------------------------------
    module = load_model_plan(scratch)
    pool = [
        _model("nim", "nim-model", quality=60, latency=900, capacity=57600),
        _model("mistral", "mistral-model", quality=55, latency=850, capacity=2000),
        _model("groq", "groq-model", quality=50, latency=400, capacity=1000),
        _model("openrouter-free", "or-model:free", quality=48, latency=1200, capacity=1000),
    ]
    for name, tier in (("fast", FAST), ("bulk", BULK)):
        picked = _plan(module, name, tier, [dict(m) for m in pool], _pol())
        providers = {m["provider"] for m in picked}
        check("%s gets at least two deployments and two providers when the inputs offer them" % name,
              len(picked) >= 2 and len(providers) >= 2,
              "picked=%s providers=%s" % ([m["id"] for m in picked], providers))

    # ---- capacity is honoured -------------------------------------------------------------------------
    module = load_model_plan(scratch)
    tier = dict(BULK, min_capacity=10000)
    thin = _model("nim", "thin-allowance", quality=80, latency=500, capacity=50)
    ample = _model("mistral", "ample-allowance", quality=55, latency=900, capacity=20000)
    picked = _plan(module, "bulk", tier, [thin, ample], _pol())
    check("a model below the tier's own capacity need is demoted behind one that clears it",
          bool(picked) and picked[0]["id"] == "ample-allowance", str([m["id"] for m in picked]))

    # ---- pins -----------------------------------------------------------------------------------------
    module = load_model_plan(scratch)
    module.POLICY_CACHE.clear()
    module.POLICY_CACHE.update({"pin_head": {"plan-fb4": {"model": "minimax/minimax-m3:free"}}})
    entries = [{"model_name": "plan-fb4", "litellm_params": {"model": "minimax/minimax-m3:free"}},
               {"model_name": "plan-fb5", "litellm_params": {"model": "other/model"}}]
    check("pinned_head returns the pinned entry by model name",
          module.pinned_head("plan-fb4", entries) is entries[0])

    module = load_model_plan(scratch)
    module.POLICY_CACHE.clear()
    module.POLICY_CACHE.update({"pin_head": {"plan-fb4": {"model": "minimax/minimax-m3:free",
                                                          "until": "2020-01-01"}}})
    entries = [{"model_name": "plan-fb4", "litellm_params": {"model": "minimax/minimax-m3:free"}}]
    check("pinned_head ignores an expired pin", module.pinned_head("plan-fb4", entries) is None)

    # ---- a degraded lane says what its pool holds at the bar and why none of it leads ---------------------
    CODE = {"want": "quality", "request_tokens": 70000, "min_quality": 40, "rating_category": "coding"}

    def _code_pool(module, slow_p95):
        # the latency store files a deployment under its store key, not its route string (35432de, 8b9f6f0: "latency and cache share read the store key alone")
        route = module.provider_map.store_key(module.provider_map.written_params("nim", "strong-model"))
        with open(module.RELIABILITY, "w", encoding="utf-8") as fh:
            json.dump({"_latency": {"deployments": {route: {"n": 30, "p50": 8.0, "p95": slow_p95}}}}, fh)
        return [
            _model("nim", "strong-model", quality=70, context=262144, capacity=57600, categories={"coding": 77.0}),
            _model("mistral", "strong-tiny-allowance", quality=70, context=262144, capacity=20, categories={"coding": 72.0}),
            _model("groq", "strong-small-requests", quality=70, context=262144, capacity=1000, categories={"coding": 70.0}),
            _model("openrouter-free", "weak-fast", quality=44, context=262144, capacity=1000, categories={"coding": 44.0}),
        ]

    code_pol = _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE)})
    module = load_model_plan(scratch)
    pool = _code_pool(module, slow_p95=88.0)
    picked, _full = module.plan_lane("code", CODE, pool, code_pol)
    check("the weak fast model heads code while the strong ones cannot", picked and picked[0]["id"] == "weak-fast",
          str([m["id"] for m in picked]))
    audit = module.supply_audit("code", CODE, pool, code_pol, bar=55)
    check("the audit counts the routes rated at the bar, the refused and the eligible",
          (audit["routes"], audit["refused"], audit["fit"], audit["lead"], audit["capacity"]) == (3, 1, 2, 0, 0), str(audit))
    check("it names the latency bound, the daily allowance and the request cap that keep them out",
          "slower than this lane's 60 s bound" in audit["held"] and "cannot carry a room lane" in audit["held"]
          and "request cap" in audit["why_refused"], str(audit))
    check("a lane nothing at the bar can lead says so, and the short form keeps only that",
          module.supply_sentence(audit, short=True) == "none of the 3 routes rated 55 or over may lead it"
          and "held back" in module.supply_sentence(audit) and "refused (1)" in module.supply_sentence(audit),
          module.supply_sentence(audit))
    check("a bar above every rating says the pool holds nothing there",
          module.supply_sentence(module.supply_audit("code", CODE, pool, code_pol, bar=99)) == "no route in this lane's pool is rated 99 or over")

    module = load_model_plan(scratch)
    pool = _code_pool(module, slow_p95=20.0)
    module.plan_lane("code", CODE, pool, code_pol)
    audit = module.supply_audit("code", CODE, pool, code_pol, bar=55)
    check("a strong route inside the latency bound leads, and its allowance is the capacity counted",
          (audit["lead"], audit["capacity"]) == (1, 57600)
          and module.supply_sentence(audit, short=True).startswith("1 of the 3 routes rated 55 or over may lead it (57600 requests a day"),
          str(audit))

    module = load_model_plan(scratch)
    pool = _code_pool(module, slow_p95=20.0)
    check("a route inside the bound is not said to be slow: the `--adapt` slow flag reaches no rule",
          not any("slow" in why for why in module.lead_reasons(pool[0], "code", code_pol)), str(module.lead_reasons(pool[0], "code", code_pol)))
    module = load_model_plan(scratch)
    pool = _code_pool(module, slow_p95=88.0)
    check("a route whose p95 is over the bound is said so, with the number",
          "real p95 88 s over the 60 s head bound" in module.lead_reasons(pool[0], "code", code_pol),
          str(module.lead_reasons(pool[0], "code", code_pol)))

    # ---- what a route's rooms achieved orders routes of EQUAL rating, never above a higher one ---------------------
    import time as _time

    PROVIDER_OF = {"twin-a": "nim", "twin-b": "mistral", "twin-c": "groq", "twin-top": "openrouter-free"}

    def _twin_pool(better_rated=None):
        pool = [_model("nim", "twin-a", quality=70, context=262144, capacity=57600, categories={"coding": 77.0}),
                _model("mistral", "twin-b", quality=70, context=262144, capacity=57600, categories={"coding": 77.0}),
                _model("groq", "twin-c", quality=70, context=262144, capacity=57600, categories={"coding": 70.0})]
        if better_rated:
            pool.append(_model("openrouter-free", "twin-top", quality=70, context=262144, capacity=57600, categories={"coding": better_rated}))
        return pool

    def _route(module, model_id):
        return module.provider_map.route_prefix(PROVIDER_OF[model_id]) + model_id

    def _rank_plan(module, pool, mode, rooms=None, verdicts=None, written=None, **policy):
        """The code lane planned the way a run does it: the lane rules (they read the stores) first, then the lane. Returns (head id, ids in order)."""
        outcomes = {"written": written or _time.time(), "since": {"lane_routes": {"code": rooms or {}}}}
        with open(module.OUTCOMES_FILE, "w", encoding="utf-8") as fh:
            json.dump(outcomes, fh)
        settings = importlib.import_module("modelplan.settings")
        settings.ROUTE_VERDICTS_FILE = os.path.join(os.path.dirname(module.OUTCOMES_FILE), "route-verdicts.json")
        if os.path.exists(settings.ROUTE_VERDICTS_FILE):
            os.remove(settings.ROUTE_VERDICTS_FILE)
        if verdicts is not None:
            with open(settings.ROUTE_VERDICTS_FILE, "w", encoding="utf-8") as fh:
                json.dump(verdicts, fh)
        pol = dict(code_pol, outcome_rank=mode, **policy)
        tiers = {"code": dict(CODE)}
        importlib.import_module("modelplan.lane_rules").resolve_lane_rules(pool, pol, tiers)
        picked, _full = module.plan_lane("code", tiers["code"], [dict(m) for m in pool], pol)
        _rank_plan.last = (tiers["code"], pol)
        return picked[0]["id"], [m["id"] for m in picked]

    def _cell(rooms, merged, left=0):
        return {"rooms": rooms, "merged_rooms": merged, "left_rooms": left}

    def _notes():
        return " ".join(importlib.import_module("modelplan.state").OUTCOME_MOVES.get("code") or [])

    code_pol = _pol(chain_depth=4, tiers={"code": dict(CODE)})
    module = load_model_plan(scratch)
    pool = _twin_pool()
    plain, plain_order = _rank_plan(module, pool, "off")
    other = "twin-b" if plain == "twin-a" else "twin-a"
    check("without the outcome class the planner's own order leads one of two routes of equal rating", plain in ("twin-a", "twin-b"), plain)
    favour = {_route(module, other): _cell(12, 10), _route(module, plain): _cell(12, 2, left=4)}
    head, _order = _rank_plan(module, pool, "apply", favour)
    check("apply: of two routes of equal rating the one whose rooms merged more leads", head == other, "%s (planner's own: %s)" % (head, plain))
    head, order = _rank_plan(module, pool, "shadow", favour)
    check("shadow: the order is the planner's own and the report says which head it would choose",
          head == plain and order == plain_order and other in _notes() and "would lead" in _notes(), "%s %s" % (head, _notes()))
    state = importlib.import_module("modelplan.state")
    head, _order = _rank_plan(module, pool, "off", favour)
    check("off: the stores are not read at all", head == plain and not state.OUTCOME_RANK.get("lanes") and not _notes(), head)
    thin = {k: _cell(7, 7 if k.endswith(other) else 0) for k in favour}
    head, _order = _rank_plan(module, pool, "apply", thin)
    check("a route with fewer rooms than the minimum is unaffected, however well they went", head == plain, "%s %s" % (head, state.OUTCOME_RANK.get("lanes")))
    head, _order = _rank_plan(module, pool, "apply", favour, outcome_min_rooms=13)
    check("the policy's own minimum of rooms counts", head == plain, head)
    head, _order = _rank_plan(module, pool, "apply", favour, written=_time.time() - 3 * 86400)
    check("a stale outcomes file is no evidence", head == plain and state.OUTCOME_RANK.get("stale") == ["model-outcomes"], "%s %s" % (head, state.OUTCOME_RANK.get("stale")))

    module = load_model_plan(scratch)
    pool = _twin_pool(better_rated=82.5)
    bad = {_route(module, "twin-top"): _cell(14, 1, left=6), _route(module, "twin-a"): _cell(14, 11), _route(module, "twin-b"): _cell(14, 11)}
    head, _order = _rank_plan(module, pool, "apply", bad)
    check("a rating outside the band leads whatever its rooms achieved: the class never outranks the rating", head == "twin-top", head)

    # the first-round verdicts of a model count for every route that serves it, beside the merged rooms
    module = load_model_plan(scratch)
    pool = _twin_pool()
    plain, _o = _rank_plan(module, pool, "off")
    good, poor = ("twin-b", "twin-a") if plain == "twin-a" else ("twin-a", "twin-b")
    verdicts = {"written": _time.time(), "thresholds": {"min_rounds": 10, "min_rooms": 6}, "routes": {
        "model-good": {"names": [_route(module, good)], "all": {"n": 20, "ok": 17, "rooms": 14}},
        "model-poor": {"names": [_route(module, poor)], "all": {"n": 20, "ok": 3, "rooms": 14}},
        "model-mid": {"names": [_route(module, "twin-c")], "all": {"n": 20, "ok": 10, "rooms": 14}}}}
    head, _order = _rank_plan(module, pool, "apply", None, verdicts)
    check("the first-round verdicts alone order routes of equal rating too", head == good, "%s (planner's own: %s)" % (head, plain))
    contrary = {_route(module, good): _cell(12, 1), _route(module, poor): _cell(12, 11)}
    head, _order = _rank_plan(module, pool, "apply", contrary, verdicts)
    check("a verdict against the merged rooms cancels out: the route keeps the middle class", head == plain, "%s (planner's own: %s)" % (head, plain))
    thin_verdicts = json.loads(json.dumps(verdicts))
    thin_verdicts["routes"]["model-good"]["all"].update(n=9, ok=9)
    thin_verdicts["routes"]["model-poor"]["all"].update(n=9, ok=0)
    head, _order = _rank_plan(module, pool, "apply", None, thin_verdicts)
    check("fewer first rounds than the store's own minimum say nothing", head == plain, head)
    head, _order = _rank_plan(module, pool, "apply", None, dict(verdicts, written=_time.time() - 5 * 86400))
    check("a stale verdict store is no evidence", head == plain and importlib.import_module("modelplan.state").OUTCOME_RANK.get("stale") == ["route-verdicts"], head)

    # the arithmetic: a route is judged against the REST of its lane, from the minimum on, by the Wilson interval
    module = load_model_plan(scratch)
    OR = importlib.import_module("modelplan.outcome_rank")
    check("outcome_sign: too few rooms on either side is no sign", OR.outcome_sign(7, 7, 3, 20, 8) is None and OR.outcome_sign(8, 8, 3, 7, 8) is None)
    check("outcome_sign: clearly better, clearly worse, and not told apart",
          OR.outcome_sign(20, 20, 20, 40, 8) == 1 and OR.outcome_sign(1, 20, 20, 40, 8) == -1 and OR.outcome_sign(10, 20, 20, 40, 8) == 0)
    check("outcome_sign: two lucky rooms of two are not a sign", OR.outcome_sign(2, 2, 8, 20, 2) == 0 and OR.outcome_sign(2, 2, 8, 20, 8) is None)
    check("outcome_mode: shadow by default, off for a YAML boolean or a word it does not know, never a guess",
          OR.outcome_mode({}) == "shadow" and OR.outcome_mode({"outcome_rank": "apply"}) == "apply" and OR.outcome_mode({"outcome_rank": False}) == "off"
          and OR.outcome_mode({"outcome_rank": True}) == "off" and OR.outcome_mode({"outcome_rank": "bogus"}) == "off")

    # ---- inside the rating band a route CLEARLY worse by its rooms loses the head; a better class never jumps a higher rating ---------------
    def _band_pool(gap):
        return [_model("nim", "twin-a", quality=70, context=262144, capacity=57600, categories={"coding": 77.0}),
                _model("mistral", "twin-b", quality=70, context=262144, capacity=57600, categories={"coding": round(77.0 - gap, 1)}),
                _model("groq", "twin-c", quality=70, context=262144, capacity=57600, categories={"coding": 60.0})]

    module = load_model_plan(scratch)
    state = importlib.import_module("modelplan.state")
    worse = {_route(module, "twin-a"): _cell(14, 1), _route(module, "twin-b"): _cell(14, 12), _route(module, "twin-c"): _cell(14, 12)}
    head, _order = _rank_plan(module, _band_pool(5.0), "off", worse)
    check("the higher rating leads while the outcomes are not asked for", head == "twin-a", head)
    head, _order = _rank_plan(module, _band_pool(5.0), "apply", worse)
    check("apply: a route clearly worse by its rooms loses the head to a peer exactly 5.0 points under it (the band edge is inside)", head == "twin-b", head)
    head, order = _rank_plan(module, _band_pool(5.0), "shadow", worse)
    check("shadow: the same route keeps the head and the report says who would lead and why",
          head == "twin-a" and "twin-b would lead ahead of twin-a" in _notes() and "clearly worse by its rooms" in _notes(), "%s %s" % (head, _notes()))
    head, _order = _rank_plan(module, _band_pool(5.1), "apply", worse)
    check("apply: a peer 5.1 points under it is outside the band, and a higher rating outside the band always leads", head == "twin-a", head)
    head, _order = _rank_plan(module, _band_pool(5.0), "apply", dict(worse, **{_route(module, "twin-a"): _cell(7, 0)}))
    check("a route with fewer rooms than the minimum is never demoted", head == "twin-a", head)
    better = {_route(module, "twin-b"): _cell(14, 12), _route(module, "twin-c"): _cell(14, 2)}
    head, _order = _rank_plan(module, _band_pool(3.0), "apply", better)
    check("a better class never jumps a higher rating, inside the band too", head == "twin-a" and state.OUTCOME_RANK["lanes"]["code"]["routes"][_route(module, "twin-b")]["sign"] == 1, head)
    check("the report says the better class stays behind the rating", "the rating stands" in _notes(), _notes())

    # a live head is held until the dwell is over; its rooms being clearly worse is a reason to release it, inside the band only
    pool = _band_pool(5.0)
    _rank_plan(module, pool, "apply", worse)
    tier, pol = _rank_plan.last
    rows = {m["id"]: dict(m) for m in pool}
    check("stability: a head clearly worse by its rooms is replaced by a peer inside the band (after the dwell)",
          "clearly worse" in module.clearly_better(rows["twin-b"], rows["twin-a"], "code", tier, pol, 10.0), module.clearly_better(rows["twin-b"], rows["twin-a"], "code", tier, pol, 10.0))
    check("stability: and never by a route outside the band, nor the other way round",
          not module.clearly_better(dict(rows["twin-c"]), rows["twin-a"], "code", tier, pol, 40.0) and not module.clearly_better(rows["twin-a"], rows["twin-b"], "code", tier, pol, 10.0))
    _rank_plan(module, pool, "shadow", worse)
    check("stability: in shadow nothing is released", not module.clearly_better(rows["twin-b"], rows["twin-a"], "code", tier, pol, 10.0))

    # ---- one number per lane: the supply audit's default bar is the lane's own floor ------------------------
    module = load_model_plan(scratch)
    pool = _code_pool(module, slow_p95=88.0)
    audit = module.supply_audit("code", CODE, pool, code_pol)
    check("the supply audit counts the pool at the lane's floor (40) when no bar is asked: all four routes are rated at or over it",
          audit["bar"] == 40.0 and audit["routes"] == 4, str(audit))

    # ---- a time-box lets a route whose tail is a small share of its calls lead the lane -----------------------
    def _fresh(**tier):
        """A policy of its own for each plan: planning a lane leaves marks on the policy it was given, and a later check must not read them."""
        return _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE, **tier)})

    def _boxed_pool(module, p95=88.0, p50=8.0, n=4000, over=None, cuts=None, short=None, long=None, ttft_over=None):
        """`_code_pool`, with the latency record `model-reliability` writes now: the calls over each cut, the cuts a chain made, the two halves."""
        pool = _code_pool(module, slow_p95=p95)
        # the latency store files a deployment under its store key, not its route string (35432de, 8b9f6f0: "latency and cache share read the store key alone")
        route = module.provider_map.store_key(module.provider_map.written_params("nim", "strong-model"))
        record = {"n": n, "p50": p50, "p95": p95, "over": {"45": 560, "50": 500, "55": 450, "60": 400} if over is None else over}
        if ttft_over is not None:
            record["ttft_over"] = ttft_over
        if cuts:
            record["cuts"] = cuts
        if short:
            record["short"], record["long"] = short, long
        with open(module.RELIABILITY, "w", encoding="utf-8") as fh:
            json.dump({"_latency": {"deployments": {route: record}}}, fh)
        return pool

    module = load_model_plan(scratch)
    pool = _boxed_pool(module)
    box = module.timebox(pool[0], code_pol)
    check("a route 14% of whose calls took over 45 s is boxed at 45 s: a step on it costs 45 s plus a fall (10 s), inside the 60 s bound",
          box and box["seconds"] == 45 and box["p95"] == 55.0 and abs(box["cut"] - 0.14) < 1e-9 and box["raw_p95"] == 88.0, str(box))
    inside = module.boxed_in(pool[0], "code", code_pol) and not module.over_lane_bound(pool[0], "code", code_pol)
    chain_ids = [m["id"] for m in module.plan_lane("code", CODE, pool, _fresh())[0]]          # once: a plan marks the rows it was given
    check("the lane reads it inside its bound and heads code with it, though its raw p95 is 88 s",
          inside and chain_ids[0] == "strong-model", str(chain_ids))
    check("no tie-break and no slow-tail penalty is left on it, and the table says what is done to it",
          module.tail_of(pool[0], "code", code_pol) == 0 and "boxed at 45 s (14% cut, step p95 55 s)" in module.latency_text(pool[0], code_pol),
          module.latency_text(pool[0], code_pol))
    entry = module.box_head(module.as_entry("code", pool[0]), "code", pool[0], code_pol)
    check("its head row is written cut at the box, with the decision in `model_info.adapt` for latency_plan and chain_deadline to hold it to",
          entry["litellm_params"]["timeout"] == 45 and entry["model_info"]["adapt"] == {"base": 45, "box": 45, "cut": 0.14}, str(entry))
    plain = module.as_entry("code", pool[3])
    check("a route nothing is cut on keeps the lane's timeout and no adapt state",
          module.box_head(plain, "code", pool[3], code_pol)["litellm_params"]["timeout"] == 120 and "adapt" not in (plain.get("model_info") or {}), str(plain))
    long_pol = _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE, head_p95_seconds=120)})
    check("a lane whose own bound the raw p95 is inside has no box to give: the route is not cut there",
          module.boxed_in(pool[0], "code", long_pol) is None, str(module.boxed_in(pool[0], "code", long_pol)))

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 1600, "50": 1500, "55": 1400, "60": 1300})
    check("a tail that is a third of its calls is not boxed (the share is bounded at 15%): the weak fast route heads as before",
          module.timebox(pool[0], code_pol) is None and module.plan_lane("code", CODE, pool, _fresh())[0][0]["id"] == "weak-fast")

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 700, "50": 600, "55": 500, "60": 400})
    box = module.timebox(pool[0], code_pol)
    check("the shortest box that keeps the cut share inside the bound is taken: 45 s cuts 17.5%, 50 s 15% - 50 s, a step costs 60 s, still inside",
          box and box["seconds"] == 50 and box["p95"] == 60.0, str(box))

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 700, "50": 650, "55": 600, "60": 560})
    check("a cut that would leave a step over the bound (55 s + the fall) is not offered: nothing at 14%+ shares fits", module.timebox(pool[0], code_pol) is None)

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, p50=20.0)
    check("a route slow at its pace (p50 x 4 over the box) has no tail to cut", module.timebox(pool[0], code_pol) is None)

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, n=60)
    check("fewer than 100 calls are no evidence of a share", module.timebox(pool[0], code_pol) is None)

    module = load_model_plan(scratch)
    pool = _boxed_pool(module)
    off = _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE)}, timebox_max_cut_share=0)
    check("the policy switches the rule off with a share of 0", module.timebox(pool[0], off) is None)
    no_code = _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE, timebox_max_cut_share=0)})
    check("a lane's own tier can switch it off for that lane alone: the route is boxed for the policy, not for `code`",
          module.timebox(pool[0], no_code) and module.boxed_in(pool[0], "code", no_code) is None
          and module.plan_lane("code", CODE, pool, no_code)[0][0]["id"] == "weak-fast")

    module = load_model_plan(scratch)
    with_old_file = _code_pool(module, slow_p95=88.0)
    check("a reliability file with no `over` (written before the box) boxes nothing", module.timebox(with_old_file[0], code_pol) is None)

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, short={"n": 2000, "p95": 43.0}, long={"n": 2000, "p95": 109.0})
    ask = _pol(provider_request_cap={"groq": 7000}, chain_depth=3, tiers={"code": dict(CODE)}, timebox_min_stall_ratio=0.8)
    check("when the policy asks for a stall (short answers about as slow as long ones), a tail of long generations (43 s against 109 s) is refused",
          module.stall_ratio(module.latency_record(pool[0])) < 0.4 and module.timebox(pool[0], ask) is None and module.timebox(pool[0], code_pol))
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, short={"n": 2000, "p95": 95.0}, long={"n": 2000, "p95": 109.0})
    check("... and a stall (95 s against 109 s) is boxed", module.timebox(pool[0], ask) and module.timebox(pool[0], ask)["stall"] > 0.8)

    module = load_model_plan(scratch)
    pool = _boxed_pool(module, p95=44.0, over={"45": 0, "50": 0, "55": 0, "60": 0}, cuts={"45": 560})
    box = module.timebox(pool[0], code_pol)
    check("once the chain cuts the route at its box its own p95 reads 44 s - the box is held by the cuts it counted, so it is not given up and taken again",
          box and box["held"] and box["seconds"] == 45 and abs(box["cut"] - 560.0 / 4560) < 1e-9
          , str(box))
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, p95=44.0, over={"45": 0, "50": 0, "55": 0, "60": 0})
    check("... and the same record with no cut counted is a route inside its bound: nothing to box", module.timebox(pool[0], code_pol) is None)

    # ---- the share a box cuts is the share with no first token by the cut -------------------------------------------------------------
    # A link is cut at its box only while it has produced nothing (chain_deadline: a stream that has started answering is never cut). Measured on one
    # route over 4799 answers: 651 (13.6%) took over 50 s in total, one in 341 head attempts had no first token by then; 22 of 24 calls over 60 s
    # had a normal first token and then ran under 15 tokens a second. `model-reliability` now writes `ttft_over` beside `over`.
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 2000, "50": 1900, "55": 1800, "60": 1700}, ttft_over={"45": 12, "50": 8, "55": 4, "60": 2})
    box = module.timebox(pool[0], code_pol)
    check("a route half of whose calls took over 45 s in total but 0.3% of which had no first token by then is boxed at 45 s (by total seconds it was refused)",
          box and box["seconds"] == 45 and box["basis"] == "ttft" and abs(box["cut"] - 0.003) < 1e-9 and box["p95"] == 45.0, str(box))
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 2000, "50": 1900, "55": 1800, "60": 1700})
    check("... and with no `ttft_over` in the file it is refused, as it was: the old field is the fallback", module.timebox(pool[0], code_pol) is None)
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, over={"45": 2000, "50": 1900, "55": 1800, "60": 1700}, ttft_over={})
    check("... an empty `ttft_over` is no evidence either: the old field is read", module.timebox(pool[0], code_pol) is None)
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, ttft_over={"45": 800, "50": 440, "55": 300, "60": 200})
    box = module.timebox(pool[0], code_pol)
    check("the share is the one of `ttft_over`: 20% at 45 s refuses 45 s, 11% at 50 s takes it, a step costs 50 s plus a fall (the 14% of `over` at 45 s is not read)",
          box and box["seconds"] == 50 and box["p95"] == 60.0 and abs(box["cut"] - 0.11) < 1e-9 and box["basis"] == "ttft", str(box))
    check("the planner's text says it: `TTFT over 50 s: 11%`", "boxed at 50 s (TTFT over 50 s: 11%, step p95 60 s)" in module.latency_text(pool[0], code_pol),
          module.latency_text(pool[0], code_pol))
    module = load_model_plan(scratch)
    pool = _boxed_pool(module, ttft_over={"45": 12, "50": 8, "55": 4, "60": 2}, cuts={"45": 560})
    box = module.timebox(pool[0], code_pol)
    check("the calls a chain already cut at the box are counted with the first-token share (12 + 560 of 4560)",
          box and box["seconds"] == 45 and abs(box["cut"] - 572.0 / 4560) < 1e-9, str(box))

    # ---- one model published in several precisions is not an ambiguous rating match ------------------------------------
    # An id the catalogue left unrated (`beam-free`) fits three index keys that are the same weights as `x`, `x-fp8`, `x-nvfp4`: it
    # was left unrated "not guessed", so it never cleared a lane floor. Keys of one `family_key` that differ only by a tail from
    # `settings.QUANT_VARIANT_SUFFIXES` are one model: the unquantized key when there is one, else the lowest value per category.
    load_model_plan(scratch)
    scoring = importlib.import_module("modelplan.scoring")

    def _row(overall, family="fam-a", **cats):
        row = {"overall": overall, "family_key": family, "source": "benchlm", "released": "2026-10-16"}
        row.update(cats)
        return row

    def _variant_index():
        return {
            "beam1.0501ba23b": _row(73.0, coding=58.4, agentic=70.2, reasoning=79.6, imputed=["agentic", "coding"]),
            "beam1.0501ba23bfp8": _row(71.0, coding=64.1, agentic=62.2, reasoning=85.8, math=87.9),
            "beam1.0501ba23bnvfp4": _row(70.0, coding=63.1, agentic=60.7, reasoning=85.5, math=87.9),
            "other-model": _row(50.0, family="fam-z"),
        }

    def _backfill(index, model_id="beam-free"):
        row = {"id": model_id, "quality": None, "categories": {}}
        notes = []
        scoring.backfill_ratings([row], index=index, speak=notes.append)
        return row, notes

    index = _variant_index()
    key, status = scoring.near_index_key("beam-free", index)
    check("the three precisions of one model are 'variants', not 'ambiguous'", status == "variants" and len(key) == 3, "%s %s" % (status, key))
    row, notes = _backfill(index)
    check("with the unquantized key among them the row takes that key's numbers (73.0, its own categories and imputed flags)",
          row["quality"] == 73.0 and row["categories"].get("coding") == 58.4 and row["categories"].get("imputed") == ["agentic", "coding"], str(row))
    check("the evidence names what was chosen, for the table and the panel",
          row["matched_by"] == "model-plan quantization-variants: base beam1.0501ba23b" and row["matched_as"] == "exact"
          and any("quantization-variants: base beam1.0501ba23b" in n for n in notes), "%s %s" % (row.get("matched_by"), notes))
    row, _ = _backfill(index, "reflection/beam-free")
    check("a provider directory in front of the id changes nothing", row["quality"] == 73.0, str(row))

    index = _variant_index()
    del index["beam1.0501ba23b"]
    row, notes = _backfill(index)
    check("with no unquantized key the most conservative variant wins, per category (overall 70.0, coding 63.1, agentic 60.7)",
          row["quality"] == 70.0 and row["categories"].get("coding") == 63.1 and row["categories"].get("agentic") == 60.7
          and row["categories"].get("reasoning") == 85.5 and "imputed" not in row["categories"], str(row))
    check("... and the evidence says it was the lowest of the variants",
          row["matched_by"].startswith("model-plan quantization-variants: lowest of beam1.0501ba23bfp8, beam1.0501ba23bnvfp4"), row.get("matched_by"))
    index = _variant_index()
    index["beam1.0501ba23bfp8"].pop("math")
    del index["beam1.0501ba23b"]
    row, _ = _backfill(index)
    check("a category only some variants carry is left out of the conservative row, not guessed", "math" not in row["categories"], str(row))
    index = _variant_index()
    index["beam1.0501ba23bfp8"]["imputed"] = ["coding"]
    index["beam1.0501ba23bnvfp4"]["imputed"] = ["coding"]
    del index["beam1.0501ba23b"]
    row, _ = _backfill(index)
    check("a lowest value is flagged imputed only when every variant holding it has it imputed",
          row["categories"].get("imputed") == ["coding"], str(row))

    index = _variant_index()
    index["beam1.0501ba23bnvfp4"]["family_key"] = "fam-other"
    row, notes = _backfill(index)
    check("keys of different families stay ambiguous and unrated",
          scoring.near_index_key("beam-free", index)[1] == "ambiguous" and row["quality"] is None
          and any("more than one index key" in n for n in notes), str(row))
    index = _variant_index()
    for k in index:
        index[k].pop("family_key")
    check("keys with no family_key at all are not known to be one model: ambiguous",
          scoring.near_index_key("beam-free", index)[1] == "ambiguous" and _backfill(index)[0]["quality"] is None)

    sizes = {"zed-120b": _row(60.0, family="fam-s"), "zed-480b": _row(75.0, family="fam-s"), "zed-480b-fp8": _row(74.0, family="fam-s")}
    row, notes = _backfill(sizes, "zed-free")
    check("one family at different sizes stays ambiguous and unrated",
          scoring.near_index_key("zed-free", sizes)[1] == "ambiguous" and row["quality"] is None and any("more than one index key" in n for n in notes),
          "%s %s" % (scoring.near_index_key("zed-free", sizes), row))
    check("the suffixes are data: a format named there is a precision, one that is not is a different key",
          "nvfp4" in scoring._settings.QUANT_VARIANT_SUFFIXES and "gguf" in scoring._settings.QUANT_VARIANT_SUFFIXES
          and scoring.quantization_variants(["zed-480b", "zed-480b-fp8"], sizes) == ("zed-480b", sizes["zed-480b"])
          and scoring.quantization_variants(["zed-120b", "zed-480b"], sizes) is None)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all model-plan selection checks hold")
sys.exit(0)
