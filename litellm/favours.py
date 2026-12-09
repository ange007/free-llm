"""`favours` - the owner's word that a deployment leads some lanes for a fixed time.

A model with no public rating can enter a lane only by the slow route of our own tests; a person who has seen one do well can say so here:
"this deployment first in these lanes until that day". The planner (`modelplan.favour`) puts the live favours' deployments at the head of
their lanes, ahead of every rated model, when each passes the hard checks of the lane (context window, tool calls, a free price class, the
key, the deny list); a favour that fails one is reported and not placed. This is the one exception to "a secondary signal never outranks the
rating": it is not a signal, it is the owner's decision and it has an end date.

The store is `favours` (`gateway_store.STORES`, `favours.json`): `{"favours": [{name, lanes, rank, until, by, why, set_at}]}`, read and
written only through `gateway_store.read_json` / `update_json`, so it survives a restart and two writers never lose each other.

  name    the deployment, `<account>:<model>` - the public name the identity layer gives it (`identity.public_name`), else the catalogue's
          `<provider>:<id>`; stored lower case. The same name set twice is one favour: the later replaces the earlier.
  lanes   ["all"] or lane names.
  rank    smaller first among the live favours of a lane; equal ranks go in the order they were set (`set_at`).
  until   epoch seconds; at or after it the favour is ignored (and dropped by the next write).

Nothing here names a provider or a model. Level -1 for the planner: it imports no `modelplan`.
"""

import time

import gateway_store
import provider_map
import identity                                                  # gateway_store has put the shared libraries on the path

STORE = "favours"
ALL = "all"


class Refused(ValueError):
    """A favour that cannot be set: the sentence says why."""


def row_names(row, reg=None):
    """Every name a catalogue row answers to, lower case: the planner's `<provider>:<id>` and the identity layer's public name."""
    provider, model = str(row.get("provider") or ""), str(row.get("id") or "")
    names = {("%s:%s" % (provider, model)).lower()}
    reg = reg or provider_map.load().registry
    who = identity.of_row(reg, row)
    public = identity.public_name(who, model, reg) if who is not None else None
    if public:
        names.add(public)
    return names


def matches(name, row, reg=None):
    """True when catalogue row `row` is the deployment `name` names."""
    return str(name or "").strip().lower() in row_names(row, reg)


def canonical(name, rows, reg=None):
    """`(name to store, [matching rows])`: the public name of the first catalogue row `name` matches, else `name` as typed, lower case."""
    typed = str(name or "").strip().lower()
    found = [row for row in rows or () if matches(typed, row, reg)]
    if not found:
        return typed, []
    reg = reg or provider_map.load().registry
    who = identity.of_row(reg, found[0])
    public = identity.public_name(who, found[0].get("id"), reg) if who is not None else None
    return public or ("%s:%s" % (found[0].get("provider"), found[0].get("id"))).lower(), found


def _clean(raw):
    """A stored favour as a dict with the fields the planner reads, or None for one that is not usable (it is skipped, never raised on)."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip().lower()
    try:
        until, set_at, rank = float(raw.get("until")), float(raw.get("set_at") or 0), float(raw.get("rank") or 0)
    except (TypeError, ValueError):
        return None
    lanes = raw.get("lanes")
    lanes = [str(lanes)] if isinstance(lanes, str) else [str(lane) for lane in lanes or ()]
    if not name or not lanes:
        return None
    return {"name": name, "lanes": lanes, "rank": rank, "until": until, "by": str(raw.get("by") or ""), "why": str(raw.get("why") or ""),
            "set_at": set_at}


def stored(where=STORE):
    """Every favour in the store, expired ones included, in the order stored."""
    data = gateway_store.read_json(where, {}) or {}
    return [row for row in (_clean(raw) for raw in (data.get("favours") if isinstance(data, dict) else None) or ()) if row]


def live(now=None, where=STORE):
    """The favours that have not ended, in the owner's order: `rank`, then the time they were set, then the name."""
    now = time.time() if now is None else now
    return sorted((row for row in stored(where) if row["until"] > now), key=lambda row: (row["rank"], row["set_at"], row["name"]))


def covers(favour, lane):
    """True when the favour names `lane` or every lane."""
    return ALL in favour["lanes"] or lane in favour["lanes"]


def set_favour(name, until, why, lanes=(ALL,), rank=0, by="owner", now=None, where=STORE):
    """Store the favour, replacing the earlier one of the same name, and drop the favours that have ended. Returns the stored favour.
    Raises `Refused` for a name with no `<account>:<model>` shape, an `until` in the past, an empty reason or no lanes."""
    now = time.time() if now is None else now
    name = str(name or "").strip().lower()
    lanes = [ALL] if ALL in (lanes or ()) else sorted({str(lane).strip() for lane in lanes or () if str(lane).strip()})
    if identity.PUBLIC_SEP not in name or name.startswith(identity.PUBLIC_SEP) or name.endswith(identity.PUBLIC_SEP):
        raise Refused("a favour names one deployment as <provider>:<model id>, not %r" % name)
    if not str(why or "").strip():
        raise Refused("a favour carries the reason it was set")
    if not lanes:
        raise Refused("a favour names the lanes it leads, or `all`")
    if float(until) <= now:
        raise Refused("a favour must end in the future")
    mine = {"name": name, "lanes": lanes, "rank": rank, "until": int(until), "by": str(by or "owner"), "why": str(why).strip(), "set_at": round(now, 3)}

    def mutate(data):
        kept = [row for row in (_clean(raw) for raw in (data.get("favours") or ())) if row and row["name"] != name and row["until"] > now]
        data["favours"] = kept + [mine]
        return data
    gateway_store.update_json(where, mutate, default=lambda: {"favours": []})
    return mine


def remove(name, where=STORE):
    """Drop the favour of `name`; True when there was one."""
    name = str(name or "").strip().lower()
    found = []

    def mutate(data):
        rows = [row for row in (_clean(raw) for raw in (data.get("favours") or ())) if row]
        found.extend(row for row in rows if row["name"] == name)
        data["favours"] = [row for row in rows if row["name"] != name]
        return data
    gateway_store.update_json(where, mutate, default=lambda: {"favours": []})
    return bool(found)


def until_text(until):
    """`2026-11-10 12:00 UTC`."""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(until)))
