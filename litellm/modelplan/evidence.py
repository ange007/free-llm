"""`modelplan.evidence` - what has been measured about a route: its reliability and latency (p95, slow tails), the big-prompt bench and the tool-call
evidence, the health of a route, the stored probe verdicts (`StoredProbes`), and whether a route was seen answering (`answer_evidence`,
`link_evidence`, `observed_capacity` and the audition rules that read them). `learned_row` is here because the evidence rules read what the
route's own 429s taught the plan limits. Level 2: it may import `settings`, `state` and `stores`, and no module of its own level.
"""

import re
import time

import gateway_store
import provider_map

try:
    import plan_limits                      # what each model's own 429s said its plan gives
except ImportError:                   # the planner then plans by its declared capacities, and says so
    plan_limits = None

try:
    import cache_share                      # how much of a warm prompt each route answers from its cache (usage.json `cache_share`)
except ImportError:                   # then no route is preferred for its cache
    cache_share = None

from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def _reliability_daily():
    """The per-day buckets `model-reliability` writes, or {} for a file written before the per-day buckets existed."""
    daily = (_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_daily")
    return daily if isinstance(daily, dict) else {}


def _reliability_days(buckets, names):
    """Every day either spelling of this key was logged under, summed.

    Two spellings, never two routes: `prefix/id` and `provider/id` are what one deployment is written
    as when the basket name and the LiteLLM prefix differ (`ollama` and `ollama_chat`). The bare
    catalogue id is deliberately not among them - `nemotron-3-ultra-550b-a55b` exists at two providers
    and merging those is the confusion this whole change is here to undo.
    """
    merged = {}
    seen = set()
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        rows = buckets.get(name) if isinstance(buckets, dict) else None
        if not isinstance(rows, dict):
            continue
        for day, pair in rows.items():
            try:
                calls, ok = int(pair[0]), int(pair[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            had = merged.get(day) or (0, 0)
            merged[day] = (had[0] + calls, had[1] + ok)
    return merged


def _reliability_rate(days):
    """(rate, evidence): the recency-weighted mean of this key's daily success rates.

    `evidence` is the sum of the weights - roughly "how many recent full days of traffic this is" -
    and it is what decides how far the figure is trusted against the provider's. It also carries the
    freshness for free: a collector that stopped running leaves every day older, every weight smaller,
    and the figure falls below RELIABILITY_MIN_EVIDENCE and goes quiet instead of freezing.
    """
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone.utc).date()      # `startTime` is naive UTC; so is this
    num = den = 0.0
    for day, (calls, ok) in (days or {}).items():
        if calls <= 0:
            continue
        try:
            parts = [int(p) for p in str(day).split("-")[:3]]
            age = (today - _dt.date(*parts)).days
        except (TypeError, ValueError):
            continue
        if age < 0 or age > _settings.RELIABILITY_WINDOW_DAYS:
            continue
        weight = (0.5 ** (age / _settings.RELIABILITY_HALF_LIFE_DAYS))
        weight *= min(1.0, calls / _settings.RELIABILITY_VOLUME_FLOOR)   # a three-call day is not a full vote
        if weight <= 0:
            continue
        num += weight * (float(ok) / calls)
        den += weight
    return ((num / den) if den else None), den


def reliability_record(item):
    """What we know about this route answering, how sure we are, and how old the knowledge is.

    A dict rather than a number, on purpose. Two earlier defects of this gateway were this same defect in
    other clothes - a stored aggregate read as a current fact because nothing beside it said what it
    averaged over - so anything that prints this figure can print its window with it.
    """
    provider = item.get("provider")
    prefix = _stores.prefix_word(provider)
    meta = (_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_meta") or {}
    record = {"value": None, "basis": "none", "evidence": 0.0,
              "window_days": _settings.RELIABILITY_WINDOW_DAYS,
              "half_life_days": _settings.RELIABILITY_HALF_LIFE_DAYS,
              "as_of": meta.get("as_of") or ""}
    buckets = _reliability_daily()
    if not buckets:
        # A `model-reliability` older than the per-day buckets wrote only the flat per-provider mean. Use it
        # rather than go blind on a routing decision, but mark it: a caller that cannot tell the two
        # apart is exactly how this defect happened in the first place.
        row = (_stores.load_json_cached(_settings.RELIABILITY) or {}).get(prefix) or {}
        if (row.get("calls") or 0) >= 5:
            record["value"] = float(row.get("ok_rate") or 0)
            record["basis"] = "flat"
        return record
    prior, prior_evidence = _reliability_rate(
        _reliability_days(buckets.get("providers") or {}, (prefix, provider)))
    if prior_evidence < _settings.RELIABILITY_MIN_EVIDENCE:
        prior = None
    own, own_evidence = _reliability_rate(_reliability_days(
        buckets.get("deployments") or {},
        tuple(name for model in _stores.same_ids(item) for name in ("%s/%s" % (prefix, model), "%s/%s" % (provider, model)))))
    if own is None and prior is None:
        return record
    if own is None:
        record.update(value=prior, basis="provider", evidence=prior_evidence)
        return record
    if prior is None:
        if own_evidence < _settings.RELIABILITY_MIN_EVIDENCE:
            return record
        record.update(value=own, basis="deployment", evidence=own_evidence)
        return record
    # Shrunk toward the provider by how little we know about the route itself, rather than switched at
    # a threshold: three recent days and the route is judged on them, one quiet day and it is mostly
    # judged as its provider, and nothing jumps as it crosses a line.
    #
    # The provider's prior keeps every failure its deployments ever logged, including the ones the orchestrator
    # has since denied. That is the task's "do not let a provider launder a bad record": nothing is
    # subtracted, so there is nothing to subtract. Counting a denied route's failures against that
    # route and against nothing else is attribution once, not punishment twice.
    record.update(value=((own_evidence * own + _settings.RELIABILITY_PRIOR_WEIGHT * prior)
                         / (own_evidence + _settings.RELIABILITY_PRIOR_WEIGHT)),
                  evidence=own_evidence,
                  basis=("deployment" if own_evidence >= _settings.RELIABILITY_MIN_EVIDENCE else "provider"))
    return record


def reliability_legend():
    """One line saying what every `reliab` figure in a run is an average of."""
    if not _reliability_daily():
        return ("a flat %d-day per-provider mean (marked `!`) - `model-reliability` has not written "
                "per-day buckets yet, so no route is judged on its own record"
                % _settings.RELIABILITY_WINDOW_DAYS)
    meta = (_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_meta") or {}
    return ("per deployment where the route has its own record (`d`), else its provider (`p`); "
            "%d-day window, half-life %.0f days, spend log read to %s"
            % (_settings.RELIABILITY_WINDOW_DAYS, _settings.RELIABILITY_HALF_LIFE_DAYS,
               meta.get("as_of") or "an unrecorded day"))


def reliability_of(item):
    """Share of this route's recent days that answered, or None when we cannot say.

    Takes the item, not its provider: that signature was the defect. One deployment's
    two-day outage used to score every other deployment the same provider sells, for five more days,
    and went on doing it after the orchestrator had demoted the offender.
    """
    return reliability_record(item).get("value")


def latency_record(item):
    """{'n', 'p50', 'p95', 'over60'} for this route from `model-reliability`'s `_latency`, or None."""
    table = ((_stores.load_json_cached(_settings.RELIABILITY) or {}).get("_latency") or {}).get("deployments") or {}
    if not isinstance(table, dict):
        return None
    for name in _store_names(item):
        row = table.get(name)
        if isinstance(row, dict) and row.get("p95") is not None:
            return row
    return None


def cache_held_class(item):
    """How well this route keeps a room's prefix warm, as a small whole number (higher is better), from the cached share of the
    calls the orchestrator did not break (`cache_share.held_class`, measured over seven days by `model-usage-json`).

    A route with too few measured calls, or no row, gets the middle class: it is not preferred over a measured-good route and does
    not trail a measured-poor one. So does a route where a cached prefix saves nothing: one not `_token_bound` (`limits.token_bound`,
    stamped by `preview.build_pool`: its price and limits are per request, or it is free with no token limit; an unstamped row is
    not token-bound). Without the module or the figure every route gets the same number, so nothing is reordered. The class is a
    tie-break between routes of EQUAL rating only (`ordering.head_order`, `banded`): it never lifts a route over a higher-rated one."""
    if cache_share is None:
        return 0
    if not item.get("_token_bound"):
        return cache_share.HELD_UNKNOWN
    snapshot = (_stores.load_json_cached(_settings.USAGE) or {}).get("cache_share")
    return cache_share.held_class(cache_share.row_of(snapshot, _store_names(item)))


def _store_names(item):
    """The keys the latency and cache-share stores file this route under, one per id of the deployment: its `provider_map.store_key`, else (nothing proves
    the provider) the route as written, as their writers file it; never a legacy spelling (2026-11-10, one gateway: after a run of each writer every proven row is keyed)."""
    params = [provider_map.written_params(item.get("provider"), model) for model in _stores.same_ids(item)]
    return list(dict.fromkeys(provider_map.store_key(p) or p["model"] for p in params))


def head_p95_limit(pol):
    try:
        return float((pol or {}).get("head_p95_seconds") or _settings.HEAD_P95_SECONDS)
    except (TypeError, ValueError):
        return _settings.HEAD_P95_SECONDS


def bound_tolerance(pol):
    """The share a route's p95 may run over a lane's head bound and still count as inside it: policy `bound_tolerance` (0 is the strict bound), else
    `BOUND_TOLERANCE`; a negative or non-numeric value is the default."""
    value = _policy_number(pol, "bound_tolerance", _settings.BOUND_TOLERANCE)
    return value if value >= 0 else _settings.BOUND_TOLERANCE


def _tail_count(table, at):
    """How many calls a `{seconds: count}` table of `model-reliability` counts as taking at least `at` seconds (a call cut at a longer box took longer)."""
    total = 0
    for key, value in (table or {}).items():
        try:
            if float(key) >= at:
                total += int(value)
        except (TypeError, ValueError):
            continue
    return total


def stall_ratio(row):
    """The p95 of the short half of a route's outputs over the p95 of the long half (`model-reliability`'s `short` and `long`, split at the route's own
    median completion), or None when either half is too small to know. Near 1: short answers are as slow as long ones - a stall. Near 0: the tail is
    long generations, which a cut would only throw away."""
    short, long_ = (row or {}).get("short"), (row or {}).get("long")
    if not isinstance(short, dict) or not isinstance(long_, dict):
        return None
    try:
        if min(int(short.get("n") or 0), int(long_.get("n") or 0)) < _settings.LATENCY_MIN_CALLS or not float(long_.get("p95") or 0):
            return None
        return float(short.get("p95") or 0) / float(long_.get("p95"))
    except (TypeError, ValueError):
        return None


def timebox(item, pol, bound=None, lane=None):
    """The time-box that bounds this route's tail, or None: `{"seconds", "cut", "p95", "raw_p95", "held", "stall", "basis"}`. `lane`: the lane it is asked for, whose
    tier may carry its own `timebox_max_cut_share` / `timebox_min_stall_ratio` in place of the policy's.

    A route whose real p95 is over the head bound (`bound`, default `head_p95_limit`) is kept off the head of a lane. When the tail is a small share of
    its calls, a link cut at `seconds` bounds it: a step is held on the route for `seconds` at most and the cut calls fall to the next link
    (`row timeout`, written by `writer.as_entry`, moved by nothing else). The shortest of `TIMEBOX_GRID` is taken that
      * is inside the bound, and over `TIMEBOX_PACE_RATIO` x the route's own p50 (a route that is slow at its pace has no tail to cut),
      * cuts at most `timebox_max_cut_share` of the route's calls: the answers whose FIRST TOKEN took longer (`ttft_over`: a link is cut at its box only while it has produced nothing; a file older than it gives `over`, total seconds, a slow tail after the first token included) plus the calls a chain already cut at a
        box (`cuts`, stamped by chain_deadline: a cut call leaves no failure row, so once the box is in force the log shows a route with no tail
        and only these counts keep the box from being given up and taken again), over the calls it was asked,
      * keeps a step that falls inside the bound: `seconds` + `TIMEBOX_FALL_SECONDS` (a cut share over 5% means the p95 step is a cut one),
        else the route's own p95.
    `p95` is that step p95, what the lane's head rules read in place of the raw one. `held`: the chain has cut this route already (the box is in
    force), which keeps it boxed while its own p95 reads inside the bound only because of the box. `stall` is `stall_ratio`; the policy's
    `timebox_min_stall_ratio` (0: not asked) refuses a route whose tail is not a stall. No evidence of a share (no `ttft_over` or `over`, fewer than
    `TIMEBOX_MIN_CALLS` calls), a share bound of 0, or a lane bound over the standard one with the raw p95 inside it: None."""
    row = latency_record(item)
    over, basis = ((row or {}).get("ttft_over"), "ttft") if (row or {}).get("ttft_over") else ((row or {}).get("over"), "total")     # the share a box cuts: calls with no first token by then
    if not row or not isinstance(over, dict) or int(row.get("n") or 0) < _settings.TIMEBOX_MIN_CALLS:
        return None
    standard = head_p95_limit(pol)
    limit = standard if bound is None else float(bound)
    cuts = row.get("cuts") if isinstance(row.get("cuts"), dict) else {}
    cut_calls = _tail_count(cuts, 0)
    p95, p50 = float(row.get("p95") or 0), float(row.get("p50") or 0)
    held = cut_calls > 0 and limit <= standard          # a lane with a longer bound than the standard one does not need the box another lane's tail got
    if p95 <= limit and not held:
        return None
    own = (((pol or {}).get("tiers") or {}).get(lane) or {}) if lane else {}          # a lane's own tier may say otherwise: `timebox_max_cut_share: 0` keeps it unboxed
    share_max = _policy_number(own, "timebox_max_cut_share", _policy_number(pol, "timebox_max_cut_share", _settings.TIMEBOX_MAX_CUT_SHARE))
    stall = stall_ratio(row)
    stall_min = _policy_number(own, "timebox_min_stall_ratio", _policy_number(pol, "timebox_min_stall_ratio", _settings.TIMEBOX_STALL_RATIO))
    if share_max <= 0 or (stall_min > 0 and (stall is None or stall < stall_min)):
        return None
    asked = float(int(row["n"]) + cut_calls)
    for seconds in _settings.TIMEBOX_GRID:
        if seconds > limit or str(seconds) not in over or p50 * _settings.TIMEBOX_PACE_RATIO > seconds:
            continue
        share = (int(over[str(seconds)] or 0) + _tail_count(cuts, seconds)) / asked
        if share > share_max:
            continue
        step = seconds + _settings.TIMEBOX_FALL_SECONDS if share > 0.05 else min(p95, float(seconds))
        if step > limit:
            continue
        return {"seconds": seconds, "cut": share, "p95": step, "raw_p95": p95, "held": held, "stall": stall, "basis": basis}
    return None


def box_text(item, pol, bound=None, lane=None):
    """` boxed at 45 s (TTFT over 45 s: 13%, step p95 55 s)` for a route `timebox` boxes (`13% cut` where only total seconds are known), else ''."""
    box = timebox(item, pol, bound, lane)
    return " boxed at %d s (%s, step p95 %.0f s)" % (box["seconds"], ("TTFT over %d s: %d%%" % (box["seconds"], round(100 * box["cut"])) if box["basis"] == "ttft" else "%d%% cut" % round(100 * box["cut"])), box["p95"]) if box else ""


def timed(item):
    """The route's `latency_record` when enough successful calls make its latency known (`LATENCY_MIN_CALLS`), else None: too few calls is
    not evidence of speed either way."""
    row = latency_record(item)
    return row if row and int(row.get("n") or 0) >= _settings.LATENCY_MIN_CALLS else None


def late_routes(now=None):
    """{route or model id: True} for the routes the last `model-refusals` pass found late; stale entries are ignored."""
    data = gateway_store.read_json(gateway_store.store_path("slow-routes", gateway_store.CONFIG), {})      # SLOW_ROUTES_FILE, else beside the config
    now = time.time() if now is None else now
    routes = (data.get("routes") if isinstance(data, dict) else None) or {}
    return {str(name): True for name, row in routes.items()
            if isinstance(row, dict) and now - float(row.get("at") or 0) <= _settings.SLOW_ROUTES_MAX_AGE}


def latency_text(item, pol=None, bound=None, lane=None):
    """`p50 7.7 p95 87.9 s (4532)`; with `pol`, a route the plan time-boxes (as head of `lane`, whose bound is `bound`) says so after it."""
    row = latency_record(item)
    if not row:
        return "p50/p95 -"
    return "p50 %.1f p95 %.1f s (%d)%s" % (float(row.get("p50") or 0), float(row.get("p95") or 0),
                                           int(row.get("n") or 0), box_text(item, pol, bound, lane) if pol is not None else "")


def _big_bench():
    """Measurements at ~30k tokens, keyed provider|model. Empty when nothing has been measured yet."""
    if not hasattr(_big_bench, "cache"):
        _big_bench.cache = gateway_store.read_json(_settings.BIG_BENCH, {}) or {}
    return _big_bench.cache


def confirmed_by_probe(item, merged):
    """`merged` (the bench's record of a route) with `tools_ok` True when the route inherited its tool calling and the one probe
    (`capability_carry.settle`) has shown a call: a bench record of its own, when there is one, stands."""
    if item.get("_tools_confirmed") and merged.get("tools_ok") is None:
        return dict(merged, tools_ok=True, tools_path="probe: inherited from %s" % item.get("tools_inherited_from"))
    return merged


def big_for(item):
    """Measurements for this route, under any of the names it travels by.

    `model-plan` strips `:free` when it writes a route, and OpenRouter's free and paid catalogues are the same endpoint,
    so a measurement recorded under one name has to be found under the other.
    """
    store = _big_bench()
    provider = str(item.get("provider") or "")
    model = str(item.get("id") or "")
    siblings = {provider} | provider_map.account_names(provider)       # one account, several names (its basket, its id, a former name)
    # agent-lanes-survive-one-provider >>
    # Every record under any of the names, closest first - and merged, not "first found". `siblings` was a
    # set, so which record won followed the process's hash seed, and for an account filed under its basket
    # the bench's gateway verdict is filed under the route's prefix (tool_probe keys a deployment by it). Measured
    # 2026-09-23, when OpenRouter's basket was still `openrouter-free`: `openrouter-free|openrouter/free` (tools never measured)
    # hid `openrouter|openrouter/free` (tools 1.0 via proxy:code-fb1, 30k 2/2), and the verdict could flip
    # between two runs of this planner.
    names = [name for each in _stores.same_ids(item) for name in dict.fromkeys((each, provider_map.without_free_tag(each)))]
    keys = []
    for prov in [provider] + sorted(siblings - {provider}):
        for name in names:
            key = "%s|%s" % (prov, name)
            if key not in keys:
                keys.append(key)
    rows = [(rank, store.get(key)) for rank, key in enumerate(keys) if store.get(key)]
    if not rows:
        return confirmed_by_probe(item, {})
    merged = dict(rows[0][1])
    verdicts = [(rank, row) for rank, row in rows if row.get("tools_ok") is not None]
    if verdicts:
        _rank, best = max(verdicts, key=lambda pair: (str(pair[1].get("tools_path") or "").startswith("proxy:"),
                                                      str(pair[1].get("tools_when") or ""), -pair[0]))
        for field in _settings.BIG_TOOL_FIELDS:
            if field in best:
                merged[field] = best[field]
            else:
                merged.pop(field, None)
    # The provider's own endpoint answers for a route that has no deployment, and so no gateway address to be asked through: the freshest
    # direct verdict of any name the route travels by (`tools_direct_shown` reads it, and only where the gateway has none).
    straight = [(rank, row) for rank, row in rows if row.get("tools_ok_direct") is not None]
    if straight:
        _rank, best = max(straight, key=lambda pair: (str(pair[1].get("tools_direct_when") or ""), -pair[0]))
        for field in _settings.BIG_DIRECT_FIELDS:
            if field in best:
                merged[field] = best[field]
            else:
                merged.pop(field, None)
    sizes = [(rank, row) for rank, row in rows if row.get("big_tries") or row.get("big_ok")]
    if sizes:
        _rank, best = max(sizes, key=lambda pair: (str(pair[1].get("when") or ""), -pair[0]))
        for field in _settings.BIG_SIZE_FIELDS:
            if field in best:
                merged[field] = best[field]
    return confirmed_by_probe(item, merged)


def tools_evidence(item):
    """`tools_ok` for this route and the path it was measured on, in one line a human can read.

    A verdict without its path is unreadable. On 2026-09-09 this store held two kinds of `tools_ok` under
    one key - one asked through the gateway, one asked at the provider with a fixture that demanded a field
    its own schema did not declare - and nothing in the number said which. Both verdicts are shown when
    they differ, because the difference is what the gateway is worth, and a negative difference is the one
    thing here worth being woken up for.
    """
    big = big_for(item)
    if not big:
        return "tools ?    never measured"
    names = {True: "yes", False: "no", None: "?"}
    verdict = big.get("tools_ok")
    shown = "tools %-4s" % names.get(verdict, str(verdict))
    rate = big.get("tools_rate")
    if rate is not None:
        shown += " %3d%%" % round(float(rate) * 100)
    else:
        shown += "     "
    straight = big.get("tools_ok_direct")
    if straight is not None and straight is not verdict:
        shown += " (direct: %s)" % names.get(straight, str(straight))
    path = str(big.get("tools_path") or big.get("tools_last_error") or "no path recorded")
    line = "%s via %s" % (shown, path[:52])
    # The third signal, and the only one asked at the size a room sends: `model-guard`, on a lane alias, at
    # 46k tokens. Until 2026-09-10 it lived in `guard.json` and nothing that read this store could see it.
    # Printed whenever it exists, even when it agrees with the other two - a reader comparing three numbers
    # needs the third one to be present, not implied.
    if "tools_ok_guard" in big or big.get("tools_guard_last_error"):
        tokens = big.get("tools_guard_tokens")
        line += "  guard %s%s" % (names.get(big.get("tools_ok_guard"), "?"),
                                  ("@%dk" % (int(tokens) // 1000)) if tokens else "")
    return line


def big_latency(item):
    """The median milliseconds at ~30k, or None when it was never measured at that size."""
    return (big_for(item) or {}).get("big_latency")


def big_unusable(item):
    """It did not answer at our size, or answered and got it wrong every time.

    Two attempts are a weak argument for a rating and enough for a veto: the question is a count inside
    text the model has just received, so getting it wrong twice is not bad luck but a property.
    """
    big = big_for(item)
    if not big:
        return False
    tries = big.get("big_tries") or 0
    ok = big.get("big_ok")
    error = str(big.get("big_error") or "").lower()
    # "404 / not found" means I asked in the wrong place, not that the model cannot hold the size: punishing it
    # for that is measuring my own mistake. That already happened with laguna-s-2.1, which lives in OpenRouter, not NIM.
    # A model that cannot call tools cannot serve an agentic tier — that is measured by a separate
    # request carrying a schema, and laguna-s-2.1 answered it with prose.
    if big.get("tools_ok") is False:
        return True
    # Access and limit errors describe the provider's mood, not the ability to hold a size: capacity has
    # its own criterion, and gemini-3.5-flash went to the tail because of 429s, not because of quality.
    # A 402 does not belong here: "not now" and "not at all" are different, and on a 402 the model should drop out.
    for mark in ("404", "not found", "429", "rate limit", "quota", "resource exhausted",
                 "503", "too many requests"):
        if mark in error:
            return False
    if tries and ok == 0:
        return True
    correct = big.get("big_correct")
    return bool(ok and ok >= 2 and correct == 0)


def health_record(item):
    """The `model-health` record for this route, or {}. Keyed `basket|model`, as that tool writes it."""
    data = _stores.load_json_cached(_settings.HEALTH_FILE) or {}
    routes = data.get("routes") or {}
    provider = str(item.get("provider") or "")
    model = str(item.get("id") or "")
    # Every name the two sides use. `model-health` keys by allowance basket; a LiteLLM prefix is another name for
    # it, so asking for the mapped name found only the providers whose two names coincide - 39 of 215 models, and
    # the mechanism then demoted the measured-unhealthy Mistral routes while leaving the NIM ones at 1.0.
    for basket in provider_map.names_of(provider):
        for candidate in ("%s|%s" % (basket, model), "%s|%s" % (basket, model.split("/")[-1])):
            if candidate in routes:
                return routes[candidate]
    return {}


def health_factor(item):
    """What to multiply a score by: 1.0 when nothing has broken, down to 0.5 when everything does."""
    record = health_record(item)
    try:
        factor = float(record.get("factor"))
    except (TypeError, ValueError):
        return 1.0
    # Bounded, because a score is a comparison and a factor that can reach zero would silently retire a
    # model that a bad half-hour would have recovered from.
    return max(0.5, min(1.0, factor))


def resting(item):
    """(True, reason) while `model-health` has this route out for half an hour."""
    import time as _time
    record = health_record(item)
    until = record.get("rest_until") or 0
    try:
        until = int(until)
    except (TypeError, ValueError):
        return False, ""
    if until <= int(_time.time()):
        return False, ""
    minutes = int((until - _time.time()) / 60) + 1
    return True, "%s (resting %d more minute(s))" % (record.get("rest_reason") or "broken", minutes)


def learned_row(prov, model_id):
    """The learned row (limits, usability) of a catalogue model under its provider's key variable name, or None. Nothing learned,
    no module, or a row nobody has confirmed for a month is None - the declared capacity then stands."""
    if plan_limits is None or not _state.LEARNED:
        return None
    now = time.time()
    for key in _stores.keys_held(prov) or (plan_limits.KEYLESS,):          # the first key's row first, then another key's (one model, several keys)
        row = plan_limits.row_for(_state.LEARNED, key, model_id, now)
        if row is not None:
            return row
    return None


def learned_refused(row):
    """True when a learned row says the plan does not give the model (`plan_limits.unusable`: a learned 0, a refusal while its hold lasts)."""
    return bool(row) and plan_limits is not None and plan_limits.unusable(row)


def _find_row(key, model_id):
    return (_state.LEARNED.get("models") or {}).get("%s|%s" % (key, model_id))


def stored_probe(item):
    """The row `model-probe` keeps for this route (`basket|model`, our provider names), or None."""
    store = _stores.load_json_cached(_settings.PROBE_STORE_FILE) or {}
    for model in _stores.same_ids(item):
        for basket in provider_map.names_of(str(item.get("provider") or "")):
            for candidate in ("%s|%s" % (basket, model), "%s|%s" % (basket, model.split("/")[-1])):
                if candidate in store:
                    return store[candidate]
    return None


def _probe_fresh(row):
    import time as _time
    try:
        return (_time.time() - float(row.get("ts"))) / 3600.0 <= _settings.PROBE_TRUST_HOURS
    except (TypeError, ValueError):
        return False


class StoredProbes:
    """A prober that asks nobody: `probe_cached` answers from the verdicts `probe.json` already holds, on the rule the real one
    uses (a verdict under `max_age` seconds old is enough). Measured 2026-10-04 23:05: a `--write` (which verifies: it probes the
    shortlist, drops a link that does not answer and orders by the probed latency) and a preview straight after it (no prober, so none
    of that) disagreed in 31 lane groups on the same inputs, because the preview ignored the very verdicts the write had just stored.
    With this a preview reads them, so a write followed by a preview plans the same lanes. A route with no fresh verdict is
    `unprobed`: it stands as it is, nothing asked - what a preview always did with it.

    One thing a verifying run decides without a verdict to store: a provider whose allowance is spent is not asked (`model-probe`'s
    `_spent_note`, read from quota_gate) and the link is dropped as "no answer", nothing written to probe.json - so a preview can only
    know it by asking the same question. Measured the same night: the write dropped `apodex-1.1-mini:free` (openrouter, spent)
    and `codestral-2508` (mistral, spent) and left no row behind. `prober` is the loaded `model-probe` module, or None."""
    max_age = 86400

    def __init__(self, prober=None):
        self.prober = prober

    def probe_cached(self, provider, model, timeout=30, force=False, store=None):
        import time as _time
        row = (_stores.load_json_cached(_settings.PROBE_STORE_FILE) or {}).get("%s|%s" % (provider, model))
        if isinstance(row, dict) and _time.time() - float(row.get("ts") or 0) < self.max_age:
            return dict(row, cached=True)
        note = ""
        try:
            note = self.prober._spent_note(provider, model) if self.prober is not None else ""
        except Exception:                                            # noqa: BLE001 - no answer is "ask", which a preview does not
            note = ""
        if note:
            return {"ok": False, "skipped": True, "latency": 0, "error": note}
        return {"ok": True, "unprobed": True}


def probe_verdict(item):
    """("", "") when nothing is known or the failure was transient; otherwise (code, why).

    Keyed the way `model-probe` writes it - `basket|model` with our own provider names - and only trusted
    while fresh: a 402 from three days ago may have been paid since.
    """
    import time as _time
    row = stored_probe(item)
    if not isinstance(row, dict) or row.get("ok") is not False:
        return "", ""
    stamp = row.get("ts")
    if stamp:
        try:
            if (_time.time() - float(stamp)) / 3600.0 > _settings.PROBE_TRUST_HOURS:
                return "", ""
        except (TypeError, ValueError):
            pass
    error = str(row.get("error") or "")
    for code, why in _settings.PERMANENT_PROBE:
        if code in error:
            return code, why
    refused = plan_limits.model_refusal(None, error) if plan_limits is not None else ""
    if refused:
        # The account answered that it does not serve this model (a 400 "has no provider supported", a 403 "not on this plan"): the
        # same reading the gateway and the probes file a refusal by (`plan_limits.refuse`), so a probe verdict written before it agrees.
        return refused.split()[1], "the account does not serve this model"
    return "", ""


def answer_share(pol):
    try:
        return min(1.0, max(0.0, float((pol or {}).get("head_answer_share", 0.6))))
    except (TypeError, ValueError):
        return 0.6


def head_evidence_hours(pol):
    return gateway_store.evidence_hours(pol)


def answer_evidence(item, pol, now=None):
    """Why this route is known to answer now, or "" when nothing says so, or None when the planner has no health record at all (a fresh
    install or a fixture: nothing can be judged, so nothing is refused).

    Fresh = inside `head_evidence_hours` (policy, default 6): a probe that answered (not slow, not a bare "unprobed"), or real traffic
    that answered inside `model-health`'s fast window. A route `model-refusals` found mostly late is not answering inside any bound.
    Unknown is not good: `nim|glm-5.3-flash` led four room lanes on 2026-10-06 with no answer in 90 s and no traffic at all."""
    now = time.time() if now is None else now
    data = _stores.load_json_cached(_settings.HEALTH_FILE) or {}
    if not data.get("routes"):
        return None
    route = provider_map.route_prefix(item.get("provider")) + str(item.get("id") or "")
    # "Late" (`model-refusals`, the spend log's p95) is a fact about latency, not about answering: it does not erase evidence. Whether a
    # slow route may lead is the lane's own latency bound (`over_lane_bound`).
    seen = answered_now(item, pol, now)
    if seen:
        return seen
    # The windows the sources keep are short (a probe's verdict, 30 minutes of health, the last hour of the spend log) and a quiet
    # half hour must not move four heads: a --write records when each route was last seen answering, and that stands for the horizon.
    stamp = ((gateway_store.read_json(_settings.answer_seen_path(), {}).get("routes") or {}).get(route))
    try:
        if stamp and now - float(stamp) <= head_evidence_hours(pol) * 3600.0:
            return "last seen answering %d min ago" % int((now - float(stamp)) / 60)
    except (TypeError, ValueError):
        pass
    return ""


def answered_now(item, pol, now=None):
    """Words for what shows this route answering inside its source's window now, or "": a probe that answered within the horizon (not
    slow, not a bare "unprobed"), a call that answered in `model-health`'s fast window, a call the last hour of the spend log served."""
    now = time.time() if now is None else now
    route = provider_map.route_prefix(item.get("provider")) + str(item.get("id") or "")
    row = stored_probe(item)
    if isinstance(row, dict) and row.get("ok") is True and not row.get("slow") and not row.get("unprobed"):
        try:
            if now - float(row.get("ts")) <= head_evidence_hours(pol) * 3600.0:
                return "a probe answered %d min ago" % int((now - float(row.get("ts"))) / 60)
        except (TypeError, ValueError):
            pass
    # A route that answers is one whose calls mostly come back: `head_answer_share` (policy, default 0.6) of the window's calls. Two
    # answers in six is a route that fails (nim glm-5.3-flash, 2026-10-06: no answer in 90 s), not evidence that it answers.
    share = answer_share(pol)
    record = health_record(item)
    if (record.get("ok_window") or 0) > 0 and (record.get("ok_window") or 0) >= share * (record.get("attempts_window") or 0):
        return "%d call(s) answered in the last %s min" % (
            record.get("ok_window"), ((_stores.load_json_cached(_settings.HEALTH_FILE) or {}).get("windows") or {}).get("fast_minutes", 30))
    raw = (_stores.load_usage() or {}).get("_raw") or {}
    # The spend log's windows: the last hour always, the last day only when the horizon covers a day. Any latency counts: a call that
    # took 160 s answered. Summed over every alias the route served, because one lane's failures say nothing of another's answers.
    for window, label, needs_hours in (("hour", "hour", 0), ("day", "24 h", 24)):
        if head_evidence_hours(pol) < needs_hours:
            continue
        answered = total = 0
        for served in ((raw.get(window) or {}).get("rows") or []):
            try:
                if served.get("served") == route:
                    total += int(served.get("calls") or 0)
                    answered += max(0, int(served.get("calls") or 0) - int(served.get("failed") or 0))
            except (TypeError, ValueError, AttributeError):
                continue
        if answered and answered >= share * total:
            return "%d call(s) answered in the last %s" % (answered, label)
    return ""


def probe_failure_kind(error):
    """"busy", "incapable" or "other" for a failed probe's error text.

    A 429, a rate-limit or a quota answer says the route is busy now, not that it cannot do the job; Google
    sends its 429 inside a 400, so the number is read wherever it stands. Money (401, 402, an exhausted
    credit) and a statement of incapacity (no tools, context too small, 404/410) are not busy."""
    text = str(error or "")
    if _settings.BILLING_WORDS.search(text):
        return "incapable"
    if re.search(r"\b429\b", text):
        return "busy"
    if re.search(r"HTTP 5\d\d", text):
        return "other"         # a server error is not a statement about rate; it is rejected as before
    if _settings.INCAPACITY_WORDS.search(text):
        return "incapable"
    if _settings.BUSY_WORDS.search(text):
        return "busy"
    return "other"


def _served_days(item, today=None):
    """`[(age in days, successful calls)]` of this deployment's own spend-log days (not its provider's) inside the evidence window."""
    import datetime as _dt
    provider = item.get("provider")
    model = str(item.get("id") or "")
    days = _reliability_days((_reliability_daily().get("deployments") or {}),
                             ("%s/%s" % (_stores.prefix_word(provider), model), "%s/%s" % (provider, model)))
    today = today or _dt.datetime.now(_dt.timezone.utc).date()
    out = []
    for day, (_calls, ok) in days.items():
        try:
            age = (today - _dt.date(*[int(p) for p in str(day).split("-")[:3]])).days
        except (TypeError, ValueError):
            continue
        if 0 <= age <= _settings.WIDEN_EVIDENCE_DAYS:
            out.append((age, int(ok)))
    return out


def _spend_log_successes(item):
    """Successful calls the spend log counted for this deployment (its own days, not its provider's) in the window."""
    return sum(ok for _age, ok in _served_days(item))


def link_evidence(item):
    """Why this route is believed to work on this account: a sentence, or "" when nothing shows that it does."""
    learned = learned_row(item.get("provider"), item.get("id"))
    if learned and learned.get("usable") is True:
        return "a learned limit row says it is usable"
    ok = _spend_log_successes(item)
    if ok > 0:
        return "%d successful call(s) in the spend log in %d days" % (ok, _settings.WIDEN_EVIDENCE_DAYS)
    row = stored_probe(item)
    if isinstance(row, dict) and row.get("ok") is True and _probe_fresh(row):
        return "a passed probe"
    return ""


def _policy_number(pol, key, default):
    try:
        return float((pol or {}).get(key, default))
    except (TypeError, ValueError):
        return float(default)


def observed_capacity(item, pol, today=None):
    """Requests a day this route has shown it serves: the best day of the evidence window by successful calls, each faded by its age
    (half-life `OBSERVED_CAPACITY_HALF_LIFE` days), capped at `OBSERVED_CAPACITY_CAP`. 0 when nothing was served or the cap is 0."""
    cap = int(_policy_number(pol, "observed_capacity_cap", _settings.OBSERVED_CAPACITY_CAP))
    if cap <= 0:
        return 0
    half = max(0.1, _policy_number(pol, "observed_capacity_half_life_days", _settings.OBSERVED_CAPACITY_HALF_LIFE))
    best = max([ok * 0.5 ** (age / half) for age, ok in _served_days(item, today)] or [0.0])
    return min(cap, int(best))


def raise_capacity_by_observation(item, pol):
    """Lift `item["capacity"]` to what the route observably serves when that is more than the DECLARED figure. Returns the new capacity or None.
    A learned limit (the provider's own 429 named it) and a route with no declared capacity are left alone; the figure only ever goes up."""
    declared = int(item.get("capacity") or 0)
    if declared <= 0 or item.get("_capacity_learned"):
        return None
    seen = observed_capacity(item, pol)
    if seen <= declared:
        return None
    item["capacity"], item["_capacity_observed"] = seen, seen
    return seen


def route_measured(item):
    """A route is measured when the gateway answered its tool call (a verdict) and it has served calls in the evidence window."""
    return big_for(item).get("tools_ok") is True and _spend_log_successes(item) > 0


def audition_refused(item):
    """True when a measurement already says this route cannot serve: it fails or answers wrongly at our size, the plan refuses it (a learned
    limit of 0), or its fresh probe was refused for a reason that is not "busy now". An audition measures the unmeasured, not the disproved."""
    if big_unusable(item):
        return True
    if learned_refused(learned_row(item.get("provider"), item.get("id"))):
        return True
    row = stored_probe(item)
    return bool(isinstance(row, dict) and row.get("ok") is False and not row.get("slow") and not row.get("unprobed") and _probe_fresh(row)
                and probe_failure_kind(row.get("error") or "") != "busy")

__all__ = ['StoredProbes', '_big_bench', '_find_row', '_policy_number', '_probe_fresh', '_reliability_daily', '_reliability_days', '_reliability_rate', '_served_days', '_spend_log_successes', '_store_names', '_tail_count', 'answer_evidence', 'answer_share', 'answered_now', 'audition_refused', 'big_for', 'big_latency', 'big_unusable', 'bound_tolerance', 'box_text', 'cache_held_class', 'confirmed_by_probe', 'head_evidence_hours', 'head_p95_limit', 'health_factor', 'health_record', 'late_routes', 'latency_record', 'latency_text', 'learned_refused', 'learned_row', 'link_evidence', 'observed_capacity', 'probe_failure_kind', 'probe_verdict', 'raise_capacity_by_observation', 'reliability_legend', 'reliability_of', 'reliability_record', 'resting', 'route_measured', 'stall_ratio', 'stored_probe', 'timebox', 'timed', 'tools_evidence']
