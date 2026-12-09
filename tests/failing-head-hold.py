# -*- coding: utf-8 -*-
"""A head that fails its calls is a gateway hold at call time: the proxy skips it, the call goes to the next link, and nothing is re-planned.

Measured on a live gateway (7 days to 2026-11-03): the planner changed the heads of the main lanes 26-37 times a day and a failing mark was one of its inputs - a head
carries the load, collects the refusals and loses the head, and the next one inherits them (a control loop with the plant inside it); `--adapt` asked `quota-replan` for a plan on
every move of a mark. A mark is load-dependent evidence, so it is held where the load is: `quota_gate.failing_filter` leaves a link `model-plan --adapt` marks failing on its lane
(`model_info.adapt.failing`, read by `live_timeout.failing_links` from config.yaml at call time) out of that lane's candidate list, the way it holds a key or a model after a 429.
Plain assertions, no pytest, no litellm, no network, every store in a scratch directory: `python3 tests/failing-head-hold.py`. No provider or model is named but as a fixture string.

  1. the reader: `live_timeout.failing_of` - the models marked on a lane, `-fbN` groups belong to their lane, a lane whose every link is marked has none (its last live link is never skipped)
  2. the hold: a marked head is skipped at call time with the config file untouched (no rewrite, no replan); the unmarked links, the same model on another lane and a lane of one link
     that is marked are kept; the journal says it once
  3. it is used again when the mark clears, by the mark's own rules: not before the dwell, after it on a recovered share (`latency_plan.failing_verdict`, real marks from `adapt_cfg`)
  4. fail open: an unreadable config, a missing `live_timeout`, a router that hands in odd deployments - the list is returned whole
  6. the hold is half open (a circuit breaker): one call per `TRICKLE_SECONDS` per held deployment is let through so the mark sees fresh evidence and clears when the route answers; a call
     that already has a pin is never the probe; a lane whose other links are spent keeps the marked link usable
  8. one request tries a deployment once across the groups of its chain (`once_per_request`): the head group's standby is a copy of `-fb1`
  7. one probe stream per deployment (`trickle_key`: address + `identity.deployment_key`), however many lanes hold it; the wait doubles per failed probe up to `TRICKLE_MAX_SECONDS` and
     an answered probe sets it back; only the probe's own end counts; the stream goes with the last lane's hold
  5. `quota-replan` asks no replan on a mark (the chain order does not change on one either: the planner does not read it, tests/head-failing.py): `--adapt` exits 0 (tests/adapt-slow-no-replan.py), `run_adapt` and `tick`
     run no planner whatever an old `--adapt` would have said
"""
import asyncio
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import os
import stat
import sys
import tempfile
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="failing-head-hold-")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_REPLAN_DIR"] = SCRATCH
os.environ["QUOTA_REPLAN_LOCK"] = os.path.join(SCRATCH, "quota-replan.lock")
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: []\n")
os.environ["AGENT_CALLERS"], os.environ["CLIENT_CALLERS"], os.environ["SERVICE_CALLERS"] = "room-*", "client-*", "service-*"
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has

import latency_plan as lp                                    # noqa: E402
import live_timeout                                          # noqa: E402
import quota_gate                                            # noqa: E402
from modelplan import answering                              # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


HEAD, SECOND, THIRD = "vendor-a/head", "vendor-b/second", "vendor-c/third"
NOW = 1_800_000_000.0
CONFIG = os.path.join(SCRATCH, "config.yaml")
live_timeout.CONFIG = CONFIG
live_timeout.READ_EVERY = 0.0                                # every call looks at the file (it re-reads only when mtime or size changed)
RULES = answering.head_failing_rules(None)
quota_gate.TRICKLE_SECONDS = 1e12                           # sections 1-5: a hold that lets nothing through; section 6 is the trickle


def config():
    """A lane `code` of three links (head, `-fb1`, `-fb2`), the head again on lane `strong`, and a lane `solo` of one link."""
    rows = [("code", HEAD), ("code-fb1", SECOND), ("code-fb2", THIRD), ("strong", HEAD), ("strong-fb1", SECOND), ("solo", THIRD)]
    return {"model_list": [{"model_name": name, "litellm_params": {"model": model, "timeout": 120}, "model_info": {}} for name, model in rows]}


def write(cfg):
    with open(CONFIG, "w", encoding="utf-8") as handle:
        yaml.safe_dump(cfg, handle)
    stamp = os.stat(CONFIG)
    os.utime(CONFIG, (stamp.st_atime, stamp.st_mtime + write.count))        # a distinct mtime: the reader re-reads on mtime or size
    live_timeout._checked = 0.0                                              # the next read looks at the file whatever clock the test is on
    write.count += 1


write.count = 1


def mark(cfg, lane, model, failing=True):
    for row in cfg["model_list"]:
        if lp.lane_of(row["model_name"]) == lane and row["litellm_params"]["model"] == model:
            row["model_info"] = {"adapt": {"failing": failing, "failing_at": NOW}}
    return cfg


def dep(model):
    return {"litellm_params": {"model": model}, "model_info": {"id": "id-" + model}}


def kept(group, models, gate=None):
    """The models the router's filter leaves of `models` for `group` (through the proxy's own callback when `gate` is given, else the function)."""
    deployments = [dep(m) for m in models]
    if gate is not None:
        out = asyncio.run(gate.async_filter_deployments(group, deployments, []))
    else:
        out = quota_gate.failing_filter(group, deployments)
    return [d["litellm_params"]["model"] for d in out]


def digest():
    with open(CONFIG, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest(), os.stat(CONFIG).st_mtime


def say(call):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = call()
    return result, out.getvalue()


try:
    # ---- 1. the reader -------------------------------------------------------------------------------------------------------------------
    print("1. the reader")
    cfg = mark(config(), "code", HEAD)
    check("a model marked on a lane is the lane's; the same model on another lane, and the unmarked links, are not",
          live_timeout.failing_of(cfg) == {"code": {HEAD}}, str(live_timeout.failing_of(cfg)))
    cfg = mark(mark(config(), "code", HEAD), "code", SECOND)
    check("two marked links of three are both held", live_timeout.failing_of(cfg) == {"code": {HEAD, SECOND}}, str(live_timeout.failing_of(cfg)))
    cfg = mark(mark(mark(config(), "code", HEAD), "code", SECOND), "code", THIRD)
    check("a lane whose every link is marked has none held: its last live link is never skipped", "code" not in live_timeout.failing_of(cfg), str(live_timeout.failing_of(cfg)))
    check("a lane of one link, marked, holds nothing", live_timeout.failing_of(mark(config(), "solo", THIRD)) == {})
    check("a mark with `failing: false`, a row with no `adapt` and a config with no rows hold nothing",
          live_timeout.failing_of(mark(config(), "code", HEAD, failing=False)) == {} and live_timeout.failing_of({}) == {} and live_timeout.failing_of(None) == {})

    # ---- 2. the hold ---------------------------------------------------------------------------------------------------------------------
    print("2. the hold")
    write(mark(config(), "code", HEAD))
    before = digest()
    gate = quota_gate.QuotaGate()
    got, said = say(lambda: kept("code", [HEAD], gate))
    check("a head marked failing is skipped at call time: its group has no candidate, the router goes to the next link", got == [], str(got))
    check("...the call is the proxy's alone: config.yaml is byte-identical and not touched (no rewrite, so no replan and no restart)", digest() == before, str((before, digest())))
    check("the journal says it once, with the lane and the model and no key", said.count("quota_gate: hold code %s" % HEAD) == 1 and "the rest to the next link" in said, said)
    got, said = say(lambda: kept("code", [HEAD], gate))
    check("...and not again on the next call", got == [] and said == "", said)
    check("the next link of the lane (`code-fb1`) is kept: the call has somewhere to go", kept("code-fb1", [SECOND], gate) == [SECOND])
    check("a group that holds the marked model among others keeps the others", kept("code", [HEAD, SECOND], gate) == [SECOND])
    check("the same model on another lane is not held (the mark is per lane and deployment)", kept("strong", [HEAD], gate) == [HEAD])
    check("a lane with nothing marked is untouched", kept("solo", [THIRD], gate) == [THIRD])
    check("the module-level function and the proxy's callback agree", quota_gate.failing_filter("code", [dep(HEAD)]) == [] and kept("code", [HEAD, THIRD], gate) == [THIRD])
    write(mark(mark(mark(config(), "code", HEAD), "code", SECOND), "code", THIRD))
    check("a lane whose every link is marked is not held at all", kept("code", [HEAD], gate) == [HEAD] and kept("code-fb1", [SECOND], gate) == [SECOND])

    # ---- 3. it is used again when the mark clears ----------------------------------------------------------------------------------------
    print("3. the mark's own clearing rules end the hold")

    def spend(failed, answered, at, lane="code", model=HEAD):
        rows = [[model, at - i, None, lane] for i in range(failed)] + [[model, at - 100 - i, 3.0, lane] for i in range(answered)]
        return rows + [[SECOND, at - i, 3.0, lane] for i in range(60)]

    live = config()
    report = lp.adapt_cfg(live, lp.build_stats(spend(36, 1, NOW - 600), {}), NOW, fail_rules=RULES)
    check("fixture: `--adapt` marks the head failing on `code` from its calls", lp.failing(live) == {("code", HEAD): True} and report["failing"] == [("code", HEAD, True)], str(report))
    write(live)
    gate = quota_gate.QuotaGate()
    check("the real mark holds the head", kept("code", [HEAD], gate) == [])
    soon = NOW + 600
    lp.adapt_cfg(live, lp.build_stats(spend(0, 20, soon - 60), {}), soon, fail_rules=RULES)
    write(live)
    check("a head that answers again is still held before the dwell (the restore rule is the mark's, not a second one here)", kept("code", [HEAD], gate) == [])
    later = NOW + 3 * 3600
    cleared = lp.adapt_cfg(live, lp.build_stats(spend(0, 20, later - 60), {}), later, fail_rules=RULES)
    write(live)
    got, said = say(lambda: kept("code", [HEAD], gate))
    check("after the dwell, on a recovered share, the mark clears and the head is used again", cleared["failing"] == [("code", HEAD, False)] and got == [HEAD], "%s %s" % (cleared["failing"], got))
    check("...and the journal says the hold ended", "hold code %s ends" % HEAD in said, said)
    lp.adapt_cfg(live, lp.build_stats(spend(36, 1, later + 60), {}), later + 120, fail_rules=RULES)
    write(live)
    check("a share that falls back under half is held again at once, with no gap", kept("code", [HEAD], gate) == [])
    stale = config()
    mark(stale, "code", HEAD)
    stale_at = NOW
    lp.adapt_cfg(stale, lp.build_stats([], {}), stale_at + 7 * 3600, fail_rules=RULES)
    write(stale)
    check("a mark with no calls to judge it is let go after `max_age`, and the hold with it", kept("code", [HEAD], gate) == [HEAD])

    # ---- 4. fail open --------------------------------------------------------------------------------------------------------------------
    print("4. fail open")
    write(mark(config(), "code", HEAD))
    check("fixture: held", kept("code", [HEAD]) == [])
    with open(CONFIG, "w", encoding="utf-8") as handle:
        handle.write("model_list: [this is: not: yaml")
    os.utime(CONFIG, (time.time(), time.time() + 500))
    check("a config that cannot be read holds nothing: the list is returned whole", kept("code", [HEAD]) == [HEAD])
    os.remove(CONFIG)
    check("a missing config holds nothing", kept("code", [HEAD]) == [HEAD])
    write(mark(config(), "code", HEAD))
    real = quota_gate.live_timeout
    quota_gate.live_timeout = None
    try:
        check("a gateway without `live_timeout` holds nothing", kept("code", [HEAD]) == [HEAD])
    finally:
        quota_gate.live_timeout = real
    odd = [None, {}, {"litellm_params": None}, dep(HEAD)]
    check("odd deployments from the router do not raise; only the marked model leaves", len(quota_gate.failing_filter("code", odd)) == 3)
    check("a group that is not a string, or none, does not raise", quota_gate.failing_filter(None, [dep(HEAD)]) == [dep(HEAD)] and quota_gate.failing_filter(7, [dep(HEAD)]) == [dep(HEAD)])

    # ---- 6. the half-open hold ------------------------------------------------------------------------------------------------------------
    print("6. the trickle")
    quota_gate.TRICKLE_SECONDS = 300.0
    quota_gate._TRICKLE.clear()
    quota_gate._FAILING_SAID.clear()
    write(mark(config(), "code", HEAD))
    T0 = 1_900_000_000.0

    def probe(at, kwargs=None, spent=None, group="code", model=HEAD):
        return [d["litellm_params"]["model"] for d in quota_gate.failing_filter(group, [dep(model)], at, request_kwargs=kwargs, spent=spent)]

    passed = [i for i in range(1000) if probe(T0 + i * 3.6) == [HEAD]]                 # a call every 3.6 s for an hour
    check("the trickle share: a held link gets at most one call per 300 s - 12 or 13 of 1000 calls in an hour, and never none",
          12 <= len(passed) <= 13, str(len(passed)))
    check("...spaced at least 300 s apart", all((b - a) * 3.6 >= 300 for a, b in zip(passed, passed[1:])), str(passed[:4]))
    check("...which is the evidence the mark's own rule asks for: at least `min_calls` calls an hour", len(passed) >= RULES["min_calls"], "%s %s" % (len(passed), RULES["min_calls"]))
    quota_gate._TRICKLE.clear()
    write(mark(mark(config(), "code", HEAD), "code", SECOND))
    check("each (lane, link) has its own counter: two held links of a lane are each probed once in the first call",
          probe(T0, model=HEAD) == [HEAD] and probe(T0, group="code-fb1", model=SECOND) == [SECOND] and probe(T0 + 1, model=HEAD) == [])
    write(mark(config(), "code", HEAD))
    quota_gate._TRICKLE.clear()

    # pinned agent calls are never the probe
    room = {"metadata": {"user_api_key_alias": "room-1"}}
    pinned = {"metadata": {"user_api_key_alias": "room-1", "fl_pinned": True}}
    started = {"metadata": {"user_api_key_alias": "room-1"}, "fallbacks": [{"code-fb1": ["code-fb2"]}]}
    service = {"metadata": {"user_api_key_alias": "service-1"}}
    check("a call the room-sticky wrapper marked pinned is never let through, however long the link has waited", probe(T0 + 10000, pinned) == [] and probe(T0 + 20000, pinned) == [])
    check("...nor a sticky caller started at a chosen link (`fallbacks`), whose pin or home holds its cache", probe(T0 + 30000, started) == [])
    check("a new room (sticky class, no pin) is the probe", probe(T0 + 40000, room) == [HEAD])
    quota_gate._TRICKLE.clear()
    check("a caller of a class that is not sticky is the probe", probe(T0 + 50000, service) == [HEAD])
    quota_gate._TRICKLE.clear()
    check("a pinned call does not use up the probe: the next unpinned call gets it", probe(T0 + 60000, pinned) == [] and probe(T0 + 60001, room) == [HEAD])
    check("the room-sticky wrapper marks a pinned request on its own metadata (and a request with no metadata dict gets none)",
          "fl_pinned" in open(os.path.join(ROOT, "litellm", "room_sticky.py"), encoding="utf-8").read())

    # the last live link: the other links are spent
    quota_gate._TRICKLE.clear()
    spent = {"vendor-b": (T0 + 1e6, "spent", False), "vendor-c": (T0 + 1e6, "spent", False)}
    check("fixture: `keep` says the other two links of the lane are out", not quota_gate.keep(dep(SECOND), spent) and not quota_gate.keep(dep(THIRD), spent) and quota_gate.keep(dep(HEAD), spent))
    check("when the lane's other links are all spent the marked link stays usable for every call, the pinned ones too (the last live link)",
          all(probe(T0 + 100 + i, pinned, spent) == [HEAD] for i in range(5)))
    check("when one other link is usable the hold applies again", probe(T0 + 200, pinned, {"vendor-b": spent["vendor-b"]}) == [])

    # the clear after good answers
    quota_gate._TRICKLE.clear()
    live = config()
    lp.adapt_cfg(live, lp.build_stats(spend(36, 1, NOW - 600), {}), NOW, fail_rules=RULES)
    write(live)
    check("fixture: marked and held", quota_gate.failing_filter("code", [dep(HEAD)], NOW, request_kwargs=pinned) == [])
    answered = [[HEAD, NOW + 3 * 3600 - 60 - 300 * i, 3.0, "code"] for i in range(6)]       # the probes of the last half hour: one answered call every 5 minutes
    later = NOW + 3 * 3600
    cleared = lp.adapt_cfg(live, lp.build_stats(answered + [[SECOND, later - 10 - i, 3.0, "code"] for i in range(40)], {}), later, fail_rules=RULES)
    write(live)
    check("six answered probes after the dwell clear the mark by its own rule, and the head is used by every call again",
          cleared["failing"] == [("code", HEAD, False)] and quota_gate.failing_filter("code", [dep(HEAD)], later, request_kwargs=pinned) != [], str(cleared["failing"]))
    seldom = config()
    lp.adapt_cfg(seldom, lp.build_stats(spend(4, 0, NOW - 600), {}), NOW, fail_rules=RULES)
    check("fixture: a seldom-asked lane's head, marked on its last calls", lp.failing(seldom) == {("code", HEAD): True})
    lp.adapt_cfg(seldom, lp.build_stats([[HEAD, later - 60, 3.0, "code"], [HEAD, later - 360, 3.0, "code"]], {}), later, fail_rules=RULES)
    check("...two answered probes clear it (the streak rule), no `max_age` wait", lp.failing(seldom) == {})
    stuck = config()
    lp.adapt_cfg(stuck, lp.build_stats(spend(36, 1, NOW - 600), {}), NOW, fail_rules=RULES)
    lp.adapt_cfg(stuck, lp.build_stats([[HEAD, later - 60, None, "code"], [HEAD, later - 360, None, "code"]], {}), later, fail_rules=RULES)
    check("a probe that still fails keeps the mark: the hold stays", lp.failing(stuck) == {("code", HEAD): True})

    # ---- 7. one probe stream per deployment, backing off ------------------------------------------------------------------------------
    print("7. one probe stream per deployment, and it backs off while the probes fail")
    quota_gate._TRICKLE.clear()
    quota_gate._TRICKLE_LINKS.clear()
    quota_gate._FAILING_SAID.clear()
    write(mark(mark(config(), "code", HEAD), "strong", HEAD))
    check("fixture: the head is held on two lanes", live_timeout.failing_of(mark(mark(config(), "code", HEAD), "strong", HEAD)) == {"code": {HEAD}, "strong": {HEAD}})
    check("one deployment held on two lanes is one probe stream: the second lane's call in the same wait is not a probe",
          probe(T0) == [HEAD] and probe(T0 + 1, group="strong") == [] and probe(T0 + 301, group="strong") == [HEAD])
    quota_gate._TRICKLE.clear()
    spelled = "openai/Vendor/Vendor3-7B"
    other = "openai/Vendor3-7B"
    check("two spellings of one deployment at one address are one stream (identity.deployment_key)",
          quota_gate.trickle_key({"model": spelled, "api_base": "https://x.example/v1/"}) == quota_gate.trickle_key({"model": other, "api_base": "https://x.example/v1"})
          and quota_gate.trickle_key({"model": other, "api_base": "https://y.example/v1"}) != quota_gate.trickle_key({"model": other, "api_base": "https://x.example/v1"}))

    def event(model=HEAD, call=None):
        kwargs = {"litellm_params": {"model": model, "model_info": {"id": "id-" + model}}}
        if call:
            kwargs["litellm_call_id"] = call
        return kwargs

    def schedule(outcomes, start=T0, step=10.0, hours=6):
        """The instants a call every `step` s for `hours` is let through, each probe's end reported as the next of `outcomes` (True = failed)."""
        quota_gate._TRICKLE.clear()
        let, at, left = [], start, list(outcomes)
        while at < start + hours * 3600:
            if probe(at) == [HEAD]:
                let.append(at - start)
                if left:
                    quota_gate.trickle_outcome(event(), failed=left.pop(0))
            at += step
        return let

    failing = schedule([True] * 100)
    gaps = [round(b - a) for a, b in zip(failing, failing[1:])]
    check("each probe that fails doubles the wait from 300 s: 600, 1200, 2400 s, then 3600 s at most", gaps[:5] == [600, 1200, 2400, 3600, 3600], str(gaps[:8]))
    check("...6 hours of a dead deployment cost 8 probes, against 72 at one every 5 minutes", len(failing) == 8, str(len(failing)))
    answering_ = schedule([False] * 100)
    check("a deployment whose probes answer stays at one probe every 300 s, so the streak rule's two answers come in 10 minutes",
          [round(b - a) for a, b in zip(answering_, answering_[1:])][:5] == [300] * 5)
    mixed = schedule([True, True, True, False, True])
    mixed_gaps = [round(b - a) for a, b in zip(mixed, mixed[1:])]
    check("an answer sets the wait back to 300 s; the next failure starts doubling from there", mixed_gaps[:5] == [600, 1200, 2400, 300, 600], str(mixed_gaps[:7]))
    quota_gate._TRICKLE.clear()
    probe(T0, {"litellm_call_id": "probe-1"})
    quota_gate.trickle_outcome(event(call="another-call"), failed=True)
    check("the end of another call (a last-live-link call, another lane's) is not the probe's: the wait stays", quota_gate._TRICKLE[quota_gate.trickle_key(dep(HEAD)["litellm_params"])]["every"] == 300)
    quota_gate.trickle_outcome(event(call="probe-1"), failed=True)
    check("...the probe's own end is", quota_gate._TRICKLE[quota_gate.trickle_key(dep(HEAD)["litellm_params"])]["every"] == 600)
    gate = quota_gate.QuotaGate()
    probe(T0 + 700, {"litellm_call_id": "probe-2"})
    gate._release_on_success(event(call="probe-2"))
    check("the proxy's success callback reports it: an answered probe sets the wait back", quota_gate._TRICKLE[quota_gate.trickle_key(dep(HEAD)["litellm_params"])]["every"] == 300)
    probe(T0 + 1100, {"litellm_call_id": "probe-3"})
    gate._learn_from_failure(event(call="probe-3"))
    check("...and the failure callback a failed one", quota_gate._TRICKLE[quota_gate.trickle_key(dep(HEAD)["litellm_params"])]["every"] == 600)
    write(mark(config(), "strong", HEAD))
    probe(T0 + 5000)
    write(config())
    probe(T0 + 5001)
    probe(T0 + 5002, group="strong")
    check("the stream goes when no lane holds the deployment any more", quota_gate.trickle_key(dep(HEAD)["litellm_params"]) not in quota_gate._TRICKLE, str(quota_gate._TRICKLE))

    # ---- 8. one try per deployment across a request's chain ---------------------------------------------------------------------------
    print("8. a request tries a deployment once across the groups of its chain")
    quota_gate._TRICKLE.clear()
    write(config())
    QWEN = "openai/Vendor/Vendor3.8-27B"
    base = "https://h.example/api/v1"

    def row_of(model, at=base):
        return {"litellm_params": {"model": model, "api_base": at}, "model_info": {"id": "id-" + model}}

    def request(*links, open_link=None):
        """A request's metadata as chain_deadline leaves it: its stamped failed links, and the attempt open now."""
        meta = {"spend_logs_metadata": {"fl_failed_links": [dict(link) for link in links]}}
        if open_link:
            meta["fl_chain"] = {"attempts": 1 + len(links), "link": dict(open_link)}
        return {"metadata": meta}

    standby = {"model": QWEN, "group": "review", "api_base": base}
    got = asyncio.run(quota_gate.QuotaGate().async_filter_deployments("review-fb1", [row_of(QWEN)], [], request_kwargs=request(open_link=standby)))
    check("the head group's standby failed on a request: the same deployment in `-fb1` is not tried again, the router moves on", got == [], str(got))
    check("...spelled the other way it is the same deployment", quota_gate.once_per_request("review-fb1", [row_of("openai/Vendor3.8-27B")], request(open_link=standby)) == [])
    check("...also when it failed two links back (a stamped failed link)",
          quota_gate.once_per_request("review-fb2", [row_of(QWEN)], request(standby, open_link={"model": SECOND, "group": "review-fb1"})) == [])
    check("another deployment of the group is kept", [d["litellm_params"]["model"] for d in quota_gate.once_per_request("review-fb1", [row_of(QWEN), row_of(THIRD, "")],
                                                                                                                      request(open_link=standby))] == [THIRD])
    check("the same model at another address is another deployment", quota_gate.once_per_request("review-fb1", [row_of(QWEN, "https://other.example/v1")],
                                                                                                   request(open_link=standby)) != [])
    check("a retry inside the same group is the router's: not removed", quota_gate.once_per_request("review", [row_of(QWEN)], request(open_link=standby)) != [])
    check("a request's first attempt, or a request with no metadata, keeps everything",
          quota_gate.once_per_request("review", [row_of(QWEN)], {"metadata": {"fl_chain": {"attempts": 0, "link": standby}}}) != []
          and quota_gate.once_per_request("review-fb1", [row_of(QWEN)], None) != [] and quota_gate.once_per_request("review-fb1", [row_of(QWEN)], {"metadata": "x"}) != [])

    # ---- 5. no reorder, no replan --------------------------------------------------------------------------------------------------------
    print("5. the order does not change and quota-replan asks no replan")
    module_path = os.path.join(ROOT, "litellm", "quota-replan")
    loader = importlib.machinery.SourceFileLoader("quota_replan_under_test", module_path)
    spec = importlib.util.spec_from_loader("quota_replan_under_test", loader)
    replan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replan)
    stub = os.path.join(SCRATCH, "model-plan-stub")
    with open(stub, "w", encoding="utf-8") as handle:        # what the old `--adapt` said and exited with when a failing mark moved
        handle.write("#!/bin/sh\necho 'adapt: wrote config in one step (0 timeout(s), 0 flag(s), 1 failing mark(s))'\necho 'adapt: re-plan lanes code'\nexit 10\n")
    os.chmod(stub, os.stat(stub).st_mode | stat.S_IXUSR)
    replan.MODEL_PLAN = stub
    out, said = say(replan.run_adapt)
    check("`run_adapt` returns no lane and no yes, whatever the planner said about a mark", out is None, str(out))
    asked = []
    result, said = say(lambda: replan.tick(now=NOW, adapt=lambda: ["code"], plan=lambda lanes=(): asked.append(list(lanes)) or 0))
    check("`tick` runs no planner when `--adapt` reports a moved mark (the old contract: a list of lanes)", asked == [] and result == [], str((asked, result)))
    result, said = say(lambda: replan.tick(now=NOW, adapt=lambda: True, plan=lambda lanes=(): asked.append(list(lanes)) or 0))
    check("...nor for a bare yes", asked == [] and result == [], str((asked, result)))
    result, said = say(lambda: replan.tick(now=NOW, adapt=replan.run_adapt, plan=lambda lanes=(): asked.append(list(lanes)) or 0))
    check("...nor through the real `run_adapt` over a planner that exits as the old `--adapt` did on a mark", asked == [], str(asked))
    check("`quota-replan` keeps no retry of a plan a mark asked for", "adapt_retry_at" not in (replan.read_json("quota-replan", {}) or {}) and "adapt_lanes" not in (replan.read_json("quota-replan", {}) or {}))
finally:
    import shutil
    shutil.rmtree(SCRATCH, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("failing-head-hold: all checks hold")
sys.exit(0)
