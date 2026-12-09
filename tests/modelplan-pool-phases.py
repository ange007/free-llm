# -*- coding: utf-8 -*-
"""`modelplan.preview.build_pool` makes the rows the lanes plan from: the catalogue of the enabled services, priced, capped, with the paid switch and the
lane setting applied, then split into the ordinary pool, the last-chance queue, the lead lane and the scarce, and the plan log said as it goes. It was one
function of 225 lines; it is cut into named phases and has to make what it made. This test runs `gather` and `build_pool` over a scratch world (nothing under
/etc/litellm is read) for four catalogues and holds, for each, the exit code, the plan log, every pool the run fills (rows with all their keys) and the
singletons the function fills; `tests/function-size.py` holds the size of the function.

Plain assertions, offline, the scratch world in a temporary directory: `python3 tests/modelplan-pool-phases.py`.
`MODELPLAN_POOL_DUMP=1` prints the observed worlds as the literal this file holds.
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
        print("  FAIL  %s%s" % (claim, "  " + str(detail)[:900] if detail else ""))


def load_model_plan(scratch):
    """A fresh `model-plan` module with every store path redirected under `scratch` (as tests/marked-lanes-skip-providers-out-of-planning.py does)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    name = "model_plan_pool_%d" % id(scratch)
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


def model(id_, rating, **more):
    return dict({"id": id_, "quality": rating, "context": 262144, "free": True, "tool_call": True, "tools_ok": True,
                 "categories": {"overall": rating, "agentic": rating, "coding": rating, "reasoning": rating}}, **more)


# Providers of the registry, each with a key: which ones does not matter.
FIRST, NEXT, PLAIN = "modelscope", "groq", "cerebras"
EXPECTED = [
    ['marked lanes, a paid switch on one account, priced rows of the others', {'auditioned': {}, 'code': None, 'evidence': {'code': {}, 'code-free': {}}, 'floors': {'code': 'pinned by the policy: min_quality 10', 'code-free': 'pinned by the policy: min_quality 10', 'interactive': 'derived 60: the 0.5 quantile of agentic on 3 routes that pass the hard checks (window 0)'}, 'have': ['cerebras', 'groq', 'modelscope'], 'lc_models': [{'_price_class': 'free', '_token_bound': False, 'capacity': 400, 'categories': {'agentic': 70.0, 'coding': 70.0, 'overall': 70.0, 'reasoning': 70.0}, 'context': 262144, 'free': True, 'id': 'vendor/next-good', 'provider': 'groq', 'quality': 70.0, 'tool_call': True, 'tools_ok': True}, {'_price_class': 'priced', '_token_bound': True, 'capacity': 400, 'categories': {'agentic': 72.0, 'coding': 72.0, 'overall': 72.0, 'reasoning': 72.0}, 'context': 262144, 'free': False, 'id': 'vendor/next-priced', 'price_in': 1.0, 'price_out': 2.0, 'provider': 'groq', 'quality': 72.0, 'tool_call': True, 'tools_ok': True}], 'lead_pool': [{'_token_bound': False, 'capacity': 1500, 'categories': {'agentic': 80.0, 'coding': 80.0, 'overall': 80.0, 'reasoning': 80.0}, 'context': 262144, 'free': True, 'id': 'vendor/first-strong', 'provider': 'modelscope', 'quality': 80.0, 'tool_call': True, 'tools_ok': True}], 'lead_tail': [], 'learned': {'models': {}, 'plans': {}, 'version': 1}, 'log': '  lane condense: not in the policy - planned from the default ({"min_capacity": 800, "min_quality": 45, "min_steps_per_minute": 1, "rating_category": "overall", "tool_calls": false, "want": "speed", "weights": {"rating": 0.6}})\n  lane interactive: not in the policy - planned from the default ({"min_steps_per_minute": 1, "want": "quality"})\nLast chance (queue order): 1 groq\nLead (presiding service, order): 1 modelscope\nCatalogue: 5 models from the enabled services (cerebras, groq, modelscope)\n  cerebras: 2 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  modelscope: 1 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  2 of them belong to the last-chance queue and are kept out of every other lane\n  floor code: pinned by the policy: min_quality 10\n  floor code-free: pinned by the policy: min_quality 10\n  floor interactive: derived 60: the 0.5 quantile of agentic on 3 routes that pass the hard checks (window 0)\nReliability: a flat 7-day per-provider mean (marked `!`) - `model-reliability` has not written per-day buckets yet, so no route is judged on its own record\n\n', 'models': [{'_token_bound': False, 'capacity': 1500, 'categories': {'agentic': 80.0, 'coding': 80.0, 'overall': 80.0, 'reasoning': 80.0}, 'context': 262144, 'free': True, 'id': 'vendor/first-strong', 'provider': 'modelscope', 'quality': 80.0, 'tool_call': True, 'tools_ok': True}, {'_token_bound': False, 'capacity': 100, 'categories': {'agentic': 60.0, 'coding': 60.0, 'overall': 60.0, 'reasoning': 60.0}, 'context': 262144, 'free': True, 'id': 'vendor/room-a', 'provider': 'cerebras', 'quality': 60.0, 'tool_call': True, 'tools_ok': True}, {'_token_bound': False, 'capacity': 7, 'categories': {'agentic': 58.0, 'coding': 58.0, 'overall': 58.0, 'reasoning': 58.0}, 'context': 262144, 'free': True, 'id': 'vendor/room-b', 'provider': 'cerebras', 'quality': 58.0, 'tool_call': True, 'tools_ok': True}], 'probe_regime': [], 'queue_tail': [], 'quota_kinds': {'rows': {}}, 'scarce_pool': [], 'spent_rows': []}],
    ['a lead-only provider and a price class switched off by the lane setting', {'auditioned': {}, 'code': None, 'evidence': {'code': {}, 'code-free': {}}, 'floors': {'code': 'pinned by the policy: min_quality 10', 'code-free': 'pinned by the policy: min_quality 10', 'interactive': 'derived 66: the 0.5 quantile of agentic on 4 routes that pass the hard checks (window 0)'}, 'have': ['cerebras', 'groq', 'modelscope'], 'lc_models': [], 'lead_pool': [{'_token_bound': False, 'capacity': 1500, 'categories': {'agentic': 80.0, 'coding': 80.0, 'overall': 80.0, 'reasoning': 80.0}, 'context': 262144, 'free': True, 'id': 'vendor/first-strong', 'provider': 'modelscope', 'quality': 80.0, 'tool_call': True, 'tools_ok': True}], 'lead_tail': [], 'learned': {'models': {}, 'plans': {}, 'version': 1}, 'log': '  lane condense: not in the policy - planned from the default ({"min_capacity": 800, "min_quality": 45, "min_steps_per_minute": 1, "rating_category": "overall", "tool_calls": false, "want": "speed", "weights": {"rating": 0.6}})\n  lane interactive: not in the policy - planned from the default ({"min_steps_per_minute": 1, "want": "quality"})\nLead (presiding service, order): 1 modelscope\nCatalogue: 4 models from the enabled services (cerebras, groq, modelscope)\n  groq: 1 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  modelscope: 1 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  cerebras: 2 model(s) left out - the lane setting of their price class is off\n  floor code: pinned by the policy: min_quality 10\n  floor code-free: pinned by the policy: min_quality 10\n  floor interactive: derived 66: the 0.5 quantile of agentic on 4 routes that pass the hard checks (window 0)\nReliability: a flat 7-day per-provider mean (marked `!`) - `model-reliability` has not written per-day buckets yet, so no route is judged on its own record\n\n', 'models': [{'_token_bound': False, 'capacity': 1500, 'categories': {'agentic': 80.0, 'coding': 80.0, 'overall': 80.0, 'reasoning': 80.0}, 'context': 262144, 'free': True, 'id': 'vendor/first-strong', 'provider': 'modelscope', 'quality': 80.0, 'tool_call': True, 'tools_ok': True}, {'_token_bound': False, 'capacity': 400, 'categories': {'agentic': 70.0, 'coding': 70.0, 'overall': 70.0, 'reasoning': 70.0}, 'context': 262144, 'free': True, 'id': 'vendor/next-good', 'provider': 'groq', 'quality': 70.0, 'tool_call': True, 'tools_ok': True}, {'_prepaid': True, '_price_class': 'included', '_token_bound': False, 'capacity': 100, 'categories': {'agentic': 62.0, 'coding': 62.0, 'overall': 62.0, 'reasoning': 62.0}, 'context': 262144, 'free': True, 'id': 'vendor/room-included', 'included': True, 'provider': 'cerebras', 'quality': 62.0, 'tool_call': True, 'tools_ok': True}, {'_price_class': 'unknown', '_token_bound': False, 'capacity': 100, 'categories': {'agentic': 50.0, 'coding': 50.0, 'overall': 50.0, 'reasoning': 50.0}, 'context': 262144, 'free': False, 'id': 'vendor/room-unpriced', 'provider': 'cerebras', 'quality': 50.0, 'tool_call': True, 'tools_ok': True}], 'probe_regime': [], 'queue_tail': [], 'quota_kinds': {'rows': {}}, 'scarce_pool': [], 'spent_rows': []}],
    ['a provider that is not enabled, one marked for last chance only', {'auditioned': {}, 'code': None, 'evidence': {'code': {}, 'code-free': {}}, 'floors': {'code': 'pinned by the policy: min_quality 10', 'code-free': 'pinned by the policy: min_quality 10', 'interactive': 'no derived floor: 1 rated route(s) pass the hard checks (3 needed) - nothing is refused on rating'}, 'have': ['cerebras', 'groq', 'modelscope'], 'lc_models': [{'_token_bound': False, 'capacity': 100, 'categories': {'agentic': 60.0, 'coding': 60.0, 'overall': 60.0, 'reasoning': 60.0}, 'context': 262144, 'free': True, 'id': 'vendor/room-a', 'provider': 'cerebras', 'quality': 60.0, 'tool_call': True, 'tools_ok': True}, {'_token_bound': False, 'capacity': 7, 'categories': {'agentic': 58.0, 'coding': 58.0, 'overall': 58.0, 'reasoning': 58.0}, 'context': 262144, 'free': True, 'id': 'vendor/room-b', 'provider': 'cerebras', 'quality': 58.0, 'tool_call': True, 'tools_ok': True}], 'lead_pool': [], 'lead_tail': [], 'learned': {'models': {}, 'plans': {}, 'version': 1}, 'log': '  lane condense: not in the policy - planned from the default ({"min_capacity": 800, "min_quality": 45, "min_steps_per_minute": 1, "rating_category": "overall", "tool_calls": false, "want": "speed", "weights": {"rating": 0.6}})\n  lane interactive: not in the policy - planned from the default ({"min_steps_per_minute": 1, "want": "quality"})\nLast chance (queue order): 1 cerebras\nCatalogue: 3 models from the enabled services (cerebras, groq)\n  cerebras: 2 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  groq: 1 model(s) with a price or none stated are left out - paid use is off for it (its free models stay)\n  2 of them belong to the last-chance queue and are kept out of every other lane\n  floor code: pinned by the policy: min_quality 10\n  floor code-free: pinned by the policy: min_quality 10\n  floor interactive: no derived floor: 1 rated route(s) pass the hard checks (3 needed) - nothing is refused on rating\nReliability: a flat 7-day per-provider mean (marked `!`) - `model-reliability` has not written per-day buckets yet, so no route is judged on its own record\n\n', 'models': [{'_token_bound': False, 'capacity': 400, 'categories': {'agentic': 70.0, 'coding': 70.0, 'overall': 70.0, 'reasoning': 70.0}, 'context': 262144, 'free': True, 'id': 'vendor/next-good', 'provider': 'groq', 'quality': 70.0, 'tool_call': True, 'tools_ok': True}], 'probe_regime': [], 'queue_tail': [], 'quota_kinds': {'rows': {}}, 'scarce_pool': [], 'spent_rows': []}],
    ['a catalogue that holds nothing of the enabled services', {'auditioned': {}, 'code': 1, 'evidence': {'code': {}, 'code-free': {}}, 'floors': {'code': 'pinned by the policy: min_quality 10', 'code-free': 'pinned by the policy: min_quality 10', 'interactive': 'no derived floor: 0 rated route(s) pass the hard checks (3 needed) - nothing is refused on rating'}, 'have': [], 'lc_models': [], 'lead_pool': [], 'lead_tail': [], 'learned': {'models': {}, 'plans': {}, 'version': 1}, 'log': '  lane condense: not in the policy - planned from the default ({"min_capacity": 800, "min_quality": 45, "min_steps_per_minute": 1, "rating_category": "overall", "tool_calls": false, "want": "speed", "weights": {"rating": 0.6}})\n  lane interactive: not in the policy - planned from the default ({"min_steps_per_minute": 1, "want": "quality"})\nCatalogue: 0 models from the enabled services (cerebras, groq, modelscope)\n  floor code: pinned by the policy: min_quality 10\n  floor code-free: pinned by the policy: min_quality 10\n  floor interactive: no derived floor: 0 rated route(s) pass the hard checks (3 needed) - nothing is refused on rating\nReliability: a flat 7-day per-provider mean (marked `!`) - `model-reliability` has not written per-day buckets yet, so no route is judged on its own record\n  [!] cerebras: the registry says it bills per use and paid use is off for it - its listing holds priced models only, so none of it is in the catalogue (`paid: {cerebras: true}` enrols them; the catalogue is not at fault)\n  [!!] not in the catalogue: groq, modelscope — re-run `model-catalog` without --provider\n  The catalogue holds no model from the allowed services, so there is nothing to plan.\n  [!!] no free model for any lane: check the catalogue/probe\n', 'models': [], 'probe_regime': [], 'queue_tail': [], 'quota_kinds': {}, 'scarce_pool': [], 'spent_rows': []}],
]


def worlds():
    """(label, catalogue rows per provider, policy, written)"""
    full = {FIRST: [dict(model("vendor/first-strong", 80.0), provider=FIRST), dict(model("vendor/first-priced", 75.0, free=False, price_in=1.0, price_out=2.0), provider=FIRST)],
            NEXT: [dict(model("vendor/next-good", 70.0), provider=NEXT), dict(model("vendor/next-priced", 72.0, free=False, price_in=1.0, price_out=2.0), provider=NEXT)],
            PLAIN: [dict(model("vendor/room-a", 60.0), provider=PLAIN), dict(model("vendor/room-b", 58.0), provider=PLAIN),
                    dict(model("vendor/room-included", 62.0, free=False, included=True), provider=PLAIN), dict(model("vendor/room-unpriced", 50.0, free=None), provider=PLAIN)]}
    base = {"enabled": [FIRST, NEXT, PLAIN], "capacity": {PLAIN: 100, NEXT: 400}, "model_capacity": {"room-b": 7},
            "tiers": {"code": {"want": "quality", "min_quality": 10}}}
    return [
        ("marked lanes, a paid switch on one account, priced rows of the others",
         full, dict(base, paid={NEXT: True}, lead={FIRST: 1}, last_chance={NEXT: 1})),
        ("a lead-only provider and a price class switched off by the lane setting",
         full, dict(base, lead={FIRST: 1}, lanes={PLAIN: {"free": "off", "paid": "all"}})),
        ("a provider that is not enabled, one marked for last chance only",
         full, dict(base, enabled=[NEXT, PLAIN], last_chance={PLAIN: 1})),
        ("a catalogue that holds nothing of the enabled services", {"other-account": [dict(model("vendor/x", 50.0), provider="other-account")]}, base),
    ]


def observed(preview, state, run, code, text):
    pool = run.pool
    rows = lambda items: json.loads(json.dumps(items or [], sort_keys=True, default=str))      # noqa: E731
    return json.loads(json.dumps({
        "code": code, "log": text,
        "models": rows(pool.models), "lc_models": rows(pool.lc_models), "lead_pool": rows(pool.lead_pool), "scarce_pool": rows(pool.scarce_pool),
        "lead_tail": rows(pool.lead_tail), "queue_tail": rows(pool.queue_tail), "have": sorted(pool.have or []),
        "spent_rows": rows(state.SPENT_ROWS), "probe_regime": sorted(state.PROBE_REGIME), "learned": state.LEARNED, "floors": state.FLOORS,
        "evidence": state.EVIDENCE, "quota_kinds": state.QUOTA_KINDS, "auditioned": state.AUDITIONED,
    }, sort_keys=True, default=str))


scratch = tempfile.mkdtemp(prefix="tmp-pool-phases-")
try:
    module, live = load_model_plan(scratch)
    import yaml
    state, preview = importlib.import_module("modelplan.state"), importlib.import_module("modelplan.preview")
    stores = importlib.import_module("modelplan.stores")
    with open(os.path.join(live, ".env"), "w", encoding="utf-8") as fh:
        for prov in (FIRST, NEXT, PLAIN):
            fh.write("%s=test-not-a-key\n" % stores.key_env(prov).split("/", 1)[1])
    got = []
    for label, catalogue, policy in worlds():
        with open(os.path.join(live, "model-catalog.json"), "w", encoding="utf-8") as fh:
            json.dump({"models": catalogue}, fh)
        with open(os.path.join(live, "providers.yaml"), "w", encoding="utf-8") as fh:
            yaml.safe_dump(policy, fh)
        state.reset() if hasattr(state, "reset") else None
        args = argparse.Namespace(check=True, write=False, verify=False, no_verify=True, reprobe=False, score=False)
        run = state.Run(args=args, only=set())
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = preview.gather(run)
            if code is None:
                code = preview.build_pool(run)
        got.append([label, observed(preview, state, run, code, said.getvalue().replace(scratch, "<scratch>"))])
    if os.environ.get("MODELPLAN_POOL_DUMP"):
        print("DUMP " + json.dumps(got))
    check("every world ran", len(got) == len(worlds()))
    for seen, wanted in zip(got, EXPECTED or got):
        check("%-70s gives the pools and the log it gave" % seen[0], seen == wanted, "got %r\nwant %r" % (seen, wanted))
    check("the worlds reach both the pools and the empty-catalogue stop", {item[1]["code"] for item in got} == {None, 1}, [item[1]["code"] for item in got])
    check("a priced row of an account with the paid switch off is left out, and the log says so",
          any("with a price or none stated are left out" in item[1]["log"] for item in got))
    check("a row of a marked provider reaches the lead pool or the queue", any(item[1]["lead_pool"] or item[1]["lc_models"] for item in got))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all pool-phase checks hold")
sys.exit(0)
