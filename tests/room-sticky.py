# -*- coding: utf-8 -*-
"""`litellm/room_sticky.py`: a caller stays on the link of its lane that answered last, until that link fails.

Plain assertions, no pytest, no litellm: `python3 tests/room-sticky.py` runs it directly, with a fake router and a fake answer. What it
cannot show - that the pin survives the real router's cooldowns and per-request fallbacks - is shown on a gateway host by sending a
caller's requests while the head of a lane answers 429 and reading which model answered (`room_switches.py` is the query).
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
sys.path.insert(0, LITELLM)
for name in ("ROOM_STICKY_CALLERS", "ROOM_STICKY_IDLE_SECONDS", "ROOM_STICKY_RETURN_SECONDS", "ROOM_STICKY_FALLS"):
    os.environ.pop(name, None)
spec = importlib.util.spec_from_file_location("room_sticky_under_test", os.path.join(LITELLM, "room_sticky.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

T0 = 1_000_000.0


class Router(object):
    groups = {"lane": ["d0"], "lane-fb1": ["d1"], "lane-fb2": ["d2"]}
    fallbacks = [{"lane": ["lane-fb1", "lane-fb2"]}]

    def get_model_list(self, model_name=None):
        return [{"model_info": {"id": i}} for i in self.groups.get(model_name, [])]


class Answer(object):
    def __init__(self, model_id):
        self._hidden_params = {"model_id": model_id}


def ask(now, alias="room-a", model="lane", **kwargs):
    return rs.decide(Router(), model, False, dict(kwargs, metadata={"user_api_key_alias": alias}), now)


def served(act, model_id, now):
    rs.learn(Router(), act[1], act[2], act[0], Answer(model_id), now)


def pinned(alias="room-a"):
    return rs._PINS[(alias, "lane")]["group"]


# the head answering pins the head; a request with a head pin goes through the lane as it always did
first = ask(T0)
assert first is not None and first[3] is None
served(first, "d0", T0)
assert pinned() == "lane" and ask(T0 + 5)[3] is None

# who is not pinned: no alias, a key the host did not list, a stream, a caller's own fallbacks, a link asked directly, a lane that reaches another
assert rs.decide(Router(), "lane", False, {"metadata": {}}, T0) is None
assert ask(T0, alias="open-webui-chat") is None, "the default lists room keys only"
assert rs.decide(Router(), "lane", True, {"metadata": {"user_api_key_alias": "room-a"}}, T0) is None
assert ask(T0, fallbacks=[{"lane": ["lane-fb2"]}]) is None
assert ask(T0, model="lane-fb1") is None
Router.fallbacks = [{"lane": ["lane-fb1", "other"]}]
assert ask(T0) is None, "a chain that reaches another lane is not a lane's own links"
Router.fallbacks = [{"lane": ["lane-fb1", "lane-fb2"]}]

# a first answer from a link leaves the head pinned with that one fall counted; two more falls move the pin to the link
rs._PINS.clear()
served(ask(T0), "d1", T0)
assert pinned() == "lane" and len(rs._PINS[("room-a", "lane")]["answers"]) == 1
served(ask(T0 + 1), "d1", T0 + 1)
assert pinned() == "lane"
served(ask(T0 + 2), "d1", T0 + 2)
assert pinned() == "lane-fb1" and ask(T0 + 3)[3] == "lane-fb1", "the next request starts at the link that answers"

# the pin goes to the fallen answer closest to the head, not the last one
rs._PINS.clear()
served(ask(T0, alias="room-b"), "d0", T0)
for n, model_id in enumerate(["d2", "d1", "d2"], start=1):
    served(ask(T0 + n, alias="room-b"), model_id, T0 + n)
assert pinned("room-b") == "lane-fb1"

# every other answer a fall is as good as three in a row
rs._PINS.clear()
served(ask(T0, alias="room-c"), "d0", T0)
for n, model_id in enumerate(["d1", "d0", "d1", "d0", "d1"], start=1):
    served(ask(T0 + n, alias="room-c"), model_id, T0 + n)
assert pinned("room-c") == "lane-fb1"

# a pin on a link is released after the return interval into a head pin that needs one more fall to go back; an idle pin is let go
rs._PINS.clear()
served(ask(T0, alias="room-d"), "d1", T0)
for n in range(1, 4):
    served(ask(T0 + n, alias="room-d"), "d1", T0 + n)
assert pinned("room-d") == "lane-fb1"
for n in range(1, 10):
    served(ask(T0 + 100 * n, alias="room-d"), "d1", T0 + 100 * n)
back = ask(T0 + 1000, alias="room-d")
assert back[3] is None and pinned("room-d") == "lane", "past 900 s on a link the lane is asked as before"
served(back, "d0", T0 + 1000)
assert pinned("room-d") == "lane", "the head answered: it stays the pin"
served(ask(T0 + 1001, alias="room-d"), "d1", T0 + 1001)
assert pinned("room-d") == "lane", "one fall after a good answer is only a fall"
rs._PINS.clear()
for n in range(3):
    served(ask(T0 + n, alias="room-e"), "d1", T0 + n)
for n in range(10):
    served(ask(T0 + 100 + 100 * n, alias="room-e"), "d1", T0 + 100 + 100 * n)
back = ask(T0 + 1100, alias="room-e")
served(back, "d1", T0 + 1100)
assert pinned("room-e") == "lane-fb1", "the head still failing: one fall puts the room back on the link that answers"
assert ask(T0 + 1100 + 601, alias="room-e")[3] is None and ("room-e", "lane") not in rs._PINS, "idle for more than ten minutes: nothing to protect"

# a head cut at its time-box (`latency_plan` box, `chain_deadline` `box-cut:`) hands the request to the link behind it, and the answer comes from that link: that is
# a fall like any other. The router raises nothing the pin could read - the cut is the head's own timeout - so the answer's deployment is all there is.
# A room whose steps are cut now and then stays on the head (one in six is only a fall: the cache of the head is still warm); one whose steps are cut
# three times in six goes to the link that answers, and the head is tried again after the return interval.
rs._PINS.clear()
served(ask(T0, alias="room-f"), "d0", T0)
for n, model_id in enumerate(["d0", "d1", "d0", "d0", "d0", "d1"], start=1):          # two cuts in six answers
    served(ask(T0 + n, alias="room-f"), model_id, T0 + n)
assert pinned("room-f") == "lane" and ask(T0 + 7, alias="room-f")[3] is None, "a room cut now and then keeps the head the cache is on"
served(ask(T0 + 7, alias="room-f"), "d1", T0 + 7)                                      # the third cut among the last six answers
assert pinned("room-f") == "lane-fb1" and ask(T0 + 8, alias="room-f")[3] == "lane-fb1", "a room cut again and again follows the link that answers"

# a weight-0 standby copy inside a group (the planner writes one where a head has a twin on another allowance: measured 2026-10-20 in `code`, `review` and `plan`)
# is another model, so an answer from it is a fall, whatever group it sits in. Its weight is read from the router's own deployment list.
class StandbyRouter(Router):
    groups = {"lane": ["d0", "s0"], "lane-fb1": ["d1", "s1"], "lane-fb2": ["d2"]}
    weights = {"s0": 0, "s1": 0}

    def get_model_list(self, model_name=None):
        return [{"model_info": {"id": i}, "litellm_params": ({"weight": self.weights[i]} if i in self.weights else {})}
                for i in self.groups.get(model_name, [])]


def ask_with(router, now, alias, model="lane"):
    return rs.decide(router, model, False, {"metadata": {"user_api_key_alias": alias}}, now)


def served_with(router, act, model_id, now):
    rs.learn(router, act[1], act[2], act[0], Answer(model_id), now)


def run(router, alias, answers, start=T0):
    for n, model_id in enumerate(answers):
        served_with(router, ask_with(router, start + n, alias), model_id, start + n)
    return rs._PINS.get((alias, "lane"))


standby = StandbyRouter()
assert rs.is_standby(standby, "lane", "s0") and not rs.is_standby(standby, "lane", "d0") and not rs.is_standby(standby, "lane", "d1")
assert not rs.is_standby(standby, "lane", "nowhere"), "a deployment the group does not hold is nothing"
rs._PINS.clear()
pin = run(standby, "room-g", ["d0", "s0"])
assert [a[0] for a in rs._falls(pin)] == [rs._STANDBY], "an answer from the copy is a fall, not the head answering"
assert pin["group"] == "lane", "one fall changes nothing"
rs._PINS.clear()
pin = run(standby, "room-g", ["s0", "s0", "s0", "s0"])
assert pin["group"] == "lane" and len(rs._falls(pin)) >= 3, "falls that are all the copy's name no group to move to: the pin stays on the head"
assert ask_with(standby, T0 + 10, "room-g")[3] is None
rs._PINS.clear()
pin = run(standby, "room-h", ["d0", "s0", "d1", "s0"])
assert pin["group"] == "lane-fb1", "the copy's falls count with the link's: three in the window moves the pin to the link that answers"
rs._PINS.clear()
pin = run(standby, "room-i", ["d0", "s0", "d0", "s0", "d0", "d0", "d0"])
assert pin["group"] == "lane", "the head answering most of the time keeps the pin"
# a group of nothing but weight-0 deployments has no standby; neither has a group whose weights are not written (the router's default is 1 for each)
only_zero = StandbyRouter()
only_zero.groups = {"lane": ["s0"], "lane-fb1": ["d1"]}
assert not rs.is_standby(only_zero, "lane", "s0")
unweighted = StandbyRouter()
unweighted.weights = {}
assert not rs.is_standby(unweighted, "lane", "s0") and not rs.is_standby(unweighted, "lane", "d0")
# the weight is read as the router reads it: a string, a float, a bool and junk are not guessed at
for written, expect in (("0", True), (0.0, True), (False, False), ("x", False), (None, False), (1, False)):
    odd = StandbyRouter()
    odd.weights = {"s0": written}
    assert rs.is_standby(odd, "lane", "s0") is expect, repr(written)

print("room-sticky: ok")
