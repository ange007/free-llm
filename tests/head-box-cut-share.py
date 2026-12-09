# -*- coding: utf-8 -*-
"""A boxed head that is cut at its box on a large share of its calls just now stops leading the lane, without waiting for the day's evidence to move.

Measured 2026-11-20 on one gateway (LiteLLM 1.100, spend log and journal): the head of a lane, cut at its 50 s time-box, went from no cut in an hour to 29 of about 70 calls in
the hour (the provider behind it began to hold calls without answering). Every call the box cut was answered by the next link, so the spend log held it as a success; the box's own
cuts are no failure of the failing mark's share or timeout legs on purpose (`OWN_CUT_ROW_SQL`), the box itself is chosen on 24 h of evidence, and the guard read the lane as ok: a
1-token probe on the lane took 51 s for two hours. The failing mark now has a short-window cut leg (policy `head_failing.cut_share`, `cut_minutes`, `cut_min_calls`). No provider
and no model is named anywhere. Plain assertions: `python3 tests/head-box-cut-share.py`.

  1. the numbers are data: `head_failing_rules` carries `cut_share` 0.25, `cut_window` 30 minutes, `cut_min_calls` 8 by default; the policy overrides them, 0 turns the leg off
  2. the evidence: 20 cuts of 30 calls in the last half hour mark the head failing on its lane; the link that answered is not marked; with the leg off nothing is
  3. the spend log's own rows reach the leg: the answering row's `fl_box_cuts` stamp counts as a cut of the model it names, on the answering row's lane, and as no timeout of it
  4. what does not mark: 2 cuts of 30, a cut share over the line on too few calls, cuts older than the window, a cut share on another lane
  5. it stays marked while the short window is over the line, and the rest of the rules clear it once it is not
"""
import importlib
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


lp = importlib.import_module("latency_plan")
settings = importlib.import_module("modelplan.settings")
answering = importlib.import_module("modelplan.answering")

HEAD, LINK = "openai/vendor/boxed-head", "nvidia_nim/vendor/answering-link"
NOW = 1_800_000_000.0
RULES = answering.head_failing_rules(None)


def config():
    return {"model_list": [{"model_name": "code", "litellm_params": {"model": HEAD, "timeout": 50},
                            "model_info": {"adapt": {"base": 50, "box": 50}}},
                           {"model_name": "code-fb1", "litellm_params": {"model": LINK, "timeout": 120}, "model_info": {}},
                           {"model_name": "review", "litellm_params": {"model": HEAD, "timeout": 50}, "model_info": {}}]}


def spend(answered, cut, at=NOW - 60, model=HEAD, lane="code", every=60):
    """[model, epoch, seconds or None, lane, kind] of one deployment on one lane: `answered` answers and `cut` of the box's own cuts, interleaved, newest at `at`."""
    kinds = (["cut", "ok"] * (max(answered, cut) + 1))
    picked, left = [], {"ok": answered, "cut": cut}
    for kind in kinds:
        if left[kind]:
            left[kind] -= 1
            picked.append(kind)
    picked += ["ok"] * left["ok"] + ["cut"] * left["cut"]
    return [[model, at - i * every, 3.0 if kind == "ok" else None, lane, kind] for i, kind in enumerate(picked)]


def marks(rows, rules=RULES, cfg=None, now=NOW):
    cfg = cfg if cfg is not None else config()
    report = lp.adapt_cfg(cfg, lp.build_stats(rows, {}), now, fail_rules=rules)
    return lp.failing(cfg), report, cfg


print("1. the rules")
check("`head_failing_rules` carries the cut leg: 0.25 of the calls over 30 minutes with 8 calls",
      (RULES.get("cut_share"), RULES.get("cut_window"), RULES.get("cut_min_calls")) == (0.25, 1800.0, 8),
      (RULES.get("cut_share"), RULES.get("cut_window"), RULES.get("cut_min_calls")))
own = answering.head_failing_rules({"head_failing": {"cut_share": 0.5, "cut_minutes": 10, "cut_min_calls": 4}})
off = answering.head_failing_rules({"head_failing": {"cut_share": 0}})
bad = answering.head_failing_rules({"head_failing": {"cut_share": "often"}})
check("the policy's keys override them, 0 is a value (the leg off), a word is ignored",
      (own["cut_share"], own["cut_window"], own["cut_min_calls"]) == (0.5, 600.0, 4) and off["cut_share"] == 0.0 and bad["cut_share"] == RULES["cut_share"])

print("2. the evidence")
found, report, _c = marks(spend(10, 20) + spend(30, 0, model=LINK))
check("a boxed head cut on 20 of 30 calls in the last half hour is marked failing on its lane, the planner told",
      found == {("code", HEAD): True} and report["failing"] == [("code", HEAD, True)], (found, report["failing"]))
check("the link that answered every call it got is not marked", ("code", LINK) not in found)
check("the same head on another lane, with no cut there, is not marked", ("review", HEAD) not in found)
found, _r, _c = marks(spend(10, 20) + spend(30, 0, model=LINK), rules=off)
check("with the leg off (`cut_share: 0`) the same calls mark nothing: the box's cuts are no failure of the other legs", found == {}, found)

print("3. the spend log's rows")
rows = []
for i in range(12):
    cut = {"model": HEAD, "seconds": 50}
    rows.append({"start_us": int((NOW - 60 - i * 60) * 1e6), "end_us": int((NOW - 8 - i * 60) * 1e6), "model": LINK, "model_id": "id-link", "model_group": "code-fb1",
                 "status": "success", "prompt_tokens": 900, "completion_tokens": 40, "error_information": None, "spend_logs_metadata": {"fl_box_cuts": [cut]}})
for i in range(4):
    rows.append({"start_us": int((NOW - 90 - i * 120) * 1e6), "end_us": int((NOW - 88 - i * 120) * 1e6), "model": HEAD, "model_id": "id-head", "model_group": "code",
                 "status": "success", "prompt_tokens": 900, "completion_tokens": 40, "error_information": None, "spend_logs_metadata": {}})
cuts = []
recent, _m, _l = lp.stats_rows(rows, NOW, 0, cuts)
check("the rows `stats_rows` returns are the same with or without the cuts collected, and none are collected unless asked",
      recent == lp.stats_rows(rows, NOW)[0] and not [r for r in recent if r[4] == "cut"], recent[:2])
check("each stamped cut becomes one `cut` row of the model it names, on the answering row's lane", len(cuts) == 12 and {(r[0], r[3]) for r in cuts} == {(HEAD, "code")}, cuts[:2])
stats = lp.build_stats(recent + cuts, {})
check("a cut is no timeout of the route and no failure of the lane (only its own evidence)", not stats[HEAD]["timeouts"] and not stats[HEAD]["lanes"]["code"].get("fail")
      and len(stats[HEAD]["lanes"]["code"]["cuts"]) == 12, stats[HEAD])
cfg = config()
lp.adapt_cfg(cfg, stats, NOW, fail_rules=RULES)
check("12 cuts against 4 answers, read from those rows, mark the head failing", lp.failing(cfg) == {("code", HEAD): True}, lp.failing(cfg))

print("4. what does not mark")
found, _r, _c = marks(spend(28, 2) + spend(30, 0, model=LINK))
check("2 cuts of 30 calls (7%) mark nothing", found == {}, found)
found, _r, _c = marks(spend(2, 5) + spend(30, 0, model=LINK))
check("5 cuts of 7 calls are under `cut_min_calls`: nothing is marked", found == {}, found)
found, _r, _c = marks(spend(10, 20, at=NOW - 3 * 3600))
check("cuts older than the window mark nothing", found == {}, found)
found, _r, _c = marks(spend(10, 20, lane="review", at=NOW - 60))
check("a cut share on another lane is that lane's: the code lane's row stays clear", ("code", HEAD) not in found, found)

print("5. it comes back")
_f, _r, marked = marks(spend(10, 20) + spend(30, 0, model=LINK))
soon = NOW + 20 * 60
found, _r, _c = marks(spend(12, 20, at=soon - 60) + spend(30, 0, model=LINK, at=soon - 60), cfg=marked, now=soon)
check("it stays marked while the last half hour is still over the line", found == {("code", HEAD): True}, found)
later = NOW + 3 * 3600
found, report, _c = marks(spend(14, 0, at=later - 60, every=120), cfg=marked, now=later)
check("and is cleared by the other rules after the dwell once it is no longer cut and answers, the planner told",
      found == {} and report["failing"] == [("code", HEAD, False)], (found, report["failing"]))

print("")
if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
sys.exit(0)
