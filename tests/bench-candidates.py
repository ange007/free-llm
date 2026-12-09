# -*- coding: utf-8 -*-
"""The tool-call bench measures routes that no lane holds yet, and the planner reads what it finds.

Measured on one gateway (2026-10-20): the nightly bench took its routes from the live config alone, so a good model outside every lane
was never asked and never admitted. A modelscope route the lead lane skipped as "no measured or declared tool calls" had never been
measured (the allowance said "not asked until" and nothing asked again); a provider's own endpoint had answered 3/3 for three other
routes and the planner still read only the gateway's verdict; a route whose provider answered `400 ... has no provider supported`
was asked again every night or, once marked, never. Offline: the stores are fixtures, no model is called.

Claims:

  1. a route no measurement exists for, which a room lane would take if a tool call were shown, is a candidate; a current measurement, a
     measured failure, the provider's own "no tools", a rating under the lane's floor and a priced model of an account whose paid
     switch is off are not
  2. a measurement older than the stale age, or with no date, makes the route a candidate again (the stale rule of every rated route)
  3. the best-rated candidates come first, and `--candidates N` takes N of them and no more
  4. a route whose provider's allowance is spent today is reported skipped with the provider's own note, and takes no slot
  5. a priced model of an account whose paid switch is off is skipped by the bench as well (its last guard), and takes no slot
  6. a route found not served is dated, backs off 2, 7, 21, 60 days with each consecutive finding, and is asked again after it; a probe
     verdict (`probe.json`) says the same; a verdict obtained since lifts the mark
  7. the planner reads the provider-direct verdict: the lead lane's "no measured or declared tool calls" goes when the bench has one
  8. a whole run (`main`) measures exactly the picked routes, writes what it learned, and says per candidate measured / skipped / not
     served; `--dry-run` calls no model and writes nothing
"""
import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
MODEL_PLAN_PATH = os.path.join(HERE, "..", "litellm", "model-plan")
TODAY = datetime.date(2026, 10, 20)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


def load_file(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_planner(scratch):
    """A fresh planner with every store path under `scratch` (the loader of tests/model-plan-selection.py)."""
    for loaded in [n for n in sys.modules if n == "modelplan" or n.startswith("modelplan.")]:
        del sys.modules[loaded]
    module = load_file("model_plan_bench_%d" % id(scratch), MODEL_PLAN_PATH)
    live = os.path.join(scratch, "not-etc-litellm")
    os.makedirs(live, exist_ok=True)
    with open(os.path.join(HERE, "..", "litellm", "modelplan", "moves.json"), encoding="utf-8") as fh:
        owners = json.load(fh)
    for attr, filename in (("CATALOG", "model-catalog.json"), ("RELIABILITY", "reliability.json"), ("HEALTH_FILE", "health.json"),
                           ("BIG_BENCH", "bench-big.json"), ("PROBE_STORE_FILE", "probe.json"), ("ENV_FILE", ".env"),
                           ("QUALITY_INDEX", "quality-index.json"), ("OUTCOMES_FILE", "model-outcomes.json")):
        path = os.path.join(live, filename)
        setattr(module, attr, path)
        if attr in owners:
            setattr(importlib.import_module("modelplan." + owners[attr]), attr, path)
    module.plan_limits.FILE = os.path.join(live, "model-limits.json")
    module.gateway_store.CONFIG = os.path.join(live, "config.yaml")
    module.gateway_store.POLICY = os.path.join(live, "providers.yaml")
    return module


def write_bench(module, rows):
    with open(module.BIG_BENCH, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)


def row(provider, id_, quality=70.0, **extra):
    base = {"provider": provider, "id": id_, "quality": quality, "context": 100000, "capacity": 1000, "free": True, "tool_call": None,
            "categories": {}, "bench": None, "checked": None, "price_in": 0.0, "price_out": 0.0}
    base.update(extra)
    return base


CODE = {"want": "quality", "request_tokens": 6000, "min_quality": 40}
TIERS = {"code": CODE}


def policy(**extra):
    pol = {"enabled": ["alpha"], "paid": {}, "capacity": {"alpha": 5000}, "tiers": TIERS, "deny": {}, "min_context": 25000}
    pol.update(extra)
    return pol


def day(offset):
    return (TODAY - datetime.timedelta(days=offset)).isoformat() + " 04:00"


scratch = tempfile.mkdtemp(prefix="bench-candidates-")
try:
    # ---- 1. who is a candidate -------------------------------------------------------------------------
    def candidates_of(rows, bench=None, pol=None, stale=14):
        planner = load_planner(scratch)
        write_bench(planner, bench or {})
        import modelplan.candidates as cand
        import modelplan.state as state
        state.PROBE_REGIME.add("alpha")                  # a provider whose tool calling is settled model by model: a lane takes only a shown one
        return cand.tool_candidates(rows, TIERS, pol or policy(), stale, TODAY), planner

    found, planner = candidates_of([row("alpha", "fresh-model", 72.0)])
    check("a route no measurement exists for is a candidate, and the planner would refuse it today for want of exactly that",
          [c["route"] for c in found] == ["alpha:fresh-model"] and found[0]["reason"] == "never measured" and "code" in found[0]["lanes"],
          str(found))
    check("... the planner's own reason is the one it gives (no claim, no measurement, no confirming probe)",
          planner.eligible(row("alpha", "fresh-model", 72.0), CODE, policy(), "code") is False)

    found, _ = candidates_of([row("alpha", "measured-now", 72.0)], {"alpha|measured-now": {"tools_ok": True, "tools_when": day(3)}})
    check("a gateway verdict three days old (stale age 14) is current: not a candidate", found == [], str(found))
    found, _ = candidates_of([row("alpha", "direct-now", 72.0)], {"alpha|direct-now": {"tools_ok_direct": True, "tools_direct_when": day(3)}})
    check("a provider-direct verdict three days old is current too", found == [], str(found))
    found, _ = candidates_of([row("alpha", "failing", 72.0)], {"alpha|failing": {"tools_ok": False, "tools_when": day(1)}})
    check("a tool call measured failing is not a candidate (no lane takes it)", found == [], str(found))
    found, _ = candidates_of([row("alpha", "no-tools", 72.0, tool_call=False)])
    check("a route its provider says takes no tools is not a candidate", found == [], str(found))
    found, _ = candidates_of([row("alpha", "weak-model", 12.0)])
    check("a route under the lane's rating floor is not a candidate", found == [], str(found))
    found, _ = candidates_of([row("alpha", "priced-model", 80.0, free=False, price_in=3.0, price_out=9.0)])
    check("a priced model of an account whose paid switch is off is not a candidate", found == [], str(found))
    found, _ = candidates_of([row("alpha", "priced-model", 80.0, free=False, price_in=3.0, price_out=9.0)], pol=policy(paid={"alpha": True}))
    check("... and is one where the policy lets that account spend", [c["route"] for c in found] == ["alpha:priced-model"], str(found))
    # ---- 2. the stale rule -----------------------------------------------------------------------------
    found, _ = candidates_of([row("alpha", "old-model", 72.0), row("alpha", "undated-model", 71.0)],
                             {"alpha|old-model": {"tools_ok": True, "tools_when": day(20)},
                              "alpha|undated-model": {"tools_ok": True, "tools_path": "direct (legacy, pre-2026-09-09)"}})
    reasons = {c["route"]: c["reason"] for c in found}
    check("a measurement 20 days old, and one with no date, make the route a candidate again",
          reasons == {"alpha:old-model": "measurement 20 days old", "alpha:undated-model": "measurement undated"}, str(reasons))
    found, _ = candidates_of([row("alpha", "old-model", 72.0)], {"alpha|old-model": {"tools_ok": True, "tools_when": day(20)}}, stale=30)
    check("... and the age is the caller's: at 30 days the same record is current", found == [])

    # ---- 3. best rated first ---------------------------------------------------------------------------
    found, _ = candidates_of([row("alpha", "m-%d" % n, rating) for n, rating in enumerate((55.0, 81.0, 64.0, 90.0))])
    check("candidates come best rated first", [c["rating"] for c in found] == [90.0, 81.0, 64.0, 55.0], str([c["rating"] for c in found]))

    # ---- 7. the planner reads the provider-direct verdict ------------------------------------------------
    planner = load_planner(scratch)
    write_bench(planner, {"alpha|direct-only": {"tools_ok": None, "tools_ok_direct": True, "tools_direct_when": day(1)}})
    item = row("alpha", "direct-only", 72.0)
    ok, why = planner.lead_eligible(dict(item), planner.lead_tier(policy()), policy())
    check("the lead lane admits a route whose only verdict is the provider's own endpoint's (it said 'no measured or declared tool calls')",
          ok, why)
    planner = load_planner(scratch)
    write_bench(planner, {})
    ok, why = planner.lead_eligible(dict(item), planner.lead_tier(policy()), policy())
    check("... and says it, with the planner's own words, when nothing was measured", (not ok) and why == planner.WHY_NO_TOOLS, why)
    planner = load_planner(scratch)
    write_bench(planner, {"alpha|direct-only": {"tools_ok": None, "tools_ok_direct": False, "tools_direct_when": day(1)}})
    check("a direct failure admits nothing", not planner.tools_shown(dict(item)))
    planner = load_planner(scratch)
    write_bench(planner, {"alpha|direct-only": {"tools_ok": False, "tools_ok_direct": True, "tools_when": day(1), "tools_direct_when": day(1)}})
    check("a gateway failure outranks a direct pass", not planner.tools_shown(dict(item)))

    # ---- the bench ---------------------------------------------------------------------------------------
    bench = load_file("context_bench_candidates", os.path.join(HERE, "..", "litellm", "model-context-bench"))
    probe = bench.tool_probe

    def cands(*names, **rating):
        return [{"route": "alpha:%s" % n, "provider": "alpha", "id": n, "rating": rating.get(n, 70.0), "lanes": ["code"], "reason": "never measured"}
                for n in names]

    picked, report, waiting = bench.pick_candidates(cands("a", "b", "c", "d", "e"), 3, TODAY, {}, {})
    check("the limit N is respected: 3 of 5 are taken, the other 2 wait for another night",
          picked == ["alpha:a", "alpha:b", "alpha:c"] and waiting == 2 and len(report) == 3, str((picked, waiting)))
    picked, _, waiting = bench.pick_candidates(cands("a", "b"), 5, TODAY, {}, {})
    check("a limit above the list takes the list", picked == ["alpha:a", "alpha:b"] and waiting == 0)

    paced = lambda provider, model: "skipped: today's pace: 22 of 200 used (alpha) - not asked until 2026-10-21 01:45 UTC" if model == "a" else ""
    picked, report, waiting = bench.pick_candidates(cands("a", "b", "c"), 1, TODAY, {}, {}, spent=paced)
    check("a route whose provider's pace is spent is skipped with the provider's own note, and the next one takes the slot",
          picked == ["alpha:b"] and report[0]["status"] == "skipped" and "today's pace" in report[0]["detail"]
          and report[1]["status"] == "measure" and waiting == 1, str((picked, report)))

    refusing = lambda provider, model: "a priced model of alpha, whose paid switch is off" if model == "a" else ""
    picked, report, _ = bench.pick_candidates(cands("a", "b"), 1, TODAY, {}, {}, refused=refusing)
    check("a priced model of an account whose paid switch is off is skipped by the bench too, and takes no slot",
          picked == ["alpha:b"] and report[0]["status"] == "skipped" and "paid switch" in report[0]["detail"])

    picked, report, _ = bench.pick_candidates(cands("a", "b"), 5, TODAY, {}, {}, services={"beta": ("u", "k")})
    check("a provider with no known endpoint is skipped, not asked", picked == [] and report[0]["detail"].startswith("no endpoint"))

    picked, report, _ = bench.pick_candidates(cands("a", "b"), 5, TODAY, {}, {}, taken={"alpha:a"})
    check("a route the config pass already takes is left to it", picked == ["alpha:b"] and len(report) == 1)

    # ---- 6. not served: dated, backed off, retried ----------------------------------------------------------
    def served_row(days_ago, count):
        return {"alpha|a": {"not_served_when": (TODAY - datetime.timedelta(days=days_ago)).isoformat(),
                            "not_served_count": count, "not_served_note": "HTTP 400 no provider supported"}}

    picked, report, _ = bench.pick_candidates(cands("a"), 3, TODAY, served_row(1, 1), {})
    check("a route found not served yesterday waits out its 2-day back-off, and the report says when it is asked again",
          picked == [] and report[0]["status"] == "not served" and "asked again from 2026-10-21" in report[0]["detail"], str(report))
    picked, _, _ = bench.pick_candidates(cands("a"), 3, TODAY, served_row(2, 1), {})
    check("... and is asked again once the back-off is over (not never)", picked == ["alpha:a"])
    picked, _, _ = bench.pick_candidates(cands("a"), 3, TODAY, served_row(10, 3), {})
    check("a third consecutive finding backs off 21 days: 10 days later it still waits", picked == [])
    picked, _, _ = bench.pick_candidates(cands("a"), 3, TODAY, served_row(61, 9), {})
    check("the back-off stops growing at 60 days", picked == ["alpha:a"])
    stamp = time.mktime((TODAY - datetime.timedelta(days=1)).timetuple()) + 3600
    refused_probe = {"alpha|a": {"ok": False, "ts": stamp,
                                 "error": 'HTTP 400 {"error":{"message":"Model id : x/y , has no provider supported","request_id":"1"}}'}}
    picked, report, _ = bench.pick_candidates(cands("a"), 3, TODAY, {}, refused_probe)
    check("a probe verdict '400 ... has no provider supported' from yesterday is the same finding, from the probe's own date",
          picked == [] and report[0]["status"] == "not served", str(report))
    shape_probe = {"alpha|a": {"ok": False, "ts": stamp, "error": "HTTP 400 tool_choice does not support being set to required"}}
    picked, _, _ = bench.pick_candidates(cands("a"), 3, TODAY, {}, shape_probe)
    check("a 400 about the shape of our request is not a finding that the route is not served", picked == ["alpha:a"])
    answered = served_row(1, 1)
    answered["alpha|a"].update(tools_ok_direct=True, tools_direct_when=TODAY.isoformat())
    picked, _, _ = bench.pick_candidates(cands("a"), 3, TODAY, answered, {})
    check("a verdict obtained after the finding lifts it", picked == ["alpha:a"])

    check("the classifier: 404 and 410, a 400 that says there is no such model or provider, the tag a cut note keeps",
          all(probe.not_served(n) for n in ("HTTP 404 gone", "HTTP 410", 'HTTP 400 {"error":"Model not found"}',
                                            "HTTP 400 {\"error\":{\"message\":\"Model id : a/b , has no [not served]")))
    check("... and not a 429, a 402, a timeout, or a 400 about our request",
          not any(probe.not_served(n) for n in ("HTTP 429 slow down", "HTTP 402 pay", "timed out", "HTTP 400 bad tool schema", "", None)))

    fresh = {"tools_ok": None, "tools_ok_direct": None, "tools_when": "2026-10-20 04:00", "not_served_note": "HTTP 400 [not served]"}
    first = bench.merge_record({}, fresh)
    second = bench.merge_record(first, dict(fresh))
    check("the bench files the finding with its date and counts the consecutive nights",
          first["not_served_when"] == "2026-10-20" and first["not_served_count"] == 1 and second["not_served_count"] == 2, str((first, second)))
    third = bench.merge_record(second, {"tools_ok": None, "tools_ok_direct": True, "tools_when": "2026-10-30 04:00", "tools_direct_when": "2026-10-30 04:00"})
    check("... and a run that gets a verdict takes the finding off", "not_served_when" not in third and third["tools_ok_direct"] is True, str(third))

    # ---- 8. a whole run -------------------------------------------------------------------------------------
    store_path = os.path.join(scratch, "bench-big.json")
    calls = []

    def fake_measure(provider, model, url, keyvar, timeout):
        calls.append("%s:%s" % (provider, model))
        if model == "gone":
            return {"tools_ok": None, "tools_note": "unrouted: x", "tools_path": "unrouted: x", "tools_ok_direct": None,
                    "tools_direct_note": "HTTP 400 no provider [not served]", "tools_direct_path": "direct:alpha",
                    "tools_when": tool_when, "not_served_note": "HTTP 400 no provider [not served]"}
        return {"tools_ok": None, "tools_note": "unrouted: x", "tools_path": "unrouted: x", "tools_ok_direct": True,
                "tools_direct_note": "3/3", "tools_direct_path": "direct:alpha", "tools_when": tool_when}

    tool_when = time.strftime("%Y-%m-%d %H:%M")
    found = cands("good", "paced", "gone", "late", good=90.0, paced=85.0, gone=80.0, late=60.0)
    bench.planner_candidates = lambda stale: found
    bench.endpoints = lambda: {"alpha": ("http://127.0.0.1:9/v1/chat/completions", "")}
    bench.OUT = store_path
    bench.routes_from_config = lambda: []
    bench.measure_tools = fake_measure
    bench.priced_refusal = lambda provider, model: ""
    bench.budget_gate.gate = lambda intended, reserve=None, say=print: {route: (True, "") for route, *_ in intended}
    probe.spent_note = lambda provider, model: "skipped: today's pace: 22 of 200 used (alpha)" if model == "paced" else ""
    bench.tool_probe.load_probes = lambda: {}

    def run(*argv):
        out = io.StringIO()
        sys.argv = ["model-context-bench"] + list(argv)
        with contextlib.redirect_stdout(out):
            code = bench.main()
        return code, out.getvalue()

    code, text = run("--from-config", "--candidates", "2", "--tools-only", "--dry-run")
    check("--dry-run chooses the two best-rated routes that can be asked, calls no model and writes nothing",
          code == 0 and calls == [] and not os.path.exists(store_path) and "would ask" in text and "alpha:good" in text and "alpha:gone" in text
          and "alpha:late" not in text.split("dry run")[1], text[-600:])
    check("... and names the one the provider's pace refuses, with the note", "alpha:paced" in text and "today's pace" in text, text[-900:])

    code, text = run("--from-config", "--candidates", "2", "--tools-only", "--stale", "14")
    stored = json.load(open(store_path, encoding="utf-8"))
    check("a run measures exactly the picked candidates and writes their records",
          code == 0 and sorted(calls) == ["alpha:gone", "alpha:good"] and set(stored) == {"alpha|good", "alpha|gone"}
          and stored["alpha|good"]["tools_ok_direct"] is True, "%s %s" % (calls, list(stored)))
    check("... files the not-served route with its date, and no verdict for it",
          stored["alpha|gone"]["not_served_count"] == 1 and stored["alpha|gone"].get("tools_ok_direct") is None, str(stored["alpha|gone"]))
    check("... and says per candidate: measured, skipped with the reason, not served",
          "measured" in text and "alpha:good" in text and "not served" in text and "tool call True at the provider" in text, text[-900:])

    calls[:] = []
    found[:] = [c for c in found if c["id"] != "good"]               # the planner no longer lists a route with a current verdict
    code, text = run("--from-config", "--candidates", "2", "--tools-only", "--stale", "14")
    stored = json.load(open(store_path, encoding="utf-8"))
    check("the next night the not-served route is inside its back-off and the paced one is refused: the next best takes the slot",
          calls == ["alpha:late"] and stored["alpha|gone"]["not_served_count"] == 1, "%s\n%s" % (calls, text[-700:]))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("all bench-candidate checks hold")
sys.exit(0)
