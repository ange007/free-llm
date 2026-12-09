# -*- coding: utf-8 -*-
"""`litellm/reader_bar.py` and its place in `litellm/room_sticky.py`: a request that asks for a reader is answered by one - no route of the author's
model, none rated under the bar - and a chain that holds none stands as it is.

Plain assertions, no pytest, no litellm, nothing read from the host (the ratings are a fake, the router a fake): `python3 tests/reader-bar.py`.

  1. the ask: read from the request's spend-log metadata (`reader`), junk ignored, nothing asked is None
  2. one model: the same deployment key, the same weights at another provider, the same index key matched exactly; a family match is another release
  3. the rule: an excluded model never reads, an unknown or lower rating is under the bar, no bar keeps every other model
  4. a request: the chain narrowed to the groups that read, the start moved off a head that does not, a pin outside released, the record, the
     deployment filter (a standby of the author's model inside a group that reads is not served); no group reads: the chain stands (fail open)
  5. the switch: `READER_BAR=off` and a request with no ask are today's rule, start for start
  6. the replay: synthetic review rounds (tests/fixtures-gen/reader_bar_rounds.py, fixed seed, invented models) through the rule, with the
     models their reviewer lane served around them - how many weak rounds an at-bar, non-author reader would have answered
"""
import asyncio
import collections
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
sys.path[:0] = [os.path.join(HERE, "..", "lib"), LITELLM]
for name in ("ROOM_STICKY_IDLE_SECONDS", "ROOM_STICKY_RETURN_SECONDS", "ROOM_STICKY_FALLS", "READER_BAR"):
    os.environ.pop(name, None)
os.environ["AGENT_CALLERS"], os.environ["CLIENT_CALLERS"], os.environ["SERVICE_CALLERS"] = "room-*", "client-*", "service-*"

import caller_classes                                        # noqa: E402
caller_classes._host_block = lambda: {}                      # the shipped class table, not this host's `callers:` block
import reader_bar                                            # noqa: E402

spec = importlib.util.spec_from_file_location("room_sticky_under_test", os.path.join(LITELLM, "room_sticky.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)
rs._policy = lambda: {"room_start": {"mode": "off"}}         # the room-start spread is its own test (room-start.py): every home is the head here

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


T0 = 1_000_000.0
LANE, FB1, FB2, FB3 = "lane", "lane-fb1", "lane-fb2", "lane-fb3"
MODEL = {"d0": "acme/author-9b", "s0": "acme/other-70b", "d1": "hostx/author-9b:free", "d2": "vendor/reader-1", "d3": "vendor/weak-2"}
RATED = {"acme/author-9b": ("author9b", 80.0), "hostx/author-9b:free": ("author9b", 80.0), "acme/other-70b": ("other70b", 75.0),
         "vendor/reader-1": ("reader1", 77.0), "vendor/weak-2": ("weak2", 60.0), "vendor/fam-3": (None, 71.0)}
reader_bar.rated = lambda model: RATED.get(model, (None, None))


class Router(object):
    groups = {LANE: ["d0", "s0"], FB1: ["d1"], FB2: ["d2"], FB3: ["d3"]}
    fallbacks = [{LANE: [FB1, FB2, FB3]}]
    weights = {"s0": 0}
    cooldown_cache = None

    def get_model_list(self, model_name=None):
        return [{"model_info": {"id": i}, "litellm_params": dict({"model": MODEL[i]}, **({"weight": self.weights[i]} if i in self.weights else {}))}
                for i in self.groups.get(model_name, [])]


class Answer(object):
    def __init__(self, model_id):
        self._hidden_params = {"model_id": model_id}


def request(alias="room-r1", reader=None):
    meta = {"user_api_key_alias": alias}
    if reader is not None:
        meta["spend_logs_metadata"] = {"room": "x", reader_bar.ASK: reader}
    return {"metadata": meta}


AUTHOR_ASK = {"exclude": ["acme/author-9b"], "min": 72.0}

# ---- 1. the ask ---------------------------------------------------------------------------------------------------------------------------
print("1. the ask")
check("the ask is read from the spend-log metadata", reader_bar.ask_of(request(reader=AUTHOR_ASK)) == {"exclude": ("acme/author-9b",), "min": 72.0})
check("from `litellm_metadata` too (the /v1/messages route)",
      reader_bar.ask_of({"litellm_metadata": {"spend_logs_metadata": {"reader": {"min": 60}}}}) == {"exclude": (), "min": 60.0})
check("junk is ignored: a boolean, a negative or infinite bar, a non-string model; nothing left is no ask",
      reader_bar.ask_of(request(reader={"exclude": [3, ""], "min": True})) is None
      and reader_bar.ask_of(request(reader={"min": float("inf")})) is None and reader_bar.ask_of(request(reader={"min": -1})) is None)
check("no `reader` is no ask", reader_bar.ask_of(request()) is None and reader_bar.ask_of({}) is None)

# ---- 2. one model -------------------------------------------------------------------------------------------------------------------------
print("2. one model")
check("the same weights at another provider, with a serving tag, are one model", reader_bar.same_model("hostx/author-9b:free", "acme/author-9b"))
check("one deployment spelled with a vendor directory that repeats the family is one model", reader_bar.same_model("Acme/Acme3-7B", "acme3-7b"))
check("the same index key, matched exactly, is one model even under two spellings",
      reader_bar.same_model("x/one", "y/two", rate=lambda m: ("k1", 70.0)))
check("a family match (no exact key) never makes two models one", not reader_bar.same_model("x/one", "y/two", rate=lambda m: (None, 70.0)))
check("two different models are two", not reader_bar.same_model("vendor/reader-1", "acme/author-9b"))

# ---- 3. the rule --------------------------------------------------------------------------------------------------------------------------
print("3. the rule")
check("the author's model never reads, at any provider", not reader_bar.reads("acme/author-9b", AUTHOR_ASK) and not reader_bar.reads("hostx/author-9b:free", AUTHOR_ASK))
check("a model at or over the bar reads", reader_bar.reads("vendor/reader-1", AUTHOR_ASK) and reader_bar.reads("acme/other-70b", AUTHOR_ASK))
check("under the bar, or unrated, does not", not reader_bar.reads("vendor/weak-2", AUTHOR_ASK) and not reader_bar.reads("vendor/unknown", AUTHOR_ASK))
check("a family match's discounted rating is what is compared", not reader_bar.reads("vendor/fam-3", AUTHOR_ASK)
      and reader_bar.reads("vendor/fam-3", {"exclude": (), "min": 70.0}))
check("no bar: every model but the excluded reads, rated or not", reader_bar.reads("vendor/unknown", {"exclude": ("acme/author-9b",), "min": None}))

# ---- 4. a request -------------------------------------------------------------------------------------------------------------------------
print("4. a request")
rs._PINS.clear()
call = request(reader=AUTHOR_ASK)
act = rs.route_reading(Router(), LANE, False, call, T0)
check("the chain is narrowed to the groups that read: the head (its standby of another model reads) and the reader link; the author's link and the weak one are out",
      act is not None and act[2] == [LANE, FB2] and act[5]["keep"] == ["s0", "d2"] and not act[5]["open"], str(act))
rs.reader_bar.mark(call, act[5], "room-r1", LANE)
check("the request keeps the ids that read, and its record says what was asked and found",
      call["metadata"][reader_bar.KEEP] == ["s0", "d2"]
      and call["metadata"]["spend_logs_metadata"][reader_bar.STAMP] == {"fit": 2, "open": False, "out": 3, "min": 72.0, "excluded": 1},
      str(call["metadata"]))
healthy = Router().get_model_list(LANE)
filtered = asyncio.run(rs.handler.async_filter_deployments(LANE, healthy, None, request_kwargs=call))
check("the deployment filter (room_sticky's) serves the standby that reads, never the author's head", [d["model_info"]["id"] for d in filtered] == ["s0"],
      str(filtered))
check("a group with nothing that reads is emptied: the router walks on", reader_bar.kept(Router().get_model_list(FB1), call) == [])
check("a request that keeps nothing is filtered by nothing", reader_bar.kept(healthy, request()) == healthy)

Router.groups = {LANE: ["d0"], FB1: ["d1"], FB2: ["d2"], FB3: ["d3"]}
rs._PINS.clear()
act = rs.route_reading(Router(), LANE, False, request(reader=AUTHOR_ASK), T0)
check("a head of the author's model is passed over: the request starts at the first group that reads", act[2] == [FB2] and act[3] == FB2, str(act))
rs.learn(Router(), LANE, [LANE, FB1, FB2, FB3], ("room-r1", LANE), Answer("d1"), T0)          # a pin from before the ask: the author's link
rs._PINS[("room-r1", LANE)] = rs._new_pin(FB1, "d1", T0)
act = rs.route_reading(Router(), LANE, False, request(reader=AUTHOR_ASK), T0 + 1)
check("a pin on a group that does not read is released, and the request starts where a reader is", act[3] == FB2 and ("room-r1", LANE) not in rs._PINS, str(act))
rs._PINS.clear()
none_reads = {"exclude": ["acme/author-9b"], "min": 90.0}
call = request(reader=none_reads)
act = rs.route_reading(Router(), LANE, False, call, T0)
plain = rs.route(Router(), LANE, False, request(), T0)
check("no group reads: the chain stands as it is and the start is today's (fail open)", act[5]["open"] and act[:4] == plain[:4], str(act))
rs.reader_bar.mark(call, act[5], "room-r1", LANE)
check("an open request keeps no ids (nothing is filtered) and its record says `open`",
      reader_bar.KEEP not in call["metadata"] and call["metadata"]["spend_logs_metadata"][reader_bar.STAMP]["open"] is True)

# ---- 5. the switch ------------------------------------------------------------------------------------------------------------------------
print("5. the switch")
os.environ["READER_BAR"] = "off"
act = rs.route_reading(Router(), LANE, False, request(reader=AUTHOR_ASK), T0)
check("`READER_BAR=off`: the ask is not read, the request routes as today", act[5] is None and act[:5] == rs.route(Router(), LANE, False, request(), T0), str(act))
os.environ.pop("READER_BAR")
check("a request with no ask has no reader plan and today's route", rs.route_reading(Router(), LANE, False, request(), T0)[5] is None)
check("`route` keeps its five-part answer for every reader of it", len(rs.route(Router(), LANE, False, request(reader=AUTHOR_ASK), T0)) == 5)

# ---- 6. the replay ------------------------------------------------------------------------------------------------------------------------
print("6. the replay")
sys.path.insert(0, os.path.join(HERE, "fixtures-gen"))
import reader_bar_rounds                                     # noqa: E402  synthetic rounds: fixed seed, invented models, no recorded data
data = reader_bar_rounds.data()
models = data["models"]
AGENT_LANES = ("strong", "reasoning", "review", "plan", "code")   # the lanes a reviewer ROOM runs on (the deployment's AGENT_POOL): only there does the rule route
TOLERANCE, SHARE = 5.0, 0.25                                 # the deployment's AUTHOR_TOLERANCE and AUTHOR_SHARE_MIN, as the rounds were judged


def core_rate(model):
    found = models.get(model) or {}
    return found.get("core_key"), found.get("core_overall")


def judge_strong(model, authors, bar):
    """The deployment's own strength rule on the model that would answer (`reviewstrength.assess` with the index carrying `names`): rated at the bar, not the author."""
    found = models.get(model) or {}
    keys = {(models.get(a) or {}).get("judge_key_new") for a in authors}
    return found.get("judge_new") is not None and found["judge_new"] >= bar and found.get("judge_key_new") not in keys


tally, left = collections.Counter(), collections.Counter()
judged = [r for r in data["rounds"] if r.get("strength") in ("weak", "strong") and not r.get("void")]
for r in judged:
    authors = [r["author_model"]] + [m for m, s in (r.get("author_shares") or {}).items() if m != r["author_model"] and s >= SHARE]
    bar = max(float(r.get("floor") or 0.0), float(r["author_rating"]) - TOLERANCE if r.get("author_rating") is not None else 0.0)
    ask = {"exclude": tuple(a for a in authors if a), "min": bar or None}
    asked = r.get("reviewer_model") or ""                    # the history keeps the lane head the room was ASKED of (`pick.model`), not who answered
    # what the rule could have sent the round to: a model of its lane's chain then that answered on the gateway near it, or one its lane served
    readers = [m for m in sorted(set(r.get("chain_alive") or ()) | set(r.get("lane_served") or ())) if reader_bar.reads(m, ask, core_rate)]
    strong_readers = [m for m in readers if judge_strong(m, authors, bar)]
    if r["strength"] == "strong":
        tally["strong"] += 1
        if r["model"] in AGENT_LANES and readers and not reader_bar.reads(asked, ask, core_rate) and not strong_readers:
            tally["strong, its reader left out and no strong reader beside"] += 1
        continue
    tally["weak"] += 1
    tally["weak: " + str(r.get("strength_clause") or "?")] += 1
    if r["model"] not in AGENT_LANES:
        tally["after: still weak - a one-shot review (no room): the rule does not route it"] += 1
    elif any(not reader_bar.same_model(m, asked, core_rate) for m in strong_readers):
        tally["after: strong - an at-bar non-author reader besides the asked head, in its lane's chain, answering then"] += 1
    elif strong_readers:
        tally["after: strong - the asked head itself reads, and the chain may no longer fall past it"] += 1
    elif readers:
        tally["after: still weak - the gateway's reader is not strong by the judge's rating"] += 1
    elif any(lane != r["model"] and any(reader_bar.reads(m, ask, core_rate) and judge_strong(m, authors, bar) for m in found)
             for lane, found in (r.get("pool_alive") or {}).items()):
        tally["after: still weak - no reader on its lane then, one on another reviewer lane's chain"] += 1
        left[(r["model"], r["author_model"], round(bar, 1))] += 1
    elif any(reader_bar.same_model(m, r["author_model"], core_rate) and ((models.get(m) or {}).get("judge_new") or -1) >= bar
             for found in (r.get("pool_alive") or {}).values() for m in found):
        # no other model at the bar anywhere: the judge's rule since 2026-10-26 (`independence.first_review_pick`, `review_second_same`) reads it on the
        # author's own model in a fresh room - strong by rule (SAME_FRESH), and its ask then excludes nothing (`reader_ask`): not this rule's doing
        tally["after: strong by the fresh-room rule in force (author's own model, no other at the bar anywhere)"] += 1
    else:
        tally["after: still weak - no reader on any reviewer lane then (fail open)"] += 1
weak_after = sum(n for k, n in tally.items() if k.startswith("after: still weak"))
for key in sorted(tally):
    print("        %-78s %4d" % (key, tally[key]))
for (lane, author, bar), n in left.most_common(8):
    print("        open: lane %-10s author %-48s bar %5.1f  %3d" % (lane, author, bar, n))
print("        %-78s %4d of %d judged rounds" % ("weak rounds after the rule", weak_after, len(judged)))
check("the replay holds every judged round of the fixture", len(judged) == data["judged"], "%d != %d" % (len(judged), data["judged"]))
check("weak rounds after the rule: %d of %d (target < 20 of 587, 3.4 %%)" % (weak_after, len(judged)), weak_after < 0.034 * len(judged))
check("no strong round loses its reader without a strong one beside it", tally["strong, its reader left out and no strong reader beside"] == 0,
      tally["strong, its reader left out and no strong reader beside"])

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("reader-bar: all checks hold")
sys.exit(0)
