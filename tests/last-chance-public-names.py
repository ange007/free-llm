# -*- coding: utf-8 -*-
"""Re-chaining a lane after the last-chance scrub leaves the public `<account>:<model>` names alone.

Measured 2026-11-09 on a live gateway (`journalctl -u quota-replan`): `model-plan --apply --write` exited 1 in `last_chance._rechain`
(AttributeError: 'NoneType' object has no attribute 'group') - a public name such as `openrouter:openrouter/free` reads as a row of a lane
`free` (`base_lane` keeps what follows the last `/`) and has no `-fbN` number to sort by. No plan could be written while public names existed.
Plain assertions, no pytest, no network: `python3 tests/last-chance-public-names.py`.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import last_chance                                            # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-100s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:400] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def row(name, model):
    return {"model_name": name, "litellm_params": {"model": model}}


cfg = {"model_list": [row("free-fb1", "openai/a"), row("openrouter:openrouter/free", "openrouter/openrouter/free"), row("free-fb2", "openai/b")],
       "router_settings": {"fallbacks": [{"free": ["free-fb1", "free-fb2"]}]}}
try:
    last_chance._rechain(cfg, "free")
    error = None
except Exception as caught:                                   # noqa: BLE001 - the claim is that nothing is raised
    error = caught
check("a lane whose name is also the tail of a public name is re-chained without an error", error is None, repr(error))
names = [e["model_name"] for e in cfg["model_list"]]
check("...its first link becomes the head, the second stays a link", "free" in names and "free-fb2" in names, names)
check("...and the public name is untouched", "openrouter:openrouter/free" in names, names)
chain = next((r["free"] for r in cfg["router_settings"]["fallbacks"] if "free" in r), None)
check("...and is no link of the lane's chain", chain == ["free-fb2"], chain)

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
