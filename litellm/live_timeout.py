# -*- coding: utf-8 -*-
"""A row's `timeout` is read from the planner's own file at call time, so a changed timeout needs no restart.

`model-plan --adapt` (every 5 minutes, from quota-replan) sets each chain row's `timeout` from what the
deployment's last 30 minutes of answers took (`latency_plan.py`). The row in /etc/litellm/config.yaml is the
state - there is no second file - but the running router copied its rows at start, and restarting the gateway
every time a timeout moves would cut requests in flight. LiteLLM 1.99.0 has no hot update for a row: its
`/model/update` needs the database store, and `Router.set_model_list` re-registers every deployment (new
ids, cooldowns forgotten). Since `Router._get_timeout` already runs once per attempt (chain_deadline.py wraps
it), the cheapest honest in-place path is to look the row up there: `(group, litellm model)` -> `timeout`,
from config.yaml, re-read when its mtime changes and at most once per `READ_EVERY` seconds.

A row's `rpm` and `tpm` go in the same way (`apply_rates`): `model-plan` re-derives them from the day's traffic shares
on every write, and the router reads them from its deployments' `litellm_params` on every pick (`simple-shuffle`
weights, the pre-call rpm check). So when the file changes, the next attempt puts the file's numbers on the deployments
the router holds - in place, the ids untouched. Measured 2026-10-26 on a live gateway: every one of the 166 config
changes in 7 days (552 snapshots of config.yaml) moved an rpm/tpm share, so that drift alone asked for a restart every 6 h
(`litellm-reload`'s former RELOAD_SOFT_MAX_SECONDS) for as long as the planner ran.

A failing mark (`model_info.adapt.failing`) is read the same way and is a hold, not a reason to re-plan (`failing_links`; `quota_gate.failing_filter` leaves the link out of the candidate list).

Fails open: a file that is missing, unreadable or without the row gives None and the row's own in-memory
value stands. `litellm-reload` leaves `timeout`, `rpm`, `tpm` (and `model_info.adapt`) out of what needs a restart, so
such a write never causes one; a restart that happens anyway loads the same values natively.
"""
import os
import re
import time

# litellm_params the planner moves in config.yaml while the gateway runs (timeout: --adapt every 5 min; rpm/tpm:
# the traffic shares on every plan). They must not be part of a deployment's id, see keep_ids_stable.
VOLATILE_PARAMS = ("timeout", "rpm", "tpm")
RATE_PARAMS = ("rpm", "tpm")
LIVE_PREFIX = "free-llm-live-"      # litellm-reload's ids of the rows it hands to the proxy's database (`/model/new`)

CONFIG = os.environ.get("LIVE_TIMEOUT_CONFIG", "/etc/litellm/config.yaml")
READ_EVERY = float(os.environ.get("LIVE_TIMEOUT_READ_EVERY", "20"))

_index = {}                         # (model_name, litellm model) -> timeout
_bases = {}                         # (model_name, litellm model) -> the row's configured timeout (model_info.adapt.base)
_boxes = {}                         # (model_name, litellm model) -> the row's time-box (model_info.adapt.box: the planner's cut for a lane's head)
_budgets = {}                       # lane -> the wall clock of one request on it (model_info.chain_budget: the planner's, for a lane that waits for its answer)
_rates = {}                         # (model_name, litellm model) -> {"rpm": n, "tpm": n}: the numbers the row carries (none: {})
_starts = {}                        # (model_name, litellm model) -> {mode: weight}: the row's `model_info.room_start` (a room may start there), not marked failing
_links = {}                         # lane -> [config row]: every row of the lane (the trickle asks whether another link of it is usable)
_failing = {}                      # lane -> {litellm model}: the links `model-plan --adapt` marks failing on it (not the lane's last live link): held at call time
_stamp = None                       # (mtime, size) the index was built from
RATES_MARK = "_free_llm_rates_stamp"  # the attribute on a Router that names the `_stamp` whose rates it has taken
_checked = 0.0


def index_of(config):
    """{(model_name, litellm model): timeout} from a parsed config; the largest where a row repeats."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        params = row.get("litellm_params") or {}
        value = params.get("timeout")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            continue
        key = (str(row.get("model_name") or ""), str(params.get("model") or ""))
        out[key] = max(float(value), out.get(key, 0.0))
    return out


def bases_of(config):
    """{(model_name, litellm model): adapt.base} from a parsed config, for the rows that carry one."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        base = ((row.get("model_info") or {}).get("adapt") or {}).get("base")
        if isinstance(base, (int, float)) and not isinstance(base, bool) and base > 0:
            params = row.get("litellm_params") or {}
            out[(str(row.get("model_name") or ""), str(params.get("model") or ""))] = float(base)
    return out


def boxes_of(config):
    """{(model_name, litellm model): adapt.box} from a parsed config, for the rows the planner cut at a time-box."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        box = ((row.get("model_info") or {}).get("adapt") or {}).get("box")
        if isinstance(box, (int, float)) and not isinstance(box, bool) and box > 0:
            params = row.get("litellm_params") or {}
            out[(str(row.get("model_name") or ""), str(params.get("model") or ""))] = float(box)
    return out


def budgets_of(config):
    """{lane: chain_budget} from a parsed config, for the lanes whose rows carry `model_info.chain_budget` (the largest where rows differ). A lane is
    a row's `model_name` without its `-fbN`."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        value = (row.get("model_info") or {}).get("chain_budget")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            lane = re.sub(r"-fb\d+$", "", str(row.get("model_name") or ""))
            out[lane] = max(float(value), out.get(lane, 0.0))
    return out


def whole_rates(params):
    """{"rpm": n, "tpm": n} of a row's `litellm_params`, each a whole number as an int; a fraction, a bool or text is left out.

    LiteLLM 1.99's pre-call rpm check (`Router._pre_call_checks`) applies only to an `int`: `rpm: 15.0` would switch the limit off
    without a word. `litellm-reload` reads a row's numbers through this too, so the proxy and the reload agree on what a row carries."""
    out = {}
    for key in RATE_PARAMS:
        value = (params or {}).get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if isinstance(value, float):
            if not value.is_integer():
                continue
            value = int(value)
        out[key] = value
    return out


def rates_of(config):
    """{(model_name, litellm model): {"rpm": n, "tpm": n}} from a parsed config (`whole_rates`), every row (a row with neither: {}); the
    first row where one repeats."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        params = row.get("litellm_params") or {}
        key = (str(row.get("model_name") or ""), str(params.get("model") or ""))
        if key not in out:
            out[key] = whole_rates(params)
    return out


def starts_of(config):
    """{(model_name, litellm model): {mode: weight}} from a parsed config: the rows a room may start on (`model_info.room_start`, written by the planner,
    `room_start.weights_of`), less the rows `model-plan --adapt` marks failing on their lane (`model_info.adapt.failing`), which no new room starts on.
    The weights are read here, at call time, because the running router never refreshes a row's `model_info` (`gateway_store.PLANNER_INFO`)."""
    import room_start
    out = {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        info = row.get("model_info") if isinstance(row.get("model_info"), dict) else {}
        weights = room_start.weights_of(info)
        if not weights or (info.get("adapt") or {}).get("failing"):
            continue
        params = row.get("litellm_params") or {}
        out.setdefault((str(row.get("model_name") or ""), str(params.get("model") or "")), weights)
    return out


def links_of(config):
    """{lane: [row]}: every row of the parsed config under its lane (`code-fb2` is lane `code`), the row as the config has it. Read by `quota_gate.failing_filter` to
    ask whether another link of a lane is usable, with the same books it filters by."""
    out = {}
    for row in (config or {}).get("model_list") or []:
        if isinstance(row, dict):
            out.setdefault(re.sub(r"-fb\d+$", "", str(row.get("model_name") or "")), []).append(row)
    return out


def failing_of(config):
    """{lane: {litellm model}} from a parsed config: the models `model-plan --adapt` marks failing on that lane (`model_info.adapt.failing` on the lane's rows), which the gateway
    holds out of the candidate lists at call time (`quota_gate`). A lane whose every model is marked is not in the answer: its last live link is never skipped, so a lane
    where everything fails keeps its own order. A lane is the group without its `-fbN` (`code-fb2` is lane `code`)."""
    marked, every = {}, {}
    for row in (config or {}).get("model_list") or []:
        if not isinstance(row, dict):
            continue
        params = row.get("litellm_params") or {}
        lane, model = re.sub(r"-fb\d+$", "", str(row.get("model_name") or "")), str(params.get("model") or "")
        every.setdefault(lane, set()).add(model)
        if ((row.get("model_info") or {}).get("adapt") or {}).get("failing"):
            marked.setdefault(lane, set()).add(model)
    return {lane: models for lane, models in marked.items() if models < every[lane]}


def _reload():
    global _index, _bases, _boxes, _budgets, _rates, _starts, _failing, _links, _stamp
    stat = os.stat(CONFIG)
    stamp = (stat.st_mtime, stat.st_size)
    if stamp == _stamp:
        return
    import yaml
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with open(CONFIG, encoding="utf-8") as handle:
        config = yaml.load(handle, Loader=loader)                 # noqa: S506 - SafeLoader
    _index, _bases, _boxes, _budgets = index_of(config), bases_of(config), boxes_of(config), budgets_of(config)
    _rates = rates_of(config)
    try:
        _failing = failing_of(config)
        _links = links_of(config)
    except Exception:                                             # noqa: BLE001 - no marks read: nothing is held, which is how the gateway ran before the marks
        _failing, _links = {}, {}
    try:
        _starts = starts_of(config)
    except Exception:                                             # noqa: BLE001 - no weights read: no room is spread, every other reading stands
        _starts = {}
    _stamp = stamp


def row_timeout(group, model, now=None):
    """The `timeout` config.yaml gives the row `(group, model)`, or None."""
    global _checked
    now = time.time() if now is None else now
    try:
        if now - _checked >= READ_EVERY:
            _checked = now
            _reload()
        return _index.get((str(group or ""), str(model or "")))
    except Exception:                                             # noqa: BLE001 - the row's own value stands
        return None


def apply_rates(router, now=None):
    """Put config.yaml's `rpm`/`tpm` on the deployments `router` holds, once per change of the file. Returns the number of deployments
    changed (0 when the file did not change since the last call, or on any failure).

    A deployment is matched by `(model_name, litellm model)`, the key the timeouts use. A key the file lacks keeps what it has: it is a
    row the file dropped, which the proxy's own reconcile takes out. A number the row no longer carries is taken off the deployment. The
    router keeps its deployments as dicts in `model_list` and reads these keys from them on every pick, so changing them in place is the
    whole update; the deployment's id is made without them (`keep_ids_stable`). Not a row the proxy keeps in its database (a row
    `litellm-reload` handed in live through `/model/new`, `model_info.db_model`): the proxy's 30 s reconcile (`Router.upsert_deployment`)
    compares it with the stored row and would take it out and add it back with the stored numbers; `litellm-reload` updates such a row
    through the proxy's model API instead (`sync_live_rates`).

    Which file version a router has taken is kept on the router (`RATES_MARK`), not in this module: a proxy can hold more than one
    Router (a request's own `user_config` router, an `llm_router` rebuilt), and one of them taking a change must not mark it taken for
    the others. A deployment whose rpm/tpm moved loses its cached concurrency semaphore (`<id>_max_parallel_requests_client`, kept 600 s
    by the router's in-memory cache): the router builds it again from the new numbers on the next call."""
    global _checked
    now = time.time() if now is None else now
    try:
        if now - _checked >= READ_EVERY:
            _checked = now
            _reload()
        if _stamp is None or getattr(router, RATES_MARK, None) == _stamp:
            return 0
        changed = 0
        for deployment in list(getattr(router, "model_list", None) or []):
            params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
            info = deployment.get("model_info") if isinstance(deployment, dict) else None
            if not isinstance(params, dict) or (isinstance(info, dict) and (info.get("db_model") or str(info.get("id") or "").startswith(LIVE_PREFIX))):
                continue
            want = _rates.get((str(deployment.get("model_name") or ""), str(params.get("model") or "")))
            if want is None:
                continue
            moved = False
            for key in RATE_PARAMS:
                if key in want and params.get(key) != want[key]:
                    params[key], moved = want[key], True
                elif key not in want and key in params:
                    params.pop(key)
                    moved = True
            if moved and isinstance(info, dict) and info.get("id") is not None and callable(getattr(getattr(router, "cache", None), "delete_cache", None)):
                router.cache.delete_cache("%s_max_parallel_requests_client" % info["id"])
            changed += moved
        setattr(router, RATES_MARK, _stamp)
        if changed and callable(getattr(router, "_invalidate_model_group_info_cache", None)):
            router._invalidate_model_group_info_cache()            # the group's rpm/tpm in the rate-limit headers
        return changed
    except Exception:                                             # noqa: BLE001 - the deployments keep their numbers
        return 0


def lane_budget(group, now=None):
    """The wall clock config.yaml gives a request on the lane of `group` (`code-fb2` is lane `code`), or None: the gateway's own budget stands."""
    global _checked
    now = time.time() if now is None else now
    try:
        if now - _checked >= READ_EVERY:
            _checked = now
            _reload()
        return _budgets.get(re.sub(r"-fb\d+$", "", str(group or "")))
    except Exception:                                             # noqa: BLE001 - the gateway's own budget stands
        return None


def start_weights(group, model, now=None):
    """`{mode: weight}` config.yaml gives the row `(group, model)` as a link a new room may start on (`starts_of`), else {} (not a start, or no file)."""
    global _checked
    now = time.time() if now is None else now
    try:
        if now - _checked >= READ_EVERY:
            _checked = now
            _reload()
        return dict(_starts.get((str(group or ""), str(model or ""))) or {})
    except Exception:                                             # noqa: BLE001 - no weight: the room starts where it always did
        return {}


def failing_links(group, now=None):
    """The litellm models config.yaml marks failing on the lane of `group` (`failing_of`), a set; empty when none, the lane's every link is marked, or no file. The gateway holds them
    out of the candidate lists (`quota_gate.failing_filter`): the call goes to the next link, nothing is re-planned. Read at call time, as the timeout is."""
    global _checked
    now = time.time() if now is None else now
    try:
        if now - _checked >= READ_EVERY:
            _checked = now
            _reload()
        return set(_failing.get(re.sub(r"-fb\d+$", "", str(group or ""))) or ())
    except Exception:                                             # noqa: BLE001 - no verdict, nothing held
        return set()


def lane_links(group, now=None):
    """The config rows of the lane of `group` (`links_of`); [] when none or no file. Read at call time like `failing_links`."""
    failing_links(group, now)                                     # refreshes the index
    return list(_links.get(re.sub(r"-fb\d+$", "", str(group or ""))) or ())


def hang_cut_line(group, model, timeout):
    """The one journal line for a link that timed out under a timeout the hang rule lowered below its row's
    configured base (latency_plan.hang_timeout), else None. The spend log cannot say it happened (one row per
    request, and the fallback that answered is a success), so this line is the only evidence of it:
    `grep hang-cut:`. Read after `row_timeout`, which refreshes the index."""
    base = _bases.get((str(group or ""), str(model or "")))
    if base is None or timeout is None or float(timeout) >= base:
        return None
    return "hang-cut: group=%s model=%s timeout=%g base=%g" % (group, model, float(timeout), base)


def box_cut(group, model, timeout):
    """`{"model", "seconds"}` for a call of the row `(group, model)` that ended at `timeout` when that is the row's time-box (`model_info.adapt.box`), else
    None. A timeout shorter than the box was shortened by the chain's own budget: that is no cut of the box. Read after `row_timeout`, which refreshes
    the index. The one record of such a cut that reaches the spend log: the answering fallback's row carries it (`fl_box_cuts`), because the cut link
    leaves no failure row of its own."""
    box = _boxes.get((str(group or ""), str(model or "")))
    if box is None or timeout is None or abs(float(timeout) - box) > 0.5:
        return None
    return {"model": str(model), "seconds": int(round(box))}


def stable_id_params(litellm_params):
    """`litellm_params` without the rows' volatile numbers: what a deployment's id is made of."""
    return {k: v for k, v in (litellm_params or {}).items() if k not in VOLATILE_PARAMS}


def keep_ids_stable(router_class):
    """Make a deployment's id independent of `VOLATILE_PARAMS`.

    Measured 2026-10-10 on 104: `model-plan --adapt` rewrote the timeout of condense, bulk-fb2 and fast-fb2 at
    23:58:52 (proxy up since 23:57:01); from 00:12:17 the gateway answered `400 Invalid model name ...
    model=condense`, and /v1/models lacked those three names while config.yaml has them (15:51 and 16:19: the
    same for `reasoning`). LiteLLM's scheduled reconcile (`ProxyConfig._delete_deployment`, every
    `proxy_config_reload_interval_seconds`) re-reads config.yaml, computes every row's id with
    `Router.generate_model_id` - which hashes ALL litellm_params, timeout and rpm/tpm included - and deletes each
    router deployment whose id is not in that list; nothing re-adds a config row. So every "soft" write deleted
    the changed rows from the running router: a group of one row vanished (400), a longer chain lost links
    silently. Leaving the volatile keys out of the hash at both call sites keeps the id the router was built
    with equal to the one the reconcile computes, and the soft change stays soft.
    """
    original = router_class.generate_model_id
    if getattr(original, "_rig_stable_ids", False):
        return

    def generate_model_id(model_group, litellm_params):
        return original(model_group, stable_id_params(litellm_params))

    generate_model_id._rig_stable_ids = True
    router_class.generate_model_id = staticmethod(generate_model_id)
