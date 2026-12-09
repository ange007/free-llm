# -*- coding: utf-8 -*-
"""The paid client key (P3-4): a `-paid` variant is callable by that key alone, and the key is never issued without a budget.

Offline: `python3 tests/paid-lanes-refuse-other-keys.py`. A fake gateway stands in for the LiteLLM admin API; the door's key check is stubbed.
"""
import asyncio
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="paid-key-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["HOOKS_ENV"] = os.path.join(WORK, "none.env")
os.environ["PAID_VARIANT_LOG"] = os.path.join(WORK, "refusals.jsonl")
for name in ("PAID_CLIENT_ALIAS", "PAID_CLIENT_BUDGET", "PAID_CLIENT_BUDGET_DURATION"):
    os.environ.pop(name, None)
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

import lane_roles  # noqa: E402
import paid_variant_gate  # noqa: E402
import task_assessment_http as door_mod  # noqa: E402

loader = importlib.machinery.SourceFileLoader("workstation_key", os.path.join(ROOT, "litellm", "workstation-key"))
tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("workstation_key", loader))
loader.exec_module(tool)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


POLICY = {"paid_variants": ["code", "review"]}
tool.POLICY = os.path.join(WORK, "providers.yaml")
with open(tool.POLICY, "w", encoding="utf-8") as handle:
    handle.write("paid_variants: [code, review]\n")

sent = []


def fake_call(path, body=None, method="GET"):
    sent.append((path, body))
    if path.startswith("/key/list"):
        return {"keys": []}, ""
    if path == "/model/info":
        return {"data": [{"model_name": "acct:m", "model_info": {"public": True, "price_class": "free"}}]}, ""
    return {"key": "sk-new"}, ""


tool.call = fake_call


def run(*argv):
    sent.clear()
    sys.argv = ["workstation-key"] + list(argv)
    try:
        return tool.main()
    except SystemExit as stop:
        return stop.code


print("1. a paid key is refused without a budget")
check("no budget: nothing is issued", run("--paid") not in (0, None) and not sent, sent)
check("a zero budget is no budget", run("--paid", "--budget", "0") not in (0, None) and not sent, sent)

print("2. a paid key lists the -paid variants")
check("with a budget it is issued", run("--paid", "--budget", "15") == 0)
made = [body for path, body in sent if path == "/key/generate"]
body = made[0] if made else {}
check("its alias is the setting's default", body.get("key_alias") == "client-paid", body.get("key_alias"))
check("its models hold the -paid variants", {"code-paid", "review-paid"} <= set(body.get("models") or []), body.get("models"))
check("and the free lanes and names, so one key serves both", {"code", "code-free", "acct:m"} <= set(body.get("models") or []), body.get("models"))
check("it carries the budget and its window", body.get("max_budget") == 15.0 and body.get("budget_duration") == "30d" and body.get("rpm_limit") == 60, body)
check("the free workstation key still holds no -paid variant", not any(n.endswith("-paid") for n in tool.granted()), tool.granted())

print("3. the gate refuses every other key")
table = lane_roles.table(POLICY)
check("the role table names the paid variants", lane_roles.paid_variant_names(POLICY) == ["code-paid", "review-paid"], lane_roles.paid_variant_names(POLICY))
check("with no opt-in there is none", lane_roles.paid_variant_names({}) == [])


class Auth(object):
    def __init__(self, alias):
        self.key_alias = alias


def broken():
    raise RuntimeError("broken")


def call_gate(model, alias, policy=lambda: POLICY):
    paid_variant_gate._policy = policy
    try:
        asyncio.run(paid_variant_gate.handler.async_pre_call_hook(Auth(alias), None, {"model": model}, "completion"))
        return 200, ""
    except Exception as refusal:                       # noqa: BLE001
        return getattr(refusal, "status_code", 0), getattr(refusal, "detail", "")


check("the paid client key may call code-paid", call_gate("code-paid", "client-paid")[0] == 200)
check("and a link of it", call_gate("code-paid-fb2", "client-paid")[0] == 200)
for who in ("room-abc", "workstation", "lead", ""):
    status, why = call_gate("code-paid", who)
    check("key %r gets 403 with a sentence" % who, status == 403 and "paid client key" in str(why), (status, why))
status, why = call_gate("review-paid-fb1", "")
check("the master key (no alias) is refused too", status == 403, status)
check("a free lane is not this gate's business", call_gate("code", "room-abc")[0] == 200 and call_gate("code-free", "workstation")[0] == 200)
journal = open(os.environ["PAID_VARIANT_LOG"], encoding="utf-8").read() if os.path.exists(os.environ["PAID_VARIANT_LOG"]) else ""
check("each refusal is journaled", journal.count('"kind": "refused"') >= 5, journal)
check("an error inside the gate refuses another key's -paid request (fail closed)", call_gate("code-paid", "room-abc", broken)[0] == 403)
check("and lets a free one through", call_gate("code", "room-abc", broken)[0] == 200)

print("3b. an unreadable or narrowed policy never widens access")
check("a missing policy file: code-paid is refused for another key", call_gate("code-paid", "room-abc", lambda: {})[0] == 403)
check("a missing policy file: the master key is refused", call_gate("code-paid", "", lambda: {})[0] == 403)
check("a lane dropped from paid_variants but still in config is refused", call_gate("review-paid", "workstation", lambda: {"paid_variants": ["code"]})[0] == 403)
check("the paid key is allowed while the policy is readable", call_gate("code-paid", "client-paid")[0] == 200)
call_gate("code", "room-abc")                          # restore the readable policy stub

print("4. the door shows -paid cards only to a key that lists them")
CARD = {"priceClass": "free"}
document = {"lanes": {"code": dict(CARD), "code-paid": dict(CARD, variantOf="code"), "plan-paid": dict(CARD), "lead": dict(CARD)},
            "publicModels": []}
gated = lambda: {"code-paid", "plan-paid", "lead"}      # noqa: E731
door = door_mod.AssessmentIntegration(token="t", gated_lanes=gated) if hasattr(door_mod, "AssessmentIntegration") else None
if door is None:
    door = [getattr(door_mod, n) for n in dir(door_mod) if hasattr(getattr(door_mod, n), "filter_cards")][0](token="t", gated_lanes=gated)
free_view = door.filter_cards(document, {"code", "lead"})
paid_view = door.filter_cards(document, {"code", "code-paid", "plan-paid", "lead"})
check("a key without a -paid variant in its list sees no -paid card", set(free_view["lanes"]) == {"code"}, set(free_view["lanes"]))
check("a key that lists code-paid sees that card", "code-paid" in paid_view["lanes"], set(paid_view["lanes"]))
check("but still not plan-paid or lead (gated lanes that are not variants)", not ({"plan-paid", "lead"} & set(paid_view["lanes"])), set(paid_view["lanes"]))

print()
print("%d check(s) failed" % len(failed) if failed else "all checks passed")
sys.exit(1 if failed else 0)
