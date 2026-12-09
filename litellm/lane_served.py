# -*- coding: utf-8 -*-
"""Which model actually serves each lane, read from the spend log.

The planner orders a lane's chain by rating, but the head it writes is often not what answers: a head that times out, is
denied by a limit or hangs through the proxy hands every request to whatever the chain falls to. Measured in the spend log
on the gateway (successful calls grouped by lane, the model_group without `-fbN`, and served model, three days to
2026-10-18): one model served 77% of the `code` lane although the planner's heads for it were others, and a lane that is the
escalation of another can be served by the very model the first one failed on.

This module is the one place that reads the spend log for that figure. It has no side effects at import:

  * `sql(hours)`            the query (startTime is UTC, so the window is taken from `now() AT TIME ZONE 'UTC'`);
  * `parse(text)`           psql's `-A -F|` output as rows `(lane, model, ok, total)`;
  * `family(model)`         one key for one model: the same weights at two providers are one model (the provider path,
                            a serving tag and a precision tail are not part of it - `rating_match.canon` decides what
                            names a model, so the planner, the ratings and this agree);
  * `summarise(rows)`       per lane: successes, total calls, and per family its successes, share, attempts and the
                            deployment strings that served it, plus the dominant family;
  * `room_lanes(pol)`       the lanes a room runs on, from the lane roles (never a list kept here);
  * `serves(row)`           whether a lane counts as served by its dominant model: MIN_OK successes and MIN_SHARE of them - the one
                            definition, shared by the planner and by what the room ladder reads;
  * `fetch(hours)`          sql + psql, returning `summarise(...)`, or None when the log cannot be read - an unreadable
                            log is "no data", never "every lane is fine";
  * `compact`, `dominant_map`, `family_map`  the parts the dashboard and the room ladder need.
"""
import os
import subprocess
import sys

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "rating_match.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import lane_roles                                                  # noqa: E402  (which lanes a room runs on)
import rating_match                                                # noqa: E402  (what names a model)

DB = "litellm"

# When a lane counts as "served by model X": the lane had at least MIN_OK successful calls in the window and X answered at least MIN_SHARE of
# them. The one definition: the planner (`modelplan.served`) and the figure the room ladder reads (`serves` in the snapshot) both use it.
MIN_OK = 50
MIN_SHARE = 0.5


def family(model):
    """One key for one model across providers. Empty when there is no id.

    `nvidia_nim/nvidia/nemotron-3-super-120b-a12b` and `openrouter/nvidia/nemotron-3-super-120b-a12b:free` are the same
    weights and give the same key; a different release or size gives another."""
    text = rating_match.canon(model)
    parts = text.split("-")
    while len(parts) > 1 and rating_match.QUANT.match("-" + parts[-1]):
        parts.pop()                                  # a precision or packaging tail names how it is served, not what it is
    return rating_match.flat("-".join(parts))


def room_lanes(pol=None):
    """The lanes a room runs on: the roles whose call is a room-sized agent conversation (`lane_roles`, so a policy `roles:` entry moves a lane
    in or out), not a list kept here."""
    return lane_roles.lanes_where(pol, "steps", True)


def share_of(row, families):
    """The share of a lane's successful calls the models `families` (`family` keys) answered together."""
    models = (row or {}).get("models") or {}
    return round(sum(float((models.get(key) or {}).get("share") or 0.0) for key in set(families or ())), 4)


def serves(row, families=None):
    """True when a lane's summary counts as "served by its dominant model": enough successful calls and a big enough share of them. With `families`
    (the models of a lane whose rooms start on any link of a set, `room_start`): served by that SET - enough calls, and the set's models together
    answered `MIN_SHARE` of them; no one model of a spread lane is meant to carry half of it."""
    if families:
        return bool(row and int(row.get("ok") or 0) >= MIN_OK and share_of(row, families) >= MIN_SHARE)
    return bool(row and row.get("dominant") and int(row.get("ok") or 0) >= MIN_OK and float(row.get("dominant_share") or 0.0) >= MIN_SHARE)


def sql(hours, lanes=None):
    lanes = ",".join("'%s'" % str(lane).replace("'", "") for lane in (room_lanes() if lanes is None else lanes))
    return ("SELECT split_part(coalesce(nullif(model_group,''), model), '-fb', 1) AS lane, model, "
            "count(*) FILTER (WHERE status = 'success') AS ok, count(*) AS total "
            "FROM \"LiteLLM_SpendLogs\" "
            "WHERE \"startTime\" > (now() AT TIME ZONE 'UTC') - interval '%d hours' "
            "AND split_part(coalesce(nullif(model_group,''), model), '-fb', 1) IN (%s) "
            "GROUP BY 1, 2 ORDER BY 1, 3 DESC;" % (int(hours), lanes))


def parse(text):
    rows = []
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
            continue
        rows.append((parts[0], parts[1], int(parts[2]), int(parts[3])))
    return rows


def summarise(rows):
    """{lane: {"ok": n, "total": n, "models": {family: {...}}, "dominant": family, "dominant_share": 0..1}}."""
    lanes = {}
    for lane, model, ok, total in rows or []:
        if model == lane or model.startswith(lane + "-fb"):
            continue                                  # a refusal before any model was chosen names the group itself: it served nothing
        row = lanes.setdefault(lane, {"ok": 0, "total": 0, "models": {}})
        key = family(model) or str(model)
        entry = row["models"].setdefault(key, {"ok": 0, "attempts": 0, "ids": []})
        entry["ok"] += int(ok)
        entry["attempts"] += int(total)
        if model not in entry["ids"]:
            entry["ids"].append(model)
        row["ok"] += int(ok)
        row["total"] += int(total)
    for row in lanes.values():
        for entry in row["models"].values():
            entry["share"] = round(entry["ok"] / float(row["ok"]), 4) if row["ok"] else 0.0
        ranked = sorted(row["models"].items(), key=lambda kv: (-kv[1]["ok"], kv[0]))
        row["dominant"] = ranked[0][0] if ranked and ranked[0][1]["ok"] else ""
        row["dominant_share"] = ranked[0][1]["share"] if row["dominant"] else 0.0
    return lanes


def fetch(hours, runner=None, lanes=None):
    """`summarise` of the last `hours` hours of the spend log for `lanes` (default `room_lanes()`), or None when it cannot be read (not {}: a log
    that holds no row of a lane is a fact, one that cannot be read is not)."""
    command = ["su", "postgres", "-c", "psql -d %s -P pager=off -A -F'|' -t -c \"%s\""
               % (DB, sql(hours, lanes).replace('"', '\\"'))]
    try:
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=120)
    except Exception:                                             # noqa: BLE001 - no log is no data
        return None
    if getattr(result, "returncode", 1):
        return None
    return summarise(parse(getattr(result, "stdout", "")))


def compact(summary, top=3):
    """The part of a summary the dashboard and the room ladder need: per lane the successes, the dominant model and
    its share, and the `top` models with their successes, share and attempts."""
    out = {}
    for lane, row in (summary or {}).items():
        ranked = sorted((row.get("models") or {}).items(), key=lambda kv: (-kv[1]["ok"], kv[0]))
        out[lane] = {"ok": row.get("ok"), "total": row.get("total"), "dominant": row.get("dominant"),
                     "dominant_share": row.get("dominant_share"), "serves": serves(row),
                     "models": [{"model": k, "ok": v["ok"], "share": v["share"], "attempts": v["attempts"],
                                 "ids": v["ids"][:3]} for k, v in ranked[:top]]}
    return out


def dominant_map(summary):
    """{lane: dominant family} for the lanes that count as served by it (`serves`: enough calls, enough share): what the room ladder compares."""
    return {lane: row["dominant"] for lane, row in (summary or {}).items() if serves(row)}


def family_map(*summaries):
    """{deployment string: family} for every model any lane of the summaries was served by, so a consumer that holds only a model's name (a
    room's own per-model count) can say which family it is without the family rules."""
    return {model: key for summary in summaries for row in (summary or {}).values()
            for key, entry in (row.get("models") or {}).items() for model in entry.get("ids") or []}
