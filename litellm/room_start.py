# -*- coding: utf-8 -*-
"""Which link of a lane a NEW room starts on: the one rule, read by the planner (which writes each fit link's weight) and by `room_sticky` (which picks).

Measured 2026-11-03 on one gateway: every room of a lane started on the lane's head (the head group carries the router weight and the pin only
remembers the group a room last succeeded on), so the head took every new room of its lane; under daytime load the head went silent (17.7% of its
calls cut at the stream deadline in one morning) and the silence followed the head when it changed - the provider behind whatever leads saturates,
and a quota-limited provider spends its allowance first and then waits. The planner's own room outcomes did not favour the head either.

The rule. A lane's FIT SET is the links of its chain the planner allows to lead it (the head's own admission: `modelplan.stability.room_start_fit`), each
written with a weight per mode in its row's `model_info.room_start` (`{"equal": w, "rating": w, "outcome": w}`, every weight already multiplied by the
share of its provider's day the lanes planned before it left free: `modelplan.chain._book`). The gateway takes out what is held right now (a router
cooldown, a quota hold, a failing mark: `room_sticky`) and a room with no pin starts on the link a weighted rendezvous hash of its key (alias + lane)
picks: the same room lands on the same link in every process and after a restart, and a link that leaves the set moves only the rooms it had. The
pick is the room's HOME: every pin rule of `room_sticky` comes back to it instead of the lane's head.

THOMPSON (S6, 2026-11-05). Mode `thompson` draws, for each new room and each link of the fit set, a merge share from the link's Beta posterior -
the rooms its lane started there and how many merged (`modelplan.outcome_rank.outcome_counts`), over a prior of `PRIOR_ROOMS` rooms at the lane's own
merge share - and the room starts on the highest draw times the link's free share of its provider's day (the weight written under `thompson`). A link
with few rooms has a wide posterior and still wins some rooms; a link whose rooms merge more wins more. The draw is a function of the room's key and
the link (a generator seeded by sha256), so it is the same in every process and after a restart, and a link that leaves the set moves only its own
rooms. The planner writes the posterior beside the weights (`beta: [a, b]`) and books each link by the share of rooms its draws win (`shares`, the
gateway's own pick over many keys). Measured before it was written (2026-11-05, 14 days, 607 rooms, the replay in core docs/policy.md): out of sample
it did not beat the starts of that fortnight on any room lane, so it ships in SHADOW - rooms start as `equal`, and each covered request records the
Thompson pick and its draw - until the evidence it reads is the rooms a link STARTED (deleted rooms included) and an A/B says it gains.

Policy (`providers.yaml`):

    room_start:
      mode: thompson       # thompson (default) | equal | rating | outcome | off (every room on the head, as before 2026-11-03)
      lanes: [code, ...]   # default: the room loop lanes (`lane_roles.loop_lanes`)
      ab: [equal, off]     # optional: each room gets one of these modes by a hash of its key (a concurrent A/B); fewer than two = none
      outcome: shadow      # shadow (default): `outcome` picks as `equal` and records what it would have picked | apply
      thompson: shadow     # shadow (default): `thompson` picks as `equal` and records its pick and draw | apply

A word it does not know is `off`, never a guess, and so is a YAML boolean (an unquoted `off` reads as False). Only the `agent` class is spread
(`caller_classes`): a client is sticky too, and keeps today's head. Stdlib only, no side effect at import; nothing here names a provider or a model.
"""
import hashlib
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lane_roles                                            # noqa: E402  (the room loop lanes, the default set of lanes)

MODES = ("equal", "rating", "outcome", "thompson", "off")
SPREAD = ("equal", "rating", "outcome", "thompson")          # the modes that write and read weights
SHADOWED = ("outcome", "thompson")                           # the modes that pick as `equal` until the policy says `apply`
DEFAULT_MODE = "thompson"                                    # S6, 2026-11-05: in its default shadow it starts rooms as `equal` (the owner's 11-03 choice)
STATES = ("shadow", "apply")
OUTCOME_STATES = STATES
INFO = "room_start"                                          # the row's `model_info` key the planner writes and the gateway reads
BETA = "beta"                                                # beside the weights: the link's posterior `[a, b]` (`thompson`)
STAMP = "fl_room_start"                                     # the request's `spend_logs_metadata` key: mode, home, start, fit size, first call, draw
AGENT = "agent"                                              # the one caller class that is spread
PRIOR_ROOMS = 4.0                                            # the prior of a link's merge share: this many rooms at its lane's share
SHARE_KEYS = 1000                                            # room keys the planner draws over to tell each link's share of new rooms


def _word(value, allowed, default):
    if value is None or value == "":
        return default
    if isinstance(value, str) and value.strip().lower() in allowed:
        return value.strip().lower()
    return "off" if "off" in allowed else default            # a boolean or an unknown word: nothing is spread


FAVOUR_SHARE = 0.1                                          # the least share of a lane's new rooms each live favour gets (`room_start.favour_min_share`)


def _share(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1 else FAVOUR_SHARE


def settings(pol):
    """`{"mode", "lanes", "ab", "favour_share", "outcome", "thompson"}` of the policy's `room_start:` block (absent: the defaults). `lanes` None = the room loop lanes;
    `ab` a tuple of at least two modes, else (); `room_start: off` (or False) alone is mode off; `outcome`/`thompson` shadow unless said `apply`."""
    block = (pol or {}).get(INFO) if isinstance(pol, dict) else None
    if not isinstance(block, dict):
        block = {} if block is None else {"mode": block}
    mode = _word(block.get("mode"), MODES, DEFAULT_MODE)
    own = block.get("lanes")
    own = tuple(str(lane) for lane in own) if isinstance(own, (list, tuple)) else None
    ab = tuple(word for word in (_word(w, MODES, None) for w in (block.get("ab") or ()) if isinstance(w, str)) if word)
    out = {"mode": mode, "lanes": own, "ab": ab if len(ab) >= 2 else (), "favour_share": _share(block.get("favour_min_share"))}
    for name in SHADOWED:
        out[name] = "apply" if _word(block.get(name), STATES, "shadow") == "apply" else "shadow"
    return out


def lanes(pol):
    """The lanes the rule covers: the policy's `room_start.lanes`, else the room loop lanes."""
    own = settings(pol)["lanes"]
    return own if own is not None else tuple(lane_roles.loop_lanes(pol))


def spreads(pol):
    """True when some room may be spread: the mode, or a mode of the A/B, is not `off`."""
    found = settings(pol)
    return any(mode in SPREAD for mode in (found["mode"],) + found["ab"])


def covers(lane, pol):
    """True when the rooms of `lane` are spread under the policy (some mode spreads, and the lane is one of `lanes`)."""
    return spreads(pol) and str(lane) in lanes(pol)


def _unit(*parts):
    """A number in (0, 1) from the parts, the same in every process (sha256, not Python's salted `hash`)."""
    digest = hashlib.sha256("\0".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return (int(digest[:13], 16) + 0.5) / float(16 ** 13)


def mode_for(alias, pol):
    """The mode of the room whose key alias is `alias`: its A/B bucket (a hash of the alias alone, so a room is in one arm on every lane), else the policy's mode."""
    found = settings(pol)
    if found["ab"]:
        return found["ab"][min(len(found["ab"]) - 1, int(_unit("room-start-ab", alias) * len(found["ab"])))]
    return found["mode"]


def picks_by(mode, pol):
    """The weights a mode picks by: `outcome` and `thompson` in shadow pick as `equal` (and record their own pick beside it); `off` picks nothing."""
    if mode in SHADOWED and settings(pol)[mode] != "apply":
        return "equal"
    return mode if mode in SPREAD else None


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 and math.isfinite(value)


def weights_of(info):
    """`{mode: weight}` of a row's `model_info` (the planner's `room_start`), the positive numbers only, and its posterior under `beta` as `(a, b)`
    when it carries a valid one; {} when it carries no weight."""
    found = (info or {}).get(INFO) if isinstance(info, dict) else None
    if not isinstance(found, dict):
        return {}
    out = {mode: float(value) for mode, value in found.items() if mode in SPREAD and _positive(value)}
    beta = found.get(BETA)
    if out and isinstance(beta, (list, tuple)) and len(beta) == 2 and all(_positive(v) for v in beta):
        out[BETA] = (float(beta[0]), float(beta[1]))
    return out


def posterior(rooms, merged, lane_rooms, lane_merged, prior=PRIOR_ROOMS):
    """`(a, b)` of a link's Beta posterior of its merge share: `prior` rooms at its lane's share (`(lane_merged + 1) / (lane_rooms + 2)`: a lane with
    no rooms is an even prior), plus its own `merged` of `rooms`. Each link is compared with its own lane only: a lane's rooms are not another's."""
    rooms, merged = max(0.0, float(rooms or 0)), max(0.0, float(merged or 0))
    merged = min(merged, rooms)
    share = (max(0.0, float(lane_merged or 0)) + 1.0) / (max(0.0, float(lane_rooms or 0)) + 2.0)
    share = min(max(share, 0.0), 1.0)
    return prior * share + merged, prior * (1.0 - share) + rooms - merged


def draw(key, link, beta):
    """The merge share room `key` draws for `link` from its posterior `beta` (`(a, b)`; the flat (1, 1) when None): Beta from a generator seeded by
    sha256 of the key and the link, so the same room draws the same number in every process, and each link's draw is its own."""
    a, b = beta if beta else (1.0, 1.0)
    seed = int(hashlib.sha256(("room-start-thompson\0%s\0%s" % (key, link)).encode("utf-8")).hexdigest()[:16], 16)
    return random.Random(seed).betavariate(a, b)


def thompson_pick(key, links):
    """`(link, draw)` room `key` starts on among `links` ({link: weights}, `weights_of`): the highest draw times the link's `thompson` weight (its free
    share); (None, None) when no link has a `thompson` weight. A link that leaves moves only the rooms it had (every other draw is unchanged)."""
    best, top, won = None, None, None
    for link in sorted(links):
        weight = (links[link] or {}).get("thompson")
        if not _positive(weight):
            continue
        sample = draw(key, link, (links[link] or {}).get(BETA))
        score = float(weight) * sample
        if top is None or score > top:
            best, top, won = link, score, sample
    return best, won


def shares(links, keys=SHARE_KEYS):
    """{link: share of new rooms} `thompson_pick` gives each of `links` over `keys` room keys (the expected spread, for the planner's booking and its
    report); every link of `links` is in the answer, 0.0 when it wins none."""
    won = dict.fromkeys(links, 0)
    for n in range(int(keys)):
        link, _sample = thompson_pick("share\0%d" % n, links)
        if link is not None:
            won[link] += 1
    total = float(sum(won.values()))
    return {link: (count / total if total else 0.0) for link, count in won.items()}


def pick(key, weights):
    """The link a room of key `key` starts on among `weights` ({link: weight > 0}), or None when none has a weight: the weighted rendezvous hash
    (each link scores `-weight / ln(u)`, `u` from the key and the link; the highest wins). A link that leaves moves only the rooms it had; the shares
    are the weights' shares."""
    best, top = None, None
    for link in sorted(weights):
        weight = weights[link]
        if not (isinstance(weight, (int, float)) and weight > 0):
            continue
        score = -float(weight) / math.log(_unit("room-start", key, link))
        if top is None or score > top:
            best, top = link, score
    return best


def room_key(alias, lane):
    """The identity a room's pick is a function of: its key alias and the lane (a room is a lane's room)."""
    return "%s\0%s" % (alias, lane)
