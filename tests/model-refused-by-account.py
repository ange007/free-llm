# -*- coding: utf-8 -*-
"""A model its account does not serve is refused on that account by every reader - the gateway, the account check, the planner - and the
marked lanes (`lead`, `last-chance`) ask their head once instead of trusting it blind.

Measured 2026-11-01: an account answered one model 200 and another HTTP 400 "Model id : <model> , has no provider supported"; the planner
still headed `lead` and `last-chance` with that model, because a per-model "not served" verdict came only from probes (401/402/404/410) and
those two lanes are never probed. Plain assertions, no pytest, no network: `python3 tests/model-refused-by-account.py`. The providers and
models below are fixtures; the code under test names none.

  1. a real call answered 400 "has no provider supported": that model is held and refused on its account, another model of the account is
     not; a 400 about the request's shape refuses nothing
  2. the account check (`provider-state`) reads such a refusal in the spend log as the model's, not the account's
  3. the planner: a model refused on its account heads neither marked lane (the next marked provider does); once the refusal's hold has
     ended it heads them again
  4. the head check (`marked.head_answers`): a head the prober finds refused by its account gives way to the next link; an answering head
     stays; a priced head of an account whose paid switch is off is not asked; at most HEAD_PROBES heads are asked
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
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="model-refused-")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
FIRST, NEXT, PLAIN = "modelscope", "groq", "cerebras"           # registry entries with a key; which ones does not matter
KEY, BASE = "MODELSCOPE_API_KEY", "https://api-inference.modelscope.ai/v1"
os.environ[KEY] = "fixture-secret-of-the-account"
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [%s]\n" % FIRST)

import plan_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402

GONE, KEPT = "vendor/flash-model", "vendor/dense-model"
NO_PROVIDER = '{"errors": {"message": "Model id : %s , has no provider supported"}}' % GONE
failed = []


def check(claim, ok, detail=""):
    print("  %-112s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:600] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def deployment(model, ident):
    return {"model_name": "lead", "litellm_params": {"model": "openai/" + model, "api_base": BASE, "api_key": os.environ[KEY]},
            "model_info": {"id": ident}}


class Refusal(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status_code = status


def failure(model, ident, status, text):
    return {"model": model, "exception": Refusal(status, "litellm.BadRequestError: OpenAIException - " + text),
            "litellm_params": {"api_base": BASE, "api_key": os.environ[KEY], "model_info": {"id": ident},
                               "metadata": {"deployment": "openai/" + model, "model_group": "lead"}}}


# 1 ---------------------------------------------------------------------------------------------------------------------------------
print("1. a real call answered 400 'has no provider supported'")
gate = quota_gate.QuotaGate()
gate._learn_from_failure(failure(GONE, "d-gone", 400, NO_PROVIDER))
now = time.time()
store = plan_limits.load()
check("the model is refused on its account", plan_limits.unusable(plan_limits.row_for(store, KEY, GONE, now), now), store)
check("another model of the account is not", plan_limits.row_for(store, KEY, KEPT, now) is None, store)
spent = quota_gate.spent_now(now, quota={}, policy=os.environ["LITELLM_POLICY"], pstate={}, state={})
check("the refused model is out of the candidate lists", not quota_gate.keep(deployment(GONE, "d-gone"), spent), spent)
check("the other model of the account stays in them", quota_gate.keep(deployment(KEPT, "d-kept"), spent), spent)
gate._learn_from_failure(failure(KEPT, "d-kept", 400, '{"message": "tool_call_id call_1 not found in the messages"}'))
check("a 400 about the request's shape refuses nothing", plan_limits.row_for(plan_limits.load(), KEY, KEPT, now) is None)
check("a 400 'Model is unavailable' is a refusal of that model", bool(plan_limits.model_refusal(400, '{"error": {"message": "Model is unavailable"}}')))
check("a 404 naming the model is one", bool(plan_limits.model_refusal(404, "Model 'vendor/x' not found. Its free tier has ended.")))
check("a bare 404 page is a wrong address, not a model", not plan_limits.model_refusal(404, "404 page not found"))
check("a gateway caller refusal (403, no model words) is not one",
      not plan_limits.model_refusal(403, "the lane `lead` is the presiding service, reachable only by the callers the host lists. "
                                         "Received Model Group=lead"))

# 2 ---------------------------------------------------------------------------------------------------------------------------------
print("2. the account check reads the refusal as the model's")
path = os.path.join(ROOT, "litellm", "provider-state")
loader = importlib.machinery.SourceFileLoader("provider_state_for_test", path)
spec = importlib.util.spec_from_loader("provider_state_for_test", loader)
pstate = importlib.util.module_from_spec(spec)
loader.exec_module(pstate)


def metadata(code, message):
    return json.dumps({"user_api_key_alias": "room-x", "error_information": {"error_code": str(code), "error_message": message}})


check("a spend-log failure with 400 'has no provider supported' is the model's", bool(pstate.refused_model(metadata(400, NO_PROVIDER))))
check("one with 402 'API budget exhausted' is the account's", not pstate.refused_model(metadata(402, "API budget exhausted")))
check("one with 429 is the account's meter", not pstate.refused_model(metadata(429, "Model is unavailable right now")))

# 3, 4 ------------------------------------------------------------------------------------------------------------------------------
MODEL_PLAN_PATH = os.path.join(ROOT, "litellm", "model-plan")


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path under `scratch` (as tests/marked-lanes-skip-providers-out-of-planning.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_refused_%d" % id(scratch)
    loader = importlib.machinery.SourceFileLoader(name, MODEL_PLAN_PATH)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    with open(os.path.join(ROOT, "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("TOKENS", "tokens.json"),
                           ("HEALTH_FILE", "health.json"), ("PROVIDER_STATE_FILE", "providers-state.json"), ("USAGE", "usage.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("STEPPED_OFF", "stepped-off.json"), ("QUALITY_INDEX", "quality-index.json"),
                           ("OUTCOMES_FILE", "model-outcomes.json"), ("ROOM_WINDOW_FILE", "room-window.json")):
        target = os.path.join(live, filename)
        setattr(module, attr, target)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, target)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    module.gateway_store.PLAN_LOCK = os.path.join(live, "model-plan.lock")
    return module, live


def model(id_, rating, **extra):
    return dict({"id": id_, "quality": rating, "context": 262144, "free": True, "tool_call": True, "tools_ok": True,
                 "categories": {"overall": rating, "agentic": rating, "coding": rating, "reasoning": rating}}, **extra)


world = tempfile.mkdtemp(prefix="model-refused-plan-")
try:
    module, live = load_model_plan(world)
    import yaml
    state, preview = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.preview")
    marked, stores = importlib.import_module("modelplan.marked"), importlib.import_module("modelplan.stores")
    settings = importlib.import_module("modelplan.settings")
    with open(os.path.join(live, ".env"), "w", encoding="utf-8") as fh:
        for prov in (FIRST, NEXT, PLAIN):
            fh.write("%s=test-not-a-key\n" % stores.key_env(prov).split("/", 1)[1])
    with open(os.path.join(live, "model-catalog.json"), "w", encoding="utf-8") as fh:
        json.dump({"models": {FIRST: [dict(model(GONE, 80.0), provider=FIRST)], NEXT: [dict(model("vendor/next-good", 70.0), provider=NEXT)],
                              PLAIN: [dict(model("vendor/room-model", 60.0), provider=PLAIN)]}}, fh)
    with open(os.path.join(live, "providers.yaml"), "w", encoding="utf-8") as fh:
        yaml.safe_dump({"enabled": [FIRST, NEXT, PLAIN], "paid": {FIRST: True}, "lead": {FIRST: 1, NEXT: 2},
                        "last_chance": {FIRST: 1, NEXT: 2}, "tiers": {"code": {"want": "quality", "min_quality": 10}}}, fh)
    with open(os.path.join(live, "providers-state.json"), "w", encoding="utf-8") as fh:
        json.dump({"providers": {}}, fh)

    def refused_until(until):
        """The account's refusal of GONE on file, held until `until` (None: nothing on file)."""
        limits = {"version": 1, "plans": {}, "models": {}}
        if until is not None:
            plan_limits.refuse(limits, stores.key_env(FIRST).split("/", 1)[1], GONE, FIRST, "HTTP 400 " + NO_PROVIDER, until - plan_limits.REFUSED_HOLD)
        with open(os.path.join(live, "model-limits.json"), "w", encoding="utf-8") as fh:
            json.dump(limits, fh)

    def plan():
        """`gather` and `build_pool` over the scratch world, then the two marked lanes' selection: {lane: [provider/id]}."""
        state.reset() if hasattr(state, "reset") else None
        args = argparse.Namespace(check=True, write=False, verify=False, no_verify=True, reprobe=False, score=False)
        run = state.Run(args=args, only=set())
        with contextlib.redirect_stdout(io.StringIO()):
            for phase in (preview.gather, preview.build_pool):
                if phase(run) is not None:
                    return {}
            lead = marked.plan_lead(run.pool.models, run.pool.lead_pool, run.inputs.pol, run.pool.lead_tail)
            queue = marked.plan_last_chance(run.pool.lc_models, run.inputs.pol, run.pool.queue_tail)
        name = lambda rows: ["%s/%s" % (r.get("provider"), r.get("id")) for r in rows]
        return {"lead": name(lead), "last-chance": name(queue)}

    def heads(got, provider):
        return all((got.get(lane) or [""])[0].startswith(provider + "/") for lane in ("lead", "last-chance"))

    print("3. a model refused on its account heads no marked lane")
    refused_until(None)
    got = plan()
    check("control: with nothing on file it heads both", heads(got, FIRST), got)
    refused_until(time.time() + 3600)
    got = plan()
    check("refused on its account: the next marked provider heads both", heads(got, NEXT), got)
    check("... and the refused model is in neither", not any(GONE in r for rows in got.values() for r in rows), got)
    refused_until(time.time() - 60)
    got = plan()
    check("the refusal's hold has ended: it heads both again", heads(got, FIRST), got)

    print("4. the head check")
    pol = {"paid": {FIRST: True}}

    class Prober(object):
        """Answers as `model-probe`'s probe_cached would: the refused routes with the account's 400, the rest with an answer."""
        def __init__(self, refused):
            self.refused, self.asked = set(refused), []

        def probe_cached(self, provider, model_id, timeout=30, force=False, store=None):
            self.asked.append(model_id)
            if model_id in self.refused:
                return {"ok": False, "cached": False, "error": "HTTP 400 " + NO_PROVIDER.replace(GONE, model_id)}
            return {"ok": True, "cached": False, "latency": 900}

    rows = [dict(model(GONE, 80.0), provider=FIRST), dict(model("vendor/next-good", 70.0), provider=NEXT)]
    prober = Prober([GONE])
    with contextlib.redirect_stdout(io.StringIO()) as said:
        kept = marked.head_answers("lead", rows, pol, prober)
    check("a head its account refuses gives way to the next link", [r["id"] for r in kept] == ["vendor/next-good"], kept)
    check("... which is asked once and stays", prober.asked == [GONE, "vendor/next-good"], prober.asked)
    check("... and the run says why", "is refused by its account" in said.getvalue(), said.getvalue())
    prober = Prober([])
    check("an answering head stays, asked once", marked.head_answers("lead", rows, pol, prober) == rows and prober.asked == [GONE], prober.asked)
    priced = [dict(rows[0], free=False)]
    prober = Prober([GONE])
    check("a priced head of an account whose paid switch is off is not asked",
          marked.head_answers("lead", priced, {"paid": {FIRST: False}}, prober) == priced and not prober.asked, prober.asked)
    many = [dict(model("vendor/m%d" % n, 80.0 - n), provider=FIRST) for n in range(6)]
    prober = Prober([r["id"] for r in many])
    with contextlib.redirect_stdout(io.StringIO()):
        left = marked.head_answers("last-chance", many, pol, prober)
    check("at most HEAD_PROBES heads are asked in one run", len(prober.asked) == settings.HEAD_PROBES
          and len(left) == len(many) - settings.HEAD_PROBES, prober.asked)
    check("no prober (a caller that asks nobody): the chain as given", marked.head_answers("lead", rows, pol, None) == rows)
finally:
    shutil.rmtree(world, ignore_errors=True)
    shutil.rmtree(SCRATCH, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("a model its account does not serve is refused on that account, and the marked lanes ask their head")
sys.exit(0)
