# -*- coding: utf-8 -*-
"""A held fallback does not take the head slot, and a head over its lane's bound is not held against a challenger that may lead inside it.

Measured 2026-11-01 on one gateway (`model-plan --check --no-verify`, read-only): the planner proposed a newcomer rated 78.2 for the head of
`strong` (floor 70, head bound 120 s). `plan_gate.hold_members` let a live fallback rated 17.5 (3 measured calls), in the lane for under
24 h, take back the slot of the only newcomer - the head slot - so `stability.hold_head` compared the live head (rated 77.7, p95 219 s, over
the bound) with that fallback, not with the newcomer, and the slow head stayed; the run after, the dwell held it against the newcomer.
Plain assertions, no pytest: `python3 tests/held-fallback-takes-no-head-slot.py`. Nothing under /etc/litellm is read.

  1. the measured case through the planner's own hold pass (`chain._hold`): the newcomer leads, the fallback leaves, the slow head stays a link
  2. the plan names both head candidates, their rating and latency, and why the head moved or held
  3. the head slot is the live head's alone: the head is decided (`hold_head`) before a held fallback is given the proposed head's slot, a held
     fallback that may lead does not take it either; a live head the proposal left out takes it back while it may lead, and leaves when it may
     not and the head is the only slot
  4. a challenger under the floor, or one nobody timed, does not move a head over the bound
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
import time
import types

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
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/lane-heads-capacity-bound-apart.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_heldslot_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"),
                           ("HEALTH_FILE", "health.json"), ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module


def model(provider, id_, rating):
    return {"provider": provider, "id": id_, "quality": rating, "context": 262144, "latency": 1000, "capacity": 57600, "free": True,
            "tool_call": True, "categories": {"agentic": rating, "coding": rating, "reasoning": rating, "overall": rating},
            "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0, "probe_slow": False}


scratch = tempfile.mkdtemp(prefix="held-slot-")
try:
    module = load_model_plan(scratch)
    import yaml
    state, ordering = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.ordering")
    stability, writer = importlib.import_module("modelplan.stability"), importlib.import_module("modelplan.writer")
    chain, evidence = importlib.import_module("modelplan.chain"), importlib.import_module("modelplan.evidence")
    TIER = {"want": "quality", "rating_category": "agentic", "min_quality": 70}
    POLICY = {"enabled": ["nim", "hetzner", "openrouter"], "paid": {}, "midchain_unsafe": [], "tiers": {"strong": dict(TIER)}}
    state.POLICY_CACHE.clear()
    state.POLICY_CACHE.update(POLICY)
    now = time.time()
    # the measured lane: the live head (slow), a fallback under the floor that entered an hour ago (weak), a fallback that stays (other);
    # the proposal: a newcomer rated 78.2 at the head (fast), the weak fallback dropped
    slow, weak = model("nim", "vendor/slow-head", 77.7), model("openrouter", "vendor/weak-fallback", 17.5)
    other, fast = model("openrouter", "vendor/other-link", 72.0), model("hetzner", "vendor/fast-newcomer", 78.2)
    over = {"vendor/slow-head"}
    timed = {"vendor/slow-head": (56.0, 218.7, 1026), "vendor/fast-newcomer": (6.6, 67.9, 421), "vendor/weak-fallback": (5.0, 9.0, 3),
             "vendor/other-link": (8.0, 40.0, 400)}
    ordering.over_lane_bound = lambda item, name, pol, now=None: item.get("id") in over
    evidence.latency_record = lambda item: ({"p50": timed[item["id"]][0], "p95": timed[item["id"]][1], "n": timed[item["id"]][2]}
                                            if item.get("id") in timed else None)
    stability.head_failed = lambda item, name, pol, limit: ""
    stability.member_dead = lambda item, name, tier, pol: ""     # every live member still works (measured: the fallback was held, not removed)

    def live(rows, since):
        """The live config of `strong`: `rows` head first, each in the lane since `since[id]`."""
        entries = []
        for index, row in enumerate(rows):
            entry = writer.as_entry("strong", row, link=bool(index))
            entry["model_name"] = "strong" if not index else "strong-fb%d" % index
            entry["model_info"] = dict(entry.get("model_info") or {}, since=int(since[row["id"]]))
            entries.append(entry)
        cfg = {"model_list": entries, "router_settings": {"fallbacks": [{"strong": [e["model_name"] for e in entries[1:]]}]}}
        with open(module.gateway_store.CONFIG, "w", encoding="utf-8") as fh:
            yaml.safe_dump(cfg, fh)
        state._PREVIOUS.clear()
        state.HEAD_COUNT.clear()

    def hold(proposal, models):
        """`chain._hold` - the planner's own hold pass - over `proposal`; returns (ids, what it printed)."""
        lane = types.SimpleNamespace(name="strong", tier=dict(TIER), pol=POLICY, models=[dict(m) for m in models], heads_taken=set(),
                                     counts_before={})
        rows = {m["id"]: m for m in lane.models}
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            out = chain._hold(lane, [rows[m["id"]] for m in proposal])
        return [m["id"] for m in out], said.getvalue()

    # ---- 1. the measured case ---------------------------------------------------------------------------------------------------------
    print("1. the measured case: a newcomer rated 78.2 inside the bound, a fallback rated 17.5 an hour in the lane, a head rated 77.7 over it")
    hour = {"vendor/slow-head": now - 3600, "vendor/weak-fallback": now - 3600, "vendor/other-link": now - 30 * 3600}
    everyone = [slow, weak, other, fast]
    live([slow, weak, other], hour)
    got, said = hold([fast, other, slow], everyone)
    check("the newcomer leads", got[0] == "vendor/fast-newcomer", got)
    check("the fallback under the floor does not take the head slot: it leaves", "vendor/weak-fallback" not in got, got)
    check("the slow head stays in the chain as a link", "vendor/slow-head" in got[1:], got)
    check("the chain is as long as the proposal", len(got) == 3, got)

    # ---- 2. the plan says what it compared ----------------------------------------------------------------------------------------------
    print("2. the plan names the head candidates and why")
    line = next((x for x in said.splitlines() if "strong: head " in x), "")
    check("both candidates are named with their rating and latency",
          "vendor/fast-newcomer (rated 78.2, p50 6.6 p95 67.9 s (421))" in line and "vendor/slow-head (rated 77.7, p50 56.0 p95 218.7 s (1026))" in line,
          line)
    check("... and why the head moved", "the challenger leads" in line and "head bound" in line, line)
    check("the fallback's leaving says the newcomer took the head",
          "vendor/weak-fallback leaves - the only slot held for it is the head, and " in said and "vendor/fast-newcomer leads" in said, said)
    check("the head is decided before the fallback's slot: the comparison is printed first",
          said.find("strong: head ") < said.find("vendor/weak-fallback leaves"), said)
    over.clear()
    live([slow, weak, other], hour)
    got, said = hold([fast, other, slow], everyone)
    line = next((x for x in said.splitlines() if "strong: head " in x), "")
    check("inside the bound and 0.5 points apart, the live head stays, and the plan says why",
          got[0] == "vendor/slow-head" and "the live head stays: the challenger is not 5.0 points better" in line, (got, line))
    check("... and the held fallback takes back the newcomer's slot, now behind the head: the live chain is unchanged",
          got == ["vendor/slow-head", "vendor/weak-fallback", "vendor/other-link"], got)
    over.add("vendor/slow-head")

    # ---- 3. the head slot is the live head's alone --------------------------------------------------------------------------------------
    print("3. the head slot")
    able = model("openrouter", "vendor/able-fallback", 75.0)
    timed["vendor/able-fallback"] = (7.0, 50.0, 300)
    live([slow, able, other], dict(hour, **{"vendor/able-fallback": now - 3600}))
    got, _said = hold([fast, other, slow], [slow, able, other, fast])
    check("a held fallback that may lead does not take the head slot either: the newcomer is compared with the live head",
          got[0] == "vendor/fast-newcomer" and "vendor/able-fallback" not in got, got)
    spare = model("openrouter", "vendor/spare-newcomer", 71.0)
    live([slow, weak, other], hour)
    got, _said = hold([fast, spare, other, slow], everyone + [spare])
    check("with a newcomer behind the head, the held fallback takes that slot and the head is decided apart",
          got[0] == "vendor/fast-newcomer" and "vendor/weak-fallback" in got and "vendor/spare-newcomer" not in got, got)
    over.clear()
    live([slow, other], {"vendor/slow-head": now - 3600, "vendor/other-link": now - 30 * 3600})
    got, _said = hold([fast, other], [slow, other, fast])
    check("a live head the proposal left out takes the head slot back while it may lead (the old hold)", got[0] == "vendor/slow-head", got)
    over.add("vendor/slow-head")
    live([slow, other], {"vendor/slow-head": now - 3600, "vendor/other-link": now - 30 * 3600})
    got, _said = hold([fast, other], [slow, other, fast])
    check("... and leaves when it may not lead and the head is the only slot", got == ["vendor/fast-newcomer", "vendor/other-link"], got)

    # ---- 4. what does not move a head over the bound -------------------------------------------------------------------------------------
    print("4. a challenger that may not lead")
    low = model("hetzner", "vendor/low-newcomer", 60.0)
    timed["vendor/low-newcomer"] = (5.0, 30.0, 500)
    live([slow, other], {"vendor/slow-head": now - 3600, "vendor/other-link": now - 30 * 3600})
    got, _said = hold([low, slow, other], [slow, other, low])
    check("a challenger under the floor does not move it", got[0] == "vendor/slow-head", got)
    timed["vendor/fast-newcomer"] = (6.6, 67.9, 3)
    got, _said = hold([fast, slow, other], [slow, other, fast])
    check("a challenger nobody timed (3 calls) does not move it", got[0] == "vendor/slow-head", got)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all held-slot checks hold")
sys.exit(0)
