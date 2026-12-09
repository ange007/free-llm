"""`modelplan.marked` - the two lanes whose members are marked by the owner in `providers.yaml`: the last-chance queue (`last_chance:`, `plan_last_chance`, `last_chance_violations`) and the lead lane
(`lead:`, `plan_lead`, `lead_eligible`), `no_free_head`. The rules themselves live in the sibling modules `last_chance.py` and `lead_lane.py`; they are loaded on
first use by `last_chance()` and `lead()` and kept in `state.MARKED_MODULES` (import loads nothing). Level 7: it may import levels 0-6 and no module of its own level.
"""

import time

import plan_gate
import provider_map

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import local as _local
from modelplan import ordering as _ordering
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


# paid-money-is-spent-only-by-an-explicit-last-rung >>
# Pay-as-you-go money is spent by one explicit last rung. The pure rules (the queue, the invariant, the
# gate's decision) live in `last_chance.py` beside this file (installed to /etc/litellm): this section is
# the planner's half - which catalogue rows belong to the queue, what the queue looks like, and the two
# refusals (a lane with no free model; a write that would put a marked provider in another lane).
def last_chance():
    """The `last_chance` module, or None when it cannot be loaded: loaded on first use and kept in `MARKED_MODULES` (the planner loaded it when it
    was imported, which a module that is imported must not do)."""
    if "last_chance" not in _state.MARKED_MODULES:
        _state.MARKED_MODULES["last_chance"] = _stores.load_module("last_chance", _stores.installed("last_chance.py", live_first=False), say=print)
    return _state.MARKED_MODULES["last_chance"]


def last_chance_registry():
    """The registry as `last_chance` reads it: the providers `provider_map` holds."""
    return {"providers": provider_map.load().entries}


def last_chance_baskets(pol):
    return last_chance().baskets(pol) if last_chance() is not None else []


def last_chance_broken(pol):
    """A sentence when the policy marks providers but `last_chance.py` cannot be loaded, else ''.
    Writing in that state would silently drop the invariant, so the writer refuses."""
    if last_chance() is None and (pol.get("last_chance") or {}):
        return ("providers.yaml marks last-chance providers but last_chance.py is not installed next to "
                "model-plan or in /etc/litellm - refusing to plan without the rule that keeps their money "
                "out of the other lanes")
    return ""


def last_chance_tier(pol):
    tier = dict(_settings.LAST_CHANCE_TIER, request_tokens=_lane_rules.room_window(pol))
    tier.update(pol.get("last_chance_tier") or {})
    return tier


def split_by_last_chance(models, pol):
    """`(rest, marked)`: the rows every ordinary lane plans from, and the queue's own rows."""
    if last_chance() is None or not last_chance_baskets(pol):
        return list(models), []
    return last_chance().split_pool(models, pol, last_chance_registry())


def hold_marked(name, rows, pool, pol, rating, dead_why=lambda row: "", exempt=()):
    """`plan_gate.hold_members` for a lane the owner's marks build (`lead`, `last-chance`): a live member the selection dropped stays unless
    `dead_why` gives a reason or it is in no row of `pool`, or a newcomer `rating`s `margin` points over it after the dwell - the same hold every
    other lane has (`stability.hold_members`), so a cap's edge or a re-sort does not restart the proxy. The selection rules themselves are
    untouched: only the swap of a live member is held. `exempt` rows (the scarce tail, placed by its own rule) are not held."""
    key = _ordering.key_of(name)
    skip = {key(row) for row in exempt}
    live = [(route, since) for route, since in _ordering.live_members(name) if route not in skip]
    if not live or not rows or name in _state.URGENT:
        return rows
    rules = plan_gate.policy(pol)

    def beats(challenger, member):
        gain, base = rating(challenger), rating(member)
        if gain is None or (base is not None and gain - base < rules["margin"]):
            return ""
        return "rated %.1f against %s" % (gain, "none" if base is None else "%.1f" % base)

    return plan_gate.hold_members(rows, live, _ordering.member_rows(name, pool), _ordering.key_of(name), dead_why, beats,
                                  rules, time.time(), lambda line: print("   %s: %s" % (name, line)))


def plan_last_chance(marked, pol, hope=()):
    """The `last-chance` lane: the marked providers' tool-capable models, provider by provider in the
    configured order (the panel's number), best first within one provider. The `hope` rows (the scarce members
    of the queue - see `scarce_baskets`: they cost no money) stand after the free links of the queue and before
    the first priced one - at its end when the queue holds no priced link.

    The order is the owner's, so none of the reorder passes an ordinary lane goes through (adjacency, one
    head per provider, ...) is applied: a queue that a scoring pass could shuffle is not a queue. Each
    candidate still passes `eligible()` - deny list, key, the 70000-token request size and the provider's
    request cap - and must be measured or declared tool-capable.
    """
    if last_chance() is None or not (marked or hope):
        return []
    tier = last_chance_tier(pol)
    registry = last_chance_registry()
    # A priced model is bought only while the provider's `paid:` switch is on: `quota-watch` turns that
    # switch off when the day's money cap is reached, and the queue must stop offering the priced band with
    # it (a provider with a free band as well keeps that band in the normal lanes, so the queue only ever
    # holds its priced rows). Both names of an account count as one.
    paid_on = last_chance().names_of({"last_chance": {p: 1 for p in _quota.paid_accounts(pol)}},
                                     registry)
    marked = [row for row in marked
              if row.get("free") or str(row.get("provider") or "") in paid_on]
    for row in marked:
        for flag in _settings.LANE_FLAGS:
            row.pop(flag, None)
    good = [row for row in marked if _eligibility.eligible(row, tier, pol, _settings.LAST_CHANCE_LANE) and row.get("tool_call")]
    _scoring.normalize_pool(good, _settings.LAST_CHANCE_LANE, tier)
    for row in good:
        _scoring.weighted_score(row, tier.get("want") or "quality", tier, _settings.LAST_CHANCE_LANE)
    ranked = sorted(good, key=lambda row: _ordering.stable_key(row, _settings.LAST_CHANCE_LANE))
    picked = []
    for basket in last_chance_baskets(pol):
        names = last_chance().names_of({"last_chance": {basket: 1}}, registry)
        picked.extend([row for row in ranked if str(row.get("provider") or "") in names]
                      [:int(pol.get("last_chance_per_provider") or _settings.LAST_CHANCE_PER_PROVIDER)])
    hopeful = [dict(row) for row in hope]
    for row in hopeful:
        for flag in _settings.LANE_FLAGS:
            row.pop(flag, None)
    hope_tier = tail_tier(tier, pol)
    hopeful = [row for row in hopeful if _eligibility.eligible(row, hope_tier, pol, _settings.LAST_CHANCE_LANE) and row.get("tool_call")]
    _scoring.normalize_pool(hopeful, _settings.LAST_CHANCE_LANE, hope_tier)
    for row in hopeful:
        _scoring.weighted_score(row, hope_tier.get("want") or "quality", hope_tier, _settings.LAST_CHANCE_LANE)
    hopeful = sorted(hopeful, key=lambda row: _ordering.stable_key(row, _settings.LAST_CHANCE_LANE))
    hopeful = _quota.tail_verified(hopeful, _settings.LAST_CHANCE_LANE)
    hopeful = hopeful[:int(pol.get("tail_per_lane") or _settings.TAIL_PER_LANE)]
    picked = hold_marked(_settings.LAST_CHANCE_LANE, picked, good, pol, lambda row: _scoring.published_rating(row, _settings.LAST_CHANCE_LANE, tier),
                         exempt=hopeful)
    place = next((n for n, row in enumerate(picked) if not last_chance().row_is_free(row)), len(picked))
    return picked[:place] + hopeful + picked[place:]


def no_free_head(name, tier, pool, picked, pol):
    """The sentence to raise when lane `name` has no free model to lead it, else ''.

    A lane is headed by a paid deployment only when a free candidate existed and lost on merit (that is the
    subscription's place on plan and review). When the lane's pool holds NO eligible free model - the
    catalogue is empty, unread or not probed yet - a paid head is not a choice, it is what is left, and
    that is how a post-reboot replan pinned two lanes to a paid provider (2026-09-13). The lane is then
    left as it is.
    """
    if _scoring.role(name, pol)["paid_by_design"]:                # paid on purpose: no free model is expected there
        return ""
    def is_paid(row):
        return _quota.row_paid(row, pol) and not row.get("_prepaid")

    if picked and not is_paid(picked[0]):
        return ""
    if any(_eligibility.eligible(row, tier, pol, name) for row in pool if not is_paid(row)):
        return ""
    return "no free model for lane %s: check the catalogue/probe" % name


def last_chance_violations(cfg, pol):
    """`[(model_name, model)]` of marked-provider deployments outside the `last-chance` lane."""
    if last_chance() is None:
        return []
    return last_chance().violations(cfg, pol, provider_map.names_of_params,
                                    last_chance_registry())


# a-presiding-service-for-planning-and-review >>
# The presiding service: the lane `lead`, for single-shot planning, splitting and review. The pure rules
# (the owner's order, the chain, the gate's decision) live in `lead_lane.py` beside this file; this section
# is the planner's half. Marked lead providers head the lane in the owner's order; behind them (and when
# nothing is marked) stand the strongest FREE models by rating, slow ones included - a single-shot answer
# tolerates minutes - and only real incapacity keeps a model out of it.
def _lead_lane_fits(module):
    if module.baskets({"lead": {"probe": 1}}) != ["probe"]:      # an older last_chance.py beside it
        raise RuntimeError("last_chance.py is too old for lead_lane.py")


def lead():
    """The `lead_lane` module, or None when it cannot be loaded: loaded on first use and kept in `MARKED_MODULES`, like `last_chance()`."""
    if "lead_lane" not in _state.MARKED_MODULES:
        _state.MARKED_MODULES["lead_lane"] = _stores.load_module("lead_lane", _stores.installed("lead_lane.py", live_first=False), say=print, check=_lead_lane_fits)
    return _state.MARKED_MODULES["lead_lane"]


def lead_tier(pol):
    tier = dict(_settings.LEAD_TIER)
    tier.update(pol.get("lead_tier") or {})
    return tier


def lead_baskets(pol):
    return lead().baskets(pol) if lead() is not None else []


def lead_eligible(item, tier, pol):
    """`(ok, why)`: whether a model can serve the lead lane. REAL incapacity only: a route the provider does
    not serve or refuses for good (404/410/401/402, the probe's and triage's verdicts), a missing key, no
    tool calls, a context or a provider request cap under the lane's request size, another modality.

    The room-oriented rules do not apply: a deny scoped to the room lanes (`tiers: [code, ...]`), the
    resting pause and the failure-rate floors describe what a room with hundreds of calls needs, not one 300 s answer.
    A measured capability failure does apply (`capability_barred`, asked inside `denied`): `agent_unfit`, a tool call measured failing, the local model. `denied()` is asked with the lane's own name, so a scoped deny that does not
    list `lead` stays silent and an unscoped one (a model that does not exist) still speaks.
    """
    why = _eligibility.denied(item, _settings.LEAD_LANE, pol)
    if why:
        return False, why
    if _eligibility.wrong_modality(item, "plan") or _eligibility.is_fim_only(item):
        return False, "another modality by the route's name"
    absent = _stores.missing_key_for_provider(item.get("provider"))
    if absent:
        return False, "the key it reads, %s, is not in %s" % (absent, _settings.ENV_FILE)
    if item.get("tool_call") is False or not _eligibility.tools_shown(item):
        return False, _settings.WHY_NO_TOOLS
    need = _limits.request_tokens_for(tier, pol)
    if not item.get("context"):
        return False, "unknown context"
    if item["context"] < need:
        return False, "context %d under the lane's %d" % (item["context"], need)
    if _eligibility.over_request_cap(item, tier, pol):
        return False, "the provider's tier does not accept requests of this size"
    if provider_map.is_local(item.get("provider")) and not _local.local_window_fits(_settings.LEAD_LANE, tier, pol):
        return False, "the local deployment's window is under the lane's request size"
    return True, ""


def plan_lead(free_pool, marked_pool, pol, hope=()):
    """The `lead` lane: the lead providers' tool-capable models (the owner's order, best first inside one
    provider), then the strongest free models by rating, neighbours on different providers, then - last of
    all - the best of the `hope` rows (the scarce lead members'; see `scarce_baskets`). Returns rows.

    A marked provider's PRICED rows are offered only while its `paid:` switch is on (`quota-watch` turns
    it off at the money cap, and the lane stops spending with it); a row of an account whose quota window is
    used up is never offered. Nothing here is probed with a live call but a scarce provider's verdict call
    (`tail_verified`).
    """
    if lead() is None:
        return []
    tier = lead_tier(pol)
    registry = last_chance_registry()
    paid_on = lead().names_of({"lead": {p: 1 for p in _quota.paid_accounts(pol)}}, registry)
    excluded = set(tier.get("exclude_providers") or ())

    def rated(rows):
        out = []
        for source in rows:
            row = dict(source)
            for flag in _settings.LANE_FLAGS:
                row.pop(flag, None)
            row["_lead_rating"] = _scoring.rating_of(row, _settings.LEAD_LANE, tier)[0]
            out.append(row)
        return out

    def best_first(row):
        # Quality within latency: a route whose measured p95 is over the head bound is behind every one inside it,
        # then the rating decides - the same measurement `single_shot_order` reads for the other single-shot lanes.
        return (_ordering.tail_of(row, _settings.LEAD_LANE, pol), -(row["_lead_rating"] if row["_lead_rating"] is not None else -1.0),
                str(row.get("provider") or ""), str(row.get("id") or ""))

    marked, candidates = [], {}               # `candidates`: every row the selection below may draw on, for the live-member hold
    for basket in lead_baskets(pol):
        names = lead().names_of({"lead": {basket: 1}}, registry)
        rows = [r for r in rated(marked_pool) if str(r.get("provider") or "") in names
                and (r.get("free") or str(r.get("provider") or "") in paid_on)]
        good = []
        for row in rows:
            ok, why = lead_eligible(row, tier, pol)
            if ok:
                good.append(row)
            else:
                print("   lead: %s/%s skipped: %s" % (row.get("provider"), str(row.get("id"))[:40], why))
        if not good:
            print("   lead: %s is marked lead but has no usable model (paid switch off or "
                  "nothing tool-capable at %d tokens)" % (basket, int(tier["request_tokens"])))
        good.sort(key=best_first)
        candidates.update({_ordering._route_of(row): row for row in good})
        marked.extend(good[:int(pol.get("lead_per_provider") or _settings.LEAD_PER_PROVIDER)])
    free = []
    for row in rated(free_pool):
        provider = str(row.get("provider") or "")
        if not row.get("free") or provider in excluded:
            continue
        if row["_lead_rating"] is None or row["_lead_rating"] < float(tier.get("min_quality") or 0):
            continue
        if lead_eligible(row, tier, pol)[0]:
            free.append(row)
            candidates[_ordering._route_of(row)] = row
    free.sort(key=best_first)
    chain = lead().chain(marked, free, per_provider=int(pol.get("lead_per_provider") or _settings.LEAD_PER_PROVIDER),
                         free_per_provider=int(pol.get("lead_free_per_provider") or _settings.LEAD_FREE_PER_PROVIDER),
                         max_len=int(pol.get("lead_chain_max") or _settings.LEAD_CHAIN_MAX))
    # A route over the head bound sorts behind the ones inside it, and the per-provider cap could then leave it out altogether: while the chain
    # has room it is kept as the LAST of the free links (the strongest model there is, answering slowly, still beats no answer).
    chain_max = int(pol.get("lead_chain_max") or _settings.LEAD_CHAIN_MAX)
    have = {(str(r.get("provider") or ""), str(r.get("id") or "")) for r in chain}
    slow = [r for r in free if _ordering.tail_of(r, _settings.LEAD_LANE, pol) and (str(r.get("provider") or ""), str(r.get("id") or "")) not in have]
    chain = chain + slow[:max(0, chain_max - len(chain))]
    chain = hold_marked(_settings.LEAD_LANE, chain, list(candidates.values()), pol, lambda row: row["_lead_rating"],
                        exempt=hope)
    # A measured pass (`measured_rating`: our own tests, for a free model with no public rating) clears this lane's `min_quality` as its SECOND link -
    # never the head, so the lane's rated leader still answers first; one model at most, and only while the policy has shadow off.
    # The rows it may draw on: the free pool (minus the lane's excluded providers, a rule about the free fill) and the marked providers' own rows
    # (`marked_pool`: a provider the owner marked lead is kept out of the free pool, and the exclusion is not about it - the owner's mark is).
    passes = _stores.measured_pass_expiry(pol, _settings.LEAD_LANE)
    if passes and chain:
        placed = {(str(r.get("provider") or ""), str(r.get("id") or "")) for r in chain}
        marked_names = lead().names_of({"lead": {basket: 1 for basket in lead_baskets(pol)}}, registry)
        offered = [row for row in rated(free_pool) if str(row.get("provider") or "") not in excluded]
        offered += [row for row in rated(marked_pool) if str(row.get("provider") or "") in marked_names]
        for row in offered:
            route = (str(row.get("provider") or ""), str(row.get("id") or ""))
            if (route in passes and route not in placed and row.get("free") and not row.get("_spent")
                    and lead_eligible(row, tier, pol)[0]):
                row["_audition"] = row["_measured_pass"] = True
                row["_measured_until"] = passes[route]
                chain = (chain[:1] + [row] + chain[1:])[:chain_max]
                print("   lead: %s/%s takes the second link: no public rating, passed our own tests (measured-rating)" % (route[0], route[1][:40]))
                break
    # The scarce lead members are the LAST links, after the cap, so a long free chain can never push them off the end.
    seen ={(str(r.get("provider") or ""), str(r.get("id") or "")) for r in chain}
    tail = []
    for row in rated(hope):
        ok, why = lead_eligible(row, tier, pol)
        if not ok:
            print("   lead: scarce %s/%s skipped: %s" % (row.get("provider"), str(row.get("id"))[:40], why))
        elif row["_lead_rating"] is not None and row["_lead_rating"] >= float(tier.get("min_quality") or 0):
            tail.append(row)
    tail.sort(key=lambda row: (-row["_lead_rating"], -int(row.get("context") or 0), str(row.get("id") or "")))
    tail = _quota.tail_verified(tail, _settings.LEAD_LANE)
    return chain + [row for row in tail[:int(pol.get("tail_per_lane") or _settings.TAIL_PER_LANE)]
                    if (str(row.get("provider") or ""), str(row.get("id") or "")) not in seen]


# The ONE live question the marked lanes ask (owner, 2026-11-01): their chains are never verified link by link (a probe of a priced
# model is a small purchase), so a model its account does not serve could head them - measured the same day: a model answering
# 400 "has no provider supported" headed `lead` and `last-chance`. The head is asked once, with the planner's own prober (a tiny
# call, cached a day; a preview reads the stored verdicts and asks nobody), only when nothing shows it answering and only when the
# call costs nothing the lane does not already pay for. A refusal of that model by its account (`plan_limits.model_refusal`) is
# filed where every lane reads it (model-probe's `file_refusal`) and the next link heads; HEAD_PROBES heads at most per lane and run.
def may_ask(row, pol):
    """True when asking `row` once costs nothing the lane does not already pay for: a free row, an included one, an account paid in
    advance, or a priced row of an account whose paid switch is on (the lane spends there anyway)."""
    paid = {str(name) for name in _quota.paid_accounts(pol)}
    names = provider_map.names_of(str(row.get("provider") or ""))
    return bool(row.get("free") or row.get("_prepaid") or names & (paid | _quota.flat_rate_baskets()))


def head_answers(name, rows, pol, prober, store=None, timeout=30):
    """`rows` (a marked lane's chain, head first) without the heads the account refuses: see the note above. No prober: as given."""
    limits = _evidence.plan_limits
    asked = 0
    while rows and prober is not None and limits is not None and asked < _settings.HEAD_PROBES:
        head = rows[0]
        if _evidence.answered_now(head, pol) or not may_ask(head, pol):
            break
        asked += 1
        answer = prober.probe_cached(head["provider"], head["id"], timeout=timeout, store=store) or {}
        why = limits.model_refusal(None, answer.get("error")) if answer.get("ok") is False and not answer.get("skipped") else ""
        if answer.get("cached") is False:
            print("   %s: asked its head %s/%s once (nothing shows it answering): %s"
                  % (name, head.get("provider"), str(head.get("id"))[:40], "refused" if why else "answered" if answer.get("ok") else
                     (answer.get("error") or "no answer")[:60]))
        if not why:
            break
        print("   %s: %s/%s is refused by its account (%s) - the next link heads" % (name, head.get("provider"), str(head.get("id"))[:40], why[:80]))
        rows = rows[1:]
    return rows


def tail_tier(tier, pol):
    """The `last-chance` tier as the tail rows are judged by: the queue's request size, but the rating and the floor
    of `lead` (`overall`, 40). The queue's own `agentic` rating suits the marked providers' long agent loops; for a
    tail model it is imputed (gpt-4.1 21.2, gpt-4o 4.7, measured 2026-10-04 against a floor of 50) and dropped every
    verified model, which `lead` at 40 on `overall` keeps."""
    lead = lead_tier(pol)
    return dict(tier, rating_category=lead["rating_category"], min_quality=lead["min_quality"])

__all__ = ['_lead_lane_fits', 'head_answers', 'may_ask', 'last_chance', 'last_chance_baskets', 'last_chance_broken', 'last_chance_registry', 'last_chance_tier', 'last_chance_violations', 'lead', 'lead_baskets', 'lead_eligible', 'lead_tier', 'no_free_head', 'plan_last_chance', 'plan_lead', 'split_by_last_chance', 'tail_tier']
