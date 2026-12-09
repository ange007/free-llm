# -*- coding: utf-8 -*-
"""`modelplan.write.assemble` builds the config a run would write. It was one function of 318 lines; it is cut into named phases and has to
write what it wrote. This test pins the proposal and the plan log for one fixture gateway (two accounts, a chain, a paused basket, a denied
model, a hand-written row that stays); `tests/function-size.py` holds the size of the function.

Plain assertions, offline, the fixture config in a temporary directory: `python3 tests/modelplan-assemble-phases.py`.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SCRATCH = tempfile.mkdtemp(prefix="tmp-assemble-phases-")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_PLAN_LOCK"] = os.path.join(SCRATCH, "plan.lock")
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: []\n")
with open(os.path.join(SCRATCH, "registry.local.json"), "w", encoding="utf-8") as handle:
    json.dump({"providers": [
        {"id": "fixture-free", "name": "Fixture free", "env": ["FIXTURE_FREE_KEY"], "prefix": "fixturefree/", "api_base": "https://free.fixture.example/v1",
         "free": True, "allowance": "fixture-free", "class": "openai_compatible", "access": "free_tier", "limits": {"rpm": 5}},
        {"id": "fixture-other", "name": "Fixture other", "env": ["FIXTURE_OTHER_KEY"], "prefix": "fixtureother/", "api_base": "https://other.fixture.example/v1",
         "free": True, "allowance": "fixture-other", "class": "openai_compatible", "access": "free_tier", "limits": {"rpm": 5}}]}, handle)
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "registry.local.json")
os.environ["FIXTURE_FREE_KEY"] = "fixture-key-free"
os.environ["FIXTURE_OTHER_KEY"] = "fixture-key-other"
sys.modules["litellm"] = None

import provider_map                                          # noqa: E402
from modelplan import settings as plan_settings              # noqa: E402
from modelplan import state as plan_state                    # noqa: E402
from modelplan import stores as plan_stores                  # noqa: E402
from modelplan import write as plan_write                    # noqa: E402

failed = []
with open(os.path.join(SCRATCH, ".env"), "w", encoding="utf-8") as handle:
    handle.write("FIXTURE_FREE_KEY=x\nFIXTURE_OTHER_KEY=y\n")
plan_settings.ENV_FILE = os.path.join(SCRATCH, ".env")          # the missing-key check reads this file, never the host's
plan_stores._ENV_NAMES = None
EXPECTED_PLAIN = ({'rows': [['code', 'fixturefree/alpha', 120, 'free'],
           ['code', 'fixtureother/beta', 120, 'free'],
           ['code-fb1', 'fixtureother/beta', 120, 'free'],
           ['code-fb2', 'fixturefree/gamma', 120, 'free'],
           ['fast', 'fixtureother/delta', 120, 'free'],
           ['fast-fb1', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:alpha', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:denied-one', 'fixturefree/denied-one', None, 'free'],
           ['fixture-free:gamma', 'fixturefree/gamma', 120, 'free'],
           ['fixture-free:hand', 'fixturefree/hand', None, 'free'],
           ['fixture-other:beta', 'fixtureother/beta', 120, 'free'],
           ['fixture-other:delta', 'fixtureother/delta', 120, 'free'],
           ['fixture-other:paused-one', 'fixtureother/paused-one', None, 'free'],
           ['hand-alias', 'fixturefree/hand', None, 'free'],
           ['standalone-denied', 'fixturefree/denied-one', None, 'free'],
           ['standalone-paused', 'fixtureother/paused-one', None, 'free']],
  'fallbacks': [['code', ['code-fb1', 'code-fb2']],
                ['code-fb1', ['code-fb2']],
                ['fast', ['fast-fb1']],
                ['hand-alias', ['standalone-paused']],
                ['task-analysis', ['fast-fb1']]]},
 '   3 row(s) not generated here given their price class: hand-alias, standalone-denied, standalone-paused\n'
 '   1 lane(s) given a standby inside the group: code + code-fb1\n'
 '   6 stale chain link(s) now resolve to their lane: code-fb3, code-fb4, code-fb5, code-fb6, code-fb7, code-fb8\n'
 "   the alias `task-analysis` resolves to `fast`: the Task Analysis Engine's door (its callback answers it; without the callback it is a cheap "
 '`fast` completion)\n'
 "   1 client alias(es) given their lane's fallback chain: task-analysis\n"
 '   7 provider model name(s) written: one free deployment each, no fallbacks (fixture-free:alpha, fixture-free:denied-one, fixture-free:gamma ...)\n'
 '   general_settings.scheduled_job_stagger set to {"enabled": false} (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n'
 '   general_settings.maximum_spend_logs_retention_period set to "30d" (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n')
EXPECTED_PAUSED = ({'rows': [['code', 'fixturefree/alpha', 120, 'free'],
           ['code', 'fixturefree/gamma', 120, 'free'],
           ['code-fb2', 'fixturefree/gamma', 120, 'free'],
           ['fast-fb1', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:alpha', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:gamma', 'fixturefree/gamma', 120, 'free'],
           ['fixture-free:hand', 'fixturefree/hand', None, 'free'],
           ['hand-alias', 'fixturefree/hand', None, 'free']],
  'fallbacks': [['code', ['code-fb2']], ['code-fb1', ['code-fb2']]]},
 '   3 row(s) not generated here given their price class: hand-alias, standalone-denied, standalone-paused\n'
 '   removed 1 deployment(s) of denied model(s): standalone-denied (denied-one)\n'
 '   removed 3 deployment(s) of paused basket(s): code-fb1 (fixture-other), fast (fixture-other), standalone-paused (fixture-other)\n'
 '   1 lane(s) given a standby inside the group: code + code-fb2\n'
 '   7 stale chain link(s) now resolve to their lane: code-fb1, code-fb3, code-fb4, code-fb5, code-fb6, code-fb7, code-fb8\n'
 '   3 provider model name(s) written: one free deployment each, no fallbacks (fixture-free:alpha, fixture-free:gamma, fixture-free:hand ...)\n'
 '   general_settings.scheduled_job_stagger set to {"enabled": false} (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n'
 '   general_settings.maximum_spend_logs_retention_period set to "30d" (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n'
 '   context_window_fallbacks (links with a larger window) set for fast-fb1 - an oversize prompt moves to a larger window or ends at once\n'
 '   3 chain row(s) dropped for naming a deployment that is not in this config\n')
EXPECTED_PINNED = ({'rows': [['code', 'fixturefree/alpha', 120, 'free'],
           ['code', 'fixtureother/beta', 120, 'free'],
           ['code-fb1', 'fixtureother/beta', 120, 'free'],
           ['code-fb2', 'fixturefree/gamma', 120, 'free'],
           ['fast', 'fixtureother/delta', 120, 'free'],
           ['fast-fb1', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:alpha', 'fixturefree/alpha', 120, 'free'],
           ['fixture-free:denied-one', 'fixturefree/denied-one', None, 'free'],
           ['fixture-free:gamma', 'fixturefree/gamma', 120, 'free'],
           ['fixture-free:hand', 'fixturefree/hand', None, 'free'],
           ['fixture-other:beta', 'fixtureother/beta', 120, 'free'],
           ['fixture-other:delta', 'fixtureother/delta', 120, 'free'],
           ['fixture-other:paused-one', 'fixtureother/paused-one', None, 'free'],
           ['hand-alias', 'fixturefree/hand', None, 'free'],
           ['standalone-denied', 'fixturefree/denied-one', None, 'free'],
           ['standalone-paused', 'fixtureother/paused-one', None, 'free']],
  'fallbacks': [['code', ['code-fb1', 'code-fb2']],
                ['code-fb1', ['code-fb2']],
                ['fast', ['fast-fb1']],
                ['hand-alias', ['standalone-paused']],
                ['task-analysis', ['fast-fb1']]]},
 '   pin code: the model `ghost` is not in the config, keeping the calculation\n'
 "   pin fast refused: it does not pass the tier's own gates (ineligible)\n"
 '   3 row(s) not generated here given their price class: hand-alias, standalone-denied, standalone-paused\n'
 '   1 lane(s) given a standby inside the group: code + code-fb1\n'
 '   6 stale chain link(s) now resolve to their lane: code-fb3, code-fb4, code-fb5, code-fb6, code-fb7, code-fb8\n'
 "   the alias `task-analysis` resolves to `fast`: the Task Analysis Engine's door (its callback answers it; without the callback it is a cheap "
 '`fast` completion)\n'
 "   1 client alias(es) given their lane's fallback chain: task-analysis\n"
 '   7 provider model name(s) written: one free deployment each, no fallbacks (fixture-free:alpha, fixture-free:denied-one, fixture-free:gamma ...)\n'
 '   general_settings.scheduled_job_stagger set to {"enabled": false} (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n'
 '   general_settings.maximum_spend_logs_retention_period set to "30d" (why: PROXY_GENERAL_SETTINGS in modelplan/rows.py)\n')


def check(claim, ok, detail=""):
    print("  %-130s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def model(provider, name, **more):
    return dict({"provider": provider, "id": name, "free": True, "context": 100000, "price_in": 0, "price_out": 0}, **more)


CONFIG_BEFORE = """model_list:
- model_name: code
  litellm_params: {model: fixturefree/old-head, api_base: "https://free.fixture.example/v1"}
- model_name: code-fb1
  litellm_params: {model: fixtureother/old-link, api_base: "https://other.fixture.example/v1"}
- model_name: hand-alias
  litellm_params: {model: fixturefree/hand, api_base: "https://free.fixture.example/v1"}
- model_name: standalone-paused
  litellm_params: {model: fixtureother/paused-one, api_base: "https://other.fixture.example/v1"}
- model_name: standalone-denied
  litellm_params: {model: fixturefree/denied-one, api_base: "https://free.fixture.example/v1"}
router_settings:
  fallbacks:
  - code: [code-fb1]
  - hand-alias: [standalone-paused]
"""


def run_assemble(on_pause, deny, pins=None, extra=()):
    with open(os.environ["LITELLM_CONFIG"], "w", encoding="utf-8") as handle:
        handle.write(CONFIG_BEFORE)
    pol = {"free_providers": ["fixture-free", "fixture-other"], "deny": deny, "pin_head": pins or {}}
    plan_state.POLICY_CACHE = pol
    plan_state.NO_FREE_LANES.clear()
    plan_state.STEPPED_OFF_WRITE.clear()
    a, b, c, d = model("fixture-free", "alpha"), model("fixture-other", "beta"), model("fixture-free", "gamma"), model("fixture-other", "delta")
    plan = {"code": [a, b, c], "fast": [d, a], "empty-lane": []}
    run = plan_state.Run(args=types.SimpleNamespace(write=False), only=set())
    run.inputs.enabled, run.inputs.lp, run.inputs.on_pause, run.inputs.pol = {"fixture-free", "fixture-other"}, None, on_pause, pol
    run.pool.models = [a, b, c, d] + list(extra)
    run.plan.ordered_tiers, run.plan.plan = [("code", {}), ("fast", {})], plan
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = plan_write.assemble(run)
    lock = run.draft.lock
    if lock is not None:
        lock.close()
    return code, run.draft.cfg, run.draft.before, out.getvalue()


def shape(cfg):
    rows = [(r["model_name"], r["litellm_params"]["model"], r["litellm_params"].get("timeout"), (r.get("model_info") or {}).get("price_class"))
            for r in cfg["model_list"]]
    return json.loads(json.dumps({"rows": sorted(rows), "fallbacks": sorted((list(f)[0], list(f.values())[0]) for f in cfg["router_settings"]["fallbacks"])}))


try:
    provider_map.reset()
    code, cfg, before, text = run_assemble({}, {})
    got = shape(cfg)
    if os.environ.get("ASSEMBLE_DUMP"):
        print("DUMP", json.dumps(got), json.dumps(text))
    check("assemble goes on (returns None) when something was planned", code is None, code)
    check("the config it read is kept as `before`", [r["model_name"] for r in before["model_list"]][:2] == ["code", "code-fb1"])
    names = [r["model_name"] for r in cfg["model_list"]]
    check("the rows of a planned lane are replaced, a hand row stays",
          "hand-alias" in names and "code-fb1" in names and "fast" in names and "empty-lane" not in names, names)
    check("the proposal and the plan log are what they were", (got, text) == EXPECTED_PLAIN, (got, text))

    code, cfg, before, text = run_assemble({"fixture-other": 1}, {"denied-one": {}})
    names = [r["model_name"] for r in cfg["model_list"]]
    if os.environ.get("ASSEMBLE_DUMP"):
        print("DUMP2", json.dumps(shape(cfg)), json.dumps(text))
    check("a paused basket's rows and a denied model's rows are removed, and no chain names them",
          "standalone-paused" not in names and "standalone-denied" not in names
          and all(n in names for chain in [list(f.values())[0] for f in cfg["router_settings"]["fallbacks"]] for n in chain), (names, text))
    check("the proposal and the plan log with a pause and a deny are what they were", (shape(cfg), text) == EXPECTED_PAUSED, (shape(cfg), text))

    code, cfg, before, text = run_assemble({}, {}, {"fast": {"model": "hand"}, "code": {"model": "ghost"}}, [model("fixture-free", "hand", context=1000000)])
    if os.environ.get("ASSEMBLE_DUMP"):
        print("DUMP3", json.dumps(shape(cfg)), json.dumps(text))
    check("a pin is admitted or refused by the lane's gates, a pin to a model not in the config is ignored", (shape(cfg), text) == EXPECTED_PINNED, (shape(cfg), text))

    plan_state.NO_FREE_LANES.clear()
    run = plan_state.Run(args=types.SimpleNamespace(write=False), only=set())
    run.inputs.enabled, run.inputs.lp, run.inputs.on_pause, run.inputs.pol = set(), None, {}, {}
    run.pool.models, run.plan.ordered_tiers, run.plan.plan = [], [], {"code": []}
    out = io.StringIO()
    with open(os.environ["LITELLM_CONFIG"], "w", encoding="utf-8") as handle:
        handle.write(CONFIG_BEFORE)
    with contextlib.redirect_stdout(out):
        code = plan_write.assemble(run)
    if run.draft.lock is not None:
        run.draft.lock.close()
    check("a plan that planned nothing is refused with exit 1 and says so", code == 1 and "Nothing was planned" in out.getvalue(), (code, out.getvalue()))

finally:
    del os.environ["PROVIDER_REGISTRY_LOCAL"]
    provider_map.reset()
    shutil.rmtree(SCRATCH, ignore_errors=True)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall assemble-phase checks hold")
sys.exit(0)
