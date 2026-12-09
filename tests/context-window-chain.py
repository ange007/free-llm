# -*- coding: utf-8 -*-
"""A prompt too long for a group's window moves only to a link with a LARGER window, or ends at once with the context error.

Measured 2026-10-20 on one gateway: a room stalled about 50 minutes on 12 gateway timeouts and two ContextWindowExceededError on one model group. The
planner wrote each group's `context_window_fallbacks` as a copy of its whole ordinary chain, so an oversize prompt was sent on to links of the same or a
smaller window (refused there too, or sat out a timeout) before it failed. `modelplan.rows.local_context_fallbacks` is the one place that writes the
entry; it now keeps only the links whose window is larger than the group's, for every group with a declared window (it was local and capped rows only),
and `room_sticky.context_rest` hands a request started on a pinned link the router's own entry for that link instead of the whole rest of the chain.
No provider or model is named. Plain assertions: `python3 tests/context-window-chain.py`.

  1. a link joins the entry only with a window larger than the group's; equal and smaller ones do not
  2. a group with no larger link has no entry (any old entry is removed): the request fails fast with the context error
  3. a link whose window is not declared stays (nothing says it is too small); a group whose own window is not declared is left as it is
  4. the group's window is the largest its deployments declare (the router tries the other deployments of the group itself)
  5. a hosted group is covered the same way as a local one, and a second pass changes nothing
  6. a request started on a pinned link carries every larger link of the WHOLE chain (before it too), from the router's windows
"""
import importlib
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


rows = importlib.import_module("modelplan.rows")


def row(group, window, model="openai/vendor/m"):
    info = {"max_input_tokens": window} if window else {}
    return {"model_name": group, "litellm_params": {"model": model}, "model_info": info}


def config(rows_, chains, context=None):
    router = {"fallbacks": [{name: list(chain)} for name, chain in chains.items()]}
    if context is not None:
        router["context_window_fallbacks"] = context
    return {"model_list": rows_, "router_settings": router}


def entry(cfg, group):
    found = [e[group] for e in cfg["router_settings"].get("context_window_fallbacks") or [] if group in e]
    return found[0] if found else None


# ---- 1. larger links only ---------------------------------------------------------------------------------------------------------------------------
print("1. only a larger window")
cfg = config([row("lane", 32000), row("lane-fb1", 8000), row("lane-fb2", 32000), row("lane-fb3", 128000), row("lane-fb4", 200000)],
             {"lane": ["lane-fb1", "lane-fb2", "lane-fb3", "lane-fb4"]})
changed = rows.local_context_fallbacks(cfg)
check("a 32k group is sent on to its 128k and 200k links, not to the 8k link below it or the 32k one beside it",
      entry(cfg, "lane") == ["lane-fb3", "lane-fb4"] and "lane" in changed, (entry(cfg, "lane"), changed))

# ---- 2. no larger link: no entry ---------------------------------------------------------------------------------------------------------------------
print("2. no larger link")
cfg = config([row("lane", 128000), row("lane-fb1", 32000), row("lane-fb2", 128000)], {"lane": ["lane-fb1", "lane-fb2"]},
             context=[{"lane": ["lane-fb1", "lane-fb2"]}, {"other": ["x"]}])
changed = rows.local_context_fallbacks(cfg)
check("the biggest group has no entry (the old copy of its chain is removed, another group's entry stays): a too-long prompt ends there at once",
      entry(cfg, "lane") is None and entry(cfg, "other") == ["x"] and "lane" in changed, (cfg["router_settings"].get("context_window_fallbacks"), changed))
cfg = config([row("lane", 128000), row("lane-fb1", 128000)], {"lane": ["lane-fb1"]})
check("...and with every window equal none is written at all", rows.local_context_fallbacks(cfg) == [] and "context_window_fallbacks" not in cfg["router_settings"])

# ---- 3. unknown windows -------------------------------------------------------------------------------------------------------------------------------
print("3. a window that is not declared")
cfg = config([row("lane", 32000), row("lane-fb1", None), row("lane-fb2", 16000)], {"lane": ["lane-fb1", "lane-fb2"]})
rows.local_context_fallbacks(cfg)
check("a link with no declared window stays (nothing says it is too small); a smaller one goes", entry(cfg, "lane") == ["lane-fb1"], entry(cfg, "lane"))
cfg = config([row("lane", None), row("lane-fb1", 128000)], {"lane": ["lane-fb1"]}, context=[{"lane": ["lane-fb1"]}])
changed = rows.local_context_fallbacks(cfg)
check("a group whose own window is not declared is left exactly as it is", "lane" not in changed and entry(cfg, "lane") == ["lane-fb1"], changed)

# ---- 4. the group's window --------------------------------------------------------------------------------------------------------------------------
print("4. the largest window of a group")
cfg = config([row("lane", 8000), row("lane", 64000), row("lane-fb1", 32000), row("lane-fb2", 128000)], {"lane": ["lane-fb1", "lane-fb2"]})
check("a group with an 8k and a 64k deployment is a 64k group: the 32k link is no way out of a prompt it could not read",
      rows.group_windows(cfg) == {"lane": 64000, "lane-fb1": 32000, "lane-fb2": 128000} and rows.local_context_fallbacks(cfg) == ["lane", "lane-fb1"]
      and entry(cfg, "lane") == ["lane-fb2"] and entry(cfg, "lane-fb1") == ["lane", "lane-fb2"] and entry(cfg, "lane-fb2") is None,
      (rows.group_windows(cfg), entry(cfg, "lane")))

# ---- 4b. a small link late in the chain ---------------------------------------------------------------------------------------------------------------
print("4b. the way out of a small link is before it")
cfg = config([row("lane", 1048576), row("lane-fb1", 262144), row("lane-fb2", 30000), row("lane-fb3", 6000)],
             {"lane": ["lane-fb1", "lane-fb2", "lane-fb3"], "lane-fb1": ["lane-fb2", "lane-fb3"], "lane-fb2": ["lane-fb3"]})
rows.local_context_fallbacks(cfg)
check("the planner's own chain gives a link only the links AFTER it as fallbacks; its context entry holds the larger links before it too (the head)",
      entry(cfg, "lane-fb3") == ["lane", "lane-fb1", "lane-fb2"] and entry(cfg, "lane-fb2") == ["lane", "lane-fb1"]
      and entry(cfg, "lane-fb1") == ["lane"] and entry(cfg, "lane") is None, cfg["router_settings"]["context_window_fallbacks"])

# ---- 5. hosted groups, idempotence ---------------------------------------------------------------------------------------------------------------
print("5. hosted groups, and a second pass")
cfg = config([row("hosted", 32000, "nvidia_nim/vendor/a"), row("hosted-fb1", 131072, "mistral/b")], {"hosted": ["hosted-fb1"]})
check("a hosted group with a declared window has the entry too (before, only local and capped rows did)",
      rows.local_context_fallbacks(cfg) == ["hosted"] and entry(cfg, "hosted") == ["hosted-fb1"])
check("a second pass changes nothing", rows.local_context_fallbacks(cfg) == [] and entry(cfg, "hosted") == ["hosted-fb1"])

# ---- 6. a request started on a pinned link --------------------------------------------------------------------------------------------------------
print("6. room_sticky")
import types                                                                    # noqa: E402

sys.modules["litellm"] = None                                                   # the pure parts only, whatever the host has
spec = importlib.util.spec_from_file_location("room_sticky_under_test", os.path.join(HERE, "..", "litellm", "room_sticky.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)
CHAIN = ["lane", "lane-fb1", "lane-fb2", "lane-fb3", "lane-fb4"]
router = types.SimpleNamespace(model_list=[row("lane", 1048576), row("lane-fb1", 262144), row("lane-fb2", 30000), row("lane-fb3", 6000),
                                           row("lane-fb4", 30000), row("lane-fb5", None)],
                               context_window_fallbacks=[{"lane-fb3": []}])      # the router's own entry is not what decides
check("a small link pinned late in the chain (6000) reaches the larger ones BEFORE it, the head included (it used to fail at once)",
      rs.context_rest(router, CHAIN, "lane-fb3") == [{"lane-fb3": ["lane", "lane-fb1", "lane-fb2", "lane-fb4"]}], rs.context_rest(router, CHAIN, "lane-fb3"))
check("a 30000 link pinned in the middle skips the equal one (lane-fb4) and the smaller one, and keeps the larger ones before and after it",
      rs.context_rest(router, CHAIN, "lane-fb2") == [{"lane-fb2": ["lane", "lane-fb1"]}], rs.context_rest(router, CHAIN, "lane-fb2"))
check("the head pinned with the largest window has nowhere larger: it carries none and ends at once with the context error",
      rs.context_rest(router, CHAIN, "lane") == [])
check("a pinned link whose own window is not declared gets the whole rest of the chain, as before",
      rs.context_rest(router, CHAIN + ["lane-fb5"], "lane-fb5") == [{"lane-fb5": CHAIN}])
check("a link of the chain whose window is not declared is kept for a declared one (nothing says it is too small)",
      rs.context_rest(router, ["lane-fb5", "lane-fb3"], "lane-fb3") == [{"lane-fb3": ["lane-fb5"]}])
check("a router that lists no deployments does not break it", rs.context_rest(types.SimpleNamespace(), CHAIN, "lane-fb3")
      == [{"lane-fb3": [g for g in CHAIN if g != "lane-fb3"]}])

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
