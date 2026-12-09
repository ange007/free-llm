# -*- coding: utf-8 -*-
"""The panel's limits rows and the lanes map, from the one quota state.

`model-usage-json` used to build three hand-written row blocks (the purse, the free band and balance, the neurons) from
three files named after three providers. Now one loop over `quota_state.load()` makes a row per window, whatever the
provider: a window given as a share used is a "purse" row, a dollar credit is a "balance", anything counted is an
"allowance". A provider added by one registry `adapter.quota` object appears here with no change.

Pure functions over plain dicts and a clock; stdlib only. Imported by `model-usage-json` and by its test.
"""
import re

FB_RE = re.compile(r"-fb\d+$")
DAY = 86400.0


def _number(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _window_row(basket, window, lane_on, now):
    """The limits row of one window of a basket's quota-state row."""
    kind = str(window.get("kind") or "window")
    unit = window.get("unit")
    percent, reset = _number(window.get("percent")), _number(window.get("reset"))
    status = window.get("status")
    extra = window.get("extra") if isinstance(window.get("extra"), dict) else {}
    if percent is not None:
        stop = _number(window.get("stop_percent")) or 100.0
        return {"lane": basket, "kind": "purse: %s" % kind, "percent": percent, "ceiling_percent": stop,
                "resets_at": reset, "lane_on": lane_on, "known": True, "status": status,
                "note": "stops at %.0f%% of the window" % stop}
    if unit == "usd":
        limit, used, left = _number(window.get("limit")), _number(window.get("used")), _number(window.get("left"))
        if left is None and limit is not None and used is not None:
            left = limit - used
        row = {"lane": basket, "kind": "balance", "value": left, "unit": "$",
               "spent_today": extra.get("daily_usd"), "floor": window.get("floor_usd", extra.get("floor_usd")),
               "lane_on": lane_on, "known": True}
        if extra.get("weekly_usd") is not None:
            row["spent_week"] = extra.get("weekly_usd")
        return row
    daily = reset is not None and 0 < reset - now <= DAY
    estimated = bool(window.get("estimated"))
    return {"lane": basket, "kind": "daily allowance" if daily else kind, "unit": unit,
            "limit": window.get("limit"), "used": window.get("used"), "left": window.get("left"),
            "resets_at": reset, "estimated": estimated, "lane_on": lane_on, "known": True,
            "note": "%s%s; %s" % (unit or "units", " a day" if daily else "",
                                  "estimated from our own spend log" if estimated else "read from the provider")}


def quota_rows(rows, paid, now):
    """`limits.rows` entries for every window of every basket in `rows` (`quota_state.load()`), then a "no reader" row for
    each lane of the policy's `paid:` map that has no quota row. A window whose reset has passed describes a window that
    is over, so it is not shown (the next reading replaces it)."""
    paid = paid or {}
    out = []
    for basket in sorted(rows or {}):
        lane_on = paid.get(basket, True)
        for window in (rows[basket].get("windows") or []):
            if not isinstance(window, dict):
                continue
            reset = _number(window.get("reset"))
            if reset is not None and reset <= now:
                continue
            out.append(_window_row(basket, window, lane_on, now))
    for lane, lane_on in paid.items():
        if any(row["lane"] == lane for row in out):
            continue
        out.append({"lane": lane, "kind": "no reader", "lane_on": lane_on, "known": False,
                    "note": "the snapshot has no source for this lane's limits yet"})
    return out


def purse_of(rows):
    """`{window kind: {"percent", "resets_at"}}` of the first basket that has windows given as a share used - the shape the
    dispatcher reads from `limits.purse`; {} when no basket has one."""
    for basket in sorted(rows or {}):
        found = {}
        for window in (rows[basket].get("windows") or []):
            if isinstance(window, dict) and _number(window.get("percent")) is not None:
                found[str(window.get("kind"))] = {"percent": _number(window.get("percent")), "resets_at": _number(window.get("reset"))}
        if found:
            return found
    return {}


def lanes_of(model_list, basket_of):
    """`{basket: {lane alias: links}}` from the router's `model_list`: `basket_of(litellm_params)` names the basket a
    deployment spends, the alias is the entry's `model_name` without a trailing `-fb<digits>`, and `links` is the number of
    deployments of that lane on that basket."""
    out = {}
    for entry in model_list or []:
        if not isinstance(entry, dict):
            continue
        basket = basket_of(entry.get("litellm_params") or {})
        alias = FB_RE.sub("", str(entry.get("model_name") or ""))
        if not basket or not alias:
            continue
        lane = out.setdefault(basket, {})
        lane[alias] = lane.get(alias, 0) + 1
    return out
