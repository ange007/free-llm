# -*- coding: utf-8 -*-
"""The planner publishes each lane's floor: the number a lane admits a head by, derived or pinned, with the sentence that says where it came from.

Until 2026-10-21 the floor of `code`, `review` and `reasoning` (a quantile of the hard-checked pool, `resolve_lane_rules`) lived in the planner's
report and in `_state.FLOORS` only, and guard.json's `floors` held the policy's pins (`model-guard.floors()`): a process outside the planner that
needed the review lane's bar recomputed the quantile from what the gateway serves and got 59.9 against the planner's 57. Now `publish_floors`
puts `lane_floors` into guard.json beside `served` and `degraded`, and `model-guard` keeps it when it rewrites the file.

Plain assertions, no pytest: `python3 tests/lane-floors-published.py`. The lane rules run on a fixture pool; nothing under /etc/litellm is read.

  1. `lane_floors` says, per lane, the floor, the rating category, the source (derived / pinned / none) and the sentence
  2. a lane the pool is too thin to derive a floor for says `none` and a null floor, not a number
  3. `publish_floors` writes the document into guard.json, keeps every other key, and replaces its own on the next run
  4. `model-guard` lists `lane_floors` among the keys the planner owns
  5. `lane_roles`: the role field `client`, its view, its publication beside the floors
"""
import importlib
import importlib.machinery
import importlib.util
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
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/model-plan-selection.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    name = "model_plan_floors_%d" % id(scratch)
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


def model(provider, id_, quality, **extra):
    row = {"provider": provider, "id": id_, "quality": quality, "context": 262144, "latency": 1000, "capacity": 57600, "free": True,
           "tool_call": True, "categories": {}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy():
    return {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
            "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
            "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False,
            "tiers": {"review": {"want": "quality"}, "plan": {"want": "quality", "min_quality": 60}}}


scratch = tempfile.mkdtemp(prefix="lane-floors-")
try:
    module = load_model_plan(scratch)
    lane_rules = importlib.import_module("modelplan.lane_rules")
    state = importlib.import_module("modelplan.state")
    pol = policy()
    pool = [model("nim", "alpha-x", 80.0), model("mistral", "beta-x", 70.0), model("groq", "gamma-x", 60.0), model("openrouter-free", "delta-x:free", 50.0)]

    # ---- 1. the floor of each lane, with where it came from ---------------------------------------------------------------------------
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(pool, pol, tiers)
    got = lane_rules.lane_floors(tiers, pol)
    review, plan = got.get("review") or {}, got.get("plan") or {}
    check("a derived floor is the quantile of the pool, said so, with the rating it is read in",
          review.get("source") == "derived" and review.get("category") == "overall" and review.get("floor") == tiers["review"]["min_quality"]
          and 50.0 < review["floor"] < 80.0 and review.get("why", "").startswith("derived"), str(review))
    check("the published floor is the number the lane is held to (`tier[min_quality]`), not another reading of it",
          review.get("floor") == round(lane_rules.quantile([80.0, 70.0, 60.0, 50.0], 0.5), 1), str(review))
    check("a floor the policy pins is published as pinned, with the sentence the report prints",
          plan.get("source") == "pinned" and plan.get("floor") == 60.0 and "min_quality 60" in plan.get("why", "") and plan.get("category") == "reasoning",
          str(plan))
    check("a lane that states no floor and asks for none is not in the document", "code" not in got and "fast" not in got, str(sorted(got)))
    check("every entry carries the four fields a reader relies on", all(set(v) == {"floor", "category", "source", "why"} for v in got.values()), str(got))

    # ---- 2. a pool too thin for a quantile: no floor, said plainly --------------------------------------------------------------------
    module = load_model_plan(scratch)
    lane_rules = importlib.import_module("modelplan.lane_rules")
    thin_tiers = {"review": {"want": "quality"}}
    lane_rules.resolve_lane_rules(pool[:2], pol, thin_tiers)
    thin = lane_rules.lane_floors(thin_tiers, pol).get("review") or {}
    check("fewer rated routes than FLOOR_POOL_MIN: a null floor and the source `none`, never a number made up",
          thin.get("floor") is None and thin.get("source") == "none" and "no derived floor" in thin.get("why", ""), str(thin))

    # ---- 3. guard.json: the document, the keys beside it, the next run ---------------------------------------------------------------
    module = load_model_plan(scratch)
    lane_rules = importlib.import_module("modelplan.lane_rules")
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(pool, pol, tiers)
    guard_path = os.path.join(scratch, "guard.json")
    with open(guard_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "floors": {"plan": 60}, "served": {"day": {"review": {"ok": 3}}}, "lanes": {"review": {"verdict": "ok"}}}, fh)
    view = lane_rules.publish_floors(tiers, pol, path=guard_path, now=1000)
    with open(guard_path, encoding="utf-8") as fh:
        on_disk = json.load(fh)
    check("the document is {version, written, lanes} under `lane_floors`", set(on_disk.get("lane_floors") or {}) == {"version", "written", "lanes"}
          and on_disk["lane_floors"]["version"] == 1 and on_disk["lane_floors"]["written"] == 1000 and on_disk["lane_floors"] == view, str(on_disk.get("lane_floors")))
    check("it holds each lane's floor as the planner's report states it", (on_disk["lane_floors"]["lanes"]["review"] or {}).get("source") == "derived"
          and on_disk["lane_floors"]["lanes"]["plan"]["floor"] == 60.0, str(on_disk["lane_floors"]))
    check("what the guard keeps in the file (floors, lanes) and the planner's other figure (served) stand untouched",
          on_disk["floors"] == {"plan": 60} and on_disk["lanes"] == {"review": {"verdict": "ok"}} and on_disk["served"] == {"day": {"review": {"ok": 3}}}, str(on_disk))
    tiers["plan"]["min_quality"] = 65
    lane_rules.publish_floors(tiers, pol, path=guard_path, now=2000)
    with open(guard_path, encoding="utf-8") as fh:
        again = json.load(fh)
    check("the next run replaces the document: a new number, a new stamp",
          again["lane_floors"]["written"] == 2000 and again["lane_floors"]["lanes"]["plan"]["floor"] == 65.0 and again["served"] == on_disk["served"], str(again["lane_floors"]))
    missing = os.path.join(scratch, "no-guard-yet", "guard.json")
    lane_rules.publish_floors(tiers, pol, path=missing, now=3000)
    with open(missing, encoding="utf-8") as fh:
        fresh = json.load(fh)
    check("with no guard.json yet the file is made, holding the document alone", list(fresh) == ["lane_floors"], str(list(fresh)))

    # ---- 4. model-guard keeps the key when it rewrites the file ---------------------------------------------------------------------
    guard_tool = os.path.join(HERE, "..", "litellm", "model-guard")
    spec = importlib.util.spec_from_file_location("guard_for_floors", guard_tool, loader=importlib.machinery.SourceFileLoader("guard_for_floors", guard_tool))
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    check("model-guard lists lane_floors among the keys the planner owns (it keeps them, never writes them)",
          "lane_floors" in guard.PLANNER_KEYS and "served" in guard.PLANNER_KEYS and "degraded" in guard.PLANNER_KEYS, str(guard.PLANNER_KEYS))
    check("the state map knows who reads the floors: `lane_floors` is a reader of FLOORS and DERIVED_FLOOR",
          "lane_floors" in state.FLOWS["FLOORS"]["readers"] and "lane_floors" in state.FLOWS["DERIVED_FLOOR"]["readers"])

    # ---- 5. which lanes a person's tool may call: the role field `client`, published beside the floors ----------------------------------
    import lane_roles
    view = lane_roles.client_view(pol)
    check("the agent lanes (`code`, `strong`), the hard-question lane (`reasoning`) and the short lane (`fast`) are open to a client, as what the role says",
          [view[lane]["client"] for lane in ("code", "strong", "reasoning", "fast")] == ["agent", "agent", "think", "quick"], str({k: v["client"] for k, v in view.items()}))
    closed = ("plan", "review", "review-static", "arbiter", "bulk", "condense", "lead", "last-chance", "plan-paid")
    check("the lanes sized to the host's demand, the judges, internal work and the gated or paid lanes are closed", all(view[lane]["client"] == "no" for lane in closed),
          str({lane: view[lane]["client"] for lane in closed}))
    check("a lane the table does not know is closed too (BASE), and `client_lanes` lists the open ones in table order",
          lane_roles.role_of("some-new-lane")["client"] == "no" and lane_roles.client_lanes(pol) == ["code", "reasoning", "strong", "fast", "interactive"], str(lane_roles.client_lanes(pol)))
    check("every entry says its client value, shape, tools, category, why, the client's patience, whether a room may call it, and what it is for (paid, steps, pools)",
          all(set(v) == {"client", "shape", "tools", "category", "why", "patience", "rooms", "paid", "paid_by_design", "steps", "few_calls", "pools"} and v["why"]
              for v in view.values()), str(view["code"]))
    own = {"roles": {"code": {"client": "no"}, "plan": {"client": "think"}, "fast": {"client": "bogus"}}}
    changed = lane_roles.client_view(own)
    check("the policy's `roles:` block moves a lane in or out of the client set, and a value it cannot hold is ignored",
          changed["code"]["client"] == "no" and changed["plan"]["client"] == "think" and changed["fast"]["client"] == "quick", str({k: v["client"] for k, v in changed.items()}))
    roles_path = os.path.join(scratch, "guard-roles.json")
    with open(roles_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "lane_floors": {"version": 1, "written": 7, "lanes": {}}, "served": {"day": {}}}, fh)
    written = lane_rules.publish_roles(pol, path=roles_path, now=4000)
    with open(roles_path, encoding="utf-8") as fh:
        stored = json.load(fh)
    check("`lane_roles` is written as {version, written, lanes, pools}, beside the floors, which it leaves as they are",
          stored["lane_roles"] == written and set(written) == {"version", "written", "lanes", "pools"} and written["written"] == 4000 and written["lanes"]["code"]["client"] == "agent"
          and stored["lane_floors"]["written"] == 7 and stored["served"] == {"day": {}}, str(stored)[:300])
    check("model-guard carries `lane_roles` through its rewrite of the file", "lane_roles" in guard.PLANNER_KEYS, str(guard.PLANNER_KEYS))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all lane-floor checks hold")
sys.exit(0)
