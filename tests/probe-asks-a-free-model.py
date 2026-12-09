# -*- coding: utf-8 -*-
"""The account check asks a model the catalogue marks free, and a 402 that says THAT model is paid refuses the model, not the provider.

Measured 2026-11-05: a newly added provider was marked `failing` (calls 0) because the probe asked the catalogue's FIRST id, a paid router
(`free` unknown), and got HTTP 402 "Paid Model - Credits Required ... switch to a free model" with `"balance": 0`, although the catalogue
lists many models marked free. Plain assertions, no pytest, no network: `python3 tests/probe-asks-a-free-model.py`. The provider and the
models are fixtures from that recording; the code under test names none.

  1. the one reading: that 402 is a refusal of the model (the balance field does not make it the account's); a plain "insufficient
     balance" 402 and a key refusal are still the account's
  2. the probe order (`catalogue_ids_for`): free models first, then unknown, priced ones only when the provider's paid switch is on
  3. the probe (`probe_full`): a paid router refused with that 402 is filed and the next free model is asked; the provider answers
  4. when every probed model is refused the provider is failing (the refusal is returned), and the refusals are filed
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="probe-free-model-")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
BASKET, KEY = "kilo", None
sys.modules["litellm"] = None

import plan_limits                                           # noqa: E402
import provider_map                                          # noqa: E402

KEY = provider_map.env_of(BASKET)
os.environ[KEY] = "fixture-secret-of-the-account"
PAID_402 = ('{"error":{"title":"Paid Model - Credits Required","message":"Add credits to continue, or switch to a free model",'
            '"balance":0,"buyCreditsUrl":"https://example.invalid/credits"}}')
ROUTER, PAID, FREE1, FREE2, FREE3 = "vendor-auto/efficient", "vendor/big-paid", "vendor/step-free", "vendor/mini:free", "vendor/nemo:free"
ROWS = [{"id": ROUTER, "free": None}, {"id": PAID, "free": False}, {"id": FREE1, "free": True}, {"id": "vendor/x", "free": None},
        {"id": FREE2, "free": True}, {"id": FREE3, "free": True}]
failed = []


def check(claim, ok, detail=""):
    print("  %-112s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:600] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


path = os.path.join(ROOT, "litellm", "provider-state")
loader = importlib.machinery.SourceFileLoader("provider_state_free_model", path)
spec = importlib.util.spec_from_loader("provider_state_free_model", loader)
pstate = importlib.util.module_from_spec(spec)
loader.exec_module(pstate)
pstate.CATALOGUE = os.path.join(SCRATCH, "model-catalog.json")
pstate.POLICY = os.path.join(SCRATCH, "providers.yaml")
pstate.ENV_FILE = os.path.join(SCRATCH, ".env")
pstate.say = lambda text: None
with open(pstate.CATALOGUE, "w", encoding="utf-8") as handle:
    json.dump({"models": {BASKET: ROWS}}, handle)
with open(pstate.ENV_FILE, "w", encoding="utf-8") as handle:
    handle.write("%s=fixture-secret-of-the-account\n" % KEY)


def policy(paid):
    with open(pstate.POLICY, "w", encoding="utf-8") as handle:
        handle.write("enabled: [%s]\npaid: {%s: %s}\n" % (BASKET, BASKET, "true" if paid else "false"))


try:
    print("1. the 402 of a paid model refuses the model")
    check("'Paid Model - Credits Required' with a balance field is a refusal of the model", bool(plan_limits.model_refusal(402, PAID_402)))
    check("... the same read by its status alone", bool(plan_limits.model_refusal(None, "HTTP 402 - " + PAID_402)))
    check("a 402 'insufficient balance' is still the account's", not plan_limits.model_refusal(402, '{"message": "insufficient balance"}'))
    check("a 402 'API budget exhausted' is still the account's", not plan_limits.model_refusal(402, "HTTP 402: API budget exhausted"))
    check("a paid-model 402 that also says the key is invalid is the key's", not plan_limits.model_refusal(402, PAID_402 + " invalid api key"))
    check("a 429 naming a paid model is a meter", not plan_limits.model_refusal(429, PAID_402))

    print("2. the probe order")
    policy(False)
    check("free first, then unknown, no priced model while the paid switch is off",
          pstate.catalogue_ids_for(BASKET) == [FREE1, FREE2, FREE3, ROUTER, "vendor/x"], pstate.catalogue_ids_for(BASKET))
    policy(True)
    check("with the paid switch on the priced ones come last", pstate.catalogue_ids_for(BASKET) == [FREE1, FREE2, FREE3, ROUTER, "vendor/x", PAID])
    policy(False)

    print("3. a paid model's 402 moves the probe on")
    item = {"id": BASKET, "api_base": "https://example.invalid/v1", "env": [KEY]}
    asked = []

    def answers(base, key, model, basket):
        asked.append(model)
        if model in (ROUTER, PAID):
            return False, "HTTP 402 - " + PAID_402, (402, PAID_402)
        return True, "answered: ready", None

    pstate.ask_once = answers
    ok, note, refusal = pstate.probe_full(item, BASKET, pstate.tier_first(item, pstate.catalogue_ids_for(BASKET)))
    check("the first model asked is one marked free, and it answers", ok is True and asked == [FREE1], (ok, asked))
    # The router asked first (an older catalogue order) is refused for itself and the next one answers.
    asked.clear()
    ok, note, refusal = pstate.probe_full(item, BASKET, [ROUTER, FREE1])
    row = plan_limits.row_for(plan_limits.load(), KEY, ROUTER, time.time())
    check("a paid router refused with that 402 is filed as refused and the next model is asked", ok is True and asked == [ROUTER, FREE1], (ok, asked))
    check("... the refusal is on the model's row, held", plan_limits.unusable(row, time.time()), row)
    asked.clear()
    ok, note, refusal = pstate.probe_full(item, BASKET, [ROUTER, FREE1])
    check("a model filed as refused is not asked again", ok is True and asked == [FREE1], asked)

    print("4. every probed model refused: the provider is failing")
    pstate.ask_once = lambda base, key, model, basket: (False, "HTTP 402 - " + PAID_402, (402, PAID_402))
    ok, note, refusal = pstate.probe_full(item, BASKET, pstate.tier_first(item, pstate.catalogue_ids_for(BASKET)))
    store = plan_limits.load()
    filed = [m for m in (FREE1, FREE2, FREE3) if plan_limits.unusable(plan_limits.row_for(store, KEY, m, time.time()), time.time())]
    check("no model answered: the result is the refusal (the state rule marks the provider failing)", ok is False and refusal and refusal[0] == 402, (ok, refusal))
    check("... after asking PROBE_TRIES models, each filed", len(filed) == min(pstate.PROBE_TRIES, 3), filed)
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("the probe asks a free model first, and a paid model's 402 refuses the model, not the provider")
sys.exit(0)
