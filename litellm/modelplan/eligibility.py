"""`modelplan.eligibility` - whether a model may stand in a lane at all: `eligible`, `denied`, `capability_barred`, `unfit_reason`, modality and request-size predicates,
`why_not_in_lane`, `absent_providers`. Level 4: it may import levels 0-3 (`settings`, `state`, `stores`, `quota`, `evidence`, `rows`, `limits`, `scoring`, `local`, `report`) and no module of its own level.
"""

import capability_carry
import lane_policy
import provider_map

from modelplan import evidence as _evidence
from modelplan import limits as _limits
from modelplan import local as _local
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def wrong_modality(item, tier_name):
    """True for routes whose name marks a different modality than «text plus tool calls».

    `gemini-3.1-flash-lite-image` inherits its text sibling's rating and led `reasoning` for one planning run. A tier where
    every step is a tool call has no use for an image variant, and the suffix says so before any request is spent on it.
    """
    spec = _scoring.role(tier_name)
    if not spec["steps"] and spec["tools"] is not True and tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        return False
    name = str(item.get("id") or "").lower()
    marks = [mark for mark in _settings.OTHER_MODALITY if not (mark == "-vision" and spec["prefer_vision"])]     # a lane that prefers image input takes a vision chat model
    return any(name.endswith(mark) or (mark + ":") in name or (mark + "-") in name for mark in marks)


def states_image_input(item):
    """True only when the row's carried `input_modalities` (a list, `capability_carry`) include `image`. A row that states none, or a malformed value, is False: fail-closed."""
    found = item.get("input_modalities")
    return isinstance(found, (list, tuple)) and "image" in {str(x).lower() for x in found}


def lacks_image_input(item, tier_name, pol=None):
    """True when lane `tier_name` needs image input (role `needs_image`) and the row does not state it."""
    return bool(_scoring.role(tier_name, pol).get("needs_image")) and not states_image_input(item)


def is_fim_only(item):
    """True for a completion-only fill-in-the-middle model, by the name it is catalogued under."""
    return bool(_settings.FIM_MARK_RE.search(str(item.get("id") or "")))


def denied(item, tier_name, pol):
    """Why this model must not be used, if we have already learned that. Empty string means allowed."""
    # A provider may list models it does not serve: NIM returns 404 "Function '<uuid>' not found" for
    # 35 of 51 checked. `nim-triage` records that, and the planner must not propose what does not exist.
    if _evidence.big_for(item).get("unavailable"):
        return "the provider does not serve this model (measured by triage)"
    code, why = _evidence.probe_verdict(item)
    if code and (_evidence.health_record(item).get("ok_24h") or 0) > 0:
        # Traffic outranks a probe. `nemotron-3-super` answered 916 requests today and its probe says 404;
        # believing the probe took the fleet's most productive route out of every lane and left one usable
        # lane at 40 seconds. A probe speaks only where the log is silent.
        code = ""
    if code:
        # Measured, not inferred: this route was asked and refused for a reason it cannot recover from.
        # 69 of 130 probe entries are failures and none of them reached this function until now - which is
        # how a provider answering `402 Payment required` was proposed as the head of three agent lanes.
        return "the last probe was refused: HTTP %s - %s" % (code, why)
    if wrong_modality(item, tier_name):
        return "another modality by the route's name — an agentic tier needs text and tool calls"
    if lacks_image_input(item, tier_name, pol):
        return "the lane needs image input and this model's catalogue row does not state it (unknown modalities are refused)"
    if is_fim_only(item):
        return ("a FIM-only completion model — no lane this file plans is a chat lane it can hold; "
                "the snippet/FIM lane is hand-written in config.yaml, never generated here")
    barred = capability_barred(item, tier_name, pol)
    if barred:
        return barred
    return next(iter(deny_reasons(item, tier_name, pol)), "")


def deny_reasons(item, tier_name, pol):
    """Every reason a `deny:` entry gives for this model on this lane, in policy order (`denied` returns the first)."""
    out = []
    for pattern, rule in (pol.get("deny") or {}).items():
        # Every name a pattern could have been written with: the catalogue id, the bare model, and the
        # routed name the guards write. One name was why nine of these rules bound to nothing.
        # (`lane_policy.deny_matches`: exact for a tool-written entry, substring for the owner's.)
        if not lane_policy.deny_matches(pattern, rule, _limits.deny_names(item)):
            continue
        if isinstance(rule, str):
            out.append(rule)
            continue
        # A deny may name the routes it applies to. Without this, one slow provider bans a model
        # everywhere: glm-5.2 was banned for 25-130 s answers on NIM while the same model answers in
        # ~6 s through the subscription, which is where it is now the primary agent tier.
        routes = rule.get("providers")
        if routes and item.get("provider") not in routes:
            continue
        where = rule.get("tiers")
        if not where or tier_name in where:
            out.append(rule.get("reason") or "forbidden by the policy")
    return out


def spent_only(item, tier_name, pol):
    """True when the model's allowance is used up (its account's quota window, `_spent`, or a `daily limit` deny) and that
    is the ONLY thing barring it from the lane. A clock lifts such a bar. Any other reason - another deny entry, a refused
    probe, a capability or modality failure - is a fact about the model, and the allowance being spent does not hide it."""
    first = denied(item, tier_name, pol)
    if first:
        return lane_policy.is_daily_limit(first) and all(lane_policy.is_daily_limit(r) for r in deny_reasons(item, tier_name, pol))
    return bool(item.get("_spent"))


def over_request_cap(item, tier, pol):
    """True when the provider's free tier will not accept a request of this size.

    Groq advertises 131k of context and returns 413 at 13 thousand tokens: a tier limit, not a model one.
    Unaccounted for, the model looks usable for every tier and fails at every step.
    """
    # The cap can belong to a model as well as a service: at Google, Gemini holds 30k while Gemma returns
    # a quota 429 at eight thousand words. The first matching substring wins, as in model_capacity.
    # Both namespaces apply and the tighter one wins. Returning on the first `model_request_cap`
    # hit meant a pattern written for Google's Gemma (6,000) shadowed Cerebras's provider cap
    # (2,000) and left `cerebras/gemma-4-31b` at `fast-fb4`, where it answers 402.
    caps = []
    for pattern, value in (pol.get("model_request_cap") or {}).items():
        if any(pattern in name for name in _limits.deny_names(item)):
            caps.append(int(value))
    # provider-limits >>
    hit = _limits.model_limit(pol, {item.get("provider")}, item.get("id"))
    if hit and hit[2].get("request_cap"):
        caps.append(int(hit[2]["request_cap"]))
    # << provider-limits
    provider_cap = (pol.get("provider_request_cap") or {}).get(item.get("provider"))
    if provider_cap:
        caps.append(int(provider_cap))
    if not caps:
        return False
    return _limits.request_tokens_for(tier, pol) > min(caps)


def size_evidence_applies(tier, pol):
    """Whether the 30k measurement applies to this tier.

    The size benchmark asks a model about ~30 thousand tokens of text. For a tier whose requests are
    small it has no force: Groq returns 413 at 30k and works beautifully at 4k, and it is the fastest route we have.
    """
    return _limits.request_tokens_for(tier, pol) >= 20000


def tools_direct_shown(item):
    """True when the provider's own endpoint answered the bench's tool call for this route and the gateway has no verdict of its own.

    A route that is in no deployment cannot be asked through the gateway (`unrouted`), so `tools_ok` can never be written for it and the
    bench's only answer is `tools_ok_direct`. Measured on one gateway: three routes of one provider held a direct 3/3 and the lead lane
    still said "no measured or declared tool calls" for them, because only the gateway's verdict was read. A direct `False` bars nothing
    here (the gateway's `False` does, in `capability_barred`): only a call that came back admits."""
    big = _evidence.big_for(item)
    return big.get("tools_ok") is None and big.get("tools_ok_direct") is True


def tools_shown(item):
    """True when something shows the model calls tools: the provider's own claim (`tool_call` True), a confirming probe
    (`_tools_confirmed`), the bench's measurement through the gateway (`tools_ok` True), or - for a route that has no gateway verdict, since a route in no
    deployment cannot be asked through the gateway - its call at the provider's own endpoint (`tools_ok_direct` True)."""
    return bool(item.get("tool_call") is True or item.get("_tools_confirmed") or item.get("tools_ok") is True
                or _evidence.big_for(item).get("tools_ok") is True or tools_direct_shown(item))


def eligible(item, tier, pol, tier_name="", spent_ok=False, rest_ok=False):
    """`spent_ok` lets a spent allowance (`spent_only`) pass the deny check, `rest_ok` a rest too short to act on
    (`stability.rest_is_short`); every other condition still applies."""
    reason = denied(item, tier_name, pol)
    if reason and not (spent_ok and lane_policy.is_daily_limit(reason)):
        item["denied_reason"] = reason
        return False
    # A lane may keep whole providers out (`tiers.<lane>.exclude_providers`).
    # `strong` uses it for cloudflare (owner rule) and the opencode-go subscription (16-27 requests a day
    # belong to `plan-paid` only; the flat-rate rule does not make it free for a lane that is not paid).
    if item.get("provider") in set((tier or {}).get("exclude_providers") or ()):
        item["denied_reason"] = "this lane excludes the %s provider by policy" % item.get("provider")
        return False
    # A deployment can only be as real as its key. Writing one whose `os.environ/` name is in no
    # environment buys a 500 and the fallback's latency every time the router picks it.
    absent = _stores.missing_key_for_provider(item.get("provider"))
    if absent:
        item["denied_reason"] = ("the key it reads, %s, is not in %s - no request to it can succeed"
                                 % (absent, _settings.ENV_FILE))
        return False
    is_resting, why = _evidence.resting(item)
    if is_resting and not rest_ok:
        # Not a ban and not a pause: `model-health` saw it break repeatedly in the last half hour while the
        # same model answered nowhere else. It comes back on its own.
        item["denied_reason"] = "resting: " + why
        return False
    if item.get("tool_call") is False and tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        return False          # the agent works by calling tools; talking about them is not a fallback
    if item.get("tools_inherited_from") and not item.get("_tools_confirmed") and tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        # Tool calling inherited from the same model at another provider is "likely", not shown: a lane that works by
        # calling tools takes the model only after ONE probe has made it call one (`capability_carry.settle`).
        item["denied_reason"] = "tool calling is only inherited from %s, not yet confirmed here" % item["tools_inherited_from"]
        return False
    if (tier_name not in _state.TOOLS_OPTIONAL_TIERS and str(item.get("provider") or "") in _state.PROBE_REGIME
            and not provider_map.is_local(item.get("provider")) and not tools_shown(item)):
        # A room lane works by calling tools. A model with no claim, no measurement and no confirming probe is not "unknown but
        # fine": it is not shown. It used to get into a chain as the filler behind the proven links, which is how three
        # ModelScope models entered `code`, `reasoning` and `review` the moment a spent free band took the links before them
        # out of the pool (2026-10-05).
        item["denied_reason"] = _settings.WHY_TOOLS_NOT_SHOWN
        return False
    # Review-static and arbiter are one completion each,
    # no tool call in the loop - a model with no measured tool call is not excluded here.
    # The floor is the tier's own request size, not one global number for every lane.
    # `request_tokens_for` falls back to `min_context` for a tier that never asked for a stricter
    # floor, so a lane without `request_tokens` is unchanged.
    if (item.get("context") or 0) and item["context"] < _limits.request_tokens_for(tier, pol):
        return False
    # The check above trusts the catalogue's
    # claimed context (262144 for qwen3:4b) - real for the model, not for this deployment, which
    # `local_window_rows` caps to `local_window()` regardless. `local_window_fits` is the honest number
    # for a local provider on a lane that needs more than the box can give it.
    if provider_map.is_local(item.get("provider")) and not _local.local_window_fits(tier_name, tier, pol):
        item["denied_reason"] = ("the local deployment is capped to %d tokens (num_ctx %d, host memory) - "
                                 "under this lane's %d"
                                 % (_settings.local_window()[0] - _settings.local_window()[1], _settings.local_window()[0],
                                    _limits.request_tokens_for(tier, pol)))
        return False
    # The price ceiling for paid routes: our step is ~25k input tokens, so $1/1M is about a quarter of a cent.
    # Without it the planner picks the strongest model and the credit disappears in a few dozen steps.
    # We price the STEP, not the million: a step carries as many tokens as the condenser's window allows
    # (110 thousand here), not the nominal 25. That difference is how $0.35/1M became 3 cents a call
    # and $5 overnight while the ceiling considered the model cheap.
    budget = pol.get("max_step_cost")
    if budget and not item.get("free"):
        price_in = float(item.get("price_in") or 0) or (float(item.get("input_cost_per_token") or 0) * 1e6)
        price_out = float(item.get("price_out") or 0) or (float(item.get("output_cost_per_token") or 0) * 1e6)
        window = float(pol.get("step_context_tokens") or 110000)
        step_cost = price_in * window / 1e6 + price_out * 1500 / 1e6
        if step_cost > float(budget):
            item["denied_reason"] = ("$%.4f per step at a %dk window — dearer than the $%.4f limit"
                                    % (step_cost, int(window / 1000), float(budget)))
            return False
    if over_request_cap(item, tier, pol):
        item["denied_reason"] = "the provider's tier does not accept requests of this size"
        return False
    if not item.get("context"):
        return False          # unknown context is a guess we cannot make for a routed tier
    # A model that fails most of our checkable tasks is not a thinking tier, whatever an index says.
    # Applies to every tier, bulk included: mechanical work still has to come out correct, and a model
    # that failed three of four checkable tasks will produce work someone else has to redo.
    if item.get("bench") is not None and item["bench"] <= 1:
        item["denied_reason"] = "our benchmark %d/4 — unfit for any tier" % item["bench"]
        return False
    # `tiers.<lane>.admit` names models a lane keeps below its quality floor
    # (everything above has already passed: deny list, key, context, request cap, benchmark). They can
    # never lead - `clears_strict_floor` still applies the floor - so they only deepen the chain.
    if any(str(pat) in str(item.get("id") or "") for pat in ((tier or {}).get("admit") or ())):
        return True
    # The owner's favour (`modelplan.favour` sets the flag on its own copy of the row): every hard gate above has been applied, and the rating
    # floor below is the one thing the owner's word for this deployment, with an end date, overrides.
    if item.get("_favour"):
        return True
    # The orchestrator's own outcome: a route that served a merged room on this lane inside the window is a candidate below the floor (never the head -
    # `head_order` puts a route under the floor behind every route over it). The same place `admit` sits: after every hard check.
    if sum(int(n or 0) for n in ((_state.EVIDENCE.get(tier_name) or {}).get(k) for k in _limits.store_keys(item))):
        return True
    floor = (tier or {}).get("min_quality") or 0
    # A free model slightly below the threshold but with a daily allowance that fits the tier beats a paid
    # one: the relief applies only to free models and only by as many points as the policy allows.
    relief = float(pol.get("quality_relief") or 0)
    if relief and tier_name not in _state.DERIVED_FLOOR and item.get("free") and (item.get("capacity") or 0) >= (tier or {}).get("min_capacity", 0):
        floor = max(0.0, floor - relief)
    # The floor must judge the same capability the tier ranks on. Against the overall score,
    # nemotron-3-ultra (reasoning 79.8, overall 54) fails a planning tier it is built for.
    have, _cat = _scoring.rating_of(item, tier_name, tier)
    if have is None:
        have = item.get("quality")
    if have is None and item.get("_measured_pass") and not _scoring.role(tier_name, pol)["strict_rating"]:
        # measured-rating: a model with no public rating that passed our own tests (`chain.measured_candidates` sets the flag on its copy of the
        # row, only while the policy's shadow is off). Every hard gate above has been applied; the measurement stands in for the rating the floor
        # asks for, so the model may stand late in the lane (an audition) and never lead it - the floor still judges a head.
        return True
    if have is None:
        # On arbiter (role `strict_rating`),
        # an unrated model is never admitted by the "proven" bypass below, whatever the relief-adjusted
        # floor comes out to. Measured live: `min_capacity: 5` on arbiter (set so a scarce free model is
        # not excluded from LEADING on capacity alone, see chain_for's own `need`) also satisfies this
        # relief condition for any high-capacity free model, which drops the floor from 70 to 60 and
        # reopens this bypass for a model with literally no quality signal - `nvidia/nemotron-3-nano-
        # omni-30b` (quality: null) passed it and led arbiter over `kimi-k3` (a real, if imputed, 65.4)
        # and `meta/muse-glimmer-30b` (79.3). The arbiter settles disputes: "did it answer one correctness
        # probe" is not the same claim as "is it a strong judge", and only the second is what this lane
        # is for. review-static's own floor (55) already sits at/under the `floor <= 60` line below on
        # every other tier this file plans - closing the bypass there too cost it the provider spread
        # design item 2 asks for.
        if _scoring.role(tier_name, pol)["strict_rating"]:
            item["denied_reason"] = "no quality rating at all - %s does not admit an unrated model" % tier_name
            return False
        # Our own measurement at our own size counts as a ranking: correct answers at 30k plus a well-formed tool
        # call is exactly what an agent tier needs, and it is evidence no leaderboard gives us.
        big = _evidence.big_for(item)
        proven = (big.get("big_ok") and big.get("big_correct") == big.get("big_ok")
                  and big.get("tools_ok") is not False)
        if proven and floor <= 60:
            # Measured at our size and with our schema is the decision itself, not an intermediate signal:
            # this used to set `have`, after which the code still demanded a score from our four-task
            # benchmark, which such models do not have. The evidence was gathered and thrown away.
            return True
        if floor >= 40:
            # A demanding tier needs a real ranking: our bench is four small tasks, and passing them says
            # «competent», not «can plan». Cheaper tiers still take a measured-but-unranked model.
            return False
        return item.get("bench") is not None
    # agent-lanes-survive-one-provider >>
    # The same rule as the unranked branch above, for a model whose rating *is* that measurement.
    # `measured_agentic()` is capped at 50 ("enough for a tier's threshold, 55 minus the relief"); with the
    # floor at 60 the relieved floor is 50, so a model whose tool call was measured through the gateway
    # (~40) failed where the same model with no verdict passed as "proven at our size". Measured
    # 2026-09-23 once `big_for` read the right record: `openrouter/free` (tools 3/3 via proxy:code-fb2, 30k
    # 2/2) and `nemotron-3-super` on nim (tools 1.0, 30k 1/1) left every agent lane - measuring a model
    # made it less eligible than not measuring it. The floor and the scale are unchanged: this only stops
    # the measurement from counting against the rule that already admits it.
    if (have is not None and have < floor and _cat == "agentic (our measurement)" and floor <= 60):
        big = _evidence.big_for(item)
        if (big.get("big_ok") and big.get("big_correct") == big.get("big_ok")
                and big.get("tools_ok") is True):
            return True
    # << agent-lanes-survive-one-provider
    return have >= floor


def why_not_in_lane(item, tier, pol, tier_name):
    """One sentence for why `item` is not a candidate of lane `tier_name`: the first condition of `eligible` it fails, in words, or
    the fact that it is a candidate that the chain did not take. For the report of a provider that is in no lane at all."""
    row = dict(item)
    reason = denied(row, tier_name, pol)
    if reason:
        return reason
    if row.get("provider") in set((tier or {}).get("exclude_providers") or ()):
        return "the lane excludes this provider by policy"
    absent = _stores.missing_key_for_provider(row.get("provider"))
    if absent:
        return "the key it reads, %s, is not in the environment" % absent
    if row.get("tool_call") is False and tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        return "it cannot call tools"
    if row.get("tools_inherited_from") and not row.get("_tools_confirmed") and tier_name not in _state.TOOLS_OPTIONAL_TIERS:
        return "tool calling is only inherited from %s, not yet confirmed here" % row["tools_inherited_from"]
    need = _limits.request_tokens_for(tier, pol)
    if row.get("context") and row["context"] < need:
        return "its context is under the lane's %d tokens" % need
    if over_request_cap(row, tier, pol):
        return "the provider's request cap is under the lane's %d tokens (provider_request_cap / model_request_cap in the policy)" % need
    if not eligible(dict(row), tier, pol, tier_name):
        return row.get("denied_reason") or "it fails the lane's rating, capacity or modality conditions"
    return "a candidate, but the chain took others"


def absent_providers(names, rows, plan, tiers, pol):
    """`[(provider, models, [(reason, lane checks)])]` for each provider of `names` that has models in `rows` and none in any lane of
    `plan` ({lane: [row]}): why each of its models is out of each lane, the commonest reasons first. A provider that vanishes from the
    plan used to say nothing - ModelScope's 33 models were all dropped by one 1500 that the panel had filled in (2026-10-05)."""
    placed = {str(m.get("provider")) for picked in plan.values() for m in picked}
    out = []
    for provider in sorted(set(names)):
        mine = [m for m in rows if str(m.get("provider")) == provider]
        if not mine or provider in placed:
            continue
        counts = {}
        for lane, tier in tiers:
            for m in mine:
                why = why_not_in_lane(m, tier, pol, lane)
                counts[why] = counts.get(why, 0) + 1
        out.append((provider, len(mine), sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))))
    return out


def unfit_reason(item, pol):
    """The `agent_unfit` note for this model, matched the way the policy is written - by substring."""
    name = str(item.get("id") or "")
    for pattern, reason in (pol.get("agent_unfit") or {}).items():
        if str(pattern) in name:
            return str(pattern), str(reason)
    return "", ""


def capability_barred(item, name, pol):
    """Why a measured capability failure keeps this model out of lane `name`, or "". A model the policy names unfit (`agent_unfit`) or
    whose tool call was measured failing is in NO chain of a room lane or a decisive lane - it is excluded, not moved down: a link that
    cannot do the lane's work is not a fallback of it. The local model is a fallback only of a lane its policy marks `local_capable`.
    A lane with no candidate left is the empty-lane case: the write refuses it (`gateway_store.emptied_lanes`), a lane that may not
    exist (`lead`, `last-chance`) vanishes and its callers take their next rung."""
    if _scoring.role(name, pol)["shape"] not in ("loop", "decisive"):
        return ""
    if provider_map.is_local(item.get("provider")) and not (((pol or {}).get("tiers") or {}).get(name) or {}).get("local_capable"):
        return "the local model is not a fallback of a lane whose answer decides (the lane is not marked `local_capable`)"
    pattern, reason = unfit_reason(item, pol or {})
    if pattern:
        return "agent_unfit `%s`: %s" % (pattern, reason[:80])
    if name not in _state.TOOLS_OPTIONAL_TIERS and _evidence.big_for(item).get("tools_ok") is False:
        return "its tool call was measured failing"
    return ""


def effective_window(m, pol):
    """The `max_input_tokens` the writer will put on this row's deployment, or None when none is known: the catalogue's context, tightened by the figure the writer
    settles later - a local runtime's window (`local.local_row_window`, as `local_window_rows` writes it) or the policy's per-request cap for the route
    (`limits.request_cap_of`, as `limits.request_caps_on_deployments` writes it). The card reads that box, so a strict-free lane must judge the row by it."""
    boxes = [m.get("max_input_tokens"), (m.get("model_info") or {}).get("max_input_tokens")]
    provider = m.get("provider")
    if provider_map.is_local(provider):
        boxes.append(_local.local_row_window(provider_map.local_entry_of(provider)))
    else:
        boxes.append(_limits.request_cap_of(pol or {}, provider_map.names_of(provider), provider_map.route_prefix(provider) + str(m.get("id") or "")))
    return capability_carry.context_limit(m.get("context"), *boxes)


def states_card_limits(m, pol):
    """True when the row's output limit and its effective context window (`effective_window`) are both known, and the window reaches the policy's
    `free_variant_min_context`: the rows a strict-free variant may hold (`capability_carry.output_limit` / `context_limit`, the figures the lane card uses)."""
    window = effective_window(m, pol)
    return (capability_carry.output_limit(m.get("max_output"), m, m.get("litellm_params")) is not None
            and window is not None and window >= _limits.free_variant_min_context(pol))


def lane_pool(name, models, pol):
    """The rows lane `name` may draw on at all. Paid ROWS (`quota.row_paid`: a paid account's row above price class free) only on a lane whose role lets paid stand (`paid: any | tail`): a
    subscription's shared budget must not be spent on streaming work (see the comment in main).

    Two roles state the price of a row itself, not of its account: `strict_free` (a `<lane>-free` variant) keeps ONLY rows of price class `free` whose output limit is known and whose context window is known and at least `free_variant_min_context` (`capability_carry.output_limit` / `context_limit`: a card's `outputTokens` is the lane's minimum, so one row without a limit makes the whole variant report 0 and an orchestrator refuse it), so a row of an account that is
    not paid but whose class is `unknown`, `priced` or `included` - which the `paid: no` filter above lets through - is out; `paid: only` (a `<lane>-paid` variant) keeps ONLY the
    rows that are not free."""
    spec = _scoring.role(name, pol)
    if spec.get("needs_image"):
        models = [m for m in models if states_image_input(m)]       # image input is a hard filter on the pool, before any price rule below
    if spec.get("strict_free"):
        return [m for m in models if _quota.row_price_class(m, pol) == "free" and states_card_limits(m, pol)]
    if spec["paid"] == "only":
        return [m for m in models if _quota.row_price_class(m, pol) != "free"]
    paid = _quota.paid_accounts(pol) if spec["paid"] == "no" else None
    if paid:
        return [m for m in models if not _quota.row_paid(m, pol, paid)]
    return list(models)

__all__ = ['absent_providers', 'capability_barred', 'denied', 'effective_window', 'eligible', 'is_fim_only', 'lacks_image_input', 'lane_pool', 'states_card_limits', 'over_request_cap', 'size_evidence_applies', 'states_image_input', 'tools_direct_shown', 'tools_shown', 'unfit_reason', 'why_not_in_lane', 'wrong_modality']
