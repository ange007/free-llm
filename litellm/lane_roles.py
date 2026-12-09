# -*- coding: utf-8 -*-
"""What each lane is FOR: one table, keyed by role (the lane's name), read by one function, `role_of`.

The stable-lanes design (stage S3). Before this module the meaning of a lane was spread
over a dozen constants in `model-plan` (AGENT_TIERS, STATIC_CHAT_TIERS, QUALITY_STRICT_TIERS, PAID_BY_DESIGN_LANES, FLOOR_QUANTILE,
EVIDENCE_LANES, LONG_BOUND_LANES, RELAX_FIRST, AGENT_LANES, DECISIVE_LANES, DEFAULT_CATEGORY) and five policy keys (`require_tool_calls`,
`smart_first_tiers`, `paid_tiers`, `paid_fallback_only`, `volume_reserve.tiers`). They are the fields below.

A lane name is a ROLE, never a provider or a model: nothing here names either, and the table says what a role needs (tools, a floor,
how it ranks), not who serves it. Who serves it is measured by the planner.

Fields (each role takes `BASE` for a field it does not state):

    shape          loop (a room runs a loop of steps on it) | decisive (few calls whose answer decides something) | single_shot (one
                   small completion: titles, condensing, bulk)
    steps          True: a call is a room-sized agent conversation (text plus tool calls; its request is the room window)
    tools          True: a model must call tools reliably here | False: a model that cannot call tools may serve | None: no rule
    few_calls      True: one completion per call, a few a day - a small daily allowance is no reason to rank a model down
    paid           where a priced deployment may stand: any | tail (only behind every free one) | no | only (nothing but priced rows: a `-paid` variant, see below)
    paid_by_design True: no free model is expected here (no "no free head" alert)
    smart_first    True: the free head is reordered by rating, brains before reflexes (policy `prefer_rating_above`)
    volume_reserve True: a strong free model with a large allowance is kept as the reserve (policy `volume_reserve`)
    floor_q        the quantile of the hard-checked pool the lane's quality floor sits at; None: no derived floor
    evidence       True: a route that served merged rooms here is admitted below the floor
    head_p95_max   seconds a head's real p95 may be (and a typical call must finish inside half of it, or the link timeout that cuts it): None, the policy's
                   `head_p95_seconds` (60: a room works step by step); a number; 0, no bound. `HALF_CHAIN` (120) where a room waits on every step and a slow head
                   may take half of the chain's clock; `ROOM_PATIENCE` (300, what a room's client waits for one attempt) for a lane of few calls that must be right:
                   judged on the answer, not on the clock. A tier's own `head_p95_seconds` in the policy decides first
    needs_calls_per_day  requests a day a model must afford to LEAD the lane (a tier's own `min_capacity` in the policy decides first):
                     None     by the shape: a loop lane (a room runs steps on it) as "room", any other as the lane's busiest-day volume with headroom
                     "room"   that, raised to the room bar (policy `room_lane_min_daily`, 300): a room is hundreds of calls
                     "demand" what the lane is really asked for (the spend log over a week, its fallbacks' calls counted: `lane-demand.json`) with the
                              same headroom and no bar of its own, so a lane asked for a few hundred calls a day is not held to a thousand
                     a number that many
    short_quota    what a model whose daily allowance is under that need may do: none (it goes behind in the chain), link (it stays in the chain where its
                   rating puts it and does not lead: it serves until its allowance is spent and the gateway's quota gate holds it from then), head (it may
                   also lead, and hands the lane to the next link when it is spent)
    relax_first   what the lane gives up first when no head clears both the floor and the bound: speed | quality
    rank           how the head is chosen among the routes within TIE_WINDOW points of the best rating:
                     [quality, speed]  the planner's evidence order, then the latency bucket, then the rating
                     [speed, quality]  the fastest measured p95 among them (unmeasured after measured), then the rating
                     [latency, floor]  latency is the first criterion, the rating a floor: among ALL the routes at or above the lane's floor
                                       (`floor_q`; not only those near the best rating) the shortest expected wait leads and orders the chain
                                       (`ordering.expected_wait`: the route's p90 when it answers, the head's timeout when it fails, weighted by
                                       its failure share; p50 after it); a route under the floor never leads for its speed
    patience       seconds the lane's caller waits for one answer, when it is a person's client and shorter than a room's (None: the room's 300 s).
                   It gives the lane a clock of its own (`hurries`): the chain budget is the patience less `CLIENT_MARGIN`, the head's timeout
                   `HEAD_SHARE` of it (also the p95 a head may have), and every link the rest, so a slow head hands over to the next link in time.
                   On a lane a room runs steps on that waits for its answer it is the room client's patience, which bounds the head's first token
                   (`first_token_budget`)
    rooms          False: no room may call the lane (a room key's caller class, `agent`, is refused by `room_gate`)
    external       True: a lane an external agent's key (`workstation-key`) may call; `external_lanes` lists them
    strict_free    True: only rows whose price class is `free` stand in the lane, whatever their account (`eligibility.lane_pool`; unknown, priced and included are out), and only rows whose output limit and context window are known, the window at least the policy's `free_variant_min_context` (`capability_carry.output_limit` / `context_limit`), so a card's minimum is never 0
    prefer_vision  True: among routes equally fast, one that states image input goes first
    needs_image    True: only rows whose carried `input_modalities` include `image` stand in the lane (`eligibility.lane_pool`); a row that states none is out (fail-closed)
    category       the rating category the lane is judged on
    strict_rating  True: a route with no rating at all is never admitted
    weights        {criterion: weight} laid over the tier's `want` weights when routes are scored (a policy tier's own `weights` come after): a lane
                   ranked by its rating alone says `RATING_ONLY`, so capacity, speed, price and reliability decide nothing between two routes
                   (what must hold of a head stays the hard checks'). None: the `want` weights as they are
    apart_from     lanes whose head model (and the model that really serves them: `lane_order.apart_models`) this lane's head and first links are not, where another model rated as high (inside the band of
                   `TIE_WINDOW` points) can lead (`lane_order.keep_apart`): one model should not carry every lane on top of its own work
    client         whether a person's own tool (an IDE, a terminal agent) may call the lane, and as what (`client_view`; a client key's `models` are the lanes this is
                   not `no` for):
                     agent  an agent loop with tool calls where a person waits on every step
                     think  a hard question: a few calls, a minute may be fine
                     quick  a short chat that needs no tools
                     no     closed: a lane sized to the host's own demand, a judge, internal short-prompt work, a gated or paid lane

Variants for external agents (P3-2, P3-3), derived by `table`, never written here: for every `external` lane `<lane>-free` = the lane's shipped role with
`strict_free`, `paid: no`, `rooms: False`, `external: False` and `client: no` (a client key's `models` stay the base lanes; the workstation key reads `external`); and, only for the lanes a policy names in `paid_variants: [code, review]`, `<lane>-paid` =
the same with `paid: only`, `paid_by_design`, `rooms: False` and no client. `apart_from` names become the variant's own counterpart where that exists, never more.
A row of the same name in `ROLES` (`plan-paid`) stands as written; the policy's `roles: {<lane>-free: {disabled: true}}` removes a variant, and any other
field of such an entry is laid over the derived row. The base lanes are not touched, and a legacy key never reaches a variant (a list that does not name a
lane says nothing about it, as for `AFTER_LEGACY`). The planner gives each variant the tier of its base lane (`variant_tiers`).

The precedence, highest first: the policy's `roles:` block (`roles: {code: {floor_q: 0.3}}`), then a legacy policy key that still
names lanes (it decides its field for every lane, exactly as it did), then this table. Pure functions over plain dicts.
"""

BASE = {
    "shape": "single_shot", "steps": False, "tools": None, "few_calls": False, "paid": "no", "paid_by_design": False,
    "smart_first": False, "volume_reserve": False, "floor_q": None, "evidence": False, "head_p95_max": None, "needs_calls_per_day": None,
    "short_quota": "none", "relax_first": "speed", "rank": ("quality", "speed"), "category": "overall", "strict_rating": False, "weights": None,
    "apart_from": (), "client": "no", "patience": None, "rooms": True, "prefer_vision": False, "external": False, "strict_free": False,
    "needs_image": False, "room_roles": (),
}
# The roles of a room that may call a lane even though `rooms` is false (a lane no room routes to as a first attempt but one room role reads, e.g. the lane
# that sees images for the room that reviews a screen). Empty by default; only the operator's `roles:` block sets it, and it is published only when non-empty.
# Until the role catalogue is a document the core reads, the one role accepted is the one that needs it.
ROOM_ROLE_NAMES = ("ui-reviewer",)
# A lane judged by one rating and nothing else: the rating (of its `category`) is the whole score, every other criterion weighs nothing.
RATING_ONLY = {"rating": 1.0, "speed": 0.0, "capacity": 0.0, "price": 0.0, "reliability": 0.0}
# What a room's client waits for one attempt (the agent server's LLM `timeout`, 300 s): past it the caller has hung up, so no answer is worth more time. Also the timeout of the head row of a lane that waits (`head_timeout`).
ROOM_PATIENCE = 300.0
# The most a head's slow answer may take of a chain's clock where a room waits on every step: half of it (`latency_plan`'s 240 s budget, no timeout retry;
# `strong` once spent all of it on one head, 2026-10-13). What both `strong` and `reasoning` were held to as the `long` head bound, before it was data.
HALF_CHAIN = 120.0
LEGACY_HEAD_BOUND = {"room": None, "long": HALF_CHAIN}      # what the policy's old `roles: {lane: {head_bound: ...}}` meant, now `head_p95_max`

_LOOP = {"shape": "loop", "steps": True, "tools": True, "smart_first": True}
_ONE_CALL = {"shape": "decisive", "tools": False, "few_calls": True, "paid": "tail", "smart_first": True}
# A lane whose few calls must be right (owner, 2026-10-22: "it is a planner, speed is not critical"): judged on the answer, so a slow route may lead it.
_THINKS = {"head_p95_max": ROOM_PATIENCE}
# A lane a room runs steps on and waits for (measured, 7 days: `strong` 877 calls a day over 91 rooms, `reasoning` 205 a day): a slow head is a slow room, so it
# keeps the half-chain bound, and the room bar of a head's daily allowance, until the lane's work is the few calls of a planner.
_ROOM_WAITS = {"head_p95_max": HALF_CHAIN}

# The shipped default. Owner rules (2026-10-07, 2026-10-11): `code` may be weaker but not slow - the fastest route within the margin
# of the best rating leads it, and it gives up quality first; `review` and `reasoning` must be smart and may be slow.
# `review` (owner, 2026-10-21): a review is judged by the reviewer's `overall` rating against the author's, so the lane is ranked by that rating alone
# (`weights`) and its head and first links are not the model that heads `strong` where another model rated as high can lead (`apart_from`).
# `strong` is the rung a room on `code` escalates to, so its head and first links are not the model that heads or really serves `code` where another model
# rated as high can lead (`apart_from`): a room escalated to the model it failed with has not escalated (measured 2026-10-03: strong repeated the room's model).
# Owner, 2026-10-22: a model that is slow or has a small daily allowance is not weak - for a planner, a reviewer or any lane that needs reasoning that is fine.
# So a lane of few calls that must be right carries `_THINKS` (no 60 s head bound), a need read from what it is really asked for (`demand`) rather than the
# room bar, and, where it makes calls a day rather than a room's hundreds (`plan`, `review`), lets a short allowance lead it and hand it on when it is spent
# (`short_quota: head`). A lane a room runs steps on (`code`, `strong`, `reasoning`) is judged on its volume and its clock as before.
# `client` (design 2026-10-22, "client access belongs to the core"): a person's tool may call the lanes of a room's own agent loop and the short ones, and no lane
# whose head is sized to the host's demand (`plan`, `review`), no judge, no internal work (`bulk`, `condense`), and none that is gated or paid by design.
ROLES = {
    "code": dict(_LOOP, paid="tail", volume_reserve=True, floor_q=0.25, evidence=True, relax_first="quality",
                 rank=("speed", "quality"), category="coding", client="agent", external=True),
    "plan": {**_LOOP, **_THINKS, "paid": "any", "category": "reasoning", "needs_calls_per_day": "demand", "short_quota": "head", "external": True},
    "review": {**_LOOP, **_THINKS, "paid": "tail", "volume_reserve": True, "floor_q": 0.5, "category": "overall", "weights": RATING_ONLY,
               "apart_from": ("strong",), "needs_calls_per_day": "demand", "short_quota": "head", "external": True},
    "reasoning": {**_LOOP, **_ROOM_WAITS, "paid": "tail", "volume_reserve": True, "floor_q": 0.5, "client": "think", "external": True},
    "strong": {**_LOOP, **_ROOM_WAITS, "category": "agentic", "client": "agent", "apart_from": ("code",), "external": True},
    "plan-paid": {**_THINKS, "shape": "decisive", "steps": True, "paid": "any", "paid_by_design": True},
    "last-chance": {"shape": "decisive", "steps": True, "paid": "any", "paid_by_design": True},
    # `lead`'s marked providers come first in the owner's order, their priced rows too while the account's paid switch is on (`modelplan.marked.plan_lead`):
    # a priced row may lead it, as the presiding reviewer the orchestrator asks.
    "lead": {**_THINKS, "shape": "decisive", "paid": "any"},
    "review-static": {**_ONE_CALL, **_THINKS, "category": "coding"},
    "arbiter": {**_ONE_CALL, **_THINKS, "category": "reasoning", "strict_rating": True},
    "fast": {"client": "quick", "external": True},
    "bulk": {"external": True},
    "condense": {},
    # Owner, 2026-10-25: a person's own tool (an IDE agent, a browser assistant with a 60 s client timeout) needs a FAST lane that rooms do not share.
    # Measured that day: `strong`'s head answered 1,724 calls at 44.7 s on average, 55 of them timed out at 120 s; `code` mixed 3.4 s and 36 s heads.
    # An agent loop with tool calls (`tools`), judged on the agentic rating with a floor at the median of the routes that pass the hard checks, led and
    # ordered by the measured wait above that floor (`rank`), on a clock that fits the client (`patience`), sized to what it is asked for (`demand`),
    # free only (`paid: no`: a person's tool spends no money by default), never called by a room (`rooms`). The median, not `code`'s lower quartile:
    # the agentic ratings of tool-calling routes are two clusters (measured that day on one gateway, 50 routes: 21 under 34, 29 from 47 up), and the
    # lower quartile (16.2) sat inside the low one, while the median (50.8) is the foot of the high one. Its call is not a room's conversation, so it
    # is not a room lane (`steps`: False, the lane's request size is the policy's `min_context`, not the room window).
    "interactive": {"shape": "loop", "steps": False, "tools": True, "floor_q": 0.5, "category": "agentic", "rank": ("latency", "floor"),
                    "needs_calls_per_day": "demand", "patience": 60.0, "rooms": False, "prefer_vision": True, "client": "agent"},
    # Opt-in: the lane exists only where the operator writes `tiers: vision` (a role row alone makes no group). A loop lane with tool calls whose pool is only the rows
    # that state image input (`needs_image`); no room calls it (`rooms`), no person's client key (`client`); an external agent's key may (`external`: `vision-free` derives).
    "vision": {**_LOOP, "paid": "tail", "rooms": False, "client": "no", "external": True, "prefer_vision": True, "needs_image": True},
}
# Roles added after the legacy policy keys stopped being written (`require_tool_calls`, `smart_first_tiers`, `paid_tiers`, ...): a legacy list that
# does not name such a lane was not written about it, so it decides nothing for it (a host whose policy still holds `require_tool_calls: [code, ...]`
# would otherwise read "no tool rule" for a lane that needs tool calls). Every other lane keeps the legacy reading exactly as before.
AFTER_LEGACY = frozenset({"interactive", "vision"})

SHAPES = ("loop", "decisive", "single_shot")
PAID = ("any", "tail", "no", "only")
SHORT_QUOTA = ("none", "link", "head")
RANKS = (("quality", "speed"), ("speed", "quality"), ("latency", "floor"))
CLIENTS = ("agent", "think", "quick", "no")
FIELDS = tuple(BASE)


def _names(raw):
    """The lane names a legacy list holds (a list of strings; anything else holds none)."""
    return {str(n) for n in raw} if isinstance(raw, (list, tuple, set)) else set()


def _legacy(pol):
    """`{field: rule}` for the legacy policy keys this policy still holds. A rule is a function of a lane's name and its value so far."""
    pol = pol if isinstance(pol, dict) else {}
    rules = {}
    if "require_tool_calls" in pol:
        named = _names(pol.get("require_tool_calls"))
        # a lane the list names must call tools; one it does not name has no tool rule - except a lane where tools are optional
        rules["tools"] = lambda lane, have: True if lane in named else (False if have is False else None)
    if "smart_first_tiers" in pol:
        named_smart = _names(pol.get("smart_first_tiers"))
        rules["smart_first"] = lambda lane, have: lane in named_smart
    reserve = pol.get("volume_reserve")
    if isinstance(reserve, dict) and "tiers" in reserve:
        named_reserve = _names(reserve.get("tiers"))
        rules["volume_reserve"] = lambda lane, have: lane in named_reserve
    if "paid_tiers" in pol or "paid_fallback_only" in pol:
        tiers, tail = _names(pol.get("paid_tiers")), _names(pol.get("paid_fallback_only"))
        open_all = "paid_tiers" not in pol or not tiers          # an empty (or absent) `paid_tiers` restricted no lane

        def paid(lane, have):
            if lane in tail:
                return "tail"
            if open_all or lane in tiers:
                return "any"
            # A lane paid by design, and a lane whose priced rows the owner's own marks place (`lead`: the `lanes:` setting `strong_last`,
            # `modelplan.marked.plan_lead`), were never the lists' to restrict: neither names them, and their role stands.
            return "any" if have == "any" else "no"
        rules["paid"] = paid
    return rules


def _count(value):
    """True for a number of zero or more (a bool is not one)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _valid(field, value):
    """True when `value` is something `field` can hold (a policy typo is ignored, never a crash or a silent new meaning)."""
    if field == "shape":
        return value in SHAPES
    if field == "paid":
        return value in PAID
    if field == "rank":
        return isinstance(value, (list, tuple)) and tuple(value) in RANKS
    if field == "short_quota":
        return value in SHORT_QUOTA
    if field == "client":
        return value in CLIENTS
    if field == "needs_calls_per_day":
        return value is None or value in ("room", "demand") or _count(value)
    if field == "head_p95_max":
        return value is None or _count(value)
    if field == "patience":
        return value is None or (_count(value) and value > CLIENT_MARGIN + MIN_LINK)
    if field == "relax_first":
        return value in ("speed", "quality")
    if field == "tools":
        return value in (True, False, None)
    if field == "floor_q":
        return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1)
    if field == "category":
        return isinstance(value, str) and bool(value)
    if field == "weights":
        return value is None or (isinstance(value, dict) and all(isinstance(k, str) and isinstance(w, (int, float)) and not isinstance(w, bool) and w >= 0
                                                                 for k, w in value.items()))
    if field == "apart_from":
        return isinstance(value, (list, tuple)) and all(isinstance(n, str) and n for n in value)
    if field == "room_roles":
        return isinstance(value, (list, tuple)) and all(n in ROOM_ROLE_NAMES for n in value)
    return isinstance(value, bool)


def own_roles(pol):
    """The policy's `roles:` block, `{lane: {field: value}}` with only the fields it may set ({} when absent or not a mapping)."""
    raw = pol.get("roles") if isinstance(pol, dict) else None
    out = {}
    for lane, spec in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(spec, dict):
            out[str(lane)] = {k: (tuple(v) if k in ("rank", "apart_from", "room_roles") else v) for k, v in spec.items() if k in BASE and _valid(k, v)}
            old = spec.get("head_bound")                         # the policy's old field (`room` | `long`): honoured as `head_p95_max` unless that is stated
            if old in LEGACY_HEAD_BOUND and "head_p95_max" not in out[str(lane)]:
                out[str(lane)]["head_p95_max"] = LEGACY_HEAD_BOUND[old]
    return out


def room_roles_refused(pol):
    """`{lane: reason}` for every policy `roles:` entry whose `room_roles` is not a list of known room roles: `own_roles` drops the value, this says why."""
    raw = pol.get("roles") if isinstance(pol, dict) else None
    out = {}
    for lane, spec in (raw.items() if isinstance(raw, dict) else ()):
        value = spec.get("room_roles") if isinstance(spec, dict) and "room_roles" in spec else ()
        if _valid("room_roles", value):
            continue
        names = [n for n in value if n not in ROOM_ROLE_NAMES] if isinstance(value, (list, tuple)) else [value]
        out[str(lane)] = "lane %s: room_roles names %s, not a known room role (known: %s); the field is ignored" % (
            lane, ", ".join(repr(n) for n in names), ", ".join(ROOM_ROLE_NAMES))
    return out


# ---- variants for external agents: `<lane>-free` and (opt-in) `<lane>-paid`, derived from the shipped role of an `external` lane -------------------------------
FREE_SUFFIX, PAID_SUFFIX = "-free", "-paid"


def _disabled(pol):
    """The lane names the policy switches off with `roles: {<lane>: {disabled: true}}` (the one opt-out of a derived variant)."""
    raw = pol.get("roles") if isinstance(pol, dict) else None
    return {str(lane) for lane, spec in (raw.items() if isinstance(raw, dict) else ()) if isinstance(spec, dict) and spec.get("disabled") is True}


def _base_roles(pol=None):
    """`{lane: fields}` of the lanes a variant may come from: the shipped `ROLES` and the policy's own lanes (`roles:`), the legacy keys NOT applied (a legacy list
    says nothing about a variant), whose `external` flag is on. A name that is itself a variant's is never a base."""
    own = own_roles(pol)
    out = {}
    for lane in list(ROLES) + sorted(set(own) - set(ROLES)):
        if lane.endswith((FREE_SUFFIX, PAID_SUFFIX)) and lane not in ROLES:
            continue
        spec = dict(BASE, **(ROLES.get(lane) or {}))
        spec.update(own.get(lane) or {})
        if spec["external"]:
            out[lane] = spec
    return out


def paid_variant_lanes(pol=None):
    """The lanes the policy's `paid_variants` names (a list of lane names; anything else names none): the ones that get a `-paid` variant."""
    raw = pol.get("paid_variants") if isinstance(pol, dict) else None
    return [n for n in (raw if isinstance(raw, (list, tuple)) else ()) if isinstance(n, str) and n]


def _variants(pol=None):
    """`{name: fields}` of the variants derived under `pol`, in the order of their base lanes: `<lane>-free` for every external lane, `<lane>-paid` for the ones
    `paid_variants` names. Not a lane of `ROLES` (an explicit row stands as written), not one the policy disables. The fields are the base lane's own role
    (shipped table and `roles:` only) with what makes a variant; `apart_from` is translated to the variants' own names where they exist."""
    base, off = _base_roles(pol), _disabled(pol)
    paid_for = set(paid_variant_lanes(pol))
    free = {lane + FREE_SUFFIX for lane in base if lane + FREE_SUFFIX not in ROLES and lane + FREE_SUFFIX not in off}
    paid = {lane + PAID_SUFFIX for lane in base if lane in paid_for and lane + PAID_SUFFIX not in ROLES and lane + PAID_SUFFIX not in off}
    out = {}
    for lane, spec in base.items():
        for suffix, names, mark in ((FREE_SUFFIX, free, {"strict_free": True, "paid": "no", "client": "no"}),
                                    (PAID_SUFFIX, paid, {"paid": "only", "paid_by_design": True, "client": "no"})):
            if lane + suffix not in names:
                continue
            row = dict(spec, rooms=False, external=False, **mark)
            row["apart_from"] = tuple(n + suffix if n + suffix in names else n for n in spec["apart_from"])
            out[lane + suffix] = row
    return out


def paid_variant_names(pol=None):
    """The `-paid` variants the policy opted in (`paid_variants`), in `table` order: the lanes only a paid client key may call (`paid_variant_gate`).
    Read from the role table (`paid: only` on a derived variant), never from a list of names."""
    variants = _variants(pol)
    tab = table(pol)
    return [lane for lane in tab if lane in variants and lane.endswith(PAID_SUFFIX) and tab[lane].get("paid") == "only"]


def is_variant(lane, pol=None):
    """True for a lane the table derives (`<lane>-free`, `<lane>-paid`) rather than holds: it takes no legacy key, and the planner gives it its base lane's tier."""
    return str(lane) in _variants(pol)


def _stem(lane):
    """The lane a variant name is made from (`code` of `code-free`)."""
    return lane[:-len(FREE_SUFFIX)] if lane.endswith(FREE_SUFFIX) else lane[:-len(PAID_SUFFIX)]


def variant_base(lane, pol=None):
    """The base lane of a derived variant, else None."""
    lane = str(lane)
    return _stem(lane) if lane in _variants(pol) else None


def variant_tiers(pol, tiers):
    """Give every derived variant the tier of its base lane (a copy: `want`, `request_tokens`, `min_quality`, ...) in `tiers`, unless the policy wrote a tier of its
    own for it or its base has none. The ONE place a variant becomes a lane of the plan (the planner's `load_policy` and the default lanes read tiers through it).
    Returns the names added."""
    import copy
    added = []
    for name in _variants(pol):
        base = _stem(name)
        if name not in tiers and isinstance(tiers.get(base), dict):
            tiers[name] = copy.deepcopy(tiers[base])
            added.append(name)
    return added


def role_of(lane, pol=None):
    """The fields of role `lane` under policy `pol`: `BASE`, the shipped `ROLES` entry, a legacy policy key, the policy's `roles:` entry. A derived variant:
    its base lane's shipped role with what makes it a variant, no legacy key, then the policy's `roles:` entry."""
    lane = str(lane or "")
    derived = _variants(pol).get(lane) if lane not in ROLES and lane.endswith((FREE_SUFFIX, PAID_SUFFIX)) else None
    if derived is not None:
        out = dict(derived)
        out.update(own_roles(pol).get(lane) or {})
        return out
    out = dict(BASE)
    out.update(ROLES.get(lane) or {})
    for field, rule in (_legacy(pol).items() if lane not in AFTER_LEGACY else ()):
        out[field] = rule(lane, out[field])
    out.update(own_roles(pol).get(lane) or {})
    return out


def external_lanes(pol=None):
    """The lanes an external agent's key may call (role `external`), in `table` order: the base lanes only, never a derived variant (`<lane>-free` is theirs).
    Whatever a policy's `roles:` says, a gated or paid lane is never external: the pools `presiding`, `last_resort`, `paid_rung` and `paid_by_design`."""
    variants = _variants(pol)
    tab = table(pol)
    held = {lane for name in ("presiding", "last_resort", "paid_rung", "paid_by_design") for lane in pools(pol).get(name, [])}
    return [lane for lane, spec in tab.items() if spec["external"] and lane not in variants and lane not in held]


def table(pol=None):
    """`{lane: fields}` for every lane the table, the policy's `roles:` or a legacy key names: the shipped roles in their order, the derived variants, then the
    others sorted (the order a caller walks lanes in, so a config it writes keeps its order)."""
    variants = _variants(pol)
    extra = set(own_roles(pol)) - set(variants) - _disabled(pol)
    pol_d = pol if isinstance(pol, dict) else {}
    for key in ("require_tool_calls", "smart_first_tiers", "paid_tiers", "paid_fallback_only"):
        extra |= _names(pol_d.get(key))
    if isinstance(pol_d.get("volume_reserve"), dict):
        extra |= _names(pol_d["volume_reserve"].get("tiers"))
    return {lane: role_of(lane, pol) for lane in list(ROLES) + list(variants) + sorted(extra - set(ROLES))}


def lanes_where(pol, field, value=True):
    """The lanes whose `field` equals `value`, in `table` order."""
    return [lane for lane, spec in table(pol).items() if spec.get(field) == value]


def room_may_run(spec):
    """True for a role a room may call (`rooms` not refused): the one rule that keeps a person's lane (`interactive`) out of what a room's statistics count."""
    return spec.get("rooms") is not False


def loop_lanes(pol=None):
    """The lanes of a room's own agent loop: shape `loop` and `room_may_run`. A loop lane a person's tool uses (`interactive`) is not among them."""
    return [lane for lane, spec in table(pol).items() if spec.get("shape") == "loop" and room_may_run(spec)]


# The clock of a lane that waits for its answer (`head_p95_max` over the link timeout): the head's row is given the bound as its timeout, and the chain
# a budget for the head and one more link, so the bound the planner picks heads by is a bound the gateway holds them to (a head the planner admits at p95
# 250 s and the gateway cuts at 120 s would burn 120 s and fall to the next link on every slow call).
LINK_SECONDS = 120.0          # an agent-lane link's timeout (`modelplan.settings.LINK_TIMEOUT_SECONDS`)
CHAIN_MARGIN = 30.0           # the answer's way back and the proxy's own work, as in `chain_deadline` (the room's patience minus margins)


# The clock of a lane a person's client waits on (`patience` under the room's): the client hangs up at its patience, so the chain must end before it
# with an answer on its way back. Measured 2026-10-25: a browser assistant with a 60 s client timeout on `strong` (head p50 over 40 s, timeouts at 120 s
# then a 37 s fallback) got nothing back on its slow calls at all.
CHAIN_SECONDS = 240.0         # the gateway's own budget for a request (`chain_deadline.CHAIN_SECONDS`): a lane whose budget is under it hurries
CLIENT_MARGIN = 10.0          # the answer's way back and the proxy's own work before the first link, on a lane a person waits on
HEAD_SHARE = 0.5              # the share of a chain's clock its head may take (`latency_plan.HEAD_SHARE`): the rest is the next link's turn
MIN_LINK = 20.0               # the seconds a new link needs to be opened at all (`chain_deadline.MIN_LINK_SECONDS`)


# A bound of exactly one link's turn (`HALF_CHAIN`: `strong`, `reasoning`) is a clock too. The row's 120 s `timeout` is a per-read timeout, so it never
# cut a streamed head that thinks (`stream_deadline`'s docstring), and `stream_deadline` holds a head to its row only on a lane with a clock of its own.
# Measured 2026-10-31 on one gateway, 7 days: the head of `strong` answered 500 of its 3,989 calls after 120 s (p90 138 s; p90 275 s in the 6 h the rooms
# were slowest) while the lane picks heads by a 120 s p95; with no cut a silent head took the whole 240 s chain and left its links nothing.
def waits(spec):
    """True for a role whose head bound is a finite number of seconds at or over the link timeout: its lane has a clock of its own."""
    bound = spec.get("head_p95_max")
    return isinstance(bound, (int, float)) and not isinstance(bound, bool) and LINK_SECONDS <= bound < float("inf")


def hurries(spec):
    """True for a role whose caller's `patience` leaves its chain less than the gateway's own budget: its lane has a clock of its own, a short one."""
    patience = spec.get("patience")
    return _count(patience) and patience > CLIENT_MARGIN + MIN_LINK and patience - CLIENT_MARGIN < CHAIN_SECONDS


def room_runs(spec):
    """True for a role a room runs its steps on (shape `loop`, a room's conversation, rooms not refused): its caller is a room's client."""
    return spec.get("shape") == "loop" and bool(spec.get("steps")) and spec.get("rooms") is not False


# The first token of the head of a lane that waits for its answer AND that a room runs steps on (`plan`, `review`, and at its own 120 s bound
# `strong` and `reasoning`: the cut is the lower of the bound and this budget, `head_timeout`). The room's client hangs up at its
# patience (`patience`, else ROOM_PATIENCE) whatever the lane's bound, so a head with no first token by then hands the step to nobody. Measured 2026-10-26
# on one gateway: the head of `review` gave its first token at p50 197 s and p90 253 s (217 of its 271 answers in 7 days after 150 s; every other head of
# `plan` and `review` at p90 60 s or less), and with its row's timeout at 300 s a slower call fell to the next link at 300 s - the moment the room hung
# up: 363 calls in a day ended as a 0-token "success" of that link and the rooms on the lane stalled. So the head's row timeout - the wait for the first
# byte, and what `stream_deadline` holds a streamed head of a lane with a clock of its own to - leaves the next link its turn inside that patience: the
# patience less the margin and one link (150 s). The bound heads are picked by (`head_p95_max`, a whole answer's p95) stays: a head that has started
# answering is never cut, and may stream a long answer.
def first_token_budget(spec):
    """Seconds the head of a lane a room runs steps on may wait for its first token so the next link can still answer inside the room's patience, else
    None (no room's client waits on the lane)."""
    if not room_runs(spec):
        return None
    patience = spec.get("patience") if _count(spec.get("patience")) else ROOM_PATIENCE
    return max(MIN_LINK, float(patience) - CHAIN_MARGIN - LINK_SECONDS)


def chain_budget(spec):
    """The wall clock of one request on a lane with a clock of its own, else None: the gateway's own budget (`chain_deadline.CHAIN_SECONDS`) stands.
    A lane that hurries: its caller's patience less `CLIENT_MARGIN`. A lane that waits: its head's timeout, one link at the usual timeout and the margin."""
    if hurries(spec):
        return float(spec["patience"]) - CLIENT_MARGIN
    return head_timeout(spec) + LINK_SECONDS + CHAIN_MARGIN if waits(spec) else None


def head_timeout(spec):
    """The `timeout` of the head row of a lane with a clock of its own, else None: the usual link timeout stands. A lane that hurries: `HEAD_SHARE` of
    its chain budget (60 s of patience: a 50 s chain, the head cut at 25 s and the next link given the other 25 s). A lane that waits: its `head_p95_max`,
    and no more than the first-token budget where a room runs steps on it (`first_token_budget`: 150 s; `strong` at its 120 s bound, a 270 s chain)."""
    if hurries(spec):
        return round(HEAD_SHARE * chain_budget(spec), 1)
    if not waits(spec):
        return None
    first = first_token_budget(spec)
    return min(float(spec["head_p95_max"]), first) if first is not None else float(spec["head_p95_max"])


def link_timeout(spec):
    """The `timeout` of a row behind the head of a lane that hurries (what is left of its chain budget after the head's turn), else None: the usual
    link timeout stands (the gateway caps every attempt at what is left of the chain anyway, `chain_deadline`)."""
    return round(chain_budget(spec) - head_timeout(spec), 1) if hurries(spec) else None


# ---- what a person's tool may call: published as guard.json `lane_roles` and read by the gateway's key tools (a client key's `models`) ----------------------------------
CLIENT_WHY = {"agent": "an agent loop with tool calls: a person waits on every step",
              "think": "a hard question: a few calls, a minute may be fine",
              "quick": "a short chat that needs no tools"}


def client_why(spec):
    """The sentence that says why a role is, or is not, open to a client, from the role's own fields (never from its name)."""
    if spec["client"] in CLIENT_WHY:
        return CLIENT_WHY[spec["client"]] + ("; its chain ends inside the client's %g s" % spec["patience"]
                                             if hurries(spec) else "")
    if spec["paid_by_design"]:
        return "closed: gated or paid by design"
    if spec["needs_calls_per_day"] == "demand":
        return "closed: its head is sized to the host's own measured demand, not to a person's"
    if spec["shape"] == "decisive":
        return "closed: a decisive lane, a few calls that decide something"
    return "closed: internal short-prompt work"


def client_view(pol=None):
    """`{lane: {"client", "shape", "tools", "category", "why", "patience", "rooms", "paid", "paid_by_design", "steps", "few_calls", "pools"}}` for every
    lane of `table(pol)`: the document the planner publishes (guard.json `lane_roles.lanes`), so a key tool reads which lanes a client may call and why,
    and the orchestrator what a lane is for, instead of holding a list of its own."""
    out, member = {}, _membership(pol)
    for lane, spec in table(pol).items():
        out[lane] = {"client": spec["client"], "shape": spec["shape"], "tools": spec["tools"], "category": spec["category"], "why": client_why(spec),
                     "patience": spec["patience"], "rooms": spec["rooms"], "paid": spec["paid"], "paid_by_design": spec["paid_by_design"],
                     "steps": spec["steps"], "few_calls": spec["few_calls"], "pools": member.get(lane, [])}
        if spec.get("room_roles"):                          # additive: only a lane the operator opened to a room role carries the key
            out[lane]["room_roles"] = list(spec["room_roles"])
    return out


def client_lanes(pol=None):
    """The lanes a client may call, in `table` order: the names a client key's `models` hold."""
    return [lane for lane, spec in table(pol).items() if spec["client"] != "no"]


# ---- what a lane is FOR to the caller that picks one: published as guard.json `lane_roles.pools`, read by the orchestrator instead of its own lists ----------------
# A purpose no role field decides is named here, once, in the order a caller takes the lanes in (the first is the one it takes when it takes one).
# Owner, 2026-11-11: the orchestrator held seven copies of these (its peer lanes, review pools, the panel's main lanes, the ladder's rungs); they read this now.
POOLS = {
    "work": ("reasoning", "code", "plan", "review"),         # a room works a task on it and is moved between them sideways, never onto a rung
    "start": ("code",),                                      # where a room starts when nothing routed it elsewhere
    "escalation": ("strong",),                               # the rung a room on a work lane escalates to (the automatic ladder's one step up)
    "resolver": ("reasoning",),                              # where a merge-conflict resolver proposes its patch: a reasoning lane, not the cheapest
    "presiding": ("lead",),                                  # the strong single-shot lane a split, a scout and a presiding review ask
    "review": ("lead", "strong", "reasoning", "review", "plan", "code", "review-static"),   # every lane a review may run on, preferred first
    "static_review": ("review-static", "review", "reasoning"),                             # a review round's rotation: the one-completion reviewer first
    "paid_rung": ("plan-paid",),                             # the paid planning rung an owner's switch puts a room on
    "last_resort": ("last-chance",),                         # the pay-as-you-go queue: reached only by an explicit switch, never by the automatic ladder
}


def pools(pol=None):
    """`{pool: [lane, ...]}`: the `POOLS` of lanes `table(pol)` holds, in their own order, and the pools the role fields decide, in `table` order -
    `agent_review` (the review lanes a room runs steps on: `room_runs`), `loop` (`loop_lanes`), `client` (`client_lanes`), `paid` (a priced row may
    stand: `paid` is not `no`) and `paid_by_design`. The document the planner publishes as guard.json `lane_roles.pools`."""
    tab = table(pol)
    out = {name: [lane for lane in lanes if lane in tab] for name, lanes in POOLS.items()}
    out["agent_review"] = [lane for lane in out["review"] if room_runs(tab[lane])]
    out["loop"] = loop_lanes(pol)
    out["client"] = [lane for lane, spec in tab.items() if spec["client"] != "no"]
    out["paid"] = [lane for lane, spec in tab.items() if spec["paid"] != "no"]
    out["paid_by_design"] = [lane for lane, spec in tab.items() if spec["paid_by_design"]]
    return out


def _membership(pol=None):
    """`{lane: [pool, ...]}`: the pools each lane is in (`pools`), in `pools` order."""
    out = {}
    for name, lanes in pools(pol).items():
        for lane in lanes:
            out.setdefault(lane, []).append(name)
    return out
