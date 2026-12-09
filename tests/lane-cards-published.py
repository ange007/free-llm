# -*- coding: utf-8 -*-
"""The planner publishes each lane's card (`lane_cards`) into guard.json; the capability door serves it.

Plain assertions, no pytest: `python3 tests/lane-cards-published.py`. Offline: every store path points into a scratch directory, nothing under
/etc/litellm is read or written.

  1. `publish_cards` writes `lane_cards` ({version, written, lanes, gatewayOrigin, generatedAt, publicModels}) beside `lane_roles` and the other keys
  2. a second run replaces its own key and leaves the others
  3. `model-guard` lists `lane_cards` among the keys the planner owns
  4. the door (`read_snapshot`) prefers a fresh `lane_cards`, and builds as before when it is missing, stale or empty
"""
import datetime
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
import task_capabilities
from modelplan import lane_rules

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def row(name, price="free"):
    return {"model_name": name, "model_info": {"price_class": price}}


facts = {"toolCall": True, "contextTokens": 32000, "outputTokens": 4096, "capabilities": [], "family": "fam",
         "sources": {"toolCall": "measured", "contextTokens": "declared", "outputTokens": "declared", "advanced_reasoning": "unknown", "vision": "unknown"}}
cfg = {"model_list": [row("code"), row("code-fb1"), row("code-free"), row("acct:model")],
       "router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}}
names = task_capabilities.lane_names(cfg, lambda n: ":" in n)
document = task_capabilities.build_snapshot(cfg, lambda r: facts, names=names, is_public_name=lambda n: ":" in n,
                                            now=datetime.datetime(2026, 11, 18, 10, tzinfo=datetime.timezone.utc))

scratch = tempfile.mkdtemp(prefix="lane-cards-")
try:
    guard = os.path.join(scratch, "guard.json")
    with open(guard, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "written": 5, "lanes": {"code": {"verdict": "ok"}}, "lane_roles": {"version": 1, "lanes": {}}}, fh)
    view = lane_rules.publish_cards(cfg, path=guard, now=1000, document=document)
    with open(guard, encoding="utf-8") as fh:
        state = json.load(fh)
    cards = state["lane_cards"]
    check("lane_cards holds version, written, the lanes, the origin, the stamp and the public models",
          cards["version"] == 1 and cards["written"] == 1000 and set(cards["lanes"]) == {"code", "code-free"} and cards["publicModels"][0]["id"] == "acct:model"
          and cards["gatewayOrigin"] == "free-llm-gateway" and cards["generatedAt"].startswith("2026-11-18"), str(cards)[:200])
    check("the returned view is the written one", view == cards)
    check("a variant lane carries variantOf and every card its band", cards["lanes"]["code-free"]["variantOf"] == "code" and cards["lanes"]["code"]["band"] == "free")
    check("the keys beside it stay untouched", state["lanes"] == {"code": {"verdict": "ok"}} and state["lane_roles"] == {"version": 1, "lanes": {}} and state["written"] == 5)

    lane_rules.publish_cards(cfg, path=guard, now=2000, document=dict(document, lanes={"code": document["lanes"]["code"]}))
    with open(guard, encoding="utf-8") as fh:
        again = json.load(fh)
    check("the next run replaces its own key and keeps the others", again["lane_cards"]["written"] == 2000 and list(again["lane_cards"]["lanes"]) == ["code"]
          and "lane_roles" in again)

    missing = os.path.join(scratch, "none-yet", "guard.json")
    lane_rules.publish_cards(cfg, path=missing, now=1, document=document)
    with open(missing, encoding="utf-8") as fh:
        check("with no guard.json yet the file is made, holding the document alone", list(json.load(fh)) == ["lane_cards"])

    check("the cards carry a configDigest of the config they were built from", cards["configDigest"] == task_capabilities.config_digest(cfg), str(cards)[:120])
    check("the digest ignores dict order", task_capabilities.config_digest(json.loads(json.dumps(cfg))) == task_capabilities.config_digest(
        {"router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}, "model_list": [dict(sorted(r.items(), reverse=True)) for r in cfg["model_list"]]}))
    check("the digest moves with an alias change", task_capabilities.config_digest(dict(cfg, router_settings=dict(cfg["router_settings"],
          model_group_alias={"lane": "code"}))) != task_capabilities.config_digest(cfg))

    # ---- the door: prefers the published document when fresh ----
    lane_rules.publish_cards(cfg, path=guard, now=2000, document=document)
    sentinel = {"schemaVersion": 1, "gatewayOrigin": "built", "generatedAt": "x", "lanes": {"built": {}}, "publicModels": []}
    import gateway_store
    with patch.dict(os.environ, {"GUARD_FILE": guard}), patch.object(task_capabilities, "cards_document", lambda config: sentinel), \
            patch.object(gateway_store, "load_config", lambda path=None: cfg):
        with patch("time.time", lambda: 2100):
            served = task_capabilities.read_snapshot()
        check("the door serves the published cards when fresh", served["lanes"] == document["lanes"] and served["schemaVersion"] == 1
              and served["publicModels"] == document["publicModels"] and served["generatedAt"] == document["generatedAt"], str(served)[:160])
        moved = dict(cfg, router_settings=dict(cfg["router_settings"], model_group_alias={"lane": "code"}))
        with patch("time.time", lambda: 2100), patch.object(gateway_store, "load_config", lambda path=None: moved):
            check("after an alias change (model-guard) the published cards are not served: the door builds", task_capabilities.read_snapshot() == sentinel)
        with open(guard, encoding="utf-8") as fh:
            undigested = json.load(fh)
        undigested["lane_cards"].pop("configDigest")
        with open(guard, "w", encoding="utf-8") as fh:
            json.dump(undigested, fh)
        with patch("time.time", lambda: 2100):
            check("cards without a digest are not served", task_capabilities.read_snapshot() == sentinel)
        lane_rules.publish_cards(cfg, path=guard, now=2000, document=document)
        with patch("time.time", lambda: 2000 + 86400 * 3):
            check("a stale document is not served: the door builds", task_capabilities.read_snapshot() == sentinel)
        with open(guard, "w", encoding="utf-8") as fh:
            json.dump({"version": 1}, fh)
        with patch("time.time", lambda: 2100):
            check("without lane_cards the door builds as before", task_capabilities.read_snapshot() == sentinel)
        with open(guard, "w", encoding="utf-8") as fh:
            json.dump({"lane_cards": {"version": 1, "written": 2000, "lanes": {}, "publicModels": []}}, fh)
        with patch("time.time", lambda: 2100):
            check("an empty lane_cards is not served", task_capabilities.read_snapshot() == sentinel)

    # ---- the evidence reader: where each figure and tool verdict came from ----
    catalog = os.path.join(scratch, "model-catalog.json")
    bench = os.path.join(scratch, "bench-big.json")
    nim = lambda model: {"model": "nvidia_nim/" + model}
    orouter = lambda model: {"model": "openrouter/" + model, "api_base": "https://openrouter.ai/api/v1"}
    with open(catalog, "w", encoding="utf-8") as fh:
        json.dump({"models": {"openrouter": [
            {"id": "acme/measured:free", "context": 100000, "max_output": 8000, "reasoning": True, "input_modalities": ["text", "image"], "tool_call": False},
            {"id": "acme/direct:free", "context": 90000, "max_output": 8000, "input_modalities": ["text"]},
            {"id": "acme/inherited:free", "context": 80000, "max_output": 8000, "tools_claimed": True, "tools_inherited_from": "elsewhere",
             "context_inherited_from": "elsewhere"},
            {"id": "acme/declared:free", "context": 70000, "max_output": 8000, "tool_call": True},
            {"id": "acme/bare:free"}]}}, fh)
    with open(bench, "w", encoding="utf-8") as fh:
        json.dump({"openrouter|acme/measured:free": {"tools_ok": True}, "openrouter|acme/direct:free": {"tools_ok_direct": True}}, fh)
    with patch.dict(os.environ, {"LITELLM_CATALOG": catalog, "BENCH_BIG_FILE": bench}):
        facts_for, checked = task_capabilities.load_facts()

        def source(params, **info):
            return facts_for({"litellm_params": params, "model_info": info})

        measured = source(orouter("acme/measured:free"))
        check("gateway bench verdict is `measured`, image input shows vision, reasoning is declared",
              measured["sources"]["toolCall"] == "measured" and measured["toolCall"] is True and "vision" in measured["capabilities"]
              and measured["sources"]["advanced_reasoning"] == "declared" and measured["sources"]["vision"] == "declared", str(measured))
        direct = source(orouter("acme/direct:free"))
        check("`tools_ok_direct` is `measured_direct`; no modality list is an unknown vision",
              direct["sources"]["toolCall"] == "measured_direct" and direct["toolCall"] is True and "vision" not in direct["capabilities"], str(direct))
        inherited = source(orouter("acme/inherited:free"))
        check("a value that came by `<field>_inherited_from` is `inherited`", inherited["sources"]["toolCall"] == "inherited"
              and inherited["sources"]["contextTokens"] == "inherited" and inherited["sources"]["outputTokens"] == "declared", str(inherited))
        declared = source(orouter("acme/declared:free"))
        check("the provider's own catalogue claim is `declared`", declared["sources"]["toolCall"] == "declared" and declared["sources"]["contextTokens"] == "declared")
        configured = source(dict(orouter("acme/declared:free"), max_tokens=2048), max_input_tokens=50000)
        check("a deployment's own tighter limit is `configured`", configured["contextTokens"] == 50000 and configured["outputTokens"] == 2048
              and configured["sources"]["contextTokens"] == "configured" and configured["sources"]["outputTokens"] == "configured", str(configured))
        bare = source(orouter("acme/bare:free"))
        check("a model the catalogue knows nothing of is `unknown` throughout", set(bare["sources"].values()) == {"unknown"} and bare["toolCall"] is None, str(bare))
        absent = source(nim("acme/not-in-catalogue"))
        check("a model in no catalogue gives a family and unknown sources", absent["family"] and set(absent["sources"].values()) == {"unknown"}, str(absent))
        check("`checkedAt` is the newest evidence file's time", checked is not None and checked.endswith("+00:00"))

    guard_tool = os.path.join(HERE, "..", "litellm", "model-guard")
    spec = importlib.util.spec_from_file_location("guard_for_cards", guard_tool, loader=importlib.machinery.SourceFileLoader("guard_for_cards", guard_tool))
    guard_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard_mod)
    check("model-guard carries `lane_cards` through its rewrite of the file", "lane_cards" in guard_mod.PLANNER_KEYS, str(guard_mod.PLANNER_KEYS))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nlane cards published and served: all passed")
