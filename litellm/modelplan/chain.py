"""`modelplan.chain` - the chain of one lane. `chain_for` is four stages, each a function that can be read and tested alone: `candidates` (who can stand in the lane,
ranked and grouped by provider, probed when a prober is given), `select` (the primary's capacity, the round-robin that fills the links), `tail` (the slow, the volume
reserve, the unmeasured, the local floor) and `finish` (paid after free, `smart_first`, the slow behind the floor, repeats removed). `plan_lane` runs `chain_for`
and then `PASSES`, the reorders `main()` applies, in order, one function each. Level 8: it may import levels 0-7 and not `writer`, the other module of its level.
"""

import sys
import types

import provider_map
import room_start                     # which link of a lane a new room starts on: the mode its weights are booked by

from modelplan import audition as _audition_mod
from modelplan import favour as _favour
from modelplan import eligibility as _eligibility
from modelplan import heads as _heads
from modelplan import evidence as _evidence
from modelplan import lane_order as _lane_order
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import local as _local
from modelplan import ordering as _ordering
from modelplan import quota as _quota
from modelplan import scoring as _scoring
from modelplan import served as _served
from modelplan import settings as _settings
from modelplan import stability as _stability
from modelplan import start_weights as _start_weights
from modelplan import state as _state
from modelplan import stores as _stores


def candidates(name, tier, models, pol, want, depth, prober=None, store=None, timeout=30, force=False):
    """Stage 1 of `chain_for`: who can stand in lane `name`, in what order, by provider.

    `models` is the lane's pool (`lane_pool`). Returns `(eligible_models, by_provider, order, rejected)`: the rows that pass `eligible`, those rows
    ranked and grouped by provider (a provider's rows best first), the providers best first, and the `(id, provider, why)` of every row the probe
    of this run refused. With a prober the shortlist is probed before ordering: ranking blind means every latency ties at "unknown"."""
    # agent-lanes-survive-one-provider >>
    # These flags are verdicts about *this* lane (its capacity need, whether it keeps a volume reserve) and
    # they were written onto the catalogue dicts every lane shares, so `review`'s need of 785 a day was
    # still marking models for `reasoning`, which needs 23. A spent purse is a fact about the account, set
    # in `main`, and keeps its mark.
    for m in models:
        for flag in _settings.LANE_FLAGS:
            m.pop(flag, None)
    # << agent-lanes-survive-one-provider
    eligible_models = [m for m in models if _eligibility.eligible(m, tier, pol, name)]
    _scoring.normalize_pool(eligible_models, name, tier)
    for m in eligible_models:
        _scoring.weighted_score(m, want, tier, name)
    ranked = sorted(eligible_models, key=lambda m: _ordering.stable_key(m, name))
    if _scoring.is_loop(name, pol):
        # The probe pool is cut from the head of this list, so the rating class has
        # to be in it already - otherwise a rated model that scored low on capacity is never even asked.
        ranked = sorted(ranked, key=lambda m: _scoring.quality_class(m, name, tier))
    rejected = []

    if prober is not None:
        # Probe the shortlist before ordering: ranking blind means every latency ties at «unknown», and a
        # tier that asked for speed then gets whatever scores highest instead.
        # probe enough to fill a chain of this depth, spread across providers so one bad service
        # cannot exhaust the shortlist on its own
        per_provider, pool = {}, []
        for m in ranked:
            if len(pool) >= depth * 2 + 2:
                break
            n = per_provider.get(m["provider"], 0)
            if n >= max(2, depth // 2 + 1):
                continue
            per_provider[m["provider"]] = n + 1
            pool.append(m)
        alive = []
        for m in pool:
            r = prober.probe_cached(m["provider"], m["id"], timeout=timeout, force=force, store=store)
            if r.get("unprobed"):
                alive.append(m)                  # nothing is known and nothing was asked: it stands as it is
                continue
            if not r.get("ok") and not r.get("slow"):
                why = r.get("error") or "did not answer"
                if _evidence.probe_failure_kind(why) == "busy":
                    # A 429 / rate limit / quota is "busy now", not "cannot do the
                    # job" - one answer at a moment when the OpenRouter :free band had 41 of 1000 left
                    # took the best free model out of every lane until the next re-plan.
                    m["_busy"] = str(why).replace("\n", " ")[:60]
                    m["latency"] = None
                    print("   busy now, kept %-38s %-14s %s" % (m["id"][:38], m["provider"], m["_busy"]))
                    alive.append(m)
                    continue
                rejected.append((m["id"], m["provider"], why))
                continue
            if r.get("slow"):
                # kept, but it will be placed behind the local model when the chain is assembled
                m["_slow"] = True
                m["latency"] = None
                alive.append(m)
                continue
            m["latency"] = r.get("latency")
            m["probed"] = r.get("when") or "just now"
            alive.append(m)
        # measured models first, in measured order; the unprobed tail stays as a reserve
        rest = [m for m in ranked if m not in pool]
        for m in alive:
            _scoring.weighted_score(m, want, tier, name)    # latency is known now, so the order can change
        ranked = sorted(alive, key=lambda m: _ordering.stable_key(m, name)) + rest

    # A model that only qualifies through the free-model relief must not lead the tier. Order inside
    # each group is preserved, so every weight, probe and bench tie-break above still stands.
    strict = [m for m in ranked if _lane_rules.clears_strict_floor(m, tier, pol, name)]
    relieved = [m for m in ranked if m not in strict]
    if strict and relieved:
        ranked = strict + relieved
    # agent-lanes-survive-one-provider >>
    # On a lane where every step is a tool call, a model with a gateway tool verdict goes ahead of one
    # without, inside each group above. The chain is filled by a depth-limited round-robin on this order,
    # and only afterwards does the lane sort "leads" from "unproven" - so three unverified models on
    # score (glm-5.3 and deepseek-v4.1-flash on nim time out through the gateway at 90 s,
    # north-mini-code is in no deployment) took every slot, and `openrouter/free` (3/3 through the
    # gateway) never reached the chain it was the only fit head for. Measured 2026-09-23. The final order
    # already puts unproven links after proven ones; this decides which models get into the chain at all.
    if _scoring.needs_tools(name, pol):
        called = [m for m in ranked if _evidence.big_for(m).get("tools_ok") is True]
        ranked = called + [m for m in ranked if not any(m is c for c in called)]
    # << agent-lanes-survive-one-provider
    # On a room lane the rating class comes first, so a verdict never lifts an
    # unrated route above a rated one (the sort is stable: every order above stands inside a class).
    if _scoring.is_loop(name, pol):
        ranked = sorted(ranked, key=lambda m: _scoring.quality_class(m, name, tier))
    # A lane ranked by latency above its floor (role `rank: [latency, floor]`) takes each provider's FASTEST route at or above the floor into its
    # chain, not its best scored one (a provider's slow flagship would otherwise take the provider's one slot): the routes of class 0 in the lane's
    # wait order, those with a gateway tool verdict still first where the lane needs tool calls.
    if _ordering.latency_ranked(name, pol):
        floor_ok = [m for m in ranked if _scoring.quality_class(m, name, tier) == 0]
        under = [m for m in ranked if not any(m is f for f in floor_ok)]
        if _scoring.needs_tools(name, pol):
            called = [m for m in floor_ok if _evidence.big_for(m).get("tools_ok") is True]
            floor_ok = _ordering.wait_order(name, called, pol) + _ordering.wait_order(name, [m for m in floor_ok if not any(m is c for c in called)], pol)
        else:
            floor_ok = _ordering.wait_order(name, floor_ok, pol)
        ranked = floor_ok + under

    # Round-robin by provider: best of each, then second best of each. Two links in a row never share a
    # service — that is what a fallback is for — but a good provider can appear more than once in a chain.
    by_provider = {}
    for m in ranked:
        by_provider.setdefault(m["provider"], []).append(m)
    order = sorted(by_provider, key=lambda p: _ordering.stable_key(by_provider[p][0], name))
    if _ordering.latency_ranked(name, pol):
        # ...and the providers take the chain's links in that order too: a provider whose best scored route is slow does not take a link before
        # one whose route is fast (`depth` cuts the round-robin, so the order of the providers decides who is in the chain at all).
        first = {p: next(i for i, m in enumerate(ranked) if m is rows[0]) for p, rows in by_provider.items()}
        order = sorted(by_provider, key=lambda p: first[p])
    # The bench speaks here, after the rating has done the sorting: anything that fails most of the
    # checkable tasks is dropped, and near-equal candidates are separated by how they did.
    def bench_ratio(m):
        b, c = m.get("bench"), m.get("checked") or 4
        return (b / float(c)) if b is not None and c else None

    kept = []
    for m in ranked:
        r = bench_ratio(m)
        if r is not None and r <= 0.34:
            print("   the benchmark rejected %-40s %s/%s tasks" % (m["id"][:40], m.get("bench"), m.get("checked")))
            continue
        kept.append(m)
    for i in range(len(kept) - 1):
        a, b = kept[i], kept[i + 1]
        ra, rb = bench_ratio(a), bench_ratio(b)
        if (ra is not None and rb is not None and rb > ra
                and abs((a.get("_score") or 0) - (b.get("_score") or 0)) < 0.03):
            kept[i], kept[i + 1] = b, a          # a tie on paper, decided by the tasks we ran
    ranked = kept
    return eligible_models, by_provider, order, rejected


def select(name, tier, pol, want, depth, eligible_models, by_provider, order, rejected):
    """Stage 2 of `chain_for`: fill `depth` links round-robin by provider from `by_provider` (emptied in place), after the primary's daily capacity,
    its per-minute token budget and the demotions that follow from them. Returns the picked rows, best first, no provider twice in a row while
    another is left."""
    # A primary must survive a day's work: a 50-requests-a-day service is a fallback, not a foundation. What a day's work is, is the role's to say
    # (`lane_rules.lane_need`); a role may let a model with a shorter allowance stand in the chain (`short_quota`) and a head only where it lets it lead.
    need, source = _lane_rules.lane_need(name, tier, pol, want)
    short = _scoring.role(name, pol)["short_quota"]
    if _scoring.is_loop(name, pol):
        for m in eligible_models:
            if _lane_rules.below_head_bar(m, _lane_rules.head_bar(name, need, pol, m), pol):
                m["_below_room_floor"] = True       # may sit in the chain, never leads a room lane (`head_blocked`)
    print("   the primary's capacity: from %d requests/day (%s)%s" % (need, source, "" if short == "none" else " - a model with less may stand in the chain until its allowance is spent" + (" and lead it" if short == "head" else "")))
    # The per-minute token budget: the primary has to fit several of our steps into a minute, otherwise the
    # cycle stalls on it. Gemini gives 250k/min while a long conversation's step weighs 70-90k — two or three
    # steps, and the cycle hits the wall in seconds. Fallbacks do not save it here: Google returns its 429
    # inside a 400, which LiteLLM does not recognise as a limit.
    need_steps = float((tier or {}).get("min_steps_per_minute", pol.get("min_steps_per_minute")) or 0)     # a lane of small calls states its own
    step_size = float((tier or {}).get("step_tokens") or _stores.step_tokens(pol))      # a lane of small calls states its own size
    if need_steps:
        for prov in list(by_provider):
            queue = by_provider[prov]
            tries = len(queue)
            while tries and queue:
                head = queue[0]
                tpm, _rpm = _limits.per_minute_limits(head, pol)
                if tpm and float(tpm) < need_steps * step_size:
                    weak = queue.pop(0)
                    weak["_low_tpm"] = int(tpm)
                    queue.append(weak)
                    print("   to the fallbacks %-38s %s tokens/min — %.0f of our steps need %d"
                          % (weak["id"][:38], tpm, need_steps, int(need_steps * step_size)))
                else:
                    break
                tries -= 1

    demoted = []
    # A small requirement does not justify demoting a model whose capacity is merely unknown. `measures()`
    # withholds the subscription's free-lane allowance from models with no published price, so their
    # capacity reads 0 — which is a guard against draining the purse over hundreds of calls, not a
    # measurement. At two calls a day it cost us the only model that passes 7/7 of our own tasks.
    grace = int((pol.get("unknown_capacity_grace") or 20))
    unknown_ok = need <= grace

    priced_need = max(need, _lane_rules.room_lane_min_daily(pol)) if _scoring.is_loop(name, pol) else need
    def capacity_blocks(m):
        cap = m.get("capacity") or 0
        # agent-lanes-survive-one-provider >>
        # What a busier lane already booked on this provider is not there for this one: `BOOKED` reached
        # the score and not this gate, so two heavy lanes could both be led from one 1,000-a-day account.
        booked = _state.BOOKED.get(m.get("provider"), 0)
        if cap and booked:
            cap = max(0, cap - booked)
        # << agent-lanes-survive-one-provider
        # A premium window is paced (quota-watch gives it a day's budget): a room lane's loop of hundreds of calls may plan on
        # `window_room_share` of it, so the rest of the day's budget stays for the lanes of one completion per call.
        if m.get("_paced") and _scoring.is_loop(name, pol) and cap:
            cap = int(cap * _lane_rules.window_room_share(pol))
        # a role that lets a shorter allowance stand keeps a FREE row where its rating puts it (`short_quota`); a priced one keeps the room bar (the purse rule)
        if cap >= (need if _lane_rules.free_row(m) else priced_need) or (cap and _lane_rules.stands_short(m, name, pol)):
            return False
        if unknown_ok and not m.get("capacity") and m.get("purse_unknown"):
            return False
        return True

    for prov in order:
        tries = len(by_provider[prov])
        while tries and by_provider[prov] and capacity_blocks(by_provider[prov][0]):
            weak = by_provider[prov].pop(0)
            weak["_low_capacity"] = True       # demoted on the daily allowance: do not lift it back
            by_provider[prov].append(weak)      # still fine deeper in the chain
            demoted.append((weak["id"], weak.get("capacity") or 0))
            tries -= 1
    if demoted:
        for mid, cap in demoted[:3]:
            print("   to the fallbacks %-40s %s requests/day, and the primary needs %s" % (mid[:40], cap, need))

    # agent-lanes-survive-one-provider >>
    # `main` removes every `midchain_unsafe` link behind the head. Counted here, two of `review`'s six
    # slots went to Gemini and were then cut, and the lane was written with four links - one of the two
    # left out was `openrouter/free`, its only head that passes every condition (2026-09-23). Such a link
    # stays in the list (it may still lead, and `one_head_per_provider` may promote it) but does not fill
    # a position.
    unsafe_here = set(pol.get("midchain_unsafe") or ()) if name not in _state.TOOLS_OPTIONAL_TIERS else set()    # one completion per call: nothing to carry across a switch

    def filled():
        return len([m for index, m in enumerate(picked) if index == 0 or m["provider"] not in unsafe_here])
    # << agent-lanes-survive-one-provider
    # A provider that may only lead (`midchain_unsafe`) has ONE place in the chain: it goes to the row of it that may lead, and a row the lane's head rules hold back
    # (no answer seen, a day too short for the lane, ...) goes behind. Demoting a model whose allowance was under the lane's need used to do that by accident; a
    # role that lets a short allowance stand (`short_quota`) must not leave the only place to a row that cannot lead (golden world: the lane fell to a model under its floor).
    for prov in unsafe_here & set(by_provider):
        by_provider[prov].sort(key=lambda m: bool(_ordering.head_blocked(m, name, pol)))
    picked = []
    while filled() < depth:
        added = False
        for prov in order:
            if not by_provider[prov]:
                continue
            if picked and picked[-1]["provider"] == prov:
                continue          # never the same service twice in a row
            picked.append(by_provider[prov].pop(0))
            added = True
            if filled() >= depth:
                break
        if not added:
            break

    # Scarce tier: nothing else is left, so allow the same service again rather than leave the chain short.
    if filled() < depth:
        leftovers = [m for prov in order for m in by_provider[prov] if prov not in unsafe_here]
        leftovers.sort(key=lambda m: _ordering.stable_key(m, name))
        for m in leftovers:
            if filled() >= depth:
                break
            picked.append(m)
            print("   (the same service twice in a row: %s — no other model passes the conditions)"
                  % m["id"][:44])
    if rejected:
        picked = picked or []
        for mid, prov, why in rejected[:4]:
            print("   rejected %-40s %-14s %s" % (mid[:40], prov, why[:60]))
    # Measurement can change the order; the primary has to be the best pick, not the first one considered.
    if picked:
        by_score = sorted(picked, key=lambda m: _ordering.stable_key(m, name))
        rebuilt = []
        for m in by_score:
            if rebuilt and rebuilt[-1]["provider"] == m["provider"]:
                placed = False
                for i in range(len(rebuilt) - 1, -1, -1):
                    if rebuilt[i]["provider"] != m["provider"] and (
                            i + 1 >= len(rebuilt) or rebuilt[i + 1]["provider"] != m["provider"]):
                        rebuilt.insert(i + 1, m)
                        placed = True
                        break
                if not placed:
                    rebuilt.append(m)
            else:
                rebuilt.append(m)
        picked = rebuilt
    return picked


def tail(name, tier, models, pol, picked):
    """Stage 3 of `chain_for`: the part of the chain that is not a free candidate. Splits `picked` into those fast enough to lead and the slow,
    adds the volume reserve and the unmeasured, and places the local floor last when it can serve the lane. Returns `(picked, slow)`: `slow` is
    what goes behind the local model (`finish` puts it there)."""
    floor_id = pol.get("local_floor")
    local = [m for m in models if provider_map.is_local(m["provider"])]
    used = {m["provider"] for m in picked}
    floor = None
    if local:
        named = [m for m in local if m["id"] == floor_id]
        floor = named[0] if named else sorted(local, key=lambda m: -(m.get("context") or 0))[0]

    # The local model is the yardstick: it never rate-limits, and anything slower than it has no business
    # being tried first. Measured in the logs at ~43 s; a candidate needing minutes goes behind it.
    local_ms = (floor or {}).get("latency") or pol.get("local_latency_ms") or 45000
    # agent-lanes-survive-one-provider >>
    # "Slower than the local model" means nothing on a lane the local model is removed from: on a tool
    # lane a floor that cannot call a tool is dropped below. Measured 2026-09-23: the floor is qwen3:4b
    # (catalogue latency 8.7 s, cannot call tools, absent from all four agent lanes), and
    # `nemotron-3-super` on nim - tools 1.0 through the gateway, 3.5 s per real step, 57,600 a day - was
    # marked unproven for a 10.5 s two-token probe and ranked below a head whose day was already booked
    # 1.6 times over. On such a lane the yardstick is the documented one (the policy's, else 45 s).
    if (floor is not None and _scoring.needs_tools(name, pol)
            and _evidence.big_for(floor).get("tools_ok") is not True):
        local_ms = pol.get("local_latency_ms") or 45000
    # << agent-lanes-survive-one-provider
    # A lane that waits for its answer (a head bound over the link timeout: `lane_roles.waits`; not `strong` and `reasoning`, a room waits on every step there) does not send a route to the tail for answering the probe slowly: a thinking model
    # takes 20 s over one word and 5 s over a real step; what its real calls take is read against the lane's own bound (`over_lane_bound`).
    patient = _ordering.lane_head_bound(name, pol) > _settings.LINK_TIMEOUT_SECONDS
    fast, slow = [], []
    for m in picked:
        # A tier where every step is a tool call does not put a model with no measured call ahead of the
        # local one: banning by name will not work, the catalogue holds 200 models and few have measurements.
        tools_needed = _scoring.needs_tools(name, pol)
        big = _evidence.big_for(m)
        # A tool call is a rate, not a yes/no: one attempt measures a coin toss. A model that calls the
        # tool in two cases out of three will waste a third of a hundred steps.
        rate = big.get("tools_rate")
        floor_rate = pol.get("min_tool_rate")
        # The threshold is split: to LEAD a tier a model needs 1.0 — one that
        # narrates instead of acting in one case out of three will waste a third of the steps. In the tail
        # of a chain it is still more useful than a paid or a local one, so `min_tool_rate_tail` is enough there.
        tail_rate = pol.get("min_tool_rate_tail")
        weak_tools = (floor_rate is not None and rate is not None and rate < float(floor_rate))
        tail_ok = (tail_rate is not None and rate is not None and rate >= float(tail_rate))
        tools_unknown = tools_needed and (big.get("tools_ok") is not True
                                          or (weak_tools and not tail_ok))
        if tools_needed and big.get("tools_ok") is True and weak_tools and tail_ok:
            m["_weak_tools"] = rate
        if tools_unknown:
            m["_tools_unknown"] = True
        size_matters = _eligibility.size_evidence_applies(tier, pol)
        # probe_slow comes from the catalog, _slow from a live verify pass: the same verdict from two places.
        # The probe is one call; it speaks only for a route real traffic has not timed (`evidence.timed`). Measured 2026-10-31: a catalogue
        # `probe_slow` kept a route with 2,840 answered calls (p50 3.3 s) `_unproven` and off the head of every lane that hurries.
        probed_slow = _evidence.timed(m) is None and (m.get("_slow") or m.get("probe_slow") or (m.get("latency") or 0) > local_ms)
        if ((not patient and probed_slow)
                or (size_matters and _evidence.big_unusable(m)) or tools_unknown):
            slow.append(m)
        else:
            fast.append(m)
    # The local 8B is the last hope, not the third link. The tail splits in two: "not measured"
    # (worse than the leaders, better than local) and "does not work at 30k" (worse than local). Both used to
    # sit behind the local one together, which is how the `plan` tier ended up led by it once the paid ones ran out.
    broken = [m for m in slow if _evidence.big_unusable(m)]
    unproven = [m for m in slow if m not in broken]
    for m in unproven:
        m["_unproven"] = True                     # in the chain, yes; at the head of a tier, no
    slow = broken
    picked = fast
    # A reserve is a model that does NOT pass the tier's threshold but has volume. If it does pass, it is an
    # ordinary candidate and may lead the tier: `minimax-m3` (agentic 64.4, score 0.79) was pushed to fourth
    # place behind `flash-lite` with 0.69 because of this — and twice over, as a candidate and as a reserve.
    reserve = _ordering.volume_reserve(name, tier, models, pol, picked + unproven)
    if reserve is not None:
        # Not for intelligence but for volume: when the daily quotas are spent, the day continues on a free
        # model with working calls rather than on the local 8B. It does not pass the tier's threshold and is not primary.
        print("   volume reserve: %-38s %s requests/day, the tool call is measured"
              % (reserve["id"][:38], reserve.get("capacity") or "?"))
        picked = picked + [reserve]
    # On a tier where every step is a tool call there is no place for the local model if it cannot make one:
    # qwen3:8b "calls" a tool as text (`{"function_name": ...}` in content), and the SDK sees an empty step.
    # Until now it was the floor of every chain and every conversation ended on it.
    # The unmeasured ones go after the reserve but before the local model: they may turn out to work.
    picked = picked + unproven
    needs_tools_here = _scoring.needs_tools(name, pol)
    floor_can_call = floor is not None and _evidence.big_for(floor).get("tools_ok") is True
    # The floor is chosen straight from
    # `local` above and never passes through `eligible()`, so its context is not checked anywhere else -
    # measured live as `review-static-fb5`/`arbiter-fb6`, both `ollama_chat/qwen3:4b` at
    # `max_input_tokens: 6144` on a lane that needs 128000. See `local_window_fits`.
    floor_fits = floor is None or _local.local_window_fits(name, tier, pol)
    # The local model could arrive both as an ordinary candidate and as the floor — in `reasoning` it took two
    # links and pushed a working NIM model below itself. We keep it once, and at the very bottom.
    picked = [m for m in picked if not provider_map.is_local(m.get("provider"))]
    barred_floor = _eligibility.capability_barred(floor, name, pol) if floor else ""
    if floor and (floor_can_call or not needs_tools_here) and floor_fits and not barred_floor:
        picked = picked + [floor]
    elif floor and barred_floor:
        print("   the local model is absent from this tier: %s" % barred_floor)
    elif floor and needs_tools_here and not floor_can_call:
        print("   the local model cannot call tools (%s) — it is absent from this tier" % floor["id"])
    elif floor and not floor_fits:
        print("   the local model's window (%d) is under this lane's %d tokens — it is absent from this tier"
              % (_settings.local_window()[0] - _settings.local_window()[1], _limits.request_tokens_for(tier, pol)))
    return picked, slow


def finish(name, tier, pol, picked, slow):
    """Stage 4 of `chain_for`: the order the lane is written in. Paid after free on a lane with a paid tail, `smart_first`, deeper for what a limit
    holds back, then `slow` behind the local model and a repeated id removed, each said. Returns the chain."""
    if _scoring.paid_tail(name, pol) and picked:
        # The volume reserve is free but not stronger than paid: its place is before the local model and after
        # the subscription. Otherwise the "free first" reordering lifted it to second place.
        # Being free does not cancel a daily allowance: a model with 20 requests must not lead a tier,
        # otherwise after the twentieth step every request first pays with an error and only then moves on.
        free_first = [m for m in picked if not _quota.row_paid(m, pol)
                      and not provider_map.is_local(m.get("provider"))
                      and not m.get("_reserve") and not m.get("_unproven")
                      and not m.get("_low_capacity") and not m.get("_weak_tools")
                      and not m.get("_low_tpm")]
        reserve_late = [m for m in picked if m.get("_reserve")]
        # Being free does not make an unmeasured model fit to lead a tier: after the measurement it may.
        unproven_late = [m for m in picked if m.get("_unproven") and not m.get("_reserve")]
        paid_after = [m for m in picked if _quota.row_paid(m, pol) and not m.get("_unproven")]
        local_last = [m for m in picked if provider_map.is_local(m.get("provider"))]
        # Unconditionally: a paid model does not lead a tier while any free candidate exists — even a slower
        # one, even one not fully measured. Otherwise, once Gemini was filtered out on its per-minute limit,
        # the subscription ended up at the head with a working NIM model standing right beside it.
        if not free_first:
            spare = [m for m in picked if not _quota.row_paid(m, pol) and not provider_map.is_local(m.get("provider"))]
            if spare:
                # Ranked by which rule the model breaks: the per-minute limit hurts most (the third step of a
                # minute is a refusal), the daily one less, and the volume reserve is our own bookkeeping.
                needs = _scoring.needs_tools(name, pol)
                # The quality floor is a floor for a HEAD: a model rated under it
                # (the volume reserve is one by definition; so was every `leads (11.2)` line of the 2026-10-06 check, with `min_quality` 55)
                # heads an agent lane only when no model that clears the floor is left to lead, and the plan says so. Below the floor a
                # model stays behind the ones that fit, as the overflow it is. Measured: a reserve authored 5 reviewed rooms, none ok.
                if _scoring.is_loop(name, pol):
                    fitting = [m for m in spare if _scoring.quality_class(m, name, tier) == 0]
                    if fitting:
                        spare = fitting
                best = min(spare, key=lambda m: (_ordering.chain_penalty(m, needs), _ordering.stable_key(m, name)))
                if _ordering.chain_penalty(best, needs):
                    print("   the least constrained of what exists leads: %s (%s)" % (
                        best["id"][:38],
                        "per-minute limit" if best.get("_low_tpm") else "daily allowance"))
                free_first = [best]
                paid_after = [m for m in picked if _quota.row_paid(m, pol)]
                unproven_free = [m for m in picked
                                 if m is not best and not _quota.row_paid(m, pol)
                                 and not provider_map.is_local(m.get("provider"))]
                print("   paid does not lead the tier: %s is ahead" % best["id"][:44])
        if free_first:
            # Paid catches what the free ones dropped — but does not carry a thousand steps a day. The local
            # model stays last: it never hits a limit, and it is the weakest thing we have.
            # Free comes before paid even when it is slower or less measured: a wasted step on a free model
            # costs seconds, while a step on a paid one costs money.
            weak_free = [m for m in picked if m.get("_weak_tools") and not _quota.row_paid(m, pol)]
            unproven_free = [m for m in unproven_late if not _quota.row_paid(m, pol)] + weak_free
            unproven_paid = [m for m in unproven_late if _quota.row_paid(m, pol)]
            # agent-lanes-survive-one-provider >>
            # A free link that is only short of a limit (tokens/min, the day's allowance left after busier
            # lanes booked it) may not lead, but it was not in any list here and vanished from the chain.
            limited_free = [m for m in picked if not _quota.row_paid(m, pol)
                            and not provider_map.is_local(m.get("provider"))
                            and not any(m is f for f in free_first)
                            and not m.get("_reserve") and not m.get("_unproven") and not m.get("_weak_tools")
                            and (m.get("_low_capacity") or m.get("_low_tpm"))]
            # << agent-lanes-survive-one-provider
            picked = (free_first + limited_free + unproven_free + paid_after + unproven_paid
                      + reserve_late + local_last)
    if picked and _scoring.paid_tail(name, pol):
        if _quota.row_paid(picked[0], pol):
            # The rule says: on this tier paid is only a safety net. If it leads anyway, the free pool is
            # empty today, and that has to be known out loud rather than discovered in the invoice at the
            # end of the month.
            print("   [!!] A PAID MODEL BECAME PRIMARY: %s — no free candidate passed today"
                  % picked[0]["id"])
    picked = _ordering.smart_first(name, tier, pol, picked)
    # On tiers without paid models the per-minute token rule still holds: the step is the same.
    if not _scoring.paid_tail(name, pol) and picked:
        # The local model has no quota at all, so formally it "fits" — but it is the weakest thing we
        # have, and its place is last, not ahead of Gemini.
        local = [m for m in picked if provider_map.is_local(m.get("provider"))]
        rest = [m for m in picked if not provider_map.is_local(m.get("provider"))]
        needs = _scoring.needs_tools(name, pol)
        ranked = sorted(rest, key=lambda m: (_scoring.quality_class(m, name, tier) if _scoring.is_loop(name, pol) else 0,
                                             _ordering.chain_penalty(m, needs), _ordering.stable_key(m, name)))
        if [m["id"] for m in ranked] != [m["id"] for m in rest]:
            moved = [m for m in rest if _ordering.chain_penalty(m, needs)]
            print("   deeper into the chain: %s" % ", ".join(
                "%s (%s)" % (m["id"].split("/")[-1][:24],
                             "does not call tools" if needs and (m.get("_weak_tools") or m.get("_tools_unknown"))
                             else "tokens/min" if m.get("_low_tpm")
                             else "daily allowance" if m.get("_low_capacity") else "reserve")
                for m in moved))
        picked = ranked + local
    picked = picked + slow
    # A repeat inside a chain eats a link: when a model has no quota, the tier hits the same wall twice
    # instead of trying the next one. We keep the first occurrence.
    unique, seen_ids = [], set()
    for m in picked:
        key = str(m.get("id"))
        if key in seen_ids:
            print("   repeat removed from the chain: %s" % key[:44])
            continue
        seen_ids.add(key)
        unique.append(m)
    picked = unique
    for m in slow:
        print("   to the tail, after the local one: %-38s %s" % (
            m["id"][:38],
            "does not answer at 30k, or answers wrongly" if _evidence.big_unusable(m)
            else "the tool call was never measured — `model-context-bench %s:%s`" % (m["provider"], m["id"])
            if m.get("_tools_unknown")
            else "we did not wait long enough" if (m.get("_slow") or m.get("probe_slow"))
            else "%d ms" % (m.get("latency") or 0)))
    return picked


def chain_for(name, tier, models, pol, depth=None, prober=None, store=None, timeout=30, force=False):
    """Primary plus fallbacks, each from a different provider, with the local model as the floor: the four stages in order.

    With a prober, a candidate has to answer before it earns a place: the whole point of the verify pass is
    that «best on paper» and «serving today» are different facts.
    """
    models = _eligibility.lane_pool(name, models, pol)
    want = (tier or {}).get("want") or "quality"
    if depth is None:
        depth = (tier or {}).get("depth") or pol.get("chain_depth") or 6
    eligible_models, by_provider, order, rejected = candidates(name, tier, models, pol, want, depth, prober=prober, store=store, timeout=timeout, force=force)
    picked = select(name, tier, pol, want, depth, eligible_models, by_provider, order, rejected)
    picked, slow = tail(name, tier, models, pol, picked)
    return finish(name, tier, pol, picked, slow)


# tests-on-model-plans-pure-selection-functions >>
# The reorders `main()` applies to `chain_for`'s output, one function each. A pass takes the lane (`lane`: what is the same for every pass - the
# name, tier, pool, policy, the probe settings, `full`, `heads_taken`, `answers`) and the chain so far, and returns the chain; `PASSES` is their order,
# which is the order of the planner's rules (the later one wins a conflict), so a new rule is a function and one line here.
def _score_the_top(lane, picked):
    """`--score`: the first `score_top` links the scorer has not scored are scored now (live calls; `scorer` is None in a preview)."""
    if lane.scorer is not None:
        for m in picked[:lane.score_top]:
            if m.get("bench") is not None or provider_map.is_local(m["provider"]):
                continue
            r = lane.scorer.score_model(m["provider"], m["id"], 90)
            m["bench"], m["checked"] = r["score"], r["checked"]
            print("   scored %-36s %s/%s in %d ms" % (
                m["id"][:36], r["score"], r["checked"], r["latency"]))
    return picked


def _cut_midchain(lane, picked):
    """The rule, where it means something: a provider that is unsafe mid-chain may lead a lane but may not sit behind one - a chain exists so
    that one provider's bad hour is survivable. A lane of one completion per call has no conversation to carry across a switch (the thing
    `midchain_unsafe` guards: tool-call identifiers), so it keeps every link: measured 2026-10-06, `review-static` lost its Gemini links to
    this cut while its head answered in 98-178 s."""
    name, pol = lane.name, lane.pol
    unsafe = set(pol.get("midchain_unsafe") or ()) if name not in _state.TOOLS_OPTIONAL_TIERS else set()
    if unsafe and len(picked) > 1:
        head, behind = picked[:1], [row for row in picked[1:] if row.get("provider") not in unsafe]
        if len(behind) != len(picked) - 1:
            print("   %s: %d fallback position(s) dropped - midchain_unsafe %s"
                  % (name, len(picked) - 1 - len(behind), ", ".join(sorted(unsafe))))
        picked = head + behind
    return picked


def _reorder(lane, picked):
    """No fitness pass: an `agent_unfit` model or one whose tool call was measured failing is not in this lane's candidates at all
    (`capability_barred`), so no reorder here can lift one. Adjacency first, the head rule, adjacency once more."""
    name, pol, full = lane.name, lane.pol, lane.full
    picked = _ordering.spread_providers(name, picked)
    picked = _lane_order.quality_order(name, picked, pol)
    picked = _heads.one_head_per_provider(name, picked, lane.heads_taken, pol, pool=full)
    picked = _ordering.spread_providers(name, picked, pol)
    # the-planner-reads-a-heads-latency-tail: then adjacency behind the new -fb1, the head left alone
    second = _ordering.fast_second(name, picked, pol)
    if second is not picked:
        picked = second[:1] + _ordering.spread_providers(name, second[1:], pol)
    picked = _ordering.busy_fallback(name, picked, full, pol)
    return picked


def _widen(lane, picked):
    """A room lane is never left on one deployment while a candidate exists. Probed
    like every other link when a prober is given (a refused one stays out)."""
    name, tier, pol = lane.name, lane.tier, lane.pol
    if _scoring.is_loop(name, pol) and picked:
        picked, relaxed, dropped = _stability.widen_lane(name, tier, lane.models, pol, picked, verify=lane.answers)
        _stability.widen_report(name, picked, relaxed, dropped)
    return picked


def _settle(lane, picked):
    """Quality within the latency bound, ties settled the way a re-plan on its own output gives back, speed relaxed before quality where the lane says so."""
    name, tier, pol = lane.name, lane.tier, lane.pol
    picked = _ordering.single_shot_order(name, picked, pol)       # quality within the latency bound
    picked = _stability.settle_ties(name, tier, picked, pol)       # a re-plan on its own output must give it back
    if _scoring.is_loop(name, pol) and _ordering.relax_first(name, pol) == "speed":
        picked = _ordering.slow_over_weak(name, tier, picked, lane.full, pol)   # speed is relaxed before quality, where the lane says so
    return picked


def _hold(lane, picked):
    name, tier, pol = lane.name, lane.tier, lane.pol
    if name in _state.URGENT:                                  # a caller measured it dead: nothing is held, the dead head does not lead
        picked = _stability.urgent_order(name, picked)
    else:                                               # last: a live member leaves for a reason, not a swing; the head hold runs inside, once
        picked = _stability.hold_members(name, tier, picked, lane.models, pol,
                                         lead=lambda chain: _stability.hold_head(name, tier, chain, pol, lane.heads_taken))
        picked = _ordering.measured_head_first(name, tier, picked, pol)
        # a head that works keeps it for its tenure; `counted`: the provider this lane's head is counted on so far (this run's HEAD_COUNT delta)
        counted = next((p for p, n in _state.HEAD_COUNT.items() if n > lane.counts_before.get(p, 0)), None)
        picked = _stability.keep_head_tenure(name, tier, picked, pol, lane.heads_taken, counted=counted)
    return picked


def _kept_apart(lane, picked):
    """The test `room_start_fit` leaves a row out by on a lane kept apart from others (role `apart_from`): the row is the model that heads, or really
    serves, one of those lanes (`lane_order.apart_models`, the reading `keep_apart` uses). None when the lane is kept apart from nothing."""
    apart = [other for other in _scoring.role(lane.name, lane.pol)["apart_from"] if other != lane.name]
    taken = _lane_order.apart_models(apart, rows=picked) if apart else {}
    return (lambda row: _lane_order.model_key(row) in taken) if taken else None


def _room_start_fit(lane, picked):
    """The rows of `picked` a new room of this lane may start on (`stability.room_start_fit`), [] when the policy spreads no room of it (then nothing
    else is read: the mode `off` plans exactly as before)."""
    if not room_start.covers(lane.name, lane.pol):
        return []
    tier = getattr(lane, "tier", None) or _lane_rules.lane_tier(lane.name, lane.pol)
    return _stability.room_start_fit(lane.name, tier, picked, lane.pol, kept_apart=_kept_apart(lane, picked))


def _serve(lane, picked):
    """After the hold, so a held head cannot undo it: a head that did not serve (under half of the lane's successful calls in 24 h) gives way to the
    model that did. A caller that measured the lane dead (`--urgent`) has already replaced its head: nothing is judged by a log of the dead one. On a
    lane whose rooms start on any link of its fit set (`room_start`) the head is held to its share of the set, and the set, not one model, serves the lane."""
    if lane.name in _state.URGENT:
        return picked
    return _served.demote_non_serving_head(lane.name, picked, lane.pol, fit=_room_start_fit(lane, picked))


def _apart(lane, picked):
    """After the hold and the served check, so neither undoes it: a lane kept apart from another lane's head (role `apart_from`) does not take that model."""
    return _lane_order.keep_apart(lane.name, lane.tier, picked, lane.pol, pool=lane.full, heads_taken=lane.heads_taken)


def _audition(lane, picked):
    """Last of all, so no reorder above can lift an audition: it is never the head."""
    name, tier, pol = lane.name, lane.tier, lane.pol
    if _scoring.is_loop(name, pol) and picked:
        picked = _audition_mod.add_auditions(name, tier, lane.models, picked, pol, verify=lambda m: lane.answers(m, unprobed_ok=True), queued=lane.queued)
    return picked


def _favoured(lane, picked):
    """After the auditions, before the last clean-up: the owner's live favours lead their lanes (`favour.place`), whatever the rating says."""
    return _favour.place(lane.name, lane.tier, lane.models, picked, lane.pol)


def _one_per_model(lane, picked):
    """No two links of one chain are one deployment (`limits.deployment_id`: the same endpoint, key and model under two spellings): the first
    stays. The pool carries one row per deployment already (`limits.one_per_deployment`); this holds for a row a later pass brought in."""
    seen, out = set(), []
    for row in picked:
        key = _limits.deployment_id(row)
        if key in seen:
            print("   %s: %s is the same deployment as a link ahead of it - removed" % (lane.name, str(row.get("id"))[:44]))
            continue
        seen.add(key)
        out.append(row)
    return out


PASSES = (_score_the_top, _cut_midchain, _reorder, _widen, _settle, _hold, _serve, _apart, _audition, _favoured, _one_per_model)


def _book(lane, picked, usage_now):
    """What the finished chain says and costs: the head under the quality floor, and the day's requests the lane now books on its providers - the
    head's provider all of it, or, on a lane whose rooms are spread (`room_start`, the mode the policy picks by), each link of its fit set its share of
    the lane's new rooms (`start_weights.shares`: its weight's share, under `thompson` the share its draws win) of it (`ordering.lane_booking` per link). The
    fit set and its weights are kept for the write (`state.ROOM_START`: `writer.stamp_room_start`)."""
    name, tier, pol, full = lane.name, lane.tier, lane.pol, lane.full
    below = _ordering.below_floor_head(name, tier, picked)
    if below:
        print("   [!!] %s: NO model that clears the quality floor (%s) is free to lead - %s (%s) heads it instead; %s; it stays an "
              "overflow whenever one does" % (name, below[0], str(picked[0].get("id"))[:40], below[1],
                                              _ordering.floor_reason(name, tier, full, pol)))
    _state.ROOM_START.pop(name, None)
    if not picked:
        return
    starts = _start_weights.weights(name, tier, _room_start_fit(lane, picked), room_start.settings(pol)["favour_share"])
    mode = room_start.settings(pol)["mode"]
    by = room_start.picks_by(mode, pol)
    shares = _start_weights.shares(starts, by)
    if starts:
        _state.ROOM_START[name] = {"by": by, "links": {_limits.candidate_key(row): weights for row, weights in starts}}
        told = shares if by == "thompson" else _start_weights.shares(starts, "thompson") if mode == "thompson" else [None] * len(starts)
        print("   room start (%s%s): %d links a new room may start on - %s" % (
            mode, "" if by in (mode, None) else ", picks as %s" % by, len(starts),
            ", ".join("%s (%s) %s" % (str(row.get("id"))[:32], row.get("provider"), _start_weights.words(weights, share))
                      for (row, weights), share in zip(starts, told))))
    elif room_start.covers(name, pol) and by:
        left = [(row, bar) for row, bar in _stability.room_start_bars(name, tier, picked, pol, kept_apart=_kept_apart(lane, picked)) if bar]
        print("   room start (%s): not spread - fewer than two links a new room may start on; every room starts on %s%s" % (
            mode, str(picked[0].get("id"))[:32],
            "".join("\n      out: %s - %s" % (str(row.get("id"))[:32], bar) for row, bar in left)), file=sys.stderr)   # stderr: the run's stdout (and its goldens) is unchanged
    if sum(shares) <= 0:
        prov0 = picked[0]["provider"]
        booked = _ordering.lane_booking(picked[0], int(usage_now.get(name) or 0), pol)
        _state.BOOKED[prov0] = _state.BOOKED.get(prov0, 0) + booked
        if usage_now.get(name):
            print("   reserved at %s: %d requests/day (%d in total)%s"
                  % (prov0, booked, _state.BOOKED[prov0],
                     "" if booked == int(usage_now[name]) else " - the lane needs %d, one lane books at most %d%% of a band"
                     % (int(usage_now[name]), round(_ordering.lane_booking_share(pol) * 100))))
        return
    demand = int(usage_now.get(name) or 0)
    for (row, _weights), share in zip(starts, shares):
        booked = _ordering.lane_booking(row, int(round(demand * share)), pol)
        provider = row["provider"]
        _state.BOOKED[provider] = _state.BOOKED.get(provider, 0) + booked
        if demand:
            print("   reserved at %s: %d requests/day (%d in total) - %.0f%% of the lane's %d, the share of its new rooms %s starts"
                  % (provider, booked, _state.BOOKED[provider], 100 * share, demand, str(row.get("id"))[:32]))


def plan_lane(name, tier, models, pol, prober=None, store=None, timeout=30, force=False,
              scorer=None, score_top=3, usage_now=None, heads_taken=None, queued=()):
    """The chain one tier actually ends up with: `chain_for`, then every reorder `main()` applies
    afterwards - the midchain-unsafe cut, fitness, one head per provider, adjacency, and the head's
    latency tail (`PASSES`, in order). `main()` used to inline all of this in its per-tier loop, which meant a test could
    only see `chain_for` on its own - never the thing the config actually gets, since three more
    passes run on its output before a chain is final. Pulled out so a test can ask "what does the
    planner hand this tier" once, in one call, instead of re-typing the pipeline by hand and drifting
    from it the next time `main()` changes.

    Returns `(picked, full)` - `full` is the chain before `midchain_unsafe` cut any position, which
    `main()` needs for `LANE_SUMMARY`'s `others` list. Only the reorder passes vary by call; `BOOKED`
    and `heads_taken` are shared, mutable state across every lane a caller plans in one pass, exactly
    as `main()`'s own loop shares them.
    """
    usage_now = usage_now if usage_now is not None else {}
    heads_taken = heads_taken if heads_taken is not None else set()
    _lane_rules.note_lane_modes(name, tier)
    _state.NO_HEADROOM.pop(name, None)
    if prober is None:
        prober = _evidence.StoredProbes()          # a run that makes no call still reads the verdicts a verifying run stored
    picked = chain_for(name, tier, models, pol, prober=prober, store=store, timeout=timeout, force=force)
    full = list(picked)                    # agent-lanes-survive-one-provider: before any position is cut

    def _answers(m, unprobed_ok=False):
        r = prober.probe_cached(m["provider"], m["id"], timeout=timeout, force=force, store=store)
        return bool((unprobed_ok and r.get("unprobed")) or r.get("ok") or r.get("slow")
                    or _evidence.probe_failure_kind(r.get("error") or "") == "busy")
    lane = types.SimpleNamespace(name=name, tier=tier, models=models, pol=pol, scorer=scorer, score_top=score_top, full=full,
                                 heads_taken=heads_taken, answers=_answers, queued=queued, counts_before=dict(_state.HEAD_COUNT))
    for one_pass in PASSES:
        picked = one_pass(lane, picked)
    _book(lane, picked, usage_now)
    return picked, full

__all__ = ['chain_for', 'plan_lane']
