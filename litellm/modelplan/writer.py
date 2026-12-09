"""`modelplan.writer` - what is done to the planned lanes before they are written into a config: the stepped-off subscriptions (`stepped_off`, `step_off_routes`, the `stepped-off.json` store), the twin of a deployment (`twin_first`), the pinned head (`pinned_head`, `pin_admitted`), the one `model_list` entry of a route (`as_entry`, `route_missing`), the price class of every row it did not generate (`stamp_price_class`), standbys and repaired alias links (`add_standbys`, `alias_stale_links`), and the rule that paid money sits at the tail (`paid_to_the_tail`, `paid_fallback_violations`). Level 8: it may import levels 0-7 and not `chain`, the other module of its level.
"""

import copy
import re
import time
import json
import day_window                      # a provider's own calendar: a pin's `until` date is read in it
import gateway_store
import lane_policy
import lane_roles
import plan_gate
import provider_map
import room_start                      # the row key a new room's start weight is written under
import identity                        # provider_map has put its directory on the path (what a call on a row costs)
from gateway_store import lane_chain

from modelplan import eligibility as _eligibility
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import marked as _marked
from modelplan import ordering as _ordering
from modelplan import quota as _quota
from modelplan import rows as _rows
from modelplan import scoring as _scoring
from modelplan import settings as _settings
from modelplan import stability as _stability
from modelplan import state as _state
from modelplan import stores as _stores


def stepped_off(pol, enabled):
    """Flat-rate subscriptions the policy has switched off paid and that are not otherwise enabled.

    The owner's `paid:` switch is the only thing that steps one off now: a used-up window no longer flips it
    (the quota gate holds the account until the window resets, and the plan keeps its rows at zero capacity).
    Only flat-rate accounts count (`flat_rate_baskets`, the registry's `billing`): a pay-per-token basket with
    `paid: false` may still have hand-written rows someone keeps on purpose, and this pass is about a
    subscription, not about every paid switch. A flat-rate account the policy lists in `free_providers` costs
    nothing, so its `paid: false` is not a step off.
    """
    paid = lane_policy.paid_switches(pol)
    free = set(pol.get("free_providers") or ())
    return {basket for basket in _quota.flat_rate_baskets()
            if paid.get(basket) is False and basket not in enabled and basket not in free}
def load_stepped_off():
    data = gateway_store.read_json(_settings.STEPPED_OFF, {})
    return data if isinstance(data, dict) else {}
def step_off_routes(cfg, fallbacks, off, ours, pol):
    """Take every row of a stepped-off subscription out of `cfg`; put the set-aside ones back on return.

    Returns the new content of `STEPPED_OFF`, or None when it does not change. Generated rows (`ours`) are
    simply dropped - the plan writes them again when the service is back in the pool. Hand-written rows
    cannot be re-created by anything, so they are kept in the file, and while they are away their names
    are aliases onto the free lane they stand in for, so `review-paid` in `deep-review`'s chain, or a room
    that named `reasoning-paid-cheap`, resolves instead of answering `Invalid model name`.
    """
    stash = load_stepped_off()
    before = json.dumps(stash, sort_keys=True)
    settings = cfg.setdefault("router_settings", {})
    aliases = settings.get("model_group_alias") or {}
    entries = list(cfg.get("model_list") or [])

    for basket in sorted(set(stash) - set(off)):
        kept = stash.pop(basket) or {}
        for name, lane in sorted((kept.get("aliases") or {}).items()):
            if aliases.get(name) == lane:
                del aliases[name]
        present = {str(item.get("model_name")) for item in entries}
        back = []
        for row in kept.get("rows") or []:
            name = str(row.get("model_name"))
            if name in present:
                continue                                   # something else serves that name now
            entries.append(copy.deepcopy(row))
            back.append(name)
        print("   %s is paid again: %d set-aside route(s) restored%s" % (
            basket, len(back), (": " + ", ".join(sorted(back))) if back else ""))

    for basket in sorted(off):
        kept = stash.setdefault(basket, {"since": datetime.date.today().isoformat(), "rows": [],
                                         "aliases": {}})
        keep, generated, handwritten = [], [], []
        for item in entries:
            if basket not in provider_map.names_of_params(item.get("litellm_params") or {}):
                keep.append(item)
                continue
            name = str(item.get("model_name"))
            if ours(name):
                generated.append(name)
                continue
            handwritten.append(name)
            model = str((item.get("litellm_params") or {}).get("model") or "")
            if not any(str(row.get("model_name")) == name
                       and str((row.get("litellm_params") or {}).get("model") or "") == model
                       for row in kept["rows"]):
                kept["rows"].append(copy.deepcopy(item))
        entries = keep
        present = {str(item.get("model_name")) for item in entries}
        aliased = []
        for name in sorted(set(handwritten)):
            if name in present:
                continue                                   # another deployment still serves the name
            lane = name.split("-paid", 1)[0] if "-paid" in name else ""
            if lane and lane in present and name not in aliases:
                aliases[name] = lane
                kept["aliases"][name] = lane
                aliased.append("%s -> %s" % (name, lane))
        gone = set(generated) - present
        if gone:
            for entry in fallbacks:
                for head, chain in list(entry.items()):
                    entry[head] = [link for link in chain if link not in gone]
        if generated or handwritten:
            print("   %s has stepped off paid: %d generated and %d hand-written route(s) taken out%s"
                  % (basket, len(generated), len(handwritten),
                     (" - set aside in %s, meanwhile %s" % (_settings.STEPPED_OFF, ", ".join(aliased)))
                     if handwritten else ""))
        if kept["rows"] or kept["aliases"]:
            print("   %s: %d route(s) wait in %s for the subscription to step back on"
                  % (basket, len(kept["rows"]), _settings.STEPPED_OFF))
        else:
            stash.pop(basket, None)

    cfg["model_list"] = entries
    settings["model_group_alias"] = aliases
    return stash if json.dumps(stash, sort_keys=True) != before else None
def write_stepped_off(stash):
    """In one step and private (the store writes it 0600): the rows carry the same `os.environ/` key names the config does."""
    gateway_store.write_json(_settings.STEPPED_OFF, stash)
def _twin_fits(item, tier, alias):
    """A twin is a lane member like any other: it obeys the lane exclude_providers and request size."""
    if not tier:
        return True
    try:
        if item.get("provider") in set(tier.get("exclude_providers") or ()):
            return False
        return not _eligibility.over_request_cap(item, tier, _state.POLICY_CACHE or {})
    except Exception:                                              # noqa: BLE001 - unsure means not a twin
        return False
def twin_first(picked, models):
    """Put the primary's copy from another provider at the head of the fallbacks.

    A twin is the same model id served elsewhere: `nvidia/nemotron-3-ultra-550b-a55b` on NIM and
    `nvidia/nemotron-3-ultra-550b-a55b:free` on OpenRouter are the same weights on two allowances. As a
    fallback it beats everything else in the chain - identical quality, identical measurements, and it does
    not fail at the same moment.

    Nothing else is reordered, and a twin already in the chain is only moved, never duplicated.
    """
    if not picked:
        return picked

    def base(model_id):
        # `:free`, `:extended` and the like are OpenRouter's variant suffixes, not different models.
        name = str(model_id or "").split(":")[0]
        return name.rsplit("/", 1)[-1].lower()

    head = picked[0]
    want = base(head.get("id"))
    if not want:
        return picked

    if not models:
        # Read it here rather than trust a name at the call site: whatever `cat` is by then, the catalogue
        # on disk is the catalogue.
        models = (gateway_store.read_json(_settings.CATALOG, {}) or {}).get("models") or {}      # no catalogue: no twins

    everything = []
    for group in (models or {}).values():
        if isinstance(group, list):
            everything += [item for item in group if isinstance(item, dict)]

    twins = [item for item in everything
             if base(item.get("id")) == want and item.get("provider") != head.get("provider")]
    if not twins:
        return picked

    # If one is already in the chain, move it up; otherwise take the best-scoring one.
    inside = [item for item in picked[1:] if base(item.get("id")) == want]
    twin = inside[0] if inside else max(twins, key=lambda item: (item.get("quality") or 0))
    rest = [item for item in picked[1:] if item is not twin]
    print("   the same model through another provider is the first fallback: %s (%s)"
          % (str(twin.get("id"))[:44], twin.get("provider")))
    return [head, twin] + rest
def leading_deployments(picked, lane, pol):
    """The `deployment_key`s of the planned candidates `picked` that `may_lead` `lane` - the only free rows the
    paid-to-the-tail pass may put in front of a paid one. Asked right after the lane is planned: `head_blocked` reads flags
    that `chain_for` sets for one lane at a time. A row the owner favoured (`_favour`) leads by his word: `favour.place` has put it through the lane's hard
    checks already and the rating floor is the one check he overrides, so the pass must not leave it behind a paid row (measured 2026-11-10: a favoured LongCat,
    placed second, ended fifth - the free rows that may lead were pulled in front of it)."""
    return {(provider_map.route_prefix(m["provider"]) + m["id"], provider_map.base_of(m["provider"]) or "")
            for m in picked if m.get("_favour") or _stability.may_lead(m, lane, pol)}
def lead_rank(entry, pol, paid, leaders):
    """`chain_rank`, except that a free deployment which may not lead (`leaders`, a set of `deployment_key`; None = every
    one may) is 3: it holds no place a paid deployment has to yield to."""
    rank = _limits.chain_rank(entry, pol, paid)
    return 3 if rank == 0 and leaders is not None and _limits.deployment_key(entry) not in leaders else rank
def paid_fallback_violations(cfg, pol, leads=None):
    """Every deployment of a paid service sitting ahead of a free one on a lane whose role says `paid: tail`.

    Returns `(lane, step, service, model, blocked_by_step, blocked_by_model)` per offence, one-based, so
    the refusal can name the lane and say what it was standing in front of.

    A lane with no free deployment at all is deliberately **not** an offence. That is an empty free pool,
    which `chain_for` already says out loud ("A PAID MODEL BECAME PRIMARY ... no free candidate passed
    today"); refusing it would leave the lane un-replanned rather than free, which is a second outage and
    not a fix. The same holds for a lane whose free deployments all fail `may_lead` (`leads`, from
    `leading_deployments`): a free model under the lane's floor is not what the paid one is standing in front
    of. Without `leads` (a file being checked, `--dry-run`) every free deployment counts.
    """
    paid = _quota.paid_accounts(pol)
    offences = []
    for lane in lane_roles.lanes_where(pol, "paid", "tail"):
        chain, _mirrors = lane_chain(cfg, lane)
        ranks = [lead_rank(entry, pol, paid, None if leads is None else leads.get(lane, ())) for entry in chain]
        if not ranks or 0 not in ranks:
            continue
        last_free = max(index for index, rank in enumerate(ranks) if rank == 0)
        for index, rank in enumerate(ranks):
            if rank == 1 and index < last_free:
                params = chain[index].get("litellm_params") or {}
                offences.append((lane, index + 1,
                                 provider_map.deployment_basket(params) or "?",
                                 str(params.get("model") or "?"),
                                 last_free + 1,
                                 str(((chain[last_free].get("litellm_params")) or {}).get("model") or "?")))
    return offences
def _payload_of(entry):
    """What makes a deployment *this* deployment - everything but the slot it happens to occupy."""
    params = copy.deepcopy(entry.get("litellm_params") or {})
    params.pop("weight", None)
    info = entry.get("model_info")
    info = copy.deepcopy(info) if isinstance(info, dict) else None
    if isinstance(info, dict):
        info.pop("id", None)                  # LiteLLM's deployment identity; a copy must not inherit it
    return params, info
def _put_payload(entry, payload):
    """Put a deployment into a slot, keeping the slot's own name and weight."""
    params, info = payload
    weight = (entry.get("litellm_params") or {}).get("weight")
    fresh = copy.deepcopy(params)
    if weight is not None:
        fresh["weight"] = weight
    entry["litellm_params"] = fresh
    if info is None:
        entry.pop("model_info", None)
    else:
        entry["model_info"] = copy.deepcopy(info)
def paid_to_the_tail(cfg, pol, leads):
    """Reorder every `paid: tail` lane so paid sits behind the free deployments that may lead it. Returns
    `(lane, steps, was, now)` rows.

    Only a free deployment that passes the lane's own head admission (`may_lead`, collected per lane in `leads` by
    `leading_deployments`) moves ahead of a paid one, and nothing else is reordered. A free model under the lane's floor
    keeps the place the ranking gave it - behind the paid row that stood in front of it - and so does a paid row when no free one may lead: a free
    candidate that lost on merit lets the subscription lead (`no_free_head`'s rule), and a weak model never leads because a
    paid one stood in front of it (2026-10-06: `code`, `reasoning` and `review` were led by a lite model, `arbiter` by a
    flash one in place of the strong paid head). A lane not in `leads` was not planned this run and is left alone.

    A lane that *can* be made legal is made legal rather than refused: the refusal below exists for a shape
    this cannot repair, and a config that is never written is an outage of its own. Only the payloads move
    between the slots - the `model_name`s, the weights and every `router_settings.fallbacks` row that names
    them stay exactly where they were, so nothing downstream has to know this happened.
    """
    paid = _quota.paid_accounts(pol)
    moved = []
    for lane in lane_roles.lanes_where(pol, "paid", "tail"):
        chain, mirrors = lane_chain(cfg, lane)
        if len(chain) < 2 or lane not in leads:
            continue
        # The least movement that makes the lane legal: from the first paid row on, the free rows that may lead
        # step up in front of everything that stands there. No other row changes its place relative to another.
        first_paid = next((i for i, entry in enumerate(chain) if _limits.chain_rank(entry, pol, paid) == 1), None)
        pulled = [] if first_paid is None else [i for i in range(first_paid + 1, len(chain))
                                                if lead_rank(chain[i], pol, paid, leads[lane]) == 0]
        if not pulled:
            continue
        order = list(range(first_paid)) + pulled + [i for i in range(first_paid, len(chain)) if i not in pulled]
        was = str(((chain[0].get("litellm_params")) or {}).get("model") or "?")
        steps = len([i for i, j in enumerate(order) if i != j and _limits.chain_rank(chain[j], pol, paid) == 1])
        payloads = [_payload_of(chain[i]) for i in order]
        for slot, payload in zip(chain, payloads):
            _put_payload(slot, payload)
        # The standby is a copy of `-fb1`, so it follows the row it mirrors rather than staying behind.
        for mirror in mirrors:
            _put_payload(mirror, _payload_of(chain[1]))
        now = str(((chain[0].get("litellm_params")) or {}).get("model") or "?")
        moved.append((lane, steps, was, now))
    return moved
def pinned_head(alias, entries):
    """A model held at the head of a tier by hand, against the calculation — or None.

    The catalogue cannot rank what it has never heard of: a freshly released model arrives with no rating
    and no quality index, so the sorting rules drop it to the tail. For an unmeasured model that is right;
    for one we measured ourselves it is not. A pin is the way to say "this one I measured myself".

    With a date, because such models are temporary: when the window closes the provider returns 404,
    `model-prune` removes the entry, and a pin to a missing model is ignored. Either of the two returns
    the tier to the calculation.
    """
    import datetime
    pins = (_state.POLICY_CACHE or {}).get("pin_head") or {}
    want = pins.get(alias)
    if not want:
        return None
    if isinstance(want, str):
        want = {"model": want}
    name = want.get("model")
    # A pin cannot outrank a measurement that says the model cannot do the work. `pin_head.review =
    # ministral8` held a model at the head of an agent lane while `agent_unfit` recorded, of the same
    # model, "answers a probe in 1.7 s and finishes a task in minutes having written nothing".
    if _scoring.is_loop(alias):
        for pattern, reason in ((_state.POLICY_CACHE or {}).get("agent_unfit") or {}).items():
            if str(pattern) in str(name or ""):
                print("   pin %s -> %s refused: agent_unfit `%s` - %s"
                      % (alias, name, pattern, str(reason)[:80]))
                return None
    until = str(want.get("until") or "")
    if until:
        try:
            expired = day_window.day_key(name, time.time()) > datetime.date.fromisoformat(until).isoformat()      # the model's provider's date, not the host's
        except ValueError:
            print("   pin %s: the date \"%s\" is unreadable, keeping the calculation" % (alias, until))
            return None
        if expired:
            print("   the pin of %s to %s expired (%s)" % (name, alias, until))
            return None
    # Either name works: the route alias (`plan-fb4`) or the model the route serves
    # (`minimax/minimax-m3:free`). Only the alias matched before, and a pin can only sensibly be written
    # about a model - so every hand-written pin was dropped with a message nobody was reading.
    found = [e for e in entries if e.get("model_name") == name]
    if not found:
        found = [e for e in entries
                 if name in str((e.get("litellm_params") or {}).get("model") or "")]
    if not found:
        print("   pin %s: the model `%s` is not in the config, keeping the calculation" % (alias, name))
        return None
    return found[0]
def resolve_pinned_candidate(pin, models):
    """Which catalogue candidate a pin (the deployment `pinned_head` found) actually names.

    A bare model id can collide across providers - `kimi-k3` is opencode-go's rate-limited (16/day)
    subscription copy, `deny`-listed everywhere but `plan-paid`, and `moonshotai/kimi-k3` is nim's own,
    unrelated copy. Substring matching against the pin's stringified deployment picks whichever
    candidate `models` happens to list first - measured 2026-09-29, pinning `reasoning` to nim's
    `moonshotai/kimi-k3` matched opencode-go's `kimi-k3` instead and refused the pin as "16 requests a
    day ... spent". An exact match against the pin's own model string (its provider's route prefix stripped)
    is tried first; only when nothing names it exactly does the old loose substring stand in, so an
    unanticipated pin shape still resolves to something rather than nothing.
    """
    pin_model = str((pin.get("litellm_params") or {}).get("model") or pin.get("model_name") or "")
    bare = pin_model
    for prefix in provider_map.route_prefixes():
        if bare.startswith(prefix):
            bare = bare[len(prefix):]
            break
    for candidate in models:
        if str(candidate.get("id") or "") == bare:
            return candidate
    for candidate in models:
        cid = str(candidate.get("id") or "")
        if cid and (cid in str(pin) or str(pin) in cid):
            return candidate
    return None
def pin_admitted(alias, pin, models, tier, pol):
    """Whether a pin may lead `alias`: a pin may reorder, it may not admit.

    It passes the same gates as any head of this lane - the lane's own tier, not whichever tier a loop
    last bound - and a pin that names no candidate this run planned from is refused, not waved through.
    Measured 2026-10-07: model-repair's pins `plan -> cloud-fast` (a 7,000-token request cap on a lane
    that sends 70,000) and `review -> gemma26` (6,000) resolved to no candidate, skipped every check, led
    their lanes and left the room client unable to load any room on them ("context window of 7,000 tokens").
    """
    item = resolve_pinned_candidate(pin, models)
    if item is None:
        print("   pin %s refused: %s is not a candidate this run can check against the lane's gates"
              % (alias, (pin.get("litellm_params") or {}).get("model") or pin.get("model_name")))
        return False
    if not _eligibility.eligible(item, tier, pol, alias):
        print("   pin %s refused: it does not pass the tier's own gates (%s)"
              % (alias, item.get("denied_reason") or "ineligible"))
        return False
    if _eligibility.over_request_cap(item, tier, pol):
        print("   pin %s refused: %s does not accept requests of this size" % (alias, item.get("provider")))
        return False
    return True
def route_missing(item):
    """A candidate whose provider has no route: say so, once per provider, instead of dropping it."""
    provider = item.get("provider")
    if provider_map.route_prefix(provider):
        return False
    if provider not in _state.ROUTE_MISSING_SAID:
        _state.ROUTE_MISSING_SAID.add(provider)
        print("   %s has candidates but no route (prefix/key/base unknown) - it will not be used"
              % provider)
    return True
def as_entry(alias, item, link=False):
    """One `model_list` entry, in the shape the rest of the config already uses. `link`: a row behind the head (it is written under the lane's name and renamed after)."""
    # `:free` stays in the route: OpenRouter serves both variants through one endpoint, and without
    # credits the paid one returns 402 where the free one answers. A `:free` id is the
    # route that says it is the free one.
    params = {"model": provider_map.route_prefix(item["provider"]) + item["id"],
              "timeout": 120}
    # A single-shot answer from a slow strong
    # model is worth waiting for - the lane `lead` and its links carry the lane's own timeout (300 s).
    if _marked.lead() is not None and _marked.lead().base_lane(alias) == _settings.LEAD_LANE:
        params["timeout"] = int(_marked.lead_tier(_state.POLICY_CACHE).get("timeout") or 300)
    # A lane that waits for its answer (role `head_p95_max` over the link timeout) holds its head to the bound the planner chose it by, and the
    # chain to a budget that has room for that head and one more link (`lane_roles.chain_budget`; the gateway reads it from the row, `live_timeout`).
    # A lane a person's client waits on (role `patience`, `lane_roles.hurries`) has a SHORT clock: its head is cut at its share of it and every link
    # behind it gets the rest, so a slow head hands over in time for an answer inside the client's patience (60 s: the head at 25 s, a link at 25 s).
    lane, spec = plan_gate.lane_of(alias), _scoring.role(plan_gate.lane_of(alias), _state.POLICY_CACHE)
    hurries = lane_roles.hurries(spec) and lane != _settings.LEAD_LANE
    waits = (lane_roles.waits(spec) or hurries) and lane != _settings.LEAD_LANE
    if waits and not link:
        params["timeout"] = int(round(lane_roles.head_timeout(spec)))
    elif hurries:
        params["timeout"] = int(round(lane_roles.link_timeout(spec)))
    env = _stores.key_env(item["provider"])
    if env:
        params["api_key"] = env
    base = provider_map.base_of(item["provider"])
    if base:
        params["api_base"] = base
        # The subscription fronts many upstreams and some refuse parameters the others accept (Kimi K3 allows
        # only its default temperature). Let LiteLLM drop them rather than fail the call in production.
        params["drop_params"] = True
        # The provider complained that some of our calls arrive with no session header. Asked of the
        # address rather than of the label, so a generated entry and a hand-written one are treated the
        # same; `deployments_missing_serving_headers` is what covers the ones that never come through here.
        headers = provider_map.serving_headers(base)
        if headers:
            params["extra_headers"] = headers
    free_row = False
    if item.get("free"):
        # `free` is the flag the lane rules read, not a price. A dollar-budget account (free credits, `lane_policy.is_usd_budget`) is
        # charged at list price, so its row carries the catalogue's price or none: LiteLLM's own model map then prices it, and a
        # model nobody priced stays unpriced (counted as such) instead of being written as free.
        if not lane_policy.is_usd_budget(item["provider"]):
            params["input_cost_per_token"] = 0
            params["output_cost_per_token"] = 0
            if not item.get("_prepaid"):
                free_row = True                     # zero is also what an included row of a flat-rate account is written at: only this flag says the vendor's own row costs nothing
        else:
            for key, field in (("input_cost_per_token", "price_in"), ("output_cost_per_token", "price_out")):
                if float(item.get(field) or 0) > 0:
                    params[key] = float(item[field]) / 1e6
    tpm, rpm = _limits.per_minute_limits(item, _state.POLICY_CACHE)
    if tpm:
        params["tpm"] = int(tpm)
    if rpm:
        params["rpm"] = int(rpm)
    entry = {"model_name": alias, "litellm_params": params}
    if item.get("context"):
        entry["model_info"] = {"max_input_tokens": item["context"]}
    # What a call on this row may cost, and whether a person's tool may call its lane: marks a gateway tool reads from the row (`quota_gate`'s client price rule, a client
    # key's `models`) instead of judging again. `price_class`: free | included | priced | unknown (`identity.price_class`; an included row is written at cost 0 too).
    entry.setdefault("model_info", {}).update(price_class=_quota.price_class_of(item, params, _state.POLICY_CACHE), client=spec["client"])
    if waits:
        entry.setdefault("model_info", {})["chain_budget"] = int(lane_roles.chain_budget(spec))      # `live_timeout.lane_budget`: the request's wall clock on this lane
    if free_row:
        entry.setdefault("model_info", {})["free"] = True        # `quota_gate.free_row`: a window of money (`quota_state.paid_only`) does not hold this row
    if item.get("_favour"):
        # The owner's favour placed this deployment first in its lane (`favour.place`): who, until when and why, in the config itself, so a reader of the
        # lane (and the next plan: `ordering._read_live_lanes`) can tell a favoured head from one the planner chose.
        entry.setdefault("model_info", {})["favour"] = dict(item["_favour"])
    if item.get("_measured_pass") and item.get("_measured_until"):
        # A measured pass placed this model here (`chain.measured_candidates`): the owner's word for this model on this lane, narrower than the
        # mark that keeps its provider out of the other lanes. The stamp says which lane and until when, so the rule that polices the marks
        # (`last_chance._offenders`) reads it from the config alone and lets it stand while it is fresh.
        entry.setdefault("model_info", {})["measured_pass"] = {"lane": _marked.last_chance().base_lane(alias) if _marked.last_chance() is not None
                                                                else str(alias), "until": int(item["_measured_until"])}
    return entry
def stamp_price_class(cfg, models, pol):
    """`model_info.price_class` on every row of `cfg` that carries none - a hand-written alias, a pin's copy of one, a row an older planner wrote - by the
    rule `as_entry` stamps a generated row with (`quota.price_class_of`, which is `identity.price_class`), so every row the gateway lists says what a call
    on it may cost. The facts are the catalogue row of the same deployment this run planned from (the same provider and product, `identity.model_key`),
    else the account alone; the row's own cost fields are not read, because a hand-written zero is nobody's price. Measured 2026-10-22: 46 of 123 live
    rows had no class and read as money, and the zero-cost rule before the class read a pay-as-you-go queue written at cost 0 as free. A row nothing
    can judge is `unknown`, which every reader counts as money. A row that has a class keeps it. Returns the names stamped."""
    reg = provider_map.load().registry
    planned = {}
    for item in models or []:
        who = identity.of_row(reg, item)
        if who.sure:
            planned.setdefault((who.entry["id"], identity.model_key(item.get("id"), who, reg).product), item)
    stamped = []
    for entry in (cfg or {}).get("model_list") or []:
        info = entry.get("model_info") if isinstance(entry.get("model_info"), dict) else {}
        if info.get("price_class"):
            continue
        params = {key: value for key, value in (entry.get("litellm_params") or {}).items() if key not in ("input_cost_per_token", "output_cost_per_token")}
        who = identity.of_params(reg, params)
        item = planned.get((who.entry["id"], identity.model_key(params.get("model"), who, reg).product)) if who.sure else None
        info["price_class"] = _quota.price_class_of(item or {"provider": identity.account_of(who)}, params, pol)
        entry["model_info"] = info
        stamped.append(str(entry.get("model_name")))
    return stamped
def box_head(entry, lane, item, pol):
    """The lane's head row `entry` (`as_entry`) cut at the route's time-box, when the lane leads it by one (`ordering.boxed_in`): its `timeout` is the box and
    `model_info.adapt` says so (`base` and `box` the box, `cut` the share of its calls over it), which is what `latency_plan` holds the row to - it
    moves no timeout of a boxed row past the box - and what the gateway's `chain_deadline` stamps a cut by. Only the head: a link behind it is
    the chain's own fallback and keeps the lane's timeout, and the last link of a chain must never be cut with nothing to fall to. Returns `entry`."""
    box = _ordering.boxed_in(item, lane, pol)
    if not box:
        return entry
    seconds = int(box["seconds"])
    entry["litellm_params"]["timeout"] = seconds
    entry.setdefault("model_info", {})["adapt"] = {"base": seconds, "box": seconds, "cut": round(float(box["cut"]), 3)}
    print("   %s: %s is cut at %d s (a time-box: %s %d s: %d%%, those calls fall to the next link; its step p95 is %.0f s, its raw p95 is %.0f s over the %.0f s head bound)"
          % (lane, str(item.get("id"))[:40], seconds, "TTFT over" if box.get("basis") == "ttft" else "total over", seconds, round(100 * float(box["cut"])), box["p95"], box["raw_p95"], _ordering.lane_head_bound(lane, pol)))
    return entry
def stamp_room_start(alias, rows):
    """`model_info.room_start` ({mode: weight}) on each row of lane `alias` a new room may start on (`state.ROOM_START`, filled by `chain._book`); `rows`
    is [(config row, the planned candidate it was written from)]. The gateway reads it at call time (`live_timeout.start_weights`, `room_sticky`); it is
    no part of a deployment's id and needs no restart (`gateway_store.PLANNER_INFO`). A lane the policy does not spread, or one led by a pin, carries
    none. Returns how many rows were stamped."""
    found = _state.ROOM_START.get(alias)
    if not found:
        return 0
    stamped = 0
    for entry, item in rows:
        weights = found["links"].get(_limits.candidate_key(item))
        if weights:
            entry.setdefault("model_info", {})[room_start.INFO] = dict(weights)
            stamped += 1
    return stamped
def add_standbys(cfg, plan):
    """Give every agent lane a second deployment, chosen from what survived the filters.

    An agent lane group used to hold exactly one deployment, and an empty group is not a hop: LiteLLM
    raises `RouterRateLimitError` (a `ValueError`, not an `openai.APIError`), so a cooldown or a pre-call
    filter answers "No deployments available for selected model" instead of falling through the chain.
    Measured on the reasoning lane before this: 14 refusals out of 14 requests, and a room that stopped on
    it twice in three minutes.

    The standby is the lane's own first surviving chain link, so nothing new enters the routing and the
    quality order is unchanged; `weight` keeps it a standby rather than a partner.
    """
    entries = cfg.get("model_list") or []
    added = []
    for lane in lane_roles.lanes_where(_state.POLICY_CACHE, "shape", "loop"):
        if lane not in (plan or {}):
            continue
        mine = [item for item in entries if str(item.get("model_name")) == lane]
        if len(mine) != 1:
            continue                                              # absent, or already accompanied
        links = lane_chain(cfg, lane)[0][1:]                      # in chain order: a link's number is not its place
        if not links:
            continue                                              # nothing survived to stand by
        standby = copy.deepcopy(links[0])
        standby["model_name"] = lane
        standby.setdefault("litellm_params", {})["weight"] = _settings.STANDBY_WEIGHT
        # `model_info.id` is LiteLLM's deployment identity; a copy must not inherit it. Nor a weight a room starts by: the copy is the head group's
        # standby, and the link it copies is a start of its own.
        if isinstance(standby.get("model_info"), dict):
            standby["model_info"].pop("id", None)
            standby["model_info"].pop(room_start.INFO, None)
        mine[0].setdefault("litellm_params", {})["weight"] = _settings.HEAD_WEIGHT
        entries.append(standby)
        added.append("%s + %s" % (lane, links[0].get("model_name")))
    cfg["model_list"] = entries
    return added
def alias_stale_links(cfg, plan):
    """Point `<lane>-fbN` at `<lane>` for every N the plan did not write, and remove that alias the
    moment a later plan fills the same slot with a real deployment. Returns `(added, removed)`.

    A chain is renumbered whenever a basket is paused or a model is denied, so a client holding
    `reasoning-fb1` can find itself naming nothing: LiteLLM answers `400 Invalid model name`, and the
    caller cannot always be changed - the room that burned a day on this has
    `supports_runtime_model_switch: false`.

    On litellm 1.99.0 `model_group_alias` is consulted unconditionally, before this
    router ever looks for a real deployment of the same name -
    `router.py::_common_checks_available_deployment` calls `_get_model_from_alias` first and reassigns
    `model` to the target whenever the map has an entry, and
    `router_utils/common_utils.py::resolve_model_group_alias` is a bare dict lookup with no check for
    whether the original name is itself a real group. So a name cannot be both a real `model_list`
    group and an alias key without the alias winning every time - measured live, `code-fb2..5`,
    `plan-fb2..5`, `review-fb2..5` and `reasoning-fb1..6` carried both at once, and every one of those
    18 hops resolved back to the lane head instead of the fallback deployment sitting right there in
    `model_list`. The old comment above used to claim the alias was "only consulted when the name is
    not a real group" - that described a different version; this one does not do that.
    """
    names = {str(item.get("model_name")) for item in (cfg.get("model_list") or [])}
    settings = cfg.setdefault("router_settings", {})
    aliases = settings.setdefault("model_group_alias", {}) or {}
    added, removed = [], []
    for lane in lane_roles.lanes_where(_state.POLICY_CACHE, "shape", "loop"):
        if lane not in names:
            continue                                              # the lane itself is not there: say nothing
        for number in range(1, 9):
            link = "%s-fb%d" % (lane, number)
            if link in names:
                if link in aliases:
                    del aliases[link]
                    removed.append(link)
                continue                                          # a real group now; no alias may shadow it
            if aliases.get(link) == lane:
                continue
            aliases[link] = lane
            added.append(link)
    settings["model_group_alias"] = aliases
    return added, removed
_CHAIN_LINK = re.compile(r"-fb\d+$")                # a chain link (`code-fb8`): it keeps its own rows
def task_analysis_alias(cfg):
    """The door of the Task Analysis Engine: `model_group_alias[task-analysis] = fast`, written
    by the planner the same way `lane` and the `claude-*` names sit in the config (a name that
    resolves to a lane, never a lane of its own - it takes no head, no measurement, no rating).

    It is written only when the target lane is in the plan: an alias to a name that has no
    deployment answers `Invalid model name` to a bare task string, and `fast` is the lane the
    engine degrades to when the callback is absent, so it must be a lane the gateway serves.
    A lane that was a real `model_list` group of the same name in an older config is not
    shadowed: a real group wins over an alias on this LiteLLM (see `alias_stale_links`).
    Returns the sentence to say, or None when nothing changed."""
    names = {str(item.get("model_name")) for item in (cfg.get("model_list") or [])}
    alias, lane = _settings.TASK_ANALYSIS_ALIAS, _settings.TASK_ANALYSIS_LANE
    if lane not in names:
        return None                                    # the target is not planned: no door this run
    if alias in names:
        return None                                    # a real group owns the name: never shadow it
    settings = cfg.setdefault("router_settings", {})
    aliases = settings.get("model_group_alias") or {}
    if aliases.get(alias) == lane:
        return None
    aliases[alias] = lane
    settings["model_group_alias"] = aliases
    return "   the alias `%s` resolves to `%s`: the Task Analysis Engine's door (its callback " \
           "answers it; without the callback it is a cheap `%s` completion)" % (alias, lane, lane)
def alias_fallbacks(cfg):
    """`{alias: <its target lane's chain>}` for every client alias (`lane`, `claude-opus-5`): the router resolves an alias for the deployment pick but
    looks the fallbacks up under the name the client SENT, so an alias with no row of its own is refused at the first 429 of the lane's head
    ("No fallback model group found for original model_group=lane", measured 2026-11-10). A chain link (`code-fb8`) and a name that is a group of its
    own keep what they have. A row the alias already had is replaced. Run after the alias map and the chains are final. Returns the aliases written.
    """
    names = {str(item.get("model_name")) for item in (cfg.get("model_list") or [])}
    settings = cfg.setdefault("router_settings", {})
    aliases = settings.get("model_group_alias") or {}
    fallbacks = settings.get("fallbacks")
    if not isinstance(fallbacks, list):
        return []
    chains = {}
    for entry in fallbacks:
        if isinstance(entry, dict):
            for head, chain in entry.items():
                chains.setdefault(str(head), list(chain or []))
    written = []
    for alias, target in sorted(aliases.items()):
        alias, target = str(alias), str(target)
        chain = [link for link in chains.get(target, []) if link != alias]
        if alias in names or _CHAIN_LINK.search(alias) or not chain:
            continue
        mine = [entry for entry in fallbacks if isinstance(entry, dict) and alias in entry]
        # A hand-written row (`review-paid: [deep-review, agent]`) is the owner's; only a row made of this target's own links is ours to refresh.
        if any(str(link) != target and not str(link).startswith(target + "-fb") for entry in mine for link in (entry[alias] or [])):
            continue
        if len(mine) == 1 and len(mine[0]) == 1 and list(mine[0][alias] or []) == chain:
            continue
        fallbacks[:] = [entry for entry in fallbacks if not (isinstance(entry, dict) and alias in entry)]
        fallbacks.append({alias: chain})
        written.append(alias)
    return written

__all__ = ['_payload_of','_put_payload', '_twin_fits', 'add_standbys', 'alias_fallbacks', 'alias_stale_links', 'as_entry', 'box_head', 'lead_rank', 'leading_deployments', 'load_stepped_off', 'paid_fallback_violations', 'paid_to_the_tail', 'pin_admitted', 'pinned_head', 'resolve_pinned_candidate', 'route_missing', 'stamp_price_class', 'stamp_room_start', 'step_off_routes', 'stepped_off', 'twin_first', 'write_stepped_off']
