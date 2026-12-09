"""`modelplan.answering` - the one owner of the numbers that say a route "fails its calls". Level 2: it may import `settings` and no module of its own level.

Measured 2026-10-23 on one gateway: a lane's head timed out on 36 of its 37 calls (the next link answered 116 of 116) and another lane's head on 27 of 28, and both stayed head for the day.
The live answer is the mark: `latency_plan.adapt_cfg` writes `model_info.adapt.failing` on the rows of a lane whose deployment answered under `answered_min` of at least `min_calls` calls in the last
`window` minutes - or, with fewer calls than that there (a room pins a link after a few falls, so a failing head is asked seldom), whose last `streak` calls all
failed, or, with `min_calls` calls, whose calls ran out their time with no answer on clearly more than `timeout_max` of them (a head that answers 55% and holds every
other call for its whole timeout: measured 2026-11-02, never marked by the share alone) - and clears it only at `answered_min + restore_margin` after `dwell`.

  * `head_failing_rules(pol)` the numbers, the same for the demotion of `served` and for the mark: the shipped defaults are `settings.SERVED_*` and `settings.HEAD_FAILING_*`, the policy's `head_failing:`
                    block (`answered_min`, `restore_margin`, `min_calls`, `window_minutes`, `dwell_minutes`, `max_age_hours`, `streak`, `timeout_max`, `timeout_hours`) overrides them, a bad value is ignored.

The planner does not read the mark: it is load-dependent (a head carries the load, collects the refusals and loses the head, and the next one inherits them), so it is no input to the order of a
chain. What the mark does is a hold at call time: `quota_gate.async_filter_deployments` leaves a link marked failing on its lane out of the candidate list (`live_timeout.failing_links`), the call goes to the
next link, and a lane whose every link is marked keeps them all (the last live link is never skipped). Nothing here names a provider or a model.
"""

from modelplan import settings as _settings


def _number(value, default, low, high=None):
    """`value` as a float inside [low, high], else `default` (a bool or a word in the policy is not a number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < low or (high is not None and value > high):
        return float(default)
    return float(value)


def head_failing_rules(pol):
    """The numbers that say a head fails its calls: `{"answered_min", "restore_margin", "min_calls", "window", "dwell", "max_age", "streak", "streak_window", "timeout_max", "timeout_window", "cut_share", "cut_window", "cut_min_calls"}` (window, dwell, max_age and
    timeout_window in seconds; `timeout_max` 0 = no timeout leg; `timeout_window` the span of a lane's calls that leg reads, 0 = the window alone; `cut_share` the share of a boxed head's calls cut at its box, over `cut_window` seconds and `cut_min_calls` calls, that marks it; 0 = no cut leg)."""
    own = (pol or {}).get("head_failing")
    own = own if isinstance(own, dict) else {}
    return {
        "answered_min": _number(own.get("answered_min"), _settings.SERVED_MIN_ANSWERED, 0.0, 1.0),
        "restore_margin": _number(own.get("restore_margin"), _settings.SERVED_RESTORE_MARGIN, 0.0, 1.0),
        "min_calls": int(_number(own.get("min_calls"), _settings.SERVED_MIN_ATTEMPTS, 1.0)),
        "window": 60.0 * _number(own.get("window_minutes"), _settings.HEAD_FAILING_WINDOW_MINUTES, 1.0),
        "dwell": 60.0 * _number(own.get("dwell_minutes"), _settings.HEAD_FAILING_DWELL_MINUTES, 0.0),
        "max_age": 3600.0 * _number(own.get("max_age_hours"), _settings.HEAD_FAILING_MAX_AGE_HOURS, 0.0),
        "streak": int(_number(own.get("streak"), _settings.HEAD_FAILING_STREAK, 1.0)),
        "streak_window": 3600.0 * _number(own.get("streak_hours"), _settings.HEAD_FAILING_STREAK_HOURS, 0.0),
        "timeout_max": _number(own.get("timeout_max"), _settings.HEAD_FAILING_TIMEOUT_MAX, 0.0, 1.0),
        "timeout_window": 3600.0 * _number(own.get("timeout_hours"), _settings.HEAD_FAILING_TIMEOUT_HOURS, 0.0),
        "cut_share": _number(own.get("cut_share"), _settings.HEAD_FAILING_CUT_SHARE, 0.0, 1.0),
        "cut_window": 60.0 * _number(own.get("cut_minutes"), _settings.HEAD_FAILING_CUT_MINUTES, 1.0),
        "cut_min_calls": int(_number(own.get("cut_min_calls"), _settings.HEAD_FAILING_CUT_MIN_CALLS, 1.0)),
    }


__all__ = ["head_failing_rules"]
