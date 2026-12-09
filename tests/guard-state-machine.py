# -*- coding: utf-8 -*-
"""Prove the guard's state machine on copies, with the probes faked - the paths that matter take hours to
reach in real life (a spent allowance, a reset, a second day), and each of them changes the live policy.

Four claims:

  1. nothing answers            -> the floor drops one step, once, and the pass ends `on limit` until the reset
  2. a pass while on limit      -> one cheap check only: no re-measuring, no second lowering
  3. the cheap check answers    -> the pause lifts early by itself
  4. one bad answer then a good -> no deny (a single sample is noise)
"""
import importlib.machinery                              # noqa: E402 - the tool has no .py suffix, so the
import importlib.util                                  # loader has to be named explicitly
import atexit
import io
import json
import os
import shutil
import sys
import time

import yaml

# The tool under test lives in this repository, not on a host that ran install.sh - a fresh clone has
# nothing at /usr/local/bin. Resolved relative to this file so it works from any clone path.
HERE = os.path.dirname(os.path.abspath(__file__))
# The tools import their helpers by bare name: lib/ (tool_probe, budget_gate, ...) and the modules and
# package beside the tools. install.sh puts them where a host looks; a checkout names them here.
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))   # not whatever a host has at /etc/litellm
# The plan lock is /run/model-plan.lock by default, which a user who is not root cannot open: every policy write (`set_floor`) then waited the
# whole LITELLM_PLAN_LOCK_WAIT (300 s) and the run looked like a hang. A lock of its own, read when gateway_store loads (below).
import tempfile                                                        # noqa: E402
_SCRATCH = tempfile.mkdtemp(prefix="guard-state-lock-")
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)      # every fixture and lock below is deleted from _SCRATCH, pass or fail
os.environ["LITELLM_PLAN_LOCK"] = os.path.join(_SCRATCH, "plan.lock")
os.environ["BENCH_BIG_FILE"] = os.path.join(_SCRATCH, "bench-big.json")      # the verdicts the guard files: not /etc/litellm (a root run created it)
import provider_map                                                    # noqa: E402,F401  (this checkout's, before tool_probe puts a host's installed copy first on the path)
GUARD_PATH = os.path.join(HERE, "..", "litellm", "model-guard")
spec = importlib.util.spec_from_file_location(
    "guard", GUARD_PATH, loader=importlib.machinery.SourceFileLoader("guard", GUARD_PATH))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

# Fixtures, not a copy of a live host's /etc/litellm/{providers,config}.yaml - neither exists in a fresh
# clone. Built to the shape floors_of()/set_floor() and served_now() actually parse (both scan for specific
# indentation, not "whatever yaml.safe_load accepts"), not to the shape a human-facing template happens to
# have: policy/providers.example.yaml writes `deny: {}` (flow style) where deny()/floors() require a
# block-style `deny:\n` to splice into, and quickstart/litellm.config.yaml hand-indents its `- model_name:`
# entries two spaces under `model_list:` where served_now() requires the dash unindented - the shape
# yaml.safe_dump produces for a real, machine-written config, but not either shipped example verbatim.
POLICY_FIXTURE = (
    yaml.safe_dump({"tiers": {lane: {"min_quality": 60} for lane in guard.LANES}}, sort_keys=False)
    # Appended as text, not folded into the dict above: yaml.safe_dump renders a None value as
    # "deny: null\n", not the "deny:\n" (nothing after the colon) that deny()'s `"\ndeny:\n"` splice
    # anchor requires - one more way the parsing rules here are narrower than "valid YAML".
    + "deny:\n"
    + "pin_head: {}\n"
)
CONFIG_FIXTURE = yaml.safe_dump({
    "model_list": [
        # A distinct model per lane, not the same deployment repeated four times: the ported
        # model-guard now answers two lanes that share the exact same head+params from a single
        # probe (see "same head+params" below) - a real cost saving, but it would make this fixture
        # unable to tell one lane's own verdict from its siblings' if all four pointed at one model.
        {"model_name": lane, "litellm_params": {
            "model": "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b#%s" % lane}}
        for lane in guard.LANES
    ],
}, sort_keys=False)

# The four files this suite works on were fixed /tmp paths: every run overwrote the same names, and
# the backups gateway_store writes beside them (`guard-policy.yaml.bak-*`) and the state lock stayed
# behind forever - nine leftovers a run left, red 2026-11-29. They are this test's own fixtures, so
# they live in _SCRATCH, which atexit removes with everything in it. The stale check that used to
# stand here is gone with them: an mkdtemp is never another run's leftover.
POLICY = os.path.join(_SCRATCH, "guard-policy.yaml")
CONFIG = os.path.join(_SCRATCH, "guard-config.yaml")
OUT = os.path.join(_SCRATCH, "guard-state.json")
LOCK = os.path.join(_SCRATCH, "guard-test.lock")
io.open(POLICY, "w", encoding="utf-8").write(POLICY_FIXTURE)
io.open(CONFIG, "w", encoding="utf-8").write(CONFIG_FIXTURE)
guard.POLICY, guard.CONFIG = POLICY, CONFIG
guard.OUT, guard.LOCK = OUT, LOCK
guard.key = lambda: "sk-test"
# catalogue_key() opens "/etc/litellm/model-catalog.json" as a literal path (not the CATALOGUE_PATH module
# constant it sits two lines below in the source - a small inconsistency in the tool itself, left alone
# here since fixing it is a separate change) - another live-host-only file with no fresh-clone stand-in.
# What this test checks is that a repeated bad answer produces *a* deny, not which catalogue id it names.
guard.catalogue_key = lambda served: served

REPLANS = []
# replan() now reports whether the gateway is confirmed live afterwards
# (and takes `urgent=`, the lanes to re-plan at once, from the orchestrator of 2026-10)
# (model-guard callers act on that). This fixture never breaks the gateway, so its stand-in
# reports success, same as the earlier no-op did in spirit.
guard.replan = lambda dry, **kw: REPLANS.append(time.time()) or True
# ...and proxy_ready() is a real network call to 127.0.0.1:4000 - always answered False in this
# fresh-clone fixture, which would otherwise make every "dead" verdict below look like the local
# gateway itself rather than the lane (see gateway_fault()/measure_guarded()). This suite is
# about the lanes, not a gateway outage, so the gateway is simply up.
guard.proxy_ready = lambda *a, **k: True

# budget_gate.gate() shells out to `/usr/local/bin/model-daily-cap --remaining-json`, which does not
# exist in a fresh clone (nothing here ran install.sh) - it fails closed on that, and the whole sweep
# would then always read "nothing fits" no matter what the scenario below sets up. This suite is
# about the guard's own state machine, not budget_gate's, so every label is simply allowed.
guard.budget_gate.gate = lambda intended, reserve=None, say=print: {
    label: (True, "test fixture: unmetered") for label, _route, _requests, _tokens in intended
}

ANSWERS = {}
PROBES = []


def fake_probe(lane, token):
    PROBES.append(lane)
    verdict = ANSWERS.get(lane, "ok")
    if isinstance(verdict, list):                       # a sequence: one answer per call
        verdict = verdict.pop(0) if verdict else "ok"
    # "dead" is a genuinely broken route (claim 1 below needs the floor to actually lower), not a rate
    # limit - only_quota() reads the detail text, not the verdict, and would otherwise read every lane
    # failing with "429" as "nothing to fix here, only something to wait for" and skip the floor step
    # entirely (that carve-out is deliberate and correct in the tool; this fixture just must not trip it
    # for a scenario claim 1 needs to be a real outage).
    detail = {"dead": "HTTP 500", "prose": "prose: ```json", "garbage": "answer is not text"}.get(
        verdict, "tool call")
    return verdict, 3.0, "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b", detail


guard.probe = fake_probe
# measure() waits 20s before reconfirming a "dead" lane whose detail is not a 429, on the theory that a
# route just restarted deserves a moment - real and correct, and not worth spending four times over in a
# unit test that is exercising the decision, not the wait.
guard.time.sleep = lambda *_: None
sys.argv = ["model-guard"]


def floors_of(path=None):
    text = io.open(path or guard.POLICY, encoding="utf-8").read()
    out, tier = {}, ""
    for line in text.splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            tier = line.strip().rstrip(":")
        if line.strip().startswith("min_quality:") and tier:
            out[tier] = int(line.split(":")[1].strip())
    return out


def check(claim, ok, detail=""):
    print("  %-58s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


before = floors_of()
print("floors before: %s" % {k: v for k, v in before.items() if k in guard.LANES})

# ---- 1. nothing answers -----------------------------------------------------------------------------
ANSWERS.update({lane: "dead" for lane in guard.LANES})
PROBES[:] = []
guard.main()
state = json.load(io.open(guard.OUT, encoding="utf-8"))
after = floors_of()
lowered = [t for t in guard.LANES if t in before and after.get(t, 0) == before[t] - guard.FLOOR_STEP]
check("a spent allowance lowers the floor one step", len(lowered) == len([t for t in guard.LANES
                                                                         if t in before]),
      str({t: (before[t], after[t]) for t in lowered}))
check("and never denies a lane that is simply dead",
      not any(a["kind"] == "deny" for a in state["actions"]))
check("the pass ends on limit until the reset", state["paused_until"] > int(time.time()),
      guard.when(state["paused_until"]) + " UTC")
check("the floor window is recorded", int((state.get("floor_window") or {}).get("until") or 0) > 0)
first_probes = len(PROBES)

# ---- 2. a pass while on limit ------------------------------------------------------------------------
PROBES[:] = []
REPLANS[:] = []
guard.main()
after2 = floors_of()
# 2026-10-08: a paused pass asks every lane in turn until one answers (the recommended one first), not just the first.
check("a paused pass asks each lane once, not the sweep's %d" % first_probes, len(PROBES) == len(guard.LANES), "probes=%d" % len(PROBES))
check("it does not lower the floor a second time", after2 == after)
check("and does not re-plan", not REPLANS)

# ---- 3. the allowance comes back early ---------------------------------------------------------------
ANSWERS.update({lane: "ok" for lane in guard.LANES})
PROBES[:] = []
guard.main()
state = json.load(io.open(guard.OUT, encoding="utf-8"))
check("an early answer lifts the pause", state["paused_until"] == 0)
check("and that too costs one probe", len(PROBES) == 1)

# ---- 4. one bad answer is noise, not a verdict -------------------------------------------------------
os.remove(guard.OUT)
policy_before = io.open(guard.POLICY, encoding="utf-8").read()
ANSWERS.clear()
ANSWERS["reasoning"] = ["prose", "ok"]                 # complains once, then answers properly
PROBES[:] = []
REPLANS[:] = []
guard.main()
state = json.load(io.open(guard.OUT, encoding="utf-8"))
check("a bad answer that does not repeat denies nothing",
      not any(a["kind"] == "deny" for a in state["actions"]))
check("the policy is untouched", io.open(guard.POLICY, encoding="utf-8").read() == policy_before)
check("the lane counts as usable", "reasoning" in state["usable_lanes"])

# ---- 5. a repeated bad answer does deny ---------------------------------------------------------------
ANSWERS["reasoning"] = ["garbage", "garbage"]
guard.main()
state = json.load(io.open(guard.OUT, encoding="utf-8"))
denies = [a for a in state["actions"] if a["kind"] == "deny"]
check("a repeated one does", bool(denies), str(denies[:1]))
check("and it re-plans exactly once", len(REPLANS) == 1, "replans=%d" % len(REPLANS))

print("all five hold; the fixture policy was not left empty (%s)"
      % ("unchanged" if io.open(guard.POLICY, encoding="utf-8").read()
         else "empty?!"))
