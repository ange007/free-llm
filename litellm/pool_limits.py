# -*- coding: utf-8 -*-
"""What an account and a model may be sent: ONE reading of the registry, the policy and the learned limits, for the gateway's counter.

`call_meter` counts the calls on a key; this module says what the key is held to. Three places say it, and the smallest figure stands:

  * the registry: an entry's `limits.rpm` when its `limits.rpm_scope` says `key` (the provider documents the limit per API key: one key, every
    model, every lane). An entry with no scope is not read - a figure the provider counts per model (`rpm_scope: model`) would hold a whole
    account to what one model may be sent;
  * the policy (`providers.yaml`): `provider_rpm` of the account's basket, the figure the planner reads as "what the account may send" - but only for a
    provider the operator has declared key-scoped (`key_scoped_providers`, the mirror of `per_model_providers`) or whose registry entry says so. A
    `provider_rpm` alone is planning data (it divides the by-name groups' share) and holds nothing: nobody said whether the provider counts it per key or
    per model, and holding a whole account to a per-model figure would cap every lane of it;
  * what the provider's own 429s said (`plan_limits.key_minute_limit`): a per-minute request limit the provider refused at on at least two models of the key (one model's own figure is not the account's), under the same scope rule.

The scope decides first, and the operator outranks the registry: `per_model_providers` -> `model`; else `key_scoped_providers` -> `key`; else the
registry's `rpm_scope`; else unknown, and a provider of unknown scope is not capped from a figure nobody said was the account's. Nothing here names a provider; a new provider with `rpm_scope: key` and `rpm` in its registry entry is capped with no code change.

A model's own limit is the other thing this module hands the counter (`throttle`, `caps(..., model=)`): the concurrency or calls-a-minute limit its own 429s
taught, read from the learned-limits store (`plan_limits.throttle_of`) and in force until LAPSE seconds after its last 429. It is data of one (key, model)
row and names no model here.

A model's DAY is the third (`day_cap`): the per-day request limit its own 429s named (`plan_limits`, `limits.requests.day` of its row), counted in its
provider's day (`day_window`) and, when it used its whole day lately (`call_meter.scarce`), paced over it by the counter (`call_meter.day_next`); held at
the limit in any case. The policy's `day_pace:` block says how:

    day_pace:
      mode: on        # on (default): the day's calls are spread over the day | off: only the limit holds (a model is held once its day is used)
      burst: 0.1      # the share of the day's limit that may go at once (at least one call)

An unquoted `on` / `off` (YAML reads them as booleans) means what it says; a word it does not know is `off`.

Read at most every READ_EVERY seconds (the files are small, the proxy asks per request). Fails open: a file that cannot be read gives no cap.
"""
import math
import os
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import provider_map                                                # noqa: E402
import gateway_store                                               # noqa: E402
import day_window                                                  # noqa: E402  (the day a provider counts its allowance in)
try:
    import key_slots                                              # noqa: E402  (the names of a provider's several keys)
except ImportError:                                               # pragma: no cover - a library older than them: one key each
    key_slots = None
try:
    import model_throttle                                         # noqa: E402  (what a model's own 429s say it may be sent)
    import plan_limits                                            # noqa: E402  (the learned limits: no module, nothing learned)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    plan_limits = None

READ_EVERY = float(os.environ.get("QUOTA_GATE_READ_EVERY", "20"))
POLICY_FILE = os.environ.get("LITELLM_POLICY") or os.path.join(os.environ.get("QUOTA_GATE_DIR", "/etc/litellm"), "providers.yaml")
HOLDS_FILE = os.environ.get("QUOTA_GATE_HOLDS_FILE", "/run/litellm/holds.json")   # where the proxy publishes what the counter knows

_CACHE = {"policy": (-1e18, None), "learned": (-1e18, None)}


def reset():
    """Forget what was read (a test that rewrites a file in place)."""
    _CACHE.update(policy=(-1e18, None), learned=(-1e18, None))


def _cached(name, now, read):
    at, value = _CACHE[name]
    if value is None or not 0 <= now - at < READ_EVERY:
        try:
            value = read()
        except Exception:                                         # noqa: BLE001 - no reading, no cap
            value = {}
        _CACHE[name] = (now, value)
    return value


def _read_policy():
    import yaml
    with open(POLICY_FILE, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else {}


def policy(now=None):
    """The parsed `providers.yaml` ({} when it cannot be read), reused for READ_EVERY seconds."""
    return _cached("policy", time.time() if now is None else now, _read_policy)


def learned(now=None):
    """The learned-limits store (`plan_limits`; {} without it), reused for READ_EVERY seconds."""
    return _cached("learned", time.time() if now is None else now,
                   lambda: (plan_limits.load() if plan_limits is not None else {}))


def keys_of(key):
    """`key`, then the other keys of its provider this process's environment holds (`key_slots.key_slots` of its first name): whose learned
    rows stand for `key` while it has none of its own. A limit the provider counts per key is the same figure on each key, so a second key
    is paced and held from the first one's readings instead of learning them again from its own 429s; each key's calls are still counted
    on its own (`call_meter`). One key: `(key,)`."""
    if not key or key == "-" or key_slots is None:
        return (key,)
    first, _slot = key_slots.slot_of(key)
    return (key,) + tuple(name for name in key_slots.key_slots(first) if name != key and os.environ.get(name))


def learned_row(key, model, now):
    """The believed learned row of (`key`, `model`), else of the first other key of its provider (`keys_of`) that has one, else None."""
    store = learned(now)
    for name in keys_of(key):
        row = plan_limits.row_for(store, name, model, now)
        if row is not None:
            return row
    return None


def figure(value):
    """A per-minute figure as a positive int; absent, 0 or not a number is no figure."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def scope(basket, pol=None):
    """`key` when the account's per-minute limit is one budget for all its models (the operator's `key_scoped_providers`, or the registry's `rpm_scope`),
    `model` when the provider counts it per model, None when nobody said - and then nothing is held. See the module text for the order."""
    pol = policy() if pol is None else pol
    names = provider_map.names_of(basket)
    if names & {str(name) for name in (pol.get("per_model_providers") or ())}:
        return "model"
    if names & {str(name) for name in (pol.get("key_scoped_providers") or ())}:
        return "key"
    said = ((provider_map.entry_of(basket) or {}).get("limits") or {}).get("rpm_scope")
    return said if said in ("key", "model") else None


def account_rpm(basket, key, now=None, pol=None):
    """`(calls a minute, why)` the account `key` of `basket` is held to, or `(None, "")`. The smallest of the figures the scope allows."""
    now = time.time() if now is None else now
    pol = policy(now) if pol is None else pol
    if scope(basket, pol) != "key":
        return None, ""
    found = []
    entry = (provider_map.entry_of(basket) or {}).get("limits") or {}
    if entry.get("rpm_scope") == "key" and figure(entry.get("rpm")):
        found.append((figure(entry["rpm"]), "registry limits.rpm, a limit per key"))
    rows = pol.get("provider_rpm") or {}
    for name in sorted(provider_map.names_of(basket)):
        if figure(rows.get(name)):
            found.append((figure(rows[name]), "providers.yaml provider_rpm"))
            break
    if plan_limits is not None:
        value = next((v for v in (plan_limits.key_minute_limit(learned(now), name, now) for name in keys_of(key)) if v), None)
        if value:
            found.append((value, "what the provider's own 429s said"))
    if not found:
        return None, ""
    limit, source = min(found)
    return limit, "account limit of %d a minute (%s)" % (limit, source)


def throttle(key, model, now=None):
    """`{"concurrency": n}` or `{"rpm": n}` the model's own 429s taught for (`key`, `model`) and that is still in force, else {}. Learned data only."""
    if plan_limits is None or not key or key == "-" or not model:
        return {}
    now = time.time() if now is None else now
    return next((found for found in (plan_limits.throttle_of(learned(now), name, model, now) for name in keys_of(key)) if found), {})


DAY_PACE_MODES = ("on", "off")
DAY_PACE_DEFAULT = {"mode": "on", "burst": 0.1}


def day_pace(pol=None):
    """`{"mode", "burst"}` of the policy's `day_pace:` block (absent: the defaults); `day_pace: off` alone is mode off."""
    pol = policy() if pol is None else pol
    block = pol.get("day_pace") if isinstance(pol, dict) else None
    if not isinstance(block, dict):
        block = {} if block is None else {"mode": block}
    mode = block.get("mode", DAY_PACE_DEFAULT["mode"])
    if isinstance(mode, bool):                                    # YAML reads an unquoted on / off as a boolean
        mode = "on" if mode else "off"
    mode = mode.strip().lower() if isinstance(mode, str) and mode.strip().lower() in DAY_PACE_MODES else "off"
    burst = block.get("burst", DAY_PACE_DEFAULT["burst"])
    burst = float(burst) if isinstance(burst, (int, float)) and not isinstance(burst, bool) and 0 <= burst <= 1 else DAY_PACE_DEFAULT["burst"]
    return {"mode": mode, "burst": burst}


def day_cap(key, basket, model, now=None):
    """`{"limit", "start", "end", "pace", "burst"}` of the day (`key`, `model`) is counted in: the per-day request limit its 429s named (a believed row of
    the learned-limits store, a positive figure), the provider's day, and how the counter paces it (`day_pace`); None when no such limit is learned."""
    if plan_limits is None or not key or key == "-" or not model:
        return None
    now = time.time() if now is None else now
    row = learned_row(key, model, now)                            # a second key is paced by its first key's day until its own 429s say otherwise
    limit = (((row or {}).get("limits") or {}).get("requests") or {}).get("day")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0 or plan_limits.unusable(row, now):
        return None
    if day_window._rolling_hours(day_window.zone_of(basket)):
        return None                                               # a rolling window has no day to count in: it moves with every call
    start, end = day_window.day_window(basket, now)
    settings = day_pace(policy(now))
    return {"limit": limit, "start": start, "end": end, "pace": settings["mode"] == "on",
            "burst": max(1, int(math.ceil(limit * settings["burst"])))}


def forget_learned():
    """Read the learned-limits store again at the next question (the proxy has just written to it)."""
    _CACHE["learned"] = (-1e18, None)


def caps(key, basket, now=None, model=None):
    """The limits the counter holds a call on `key` (and, with `model`, on that model of it) to: `account_rpm` and `account_why` for the account,
    `rpm` or `concurrency` and `model_why` for a model that has taught the gateway its own limit; empty when none applies."""
    now = time.time() if now is None else now
    out = {}
    limit, why = account_rpm(basket, key, now) if basket and key and key != "-" else (None, "")
    if limit:
        out.update(account_rpm=limit, account_why=why)
    taught = throttle(key, model, now)
    if taught:
        out.update(taught, model_why=model_throttle.describe(_throttle_row(key, model, now)))
    day = day_cap(key, basket, model, now) if model else None
    if day:
        out["day"] = day
    return out


def _throttle_row(key, model, now):
    for name in keys_of(key):
        row = plan_limits.row_for(learned(now), name, model, now) or {}
        if row.get("throttle"):
            return row["throttle"]
    return {}


def published(path=None):
    """`{key: {"limit", "calls", "peak", "held", "since"}}` the proxy last published (the `meter` of its holds file); {} when it has not."""
    data = gateway_store.read_json(path or HOLDS_FILE, None)
    meter = data.get("meter") if isinstance(data, dict) else None
    return meter if isinstance(meter, dict) else {}
