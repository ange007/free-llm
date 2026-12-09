# -*- coding: utf-8 -*-
"""A provider out of the planning (its key refused, or paused) heads no lane: not through its paid switch, not through a lead or a
last-chance mark. A provider merely `failing` on its probe models stays planned where the owner's paid switch or a mark names it.

Measured 2026-11-01 on one gateway: the planner printed "<provider> is refusing everything (HTTP 403 - not available on this plan) - out of
the planning", yet the provider's paid switch put it back and its model headed `lead` and `last-chance`. The verdict was its probe models'
(state `failing`): a direct call of another model on the same key answered 200, the account's allowance untouched. So an account fact
(key refused, paused) is out everywhere; a probe-model verdict takes out only a provider nothing but the panel's free list names.
Plain assertions, no pytest: `python3 tests/marked-lanes-skip-providers-out-of-planning.py`. Nothing under /etc/litellm is read: the
planner's own first phases (`gather`, `build_pool`) and the marked lanes' selection run over a scratch world.

  1. a provider marked first for `lead` and `last-chance`, paid on, its key refused: in neither lane; the next marked provider heads both
  2. paused (the policy's `paused:`): the same
  3. failing on its probe models (403): planned still, it heads both, and the run says so instead of "out of the planning"
  4. answering: it heads both
  5. an unmarked free provider failing: out of the planning
"""
import argparse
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
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/lane-heads-capacity-bound-apart.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_outplan_%d" % id(scratch)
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
    return module, live


def model(id_, rating):
    return {"id": id_, "quality": rating, "context": 262144, "free": True, "tool_call": True, "tools_ok": True,
            "categories": {"overall": rating, "agentic": rating, "coding": rating, "reasoning": rating}}


# Providers of the registry, each with a key: the first marked first, the second next, the third unmarked (the room lanes' pool, which a
# run needs to plan at all). Which ones does not matter.
FIRST, NEXT, PLAIN = "modelscope", "groq", "cerebras"

scratch = tempfile.mkdtemp(prefix="out-of-planning-")
try:
    module, live = load_model_plan(scratch)
    import yaml
    state, preview = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.preview")
    marked, stores = importlib.import_module("modelplan.marked"), importlib.import_module("modelplan.stores")
    with open(os.path.join(live, ".env"), "w", encoding="utf-8") as fh:
        for prov in (FIRST, NEXT, PLAIN):
            fh.write("%s=test-not-a-key\n" % stores.key_env(prov).split("/", 1)[1])
    with open(os.path.join(live, "model-catalog.json"), "w", encoding="utf-8") as fh:
        json.dump({"models": {FIRST: [dict(model("vendor/first-strong", 80.0), provider=FIRST)], NEXT: [dict(model("vendor/next-good", 70.0), provider=NEXT)],
                              PLAIN: [dict(model("vendor/room-model", 60.0), provider=PLAIN)]}}, fh)
    policy = {"enabled": [FIRST, NEXT, PLAIN], "paid": {FIRST: True}, "lead": {FIRST: 1, NEXT: 2}, "last_chance": {FIRST: 1, NEXT: 2},
              "tiers": {"code": {"want": "quality", "min_quality": 10}}}

    def run_with(provider_state, paused=None):
        """`gather` and `build_pool` over the scratch world, then the two marked lanes' selection; returns ({lane: [provider/id]}, printed)."""
        with open(os.path.join(live, "providers.yaml"), "w", encoding="utf-8") as fh:
            yaml.safe_dump(dict(policy, **({"paused": paused} if paused else {})), fh)
        with open(os.path.join(live, "providers-state.json"), "w", encoding="utf-8") as fh:
            json.dump({"providers": provider_state}, fh)
        state.reset() if hasattr(state, "reset") else None
        args = argparse.Namespace(check=True, write=False, verify=False, no_verify=True, reprobe=False, score=False)
        run = state.Run(args=args, only=set())
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            for phase in (preview.gather, preview.build_pool):
                code = phase(run)
                if code is not None:
                    return {"stopped": code}, said.getvalue()
            lead = marked.plan_lead(run.pool.models, run.pool.lead_pool, run.inputs.pol, run.pool.lead_tail)
            queue = marked.plan_last_chance(run.pool.lc_models, run.inputs.pol, run.pool.queue_tail)
        name = lambda rows: ["%s/%s" % (r.get("provider"), r.get("id")) for r in rows]
        return {"lead": name(lead), "last-chance": name(queue)}, said.getvalue()

    def heads(got, provider):
        return all((got.get(lane) or [""])[0].startswith(provider + "/") for lane in ("lead", "last-chance"))

    def absent(got, provider):
        return not any(r.startswith(provider + "/") for lane in ("lead", "last-chance") for r in got.get(lane) or [])

    print("1. the first marked provider's key is refused")
    got, said = run_with({FIRST: {"basket": FIRST, "state": "key_invalid", "key_error": {"code": "api_key_expired"}, "answers": False}})
    check("the run says it is out of the planning", "%s is refusing everything" % FIRST in said, said[-2000:])
    check("`lead` and `last-chance` are headed by the next marked provider", heads(got, NEXT), got)
    check("... and the refused provider is in neither", absent(got, FIRST), got)

    print("2. paused by the policy")
    got, said = run_with({}, paused={FIRST: {"retry_after": "2099-01-01", "reason": "the owner paused it"}})
    check("a paused provider heads neither lane either", heads(got, NEXT) and absent(got, FIRST), got)

    print("3. failing on its probe models (403), its paid switch on and marked")
    got, said = run_with({FIRST: {"basket": FIRST, "state": "failing", "last_error": "HTTP 403", "answers": False}})
    check("it stays planned, and the run says why", "%s fails its probe models" % FIRST in said and "is refusing everything" not in said, said[-2000:])
    check("it heads both marked lanes (marked first, rated higher): each model is judged by its own verdicts", heads(got, FIRST), got)

    print("4. the same provider answering")
    got, said = run_with({FIRST: {"basket": FIRST, "state": "working", "answers": True}})
    check("it heads both again", heads(got, FIRST), got)

    print("5. an unmarked free provider failing on its probe models")
    got, said = run_with({PLAIN: {"basket": PLAIN, "state": "failing", "last_error": "HTTP 403", "answers": False}})
    check("only the panel's free list names it: out of the planning", "%s is refusing everything" % PLAIN in said, said[-2000:])
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all out-of-planning checks hold")
sys.exit(0)
