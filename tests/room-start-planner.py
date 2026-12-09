# -*- coding: utf-8 -*-
"""The planner's half of `room_start`: which links of a lane a new room may start on, the weight each is written with, what each books, and the served
figures judged against that set.

Measured 2026-11-03 on one gateway: a lane's head took every new room of its lane (head weight 20, standby 0, and a pin that only came back to the
head), so the provider behind whatever led saturated and a quota-limited one spent its allowance first. The fit set has ONE owner, the planner
(`stability.room_start_fit`, by the head's own bars); the gateway only takes out what is held right now. Plain assertions, offline, every store in a
scratch directory: `python3 tests/room-start-planner.py`.

  1. the fit set: the head and the links that may lead in its place - in the band of the row that heads the lane (its rating and `TIE_WINDOW` under), admitted, nothing missing, not spent, not
     kept apart (a link marked failing is dropped at call time, `live_timeout.starts_of`, not by the planner); the head's other bars are not asked of a link a room starts on (2026-11-03: they left one member per lane): a lead penalty, a time-box and a longer head clock do not keep a link out
  2. the weights per mode, each times the share of its provider's day the lanes booked before left free; a provider booked full gets no rooms
  3. the booking: each fit link books its share of the lane's demand; `off` books the head as before
  4. the rows: `model_info.room_start` on the fit rows of a spread lane only, never on a standby copy
  5. the served check judges a spread head by its share of the set, the lane as served when the set answered it; a head that did not serve still steps down
  6. `off` plans as before: no set, no weight, no line, the head's booking, the same chain
  7. `thompson` (S6): the evidence (`lane_starts` before `lane_routes`), the posterior on each fit row, shadow books as `equal`, applied books by the
     share each link's draws win
"""
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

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
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_room_start_%d" % id(scratch)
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
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall}, "bench": None, "checked": None,
           "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "condense": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


ROWS = [model("nim", "alpha", 80), model("mistral", "bravo", 78), model("groq", "charlie", 76), model("openrouter-free", "delta", 60)]


def plan(module, lane, rows, pol, usage=None, booked=None):
    """One lane planned the way a run plans it (`plan_lane`, its `_book` included). Returns (chain, stdout)."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    state.reset()
    state.BOOKED.update(booked or {})
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol, usage_now=dict(usage or {}))
    return picked, out.getvalue()


def ids(chain):
    return [m["id"] for m in chain]


def start_ids(state, lane="code"):
    """{model id: weights} of the lane's room-start set this run kept (`state.ROOM_START`)."""
    links = (state.ROOM_START.get(lane) or {}).get("links") or {}
    return {key[0].rsplit("/", 1)[-1]: weights for key, weights in links.items()}


scratch = tempfile.mkdtemp(prefix="room-start-planner-")
try:
    module = load_model_plan(scratch)
    state = importlib.import_module("modelplan.state")
    stability = importlib.import_module("modelplan.stability")
    ordering = importlib.import_module("modelplan.ordering")
    served = importlib.import_module("modelplan.served")
    writer = importlib.import_module("modelplan.writer")
    lane_rules = importlib.import_module("modelplan.lane_rules")
    limits = importlib.import_module("modelplan.limits")
    lane_served = importlib.import_module("lane_served")
    route = importlib.import_module("provider_map").route_prefix

    # ---- 1. the fit set --------------------------------------------------------------------------------------------------------------------
    print("1. the fit set")
    chain, said = plan(module, "code", ROWS, policy())
    starts = start_ids(state)
    check("fixture: the best rated route leads `code`, every route is in the chain", ids(chain)[0] == "alpha" and set(ids(chain)) >= {"alpha", "bravo", "charlie", "delta"}, str(ids(chain)))
    check("with no `room_start:` block (the default, `thompson` in shadow) a room lane's set is the head and the links rated within the head group's band; the route rated 60 is not in it",
          set(starts) == {"alpha", "bravo", "charlie"}, str(starts))
    check("the planner says which links a new room may start on, the mode and what it picks as while shadow", "room start (thompson, picks as equal): 3 links" in said, said[-600:])

    def fit_of(pol, rows=ROWS, lane="code", kept_apart=None, flags=None):
        state.reset()
        tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
        lane_rules.resolve_lane_rules(rows, pol, tiers)
        mine = [dict(m, **((flags or {}).get(m["id"]) or {})) for m in rows]
        return ids(stability.room_start_fit(lane, tiers[lane], mine, pol, kept_apart=kept_apart))

    base = fit_of(policy())
    check("`room_start_fit` itself: the same set, head first", base == ["alpha", "bravo", "charlie"], str(base))
    check("a link whose account window is used up is not a start", fit_of(policy(), flags={"bravo": {"_spent": 1}}) == ["alpha", "charlie"])
    check("a link whose tool call is not measured (the head's tool bar: a measured verdict, no lead penalty) is not a start",
          "bravo" not in fit_of(policy(require_tool_calls=["code"]), flags={"bravo": {"_tools_unknown": True}}) and "bravo" in fit_of(policy(require_tool_calls=["code"])))
    check("a link with a lead penalty (a small day's allowance booked by the lanes before) is a start: its weight carries the allowance, the head's bar is not asked of it",
          fit_of(policy(), flags={"charlie": {"_low_capacity": True, "_weak_tools": 0.4, "_low_tpm": 900}}) == base)
    check("a link of the model a lane is kept apart from is not a start", fit_of(policy(), kept_apart=lambda row: row["id"] == "bravo") == ["alpha", "charlie"])
    real_box, real_p95, real_leg = ordering.boxed_in, ordering.read_p95, ordering.bound_leg
    try:
        ordering.boxed_in = lambda item, name, pol: {"seconds": 50, "cut": 0.1, "p95": 40.0, "raw_p95": 90.0} if item.get("id") == "bravo" else real_box(item, name, pol)
        check("a link that leads only at a time-box is a start (it runs under the link timeout, not the head row's box)", fit_of(policy()) == base, str(fit_of(policy())))
        ordering.boxed_in = real_box
        review = policy(tiers={"review": {"want": "quality", "min_quality": 50}})
        ordering.read_p95 = lambda item, name, pol: {"bravo": 150.0, "charlie": 80.0}.get(item.get("id"))
        ordering.bound_leg = lambda item, name, pol, now=None: ""
        check("on a lane whose head row gets a longer clock than its links (`review`: 300 s), a link measured over a link's own timeout (150 s) or not measured at all is a start too",
              fit_of(review, lane="review") == ["alpha", "bravo", "charlie"], str(fit_of(review, lane="review")))
    finally:
        ordering.boxed_in, ordering.read_p95, ordering.bound_leg = real_box, real_p95, real_leg
    check("a lane the policy does not cover has no set", fit_of(policy(room_start={"lanes": ["plan"]})) == [] and fit_of(policy(room_start="off")) == [])
    check("a lane that is no room loop (`condense`) has none by default", fit_of(policy(), lane="condense") == [])
    # the band is the head's: a best-rated link that cannot lead (here its account window is used up) leaves the head's neighbours in reach
    HEADED = [model("nim", "echo", 61), model("mistral", "best", 77), model("groq", "near", 58), model("openrouter-free", "far", 50)]
    spent_best = {"best": {"_spent": 1}}
    check("the band is measured from the row that heads the lane, not from the best rating of the chain: a neighbour within `TIE_WINDOW` of the head is a start",
          fit_of(policy(), rows=HEADED, flags=spent_best) == ["echo", "near"], str(fit_of(policy(), rows=HEADED, flags=spent_best)))
    check("...a link further than `TIE_WINDOW` under the head (50 against 61) stays out, though it clears the floor",
          "far" not in fit_of(policy(), rows=HEADED, flags=spent_best))
    check("...a neighbour that fails a bar a start keeps (its account window used up) stays out, one with a lead penalty does not",
          fit_of(policy(), rows=HEADED, flags=dict(spent_best, near={"_spent": 1})) == ["echo"]
          and fit_of(policy(), rows=HEADED, flags=dict(spent_best, near={"_low_capacity": True})) == ["echo", "near"])
    check("...a better rated link that may lead is a start as well (the band is the head's rating and up)", fit_of(policy(), rows=HEADED) == ["echo", "best", "near"])
    check("`room_start.mode: off` has no set on such a chain either", fit_of(policy(room_start="off"), rows=HEADED, flags=spent_best) == [])

    # today's `code` and `strong` (live 2026-11-05, measured by a verbose `--check`): every stamped room had fit 0 because the chains held ONE fit link
    def bars_of(pol, rows, lane, flags, kept_apart=None):
        state.reset()
        tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
        lane_rules.resolve_lane_rules(rows, pol, tiers)
        mine = [dict(m, **((flags or {}).get(m["id"]) or {})) for m in rows]
        return mine, stability.room_start_bars(lane, tiers[lane], mine, pol, kept_apart=kept_apart)

    TODAY_CODE = [model("nim", "step5", 77.6), model("mistral", "large", 55.25), model("openrouter-free", "mini", 45.1), model("groq", "qwen", 61.1), model("nim", "ultra", 55.6)]
    code_flags = {"step5": {"_below_room_floor": True}, "large": {"_tools_unknown": True}, "qwen": {"_below_room_floor": True}, "ultra": {"_below_room_floor": True}}
    code_pol = policy(require_tool_calls=["code"])
    code_fit = fit_of(code_pol, rows=TODAY_CODE, flags=code_flags)
    _mine, code_bars = bars_of(code_pol, TODAY_CODE, "code", code_flags)
    check("today's `code`: the head (77.6) that cannot lead heads it alone, every other link is 16 points or more under it: the set is the head, no weight is written",
          code_fit == ["step5"] and all("outside the band of the head" in bar for _row, bar in code_bars if _row["id"] in ("mini", "qwen", "ultra", "large")), str((code_fit, [b for _r, b in code_bars])))
    check("`room_start_bars` is the one reading: the links it names no bar for are exactly the head's partners in `room_start_fit`",
          [r["id"] for r, bar in code_bars if not bar] == code_fit[1:] == [])
    TODAY_STRONG = [model("nim", "qwen", 78.2), model("mistral", "step5", 77.7), model("groq", "glm", 75.6), model("openrouter-free", "weak", 40.0)]
    strong_flags = {"step5": {"_below_room_floor": True}, "glm": {"_below_room_floor": True}}
    strong_pol = policy(tiers={"strong": {"want": "quality", "min_quality": 50}})
    _mine, strong_bars = bars_of(strong_pol, TODAY_STRONG, "strong", strong_flags, kept_apart=lambda row: row["id"] == "step5")
    said_by = {row["id"]: bar for row, bar in strong_bars}
    check("today's `strong`: three links are in the band, but the two that would share it cannot lead (a bar each, named); the set is the head alone",
          fit_of(strong_pol, rows=TODAY_STRONG, lane="strong", flags=strong_flags, kept_apart=lambda row: row["id"] == "step5") == ["qwen"]
          and said_by["step5"].startswith("may not lead") and said_by["glm"].startswith("may not lead") and "outside the band" in said_by["weak"], str(said_by))
    check("...with the second link admitted (its allowance enough) the same lane gets a set of two: the rule spreads whenever two links are in the band and fit",
          fit_of(strong_pol, rows=TODAY_STRONG, lane="strong", flags={"step5": {"_below_room_floor": True}}) == ["qwen", "glm"],
          str(fit_of(strong_pol, rows=TODAY_STRONG, lane="strong", flags={"step5": {"_below_room_floor": True}})))
    room_start_mode = importlib.import_module("room_start").DEFAULT_MODE      # the policy names no mode: the default one (thompson since S6)
    said_err = io.StringIO()
    with contextlib.redirect_stderr(said_err):
        plan(module, "code", [model("nim", "solo", 80)], policy())
    check("a lane that is not spread says so (stderr: the run's stdout is unchanged) and names where every room starts", ("room start (%s): not spread" % room_start_mode) in said_err.getvalue()
          and "solo" in said_err.getvalue(), said_err.getvalue())

    # ---- 2. the weights --------------------------------------------------------------------------------------------------------------------
    print("2. the weights")
    check("`equal` 1, `rating` the published rating, `outcome` the rating while no route has the rooms to judge it by, `thompson` 1 with the even prior as its posterior",
          starts["alpha"] == {"equal": 1.0, "rating": 80.0, "outcome": 80.0, "thompson": 1.0, "beta": [2.0, 2.0]} and starts["charlie"]["rating"] == 76.0, str(starts))
    _chain, _said = plan(module, "code", ROWS, policy(), booked={"mistral": 250})
    check("a provider the lanes before booked a quarter of its band (1000 a day, 250 booked) has its weights times 0.75: fewer new rooms (its posterior is no weight)",
          start_ids(state)["bravo"] == {"equal": 0.75, "rating": 58.5, "outcome": 58.5, "thompson": 0.75, "beta": [2.0, 2.0]}, str(start_ids(state)))
    state.reset()
    state.BOOKED.update({"mistral": 1000, "groq": 400})
    check("`free_share`: 0 for a provider booked full, the free part of the band otherwise, 1 with no band known",
          limits.free_share(ROWS[1]) == 0.0 and abs(limits.free_share(ROWS[2]) - 0.6) < 1e-9 and limits.free_share(dict(ROWS[0], capacity=0)) == 1.0)
    _chain, _said = plan(module, "code", ROWS, policy(), booked={"mistral": 1000})
    check("a provider booked so far that a room lane's day no longer fits on it leaves the set (and the head group)", "bravo" not in start_ids(state)
          and set(start_ids(state)) == {"alpha", "charlie"}, str(start_ids(state)))
    _chain, _said = plan(module, "code", ROWS, policy(), booked={"mistral": 1000, "groq": 1000})
    check("with one link left the lane is not spread at all (every room on the head, as before)", start_ids(state) == {}, str(start_ids(state)))
    outcome_rank = importlib.import_module("modelplan.outcome_rank")
    state.reset()
    state.OUTCOME_RANK.update({"mode": "shadow", "min_rooms": 8, "lanes": {"code": {"routes": {route("groq") + "charlie": {"rooms": 10, "merged": 9},
                                                                                                   route("mistral") + "bravo": {"rooms": 3, "merged": 3}}}}})
    check("`outcome_share`: the merged share where the route has `min_rooms` rooms, else nothing",
          outcome_rank.outcome_share({"provider": "groq", "id": "charlie"}, "code") == 0.9 and outcome_rank.outcome_share({"provider": "mistral", "id": "bravo"}, "code") is None)

    # ---- 3. the booking --------------------------------------------------------------------------------------------------------------------
    print("3. the booking")
    _chain, said = plan(module, "code", ROWS, policy(), usage={"code": 300})
    check("each link of the set books its share of the lane's demand on its own provider (300 a day over three equal links: 100 each)",
          state.BOOKED == {"nim": 100, "mistral": 100, "groq": 100}, str(state.BOOKED))
    check("...and says so per provider", said.count("the share of its new rooms") == 3, said[-500:])
    _chain, said = plan(module, "code", ROWS, policy(room_start="off"), usage={"code": 300})
    check("`off`: the head's provider books the whole demand, as before", state.BOOKED == {"nim": 300}, str(state.BOOKED))
    _chain, said = plan(module, "code", ROWS, policy(room_start={"mode": "off", "ab": ["equal", "off"]}), usage={"code": 300})
    check("an A/B with the policy's mode `off`: the set is written for the rooms of the other arm, the booking stays the head's", state.BOOKED == {"nim": 300} and len(start_ids(state)) == 3)
    _chain, said = plan(module, "code", ROWS, policy(room_start={"mode": "rating"}), usage={"code": 234})
    check("`rating`: the shares follow the ratings (80:78:76 of 234)", state.BOOKED == {"nim": 80, "mistral": 78, "groq": 76}, str(state.BOOKED))

    # ---- 4. the rows -----------------------------------------------------------------------------------------------------------------------
    print("4. the rows")
    _chain, _said = plan(module, "code", ROWS, policy())
    items = [dict(m) for m in ROWS]
    entries = [{"model_name": "code" if n == 0 else "code-fb%d" % n, "litellm_params": {"model": route(m["provider"]) + m["id"]}} for n, m in enumerate(items)]
    stamped = writer.stamp_room_start("code", list(zip(entries, items)))
    check("the fit rows of a spread lane carry `model_info.room_start`, the others none", stamped == 3 and [bool((e.get("model_info") or {}).get("room_start")) for e in entries] == [True, True, True, False],
          str(entries))
    check("the key a row is matched by is the one `as_entry` writes (route and address)", limits.candidate_key(items[0]) == limits.deployment_key(writer.as_entry("code", items[0])))
    check("a lane the run did not spread is not stamped", writer.stamp_room_start("plan", list(zip(entries, items))) == 0)
    state.POLICY_CACHE.update(policy())
    cfg = {"model_list": [dict(entries[0]), dict(entries[1])], "router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}}
    writer.add_standbys(cfg, {"code": items})
    copy_row = [e for e in cfg["model_list"] if e["model_name"] == "code" and e["litellm_params"].get("weight") == 0]
    check("the head group's standby copy of `-fb1` does not inherit its weight (the copy is the head group's, the link is a start of its own)",
          copy_row and "room_start" not in (copy_row[0].get("model_info") or {}) and "room_start" in cfg["model_list"][1]["model_info"], str(cfg["model_list"]))

    # ---- 5. served and degraded ------------------------------------------------------------------------------------------------------------
    print("5. served and degraded")
    fam = {m["id"]: served.model_family(m) for m in ROWS}

    def summary(cells, dominant):
        """A lane's 24 h served summary of `cells` ({id: (ok, attempts, share)})."""
        models = {fam[i]: {"ok": ok, "attempts": att, "share": share} for i, (ok, att, share) in cells.items()}
        return {"code": {"ok": 300, "total": 330, "dominant": fam[dominant], "dominant_share": cells[dominant][2], "models": models}}

    SET = [fam["alpha"], fam["bravo"], fam["charlie"]]
    fit = [dict(m) for m in ROWS[:3]]
    pol = policy()
    even = summary({"alpha": (90, 200, 0.30), "bravo": (102, 104, 0.34), "charlie": (99, 100, 0.33), "delta": (9, 9, 0.03)}, "bravo")
    check("`lane_served.serves`: no one model has half of a spread lane; its set together has", not lane_served.serves(even["code"])
          and lane_served.serves(even["code"], SET) and not lane_served.serves(even["code"], SET[:1]))
    state.reset()
    kept = served.demote_non_serving_head("code", [dict(m) for m in ROWS], pol, served=even, fit=fit)
    check("a head that serves its share of a spread lane (30% of three) is judged by that share: kept, the lane not degraded",
          ids(kept)[0] == "alpha" and "code" not in state.DEGRADED, str(state.DEGRADED))
    state.reset()
    alone = served.demote_non_serving_head("code", [dict(m) for m in ROWS], pol, served=even)
    check("without a set (`off`) the head is judged against half of the lane, as before: 30% served and 45% answered is a degraded lane",
          "code" in state.DEGRADED and ids(alone)[0] == "alpha", str(state.DEGRADED))
    failing = summary({"alpha": (10, 60, 0.03), "bravo": (120, 120, 0.40), "charlie": (120, 125, 0.40), "delta": (50, 50, 0.17)}, "bravo")
    state.reset()
    moved = served.demote_non_serving_head("code", [dict(m) for m in ROWS], pol, served=failing, fit=fit)
    check("a head that FAILS its calls on a spread lane (10 of 60) still steps down: the set answered the lane, and its busiest model leads",
          ids(moved)[0] == "bravo" and "code" not in state.DEGRADED, "%s %s" % (ids(moved), state.DEGRADED))
    state.reset()
    stuck = served.demote_non_serving_head("code", [dict(m) for m in ROWS], pol, served=failing)
    check("...where without a set no one model's 40% counts as serving, the failing head stays and the lane is degraded", ids(stuck)[0] == "alpha" and "code" in state.DEGRADED)
    quiet = summary({"alpha": (28, 29, 0.09), "bravo": (140, 140, 0.47), "charlie": (120, 121, 0.40), "delta": (12, 12, 0.04)}, "bravo")
    state.reset()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        held = served.demote_non_serving_head("code", [dict(m) for m in ROWS], pol, served=quiet, fit=fit)
    check("a spread head under half of its share that answers what it is asked (28 of 29) is left as planned: its volume is what is limited",
          ids(held)[0] == "alpha" and "volume is what is limited" in out.getvalue() and "of its share of the 3 models" in out.getvalue(), out.getvalue())

    # ---- 6. off plans as before --------------------------------------------------------------------------------------------------------------
    print("6. off")
    spread_chain, spread_said = plan(module, "code", ROWS, policy(), usage={"code": 300})
    off_chain, off_said = plan(module, "code", ROWS, policy(room_start={"mode": "off"}), usage={"code": 300})
    off_state = (dict(state.BOOKED), dict(state.ROOM_START))
    none_chain, none_said = plan(module, "code", ROWS, policy(room_start={"lanes": []}), usage={"code": 300})
    check("`off`: no set kept, no weight, the head's booking", off_state == ({"nim": 300}, {}), str(off_state))
    check("`off` prints what a run covering no lane prints, and no room-start line", off_said == none_said and "room start" not in off_said)
    check("the chain itself is the same in every mode (the spread changes where rooms start and what is booked, never the order)", ids(spread_chain) == ids(off_chain) == ids(none_chain))

    # ---- 7. thompson (S6) ------------------------------------------------------------------------------------------------------------------
    print("7. thompson")
    room_start = importlib.import_module("room_start")
    state.reset()
    state.OUTCOME_RANK.update({"mode": "shadow", "min_rooms": 8,
                               "lanes": {"code": {"rooms": 13, "merged": 12, "routes": {route("groq") + "charlie": {"rooms": 10, "merged": 9}}},
                                         "plan": {"rooms": 5, "merged": 1, "routes": {route("groq") + "charlie": {"rooms": 5, "merged": 1}}}},
                               "starts": {"code": {"rooms": 30, "merged": 9, "routes": {route("groq") + "charlie": {"rooms": 20, "merged": 4}}}}})
    check("`outcome_counts`: the rooms a lane STARTED on the route when the store carries the lane's starts, else the rooms it served most of",
          outcome_rank.outcome_counts({"provider": "groq", "id": "charlie"}, "code") == (20, 4, 30, 9)
          and outcome_rank.outcome_counts({"provider": "groq", "id": "charlie"}, "plan") == (5, 1, 5, 1)
          and outcome_rank.outcome_counts({"provider": "nim", "id": "alpha"}, "code") == (0, 0, 30, 9)
          and outcome_rank.outcome_counts({"provider": "nim", "id": "alpha"}, "bulk") == (0, 0, 0, 0))
    store = {"written": __import__("time").time(), "since": {
        "lane_routes": {"code": {route("nim") + "alpha": {"rooms": 9, "merged_rooms": 9}, route("groq") + "charlie": {"rooms": 9, "merged_rooms": 1}}},
        "lane_starts": {"code": {route("nim") + "alpha": {"rooms": 20, "merged_rooms": 4}, route("groq") + "charlie": {"rooms": 20, "merged_rooms": 16}}}}}
    with open(module.OUTCOMES_FILE, "w", encoding="utf-8") as fh:
        json.dump(store, fh)
    built = outcome_rank.outcome_build(policy())
    check("`outcome_build` reads `since.lane_starts` beside `lane_routes`", built["starts"]["code"]["rooms"] == 40 and built["starts"]["code"]["merged"] == 20
          and built["starts"]["code"]["routes"][limits.canonical_route(route("groq") + "charlie")] == {"rooms": 20, "merged": 16}, str(built.get("starts")))
    _chain, said = plan(module, "code", ROWS, policy(), usage={"code": 300})
    starts = start_ids(state)
    check("each fit link carries its posterior on the lane: the lane's share (21/42) as a prior of 4 rooms, plus the rooms it started and merged",
          starts["alpha"]["beta"] == [6.0, 18.0] and starts["charlie"]["beta"] == [18.0, 6.0] and starts["bravo"]["beta"] == [2.0, 2.0], str(starts))
    check("shadow (the default) books as `equal`, whatever the posteriors say", state.BOOKED == {"nim": 100, "mistral": 100, "groq": 100}, str(state.BOOKED))
    check("...and the report says each link's Thompson share of new rooms", said.count("of new rooms)") == 3 and "beta 18/6" in said, said[-700:])
    links = {key: weights for key, weights in state.ROOM_START["code"]["links"].items()}
    expected = room_start.shares(links)
    _chain, said = plan(module, "code", ROWS, policy(room_start={"thompson": "apply"}), usage={"code": 300})
    by_id = {key[0].rsplit("/", 1)[-1]: share for key, share in expected.items()}
    check("applied: each link books the share of rooms its draws win (the gateway's own pick over many keys, within the noise of 1,000 of them); the better-merging link the most",
          state.ROOM_START["code"]["by"] == "thompson" and state.BOOKED.get("groq", 0) > state.BOOKED.get("mistral", 0) >= state.BOOKED.get("nim", 0)
          and abs(state.BOOKED.get("groq", 0) - 300 * by_id["charlie"]) <= 12 and sum(state.BOOKED.values()) in range(298, 303), "%s %s" % (state.BOOKED, by_id))
    check("...a link with no rooms yet still gets a share (it is tried), a link that merged 4 of 20 almost none", by_id["bravo"] > 0.1 and by_id["alpha"] < 0.05, str(by_id))
    check("...and the report names the mode with no `picks as`", "room start (thompson): 3 links" in said, said[-700:])
    os.remove(module.OUTCOMES_FILE)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("room-start-planner: all checks hold")
sys.exit(0)
