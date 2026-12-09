# -*- coding: utf-8 -*-
"""Every live favour of a lane is a link a NEW room may start on, with a floor share of the lane's new rooms.

Measured 2026-11-10 on one gateway: three owner favours, the plan said each led its lanes, yet over ~20 h the first favour took 2614 calls and the other
two 11 and 12. `room_start_fit` kept only the head and the links inside the head's rating band; an unrated favour has no rating, so it was never in the
band. The favour is the one exception to "the rating decides" (the orchestrator's docs/OPERATOR.md): in the fit set whenever it passes the hard bars (a head that
is blocked, a used-up account window, a lane kept apart), with at least `room_start.favour_min_share` (default 0.1) of the lane's new rooms, by every mode.
Plain assertions, offline, every store in a scratch directory: `python3 tests/favour-room-start.py`.
"""
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")
TOOL = os.path.join(HERE, "..", "litellm", "model-favour")

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/room-start-planner.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.") or n == "favours"]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    shutil.rmtree(live, ignore_errors=True)
    os.makedirs(live, exist_ok=True)
    name = "model_plan_favour_%d" % id(scratch)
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
    os.environ.pop("FAVOURS_FILE", None)                       # the store sits beside the scratch config
    return module, live


def model(provider, id_, overall, **extra):
    row = {"provider": provider, "id": id_, "quality": overall, "context": 262144, "latency": 1000, "capacity": 1000, "free": True,
           "tool_call": True, "categories": {"agentic": overall, "coding": overall, "reasoning": overall, "overall": overall} if overall else {},
           "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}
    row.update(extra)
    return row


def policy(**overrides):
    pol = {"enabled": ["nim", "mistral", "groq", "openrouter-free", "ollama"], "paid": {}, "paid_tiers": [], "paid_fallback_only": [],
           "require_tool_calls": [], "midchain_unsafe": [], "capacity": {"nim": 57600, "mistral": 2000, "groq": 1000, "openrouter-free": 1000},
           "model_capacity": {}, "local_floor": "qwen3:4b", "chain_depth": 6, "deny": {}, "default_lanes": False, "primary_share": 0.6,
           "tiers": {"code": {"want": "quality", "min_quality": 50}, "reasoning": {"want": "quality", "min_quality": 50}}}
    pol.update(overrides)
    return pol


RATED = [model("nim", "alpha", 80), model("mistral", "bravo", 78), model("groq", "charlie", 76), model("openrouter-free", "delta", 60)]


def plan(module, lane, rows, pol):
    """One lane planned the way a run plans it (`plan_lane`). Returns (chain, stdout)."""
    lane_rules, state = importlib.import_module("modelplan.lane_rules"), importlib.import_module("modelplan.state")
    state.reset()
    tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
    lane_rules.resolve_lane_rules(rows, pol, tiers)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        picked, _full = module.plan_lane(lane, tiers[lane], [dict(m) for m in rows], pol)
    return picked, out.getvalue()


def ids(chain):
    return [m["id"] for m in chain]


scratch = tempfile.mkdtemp(prefix="favour-room-start-")
try:
    module, live = load_model_plan(scratch)
    favours = importlib.import_module("favours")
    state = importlib.import_module("modelplan.state")
    stability = importlib.import_module("modelplan.stability")
    start_weights = importlib.import_module("modelplan.start_weights")
    now = time.time()
    ONE, TWO = model("nim", "fav-one-free", None), model("mistral", "fav-two-free", None)
    ROWS = RATED + [ONE, TWO]
    favours.set_favour("nim:fav-one-free", now + 86400, "first favour", ["all"], rank=1, now=now)
    favours.set_favour("mistral:fav-two-free", now + 86400, "second favour", ["all"], rank=2, now=now + 1)

    def links(pol):
        chain, said = plan(module, "code", ROWS, pol)
        return chain, said, {key[0].rsplit("/", 1)[-1]: w for key, w in ((state.ROOM_START.get("code") or {}).get("links") or {}).items()}

    chain, said, found = links(policy())
    check("fixture: the favours lead, in rank order, ahead of every rated model", ids(chain)[:2] == ["fav-one-free", "fav-two-free"], ids(chain))
    check("both favours are links a new room may start on, beside the rated ones in the head's band (shadow mode: picks as equal)",
          {"fav-one-free", "fav-two-free"} <= set(found) and "room start (thompson, picks as equal)" in said, "%s %s" % (sorted(found), said[-500:]))
    for mode in ("equal", "rating", "outcome", "thompson"):
        total = sum(w.get(mode, 0.0) for w in found.values())
        check("%s: each favour's share of the set is at least the floor 0.1" % mode,
              all(found.get("fav-%s-free" % n, {}).get(mode, 0.0) >= 0.1 * total - 1e-3 for n in ("one", "two")), "%s %s" % (mode, found))
    applied = policy(room_start={"mode": "thompson", "thompson": "apply"})
    chain, said, found = links(applied)
    won = state.ROOM_START["code"]["links"]
    rows = [(r, w) for r, w in ((dict(m), won[k]) for k in won for m in chain if k[0].rsplit("/", 1)[-1] == m["id"])]
    by_id = dict(zip([r["id"] for r, _w in rows], start_weights.shares([(r, w) for r, w in rows], "thompson")))
    check("thompson applied: each favour wins at least about the floor share of the draws (within the noise of 1,000 room keys)",
          by_id.get("fav-one-free", 0) >= 0.08 and by_id.get("fav-two-free", 0) >= 0.08, str(by_id))
    check("...and a rated link still gets rooms: the favours do not take the lane", by_id.get("alpha", 0) > 0.1, str(by_id))
    check("`room_start.favour_min_share` moves the floor (0.2: each favour at least 0.18 of the draws)",
          min(dict(zip([r["id"] for r, _w in rows], start_weights.shares(
              [(r, w) for r, w in ((dict(m), (plan(module, "code", ROWS, policy(room_start={"mode": "thompson", "thompson": "apply", "favour_min_share": 0.2})) and
                                              state.ROOM_START["code"]["links"])[k]) for k in state.ROOM_START["code"]["links"] for m in chain if k[0].rsplit("/", 1)[-1] == m["id"])],
              "thompson"))).get(n, 0) for n in ("fav-one-free", "fav-two-free")) >= 0.18)

    def bars(flags, kept_apart=None):
        pol = policy()
        state.reset()
        tiers = {name: dict(tier) for name, tier in pol["tiers"].items()}
        importlib.import_module("modelplan.lane_rules").resolve_lane_rules(ROWS, pol, tiers)
        mine = [dict(m, **(flags.get(m["id"]) or {})) for m in ROWS]
        picked, _ = plan(module, "code", mine, pol)
        picked = [dict(m, **(flags.get(m["id"]) or {})) for m in picked]
        return ids(stability.room_start_fit("code", tiers["code"], picked, pol, kept_apart=kept_apart))

    check("the hard bars still stand for a favour: its account's window used up, or kept apart from this lane, leaves it out",
          "fav-two-free" not in bars({"fav-two-free": {"_spent": 1}}) and "fav-one-free" in bars({"fav-two-free": {"_spent": 1}})
          and "fav-two-free" not in bars({}, kept_apart=lambda row: row["id"] == "fav-two-free"))
    check("an ended favour is no start: the plan without it has the rated links only", (favours.remove("mistral:fav-two-free") or True)
          and "fav-two-free" not in links(policy())[2])
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("favour-room-start: all checks hold")
sys.exit(0)
