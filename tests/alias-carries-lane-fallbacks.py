# -*- coding: utf-8 -*-
"""A client alias of a lane (`lane`, `claude-opus-5`) carries the lane's fallback chain: the router looks fallbacks up under the name the client sent.

Measured 2026-11-10 on one gateway: `model: lane` (`model_group_alias: lane -> reasoning`) answered 429 three times in 0.06 s - "No fallback model group
found for original model_group=lane" - while `reasoning` had seven fallbacks; LiteLLM resolves the alias for the deployment pick but keys the fallbacks
by the ORIGINAL name. `modelplan.writer.alias_fallbacks` (called by `write.assemble` after the alias map is final) writes `{alias: <target's chain>}` for
every client alias that names no group of its own; a chain link (`code-fb8`) keeps its own rows and is left alone.

Plain assertions, offline: `python3 tests/alias-carries-lane-fallbacks.py`.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
sys.modules["litellm"] = None

from modelplan import writer as plan_writer                  # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-110s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def config():
    return {"model_list": [{"model_name": n} for n in ("reasoning", "reasoning-fb1", "reasoning-fb2", "code", "own")],
            "router_settings": {
                "model_group_alias": {"lane": "reasoning", "claude-opus-5": "reasoning", "code-fb8": "code", "reasoning-fb7": "reasoning",
                                      "own": "reasoning", "review-paid": "reasoning", "ghost": "nowhere"},
                "fallbacks": [{"reasoning": ["reasoning-fb1", "reasoning-fb2"]}, {"reasoning-fb1": ["reasoning-fb2"]}, {"code": ["code-fb1"]},
                              {"claude-opus-5": ["reasoning-fb2"]}, {"review-paid": ["deep-review", "agent"]}]}}


def rows(cfg, head):
    return [e[head] for e in cfg["router_settings"]["fallbacks"] if head in e]


print("1. an alias walks its target's chain")
cfg = config()
added = plan_writer.alias_fallbacks(cfg)
check("lane gets reasoning's chain", rows(cfg, "lane") == [["reasoning-fb1", "reasoning-fb2"]], rows(cfg, "lane"))
check("a stale row of the alias is replaced, not doubled", rows(cfg, "claude-opus-5") == [["reasoning-fb1", "reasoning-fb2"]], rows(cfg, "claude-opus-5"))
check("a chain link alias (-fbN) is left alone", not rows(cfg, "code-fb8") and not rows(cfg, "reasoning-fb7"))
check("an alias that is a real group keeps its own chain (none)", not rows(cfg, "own"))
check("a hand-written row of an alias is the owner's, left as written", rows(cfg, "review-paid") == [["deep-review", "agent"]])
check("an alias onto nothing gets nothing", not rows(cfg, "ghost"))
check("the target's own rows are untouched", rows(cfg, "reasoning") == [["reasoning-fb1", "reasoning-fb2"]] and rows(cfg, "code") == [["code-fb1"]])
check("it reports what it wrote", sorted(added) == ["claude-opus-5", "lane"], added)

print("2. a second pass changes nothing; a changed chain follows")
before = repr(cfg)
check("idempotent", plan_writer.alias_fallbacks(cfg) == [] and repr(cfg) == before)
for entry in cfg["router_settings"]["fallbacks"]:
    if "reasoning" in entry:
        entry["reasoning"] = ["reasoning-fb2"]
plan_writer.alias_fallbacks(cfg)
check("the alias row follows the target's new chain", rows(cfg, "lane") == [["reasoning-fb2"]], rows(cfg, "lane"))

print("%s" % ("FAILED: %d" % len(failed) if failed else "all ok"))
sys.exit(1 if failed else 0)
