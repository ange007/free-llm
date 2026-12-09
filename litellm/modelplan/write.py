"""`modelplan.write` - what writes: `assemble` (the lock, the rows of every planned lane, everything pruned, stood by, capped and repaired: the config this run would write, kept in `run.draft`), `commit` (the guards that refuse a write, the `.proposed` file, and with `--write` the config itself, the answer-seen and plan-membership documents and the reload), `adapt_main` (`--adapt`: each row's timeout and slow mark by its recent latency, no model called) and the callback table and plan-membership document they use (`callback_rows`, `hook_callbacks`, `plan_membership`, `why_none`, `write_plan_membership`). A phase returns None to go on or an exit code to stop. Level 9: it may import levels 0-8 and not `preview`, the other module of its level.
"""

import copy
import os
import stat
import subprocess
import time
import gateway_store
import filestore                                     # gateway_store has put it on the path
import lane_policy
import lane_roles
import plan_gate
import provider_map
from gateway_store import chain_row_absent, prune_chain_links

from modelplan import answering as _answering
from modelplan import eligibility as _eligibility
from modelplan import lane_rules as _lane_rules
from modelplan import limits as _limits
from modelplan import local as _local
from modelplan import marked as _marked
from modelplan import report as _report
from modelplan import rows as _rows
from modelplan import scoring as _scoring
from modelplan import served as _served
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores
from modelplan import writer as _writer


# gateway-p3 >>
def adapt_main(now=None):
    """`model-plan --adapt`: every 5 minutes (quota-replan). Reads the spend log - no model is called - and moves
    each chain row's `timeout` and slow flag (latency_plan.py). Writes config.yaml only when something moved
    materially; a timeout-only write restarts nothing (live_timeout.py, litellm-reload's soft class). Always returns 0: no move asks for a plan.
    A failing mark that moves is written and printed, and is a gateway hold from the next read of the config (`quota_gate` leaves the link out of the candidate list
    at call time, `live_timeout.failing_links`); it does not reach the order of any chain. A slow flag that moves is written and printed and asks for nothing either."""
    lp = _stores.load_module("latency_plan", _stores.installed("latency_plan.py"))    # the latency rules; None: nothing latency-driven happens
    if lp is None:
        print("adapt: latency_plan.py is not installed - nothing to do")
        return 0
    lock = gateway_store.hold_the_lock(gateway_store.PLAN_LOCK)
    if lock is None:
        print("adapt: another planner run holds the lock - nothing to do")
        return 0
    import time as _time
    import yaml
    now = _time.time() if now is None else now
    pol = _stores.load_policy()
    rules = _answering.head_failing_rules(pol)                # what "a head that fails its calls" means: the one definition the demotion of `served` reads too
    try:
        stats = lp.load_stats(now=now, window=max(rules["window"], rules["timeout_window"]))
    except Exception as error:                                # noqa: BLE001 - no evidence, no change
        print("adapt: the spend log could not be read (%s) - the config is left as it is" % str(error)[:100])
        return 0
    cfg = _stores.load_yaml(gateway_store.CONFIG)
    before = copy.deepcopy(cfg)
    tiers = {name: (rule or {}).get("timeout") for name, rule in (pol.get("tiers") or {}).items()
             if isinstance(rule, dict) and (rule or {}).get("timeout")}
    tiers[_settings.LEAD_LANE] = _marked.lead_tier(pol).get("timeout") or tiers.get(_settings.LEAD_LANE)
    report = lp.adapt_cfg(cfg, stats, now, tier_timeouts=tiers, fail_rules=rules)
    for group, model, old, new in report["timeouts"]:
        print("   adapt: %s %s timeout %d -> %d s" % (group, model, old, new))
    for model, slow in report["flags"]:
        print("   adapt: %s is %s" % (model, "slow - noted; it no longer changes the order" if slow
                                      else "back to normal"))
    for lane, model, failing in report.get("failing", []):
        print("   adapt: %s is %s" % (model, "failing its recent calls on %s - the gateway holds it out of the candidate lists there (the lane's last live link excepted)" % lane if failing
                                      else "answering again on %s - the gateway's hold on it ends" % lane))
    if not report["changed"]:
        print("adapt: nothing moved materially (%d deployment(s) read)" % len(stats))
        return 0
    try:
        gateway_store.write_config(cfg, "adapt", path=gateway_store.CONFIG, before=before)       # timeouts and flags only: the order check holds
    except gateway_store.Refused as refusal:
        print("adapt: refused to write (%s) - the config is left as it is" % "; ".join(refusal.args[0]))
        return 0
    print("adapt: wrote %s in one step (%d timeout(s), %d flag(s), %d failing mark(s))" % (gateway_store.CONFIG, len(report["timeouts"]),
                                                                       len(report["flags"]), len(report.get("failing", []))))
    return 0


def callback_rows():
    """`(module file, handler, ensure_callback options, sentence said when it was listed)`, in the order they are listed. Why each module
    exists is in its own docstring: the context check of a single-deployment local model (`local_window`: 300 s timeouts on `agent`,
    2026-09-23), the wall clock of a streamed call (`stream_deadline`: a thinking model streams a chunk a second, so 120 s held a room for
    469 s) and of a chain (`chain_deadline`: five links walked for 980 s), the two gates that refuse a lane's callers (`last_chance_gate`,
    `lead_gate`: first), the wait for a whole lane's earliest return (`lane_wait`, in the place of `rpm_gate`: 3,125 of 7,950 requests of
    the flood night answered 429 without waiting), the room's stickiness (`room_sticky`: 18% of a room's consecutive calls were answered by
    another model with no failure between them), the session header (`session_header`: one fixed session id for every room) and the quota gate (a spent allowance answered every request 429: 2831 in 30 minutes)."""
    rows = [
        (_settings.LOCAL_WINDOW_MODULE, _settings.LOCAL_WINDOW_CALLBACK, {},
         "   local: %s added to litellm_settings.callbacks, so the context check can read a single-deployment local model"
         % _settings.LOCAL_WINDOW_CALLBACK),
        (_settings.STREAM_DEADLINE_MODULE, _settings.STREAM_DEADLINE_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: a streamed call with no answer by its row's timeout moves to the fallbacks"
         % _settings.STREAM_DEADLINE_CALLBACK),
        (_settings.CHAIN_DEADLINE_MODULE, _settings.CHAIN_DEADLINE_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: a request stops opening links once its chain budget is spent"
         % _settings.CHAIN_DEADLINE_CALLBACK),
    ]
    if _marked.last_chance() is not None:
        rows.append((_settings.LAST_CHANCE_GATE_MODULE, "last_chance_gate.handler", {"first": True},
                     "   last_chance_gate.handler added FIRST in litellm_settings.callbacks: only the ladder's key may call the "
                     "last-chance lane"))
    if _marked.lead() is not None:
        rows.append((_settings.LEAD_GATE_MODULE, "lead_gate.handler", {"first": True},
                     "   lead_gate.handler added FIRST in litellm_settings.callbacks: only the orchestrator's own single-shot callers may "
                     "call the lead lane"))
    if lane_roles.paid_variant_names(_state.POLICY_CACHE):
        rows.append((_settings.PAID_VARIANT_GATE_MODULE, _settings.PAID_VARIANT_GATE_CALLBACK, {"first": True},
                     "   %s added FIRST in litellm_settings.callbacks: only the paid client key may call a `-paid` variant (%s)"
                     % (_settings.PAID_VARIANT_GATE_CALLBACK, ", ".join(lane_roles.paid_variant_names(_state.POLICY_CACHE)))))
    if lane_roles.lanes_where(_state.POLICY_CACHE, "rooms", False):
        rows.append((_settings.ROOM_GATE_MODULE, _settings.ROOM_GATE_CALLBACK, {"first": True},
                     "   %s added FIRST in litellm_settings.callbacks: no room's key may call a lane a person's client calls (%s)"
                     % (_settings.ROOM_GATE_CALLBACK, ", ".join(lane_roles.lanes_where(_state.POLICY_CACHE, "rooms", False)))))
    rows += [
        (_settings.LANE_WAIT_MODULE, _settings.LANE_WAIT_CALLBACK, {"replace": _settings.RPM_GATE_CALLBACK},
         "   %s listed in litellm_settings.callbacks (in the place of rpm_gate): a request whose whole lane is out of capacity "
         "waits for the earliest return instead of failing at once" % _settings.LANE_WAIT_CALLBACK),
        (_settings.ROOM_STICKY_MODULE, _settings.ROOM_STICKY_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: a room keeps being served by the link of its lane that holds its prompt cache "
         "until that link fails" % _settings.ROOM_STICKY_CALLBACK),
        (_settings.SESSION_HEADER_MODULE, _settings.SESSION_HEADER_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: a provider that asks for a session id per conversation gets the caller's own, "
         "and the orchestrator's user agent where it asks for one" % _settings.SESSION_HEADER_CALLBACK),
        (_settings.QUOTA_GATE_MODULE, _settings.QUOTA_GATE_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: a provider whose daily allowance is spent leaves the candidate lists until "
         "its reset" % _settings.QUOTA_GATE_CALLBACK),
        (_settings.TASK_ANALYSIS_MODULE, _settings.TASK_ANALYSIS_CALLBACK, {},
         "   %s added to litellm_settings.callbacks: the Task Analysis Engine answers the "
         "`%s` alias (a document, not a completion) before the router walks any chain"
         % (_settings.TASK_ANALYSIS_CALLBACK, _settings.TASK_ANALYSIS_ALIAS)),
    ]
    return rows
def hook_callbacks(cfg, say=print):
    """List every callback of `callback_rows` whose module is installed; `say` is told one sentence per list it changed."""
    for module_file, handler, options, sentence in callback_rows():
        if _rows.ensure_callback(cfg, module_file, handler, **options):
            say(sentence)
def why_none(basket, facts):
    """`{"code", "vars"}` for a provider the written config gives no lane: the first of WHY_NONE_CODES that holds.

    `facts`: paused {name: rule}, failing {name: why}, enabled (names), spent {basket: (until, why, free_only)},
    scarce and members (names: scarce accounts; lead and last-chance members), pooled (every row the run planned
    from), plan ({lane: rows}), tiers ([(lane, tier)]), pol."""
    names = provider_map.names_of(basket)

    def first(table):
        return next((table[name] for name in sorted(names) if name in table), None)
    rule = first(facts["paused"])
    if isinstance(rule, dict) and rule.get("needs_owner"):
        return {"code": "needs_owner", "vars": {"reason": rule.get("owner_reason") or "", "billing_url": rule.get("billing_url") or "",
                                                "next_check": rule.get("check_at")}}
    if rule is not None:
        return {"code": "paused", "vars": {"until": (rule.get("retry_after") or rule.get("back_at"))
                                           if isinstance(rule, dict) else None}}
    error = first(facts["failing"])
    if error is not None:
        return {"code": "failing", "vars": {"error": error}}
    if not names & set(facts["enabled"]):
        return {"code": "not_enabled", "vars": {}}
    hit = first(facts["spent"])
    if hit is not None:
        return {"code": "quota_spent", "vars": {"until": int(hit[0]) if hit[0] else None, "why": hit[1]}}
    env = _stores.missing_key_for_provider(basket)
    if env:
        return {"code": "no_key", "vars": {"env": env}}
    if names & facts["scarce"] and not names & facts["members"]:
        return {"code": "scarce_not_member", "vars": {}}
    rows = [m for m in facts["pooled"] if str(m.get("provider") or "") in names]
    if not rows:
        return {"code": "no_eligible_model", "vars": {"n": 0, "reason": "the catalogue holds no model of it"}}
    found = _eligibility.absent_providers({str(m.get("provider")) for m in rows}, rows, facts["plan"], facts["tiers"], facts["pol"])
    if found:
        _provider, count, reasons = found[0]
        return {"code": "no_eligible_model", "vars": {"n": count, "reason": reasons[0][0] if reasons else ""}}
    return {"code": "refused_by_plan", "vars": {}}
def plan_membership(cfg, lanes, providers, facts, now=None):
    """The membership file's content: `{"version": 1, "written", "providers": {basket: {"lanes": {lane: [links]},
    "why_none": {...} | None}}}`. A lane is a deployment's `model_name` without its `-fb<n>`, counted only when it is
    one of `lanes` (a by-name group or a hand-written alias is not a lane); the basket is the one the deployment
    spends (`provider_map.deployment_basket`). `providers`: every provider the catalogue, `enabled` or a lane mark
    names."""
    placed = {}
    for entry in (cfg or {}).get("model_list") or []:
        name = str((entry or {}).get("model_name") or "")
        lane = plan_gate.lane_of(name)
        basket = provider_map.deployment_basket((entry or {}).get("litellm_params") or {})
        if lane in lanes and basket:
            links = placed.setdefault(basket, {}).setdefault(lane, [])
            if name not in links:
                links.append(name)
    baskets = {provider_map.basket_of(name) or str(name) for name in providers} | set(placed)
    out = {}
    for basket in sorted(baskets):
        mine = {lane: sorted(links, key=lambda n: (n != lane, int(n.rsplit("-fb", 1)[-1]) if n != lane else 0))
                for lane, links in sorted((placed.get(basket) or {}).items())}
        out[basket] = {"lanes": mine, "why_none": None if mine else why_none(basket, facts)}
    return {"version": 1, "written": int(time.time() if now is None else now), "providers": out}
def write_plan_membership(content):
    """In one step (the panel reads it while it is written); a refusal to write is said, never fatal - the config is
    already written, and the page then shows the previous membership."""
    path = _settings.plan_membership_path()
    try:
        gateway_store.write_json(path, content)
        print("Wrote %s (%d provider(s))" % (path, len(content.get("providers") or {})))
    except Exception as error:                                    # noqa: BLE001
        print("  [!] %s was not written: %s" % (path, str(error)[:120]))
def _assemble_lane(alias, picked, entries, pol, before, fallbacks, models, ordered_tiers, deduped):
    """One lane's rows: its head (or pin), its chain links and the fallback rows for each. Returns the running count of duplicate chain rows not written."""
    # Before the chain is written: the primary's twin on another provider, if there is one, leads the
    # fallbacks. Three lanes died on one 429 tonight while exactly such a twin sat unused in the config.
    # The twin comes from what this run plans from - enabled services only, and never one whose
    # purse is spent. From the whole catalogue it was a stepped-off subscription: measured
    # 2026-09-23, four `-fb1` links and one standby on `https://opencode.ai/zen/go/v1` while
    # `paid: opencode-go` was false and every call to it answered `Go usage limit exceeded`.
    # 2026-10-01: a twin must obey the lane exclude_providers too - Cloudflare glm-5.3 sat beside NIM glm-5.3
    # at the head of four room lanes, where its 10k neurons a day cannot carry one 70k-token call.
    # ...and its request cap: groq qwen3.8-27b (7k cap) became the twin on  (70k requests).
    _tier = (((_state.POLICY_CACHE or {}).get("tiers") or {}).get(alias) or {})
    # The lane `lead` is in the owner's order and the rating's, and a twin or a pin would only reorder it.
    is_lead = _marked.lead() is not None and alias == _settings.LEAD_LANE
    # The queue's order is the owner's too: a twin on another provider would be put ahead of the scarce
    # tail, or behind it, against the order the lane states.
    if not is_lead and alias != _settings.LAST_CHANCE_LANE:
        picked = _writer.twin_first(picked, {"planned": [m for m in models if _writer._twin_fits(m, _tier, alias)]})
    pin = None if is_lead else _writer.pinned_head(alias, entries)
    # A pin may reorder, and it
    # may not put a last-chance provider into a lane that is not the queue.
    if pin and alias != _settings.LAST_CHANCE_LANE and _marked.last_chance_violations(
            {"model_list": [dict(pin, model_name=alias)]}, pol):
        print("   pin %s refused: %s is a last-chance provider" % (alias, pin.get("model_name")))
        pin = None
    # The pin is refused here rather than inside `pinned_head`, because that function reads
    # POLICY_CACHE - empty at import, filled later - and the guard silently never fired.
    # A pin may reorder; it may not admit. Measured: `code` and `reasoning` are headed by a route
    # whose own bench record says `tools_ok: false` and whose provider cap is a quarter of the lane's
    # request size, because the pin was checked against a date and `agent_unfit` and nothing else.
    if pin and not _writer.pin_admitted(alias, pin, models, dict(ordered_tiers).get(alias) or _tier, pol):
        pin = None
    if pin and _scoring.is_loop(alias, pol):
        for pattern, reason in (pol.get("agent_unfit") or {}).items():
            if str(pattern) in str(pin):
                print("   pin %s -> %s refused: agent_unfit `%s` - %s"
                      % (alias, pin, pattern, str(reason)[:70]))
                pin = None
                break
    chain = []
    if pin:
        # The pinned model leads the tier and the calculated head becomes the first fallback — so that
        # when the pin expires or the model is removed, its place is taken by the one that would have
        # led the tier without any pin.
        head = copy.deepcopy(pin)
        head["model_name"] = alias
        entries.append(head)
        print("   %s is led by the pinned %s" % (alias, pin.get("model_name")))
        rest = picked
    else:
        entries.append(_writer.box_head(_writer.as_entry(alias, picked[0]), alias, picked[0], pol))
        rest = picked[1:]
    # Each link keeps the name it had: a dropped link no longer renames the rows behind it, so it is a chain edit
    # the running proxy applies itself, not a restart (gateway_store.link_names).
    links = [_writer.as_entry(alias, m, link=True) for m in rest]
    if not pin:                       # the rows a new room may start on carry its weight (`room_start`); a pinned lane is led by its pin alone
        _writer.stamp_room_start(alias, [(entries[-1], picked[0])] + list(zip(links, rest)))
    for entry, sub in zip(links, gateway_store.link_names(before, alias, links)):
        entry["model_name"] = sub
        entries.append(entry)
        chain.append(sub)
    if chain:
        if chain_row_absent(fallbacks, alias, chain):
            fallbacks.append({alias: chain})
        else:
            deduped += 1
        # And every link gets the rest of the chain as its own fallbacks. A caller that names a link -
        # a room pinned to `reasoning-fb1` by an older bridge, a workstation with a stale profile -
        # otherwise sits on one deployment with nowhere to go: measured, an hour of "No deployments
        # available for selected model" against a chain whose head was answering in four seconds.
        for position, link in enumerate(chain):
            tail = chain[position + 1:]
            if tail:
                if chain_row_absent(fallbacks, link, tail):
                    fallbacks.append({link: tail})
                else:
                    deduped += 1
    return deduped
def assemble(run):
    """The config this run would write: the lock (held until the run ends, in `run.draft`), the rows of every planned lane, then everything that is pruned, standing by, capped, repaired or refused for a key. Returns None to go on, or an exit code."""
    args, only = run.args, run.only
    enabled, lp, models, on_pause, ordered_tiers, plan, pol = run.inputs.enabled, run.inputs.lp, run.pool.models, run.inputs.on_pause, run.plan.ordered_tiers, run.plan.plan, run.inputs.pol
    # One writer at a time, taken here because this is the only place that writes the config and restarts
    # the proxy. Three guards held three different lock files, which is no mutual exclusion at all.
    lock = gateway_store.hold_the_lock(gateway_store.PLAN_LOCK)
    if lock is None:
        print("another plan is being written right now - stopping rather than racing it")
        return 0

    cfg = _stores.load_yaml(gateway_store.CONFIG)
    before = copy.deepcopy(cfg)
    latency_before = lp.snapshot(cfg) if lp is not None else {}
    # What has to be removed is not only the primary aliases but their fallbacks: `code-fb1` is not a key of
    # the plan, so every run added a new set and left the previous one. LiteLLM keeps identically named
    # entries for load balancing, so a request for `code` was scattered across every historical choice —
    # including the ones later banned by measurement. 24 runs produced 790 blocks under 96 names.

    # The queue's rows are this file's whenever it plans the whole config: a queue that was unmarked (or has
    # no model left) must lose its rows, not keep the ones a previous run wrote.
    owns_queue = (not only) or _settings.LAST_CHANCE_LANE in only

    # The lane `lead` is this file's too: a lead lane that is no longer wanted, or has
    # no model left, loses its rows rather than keeping the ones a previous run wrote.
    owns_lead = (not only) or _settings.LEAD_LANE in only

    def ours(alias):
        alias = str(alias or "")
        if owns_queue and _marked.last_chance() is not None and _marked.last_chance().base_lane(alias) == _settings.LAST_CHANCE_LANE:
            return True
        if owns_lead and _marked.lead() is not None and _marked.lead().base_lane(alias) == _settings.LEAD_LANE:
            return True
        return alias in plan or plan_gate.lane_of(alias) in plan

    entries = [e for e in (cfg.get("model_list") or []) if not ours(e.get("model_name"))]
    # `ours`, not `set(plan)`: this same pass writes a row for every *link* behind a lane, so it has
    # to be the pass that removes them too. `set(plan)` holds the lane names only, so every link row
    # from every previous run survived - which is both of this task's leaks in one predicate. When
    # `plan-paid` drops its `midchain_unsafe` position the deployment goes and the row naming it used
    # to stay (`plan-paid-fb1`, dangling, rewritten five times); and the link rows that were still
    # wanted were appended on top of the surviving copies, 222 rows for 61 unique pairs. Removing a
    # chain position and removing the link that names it are now one write, the way
    # `unroute_provider()` already keeps a provider-level removal and its references in step.
    fallbacks = [f for f in ((cfg.get("router_settings") or {}).get("fallbacks") or [])
                 if not (isinstance(f, dict) and any(ours(head) for head in f))]
    deduped = 0
    for alias, picked in plan.items():
        if not picked:
            continue
        deduped = _assemble_lane(alias, picked, entries, pol, before, fallbacks, models, ordered_tiers, deduped)
    # A planner that planned nothing must not write. On a host with no measurements every tier reports
    # "0 models pass the conditions", and writing that emptied a working config: every request answered
    # `Invalid model`. If nothing was planned for any alias, the existing config is better than ours.
    planned = [alias for alias, picked in plan.items()
               if picked and (alias != _settings.LAST_CHANCE_LANE or _settings.LAST_CHANCE_LANE in only)]
    _warn_no_free_lanes(args)
    if not planned:
        print("Nothing was planned for any tier: no ratings, no measurements, or every candidate is denied.")
        print("The config is left exactly as it was. `model-bootstrap` writes a starter one from what the")
        print("providers claim; `model-guard` then measures the lanes and this tool takes over.")
        return 1

    cfg["model_list"] = entries
    _stamp_rows(cfg, models, pol, lp, latency_before)
    _drop_denied(cfg, fallbacks, pol)

    _drop_paused(cfg, fallbacks, on_pause)

    _state.STEPPED_OFF_WRITE.clear()
    stash = _writer.step_off_routes(cfg, fallbacks, _writer.stepped_off(pol, enabled), ours, pol)
    if stash is not None:
        _state.STEPPED_OFF_WRITE["stash"] = stash

    cfg.setdefault("router_settings", {})["fallbacks"] = fallbacks
    if deduped:
        print("   %d duplicate chain row(s) not written - an equivalent row for that head was "
              "already there" % deduped)

    # Before the rates, because a standby is a deployment that competes for the allowance too.
    standbys = _writer.add_standbys(cfg, plan)
    if standbys:
        print("   %d lane(s) given a standby inside the group: %s" % (len(standbys), ", ".join(standbys)))

    _settle_rates(cfg, pol, plan)

    _finish_plan(cfg)
    run.draft.cfg, run.draft.before, run.draft.lock = cfg, before, lock
def _warn_no_free_lanes(args):
    """Say once that a lane was left alone because no free model fits it."""
    # One warn notice per run that
    # left a lane alone, on the write path only (a bare --apply is a preview and stays quiet).
    if _state.NO_FREE_LANES and args.write:
        _stores.notify_warn("model-plan: no free model for lane %s: check the catalogue/probe. %s left as %s "
                    "was, and nothing was moved onto a paid provider."
                    % (", ".join(sorted(_state.NO_FREE_LANES)), "It was" if len(_state.NO_FREE_LANES) == 1 else "They were",
                       "it" if len(_state.NO_FREE_LANES) == 1 else "they"), "no-free-model")
def _stamp_rows(cfg, models, pol, lp, latency_before):
    """Stamp the price class on rows nobody generated and carry the latency marks of the previous rows."""
    # Every row says what a call on it may cost: the generated ones were stamped by `as_entry`, the rest (hand-written aliases, a pin's copy) by the same rule here.
    unstamped = _writer.stamp_price_class(cfg, models, pol)
    if unstamped:
        print("   %d row(s) not generated here given their price class: %s" % (len(unstamped), ", ".join(sorted(set(unstamped))[:8]) + (" ..." if len(set(unstamped)) > 8 else "")))
    # Regenerated lane rows get the timeout and slow mark their previous
    # version had (the row is the state); a fresh row's own timeout is its base.
    if lp is not None and latency_before:
        carried = lp.restore(cfg, latency_before)
        if carried:
            print("   latency: %d row(s) carry the timeout and slow mark of their previous version" % carried)
def _drop_denied(cfg, fallbacks, pol):
    """Remove the deployments of a denied model, and what the chains name that is gone."""
    # A paused basket keeps no deployments: `enabled` decides what is *planned*, and an entry left in
    # `model_list` is still reachable by an alias or by a chain position that predates the pause. Measured:
    # ten hours after openrouter was paused, its entries took 926 attempts and 0 successes.
    # A denied model keeps no deployment either: a deny with no scope, or one scoped to the provider this
    # entry spends, means nothing may route there - and a standalone entry is reachable by name even when no
    # chain mentions it. A deny scoped to particular tiers is left in place: that is a statement about
    # lanes, not about the model existing.
    denies = pol.get("deny") or {}
    if denies:
        keep, dropped = [], []
        for item in cfg.get("model_list") or []:
            params = item.get("litellm_params") or {}
            bare = str(params.get("model") or "").split("/")[-1]
            names = provider_map.names_of_params(params)
            hit = ""
            for pattern, rule in denies.items():
                if not lane_policy.deny_matches(pattern, rule, (bare,)):
                    continue
                scope = rule if isinstance(rule, dict) else {}
                tiers = scope.get("tiers") or []
                if tiers:
                    # About lanes, not about existence - so this model's deployments on *other* lanes
                    # stay, and that principle is unchanged. What was too coarse was dropping the whole
                    # question: a row's `model_name` **is** a lane name, so keeping one whose lane sits
                    # inside the deny's own `tiers:` keeps the model serving precisely the lane it is
                    # denied on.
                    #
                    # This is the disagreement between this tool and `policy-drift`, settled here in
                    # favour of `policy-drift`'s reading. Measured
                    # 2026-09-21: `minimax-m3` is denied on `providers: [opencode-go]` for every lane
                    # including `reasoning-paid-value`, and `reasoning-paid-value` was serving
                    # `openai/minimax-m3` through `https://opencode.ai/zen/go/v1` - a route with 1
                    # success in its last 7 calls. `policy-drift` had been reporting it as a live
                    # violation and was right to. Selection already refuses such a candidate; this is the
                    # pruner catching up with selection, so a row that predates a deny cannot outlive it.
                    #
                    # A lane cannot be emptied by this: `model-plan` refuses to write a config in which a
                    # lane it currently serves has no deployment (2026-09-21), and that guard is below.
                    lane = plan_gate.lane_of(item.get("model_name"))
                    if lane not in tiers:
                        continue
                providers = scope.get("providers") or []
                if providers and not (names & set(providers)):
                    continue
                hit = str(pattern)
                break
            if hit:
                dropped.append("%s (%s)" % (item.get("model_name"), hit))
                continue
            keep.append(item)
        if dropped:
            cfg["model_list"] = keep
            print("   removed %d deployment(s) of denied model(s): %s"
                  % (len(dropped), ", ".join(sorted(dropped)[:6])))
            names = {str(item.get("model_name")) for item in keep}
            for entry in fallbacks:
                for alias, chain in list(entry.items()):
                    entry[alias] = [name for name in chain if name in names]
def _drop_paused(cfg, fallbacks, on_pause):
    """Remove the deployments of a paused basket, and what the chains name that is gone."""
    if on_pause:
        keep, dropped = [], []
        for item in cfg.get("model_list") or []:
            params = item.get("litellm_params") or {}
            names = provider_map.names_of_params(params)
            hit = sorted(names & set(on_pause))
            if hit:
                dropped.append("%s (%s)" % (item.get("model_name"), hit[0]))
                continue
            keep.append(item)
        if dropped:
            cfg["model_list"] = keep
            print("   removed %d deployment(s) of paused basket(s): %s"
                  % (len(dropped), ", ".join(sorted(dropped)[:6])
                     + (" …" if len(dropped) > 6 else "")))
            # And the chains cannot name what no longer exists.
            names = {str(item.get("model_name")) for item in keep}
            for entry in fallbacks:
                for alias, chain in list(entry.items()):
                    entry[alias] = [name for name in chain if name in names]
def _settle_rates(cfg, pol, plan):
    """The allowance rates and caps on the final list of deployments, then the stale links and the client aliases."""
    # Last, because it needs the final list: the pauses and the denies have already removed what they
    # remove, and a deployment that is gone is not competing for the allowance.
    _limits.share_account_rates(cfg, pol, plan)
    for line in _limits.account_counter_lines(cfg, pol, plan):
        print(line)
    # provider-limits >>
    capped = _limits.request_caps_on_deployments(cfg, pol)
    if capped:
        print("   %d deployment(s) given the policy's per-request cap as max_input_tokens: %s"
              % (len(capped), ", ".join(capped[:8]) + (" ..." if len(capped) > 8 else "")))
    # << provider-limits

    # And a safety net for whoever still names a link that this plan did not write.
    stale, restored = _writer.alias_stale_links(cfg, plan)
    if stale:
        print("   %d stale chain link(s) now resolve to their lane: %s"
              % (len(stale), ", ".join(stale[:8]) + (" …" if len(stale) > 8 else "")))
    if restored:
        print("   %d chain link(s) had a stale alias removed - a real deployment now "
              "fills that slot and no longer sits behind an alias shadowing it: %s"
              % (len(restored), ", ".join(restored[:8]) + (" …" if len(restored) > 8 else "")))

    # A client alias of a lane (`lane`, `claude-*`) walks its target's chain: the router keys fallbacks by the name the client sent.
    # The Task Analysis door is written first, so it gets the same fallback treatment as the other client aliases.
    door = _writer.task_analysis_alias(cfg)
    if door:
        print(door)
    walks = _writer.alias_fallbacks(cfg)
    if walks:
        print("   %d client alias(es) given their lane's fallback chain: %s" % (len(walks), ", ".join(walks[:8]) + (" …" if len(walks) > 8 else "")))
def _finish_plan(cfg):
    """The last passes over the finished config: the local endpoints, the provider model rows, the hook callbacks, the proxy's general settings, the key check and the chain rows that name nothing."""
    # The one door the file has: whatever route a deployment took into `cfg`, it does not leave here
    # with a key nobody has.
    # Before the key gate, and for the same reason it exists: this is the last point that sees every
    # deployment the proxy will be handed, whichever route it took in.
    for runtime, base, rows, moved in _local.local_endpoints(cfg):
        print("   %s: %d deployment(s) carry %s%s" % (runtime, rows, base, " (%d changed)" % moved if moved else ""))
    for entry, changed in _local.local_window_rows(cfg):
        window = int((entry.get("adapter") or {})["num_ctx"])
        print("   %s: %d deployment(s) set to %s, num_ctx %d, max_input_tokens %d: %s"
              % (entry["id"], len(changed), entry.get("route_prefix") or entry.get("prefix"), window,
                 window - int((entry.get("adapter") or {}).get("output_reserve") or 0), ", ".join(changed)))
    # After every rate, cap and local rewrite, so a name carries its deployment's final params: one row per free deployment, `<account>:<model>`, no chain.
    named = _rows.with_provider_model_rows(cfg)
    print("   %d provider model name(s) written: one free deployment each, no fallbacks%s" % (len(named), (" (%s ...)" % ", ".join(named[:3])) if named else ""))
    hook_callbacks(cfg)
    for sentence in _rows.proxy_general_settings(cfg):
        print(sentence)
    mirrored = _rows.local_context_fallbacks(cfg)
    if mirrored:
        print("   context_window_fallbacks (links with a larger window) set for %s - an oversize prompt "
              "moves to a larger window or ends at once" % ", ".join(mirrored))
    _rows.deployments_missing_serving_headers(cfg)

    keyless = _rows.deployments_without_a_key(cfg)
    if keyless:
        print("   %d deployment(s) refused for a key that is in no environment: %s"
              % (len(keyless), ", ".join(sorted(set(keyless)))))

    # Every write ends the same way, whether or not anything above pruned something: no chain list
    # may name a deployment this file does not hold. This is part of the write, not a cleanup pass a
    # caller has to remember - `--check` and a `--apply` without `--write` never reach this line, and
    # a row that dangles here would be a row the proxy reads.
    lost, collapsed = prune_chain_links(cfg)
    if lost:
        print("   %d chain row(s) dropped for naming a deployment that is not in this config" % lost)
    if collapsed:
        print("   %d duplicate chain row(s) collapsed" % collapsed)
def commit(run):
    """The guards that refuse a write, the proposal file, and with `--write` the config itself, the answer-seen and plan-membership documents and the reload. Returns the exit code."""
    import yaml
    args = run.args
    before, broken_providers, cfg, enabled, have, lc_names, lead_names, leads, models, on_pause, ordered_tiers, paid_providers, plan, pol, pooled, quota_spent, scarce = run.draft.before, run.inputs.broken_providers, run.draft.cfg, run.inputs.enabled, run.pool.have, run.inputs.lc_names, run.inputs.lead_names, run.plan.leads, run.pool.models, run.inputs.on_pause, run.plan.ordered_tiers, run.inputs.paid_providers, run.plan.plan, run.inputs.pol, run.plan.pooled, run.inputs.quota_spent, run.inputs.scarce
    # The last question before the file exists: would this write leave a lane with no deployment at all?
    # `model_list` is rebuilt from `plan` above, and that loop skips a lane whose candidate list came back
    # empty (`if not picked: continue`) *after* `ours()` has already removed that lane's previous rows. So
    # an empty candidate list does not slow a lane down, it deletes the alias; the proxy then answers
    # `Invalid model name passed in model=<lane>` and a room dies on the first one, permanently. Measured
    # 2026-09-21: `review` took four such refusals between 19:55 and 20:25 EEST for key alias
    # `<bridge key>` (LiteLLM_SpendLogs), and `reasoning` and `fast` two more at 19:38:12 from
    # model-repair's own probe. The guard that already asks this - "does every tier still have something to
    # route to?" - lives under `--check`, which returns before it can write anything, so the path that
    # actually writes never asked. A lane led by a slower model is a degradation; a lane that does not
    # exist is an outage, so this refuses and leaves the previous config live.
    lanes = set(plan) | set(pol.get("tiers") or {})
    served_before = {str(e.get("model_name")) for e in (before.get("model_list") or [])}
    served_after = {str(e.get("model_name")) for e in (cfg.get("model_list") or [])}
    # The store's own guard (every lane `before` serves, not just this run's plan and tiers) so the message
    # here and the refusal in `write_config` are one rule. The queue and the lead lane are this file's to retire.
    emptied = gateway_store.emptied_lanes(
        before, cfg, gateway_store.guarded_lanes(before, lanes, {_settings.LAST_CHANCE_LANE, _settings.LEAD_LANE}))
    if emptied:
        print("  [!!] refusing to write: %d lane(s) would be left with no deployment at all: %s"
              % (len(emptied), ", ".join(emptied)))
        print("  [!!] the live config is unchanged and the proxy was not restarted. A lane that does not")
        print("       exist answers `Invalid model name` to every caller and kills every room using it.")
        print("       `model-plan --check` prints what each tier could still be led by.")
        _stores.notify_warn("model-plan refused to write a config that would leave %s with no deployment. "
                    "The previous config is still live." % ", ".join(emptied), "write-refused-empty-lane")
        return 1
    # Not a lane, so not an outage - but an alias a workstation profile or a pinned room may still name by
    # hand, and the pause and deny filters above remove those deliberately. Said, not refused.
    vanished = sorted(served_before - served_after - lanes - {n for n in served_before if "-fb" in n}
                      - set((cfg.get("router_settings") or {}).get("model_group_alias") or {}))
    if vanished:
        print("   %d alias(es) this config no longer serves: %s"
              % (len(vanished), ", ".join(vanished[:8]) + (" …" if len(vanished) > 8 else "")))

    # `paid_fallback_only` is a promise about this file, and until now nothing compared the two. Last,
    # after every pass that can still move a deployment - the pruner, the standbys, the aliases - because
    # the position a lane is written with is the only position that matters. First repair, then refuse:
    # a lane that can be made legal is made legal, and what survives that is not written at all.
    for lane, steps, was, now in _writer.paid_to_the_tail(cfg, pol, leads):
        print("   %s: %d paid deployment(s) moved behind free that may lead it; the lane is led by %s%s"
              % (lane, steps, now, "" if now == was else " (it was %s)" % was))
    offences = _writer.paid_fallback_violations(cfg, pol, leads)
    if offences:
        print("  [!!] refusing to write: %d paid deployment(s) stand ahead of a free one on a lane the "
              "policy says paid may only fall back onto" % len(offences))
        for lane, step, service, model, free_step, free_model in offences:
            print("       %s: %s (%s) at step %d, while %s is still free at step %d"
                  % (lane, model, service, step, free_model, free_step))
        print("  [!!] the live config is unchanged and the proxy was not restarted. A lane led by a spent")
        print("       subscription answers `Go usage limit exceeded`, and LiteLLM turns that refusal into")
        print("       a per-deployment cooldown as long as the provider's retry-after - 19.8 days on")
        print("       2026-09-22. `model-plan --dry-run %s` says the same thing about a file." % gateway_store.CONFIG)
        _stores.notify_warn("model-plan refused to write a config putting a paid deployment ahead of a "
                    "free one on %s. The previous config is still live."
                    % ", ".join(sorted({row[0] for row in offences})), "write-refused-paid-ahead")
        return 1

    # paid-money-is-spent-only-by-an-explicit-last-rung >>
    # The invariant, checked on the file about to be written and not on the plan that was meant to produce
    # it: a marked provider appears in no lane but `last-chance`. Rows of a lane this run left alone (no free
    # model) or of a hand-written alias are taken out first, with a line saying so; anything still standing
    # in a lane THIS run planned means a pass above put it there, and that write is refused.
    stray = _marked.last_chance_violations(cfg, pol)
    scrub_retired = set()           # hand-written aliases the scrub empties on purpose: the store's guard is told
    if stray:
        replanned = set(plan)
        mine = [row for row in stray if _marked.last_chance().base_lane(row[0]) in replanned]
        if not mine:
            removed = _marked.last_chance().scrub(cfg, pol, provider_map.names_of_params,
                                          _marked.last_chance_registry())
            print("   %d last-chance deployment(s) taken out of lanes they may not be in: %s"
                  % (len(removed), ", ".join("%s (%s)" % row for row in removed[:6])
                     + (" ..." if len(removed) > 6 else "")))
            stray = _marked.last_chance_violations(cfg, pol)
            # A lane whose every row was a marked provider's would vanish with them: that is an outage, so
            # it is a refusal too (the same rule as the emptied-lane guard above).
            served_now = {str(e.get("model_name")) for e in (cfg.get("model_list") or [])}
            scrub_retired = {n for n in served_before if n not in served_now and n not in lanes}
            vanished_lanes = sorted(n for n in lanes if n in served_before and n not in served_now
                                    and n != _settings.LAST_CHANCE_LANE)
            if vanished_lanes:
                print("  [!!] refusing to write: taking the last-chance deployments out would leave %s with "
                      "no deployment at all" % ", ".join(vanished_lanes))
                _stores.notify_warn("model-plan refused a write: removing last-chance deployments would leave %s "
                            "with no deployment. The previous config is still live."
                            % ", ".join(vanished_lanes), "last-chance-write-refused")
                return 1
        if stray:
            print("  [!!] refusing to write: %d last-chance deployment(s) sit in a lane other than "
                  "`last-chance`:" % len(stray))
            for lane, model in stray[:10]:
                print("       %s: %s" % (lane, model))
            print("  [!!] the live config is unchanged and the proxy was not restarted. A last-chance "
                  "provider is pay-as-you-go money; only the worker ladder's last rung may spend it.")
            _stores.notify_warn("model-plan refused to write a config that puts last-chance provider(s) in %s. "
                        "The previous config is still live."
                        % ", ".join(sorted({_marked.last_chance().base_lane(row[0]) for row in stray})),
                        "last-chance-write-refused")
            return 1
    # << paid-money-is-spent-only-by-an-explicit-last-rung

    # A row per key a provider holds, as the store writes it (`gateway_store.key_twins`), so the proposal and its diff show what the file will hold.
    gateway_store.key_twins(cfg, gateway_store.env_present(gateway_store.CONFIG))
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    yaml.safe_load(text)          # refuse to produce something the proxy cannot parse
    proposed = gateway_store.CONFIG + ".proposed"
    try:
        live_mode = stat.S_IMODE(os.stat(gateway_store.CONFIG).st_mode)     # the proposal is made with the live file's mode
    except OSError:
        live_mode = 0o644
    filestore.atomic_write(proposed, text, mode=live_mode)
    print("Proposal: %s" % proposed)

    kept = len([e for e in (before.get("model_list") or []) if e.get("model_name") in plan])
    print("The live config has %d entries for these aliases — the proposal would replace them with new ones, "
          "without your rpm/tpm, timeouts and token limits." % kept)
    diff = subprocess.run(["diff", "-u", gateway_store.CONFIG, proposed], capture_output=True, text=True)
    lines = (diff.stdout or "").splitlines()
    print("\nDifference: %d lines%s" % (len(lines), " (the first 40)" if len(lines) > 40 else ""))
    for ln in lines[:40]:
        print("  " + ln)

    if not args.write:
        print("\nThe live config was not changed. `model-plan --apply --write` installs the proposal.")
        return 0

    backup = gateway_store.CONFIG + ".bak-plan"
    if "stash" in _state.STEPPED_OFF_WRITE:
        _writer.write_stepped_off(_state.STEPPED_OFF_WRITE["stash"])
        print("Wrote %s (%d subscription(s) set aside)" % (_settings.STEPPED_OFF, len(_state.STEPPED_OFF_WRITE["stash"])))
    # When each route entered its lane, for the dwell (`plan_gate`): carried from the live rows, now for a newcomer. Not
    # part of a deployment's id, so it restarts nothing (gateway_store.PLANNER_INFO).
    entered = plan_gate.stamp_since(before, cfg, time.time(), provider_map.store_key)
    if entered:
        print("   %d row(s) entered their lane now (model_info.since)" % entered)
    # The planner decides lane order, so it is the one writer the order check does not apply to; the
    # checks above are this run's own. Atomic install, backup and parse check are the store's.
    gateway_store.write_config(cfg, "model-plan", path=gateway_store.CONFIG, before=before, lanes=lanes - {_settings.LAST_CHANCE_LANE},
                       preserve_order=False, backup=".bak-plan", retire={_settings.LAST_CHANCE_LANE, _settings.LEAD_LANE} | scrub_retired)
    print("Wrote %s in one step (a copy of the previous one: %s)" % (gateway_store.CONFIG, backup))
    if _state.SERVED:                                 # the log was read this run: the panel gets who answered each lane and what is degraded
        try:
            _served.write_guard(_state.SERVED, _state.SERVED_WEEK, _state.DEGRADED, models, pol, path=gateway_store.store_path("guard", beside=gateway_store.CONFIG),
                                lanes=set(plan) if run.only else None)       # `--lanes X`: only those lanes' entries; the others keep their last figure
            print("Wrote `served` and `degraded` (%d degraded lane(s)) into guard.json" % len(_state.DEGRADED))
        except Exception as error:                    # noqa: BLE001 - the figure is not the config
            print("  [!!] guard.json could not be updated: %s" % str(error)[:90])
    try:                                              # the floor each lane admits a head by: published, so nothing outside the planner has to recompute it
        floors = _lane_rules.publish_floors(dict(ordered_tiers), pol, path=gateway_store.store_path("guard", beside=gateway_store.CONFIG))
        print("Wrote `lane_floors` (%d lane(s)) into guard.json" % len(floors["lanes"]))
    except Exception as error:                        # noqa: BLE001 - the figure is not the config
        print("  [!!] guard.json lane_floors could not be written: %s" % str(error)[:90])
    try:                                              # which lanes a person's tool may call: published, so a key tool reads it instead of holding a list
        roles = _lane_rules.publish_roles(pol, path=gateway_store.store_path("guard", beside=gateway_store.CONFIG))
        print("Wrote `lane_roles` (%d lane(s), %d open to a client) into guard.json" % (len(roles["lanes"]), sum(1 for v in roles["lanes"].values() if v["client"] != "no")))
    except Exception as error:                        # noqa: BLE001 - the figure is not the config
        print("  [!!] guard.json lane_roles could not be written: %s" % str(error)[:90])
    try:                                              # each lane's links as written, head first: the one order a queue's reader shows (usage.json `lead.queue`)
        order = _lane_rules.publish_order(cfg, path=gateway_store.store_path("guard", beside=gateway_store.CONFIG))
        print("Wrote `lane_order` (%d lane(s)) into guard.json" % len(order["lanes"]))
    except Exception as error:                        # noqa: BLE001 - the figure is not the config
        print("  [!!] guard.json lane_order could not be written: %s" % str(error)[:90])
    try:                                              # each lane's card (band, limits, families, basis): the document the capability door serves
        cards = _lane_rules.publish_cards(cfg, path=gateway_store.store_path("guard", beside=gateway_store.CONFIG))
        print("Wrote `lane_cards` (%d lane(s), %d public model(s)) into guard.json" % (len(cards["lanes"]), len(cards["publicModels"])))
    except Exception as error:                        # noqa: BLE001 - the figure is not the config
        print("  [!!] guard.json lane_cards could not be written: %s" % str(error)[:90])
    _report.write_answer_seen(models, pol)
    write_plan_membership(plan_membership(
        cfg, lanes | {_settings.LEAD_LANE, _settings.LAST_CHANCE_LANE},
        have | set(pol.get("enabled") or []) | paid_providers | set(_marked.lead_baskets(pol)) | set(_marked.last_chance_baskets(pol)),
        {"paused": on_pause, "failing": broken_providers, "enabled": enabled, "spent": quota_spent,
         "scarce": scarce, "members": lead_names | lc_names, "pooled": pooled, "plan": plan,
         "tiers": list(ordered_tiers), "pol": pol}))
    # The planner writes the config, so it is the one caller that always has a change to apply -
    # but it also rewrites an identical file on every timer, and that restarted the proxy for
    # nothing. The hash in `litellm-reload` decides.
    # A caller that measured a head dead (`--urgent`) is the one write that may not wait for a restart that happens anyway.
    # (or a caller whose reason is a broken, spent, refusing or capped route: FREE_LLM_RELOAD_URGENT, `request_plan(reload_urgent=)`)
    r = gateway_store.reload_gateway("model-plan", urgent=bool(_state.URGENT) or gateway_store.legacy_env("FREE_LLM_RELOAD_URGENT") == "1")
    print("Proxy restart:", "ok" if r.returncode == 0 else r.stderr[:200])
    return 0

__all__ = ['adapt_main', 'assemble', 'callback_rows', 'commit', 'hook_callbacks', 'plan_membership', 'why_none', 'write_plan_membership']
