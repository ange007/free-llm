"""`modelplan.preview` - the read-only phases of one planner run, each a function of the `Run` (`state.Run`) that the phase before it filled: `dry_run` (`--dry-run CONFIG`), `gather` (what the run reads: catalogue, policy, who is paused, refusing, marked, spent or scarce), `build_pool` (the rows the lanes plan from), `prepare_plan` (prober, scorer, demand), `plan_lanes` (one chain per lane, each said), `plan_marked` (the lead lane and the last-chance queue), `lane_report` (absent providers, agent-lane heads) and `check` (`--check`). A phase returns None to go on or an exit code to stop. Nothing here writes the config. Level 9: it may import levels 0-8 and not `write`, the other module of its level.
"""

import json
import os
import time
import gateway_store
import lane_policy
import lane_roles
import plan_gate
import provider_map
from gateway_store import lane_chain
try:
    import free_tier                      # a free tier behind a card: which models are free once an account answers, and its limits
except ImportError:                   # the models stay as the registry's `free` says
    free_tier = None
try:
    import plan_limits                    # what each model's own 429s said its plan gives
except ImportError:                   # the planner then plans by its declared capacities, and says so
    plan_limits = None
try:
    import capability_carry               # tool calling inherited from the same model elsewhere, and its one probe
except ImportError:                   # an inherited model is then never confirmed, so no lane that needs tool calls takes it
    capability_carry = None

from modelplan import chain as _chain
from modelplan import eligibility as _eligibility
from modelplan import evidence as _evidence
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import local as _local
from modelplan import marked as _marked
from modelplan import ordering as _ordering
from modelplan import outcome_rank as _outcome_rank
from modelplan import quota as _quota
from modelplan import report as _report
from modelplan import scoring as _scoring
from modelplan import served as _served
from modelplan import settings as _settings
from modelplan import stability as _stability
from modelplan import state as _state
from modelplan import stores as _stores
from modelplan import writer as _writer


def gather(run):
    """What the run reads before it plans: the catalogue, the policy, the lanes, who is paused, refusing, marked, spent or scarce, and so what is enabled."""
    args = run.args
    # Writing from stale data is exactly how a model returning 404 became a primary: the catalogue says it
    # exists, and only a live call says it answers.
    if args.write and not args.verify and not args.no_verify:
        args.verify = True
        print("  writing into the live config -> verifying the candidates with live calls")

    if not os.path.exists(_settings.CATALOG):
        print("No %s — run `model-catalog` first." % _settings.CATALOG)
        return 1
    cat = provider_map.rename_tree(gateway_store.read_json(_settings.CATALOG, strict=True))    # a basket still filed under a former name (registry `aliases`) is the account it names
    pol = _stores.load_policy()
    _state.POLICY_CACHE.update(pol)
    lp = _stores.load_module("latency_plan", _stores.installed("latency_plan.py"))    # the latency rules; None: nothing latency-driven happens
    tiers = pol.get("tiers") or {}
    if not tiers:
        print("%s has no `tiers` section — there is nothing to plan." % gateway_store.POLICY)
        return 1
    for lane in _lane_rules.default_lanes(pol, tiers):
        print("  lane %s: not in the policy - planned from the default (%s)" % (lane, json.dumps(_settings.DEFAULT_TIERS[lane], sort_keys=True)))
    lane_roles.variant_tiers(pol, tiers)                          # the variants of a lane the defaults just added (`load_policy` did those of the policy's own)
    for lane, spec in tiers.items():
        _lane_rules.note_lane_modes(lane, spec)
    _state.TOOLS_OPTIONAL_TIERS.update(lane_roles.lanes_where(pol, "tools", False))     # a policy `roles:` entry may make one so too

    # Which providers already lead an agent lane this pass, so the next lane picks a different one.
    HEADS_TAKEN = set()
    enabled = set(pol.get("enabled") or [])
    on_pause = _quota.paused_now(pol)
    for basket, rule in _quota.quota_pauses().items():       # a quota 402 is a pause with a return time
        on_pause.setdefault(basket, rule)
    if on_pause:
        # The provider stays in `enabled` so that it is not forgotten; it is removed from the planning.
        for name, rule in sorted(on_pause.items()):
            if name in enabled:
                print("  paused until %s: %s — %s"
                      % (rule.get("retry_after") or "?", name, rule.get("reason") or "the window is spent"))
                if rule.get("needs_owner"):
                    print("    waits for the owner%s; next check %s"
                          % ((": " + rule["owner_reason"]) if rule.get("owner_reason") else "", rule["check_at"])
                          + ((" - " + rule["billing_url"]) if rule.get("billing_url") else ""))
                elif rule.get("derived"):
                    print("    back at %s / next check %s" % (rule["back_at"], rule["check_at"]))

    # And a provider that is answering every request with a permanent refusal. Measured today: cerebras
    # returns `402 Payment required` on every model, and the planner proposed one of them as the head of
    # three agent lanes because only one of them happened to have a probe entry.
    broken_providers = _quota.failing_providers()
    # Two strengths of evidence, one rule each, under every name an account goes by:
    #   * out of the planning - paused (a window with a return time) or its key refused (`key_invalid_providers`): a fact about the ACCOUNT.
    #     Nothing below brings it back: not the paid switch, not a last-chance or lead mark.
    #   * failing (`failing_providers` beyond an invalid key) - the provider state's verdict, read from the calls of its probe models: a
    #     provider only the panel's free list (`enabled`) names leaves the planning; one the owner's paid switch or a mark names stays, and each
    #     of its models is judged by its own verdicts (probe, triage, learned limits). Measured 2026-11-01 on one gateway: a provider "failing"
    #     with 403 answered 200 to a direct call of another model on the same key, its account's allowance untouched.
    out = {name for basket in set(on_pause) | set(_quota.key_invalid_providers()) for name in provider_map.account_names(basket)}
    failing = {name for basket in broken_providers for name in provider_map.account_names(basket)}
    paid_providers = _quota.paid_accounts(pol)
    marked_names = set()
    if _marked.last_chance() is not None and _marked.last_chance_baskets(pol):
        marked_names |= _marked.last_chance().names_of(pol, _marked.last_chance_registry())
    if _marked.lead() is not None and _marked.lead_baskets(pol):
        marked_names |= _marked.lead().names_of(pol, _marked.last_chance_registry())
    for basket, why in sorted(broken_providers.items()):
        names = provider_map.account_names(basket)
        if names & out or not names & (paid_providers | marked_names):
            if names & (enabled | paid_providers | marked_names):
                print("  %s is refusing everything (%s) - out of the planning until that changes" % (basket, why))
        else:
            print("  %s fails its probe models (%s) - planned still: its paid switch or a mark names it, and each model is judged by its own "
                  "verdicts" % (basket, why))
    enabled -= out | failing
    enabled |= paid_providers - out
    # paid-money-is-spent-only-by-an-explicit-last-rung >>
    # A provider marked last-chance is planned for the `last-chance` lane whether or not `enabled` lists it:
    # the mark is the owner's instruction. It is still out of the planning when it is paused or its key is refused (`out`).
    lc_names = set()
    lc_broken = _marked.last_chance_broken(pol)
    if lc_broken:
        print("  [!!] %s" % lc_broken)
        return 1
    if _marked.last_chance() is not None and _marked.last_chance_baskets(pol):
        lc_names = _marked.last_chance().names_of(pol, _marked.last_chance_registry())
        enabled |= lc_names - out
        print("Last chance (queue order): %s" % ", ".join(
            "%d %s" % (n + 1, b) for n, b in enumerate(_marked.last_chance_baskets(pol))))
    _state.NO_FREE_LANES.clear()
    # << paid-money-is-spent-only-by-an-explicit-last-rung
    # a-presiding-service-for-planning-and-review >>
    # A provider marked lead is planned for the lane `lead` whether or not `enabled` lists it (the mark is the
    # owner's instruction; it is out when paused or its key is refused). One that no ordinary lane plans from stays out
    # of every ordinary lane: the mark opens the lane `lead`, not the room lanes.
    lead_names, lead_only = set(), set()
    if _marked.lead() is not None and _marked.lead_baskets(pol):
        lead_names = _marked.lead().names_of(pol, _marked.last_chance_registry())
        lead_only = lead_names - enabled
        enabled |= lead_names - out
        print("Lead (presiding service, order): %s" % ", ".join(
            "%d %s" % (n + 1, b) for n, b in enumerate(_marked.lead_baskets(pol))))
    # << a-presiding-service-for-planning-and-review
    # A used-up quota window places no NEW member of the account in any lane until its reset (`spent_quotas`: the same quota
    # state the gateway's quota gate drops the models by at call time); a LIVE member stays listed while the lane has an
    # unspent one (`hold_members`), and only a lane left with none takes a substitute. A lane the proposal empties is
    # refused as any empty lane is. The reset passes, the state says nothing, and the next plan (`quota-replan` runs one
    # at the reset) may place the models again.
    _state.QUOTA_ROWS.clear()                                # this run's quota state, read once (quota-watch writes it)
    quota_spent = _quota.spent_quotas()
    for basket, hit in sorted(quota_spent.items()):
        until, why = hit[0], hit[1]
        if basket in enabled:
            print("  %s has a used-up quota window (%s) until %s — its %smodels are in no lane until then"
                  % (basket, why, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(until)), _quota.SCOPE_WORDS[_quota.spent_scope(hit)]))
    # A scarce allowance is in no room lane, and is the last link
    # of the lanes it is a member of (`lead:` / `last_chance:`); see `scarce_baskets`.
    scarce_set = _quota.scarce_baskets(pol)
    scarce = {name for basket in scarce_set for name in provider_map.names_of(basket)}
    for basket in sorted(scarce_set & enabled):
        print("  %s is scarce (a small monthly count of requests): in no room lane; the last link of %s"
              % (basket, ", ".join(lane for lane, names in ((_settings.LEAD_LANE, lead_names), (_settings.LAST_CHANCE_LANE, lc_names))
                                   if provider_map.names_of(basket) & names) or "no lane - it is a member of none"))
    run.inputs.cat, run.inputs.pol, run.inputs.lp, run.inputs.tiers, run.inputs.heads_taken, run.inputs.enabled, run.inputs.on_pause, run.inputs.broken_providers, run.inputs.paid_providers, run.inputs.lc_names, run.inputs.lead_names, run.inputs.lead_only, run.inputs.quota_spent, run.inputs.scarce = cat, pol, lp, tiers, HEADS_TAKEN, enabled, on_pause, broken_providers, paid_providers, lc_names, lead_names, lead_only, quota_spent, scarce
def build_pool(run):
    """The rows the lanes plan from: the catalogue of the enabled services, priced, capped, split into the ordinary pool, the last-chance queue, the lead lane and the scarce."""
    args = run.args
    cat, enabled, lc_names, lead_names, lead_only, paid_providers, pol, quota_spent, scarce, tiers = run.inputs.cat, run.inputs.enabled, run.inputs.lc_names, run.inputs.lead_names, run.inputs.lead_only, run.inputs.paid_providers, run.inputs.pol, run.inputs.quota_spent, run.inputs.scarce, run.inputs.tiers
    free_providers = set(pol.get("free_providers") or [])
    capacity = pol.get("capacity") or {}
    # per-model caps where the provider's number is not one number: Gemma 14 400/day, Gemini ~500
    per_model = pol.get("model_capacity") or {}

    def cap_for(prov, mid):
        return _limits.capacity_for(prov, mid, per_model, capacity)
    # the wizard's local picks are a filter, not a hint: an unticked model must not appear in a chain
    allowed_local = set(pol.get("local_models") or [])
    models = []
    _state.LEARNED.clear()
    if plan_limits is None:
        print("  [!!] plan_limits.py not found: capacities are the declared ones, learned limits are not read")
    else:
        _state.LEARNED.update(plan_limits.load())
    not_on_plan, overridden, unserved, priced_off, lanes_off, spent_out = [], [], [], {}, {}, {}
    observed = []
    _state.AUDITIONED.clear()
    _state.QUOTA_KINDS.clear()
    paced = _quota.paced_names()
    paid_names = set().union(*[provider_map.names_of(name) for name in paid_providers]) if paid_providers else set()   # both names of an account
    for prov, items in (cat.get("models") or {}).items():
        if prov not in enabled:
            continue
        _pool_rows(items, allowed_local, pol, prov, cap_for, paced, paid_names, priced_off, lanes_off, scarce, quota_spent, spent_out, models, free_providers, unserved, not_on_plan, observed, args, overridden)
    # One row per deployment: two ids one endpoint and one key accept for one model are one route (the second is `_same_as` of the first, and its
    # evidence is read with the first's). Two rows of one deployment in a chain share a key's limit and fail together: no fallback at all.
    models = _limits.one_per_deployment(models, lambda line: print("  " + line))
    _report._say_pool(models, enabled, spent_out, priced_off, lanes_off, overridden, observed, unserved, not_on_plan)
    models = _settle_models(models, args)
    models, scarce_pool, lead_tail, queue_tail, lead_pool, lc_models = _split_pools(models, scarce, lead_only, lead_names, lc_names, pol)
    _lane_rules._say_lane_rules(models, pol, tiers)
    have = set((cat.get("models") or {}).keys())
    missing = sorted(enabled - have)
    for line in _report.catalogue_notes(missing, enabled, paid_providers, free_providers, models, pol):
        print(line)
    if not models:
        print("  The catalogue holds no model from the allowed services, so there is nothing to plan.")
        # An empty free catalogue is an
        # alert, never a reason to plan with what is left. The lanes are not touched.
        print("  [!!] no free model for any lane: check the catalogue/probe")
        if args.write:
            _stores.notify_warn("model-plan: no free model for any lane: check the catalogue/probe. Every lane was left "
                        "as it was, and nothing was moved onto a paid provider.", "no-free-model")
        return 1
    print()
    run.pool.have, run.pool.lc_models, run.pool.lead_pool, run.pool.lead_tail, run.pool.models, run.pool.queue_tail, run.pool.scarce_pool = have, lc_models, lead_pool, lead_tail, models, queue_tail, scarce_pool
def _settle_models(models, args):
    """Ratings and tool verdicts, then the rows of an account whose quota window is used up leave the pool, and the providers whose tool calling is settled model by model are noted."""
    _scoring.backfill_ratings(models)          # a near key in the index, never a guess
    # Tool calling a model inherited from the same model at another provider is "likely": the stored probe verdicts decide at once, and a
    # verifying run (`--verify`, which `--write` turns on; not `--check`, not `--no-verify`) asks the ones still without, one tiny request each, within each provider's day. A preview asks nobody.
    if capability_carry is not None and plan_limits is not None:
        asking = args.verify and not args.check and not args.no_verify     # `--write` turns `verify` on above: a preview asks nothing
        capability_carry.settle(models, _state.LEARNED, time.time(), ask=capability_carry.ask_live if asking else None,
                                commit=capability_carry.committer(_state.LEARNED))
    # An account whose quota window is used up places no NEW member (the rows leave the pool every lane plans from, here, after the
    # ratings and tool verdicts they need), but a live member of its stays listed: the quota gate drops it at call time and
    # `lane_wait` waits for the reset, so taking it out and bringing it back is two restarts for nothing (`hold_members`).
    _state.SPENT_ROWS[:] = [m for m in models if m.get("_spent")]
    models = [m for m in models if not m.get("_spent")]
    # The providers whose tool calling is settled one model at a time (a model inherited its tools from the same model elsewhere,
    # or a confirming probe has a verdict under the provider's key): a room lane takes only the models shown to call tools there.
    _state.PROBE_REGIME.clear()
    _state.PROBE_REGIME.update(str(m.get("provider") or "") for m in models if m.get("tools_inherited_from") or m.get("_tools_confirmed"))
    _state.PROBE_REGIME.update(str(row.get("provider") or "") for row in ((_state.LEARNED.get("models") or {}).values())
                        if isinstance(row, dict) and row.get("tools") is not None)
    _state.PROBE_REGIME.discard("")
    return models
def _split_pools(models, scarce, lead_only, lead_names, lc_names, pol):
    """Split the pool: the scarce rows leave every room lane, the lead lane takes copies of its own, the last-chance queue its own."""
    # A scarce provider's rows leave the pool every room lane
    # plans from, member or not, and before the member pools are taken, so its rows reach a lane only as that lane's
    # tail - never also through the marked path (`lead_pool`, `lc_models`), which would place them twice.
    scarce_pool = [m for m in models if str(m.get("provider") or "") in scarce]
    if scarce_pool:
        models = [m for m in models if str(m.get("provider") or "") not in scarce]
        print("  %d of them are scarce (%s): kept out of every room lane" % (len(scarce_pool), ", ".join(
            sorted({str(m.get("provider")) for m in scarce_pool}))))
    lead_tail = [dict(m) for m in scarce_pool if str(m.get("provider") or "") in lead_names]
    queue_tail = [dict(m) for m in scarce_pool if str(m.get("provider") or "") in lc_names]
    # The lead providers' rows are the
    # lane `lead`'s own (copies, so no ordinary lane's scoring touches them), taken before the last-chance
    # split so a provider marked both keeps its priced rows here as well; a lead-only provider's rows then
    # leave the pool every ordinary lane plans from.
    # A provider `lanes:` names offers the strong lane only the price classes it set to `strong_last`; the others compete as any row.
    lead_pool = [dict(m) for m in models if str(m.get("provider") or "") in lead_names
                 and lane_policy.lead_marked(pol, str(m.get("provider") or ""), _quota.free_class(m)) is not False]
    if lead_only:
        models = [m for m in models if str(m.get("provider") or "") not in lead_only]
    # From here on `models` is what
    # the ordinary lanes plan from; a marked provider's rows are in `lc_models` and nowhere else.
    models, lc_models = _marked.split_by_last_chance(models, pol)
    # The rows of a used-up account (`SPENT_ROWS`, set aside above) are what `hold_members` puts a live member back from: they pass the same doors
    # as `models` - scarce, lead-only, last-chance - or a marked provider's row walks back into a room lane through them. Measured 2026-10-26 on one
    # gateway: a marked provider's spent row was held in `review` and `plan` in place of another provider's live link, and the writer's last-chance
    # guard refused every write for twelve hours.
    spent = [m for m in _state.SPENT_ROWS if str(m.get("provider") or "") not in scarce and str(m.get("provider") or "") not in lead_only]
    _state.SPENT_ROWS[:] = _marked.split_by_last_chance(spent, pol)[0]
    if lc_models:
        print("  %d of them belong to the last-chance queue and are kept out of every other lane"
              % len(lc_models))
    return models, scarce_pool, lead_tail, queue_tail, lead_pool, lc_models
def _pool_rows(items, allowed_local, pol, prov, cap_for, paced, paid_names, priced_off, lanes_off, scarce, quota_spent, spent_out, models, free_providers, unserved, not_on_plan, observed, args, overridden):
    """The rows of one provider's catalogue that the lanes may plan from: priced, capped, with the paid switch and the lane setting applied."""
    for m in items:
        if provider_map.is_local(prov) and allowed_local and m["id"] not in allowed_local:
            continue
        # A row is free only on a stated price of zero or the account's own allowance kind
        # (`settled_free`); a row with no stated price on an account nobody called free is paid, never free by default.
        # A row the provider PRICED stays priced whatever the account is.
        # An `included` row is prepaid by a subscription (model-catalog): not free, so the plan's switch gates it like a priced
        # row; while the switch is on it costs nothing per call and plans as it always has (free here means "costs the lane nothing").
        tier_spec = _quota.free_tier_of(prov, m.get("id")) if not m.get("free") else None
        if tier_spec is not None:
            # A model the registry lists as free behind a payment method, on an account a call has shown to answer: free within the tier's limits.
            m["free"], m["_free_tier"] = True, True
        if m.get("included") and not m.get("free"):
            if prov not in paid_names and not provider_map.is_local(prov):
                priced_off[prov] = priced_off.get(prov, 0) + 1
                continue
            m["free"], m["_prepaid"] = True, True
        elif m.get("free") is None:
            m["free"] = _quota.settled_free(m, prov, free_providers)
        # Paid is a property of the row (`lane_policy.paid_row`): a row of a paid account carries its price class, worked out once here (`quota.row_paid` reads it).
        m.pop("_price_class", None)
        if prov in paid_names and not provider_map.is_local(prov):
            m["_price_class"] = _quota.row_price_class(m, pol)
        # The paid switch gates PRICED models only: a provider with the switch off keeps its free models and loses the rest.
        if not m["free"] and prov not in paid_names and not provider_map.is_local(prov):
            priced_off[prov] = priced_off.get(prov, 0) + 1
            continue
        # `lanes:` can also switch a price class of a provider off (lane_policy); a prepaid row is of the priced class.
        if lane_policy.is_off(pol, prov, _quota.free_class(m)):
            lanes_off[prov] = lanes_off.get(prov, 0) + 1
            continue
        # A provider that does not carry tool-call identifiers cannot be a link in a chain: a
        # conversation switched to it loses track of its own calls. The details are in the policy.
        # `midchain_unsafe` means "not a link in a chain", which is what the policy says - not "not
        # a candidate". Dropping the provider from the pool took all 40 Google models out of every
        # lane, and Google is the second-largest free allowance in the policy (14,400 a day, 21 of the
        # fleet's 57 rated models). It is skipped for fallback positions below instead.
        midchain_ok_as_primary = True
        if not midchain_ok_as_primary and prov in set(pol.get("midchain_unsafe") or ()):
            continue
        refused_why = _local.local_unserved(prov, m, persist=bool(args.write))
        if refused_why:
            unserved.append((prov, m["id"], refused_why))
            continue                              # the local runtime has answered none of its calls: not placed until the hold ends
        learned = _evidence.learned_row(prov, m["id"])
        if _evidence.learned_refused(learned):
            not_on_plan.append("%s/%s" % (prov, m["id"]))
            continue                                # a learned per-day limit of 0, or a refusal: not on this plan
        _row_capacity(m, pol, learned, cap_for, prov, paced, tier_spec, scarce, quota_spent, spent_out, observed, overridden)
        models.append(m)
def _row_capacity(m, pol, learned, cap_for, prov, paced, tier_spec, scarce, quota_spent, spent_out, observed, overridden):
    """A row's capacity: the declared one, then what was learned, observed, left of a purse or a credit, and whether its quota window is used up."""
    # a prompt-cache hit saves something only where the price or a limit counts tokens (`evidence.cache_held_class` reads this)
    m["_token_bound"] = _limits.token_bound(m, pol, learned, free_tier.limits(tier_spec) if tier_spec else None, _quota.meter_units(prov))
    m["capacity"] = cap_for(prov, m["id"])
    real =plan_limits.capacity(learned) if learned else None
    if real is not None:
        if real != m["capacity"]:
            overridden.append((prov, m["id"], real, m["capacity"]))
        m["capacity"], m["_capacity_learned"] = real, real
    raised = _evidence.raise_capacity_by_observation(m, pol)       # a declared guess gives way to what the route served
    if raised:
        observed.append((prov, m["id"], raised, cap_for(prov, m["id"])))
    if m.get("_free_tier"):
        # within the tier's limits: the smaller of its requests a day and its tokens a day over one step
        tier_cap = free_tier.day_capacity(tier_spec, _stores.step_tokens(pol))
        if tier_cap is not None and (not m["capacity"] or tier_cap < m["capacity"]):
            m["capacity"], m["_capacity_free_tier"] = tier_cap, tier_cap
    live = _quota.scarce_capacity(prov, m) if prov in scarce else None     # the account's own daily spread
    if live is not None:
        m["capacity"] = live
    credits = _quota.credit_capacity(prov, m)                                  # an allowance paid per call, by cost class
    if credits is not None and (not m["capacity"] or credits < m["capacity"]):
        m["capacity"], m["_capacity_credits"] = credits, credits
    # For a subscription the account is more accurate than a hand-written number: the purse is
    # shared, and it says outright how many steps this particular model still affords.
    from_purse = _quota.purse_capacity(m, pol)
    if from_purse is not None and (not m["capacity"] or from_purse < m["capacity"]):
        m["capacity"] = from_purse
        m["_capacity_from_purse"] = from_purse
    # And per account, for the free band that has no purse price and so no purse capacity: the
    # window is spent for every model of the subscription at once, which is what the 429s said. A window
    # of the free band alone (`free_only`) holds only the free models; a priced one draws on the credit.
    if prov in paced:
        m["_paced"] = True
    hit = quota_spent.get(provider_map.basket_of(prov) or prov)
    # what a used-up window holds is the window's scope (`holds_model`): a free band the free models, a window of money or of a paid budget the
    # priced and included ones, any other the whole account but the models the vendor marks free (calls to them do not move its meter)
    if hit and _quota.holds_model(hit, prov, m):
        spent_out[prov] = spent_out.get(prov, 0) + 1      # no new member until the reset; a live one stays (`hold_members`)
        m["_spent"] = hit[0]
def prepare_plan(run):
    """The prober (live with --verify, the stored verdicts otherwise), the scorer, the demand and the order of the lanes."""
    args = run.args
    tiers = run.inputs.tiers
    prober, store = None, None
    if args.verify:
        prober = _stores.load_prober()
        if prober is None:
            print("  [!!] could not load model-probe — verification skipped")
        else:
            store = prober.tool_probe.load_probes(prober.OUT)   # each verdict is written by probe_cached itself, under the store lock
            print("Verification is on: every choice gets a real call (%d s, cached for a day)"
                  % args.probe_timeout)
    else:
        prober = _evidence.StoredProbes(_stores.load_prober())      # no call is made; the stored verdicts and the spent-provider rule are read as a write reads them

    scorer = None
    if args.score:
        scorer = _stores.load_module("model_score", "/usr/local/bin/model-score")
        if scorer is None:
            print("  [!!] could not load model-score — scoring skipped")

    # Who really answered each room lane in the last 24 h and 7 days: the plan demotes a head that does not serve, and the report says what is degraded.
    _served.read_served(pol=run.inputs.pol)
    # Busiest tier first, and each one books capacity from its provider: the second heavy tier then sees
    # a budget that is already partly spent, which is how «do not put both on NVIDIA» becomes arithmetic.
    usage_now = _stores.load_usage() or {}
    ordered_tiers = sorted(tiers.items(), key=lambda kv: -(usage_now.get(kv[0]) or 0))

    plan = {}
    leads = {}                      # lane -> the deployments that may head it, for `paid_to_the_tail`
    run.plan.leads, run.plan.ordered_tiers, run.plan.plan, run.plan.prober, run.plan.scorer, run.plan.store, run.plan.usage_now = leads, ordered_tiers, plan, prober, scorer, store, usage_now
def lead_block(item, name, tier, pol):
    """Why `item` may not head room lane `name` by the lane's own head rules beyond its lead penalty, in words, or "" when it may
    (`stability.may_lead`: under the floor, over the head bound, a day a room spends in minutes, no answer seen lately).
    Read while the lane's flags are on the rows. The lead penalty alone counted a route rated under the floor or over the bound as a
    head that passes: measured 2026-10-26 on one gateway, `strong` "passed" on a provider whose only candidate had a p95 of 197 s against 120 s.
    A live member of an account whose quota window is used up (`_spent`, held in its place until the reset) does not pass until the reset."""
    if item.get("_spent"):
        return "its quota window is used up until the reset"
    if _stability.may_lead(item, name, pol):
        return ""
    if _scoring.quality_class(item, name, tier) != 0:
        rating = _scoring.published_rating(item, name, tier)
        return "rated %s, under the lane's floor %s" % ("none" if rating is None else "%.1f" % rating, (tier or {}).get("min_quality", "-"))
    why = _ordering.floor_reason(name, tier, [item], pol).split(": ", 1)[-1]
    return why if why != "free to lead" else "paid where paid only falls back, or local"     # the two `head_blocked` legs `floor_reason` does not word
def foreign_group(lane, cfg):
    """The sentence that says the planner will not write lane `lane`, or '' when it may: `cfg` already holds a group of that name some row of which the planner did not write.
    The planner stamps `model_info.client` on every row `as_entry` makes (a hand-written alias gets only `price_class`, `stamp_price_class`), so a row without it is the owner's.
    Said for a lane whose role needs image input (`vision`, an opt-in lane whose name a host may already use for a group of its own); the group is left untouched."""
    own = [e for e in (cfg or {}).get("model_list") or [] if isinstance(e, dict) and plan_gate.lane_of(str(e.get("model_name") or "")) == lane]
    if own and not all(isinstance(e.get("model_info"), dict) and "client" in e["model_info"] for e in own):
        return ("lane %s was not written: the config already holds a group of that name that this tool did not write; it is left untouched. "
                "Rename or remove your own group, then run again (docs/tiers.md, \"A lane named like a group of your own\")" % lane)
    return ""


def plan_lanes(run):
    """One chain per lane, busiest first, each said."""
    args, only = run.args, run.only
    live = None
    HEADS_TAKEN, leads, models, ordered_tiers, plan, pol, prober, scorer, store, usage_now = run.inputs.heads_taken, run.plan.leads, run.pool.models, run.plan.ordered_tiers, run.plan.plan, run.inputs.pol, run.plan.prober, run.plan.scorer, run.plan.store, run.plan.usage_now
    for name, tier in ordered_tiers:
        if only and name not in only:
            continue
        if _scoring.role(name, pol).get("needs_image"):
            live = _stores.load_yaml(gateway_store.CONFIG) if live is None else live
            sentence = foreign_group(name, live)
            if sentence:
                print("== %s\n   [!!] %s\n" % (name, sentence))
                if args.write:
                    _stores.notify_warn("model-plan: %s" % sentence, "lane-name-is-the-owners")
                continue                                # not in `plan`: the write leaves the owner's rows exactly as they are
        want = (tier or {}).get("want", "quality")
        fit = len([m for m in models if _eligibility.eligible(m, tier, pol, name)])
        # the header goes first: chain_for explains its rejections as it goes, and those lines were
        # appearing above the tier they belonged to, which read as if they described the previous one
        print("== %s  (%s, minimum quality %s, %d models pass the conditions)" % (
            name, want, (tier or {}).get("min_quality", "—"), fit))
        picked, full = _chain.plan_lane(name, tier, models, pol, prober=prober, store=store,
                                 timeout=args.probe_timeout, force=args.reprobe,
                                 scorer=scorer, score_top=args.score_top,
                                 usage_now=usage_now, heads_taken=HEADS_TAKEN, queued=run.pool.lc_models)
        # paid-money-is-spent-only-by-an-explicit-last-rung >>
        # No free model to lead this lane: that is a fault in what the planner can see (catalogue, probes),
        # not a reason to spend money. The lane is not put in the plan at all, so the write leaves its rows
        # exactly as they are, and the run says so.
        sentence = _marked.no_free_head(name, tier, models, picked, pol)
        if sentence:
            _state.NO_FREE_LANES[name] = sentence
            print("   [!!] %s" % sentence)
            print("   the lane is left as it is; %s was not planned this run" % name)
            print()
            continue
        # << paid-money-is-spent-only-by-an-explicit-last-rung
        plan[name] = picked
        leads[name] = _writer.leading_deployments(picked, name, pol)    # now, while this lane's own flags are on the rows
        # agent-lanes-survive-one-provider >>
        if _scoring.is_loop(name, pol) and picked:
            _state.LANE_SUMMARY[name] = {
                "head": picked[0], "penalty": _ordering.lead_penalty(picked[0], name, pol),
                "second": picked[1] if len(picked) > 1 else None,   # the-planner-reads-a-heads-latency-tail
                "why": _ordering.lead_reasons(picked[0], name, pol),
                "head_note": lead_block(picked[0], name, tier, pol),
                "first3": [str(m.get("provider") or "?") for m in picked[:3]],
                "others": [(m, _ordering.lead_penalty(m, name, pol), _ordering.lead_reasons(m, name, pol), lead_block(m, name, tier, pol))
                           for m in picked[1:] + [r for r in full if not any(r is p for p in picked)]       # a held member is in the chain, not in `full`
                           if not provider_map.is_local(m.get("provider"))
                           and not _eligibility.unfit_reason(m, pol)[0]],
                "supply": _served.supply_audit(name, tier, models, pol),     # now: the lane's own flags are on the rows only until the next lane is planned
            }
        # << agent-lanes-survive-one-provider
        if not picked:
            print("   nothing fits: relax the conditions or enable another service")
            continue
        skipped = [(m["id"], m["denied_reason"]) for m in models
                   if m.get("denied_reason") and _eligibility.denied(m, name, pol)]
        for mid, why in skipped[:3]:
            print("   skipped %-44s %s" % (mid[:44], why))
        for n, m in enumerate(picked):
            role = "primary " if n == 0 else "fallback %d" % n
            vals = m.get("_measures") or {}
            def pct(key):
                v = vals.get(key)
                if v is None:
                    return "  — "
                mark = "~" if (key == "rating" and (vals.get("rating_imputed")
                                                    or item_imputed)) else " "
                return "%s%3d%%" % (mark, round(v * 100))
            def reliab():
                """The measured rate and where it came from, rather than the pool-normalised rank.

                This column used to print the normalised value - a position within this tier's spread,
                not a rate at all, with nothing saying what it averaged over. `d` is the route's own
                record, `p` its provider's, `!` a flat mean from before the per-day record.
                """
                rec = _evidence.reliability_record(m)
                if rec.get("value") is None:
                    return "  \u2014  "
                return "%3d%%%s" % (round(rec["value"] * 100),
                                    {"deployment": "d", "provider": "p", "flat": "!"}.get(
                                        rec.get("basis"), "?"))
            cat = m.get("_rating_cat") or "overall"
            item_imputed = m.get("_rating_imputed")
            cost = _scoring.monthly_cost(m, name)
            money = "free" if not cost else ("$%s/mo" % cost if cost is not None else "  ?  ")
            print("   %s %-36s %-14s score %4.2f | %-8s %s bench %s speed %s limit %s reliab %s %s | %s" % (
                role, m["id"][:36], m["provider"], m.get("_score") or 0,
                cat[:8], pct("rating"), pct("bench"), pct("speed"), pct("capacity"),
                reliab(), money, _evidence.latency_text(m, pol, _ordering.lane_head_bound(name, pol), name) if n == 0 and _scoring.is_loop(name, pol) else _evidence.latency_text(m)) + _report.evidence_note(m, name))    # the-planner-reads-a-heads-latency-tail
        print()
def plan_marked(run):
    """The lead lane and the last-chance queue: built from the marked providers' rows alone; only a head nothing shows answering is asked,
    once (`marked.head_answers`)."""
    only = run.only
    ask = dict(prober=run.plan.prober, store=run.plan.store, timeout=getattr(run.args, "probe_timeout", 30))
    lc_models, lead_pool, lead_tail, models, plan, pol, queue_tail, scarce = run.pool.lc_models, run.pool.lead_pool, run.pool.lead_tail, run.pool.models, run.plan.plan, run.inputs.pol, run.pool.queue_tail, run.inputs.scarce
    # paid-money-is-spent-only-by-an-explicit-last-rung >>
    # The queue. Built from the marked providers' models alone, in the configured order, and not verified
    # link by link: a probe of a pay-as-you-go model is a small purchase, and nothing is sold here without
    # the ladder asking for it. Only its head, when nothing shows it answering, is asked once (`head_answers`).
    # a-presiding-service-for-planning-and-review >>
    # The presiding service. Lead providers' models first, in the owner's order; then the strongest FREE
    # models by rating (nothing marked: that is the whole lane). Not probed link by link - a probe of a paid
    # lead model is a small purchase, and the free ones are rated, not raced; the head is asked as the queue's is.
    if _marked.lead() is not None and (not only or _settings.LEAD_LANE in only):
        lead_t = _marked.lead_tier(pol)
        print("== %s  (presiding service: %s; request %d tokens; %d s per call; not probed)"
              % (_settings.LEAD_LANE, ", ".join(_marked.lead_baskets(pol)) or "nothing marked - the strongest free models",
                 int(lead_t["request_tokens"]), int(lead_t["timeout"])))
        lead_rows = _marked.head_answers(_settings.LEAD_LANE, _marked.plan_lead(models, lead_pool, pol, lead_tail), pol, **ask)
        if lead_rows:
            plan[_settings.LEAD_LANE] = lead_rows
            for n, m in enumerate(lead_rows):
                marked_here = _marked.lead().rank_of(str(m.get("provider") or ""), pol, _marked.last_chance_registry())
                print("   %s %-40s %-16s rating %s  %s"
                      % ("first   " if n == 0 else "then %-3d" % n, m["id"][:40], m["provider"],
                         "%.1f" % m["_lead_rating"] if m.get("_lead_rating") is not None else " -",
                         "scarce: the last links" if str(m.get("provider") or "") in scarce
                         else ("lead place %d" % (marked_here + 1)) if marked_here is not None else "free"))
        else:
            print("   [!!] no model passes the lane's conditions (tool calls, %d tokens of context): the lane "
                  "will not exist and its callers use `strong`" % int(lead_t["request_tokens"]))
        print()
    # << a-presiding-service-for-planning-and-review
    lc_note = ""
    queue_names = ", ".join(_marked.last_chance_baskets(pol))
    if (_marked.last_chance() is not None and _marked.last_chance_baskets(pol)
            and (not only or _settings.LAST_CHANCE_LANE in only)):
        print("== %s  (queue: %s; request %d tokens; not probed - a probe would spend money)"
              % (_settings.LAST_CHANCE_LANE, queue_names, int(_marked.last_chance_tier(pol)["request_tokens"])))
        queue_rows = _marked.head_answers(_settings.LAST_CHANCE_LANE, _marked.plan_last_chance(lc_models, pol, queue_tail), pol, **ask)
        if queue_rows:
            plan[_settings.LAST_CHANCE_LANE] = queue_rows
            for n, m in enumerate(queue_rows):
                place = _marked.last_chance().rank_of(m["provider"], pol, _marked.last_chance_registry())
                print("   %s %-40s %-16s (%s)"
                      % ("first   " if n == 0 else "then %-3d" % n, m["id"][:40], m["provider"],
                         "scarce: after the free links, no money" if str(m.get("provider") or "") in scarce
                         else "place %d in the queue" % (place + 1) if place is not None else "in the queue"))
        else:
            lc_note = ("the last-chance queue (%s) has no tool-capable model that passes the lane's conditions "
                       "at %d tokens - the lane will not exist and the ladder ends at plan-paid"
                       % (queue_names, int(_marked.last_chance_tier(pol)["request_tokens"])))
            print("   [!!] %s" % lc_note)
        print()
def lane_report(run):
    """What the plan left out and what the agent lanes were led by: absent providers, short lanes, the heads and why."""
    args, only = run.args, run.only
    enabled, lc_models, lead_pool, models, ordered_tiers, plan, pol, scarce_pool = run.inputs.enabled, run.pool.lc_models, run.pool.lead_pool, run.pool.models, run.plan.ordered_tiers, run.plan.plan, run.inputs.pol, run.pool.scarce_pool
    # << paid-money-is-spent-only-by-an-explicit-last-rung
    # An enabled provider whose models are in no lane is never silent: the commonest reasons, with the number of lane checks each decided.
    pooled = models + lc_models + lead_pool + scarce_pool      # every row this run planned from
    if not only:
        for provider, count, reasons in _eligibility.absent_providers(enabled, pooled, plan, list(ordered_tiers), pol):
            print("  [!!] %s is enabled and none of its %d models is in any lane. Why, by lane checks:" % (provider, count))
            for why, n in reasons[:4]:
                print("       %5d  %s" % (n, why))
    if args.write:
        for lane, row in sorted(_state.WIDEN_NOTES.items()):
            if row["short"]:
                _stability.widen_notice(lane, row)
    # agent-lanes-survive-one-provider >>
    if _state.LANE_SUMMARY:
        print("Agent lane heads (a head that passes: lead penalty 0 and admitted by the lane head rules; real latency from the "
              "spend log, %s, head bound p95 %.0f s):"
              % ("%s-day window to %s" % (((_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_latency") or {}).get(
                  "window_days") or "?", ((_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_latency") or {}).get(
                  "as_of") or "?") if (_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_latency")
                 else "not collected yet - run model-reliability", _evidence.head_p95_limit(pol)))
        leaders = {}
        for lane in [n for n, _t in ordered_tiers if n in _state.LANE_SUMMARY]:
            row = _state.LANE_SUMMARY[lane]
            leaders.setdefault(str(row["head"].get("provider")), []).append(lane)
            print("   %-10s %-16s %-40s penalty %-2d %s | fb1 %s %s | first 3: %s (%d providers)%s"
                  % (lane, row["head"].get("provider"), str(row["head"].get("id"))[:40], row["penalty"],
                     _evidence.latency_text(row["head"], pol, _ordering.lane_head_bound(lane, pol), lane),
                     str((row.get("second") or {}).get("id") or "-")[:36],
                     _evidence.latency_text(row["second"]) if row.get("second") else "",
                     ", ".join(row["first3"]), len(set(row["first3"])),
                     "" if row["why"] == ["passes"] else " - " + "; ".join(row["why"])[:90]))
        shared = {provider: lanes for provider, lanes in leaders.items() if len(lanes) > 1}
        for provider, lanes in sorted(shared.items()):
            print("   %s leads %d agent lanes (%s)" % (provider, len(lanes), ", ".join(lanes)))
        # Per lane: which providers have a head that passes - lead penalty 0 AND admitted by the lane's own head rules (`lead_block`: the floor,
        # the head bound, a day a room spends in minutes, an answer seen lately) - and why each other provider's best does not.
        for lane in [n for n, _t in ordered_tiers if n in _state.LANE_SUMMARY]:
            row = _state.LANE_SUMMARY[lane]
            passing = {str(row["head"].get("provider"))} if not row["penalty"] and not row.get("head_note") else set()
            best_of = {}
            for m, penalty, why, note in sorted(row["others"], key=lambda o: (o[1], bool(o[3]), _ordering.stable_key(o[0], lane))):
                best_of.setdefault(str(m.get("provider")), (m, penalty, why, note))
            passing = sorted(passing | {p for p, (_m, penalty, _w, note) in best_of.items() if not penalty and not note})
            print("   %-10s providers with a head that passes: %s" % (lane, ", ".join(passing) or "none"))
            if row.get("head_note"):
                print("      %-16s the head %s does not pass either: %s"
                      % (row["head"].get("provider"), str(row["head"].get("id"))[:36], row["head_note"][:100]))
            for provider, (m, penalty, why, note) in sorted(best_of.items()):
                if provider not in passing and (penalty or note):
                    print("      %-16s best %s - %s" % (provider, str(m.get("id"))[:36], "; ".join(
                        (["penalty %d: %s" % (penalty, "; ".join(why))] if penalty else []) + ([note] if note else []))[:120]))
        print()
    for lane, why in _served.lane_degraded(plan, pol, models=pooled).items():      # beside what the plan itself marked (`demote_non_serving_head`)
        _state.DEGRADED[lane] = "; ".join(x for x in (_state.DEGRADED.get(lane), why) if x)
    for lane, why in sorted(_state.DEGRADED.items()):
        audit = (_state.LANE_SUMMARY.get(lane) or {}).get("supply")
        if audit:                                            # what the pool holds at the bar and why it does not lead: the answer to "is there more capacity"
            _state.DEGRADED[lane] = why = "%s; %s" % (why, _served.supply_sentence(audit, short=True))
        print("   [degraded] %s: %s" % (lane, why))
        if audit:
            print("   [supply]   %s: %s" % (lane, _served.supply_sentence(audit)))
    if _state.OUTCOME_RANK.get("mode") in ("shadow", "apply"):          # what the outcome class does to a head (shadow: would do), beside the plan's own notes
        for lane, notes in sorted(_state.OUTCOME_MOVES.items()):
            for note in notes:
                print("   [outcome %s] %s: %s" % (_state.OUTCOME_RANK["mode"], lane, note))
        if _state.OUTCOME_RANK.get("lanes") and not _state.OUTCOME_MOVES:
            print("   [outcome %s] no lane's head changes: no two routes of equal rating differ in what their rooms achieved" % _state.OUTCOME_RANK["mode"])
    run.plan.pooled = pooled
def dry_run(args):
    """`--dry-run CONFIG`: ask of a config file the one question the writer refuses on. Reads two files and answers; returns the exit code."""
    pol = _stores.load_policy()
    _state.POLICY_CACHE.update(pol)
    try:
        cfg = _stores.load_yaml(args.dry_run)
    except Exception as error:                                # noqa: BLE001
        print("[!!] %s could not be read as a config: %s" % (args.dry_run, str(error)[:120]))
        return 2
    named = lane_roles.lanes_where(pol, "paid", "tail")
    paid = _quota.paid_accounts(pol)
    print("%s against the `paid: tail` lanes %s (paid: %s)"
          % (args.dry_run, ", ".join(named) or "-", ", ".join(sorted(paid)) or "-"))
    for lane in named:
        chain, _mirrors = lane_chain(cfg, lane)
        print("   %-10s %s" % (lane, " -> ".join(
            "%s%s" % (str(((e.get("litellm_params")) or {}).get("model") or "?"),
                      "" if _limits.chain_rank(e, pol, paid) != 1 else " [PAID %s]" % provider_map.deployment_basket(
                          e.get("litellm_params") or {}))
            for e in chain) or "(no deployment)"))
    offences = _writer.paid_fallback_violations(cfg, pol)
    stray = _marked.last_chance_violations(cfg, pol)
    if stray:
        print("[!!] REFUSED: %d last-chance deployment(s) sit in a lane other than `last-chance`:"
              % len(stray))
        for lane, model in stray[:10]:
            print("     %s: %s" % (lane, model))
        return 1
    if not offences:
        print("ok: every `paid: tail` lane keeps its paid deployments at the tail "
              "of its chain. This config would not be refused.")
        return 0
    print("[!!] REFUSED: %d paid deployment(s) stand ahead of a free one on a lane the policy says "
          "paid may only fall back onto:" % len(offences))
    for lane, step, service, model, free_step, free_model in offences:
        print("     %s: %s (%s) at step %d, while %s is still free at step %d"
              % (lane, model, service, step, free_model, free_step))
    return 1
def check(run):
    """`--check`: the proposal is built and nothing is written: does every tier have a head, and does every deployment read a key that exists. Returns the exit code."""
    args = run.args
    plan, pol = run.plan.plan, run.inputs.pol
    # Second question, and it is about the live file rather than the proposal: does any deployment
    # the proxy is serving read a key that is in no environment? Such a deployment answers only
    # "500 ... Missing credentials", so it is a lie about the fleet's capacity and a gate must fail.
    live = _stores.load_yaml(gateway_store.CONFIG)
    known = _stores.env_names()
    no_key = []
    if known is None:
        print("  [!] %s could not be read - the keys were not checked" % _settings.ENV_FILE)
    else:
        for entry in live.get("model_list") or []:
            params = entry.get("litellm_params") or {}
            absent = _stores.missing_key_name(params)
            if absent:
                no_key.append((str(entry.get("model_name")), str(params.get("model")), absent))
        wanted = sorted({_stores.env_name_of(value)
                         for entry in live.get("model_list") or []
                         for value in (entry.get("litellm_params") or {}).values()
                         if isinstance(value, str) and _stores.env_name_of(value)})
        print("  keys: %d name(s) asked for by the config, %d in %s, %d missing"
              % (len(wanted), len([n for n in wanted if n in known]), _settings.ENV_FILE,
                 len([n for n in wanted if n not in known])))
        for alias, model, absent in no_key:
            print("  [!!] %-16s %-46s reads %s, which is not in %s"
                  % (alias, model[:46], absent, _settings.ENV_FILE))
        if not no_key:
            print("  every deployment reads a key that exists")
    # The one question a gate has to answer: does every tier still have something to route to? Printed
    # per tier so a policy change can be read, and non-zero so a caller can refuse to write.
    empty = [name for name, chain in (plan or {}).items() if not chain]
    for name, chain in sorted((plan or {}).items()):
        head = (chain or [None])[0]
        if not chain:
            print("  %-12s NO HEAD" % name)
            continue
        if isinstance(head, dict):
            # Provider first: the same model name is served by several of them with different
            # allowances, and "which of ours pays for this" is the fact a reader needs.
            shown = "%-16s %s" % (head.get("provider") or "?", head.get("id") or "?")
            factor = head.get("_health_factor")
            if factor:
                shown += "   health x%.2f" % float(factor)
            shown += "   " + _evidence.tools_evidence(head)
        else:
            shown = str(head)
        print("  %-12s %s" % (name, shown))
    if empty:
        print("  [!!] %d tier(s) would have no head: %s" % (len(empty), ", ".join(sorted(empty))))
        return 1
    # paid-money-is-spent-only-by-an-explicit-last-rung >>
    if _state.NO_FREE_LANES:
        for lane, sentence in sorted(_state.NO_FREE_LANES.items()):
            print("  [!!] %s" % sentence)
        print("  [!!] %d lane(s) have no free model and would be left as they are" % len(_state.NO_FREE_LANES))
        return 1
    stray = _marked.last_chance_violations(live, pol)
    if stray:
        for lane, model in stray[:10]:
            print("  [!!] %s serves %s, a last-chance provider outside the last-chance lane" % (lane, model))
        print("  [!!] %d deployment(s) break the last-chance rule; `last-chance-scrub` removes them"
              % len(stray))
        return 1
    # << paid-money-is-spent-only-by-an-explicit-last-rung
    if no_key:
        print("  [!!] %d deployment(s) read a key that is in no environment - `model-plan --apply "
              "--write` removes them" % len(no_key))
        return 1
    print("  every tier has a head, and every deployment reads a key that exists; nothing was written")
    return 0

__all__ = ['build_pool', 'check', 'dry_run', 'foreign_group', 'gather', 'lane_report', 'lead_block', 'plan_lanes', 'plan_marked', 'prepare_plan']
