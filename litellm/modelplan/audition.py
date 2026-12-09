"""`modelplan.audition` - the late links a lane auditions: `measured_candidates` (a model with no public rating that passed our own tests, `measured_rating`),
`audition_candidates` (the best unmeasured row of a provider none of whose routes is measured at our size) and `add_auditions` (inserts them after every link but the
last, never at the head). `chain._audition` is the last pass of `plan_lane` and calls `add_auditions`. Level 7: it may import levels 0-6.
"""

import provider_map

from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def measured_candidates(name, tier, models, picked, pol, queued=()):
    """The rows a measured pass places on lane `name` (`measured_rating`: our own tests, for a model with no public rating), by provider and id.
    The gates of `eligible` are not lifted, and the rating is not asked: the measurement stands in for it. Never the head - the rows go
    through `add_auditions`, which inserts late. Empty while the policy's `measured_rating_shadow` is on. A model a subscription includes
    (`_prepaid`, set while the account's paid switch is on) is a candidate although its account is a paid one - and follows the account's
    pace: a row of a spent or paced-out account (`_spent`) is not offered, as no other paid model of it is.

    `queued` are the rows the planner set aside from every room lane for the owner's marks (the last-chance queue: a provider marked there is
    kept out of the ordinary pool, and so is every model of it). A measured pass is the owner's later and narrower word - this model, on this
    lane - so its row is drawn from them as well; nothing else of the queue is. The row carries when the pass stops counting
    (`_measured_until`, written as `model_info.measured_pass`): the marked-provider rule lets a stamped deployment stand in the lane it was
    measured for, for as long as the stamp is fresh."""
    expiry = _stores.measured_pass_expiry(pol, name)
    routes = set(expiry)
    if not routes:
        return []
    inside = {(m.get("provider"), str(m.get("id"))) for m in picked}
    unsafe = set(pol.get("midchain_unsafe") or ())
    out = []
    have = {(m.get("provider"), str(m.get("id"))) for m in models}
    for m in _eligibility.lane_pool(name, list(models) + [m for m in queued if (m.get("provider"), str(m.get("id"))) not in have], pol):
        route = (m.get("provider"), str(m.get("id")))
        if route not in routes or route in inside or route[0] in unsafe or provider_map.is_local(route[0]):
            continue
        if (_quota.row_paid(m, pol) and not m.get("_prepaid")) or m.get("_spent"):
            continue
        row = dict(m, _measured_pass=True, _measured_until=expiry[route])   # a copy: the flag is about this lane's audition, not about the catalogue row every lane shares
        if not _eligibility.eligible(dict(row), tier, pol, name) or _evidence.audition_refused(m):
            continue
        out.append(row)
    return sorted(out, key=lambda m: (str(m.get("provider")), str(m.get("id"))))


def audition_candidates(name, tier, models, picked, pol, queued=()):
    """The rows lane `name` may audition, best first: the measured passes (`measured_candidates`), then eligible for the lane, rated, not already
    in its chain, not paid, not mid-chain unsafe, and the best row of a provider none of whose routes is measured."""
    if not _scoring.is_loop(name, pol) or not picked or int(_evidence._policy_number(pol, "audition_per_lane", _settings.AUDITIONS_PER_LANE)) <= 0:
        return []
    late = measured_candidates(name, tier, models, picked, pol, queued)
    inside = {(m.get("provider"), str(m.get("id"))) for m in picked} | {(m.get("provider"), str(m.get("id"))) for m in late}
    carried = {m.get("provider") for m in picked}              # a provider with a link in this lane already has a deployment there (and a re-plan keeps an audition)
    unsafe = set(pol.get("midchain_unsafe") or ())
    pool = _eligibility.lane_pool(name, models, pol)
    seen_provider = {}
    for m in pool:
        prov = m.get("provider")
        if prov not in seen_provider:
            seen_provider[prov] = False
        if not seen_provider[prov] and _evidence.route_measured(m):
            seen_provider[prov] = True
    best = {}
    for m in pool:
        prov = m.get("provider")
        if (seen_provider.get(prov) or prov in carried or _quota.row_paid(m, pol) or prov in unsafe or provider_map.is_local(prov)
                or (prov, str(m.get("id"))) in inside):
            continue
        # No gate of `eligible` is lifted: a tool call that is only inherited or not shown is confirmed by a direct probe (`capability_carry`),
        # which needs no deployment, and the owner's rule that such a model enters no room lane (ModelScope fillers, 2026-10-05) stands.
        if not _eligibility.eligible(dict(m), tier, pol, name) or _evidence.audition_refused(m):
            continue
        have = _scoring.published_rating(m, name, tier)
        if have is None or have <= 0:
            continue
        key = (-have, str(prov), str(m.get("id")))
        if prov not in best or key < best[prov][0]:
            best[prov] = (key, m)
    return late + [m for _key, m in sorted(best.values(), key=lambda pair: pair[0])]


def add_auditions(name, tier, models, picked, pol, verify=None, queued=()):
    """`picked` with this lane's auditions inserted late: after every link but the last (the floor stays last), never at the head.
    At most `audition_per_lane` links per lane and `audition_per_provider_day` lanes per provider; each is said in the output."""
    room = int(_evidence._policy_number(pol, "audition_per_lane", _settings.AUDITIONS_PER_LANE))
    per_provider = int(_evidence._policy_number(pol, "audition_per_provider_day", _settings.AUDITIONS_PER_PROVIDER_DAY))
    out = list(picked)
    for m in audition_candidates(name, tier, models, picked, pol, queued):
        if room <= 0:
            break
        held = _state.AUDITIONED.setdefault(m.get("provider"), [])
        if name not in held and len(held) >= per_provider:
            continue
        if verify is not None and not verify(m):
            continue                                              # the probe of this run refused it: nothing to audition
        if name not in held:
            held.append(name)
        m["_audition"] = True
        out.insert(max(1, len(out) - 1), m)
        room -= 1
        why = ("it has no public rating and passed our own tests (measured-rating)" if m.get("_measured_pass")
               else "no route of that provider is measured at our size, and nothing can measure one that no lane carries")
        print("   %s: audition - %s (%s) takes a late link: %s" % (name, str(m.get("id"))[:40], m.get("provider"), why))
    return out


__all__ = ['add_auditions', 'audition_candidates', 'measured_candidates']
