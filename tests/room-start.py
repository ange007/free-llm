# -*- coding: utf-8 -*-
"""`litellm/room_start.py` and the home it gives a room in `litellm/room_sticky.py`: a new room starts on any fit link of its lane, not every room on the head.

Measured 2026-11-03 on one gateway: every room of a lane started on the lane's head, which went silent under daytime load (54 stream-deadline cuts in
305 calls of one morning) and took every new room with it; the next head took the next hour's cuts. Plain assertions, no pytest, no litellm, nothing
read from the host (the policy, the config's weights, the quota verdict and the router cooldowns are fakes): `python3 tests/room-start.py`.

  1. the rule: the policy block (default `equal`, a word it does not know or a YAML boolean is `off`), the lanes, the A/B bucket, the weighted
     rendezvous pick (deterministic, shares by weight, a link that leaves moves only its own rooms)
  2. the home: a new agent room starts on the link the pick gives; a client (sticky too) and the mode `off` start on the head
  3. every pin rule with a home: the first answer, the return after RETURN_SECONDS, three falls, a failed start
  4. live holds: a home that cools, is held by the quota gate or is marked failing leaves the set; its rooms pick again; switching to `off` brings them home to the head
  5. the record on the request (`spend_logs_metadata.fl_room_start`), with the outcome pick while that mode is shadow
  6. `off` is today's rule: the same requests and answers give the same starts and pins with weights written and the mode off as with no weights at all
  7. the weights are read from the config at call time (`live_timeout.starts_of`: a failing row has none) and are no part of a row's identity (`PLANNER_INFO`)
  8. `thompson` (S6): the posterior, the per-room draw (deterministic, a leaving link moves only its rooms, a better link gets more, a new one is tried),
     the shares, shadow by default (the room starts as `equal`, the record carries the Thompson pick and its draw), applied, held, and the rollback to `equal`
"""
import collections
import importlib.util
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
sys.path[:0] = [os.path.join(HERE, "..", "lib"), LITELLM]
for name in ("ROOM_STICKY_IDLE_SECONDS", "ROOM_STICKY_RETURN_SECONDS", "ROOM_STICKY_FALLS"):
    os.environ.pop(name, None)
os.environ["AGENT_CALLERS"], os.environ["CLIENT_CALLERS"], os.environ["SERVICE_CALLERS"] = "room-*", "client-*", "service-*"

import caller_classes                                        # noqa: E402
caller_classes._host_block = lambda: {}                      # the shipped class table, not this host's `callers:` block
import room_start                                            # noqa: E402
import live_timeout                                          # noqa: E402
import gateway_store                                         # noqa: E402

spec = importlib.util.spec_from_file_location("room_sticky_under_test", os.path.join(LITELLM, "room_sticky.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


T0 = 1_000_000.0
LANE, FB1, FB2 = "lane", "lane-fb1", "lane-fb2"
MODEL = {"d0": "vendor/m0", "d1": "vendor/m1", "d2": "vendor/m2", "s0": "vendor/m1"}
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}
WEIGHTS = {}                                                 # (group, model) -> {mode: weight}: what config.yaml would say
HELD, COOLING = set(), set()                                  # deployment ids the quota gate holds / the router cools


class Cooldowns(object):
    def get_active_cooldowns(self, ids, _span):
        return [(i, {"timestamp": T0, "cooldown_time": 60}) for i in ids if i in COOLING]


class Router(object):
    groups = {LANE: ["d0"], FB1: ["d1"], FB2: ["d2"]}
    fallbacks = [{LANE: [FB1, FB2]}]
    weights = {}
    cooldown_cache = Cooldowns()

    def get_model_list(self, model_name=None):
        return [{"model_info": {"id": i}, "litellm_params": dict({"model": MODEL[i]}, **({"weight": self.weights[i]} if i in self.weights else {}))}
                for i in self.groups.get(model_name, [])]


class Answer(object):
    def __init__(self, model_id):
        self._hidden_params = {"model_id": model_id}


rs._policy = lambda: POLICY
rs._start_weights = lambda group, model: dict(WEIGHTS.get((group, model)) or {})
rs._held = lambda deployment, now: str((deployment.get("model_info") or {}).get("id")) in HELD


def every(weight=1.0):
    WEIGHTS.clear()
    WEIGHTS.update({(LANE, MODEL["d0"]): {"equal": weight, "rating": 80.0, "outcome": 91.0},
                    (FB1, MODEL["d1"]): {"equal": weight, "rating": 78.0, "outcome": 20.0},
                    (FB2, MODEL["d2"]): {"equal": weight, "rating": 76.0, "outcome": 50.0}})


def kwargs(alias):
    return {"metadata": {"user_api_key_alias": alias}}


def ask(now, alias, router=None):
    return rs.route(router or Router(), LANE, False, kwargs(alias), now)


def served(act, model_id, now, router=None):
    rs.learn(router or Router(), act[1], act[2], act[0], Answer(model_id), now, home=act[4]["home"] if act[4] else None)


def pin(alias):
    return rs._PINS.get((alias, LANE))


def room_homed_at(group, fit=(LANE, FB1, FB2), skip=()):
    """An alias whose room the equal pick sends to `group` over the groups `fit`."""
    for n in range(10000):
        alias = "room-%04x" % n
        if alias not in skip and room_start.pick(room_start.room_key(alias, LANE), {g: 1.0 for g in fit}) == group:
            return alias
    raise AssertionError("no alias homes at %s" % group)


# ---- 1. the rule ------------------------------------------------------------------------------------------------------------------------
print("1. the rule")
check("no block: the default, `thompson` in shadow (it picks as the owner's `equal`), on the room loop lanes",
      room_start.settings({})["mode"] == "thompson" and room_start.settings({})["thompson"] == "shadow" and room_start.picks_by("thompson", {}) == "equal"
      and room_start.lanes({}) == tuple(room_start.lane_roles.loop_lanes({})))
check("`room_start: off`, an unquoted off (YAML False), `mode: off` and a word it does not know are all off (never a guess)",
      [room_start.settings(p)["mode"] for p in ({"room_start": "off"}, {"room_start": False}, {"room_start": {"mode": False}}, {"room_start": {"mode": "sometimes"}})] == ["off"] * 4)
check("a mode is read in any case; `lanes` is the policy's list", room_start.settings({"room_start": {"mode": "RATING", "lanes": ["code"]}}) == {"mode": "rating", "lanes": ("code",), "ab": (), "favour_share": 0.1, "outcome": "shadow", "thompson": "shadow"})
check("an A/B needs two modes; one is none", room_start.settings({"room_start": {"ab": ["equal", "off"]}})["ab"] == ("equal", "off") and room_start.settings({"room_start": {"ab": ["equal"]}})["ab"] == ())
check("`covers`: a lane of the set while some mode spreads; with every mode off, none",
      room_start.covers("code", {"room_start": {"lanes": ["code"]}}) and not room_start.covers("plan", {"room_start": {"lanes": ["code"]}})
      and not room_start.covers("code", {"room_start": {"mode": "off", "lanes": ["code"]}}) and room_start.covers("code", {"room_start": {"mode": "off", "ab": ["equal", "off"], "lanes": ["code"]}}))
check("`outcome` picks as `equal` while it is shadow (the default), by its own weights once applied; `off` picks nothing",
      room_start.picks_by("outcome", {}) == "equal" and room_start.picks_by("outcome", {"room_start": {"outcome": "apply"}}) == "outcome" and room_start.picks_by("off", {}) is None)
check("a row's weights: positive finite numbers of a known mode only", room_start.weights_of({"room_start": {"equal": 1, "rating": 0, "outcome": float("nan"), "x": 3, "off": 2}}) == {"equal": 1.0}
      and room_start.weights_of({"room_start": 5}) == {} and room_start.weights_of(None) == {})
three = {LANE: 1.0, FB1: 1.0, FB2: 2.0}
keys = ["room-%05d" % n for n in range(12000)]
first = {k: room_start.pick(k, three) for k in keys}
counts = collections.Counter(first.values())
check("the pick is the same for the same key (no salted hash: every process and every restart agrees)", all(room_start.pick(k, three) == first[k] for k in keys[:500]))
check("rooms split by the weights' shares: 1:1:2 gives about 25/25/50", abs(counts[LANE] / 12000.0 - 0.25) < 0.03 and abs(counts[FB1] / 12000.0 - 0.25) < 0.03 and abs(counts[FB2] / 12000.0 - 0.5) < 0.03, str(counts))
gone = {k: room_start.pick(k, {LANE: 1.0, FB1: 1.0}) for k in keys}
check("a link that leaves moves only the rooms it had", all(gone[k] == first[k] for k in keys if first[k] != FB2) and all(gone[k] in (LANE, FB1) for k in keys))
grown = {k: room_start.pick(k, dict(three, **{"lane-fb3": 1.0})) for k in keys}
check("a link that joins takes rooms only to itself", all(grown[k] in (first[k], "lane-fb3") for k in keys))
check("no weight, no pick", room_start.pick("room-1", {}) is None and room_start.pick("room-1", {LANE: 0}) is None)
arms = collections.Counter(room_start.mode_for(k, {"room_start": {"ab": ["equal", "off"]}}) for k in keys)
check("the A/B bucket: about half the rooms each, by the alias alone (a room is in one arm on every lane)", abs(arms["equal"] / 12000.0 - 0.5) < 0.03 and set(arms) == {"equal", "off"}, str(arms))

# ---- 2. the home ------------------------------------------------------------------------------------------------------------------------
print("2. the home")
every()
rs._PINS.clear()
alias = room_homed_at(FB1)
act = ask(T0, alias)
check("a new agent room with no pin starts on the link the pick gives (its home), with the rest of the chain behind it", act[3] == FB1 and act[4]["home"] == FB1 and len(act[4]["fit"]) == 3, str(act[3:]))
head_room = room_homed_at(LANE)
check("a room the pick homes at the head goes through the lane as it always did", ask(T0, head_room)[3] is None)
check("a client is sticky too, and is not spread: it starts on the head", rs.route(Router(), LANE, False, kwargs("client-ide"), T0)[3:] == (None, None))
POLICY = {"room_start": {"mode": "off", "lanes": [LANE]}}
check("the mode `off`: no plan, the head", ask(T0, alias)[3:] == (None, None))
POLICY = {"room_start": {"mode": "equal", "lanes": ["another"]}}
check("a lane the policy does not list: the head", ask(T0, alias)[3:] == (None, None))
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}
WEIGHTS.clear()
check("a lane the planner wrote no weights on (fewer than two fit links): the head, as before", ask(T0, alias)[3] is None and ask(T0, alias)[4]["fit"] == {})
every()
standby = Router()
standby.groups = {LANE: ["d0", "s0"], FB1: ["d1"], FB2: ["d2"]}
standby.weights = {"s0": 0}
WEIGHTS[(LANE, MODEL["s0"])] = {"equal": 50.0}
check("a weight-0 standby copy in the head group carries nothing for the group: its weight is its own deployment's", rs.fit_set(standby, [LANE, FB1, FB2], "equal", T0)[LANE] == 1.0)
every()

# ---- 3. the pin rules, with a home -------------------------------------------------------------------------------------------------------
print("3. the pin rules")
rs._PINS.clear()
act = ask(T0, alias)
served(act, "d1", T0)
check("first answer, from the home: the home is the pin, no fall counted; the next request starts there", pin(alias)["group"] == FB1 and pin(alias)["home"] == FB1
      and not rs._falls(pin(alias)) and ask(T0 + 1, alias)[3] == FB1)
rs._PINS.clear()
act = ask(T0, alias)
served(act, "d0", T0)                                                        # the home failed this once; the head answered
check("first answer, from another link: the home stays the pin with that one fall counted (not the head)", pin(alias)["group"] == FB1 and len(rs._falls(pin(alias))) == 1
      and ask(T0 + 1, alias)[3] == FB1)
for n in (1, 2):
    served(ask(T0 + n, alias), "d0", T0 + n)
check("three falls move the pin to the link that answers, and the home is kept", pin(alias)["group"] == LANE and pin(alias)["home"] == FB1 and ask(T0 + 3, alias)[3] is None)
for n in range(1, 10):
    served(ask(T0 + 100 * n, alias), "d0", T0 + 100 * n)
back = ask(T0 + 1000, alias)
check("RETURN_SECONDS after the move the pin goes back to its HOME, not to the head", back[3] == FB1 and pin(alias)["group"] == FB1
      and len(pin(alias)["answers"]) == int(rs.FALL_LIMIT) - 1)
served(back, "d1", T0 + 1000)
check("the home answered: it stays the pin and the falls it inherited are dropped", pin(alias)["group"] == FB1 and not rs._falls(pin(alias)))
rs._PINS.clear()
served(ask(T0, alias), "d1", T0)
for n in (1, 2, 3):
    served(ask(T0 + n, alias), "d0", T0 + n)
for n in range(1, 10):
    served(ask(T0 + 100 * n, alias), "d0", T0 + 100 * n)
again = ask(T0 + 1000, alias)
served(again, "d0", T0 + 1000)
check("...and when the home still fails, one fall puts the room back on the link that answers", pin(alias)["group"] == LANE and pin(alias)["home"] == FB1)
rs._PINS.clear()
served(ask(T0, alias), "d1", T0)
for n, model_id in enumerate(["d2", "d2", "d2"], start=1):
    served(ask(T0 + n, alias), model_id, T0 + n)
check("fixture: the pin moved off the home to the last link", pin(alias)["group"] == FB2 and pin(alias)["home"] == FB1)
for n, model_id in enumerate(["d0", "d1", "d0"], start=4):
    served(ask(T0 + n, alias), model_id, T0 + n)
check("three falls move the pin to the fallen answer nearest the HOME in the order the room walks (its home first), not the one nearest the head",
      pin(alias)["group"] == FB1, str(pin(alias)["group"]))
rs._PINS.clear()
served(ask(T0, alias), "d1", T0)
for n, model_id in enumerate(["d2", "d2", "d2"], start=1):
    served(ask(T0 + n, alias), model_id, T0 + n)
rs.failed_start((alias, LANE), LANE, FB2)
check("a request that started at a link that is not the home and failed altogether releases the pin; the next starts at the home",
      pin(alias) is None and ask(T0 + 5, alias)[3] == FB1)
served(ask(T0 + 5, alias), "d1", T0 + 5)
rs.failed_start((alias, LANE), LANE, FB1)
check("...one that started at the home and failed keeps the home pinned (as a head pin is kept when a request through the lane fails)", pin(alias) is not None and pin(alias)["group"] == FB1)
check("idle for more than ten minutes: released, and the next request starts at the home again (the same pick)", ask(T0 + 5 + 601, alias)[3] == FB1 and pin(alias) is None)

# ---- 4. live holds ----------------------------------------------------------------------------------------------------------------------
print("4. live holds")
for what, hold in (("held by the quota gate", HELD), ("in a router cooldown", COOLING)):
    rs._PINS.clear()
    hold.clear()
    served(ask(T0, alias), "d1", T0)
    hold.add("d1")
    act = ask(T0 + 1, alias)
    check("a home %s leaves the fit set: the pin is released and the room picks again among what is left" % what,
          FB1 not in act[4]["fit"] and act[4]["home"] in (LANE, FB2) and act[4]["home"] == room_start.pick(room_start.room_key(alias, LANE), {LANE: 1.0, FB2: 1.0})
          and pin(alias) is None, str(act[3:]))
    hold.clear()
rs._PINS.clear()
served(ask(T0, alias), "d1", T0)
del WEIGHTS[(FB1, MODEL["d1"])]                                              # what `live_timeout.starts_of` gives for a row marked failing
check("a home marked failing (no weight read for it) leaves the set the same way", ask(T0 + 1, alias)[4]["home"] != FB1 and pin(alias) is None)
every()
rs._PINS.clear()
served(ask(T0, head_room), "d0", T0)
HELD.add("d0")
check("a room homed at the head leaves it when the head is held, while other links are fit", ask(T0 + 1, head_room)[3] is not None and pin(head_room) is None)
HELD.clear()
rs._PINS.clear()
HELD.update({"d0", "d1", "d2"})
check("every link held: no fit set, the head, as before (the router and `lane_wait` handle the rest)", ask(T0, alias)[3] is None)
HELD.clear()
rs._PINS.clear()
served(ask(T0, alias), "d1", T0)
POLICY = {"room_start": {"mode": "off", "lanes": [LANE]}}
check("the policy switched to `off`: a room homed on a link is released and goes back to the head", ask(T0 + 1, alias)[3] is None and pin(alias) is None)
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}

# ---- 5. the record ------------------------------------------------------------------------------------------------------------------------
print("5. the record")
rs._PINS.clear()
call = kwargs(alias)
act = rs.route(Router(), LANE, False, call, T0)
rs.stamp(Router(), call, LANE, act[3], act[4], first=True)
record = call["metadata"]["spend_logs_metadata"][room_start.STAMP]
check("the request carries the mode, the home and its model, where it started, the fit set's size and whether it was the room's first call",
      record == {"mode": "equal", "home": FB1, "home_model": MODEL["d1"], "start": FB1, "fit": 3, "first": True}, str(record))
POLICY = {"room_start": {"mode": "outcome", "lanes": [LANE]}}
call = kwargs(alias)
act = rs.route(Router(), LANE, False, call, T0)
rs.stamp(Router(), call, LANE, act[3], act[4], first=False)
record = call["metadata"]["spend_logs_metadata"][room_start.STAMP]
want = room_start.pick(room_start.room_key(alias, LANE), {LANE: 91.0, FB1: 20.0, FB2: 50.0}) or LANE
check("mode `outcome` (shadow): the room starts as `equal` would and the record says where the outcome weights would have sent it",
      record["mode"] == "outcome" and record["home"] == FB1 and record["shadow"] == want and record["shadow_model"] == rs._group_model(Router(), want), str(record))
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}
call = {}
rs.stamp(Router(), call, LANE, None, act[4], first=True)
check("a request with no metadata dict is given none", call == {})

# ---- 6. `off` is today's rule -------------------------------------------------------------------------------------------------------------
print("6. off is the rule as it was")


def replay(policy, weights, seed):
    """Starts and pins of 400 random requests of 6 rooms (answers, failures, idle gaps), under `policy` with `weights` in the config."""
    global POLICY
    POLICY = policy
    WEIGHTS.clear()
    WEIGHTS.update(weights)
    rs._PINS.clear()
    rng, now, trace = random.Random(seed), T0, []
    for _step in range(400):
        now += rng.choice((1, 5, 30, 200, 700))
        room = "room-%d" % rng.randrange(6)
        act = ask(now, room)
        start = act[3]
        if rng.random() < 0.1 and start is not None:
            rs.failed_start(act[0], LANE, start)
            trace.append((room, start, "failed", repr(rs._PINS.get((room, LANE)))))
            continue
        served(act, rng.choice(("d0", "d0", "d1", "d2")), now)
        found = rs._PINS.get((room, LANE))
        trace.append((room, start, found["group"], found["home"], len(rs._falls(found))))
    return trace


every()
written = dict(WEIGHTS)
for seed in (1, 2, 3):
    today = replay({}, {}, seed)                                             # no block, no weights: the rule before 2026-11-03 (the lane is no loop lane)
    check("seed %d: `off` with weights written gives the same starts and pins as no weights at all" % seed, replay({"room_start": {"mode": "off", "lanes": [LANE]}}, written, seed) == today)
    check("seed %d: ... and so does `equal` on a lane the planner wrote no weights on" % seed, replay({"room_start": {"mode": "equal", "lanes": [LANE]}}, {}, seed) == today)
check("fixture: the spread itself does change starts", replay({"room_start": {"mode": "equal", "lanes": [LANE]}}, written, 1) != replay({}, {}, 1))
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}
every()

# ---- 7. the weights' reader and the row identity ------------------------------------------------------------------------------------------
print("7. the reader")
config = {"model_list": [
    {"model_name": LANE, "litellm_params": {"model": MODEL["d0"]}, "model_info": {"room_start": {"equal": 1.0, "rating": 80.0}}},
    {"model_name": FB1, "litellm_params": {"model": MODEL["d1"]}, "model_info": {"room_start": {"equal": 0.5}, "adapt": {"failing": True}}},
    {"model_name": FB2, "litellm_params": {"model": MODEL["d2"]}, "model_info": {"room_start": {"equal": -1}}},
    {"model_name": "lane-fb3", "litellm_params": {"model": "vendor/m3"}}]}
check("`live_timeout.starts_of`: the rows with a weight; a row marked failing has none, nor a row whose weights are not positive",
      live_timeout.starts_of(config) == {(LANE, MODEL["d0"]): {"equal": 1.0, "rating": 80.0}}, str(live_timeout.starts_of(config)))
row = {"model_name": LANE, "litellm_params": {"model": MODEL["d0"], "timeout": 60}, "model_info": {"max_input_tokens": 9}}
weighted = {"model_name": LANE, "litellm_params": {"model": MODEL["d0"], "timeout": 60}, "model_info": {"max_input_tokens": 9, "room_start": {"equal": 0.4}}}
check("a weight is no part of a row's identity: writing or moving one restarts nothing (`gateway_store.PLANNER_INFO`)",
      "room_start" in gateway_store.PLANNER_INFO and gateway_store._row_digest(row) == gateway_store._row_digest(weighted))
config["model_list"][0]["model_info"]["room_start"].update(thompson=0.8, beta=[3, 5])
check("...and reads a row's Thompson weight and posterior", live_timeout.starts_of(config)[(LANE, MODEL["d0"])] == {"equal": 1.0, "rating": 80.0, "thompson": 0.8, "beta": (3.0, 5.0)},
      str(live_timeout.starts_of(config)))

# ---- 8. thompson --------------------------------------------------------------------------------------------------------------------------
print("8. thompson")
check("`thompson: apply` picks by its own weights; shadow (the default, or a word it does not know) picks as `equal`",
      room_start.picks_by("thompson", {"room_start": {"thompson": "apply"}}) == "thompson" and room_start.picks_by("thompson", {"room_start": {"thompson": "maybe"}}) == "equal"
      and room_start.picks_by("thompson", {"room_start": {"thompson": False}}) == "equal")
check("a row's posterior is read beside its weights only when valid (two positive finite numbers) and only on a row that has a weight",
      room_start.weights_of({"room_start": {"thompson": 1, "beta": [2, 3]}}) == {"thompson": 1.0, "beta": (2.0, 3.0)}
      and room_start.weights_of({"room_start": {"thompson": 1, "beta": [2, -3]}}) == {"thompson": 1.0}
      and room_start.weights_of({"room_start": {"thompson": 1, "beta": [2]}}) == {"thompson": 1.0}
      and room_start.weights_of({"room_start": {"beta": [2, 3]}}) == {})
check("the posterior: a prior of PRIOR_ROOMS rooms at the lane's own merge share, plus the link's rooms; no lane rooms is an even prior",
      room_start.posterior(0, 0, 0, 0) == (2.0, 2.0) and room_start.posterior(10, 9, 100, 50) == (11.0, 3.0) and room_start.posterior(3, 5, 0, 0) == (5.0, 2.0))
check("a draw is the same for the same room and link (every process, every restart) and its own per link",
      room_start.draw("k", LANE, (2, 3)) == room_start.draw("k", LANE, (2, 3)) and room_start.draw("k", LANE, (2, 3)) != room_start.draw("k", FB1, (2, 3)))
links = {LANE: {"thompson": 1.0, "beta": (31.0, 71.0)},              # ~30 % merged over ~100 rooms
         FB1: {"thompson": 1.0, "beta": (71.0, 31.0)},               # ~70 % merged over ~100 rooms
         FB2: {"thompson": 1.0, "beta": (2.0, 2.0)}}                 # no room yet: the prior alone
won = {k: room_start.thompson_pick(k, links) for k in keys[:4000]}
picked = collections.Counter(link for link, _draw in won.values())
check("a link whose rooms merge more gets more rooms, and a link with no rooms yet still gets tried",
      picked[FB1] > picked[FB2] > picked[LANE] and picked[FB2] / 4000.0 > 0.05 and picked[LANE] / 4000.0 < 0.02, str(picked))
check("the draw it returns is the winner's own", all(d == room_start.draw(k, link, links[link]["beta"]) for k, (link, d) in list(won.items())[:200]))
left = {k: room_start.thompson_pick(k, {LANE: links[LANE], FB1: links[FB1]})[0] for k in keys[:4000]}
check("a link that leaves moves only the rooms it had", all(left[k] == won[k][0] for k in left if won[k][0] != FB2))
halved = collections.Counter(room_start.thompson_pick(k, dict(links, **{FB1: {"thompson": 0.5, "beta": (71.0, 31.0)}}))[0] for k in keys[:4000])
check("the weight (the free share of the link's provider day) scales its draw: half the share, fewer rooms", halved[FB1] < picked[FB1], str(halved))
check("no Thompson weight, no pick", room_start.thompson_pick("k", {LANE: {"equal": 1.0}}) == (None, None) and room_start.thompson_pick("k", {}) == (None, None))
expected = room_start.shares(links)
check("`shares`: the share of keys each link's draws win, every link named, summing to one", set(expected) == set(links) and abs(sum(expected.values()) - 1.0) < 1e-9
      and abs(expected[FB1] - picked[FB1] / 4000.0) < 0.05, str(expected))
WEIGHTS.clear()
WEIGHTS.update({(LANE, MODEL["d0"]): dict(links[LANE], equal=1.0), (FB1, MODEL["d1"]): dict(links[FB1], equal=1.0), (FB2, MODEL["d2"]): dict(links[FB2], equal=1.0)})
rs._PINS.clear()
POLICY = {"room_start": {"lanes": [LANE]}}                                   # the default: thompson, shadow
call = kwargs(alias)
act = rs.route(Router(), LANE, False, call, T0)
rs.stamp(Router(), call, LANE, act[3], act[4], first=True)
record = call["metadata"]["spend_logs_metadata"][room_start.STAMP]
want, sample = room_start.thompson_pick(room_start.room_key(alias, LANE), links)
check("shadow (the default): the room starts where `equal` sends it, and the record says where Thompson would have and its draw",
      act[4]["home"] == room_start.pick(room_start.room_key(alias, LANE), {LANE: 1.0, FB1: 1.0, FB2: 1.0}) and record["mode"] == "thompson"
      and record["shadow"] == want and record["draw"] == round(sample, 4) and record["fit"] == 3, str(record))
POLICY = {"room_start": {"lanes": [LANE], "thompson": "apply"}}
rs._PINS.clear()
call = kwargs(alias)
act = rs.route(Router(), LANE, False, call, T0)
rs.stamp(Router(), call, LANE, act[3], act[4], first=True)
record = call["metadata"]["spend_logs_metadata"][room_start.STAMP]
check("applied: the room's home is its Thompson pick, the record carries its draw and no shadow",
      act[4]["home"] == want and (act[3] or LANE) == want and record["home"] == want and record["draw"] == round(sample, 4) and "shadow" not in record, str(record))
HELD.add({LANE: "d0", FB1: "d1", FB2: "d2"}[want])
act = rs.route(Router(), LANE, False, kwargs(alias), T0 + 1)
others = {g: links[g] for g in links if g != want}
check("applied: a home that is held leaves the set and the room draws again among the rest", act[4]["home"] == room_start.thompson_pick(room_start.room_key(alias, LANE), others)[0], str(act[3:]))
HELD.clear()
POLICY = {"room_start": {"mode": "equal", "lanes": [LANE]}}
rs._PINS.clear()
call = kwargs(alias)
act = rs.route(Router(), LANE, False, call, T0)
rs.stamp(Router(), call, LANE, act[3], act[4], first=True)
record = call["metadata"]["spend_logs_metadata"][room_start.STAMP]
check("rollback `mode: equal`: the 11-03 rule, no draw read or recorded", record["mode"] == "equal" and "draw" not in record and "shadow" not in record, str(record))

print("")
if failed:
    print("%d check(s) failed" % len(failed))
    sys.exit(1)
print("room-start: all checks hold")
sys.exit(0)
