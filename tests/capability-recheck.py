# -*- coding: utf-8 -*-
"""Prove a `capability` deny is re-decided by a tool call asked for at the lanes' size, and by nothing else.

The spend log counts prose-where-a-tool-call-belongs as a success, so a success count says a model denied
for exactly that is perfect (measured 2026-10-19: `muse-glimmer-30b` 114 of 114 over 8 days). This is the
door that can see it. Everything is offline: the bench, the catalogue and the spend log are replaced.

Claims:

  1. a capability deny whose model calls a tool at the lanes' size is lifted, into `agent_unfit`, with the
     bench's own numbers in its `deny_lifted` record; it is never lifted on the spend log
  2. one that does not call a tool, calls it on too few attempts, or answers too slowly is not lifted, and
     its `recheck_after` moves out; one the bench could not ask moves out by less
  3. a second pass over either result is the same text and spends nothing (idempotence)
  4. the bench is asked at most `tools_limit` times a pass, oldest `recheck_after` first, and not at all in
     `--dry-run`; a structural deny never reaches it
  5. the size is the smallest request size among the agent lanes the deny covers, the floor is the policy's
     tail rate
  6. a lifted capability deny is never confirmed by the spend log, and is re-denied when failures resume
  7. `scope_evidence` matches a `vendor/model` key on the bare name
  8. the bench's sized verdict is its own record: it never writes `tools_ok*`, and a limit is no verdict
"""
import datetime
import importlib.machinery
import importlib.util
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))


def load(name, filename):
    path = os.path.join(HERE, "..", "litellm", filename)
    spec = importlib.util.spec_from_file_location(name, path, loader=importlib.machinery.SourceFileLoader(name, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cap = load("daily_cap", "model-daily-cap")
bench = load("context_bench", "model-context-bench")
cap.tool_probe.agent_tiers = lambda: ("code", "review", "plan", "reasoning")   # the hook is a live-host file

TODAY = datetime.date(2026, 10, 19)


def check(claim, ok, detail=""):
    print("  %-70s %s%s" % (claim, "ok" if ok else "FAILED", "  " + detail if detail else ""))
    if not ok:
        raise SystemExit(1)


POLICY = """tiers:
  code:
    request_tokens: 70000
  review:
    request_tokens: 70000
  fast:
    request_tokens: 6000
  review-static:
    request_tokens: 128000
min_tool_rate: 1.0
min_tool_rate_tail: 0.6
agent_unfit:
  ling: a sentence
deny:
  codestral-2508:
    reason: "prose at agent request size (2026-09-08)"
    kind: capability
    tiers: [code, review]
    recheck_after: '2026-10-07'
  muse-glimmer-30b:
    reason: "does not call tools, 1/2 correct at 30k (2026-08-13)"
    kind: capability
    recheck_after: '2026-10-05'
  slow-model:
    reason: "25-130 s per answer"
    kind: capability
    providers: [nim]
    recheck_after: '2026-10-09'
  arbiter-only:
    reason: "hung"
    kind: capability
    tiers: [review-static]
    recheck_after: '2026-10-10'
  not-due-yet:
    reason: "later"
    kind: capability
    recheck_after: '2026-12-01'
  mistral-large-2512:
    reason: "403 tier_not_allowed"
    kind: structural
    providers: [mistral]
    recheck_after: '2026-10-07'
pin_head: {}
"""

BENCH_CALLS = []
ROWS = {}                                  # route -> the tools_sized_* row the fake bench "wrote"
LOG_READS = []


def fake_bench(route, tokens):
    BENCH_CALLS.append((route, tokens))
    return ROWS.get(route, {}), "said nothing"


def passing(tokens=70000, rate=1.0, slowest=3.0, note="3/3"):
    return {"tools_sized_ok": True, "tools_sized_rate": rate, "tools_sized_note": note,
            "tools_sized_tokens": tokens, "tools_sized_slowest": slowest}


cap.bench_at_size = fake_bench
real_scoped_route_for = cap.scoped_route_for
NO_ROUTE = set()
cap.scoped_route_for = lambda model, providers: None if model in NO_ROUTE else "svc:%s" % model.split("/")[-1]
# The structural deny is the control: it is judged on the log (unreadable here) and then on one liveness probe.
# Every read of the log is recorded, so the test can show a capability deny never makes one.
cap.scope_evidence = lambda *a, **k: LOG_READS.append(a) or {"readable": False, "ok": 0, "bad": 0,
                                                              "ok_days": [], "by_day": {}}
cap.probe_route = lambda route: (False, "refused")


def run(text, **kw):
    BENCH_CALLS[:] = []
    return cap.recheck_denies(text, TODAY, **kw)


def entry(text, name):
    return cap.deny_entry_texts(text).get(name)


# ---- 1. a lift, on the bench ---------------------------------------------------------------------
print("1. a pass lifts, and the record carries the bench's own numbers")
ROWS.clear()
ROWS["svc:muse-glimmer-30b"] = passing(note="3/3")
text, notes = run(POLICY, tools_limit=1)
parsed = yaml.safe_load(text)
check("the deny entry is gone", "muse-glimmer-30b" not in parsed["deny"])
check("it is a fallback only: in agent_unfit", "muse-glimmer-30b" in parsed["agent_unfit"])
record = parsed["deny_lifted"]["muse-glimmer-30b"]
check("deny_lifted names the kind and the door", record["kind"] == "capability" and "bench at 70000" in record["door"], record["door"])
check("and the bench's numbers", "3/3" in record["evidence"] and "svc:muse-glimmer-30b" in record["evidence"], record["evidence"])
check("the loud note says DENY LIFTED", any("DENY LIFTED" in note for note in notes))
check("the spend log was never consulted for a capability deny",
      LOG_READS and all(args[0] == "mistral-large-2512" for args in LOG_READS), str(LOG_READS))
check("the bench asked for the smallest agent lane's size", BENCH_CALLS == [("svc:muse-glimmer-30b", 70000)], str(BENCH_CALLS))
check("a later-due entry waited its turn (budget 1)", "codestral-2508" in parsed["deny"] and any("deferred" in n for n in notes))
lifted_text = text

# ---- 2. refusals ---------------------------------------------------------------------------------
print("2. a refusal stays denied and moves recheck_after out")
cases = {
    "svc:codestral-2508": ({"tools_sized_ok": False, "tools_sized_rate": 0.0, "tools_sized_note": "0/3: prose",
                            "tools_sized_tokens": 70000, "tools_sized_slowest": 2.0}, 30, "does not call a tool"),
    "svc:slow-model": (passing(slowest=80.0), 30, "slowest answer took 80 s"),
    "svc:arbiter-only": (passing(tokens=128000, rate=0.34, note="0/3 unprompted, but with tool_choice=required - a correct call"),
                         30, "floor is 0.60"),
}
ROWS.clear()
ROWS.update({route: row for route, (row, _days, _why) in cases.items()})
ROWS["svc:muse-glimmer-30b"] = passing()
refused_text, notes = run(POLICY, tools_limit=5)
parsed = yaml.safe_load(refused_text)
for route, (_row, days, why) in cases.items():
    name = route.split(":")[1]
    after = (TODAY + datetime.timedelta(days=days)).isoformat()
    check("%s: still denied" % name, name in parsed["deny"])
    check("%s: recheck_after is %s" % (name, after), parsed["deny"][name]["recheck_after"] == after, parsed["deny"][name]["recheck_after"])
    check("%s: the outcome is written down" % name, why in parsed["deny"][name]["recheck"], parsed["deny"][name]["recheck"])
check("the arbiter-only deny was asked at the arbiter lane's size", ("svc:arbiter-only", 128000) in BENCH_CALLS, str(BENCH_CALLS))
check("a structural deny never reaches the bench", all("mistral" not in route for route, _ in BENCH_CALLS))
check("a deny not yet due is not asked", all("not-due-yet" not in route for route, _ in BENCH_CALLS))

ROWS.clear()
ROWS["svc:muse-glimmer-30b"] = {"tools_sized_ok": None, "tools_sized_note": "HTTP 429 limit", "tools_sized_tokens": 70000}
unknown_text, notes = run(POLICY, tools_limit=1)
parsed = yaml.safe_load(unknown_text)
check("a bench that could not ask is no refusal: looked at again in a week",
      parsed["deny"]["muse-glimmer-30b"]["recheck_after"] == (TODAY + datetime.timedelta(days=7)).isoformat()
      and "no verdict" in parsed["deny"]["muse-glimmer-30b"]["recheck"], parsed["deny"]["muse-glimmer-30b"]["recheck"])

# ---- 3. idempotence ------------------------------------------------------------------------------
print("3. a second pass is the same text and asks nothing")
again, notes = run(lifted_text, tools_limit=1)
check("after a lift, the lifted entry is not asked again", all("muse-glimmer-30b" not in route for route, _ in BENCH_CALLS))
again, notes = run(refused_text, tools_limit=5)
check("after refusals, nothing new is due: no bench, same text", BENCH_CALLS == [] and again == refused_text, str(BENCH_CALLS))

# ---- 4. budget, dry-run ------------------------------------------------------------------------
print("4. the budget and --dry-run")
ROWS.clear()
text, notes = run(POLICY, tools_limit=2)
check("two entries a pass, oldest recheck_after first",
      [r for r, _ in BENCH_CALLS] == ["svc:muse-glimmer-30b", "svc:codestral-2508"], str(BENCH_CALLS))
text, notes = run(POLICY, dry_run=True, tools_limit=2)
check("--dry-run asks nothing and changes nothing", BENCH_CALLS == [] and text == POLICY)
check("and says what it would ask", any("would ask" in note for note in notes))
NO_ROUTE.add("muse-glimmer-30b")
text, notes = run(POLICY, tools_limit=1)
check("an entry with no route spends no bench run: the next one is asked",
      BENCH_CALLS == [("svc:codestral-2508", 70000)], str(BENCH_CALLS))
check("and it is looked at again in a month, with the reason written down",
      yaml.safe_load(text)["deny"]["muse-glimmer-30b"]["recheck_after"] == (TODAY + datetime.timedelta(days=30)).isoformat()
      and "no route" in yaml.safe_load(text)["deny"]["muse-glimmer-30b"]["recheck"])
NO_ROUTE.clear()

# ---- 5. size and floor ---------------------------------------------------------------------------
print("5. the size and the floor come from the lanes and the policy")
check("lanes named: their size", cap.bench_request(POLICY, entry(POLICY, "codestral-2508")) == (70000, 0.6))
check("no lane named: the smallest agent lane, not the biggest", cap.bench_request(POLICY, entry(POLICY, "muse-glimmer-30b"))[0] == 70000)
check("a non-agent lane named: its own size", cap.bench_request(POLICY, entry(POLICY, "arbiter-only"))[0] == 128000)
check("no lane sizes at all: the fallback", cap.bench_request("deny:\n", "    kind: capability\n") == (cap.BENCH_FALLBACK_TOKENS, 1.0))

print("5b. a deny is a family fragment: the route is found by substring when no id is equal to it")
CATALOGUE = {"models": {
    "nim": [{"id": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"}, {"id": "nvidia/nemotron-3-nano-omni-30b-a3b"}, {"id": "moonshotai/kimi-k3"}],
    "other": [{"id": "x/nemotron-3-nano-omni"}, {"id": "codestral-2508"}, {"id": "kimi-k3"}],
}}
real_read = cap.gateway_store.read_json
cap.gateway_store.read_json = lambda name, default=None: CATALOGUE
cap.scoped_route_for = real_scoped_route_for
try:
    check("no equal id: the shortest id containing it, anywhere", cap.family_route_for("nemotron-3-nano-omni", []) == "other:x/nemotron-3-nano-omni")
    check("inside the deny's own providers when it names some",
          cap.family_route_for("nemotron-3-nano-omni", ["nim"]) == "nim:nvidia/nemotron-3-nano-omni-30b-a3b")
    check("an equal id wins over a longer one", cap.family_route_for("codestral-2508", []) == "other:codestral-2508")
    check("nothing contains it: no route", cap.family_route_for("no-such-model", ["nim"]) is None)
    check("a key with the route's own prefix names that account, not another vendor's copy",
          cap.family_route_for("nvidia_nim/moonshotai/kimi-k3", []) == "nim:moonshotai/kimi-k3",
          str(cap.family_route_for("nvidia_nim/moonshotai/kimi-k3", [])))
finally:
    cap.gateway_store.read_json = real_read
    cap.scoped_route_for = lambda model, providers: None if model in NO_ROUTE else "svc:%s" % model.split("/")[-1]

# ---- 6. relapse and confirmation -----------------------------------------------------------------
print("6. a lifted capability deny is not confirmed by the log, and is put back by failures")
late = TODAY + datetime.timedelta(days=10)
cap.scope_evidence = lambda *a, **k: {"readable": True, "ok": 500, "bad": 0, "ok_days": ["2026-10-27", "2026-10-28"], "by_day": {}}
confirmed, notes = cap.check_relapse(lifted_text, late)
parsed = yaml.safe_load(confirmed)
check("a clean week of successes does not confirm it", "muse-glimmer-30b" in parsed["agent_unfit"]
      and not parsed["deny_lifted"]["muse-glimmer-30b"].get("confirmed_on"))
check("and it says so", any("stays a fallback" in note for note in notes), str(notes))
cap.scope_evidence = lambda *a, **k: {"readable": True, "ok": 1, "bad": 9, "ok_days": ["2026-10-20"], "by_day": {}}
back, notes = cap.check_relapse(lifted_text, TODAY + datetime.timedelta(days=1))
parsed = yaml.safe_load(back)
check("failures re-deny it, as a capability ban", parsed["deny"]["muse-glimmer-30b"]["kind"] == "capability")
check("and it leaves agent_unfit", "muse-glimmer-30b" not in parsed["agent_unfit"])

# ---- 7. the evidence reads a vendor/model key on the bare name -----------------------------------
print("7. scope_evidence matches `vendor/model` on the bare name")
queries = []
fresh_cap = load("daily_cap_ev", "model-daily-cap")          # the real scope_evidence, not the stub above
fresh_cap.psql_rows = lambda query: queries.append(query) or [
    ["2026-10-18", "nvidia_nim/poolside/laguna-xs-2.1", "", "4", "3"]]
seen = fresh_cap.scope_evidence("poolside/laguna-xs-2.1", [], 7)
check("calls and successes are counted", (seen["ok"], seen["bad"]) == (3, 1), str(seen))
check("the query asks for the bare name", "%laguna-xs-2.1%" in queries[0] and "poolside" not in queries[0], queries[0][:120])
check("a key ending in a slash measures nothing", not fresh_cap.scope_evidence("poolside/", [], 7)["readable"])

# ---- 8. the bench's own record -------------------------------------------------------------------
print("8. the sized verdict is its own record")
attempts = []


def answers(*given):
    queue = list(given)

    def direct(url, keyvar, model, forced=False, filler="", timeout=90, provider=None, **kw):
        attempts.append((model, forced, len(filler)))
        return queue.pop(0)
    return direct


bench.tool_probe.direct_attempt = answers((True, ""), (True, ""), (True, ""))
found = bench.measure_tools_at_size("svc", "m", "https://x", "KEY", 90, 70000)
check("three calls: a verdict of 3/3 at the size asked", found["tools_sized_ok"] is True and found["tools_sized_rate"] == 1.0
      and found["tools_sized_tokens"] == 70000, str(found))
check("every attempt carried the filler of that size", all(size > 200000 for _m, _f, size in attempts), str([a[2] for a in attempts]))
check("the slowest time is recorded", found["tools_sized_slowest"] >= 0)
check("and it writes no small-fixture field", not any(key in found for key in ("tools_ok", "tools_ok_direct", "tools_rate")))
bench.tool_probe.direct_attempt = answers((False, "prose"), (False, "prose"), (False, "prose"), (False, "HTTP 429 slow down"))
found = bench.measure_tools_at_size("svc", "m", "https://x", "KEY", 90, 70000)
check("a refusal that is only a limit is no verdict", found["tools_sized_ok"] is None, str(found))
bench.tool_probe.direct_attempt = answers((False, "prose"), (False, "prose"), (False, "prose"), (False, "no call"))
found = bench.measure_tools_at_size("svc", "m", "https://x", "KEY", 90, 70000)
check("three no-calls and a forced no-call is a refusal", found["tools_sized_ok"] is False, str(found))

store = {"svc|m": {"tools_ok": True, "tools_rate": 1.0}}
bench.tool_probe.update_store = lambda mutate, path=None: mutate(store)
bench.budget_gate.gate = lambda intended, say=print: {label: (True, "") for label, *_ in intended}
bench.priced_refusal = lambda provider, model: ""
bench.tool_probe.direct_attempt = answers((True, ""), (True, ""), (True, ""))
bench.run_sized(["svc:m"], {"svc": ("https://x", "KEY")}, 70000, 90)
check("the store keeps the small-fixture verdict and gains the sized one",
      store["svc|m"]["tools_ok"] is True and store["svc|m"]["tools_sized_ok"] is True, str(sorted(store["svc|m"])))

print("all eight hold")
