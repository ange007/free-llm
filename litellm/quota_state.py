# -*- coding: utf-8 -*-
"""The one quota state of the gateway.

`quota-watch` reads every provider's allowance where its registry entry says (`adapter.quota`) and writes ONE file,
`/etc/litellm/quota-state.json`. Every reader - `quota_gate` (hold a spent provider until its reset), `model-plan` (plan a
spent one at zero capacity, tail-place a scarce one), `model-usage-json` (the panel's limits rows), `quota-replan` (re-plan
when a reset has passed) - asks THIS module, never a file named after a provider. A provider is added by one registry
object; no script and no reader changes.

The file:  {"version": 1, "written": epoch, "baskets": {basket: row}}   (basket = the registry `allowance`, else the id)
  row     {"basket", "billing": "flat"|"prepaid"|"metered"|"free", "read_at": epoch, "source", "plan": str|None,
           "windows": [window, ...]}
  (+ top-level "learned": {"basket|kind": {"limit", "at", "date", "reset", "source"}}, the limits calibrated from spent signals)
  window  {"kind": "rolling"|"weekly"|"monthly"|"day"|"free band"|"credit"|..., "unit": "percent"|"requests"|"usd"|"neurons",
           "percent": float|None, "left": float|None, "limit": float|None, "used": float|None, "reset": epoch|None,
           "status": str|None, "free_only": bool, "paid_only": bool|None (money or a share of a paid budget; None: read off the unit, `paid_only()`), "hold": True|None|False (True only while held: hold_until + hold_why; False never holds), "stop_percent": float, "floor_share": float,
           "hold_until": epoch|None, "hold_why": str, "hold_kind": "pace" (only when the hold is today's share used, see `paced`),
           "estimated": bool, "usd": float|None,
           "reserve": int|None, "per_day": int|None, "extra": {...}}

Pure rules over plain dicts and a clock; the file is read and written only through `gateway_store` (`load`, `load_kinds`, `load_step_size`, `save_baskets`, `record_kind`, `save_step_size`). Fails open: a missing or unreadable file gives
no verdict, and a reading whose own reset has passed describes a window that is over, so it is not believed.
"""
import os
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import gateway_store as store                                   # noqa: E402  (the one door to the file: read, lock, atomic write)
import day_window                                              # noqa: E402  (the day a provider counts its allowance in)

FILE = store.store_path("quota-state")
VERSION = 1
BILLING = ("flat", "prepaid", "metered", "free")
# A provider whose only allowance is a small monthly count of requests is SCARCE: it is never a link of a room lane
# (hundreds of calls) and is only ever the last link of the lanes it is a member of. The threshold is data
# (`scarce_monthly_requests` in the policy, or `adapter.quota.scarce_monthly` in the registry); this is the default.
SCARCE_MONTHLY_REQUESTS = 2000
MONTH_SECONDS = 20 * 86400                 # a window whose period is longer than this is "monthly" for scarcity
SPENT_STATUS = ("rate-limited", "rate_limited", "exhausted", "blocked", "limit-reached", "limit_reached", "spent")
HOLD_PACE = "pace"      # a window's `hold_kind` when its hold is today's share of a longer window used up - the window itself is not spent


def _number(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def load(path=None):
    """`{basket: row}` from the state file; `{}` when it is missing (a corrupt one is kept aside and said, by the store)."""
    data = store.read_json(path or FILE, {})
    rows = data.get("baskets") if isinstance(data, dict) else None
    return {str(k): v for k, v in rows.items() if isinstance(v, dict)} if isinstance(rows, dict) else {}


def save_baskets(baskets, now=None, path=None, learned=None):
    """Replace the baskets (what `quota-watch` read from every provider) and keep the `kinds` `quota_gate` learned: the one write
    of the baskets, in the same locked read-modify-write as `record_kind`, so neither loses the other's change. `learned` (the
    calibrated limits, `load_learned`) replaces the stored ones when given, else the stored ones stay."""
    now = time.time() if now is None else now

    def _replace(data):
        data = data if isinstance(data, dict) else {}
        kept = _believed(_kinds_of(data), now)
        payload = {"version": VERSION, "written": now, "baskets": baskets}
        if kept:
            payload["kinds"] = kept
        keep = learned if learned is not None else _learned_of(data)
        if keep:
            payload["learned"] = keep
        return payload

    store.update_json(path or FILE, _replace, {})


def windows_of(row):
    return [w for w in (row or {}).get("windows") or [] if isinstance(w, dict)]


# One truth per window. A window the watcher only ESTIMATES (a count of our own calls against a
# declared allowance) is the weakest witness there is: the provider's own refusal ("allowance spent until X", `quota_gate`) outranks
# it. `apply_spent` makes the window say what the refusal says, and keeps the used count at that moment as the LEARNED limit of that
# window kind, so the next period's estimate starts from evidence instead of the registry's guess. `learned` lives in the state file
# beside `baskets` and `kinds`: {"basket|kind": {"limit", "at", "date", "reset", "source"}}.
def _learned_of(data):
    rows = data.get("learned") if isinstance(data, dict) else None
    return {str(k): v for k, v in rows.items() if isinstance(v, dict) and _number(v.get("limit"))} if isinstance(rows, dict) else {}


def load_learned(path=None):
    """`{"basket|kind": {"limit", "at", "date", "reset", "source"}}` from the state file; `{}` when it holds none."""
    return _learned_of(store.read_json(path or FILE, {}))


def _remember(learned, basket, kind, limit, now, reset, source, unit="requests"):
    learned["%s|%s" % (basket, kind)] = {"limit": limit, "at": round(now, 1), "reset": reset, "source": source, "unit": unit,
                                         "date": time.strftime("%Y-%m-%d", time.gmtime(now))}


def _learned_row(learned, basket, kind, unit):
    """The learned row of `basket`/`kind` when it was learned in `unit` (a row without a unit predates dollar budgets: it counted
    requests). A limit learned in requests is not a limit in dollars."""
    row = (learned or {}).get("%s|%s" % (basket, kind))
    if not isinstance(row, dict) or str(row.get("unit") or "requests") != str(unit or "requests"):
        return None
    return row


def calibrated_limit(learned, basket, kind, formula, used, now=None, reset=None, unit="requests"):
    """The limit an ESTIMATED window of `basket`/`kind` is counted against: the learned one (in the same `unit`) when there is one, else
    `formula`. A period whose use went past the learned limit without a spent signal proves the limit was too low: it is raised to that
    use (recorded in `learned`, which the caller writes). `formula` None and nothing learned gives None."""
    now = time.time() if now is None else now
    known = _number((_learned_row(learned, basket, kind, unit) or {}).get("limit"))
    if known is None:
        return formula
    used = _number(used)
    if used is not None and used > known and learned is not None:
        _remember(learned, basket, kind, used, now, reset, "raised: the period went past the learned limit", unit)
        return used
    return known


def settle_hold(window):
    """A hold has a reason and an end, or it is not a hold. `hold` is True only while `hold_until` is set (and then `hold_why` says
    why); otherwise it is None (may hold, does not now) or False (never holds, the registry's `hold: false`)."""
    if window.get("hold") is False:
        return window
    if window.get("hold_until"):
        window["hold"] = True
        if not window.get("hold_why"):
            window["hold_why"] = "held until %s" % time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(window["hold_until"])))
    else:
        window["hold"], window["hold_until"], window["hold_why"] = None, None, ""
        window.pop("hold_kind", None)
    return window


def apply_spent(row, until, why, learned, basket, now=None):
    """Make every ESTIMATED window of `row` say what the provider's own spent signal says (`until` epoch, `why`): nothing left, status
    spent, held until `until` for `why`. The used count at that moment becomes the learned limit of the window kind (kept if the
    same period already learned it). A window the provider itself reports, or one that never holds, is left alone. True when a
    window changed."""
    now = time.time() if now is None else now
    changed = False
    for window in windows_of(row):
        if not window.get("estimated") or window.get("hold") is False or until is None or until <= now:
            continue
        used, reset = _number(window.get("used")), window.get("reset")
        kind = str(window.get("kind") or "window")
        unit = window.get("unit") or "requests"
        known = _learned_row(learned, basket, kind, unit)
        if learned is not None and used and used > 0 and not (known and known.get("reset") == reset and _number(known.get("limit"))):
            _remember(learned, basket, kind, used, now, reset, "spent signal", unit)
        if used and used > 0:
            window["limit"] = _number((_learned_row(learned, basket, kind, unit) or {}).get("limit")) or used
        window.update(left=0.0, status="spent", hold_until=int(until), hold_why=str(why or "the provider says the allowance is spent"))
        window.pop("hold_kind", None)                       # the provider says spent: whatever paced it before, it is spent now
        if window.get("limit"):
            window["percent"] = 100.0
        settle_hold(window)
        changed = True
    return changed


def window_spent(window, now):
    """`(until, why)` while this window forbids further use, else None.

    Spent means: the provider's own status says so, the used share reached `stop_percent`, what is left fell to the
    `floor_share` of the limit (zero by default), or the watcher derived a hold (`hold_until`: the owner's reserve is all
    that is left, today's share of a monthly allowance is used). It holds until the window's own reset; a window whose
    reset has passed (or is unknown with no hold time) says nothing. A window with `hold: false` never holds (it is shown, and
    guards a switch, but is not a quota the provider refuses at)."""
    if window.get("hold") is False:
        return None
    reset = _number(window.get("reset"))
    held = _number(window.get("hold_until"))
    if held and held > now:
        return held, str(window.get("hold_why") or "held by the watcher")
    if reset is None or reset <= now:
        return None
    kind = str(window.get("kind") or "window")
    status = str(window.get("status") or "").lower()
    percent = _number(window.get("percent"))
    stop = _number(window.get("stop_percent")) or 100.0
    if status in SPENT_STATUS:
        return reset, "%s: the provider says %s" % (kind, status)
    if percent is not None and percent >= stop:
        return reset, "%s window %.0f%% used (stops at %.0f%%)" % (kind, percent, stop)
    left, limit = _number(window.get("left")), _number(window.get("limit"))
    if left is not None and limit:
        floor = _number(window.get("floor_share")) or 0.0
        if left <= floor * limit:
            return reset, "%s: %d of %d %s left" % (kind, left, limit, window.get("unit") or "units")
    elif left is not None and left <= 0 and percent is None:
        return reset, "%s: nothing left" % kind
    return None


def paid_only(window, row=None):
    """True when this window measures MONEY, or a share of a paid or subscription budget, so a call that costs nothing does not move it.

    The window says so itself (`paid_only: true|false`, from the registry meter); else it is read off its unit: dollars (`unit: usd`), or a
    share used (`unit: percent`) of a budget with a dollar figure (`usd`), on an account that is billed (`billing` of the row is not
    `free`: on a free account a dollar window is the allowance of the free tier, and the rows it holds are the free ones). A window that
    counts requests or neurons is not read this way: a free row uses those up as well. `free_only` windows are the mirror and never paid-only."""
    if window.get("free_only"):
        return False
    said = window.get("paid_only")
    if isinstance(said, bool):
        return said
    if str((row or {}).get("billing") or "") == "free":
        return False
    unit = str(window.get("unit") or "")
    return unit == "usd" or (unit == "percent" and bool(_number(window.get("usd"))))


def spent(row, now=None):
    """`(until, why, free_only, paid_only)` while any window of the row is spent, else None. `until` is the LATEST end among the spent
    windows (the provider is back when the last of them resets); `free_only` is True only when every spent window concerns
    the free deployments alone (OpenRouter's `:free` band: a priced model draws on the credit instead); `paid_only` is True only when
    every spent window is money or a share of a paid budget (`paid_only`): the rows that cost nothing do not move it, so they stay.
    A reader that knows three fields reads the first three: both flags are False for a window that holds everything."""
    now = time.time() if now is None else now
    hits = [(w, window_spent(w, now)) for w in windows_of(row)]
    hits = [(w, hit) for w, hit in hits if hit]
    if not hits:
        return None
    until = max(hit[0] for _w, hit in hits)
    why = "; ".join(hit[1] for _w, hit in hits)
    return (until, why, all(bool(w.get("free_only")) for w, _hit in hits), all(paid_only(w, row) for w, _hit in hits))


def scope(hit):
    """`"free"`, `"paid"` or `"all"`: which rows a spent record (`spent`, `spent_all`, `quota_gate.spent_now`) holds out. `free`: the free deployments
    only (a `free_only` window); `paid`: the priced and included ones only (a `paid_only` window); `all`: every deployment of the account.
    A record of three fields (a hold, a 402, a pause) has no paid scope."""
    if not hit:
        return "all"
    if len(hit) > 2 and hit[2]:
        return "free"
    return "paid" if len(hit) > 3 and hit[3] else "all"


def holds(hit, free_route=False, free_row=False, marker=False, hold=False):
    """True when the spent record `hit` keeps one deployment out; the one rule of the gate (at call time) and of the planner (which models a lane may place).

    `free_route`: its id names the free band (`:free`); `free_row`: it costs nothing (a price of zero in both directions, the catalogue's `free`, or the vendor's
    own free marker); `marker`: the vendor says it is free; `hold`: `hit` is a hold on a key or a model after a 429, not a window.
      * a `free_only` window (scope `free`) holds the free rows only: a priced one draws on the credit;
      * a `paid_only` window (scope `paid`: money or a share of a paid budget) holds the priced and included rows only: a row that costs nothing does
        not move it, so it stays - the mirror of the free band;
      * any other window holds the whole account but the rows the vendor marks free (their calls do not move its meter); a hold holds them too.
    Rate limits are not here: they are holds, and a hold holds a free row as it holds any other."""
    kind = "all" if hold else scope(hit)
    if kind == "free":
        return bool(free_route or free_row)
    if kind == "paid":
        return not (free_route or free_row)
    return bool(free_route or hold or not marker)


def paced(row, now=None):
    """True when the row is held NOW and every window that holds it is a pace hold (`hold_kind` "pace": today's share of a longer window
    is used, the window itself still has room). False for a spent window, a refused balance, a reserve, or when the row holds nothing:
    one spent window beside a pace hold makes the account spent. Read off the field the watcher sets, never off `hold_why`."""
    now = time.time() if now is None else now
    held = [w for w in windows_of(row) if window_spent(w, now)]
    return bool(held) and all(w.get("hold_kind") == HOLD_PACE and (_number(w.get("hold_until")) or 0) > now for w in held)


def spent_all(now=None, rows=None):
    """{basket: (until, why, free_only, paid_only)} for every basket in the state that is spent now."""
    now = time.time() if now is None else now
    rows = load() if rows is None else rows
    out = {}
    for basket, row in rows.items():
        hit = spent(row, now)
        if hit:
            out[basket] = hit
    return out


def reading_age(row, now=None):
    """Seconds since the watcher read this row; None when it never did."""
    read = _number((row or {}).get("read_at"))
    return None if read is None else max(0.0, (time.time() if now is None else now) - read)


def is_monthly(window):
    """True only when the window DECLARES a month: a `period_days` (it decides, long or short), else a `kind` that says monthly.

    A window with neither (a `free band` that resets each day, a `day` window) is not monthly: reading a missing period as 30 days
    made a 1000-requests-a-day band "scarce"."""
    days = _number(window.get("period_days"))
    if days is not None:
        return days * 86400 >= MONTH_SECONDS
    return "month" in str(window.get("kind") or "").lower()


def is_scarce(row, threshold=None, now=None):
    """True when the row's allowance is a small monthly count of requests (a count under `threshold` whose period is long)."""
    limit = SCARCE_MONTHLY_REQUESTS if threshold is None else threshold
    now = time.time() if now is None else now
    for window in windows_of(row):
        if window.get("unit") != "requests":
            continue
        total, reset = _number(window.get("limit")), _number(window.get("reset"))
        if total and total <= limit and reset and reset - now > 0 and is_monthly(window):
            return True
    return False


def per_day(row):
    """Requests per day the orchestrator may spend through a counted window with a spread (`per_day`), else None."""
    for window in windows_of(row):
        if window.get("per_day") is not None:
            return int(window["per_day"])
    return None


def percent_windows(row):
    """The windows given as a share used: `[(kind, percent, stop_percent, reset, usd)]`."""
    return [(str(w.get("kind")), _number(w.get("percent")), _number(w.get("stop_percent")) or 100.0,
             _number(w.get("reset")), _number(w.get("usd")))
            for w in windows_of(row) if _number(w.get("percent")) is not None]


def purse_capacity(row, price_in, price_out, step_tokens=100000, out_tokens=1500, now=None):
    """Steps a day the dollar windows of a row still afford with a model priced `price_in`/`price_out` (USD per million
    tokens), or None when the row has no dollar window or the model has no price. Each window gives its remaining dollars
    spread over the days until its reset (a window of a day or less refills: its budget times 24/hours); the smallest wins."""
    now = time.time() if now is None else now
    per_step = float(price_in or 0) * step_tokens / 1e6 + float(price_out or 0) * out_tokens / 1e6
    if per_step <= 0:
        return None
    budgets = []
    for window in windows_of(row):
        usd, percent, reset = _number(window.get("usd")), _number(window.get("percent")), _number(window.get("reset"))
        if not usd or percent is None:
            continue
        stop = _number(window.get("stop_percent")) or 100.0
        left = usd * max(0.0, stop / 100.0 - percent / 100.0)
        hours = _number(window.get("hours"))
        if hours and hours <= 24.0:
            budgets.append(usd * 24.0 / hours)
        else:
            days = max(1.0, ((reset or now) - now) / 86400.0)
            budgets.append(left / days)
    return int(min(budgets) / per_step) if budgets else None


# The size of one room step, MEASURED: `quota-watch` publishes the p90 of the
# prompt tokens of the room lanes' successful calls (the spend log, the last STEP_WINDOW_HOURS) into `step-size.json`, and the planner's
# tokens-per-minute and purse rules ask `step_tokens`. The policy's `step_context_tokens` is an UPPER BOUND (what the condenser lets a
# step grow to), not the typical step: a bound of 100000 against a measured p90 of 53000 demoted a 250000 tokens/minute provider
# for "3 steps need 300000" that never came. Until a reading exists (or while it is stale or thin) the default stands.
STEP_FILE = store.store_path("step-size")
STEP_DEFAULT = 55000
STEP_MIN_CALLS = 50                    # fewer calls than this is not a distribution
STEP_FRESH = 3 * 86400.0               # a reading older than this describes another workload
STEP_WINDOW_HOURS = 48


def load_step_size(path=None):
    """The step-size file as a dict; `{}` when it is missing (no measurement) or not what it should be."""
    data = store.read_json(path or STEP_FILE, {})
    return data if isinstance(data, dict) else {}


def save_step_size(payload, path=None):
    """The one write of the measured step size (`quota-watch` publishes it, the planner reads it by `step_tokens`)."""
    store.write_json(path or STEP_FILE, payload)


def measured_step(path=None, now=None):
    """The measured p90 step (tokens) when the reading is fresh and rests on enough calls, else None."""
    now = time.time() if now is None else now
    data = load_step_size(path)
    p90, calls, written = _number(data.get("p90")), _number(data.get("calls")), _number(data.get("written"))
    if not p90 or p90 <= 0 or (calls or 0) < STEP_MIN_CALLS or written is None or now - written > STEP_FRESH:
        return None
    return int(-(-p90 // 1000) * 1000)                         # rounded up to a thousand: the figure is a bound, not a mean


CONDENSE_MIN_CALLS = 20                # the condense lane is a few hundred calls a day: a thinner reading is not a distribution


def measured_condense(path=None, now=None):
    """The measured p90 prompt size (tokens) of the calls asked of the `condense` lane (served or refused), from the same file as the step size; None when the
    reading is missing, stale or thin. `quota-watch` writes it under `condense` (a typed 4000 against real summaries
    of 7.8-11.1k tokens left the lane's chain full of 6k-window models that refused every one)."""
    now = time.time() if now is None else now
    data = load_step_size(path)
    row = data.get("condense") if isinstance(data.get("condense"), dict) else {}
    p90, calls, written = _number(row.get("p90")), _number(row.get("calls")), _number(data.get("written"))
    if not p90 or p90 <= 0 or (calls or 0) < CONDENSE_MIN_CALLS or written is None or now - written > STEP_FRESH:
        return None
    return int(p90)


def step_tokens(policy, path=None, now=None):
    """Tokens one room step carries, for the rules that size a step: the measured p90 (else STEP_DEFAULT), never above the policy's
    `step_context_tokens`. `step_context_pin: true` makes the policy's figure the answer as it stands (the owner's override)."""
    policy = policy if isinstance(policy, dict) else {}
    bound = _number(policy.get("step_context_tokens"))
    if bound and policy.get("step_context_pin"):
        return int(bound)
    value = measured_step(path, now) or STEP_DEFAULT
    return int(min(value, bound)) if bound else int(value)


def calendar_start(period, now, zone=None):
    """Epoch of the start of the current `day` (in the provider's `zone`, UTC by default: `day_window`) or UTC `month`
    (the counterpart of `calendar_reset`)."""
    import calendar
    stamp = time.gmtime(now)
    if period == "month":
        return float(calendar.timegm((stamp.tm_year, stamp.tm_mon, 1, 0, 0, 0)))
    return day_window.window_in(zone, now)[0]


def dig(data, path):
    """The value at a dotted path (`a.b.0.c`; a number indexes a list; `*` fans out over a list or the values of a dict and
    returns the list of what each gave). None when any step is missing."""
    cur = data
    parts = [p for p in str(path or "").split(".") if p != ""]
    for n, part in enumerate(parts):
        if part == "*":
            items = list(cur.values()) if isinstance(cur, dict) else cur if isinstance(cur, list) else None
            if items is None:
                return None
            rest = ".".join(parts[n + 1:])
            return [dig(item, rest) if rest else item for item in items]
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            try:
                cur = cur[int(part)]
            except IndexError:
                return None
        else:
            return None
    return cur


def total(value):
    """A number from a value or the sum of a list of values (None entries skipped); None when there is nothing to add."""
    if isinstance(value, list):
        parts = [_number(total(v)) for v in value]
        parts = [p for p in parts if p is not None]
        return sum(parts) if parts else None
    return _number(value)


def epoch_of(value, fmt=None):
    """A reset given as ISO text, epoch seconds or epoch milliseconds, as an epoch; None when it is none of them."""
    if value is None or value == "":
        return None
    number = _number(value)
    if number is not None:
        return number / 1000.0 if number > 1e11 else number
    text = str(value).strip().replace("Z", "+00:00")
    try:
        import datetime
        stamp = datetime.datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        return stamp.timestamp()
    except ValueError:
        return None


def calendar_reset(period, now, zone=None):
    """Epoch of the end of the current `day` (in `zone`, UTC by default) or UTC `month`."""
    import calendar
    stamp = time.gmtime(now)
    if period == "month":
        year, month = (stamp.tm_year + 1, 1) if stamp.tm_mon == 12 else (stamp.tm_year, stamp.tm_mon + 1)
        return float(calendar.timegm((year, month, 1, 0, 0, 0)))
    return day_window.window_in(zone, now)[1]


def add_month(epoch):
    """The same moment one calendar month later (the day is clamped to the month's length)."""
    import calendar
    stamp = time.gmtime(epoch)
    year, month = (stamp.tm_year + 1, 1) if stamp.tm_mon == 12 else (stamp.tm_year, stamp.tm_mon + 1)
    day = min(stamp.tm_mday, calendar.monthrange(year, month)[1])
    return float(calendar.timegm((year, month, day, stamp.tm_hour, stamp.tm_min, stamp.tm_sec)))


# A per-call CREDIT allowance: a provider that charges each call in credits of its
# own, refilled on a clock, and whose balance can be read. The registry describes it (`adapter.quota.credits`: unit, refill clock,
# cost per call by class, which model is which class) and how to read it (`adapter.quota.balance`); nothing here names a provider.
CREDITS_KIND = "credits"
CREDIT_RECHECK_HOURS = 6              # the refill clock is unknown: a spent balance is read again after this long at the latest


def credits_conf(quota):
    """`adapter.quota.credits` when it describes a usable per-call cost, else None."""
    conf = (quota or {}).get("credits") if isinstance(quota, dict) else None
    costs = conf.get("cost_per_call") if isinstance(conf, dict) else None
    if not isinstance(costs, dict) or not any((_number(v) or 0) > 0 for v in costs.values()):
        return None
    return conf


def cost_class(conf, model):
    """The cost class of `model` by the data in `conf["class_of"]`: `{class: [regex, ...]}` (dearest class first), else its `default`."""
    import re
    rules = (conf or {}).get("class_of") or {}
    name = str(model or "")
    costs = (conf or {}).get("cost_per_call") or {}
    for cls in sorted((c for c in rules if c != "default" and c in costs), key=lambda c: -(_number(costs.get(c)) or 0)):
        for pattern in rules.get(cls) or []:
            try:
                if re.search(pattern, name):
                    return cls
            except re.error:
                continue
    default = rules.get("default")
    return default if default in costs else (sorted(costs, key=lambda c: _number(costs[c]) or 0)[0] if costs else None)


def call_cost(conf, model):
    """Credits one call to `model` costs: its class's figure; the dearest figure when the class is unknown (under-counting is the mistake)."""
    costs = (conf or {}).get("cost_per_call") or {}
    value = _number(costs.get(cost_class(conf, model)))
    if value is None or value <= 0:
        value = max([_number(v) or 0 for v in costs.values()] or [0])
    return value


def cheapest_call(conf):
    """The smallest cost of one call, the balance under which no call is affordable; None without a conf."""
    values = [v for v in (_number(x) for x in ((conf or {}).get("cost_per_call") or {}).values()) if v and v > 0]
    return min(values) if values else None


def refill_bounds(conf, now):
    """`(previous, next)` refill instants (epoch) of the clock `conf["refill"]` names (`tz`, `at` as `HH:MM`), or `(None, None)` when
    the registry has no clock or its zone cannot be resolved - the reading then stands alone and RECHECK is the fallback."""
    refill = (conf or {}).get("refill")
    if not isinstance(refill, dict) or not day_window.zone_known(refill.get("tz")):
        return None, None
    return day_window.window_in(refill["tz"], now, refill.get("at"))      # the day that starts at the refill clock: DST-safe, one owner


def credits_window(window):
    """The credits window of a row's window list, else None."""
    return window if isinstance(window, dict) and window.get("kind") == CREDITS_KIND else None


def credits_back(row, since):
    """True when `row` carries a credits reading made after `since` that affords a call: the provider is back on the first such reading."""
    for window in windows_of(row):
        if credits_window(window) and (_number(window.get("read_at")) or 0) > since and window.get("hold_until") is None:
            cheapest, available = _number(window.get("cheapest")), _number(window.get("available"))
            if cheapest is not None and available is not None and available >= cheapest:
                return True
    return False


def credits_day_capacity(row, conf, model):
    """Calls a day a credit allowance affords `model`: the day's budget (credits) over the call's cost, else None without a reading."""
    for window in windows_of(row):
        budget = _number(window.get("day_budget")) if credits_window(window) else None
        cost = call_cost(conf, model)
        if budget is not None and cost:
            return int(budget // cost)
    return None


# What kind of allowance an ACCOUNT gives a model, learned from the provider's own answers (a model's price comes from
# its provider). Some providers state no price in their listing and tell the allowance kind only in a refusal (a quota metric named for the
# free tier). The registry says which text means which kind (`adapter.kinds`: {kind: regex}); `quota_gate` records what it saw per
# (key env var NAME, upstream model) here, and the planner reads it: a model with no stated price is free only while the account's kind says
# free. The same file, a `kinds` object beside `baskets`; `quota-watch` rewrites `baskets` and keeps `kinds` (`keep_kinds`).
KINDS = ("free", "paid")
KIND_BELIEVED = 90 * 86400.0           # a reading older than this is not believed: an account is upgraded, and a refusal is not repeated for ever


def _kinds_of(data):
    kinds = data.get("kinds") if isinstance(data, dict) else None
    return {str(k): v for k, v in kinds.items() if isinstance(v, dict)} if isinstance(kinds, dict) else {}


def load_kinds(path=None):
    """`{"KEY|model": {"kind", "at", "source"}}` from the state file; `{}` when it holds none."""
    return _kinds_of(store.read_json(path or FILE, {}))


def kind_of(kinds, key, model, now=None):
    """`free` | `paid` for this key and model when a reading under KIND_BELIEVED says so, else None. The exact model id first, then the
    last part of its path (a model is named with or without its vendor path)."""
    now = time.time() if now is None else now
    kinds = kinds or {}
    row = kinds.get("%s|%s" % (key, model))
    if row is None:
        tail = str(model or "").rsplit("/", 1)[-1]
        row = next((r for name, r in kinds.items()
                    if name.split("|", 1)[0] == key and name.split("|", 1)[-1].rsplit("/", 1)[-1] == tail), None)
    if not row or row.get("kind") not in KINDS or now - (_number(row.get("at")) or 0) >= KIND_BELIEVED:
        return None
    return row["kind"]


def record_kind(key, model, kind, source="", now=None, path=None):
    """Remember that `key`'s account gives `model` the allowance `kind`; True when the file changed. Read, edit, replace (atomic): the
    baskets and everything else in the file stay as they are. A repeat of the same reading is re-stamped at most once a day."""
    if kind not in KINDS or not key or not model:
        return False
    now = time.time() if now is None else now
    slot = "%s|%s" % (key, model)

    def _learn(data):
        data = data if isinstance(data, dict) else {}
        kinds = data.setdefault("kinds", {})
        row = kinds.get(slot)
        if isinstance(row, dict) and row.get("kind") == kind and now - (_number(row.get("at")) or 0) < 86400:
            return None
        kinds[slot] = {"kind": kind, "at": round(now, 1), "source": str(source)[:80]}
        return data

    try:
        return store.update_json(path or FILE, _learn, lambda: {"version": VERSION, "written": now, "baskets": {}}, wait=3.0)
    except OSError:                                            # noqa: BLE001 - the next refusal says it again
        return False


def _believed(kinds, now):
    return {name: row for name, row in kinds.items() if now - (_number(row.get("at")) or 0) < KIND_BELIEVED}


def keep_kinds(payload, path=None, now=None):
    """`payload` (a state about to be written) with the readings already on disk that are still believed carried over."""
    now = time.time() if now is None else now
    kept = _believed(load_kinds(path), now)
    if kept:
        payload["kinds"] = kept
    return payload


def kind_from_text(text, patterns):
    """The kind a refusal's text names by `patterns` ({kind: regex}, the registry's `adapter.kinds`), else None. Paid is asked first:
    a text that names both is a paying account that also quotes the free tier."""
    import re
    text = str(text or "")
    for kind in ("paid", "free"):
        pattern = (patterns or {}).get(kind)
        if pattern and re.search(pattern, text, re.I):
            return kind
    return None
