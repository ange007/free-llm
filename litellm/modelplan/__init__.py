"""`modelplan` - the model planner (`model-plan`) as a package.

Design: the planner split (v2, with its review). `model-plan` is one 7000-line file that holds twenty
concerns; the split moves them, a step at a time, into the modules below. `moves.json` says where every name that has moved went (the move tool,
`--package modelplan`, writes it); a module below exists once something has moved into it, and `model-plan` (the repo file, the
package's `_entry`) is what has not moved yet and re-exports what has.

Where it lives. In the repo: `litellm/modelplan/`. On the gateway: `/usr/local/lib/free-llm/modelplan`, a relative
symlink at `.modelplan-releases/<sha12>/modelplan` (`litellm/modelplan-install` stages a release and swaps the link; the
rigcore layout). The release also holds `modelplan/_entry.py`: a copy of the repo file `model-plan`, the shrinking remainder of the planner
(it becomes `cli` at the end). `/usr/local/bin/model-plan` is a five-line launcher that never changes again (`model-plan-launcher`): it puts
`/usr/local/lib/free-llm` on `sys.path` and runs `modelplan._entry.main()`. Code and entry therefore sit in one release directory: one swap
of the link installs them together and one `--rollback` removes them together.

Levels. A module may import only a module of a strictly lower level in `LAYERS`; modules of one level do not import each other
(tests/test_modelplan_layers.py walks every import). The sibling modules that already exist beside the planner (`provider_map`,
`gateway_store`, `lane_policy`, `lane_roles`, `plan_gate`, `quota_state`, `plan_limits`, `latency_plan`, `last_chance`, `lead_lane`,
`capability_carry`, `free_tier`, `lane_served`) count as level -1: any module here may import them, they may never import `modelplan`.

Rules inside the package:
  * import modules, never names: `from modelplan import quota as _quota`, then `_quota.spent_quotas()`; a test that patches the owner module
    reaches every caller. `from modelplan.settings import X` is refused;
  * a path from `settings` is read through the module at call time (`_settings.CATALOG`), never bound with `from`;
  * import is safe: no network, no thread, no write, no exec of another file, no environment or registry read. What `model-plan` did at
    import time becomes a lazy accessor (tests/test_modelplan_import_safe.py).

`_entry` (not a layer) is the remainder of the planner and is outside these rules until it has moved out.
"""

# module -> level. The modules do not exist yet (design 2.1): a step that moves code into one creates the file, and the layering test then
# holds it to this table; a module that is not in it fails the test.
LAYERS = {
    "settings": 0,      # path constants (all derived from `gateway_store`), tunables, `local_window`, the plan-membership and answer-seen paths
    "state": 0,         # the run singletons, `reset()`, their writer -> reader table (`FLOWS`); `Run` comes with S10
    "stores": 1,        # load_yaml, load_policy, load_json_cached, load_module (the one loader), env_names, notify_warn
    "quota": 2,         # failing providers, quota pauses, quota rows, scarce/paced/spent, free tier, verify_answer
    "answering": 2,     # the numbers (`head_failing_rules`) that say a route fails its calls, for the mark of `model-plan --adapt` and the demotion of `served`
    "evidence": 2,      # reliability, latency/p95, bench-big, tool evidence, health, stored probes, answer and link evidence, `learned_row`
    "rows": 2,          # serving headers, `ensure_callback`, keyless refusal, local context fallbacks
    "limits": 2,        # per-minute limits, request caps, share_account_rates, basket maps, route_key, deny_names, `request_tokens_for`
    "scoring": 3,       # weights, role, measures, normalize_pool, score, rating_of, rating backfill
    "local": 3,         # local endpoints, window rows, local_unserved
    "report": 3,        # the answer-seen writer, the evidence note, the catalogue notes of `--check`
    "outcome_rank": 3,  # what a route's rooms achieved (model-outcomes, route-verdicts) as a class that orders routes of EQUAL rating: the shadow table and the class the order reads
    "eligibility": 4,   # eligible, denied, capability_barred, unfit_reason, modality, why_not_in_lane, absent_providers
    "lane_rules": 5,    # resolve_lane_rules, room window, floors, condense window, provider_headroom
    "ordering": 6,      # head and chain ordering, smart_first, one_head_per_provider, live-position memory
    "marked": 7,        # last-chance and lead lanes
    "lane_order": 7,    # the order of an agent lane's chain by rating class and band, who of the head group leads it, and what the outcome class changes there (shadow report)
    "served": 7,        # read_served, demote_non_serving_head, lane_degraded, write_guard: who really answers a lane (the spend log) and what the plan does about it
    "stability": 7,     # widen_lane, settle_ties, hold_head, hold_members, urgent order
    "favour": 7,        # the owner's favours: the deployments he put first in some lanes until a date, placed at the head if they pass the hard checks (the pass after the auditions)
    "audition": 7,     # the late links a lane auditions: measured passes, unrated providers, add_auditions (the last pass of plan_lane)
    "start_weights": 4, # the weights a lane's new rooms start on its fit links by, the share of new rooms each gets, and the words of the report (cut out of `chain`)
    "heads": 7,         # one_head_per_provider: two agent lanes never lead on one provider (cut out of `ordering`)
    "chain": 8,         # chain_for as stages, plan_lane as a pass list
    "writer": 8,        # step-off, twin, pin, as_entry, standbys, alias repair, paid_to_the_tail
    "preview": 9,       # the read-only phases of main(): pool, check, --dry-run, the agent-lane printer
    "write": 9,         # assemble, commit, adapt_main, the callback table, the plan-membership document (it reads `absent_providers`, level 4)
    "cli": 10,          # argument parsing and dispatch only
    "candidates": 10,   # the routes the tool-call bench should measure: those a lane would take if a tool call were shown for them (asks `eligible` and `lead_eligible`, reads the pool `build_pool` makes)
}
