"""`modelplan.cli` - the command line of the planner: the arguments, and the order the phases run in. `main` parses `--check`, `--apply`, `--write`, `--adapt`, `--lanes`, `--urgent`, `--verify`, `--score`, `--no-verify`, `--dry-run`, makes a `state.Run`, and calls `preview.gather` ... `preview.lane_report` (each returns None to go on or an exit code), then `preview.check` for `--check`, or, when the proposal is to be written, `write.assemble` and `write.commit`. It holds no rule of the planner. Level 10: it may import every other level.
"""

import argparse

from modelplan import preview as _preview
from modelplan import stability as _stability
from modelplan import state as _state
from modelplan import write as _write


# The first line of the planner's own docstring (`model-plan --help` says it): written out here, because `main` is not always in the file that holds that docstring.
DESCRIPTION = "Turn the catalog and the provider policy into the tier chains LiteLLM should route."
def main():
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument("--check", action="store_true",
                    help="build the proposal, write nothing, exit 1 if a tier would have no head")
    ap.add_argument("--apply", action="store_true",
                    help="build the proposal into config.yaml.proposed and show the difference")
    ap.add_argument("--write", action="store_true",
                    help="WRITE the proposal into the live config.yaml (only together with --apply)")
    ap.add_argument("--adapt", action="store_true",
                    help="every 5 minutes: move each row's timeout and slow flag by its deployment's recent "
                         "latency (spend log only, no model is called); exit 10 when a failing mark moved (a slow flag asks for no replan)")
    ap.add_argument("--tier", "--lanes", dest="tier", default="",
                    help="only these lanes, comma-separated (the lanes a caller's fact is about; the rest stay as they are)")
    ap.add_argument("--urgent", action="append", default=[], metavar="LANE=ROUTE",
                    help="the caller measured ROUTE dead at the head of LANE (ROUTE empty: the whole lane): it is replaced "
                         "now, even when this run's own probe reads it busy")
    ap.add_argument("--verify", action="store_true",
                    help="verify every choice with a real call and replace whatever does not answer")
    ap.add_argument("--probe-timeout", type=int, default=30, help="how long to wait for an answer while verifying")
    ap.add_argument("--reprobe", action="store_true", help="ignore cached measurements")
    ap.add_argument("--score", action="store_true",
                    help="run the checkable tasks over the short list when a score is missing")
    ap.add_argument("--score-top", type=int, default=3, help="how many of a tier's candidates to score")
    ap.add_argument("--no-verify", action="store_true",
                    help="write the config without verifying the candidates live")
    ap.add_argument("--dry-run", metavar="CONFIG",
                    help="ask of a config file the one question the writer refuses on - does any lane "
                         "whose role says `paid: tail` carry a paid deployment anywhere but the tail of "
                         "its chain. Writes nothing, plans nothing, exits 1 and names the lane.")
    args = ap.parse_args()

    if args.adapt:
        return _write.adapt_main()
    only = {lane.strip() for lane in str(args.tier or "").split(",") if lane.strip()}
    _state.URGENT.clear()
    _state.URGENT.update(_stability.parse_urgent(args.urgent))
    run = _state.Run(args=args, only=only)

    # Before anything that needs the catalogue, the probes or the lock: this reads two files and answers.
    if args.dry_run:
        return _preview.dry_run(args)
    for phase in (_preview.gather, _preview.build_pool, _preview.prepare_plan, _preview.plan_lanes, _preview.plan_marked, _preview.lane_report):
        code = phase(run)
        if code is not None:
            return code
    if args.check:
        return _preview.check(run)

    if not args.apply:
        print("This is a proposal. `model-plan --apply` builds a file beside the config and shows the "
              "difference; the live config does not change without `--write`.")
        return 0
    code = _write.assemble(run)
    if code is not None:
        return code
    return _write.commit(run)

__all__ = ['DESCRIPTION', 'main']
