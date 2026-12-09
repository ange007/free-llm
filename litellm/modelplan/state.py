"""`modelplan.state` - the run singletons of the planner: the dicts and sets one run fills and later code reads (design 2.3 of the
planner split). They sat as module globals of the one 7000-line file; moving them here breaks the
import cycle between the modules that fill them and the ones that read them, but not the dependency, and `FLOWS` says what the layering cannot:
which def writes each singleton and which only reads it. The flows that run against the levels are the ones to end with, by passing the value
through a `Run` (S14): `eligible` (L4) reads `EVIDENCE` and `DERIVED_FLOOR` that `resolve_lane_rules` (L5) fills, `measures` (L3) reads `BOOKED`
that `plan_lane` (L8, in `_book`) fills, `provider_headroom` (L5) reads `HEAD_COUNT` that `one_head_per_provider` and `hold_head` (L6/L7) fill.

`reset()` puts every singleton back to its initial value IN PLACE (the launcher and the other modules hold the same objects, so a rebinding
would leave them with the old ones); `TOOLS_OPTIONAL_TIERS` is not empty at import. `ROUTE_MISSING_SAID` was the function attribute `route_missing.said`. Not here: `_ENV_NAMES`
(a cache private to `stores.env_names`, which rebinds it, so they move together).
Level 0: no other `modelplan` module is imported.
"""

import dataclasses

import lane_roles


_USAGE_CACHE = {}
_JSON_CACHE = {}
# What each provider has already promised to a busier tier. Filled as tiers are assigned, in order of
# demand, so the second heavy tier sees a budget that is partly spent instead of the full daily figure.
BOOKED = {}
LANE_SUMMARY = {}                              # agent-lanes-survive-one-provider: per agent lane, for the report
HEAD_COUNT = {}                                # agent-lanes-survive-one-provider: agent-lane heads per provider
# The static reviewer and the arbiter (role `tools: false`) take a model that cannot
# call tools - still text-only completions, so the modality guard applies to them as to the lanes of agent steps (role `steps`).
TOOLS_OPTIONAL_TIERS = set(lane_roles.lanes_where(None, "tools", False))   # + every lane whose policy says `tool_calls: false` (`note_lane_modes`)
NO_FREE_LANES = {}                    # lane -> the sentence, for the lanes left as they were this run
LEARNED = {}                     # the learned-limits store of this run (plan_limits.load), filled by main()
# lane-membership-is-one-setting >>
# The quota state (`quota_state`, written by `quota-watch` from each provider's registry `adapter.quota`) is the one
# reading of every allowance: which account has a used-up window (`spent_quotas`), what a purse still affords
# (`purse_capacity`), and which allowance is SCARCE - a small monthly count of requests, shared with the owner's own
# use (GitHub Copilot today). A scarce provider is never a link of a room lane, which makes hundreds of calls; in the
# lanes it is a MEMBER of (`lead:` / `last_chance:` in providers.yaml - the same blocks the /providers page edits) it
# is the LAST link: after the cap of `lead`, after the free links of `last-chance` and before its first priced one.
# Nothing in this file names the provider; the rule follows the reading.
QUOTA_ROWS = {}                  # the quota state of this run ({basket: row}, quota_state.load), read once
SPENT_ROWS = []                  # the catalogue rows of an account whose quota window is used up, kept out of every proposal but findable by a live member (`hold_members`)
QUOTA_KINDS = {}                 # {"rows": the allowance kinds quota_gate learned per (key, model)} (quota_state.load_kinds), read once per run
PROBE_REGIME = set()              # providers whose tool calling is settled model by model (see main): filled once per run
NO_HEADROOM = {}                  # lane -> (provider, why): the provider a lane's above-floor head would share had no room left
EVIDENCE = {}                  # lane -> {route: merged rooms in the window}, this run
DERIVED_FLOOR = set()          # lanes whose floor this run derived from the pool (no `quality_relief` on top of a derived floor)
FLOORS = {}                    # lane -> a sentence saying where its floor came from, for the report
OUTCOME_RANK = {}              # what the rooms achieved, per lane and route, and the mode (`outcome_rank.build`), this run
OUTCOME_MOVES = {}             # lane -> the head the outcome class would choose over the planner's (shadow) or did choose (apply), for the report
_PREVIOUS = {}
# The policy, so that `as_entry` does not read the file for every route.
POLICY_CACHE = {}
STEPPED_OFF_WRITE = {}
WIDEN_NOTES = {}              # lane -> {"relaxed": [...], "short": bool, "dropped": [(id, provider, reason)]}
AUDITIONED = {}                       # provider -> lanes it auditions on in this plan (shared across lanes, cleared in main)
# A caller that measured a lane dead (model-repair, model-guard) says so with `--urgent LANE=ROUTE`: the lane is planned
# without any hold, and ROUTE (what it saw dead at the head; "" = the whole lane) does not lead. The caller's verdict
# stands over this run's own probe: a 429 reads "busy, kept" (`probe_failure_kind`), so a head that answered the caller
# with no tool call and this run with a 429 stayed the head, and the lane stayed dead.
URGENT = {}
# Who answered each room lane in the last 24 h and in 7 days (`lane_served`, read once per run by `served.read_served`): lane -> {ok, total, models, dominant, dominant_share}.
# DEGRADED is lane -> why its head or real server is not backed by the index: `served.demote_non_serving_head` (a head that does not serve and nothing that clears the lane floor may replace it) and `served.lane_degraded` (via `lane_report`); started over by `read_served`, written to guard.json by `commit`.
SERVED = {}
SERVED_WEEK = {}
DEGRADED = {}
# lane -> {"by": the mode the lane was booked by, "links": {candidate_key: {mode: weight}}}: the rows a NEW room of the lane may start on
# (`room_start`), filled by `chain._book` when a lane is spread over two links or more, written onto those rows by `writer.stamp_room_start`.
ROOM_START = {}
# `last_chance` and `lead_lane` (the sibling modules `marked` consults), loaded on first use by `marked.last_chance()` / `marked.lead()`: name -> module, or None when
# it cannot be loaded (a failure is said once, not at every call). They were loaded when the planner was imported.
MARKED_MODULES = {}
ROUTE_MISSING_SAID = set()                    # providers `route_missing` has already said have no route (said once per provider; it was `route_missing.said`)

__all__ = ['AUDITIONED', 'BOOKED', 'DEGRADED', 'DERIVED_FLOOR', 'EVIDENCE', 'FLOORS', 'HEAD_COUNT', 'LANE_SUMMARY', 'LEARNED', 'MARKED_MODULES', 'NO_FREE_LANES', 'NO_HEADROOM', 'OUTCOME_MOVES', 'OUTCOME_RANK', 'POLICY_CACHE', 'PROBE_REGIME', 'QUOTA_KINDS', 'QUOTA_ROWS', 'ROOM_START', 'ROUTE_MISSING_SAID', 'SERVED', 'SERVED_WEEK', 'SPENT_ROWS', 'STEPPED_OFF_WRITE', 'TOOLS_OPTIONAL_TIERS', 'URGENT', 'WIDEN_NOTES', 'Run', '_JSON_CACHE', '_PREVIOUS', '_USAGE_CACHE']


# One run of the planner, by phase (design 2.2 and 4.3 S10a). `main()` was one function whose ~25 locals flowed from each part to the next; each part is a
# function now and what it hands on is a field here, named by the phase that makes it. A phase reads its fields into locals when it starts and writes
# the ones it made back when it ends, so its text is what it was. This is the end state of the data flow, not a place for new state.
@dataclasses.dataclass
class Inputs:
    """What the run read before it planned (`gather`): the catalogue and the policy, the lanes, who is paused, refusing, marked, spent or scarce."""
    cat: dict = None                       # the catalogue (model-catalog)
    pol: dict = None                       # the policy (providers.yaml)
    lp: object = None                      # the latency rules module, or None
    tiers: dict = None                     # the policy's lanes
    heads_taken: set = None                # which providers already lead an agent lane this pass
    enabled: set = None                    # the baskets planned from
    on_pause: dict = None
    broken_providers: dict = None
    paid_providers: set = None
    lc_names: set = None                   # the last-chance queue's provider names
    lead_names: set = None                 # the lead lane's
    lead_only: set = None
    quota_spent: dict = None
    scarce: set = None


@dataclasses.dataclass
class Pool:
    """The rows the lanes plan from (`build_pool`)."""
    models: list = None                    # the ordinary lanes' pool
    lc_models: list = None                 # the last-chance queue's rows
    lead_pool: list = None                 # the lead lane's
    scarce_pool: list = None
    lead_tail: list = None
    queue_tail: list = None
    have: set = None                       # the providers the catalogue holds


@dataclasses.dataclass
class Plan:
    """What the lanes were planned with and to (`prepare_plan`, `plan_lanes`, `plan_marked`, `lane_report`)."""
    prober: object = None
    store: object = None
    scorer: object = None
    usage_now: dict = None
    ordered_tiers: list = None             # [(lane, tier)] busiest first
    plan: dict = None                      # lane -> the chain
    leads: dict = None                     # lane -> the deployments that may head it
    pooled: list = None                    # every row this run planned from


@dataclasses.dataclass
class Draft:
    """The config being written (`assemble`, read by `commit`)."""
    cfg: dict = None                       # the proposal
    before: dict = None                    # a copy of the live config as the run read it
    lock: object = None                    # the plan lock: held until the run ends, so the run keeps the object


@dataclasses.dataclass
class Run:
    """The arguments, the lanes asked for (`only`: empty = all) and the phases' fields."""
    args: object = None
    only: set = None
    inputs: Inputs = dataclasses.field(default_factory=Inputs)
    pool: Pool = dataclasses.field(default_factory=Pool)
    plan: Plan = dataclasses.field(default_factory=Plan)
    draft: Draft = dataclasses.field(default_factory=Draft)


# The names `reset()` empties (and refills): every run singleton of this module. `_ENV_NAMES` is not here (see above).
SINGLETONS = ('_USAGE_CACHE', '_JSON_CACHE', 'BOOKED', 'LANE_SUMMARY', 'HEAD_COUNT', 'TOOLS_OPTIONAL_TIERS', 'NO_FREE_LANES', 'LEARNED', 'QUOTA_ROWS',
              'QUOTA_KINDS', 'PROBE_REGIME', 'NO_HEADROOM', 'EVIDENCE', 'DERIVED_FLOOR', 'FLOORS', 'OUTCOME_RANK', 'OUTCOME_MOVES', '_PREVIOUS', 'POLICY_CACHE',
              'STEPPED_OFF_WRITE', 'WIDEN_NOTES', 'URGENT', 'AUDITIONED', 'MARKED_MODULES', 'ROUTE_MISSING_SAID', 'SPENT_ROWS', 'SERVED', 'SERVED_WEEK', 'DEGRADED', 'ROOM_START')

# singleton -> {"writers": the top-level defs that fill it, "readers": the ones that only read it}. Generated by a state-map tool (`--json`)
# and held equal to the code by tests/test_model_plan_golden.py (test_the_state_map_is_current).
FLOWS = {
    'BOOKED': {"writers": ['_book'], "readers": ['free_share', 'lead_reasons', 'measures', 'provider_headroom', 'select']},
    'DEGRADED': {"writers": ['demote_non_serving_head', 'lane_report', 'read_served'], "readers": ['commit']},
    'DERIVED_FLOOR': {"writers": ['resolve_lane_rules'], "readers": ['eligible', 'lane_floors']},
    'EVIDENCE': {"writers": ['resolve_lane_rules'], "readers": ['_say_lane_rules', 'eligible', 'evidence_note']},
    'FLOORS': {"writers": ['resolve_lane_rules'], "readers": ['_say_lane_rules', 'lane_floors']},
    'HEAD_COUNT': {"writers": ['hold_head', 'keep_apart', 'keep_head_tenure', 'one_head_per_provider'], "readers": ['_hold', '_lighter_provider', 'plan_lane', 'provider_headroom']},
    'LANE_SUMMARY': {"writers": ['plan_lanes'], "readers": ['apart_models', 'lane_report']},
    'LEARNED': {"writers": ['build_pool'], "readers": ['_find_row', '_settle_models', 'learned_row', 'local_unserved']},
    'NO_FREE_LANES': {"writers": ['gather', 'plan_lanes'], "readers": ['_warn_no_free_lanes', 'check']},
    'NO_HEADROOM': {"writers": ['_roomier_provider', 'plan_lane'], "readers": ['floor_reason']},
    'OUTCOME_MOVES': {"writers": ['quality_order'], "readers": ['lane_report']},
    'OUTCOME_RANK': {"writers": ['resolve_lane_rules'], "readers": ['_say_lane_rules', 'lane_report', 'outcome_applied', 'outcome_class', 'outcome_counts', 'outcome_notes', 'outcome_share', 'outcome_signs', 'outcome_words']},
    'POLICY_CACHE': {"writers": ['dry_run', 'gather'], "readers": ['_assemble_lane', '_twin_fits', 'add_standbys', 'alias_stale_links', 'as_entry', 'callback_rows', 'measures', 'pinned_head', 'role', 'row_class']},
    'PROBE_REGIME': {"writers": ['_settle_models'], "readers": ['eligible']},
    'QUOTA_KINDS': {"writers": ['build_pool', 'class_of'], "readers": []},
    'QUOTA_ROWS': {"writers": ['gather', 'quota_rows'], "readers": []},
    'ROOM_START': {"writers": ['_book'], "readers": ['stamp_room_start']},
    'ROUTE_MISSING_SAID': {"writers": ['route_missing'], "readers": []},
    'SERVED': {"writers": ['read_served'], "readers": ['apart_models', 'commit', 'demote_non_serving_head', 'lane_degraded']},
    'SERVED_WEEK': {"writers": ['read_served'], "readers": ['commit']},
    'STEPPED_OFF_WRITE': {"writers": ['assemble'], "readers": ['commit']},
    'TOOLS_OPTIONAL_TIERS': {"writers": ['gather', 'note_lane_modes'], "readers": ['_cut_midchain', 'capability_barred', 'eligible', 'lanes_if_measured', 'local_window_fits', 'member_dead', 'select', 'why_not_in_lane', 'wrong_modality']},
    'URGENT': {"writers": ['main'], "readers": ['_hold', '_serve', 'commit', 'hold_marked', 'urgent_order']},
    'WIDEN_NOTES': {"writers": ['widen_report'], "readers": ['lane_report']},
    '_ENV_NAMES': {"writers": ['env_names'], "readers": []},
    '_JSON_CACHE': {"writers": ['load_json_cached'], "readers": []},
    '_PREVIOUS': {"writers": ['_read_live_lanes'], "readers": ['head_since', 'live_members', 'live_owners', 'previous_position']},
    '_USAGE_CACHE': {"writers": ['load_usage'], "readers": []},
}


def reset():
    """Put every singleton back to what it was at import, in place: the launcher and the modules hold these same objects. A run that
    ends and a test that starts call it; `TOOLS_OPTIONAL_TIERS` goes back to the roles that need no tool calls, not to empty."""
    for name in SINGLETONS:
        obj = globals()[name]
        obj.clear()
    TOOLS_OPTIONAL_TIERS.update(lane_roles.lanes_where(None, "tools", False))      # its value above, as at import
