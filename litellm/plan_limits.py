# -*- coding: utf-8 -*-
"""What an account's plan lets each model do - ONE file, for every provider.

A row per (key env var NAME, upstream model): `limits` {unit: {window: value}} (unit `requests` | `tokens`, window `minute` | `day`)
as the provider's own 429 named them (`quota_gate.limits_from_429` writes them), and `usable` - False when the plan does not give the
model at all (a learned per-day limit of 0, or a call the plan refused), True when a call was answered. `model-plan` plans a model at its
learned capacity and never places an unusable one; `quota_gate` writes, a front end and the planner read. The file is carried out of this
host by `litellm-usage-push`. A model ONE account refuses while it answers others (`model_refusal`: a 402 "not included in your plan", a 400
"no provider supported") is `usable` False for REFUSED_HOLD (`refuse`), then offered again.

`plans[key]` names the plan a key's rows were learned under (a Copilot sku and its month): a different plan drops that key's rows, and a
row nobody has confirmed for RECHECK seconds is no longer believed - a plan changes, and a model refused once is asked again.

Pure rules over a dict (`load` / `save` are the only I/O); the key is only ever a NAME, never a secret.
"""
import json
import os
import re
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import model_throttle                                       # noqa: E402  (what a model's own 429s say it may be sent: the readings and the limit read from them)
import day_window                                              # noqa: E402  (the day a provider counts its allowance in)
import gateway_store as gs                                      # noqa: E402  (the one door to the file: read, lock, atomic write)

FILE = gs.store_path("model-limits")
RECHECK = 30 * 86400.0       # a monthly re-check: older rows are not believed
REFRESH = 86400.0            # an unchanged limit is re-stamped at most this often (a 429 storm must not rewrite the file)
KEYLESS = "-"                # the key name of a provider with no key variable (an account login)
PER_DAY_OF_PER_MINUTE = 1440


def load(path=None):
    """The store at `path`, or a fresh one when it is absent (a corrupt file is kept aside and said by the gateway store) or not what it should be."""
    data = gs.read_json(path or FILE, None)
    if isinstance(data, dict) and isinstance(data.get("models"), dict):
        data.setdefault("plans", {})
        return data
    return {"version": 1, "plans": {}, "models": {}}


def save(store, path=None):
    """Atomic; True when written. A refusal to write (read-only host) loses nothing that a next 429 or probe cannot say again.
    A caller that read first goes through `update`, which holds the file's lock across the read and this write."""
    try:
        gs.write_json(path or FILE, store)
        return True
    except Exception:                                           # noqa: BLE001
        return False


def update(mutate, path=None):
    """Read the store, let `mutate(store)` change it (it returns true when it did), and write it - all under the file's lock, so the
    proxy (a 429 teaches a limit), `model-plan` (a refusal verdict), the copilot probe and the tool probe never lose each other's
    rows. True when written; False when nothing changed or the file could not be locked or written."""
    path = path or FILE
    try:
        with gs.file_lock(path, 5.0):
            data = load(path)
            return bool(mutate(data)) and save(data, path)
    except OSError:
        return False


def _tail(model):
    return str(model or "").rsplit("/", 1)[-1]


def _find(store, key, model):
    """The stored row of `key` and `model`, believed or not. A model is named with or without its vendor path
    (`models/x`, `vendor/x`): the last part decides when the exact name is not there."""
    rows = store.get("models") or {}
    found = rows.get("%s|%s" % (key, model))
    if found is None:
        found = next((row for row in rows.values() if row.get("key") == key and _tail(row.get("model")) == _tail(model)), None)
    return found


def row_for(store, key, model, now):
    """The row of `key` and `model` that is still believed, else None."""
    found = _find(store, key, model)
    if found is None or now - float(found.get("at") or 0) >= RECHECK:
        return None
    return found


def capacity(row):
    """Requests per day the row's limits allow: the per-day figure, else the per-minute one over a day; None when it names neither."""
    requests = ((row or {}).get("limits") or {}).get("requests") or {}
    if requests.get("day") is not None:
        return int(requests["day"])
    if requests.get("minute") is not None:
        return int(requests["minute"]) * PER_DAY_OF_PER_MINUTE
    return None


def key_minute_limit(store, key, now):
    """The smallest per-minute request limit that at least two different models of `key` were refused at, else None: what a provider's own 429s said one key may
    send in a minute. A limit of the KEY shows up as the same figure on every model of it; one model's own figure (providers limit models separately) is
    seen on that model alone, and one model's figure is not the account's. Whether the figure is the key's at all is still `pool_limits`' question (its scope)."""
    models = {}
    for row in ((store or {}).get("models") or {}).values():
        if (row or {}).get("key") != key or now - float(row.get("at") or 0) >= RECHECK:
            continue
        value = ((row.get("limits") or {}).get("requests") or {}).get("minute")
        if value:
            models.setdefault(int(value), set()).add(_tail(row.get("model")))
    agreed = [value for value, names in models.items() if len(names) >= 2]
    return min(agreed) if agreed else None


def record_throttle(store, key, model, provider, in_flight, calls_60, now, load=None):
    """Remember what `model` was carrying when a 429 refused it - the calls in flight and the calls of the last 60 s - and re-read the limit from those readings,
    judged against `load`, what the model carried when its calls were sent (`call_meter.load`; `model_throttle`). True when the store changed.
    Creates the row, which says nothing else about the model."""
    row = store["models"].setdefault("%s|%s" % (key, model), {"key": key, "model": model})
    changed = model_throttle.add_sample(row, now, in_flight, calls_60, load)
    row.setdefault("at", round(now, 1))
    if provider:
        row["provider"] = provider
    return changed


def throttle_of(store, key, model, now):
    """The limit in force for `model` of `key`, `{"concurrency": n}` or `{"rpm": n}`, else {}: one the model's own 429s taught (`record_throttle`)."""
    return model_throttle.active(_find(store, key, model), now)


def unusable(row, now=None):
    """True when the row says the plan does not give the model: a learned per-day 0, or a refusal - a held one (`refused_until`) only
    until its hold ends, when the model is offered again and the next refusal holds it again."""
    if not row or row.get("usable") is not False:
        return False
    until = row.get("refused_until")
    return not until or (time.time() if now is None else now) < float(until)


# ONE MODEL REFUSED BY AN ACCOUNT THAT ANSWERS. Measured 2026-11-01: an account answered one model 200 and two others 402 "this model is
# not included in your free usage"; another answered one model 200 and another 400 "Model id : ... , has no provider supported". The
# refusal is about the model on this account, not about the account: the model leaves every lane (`usable` False on its row, the
# verdict the planner already reads) for REFUSED_HOLD and the account stays open. One reading of such an answer for every writer -
# the gateway's real calls (`quota_gate`), the direct probes (`model-probe`, `provider-state`) and the planner's head check - by the
# answer's code and words, never by who sent it. An answer that names the account (a balance, a budget, a key) is not this.
REFUSED_HOLD = 24 * 3600.0
MODEL_REFUSAL_CODES = (400, 402, 403, 404, 410)
MODEL_REFUSED_RE = re.compile(
    r"\bmodel\b(?![ _-]?groups?\b)[^\n]{0,120}?(?:\bnot (?:supported|available|included|enabled|allowed|served|found)\b|\bunavailable\b|"
    r"\bunsupported\b|\bdoes(?:n't| not) exist\b|\bno provider\b)"
    r"|\b(?:unknown|invalid|unsupported|no such)[ _-]model\b|\bmodel[ _-]not[ _-](?:supported|found|available)\b", re.I)
ACCOUNT_WORDS_RE = re.compile(
    r"insufficient|\bbalance\b|budget|out of credits?|credits? (?:are |is )?(?:exhausted|spent|depleted|used up)|exceeded your current quota|"
    r"payment[ _-]?method|invalid[ _-]?api[ _-]?key|incorrect api key|api[ _-]?key (?:is )?(?:invalid|expired|revoked|missing)|unauthori[sz]ed",
    re.I)
KEY_WORDS_RE = re.compile(r"invalid[ _-]?api[ _-]?key|incorrect api key|api[ _-]?key (?:is )?(?:invalid|expired|revoked|missing)|unauthori[sz]ed", re.I)
# An answer that says the MODEL is the paid one and offers a free one instead ("Paid Model - Credits Required ... switch to a free
# model") is about the model even when its JSON carries the account's balance (`"balance": 0`): that field is why the model is
# refused, not a verdict on the account's free models.
PAID_MODEL_RE = re.compile(r"\bpaid[ _-]model\b|\b(?:switch|change|try)(?: \w+)? to a free[ _-]model\b|\bnot a free[ _-]model\b|"
                           r"\bonly available to (?:accounts|users|customers)\b[^\n]{0,40}\b(?:balance|credits?)\b|\b(?:account|you) must have a (?:positive )?balance\b",
                           re.I)
# Measured 2026-11-05: one account answered a free model 200 on a $0 balance and another of its free models 402 "only available to accounts
# with a balance greater than $0" (`reject_no_credit`): the words name the balance, but the answer is about that model - the account is open.
GONE_SUBJECT_RE =re.compile(r"\b(?:model(?![ _-]?groups?\b)|function|deployment)\b", re.I)     # what a 404 must name: not a page of a wrong address
STATUS_RE = re.compile(r"(?:error[ _]?code|status[ _]?code|status|http)\W{0,4}(\d{3})\b", re.I)
NOT_REFUSALS = (401, 408, 429)          # a status that says something else, whatever the words
# A RUNTIME WITH NO MEMORY FOR THE MODEL. Measured 2026-11-02..09: a local runtime's memory guard answered every call of one model "loading
# <model> at num_ctx 8192 needs about 4645 MB ...; the host has 3919 MB available" (49 of 49 failed, a 500 by the time LiteLLM raised it), and the
# model stayed a link of four lanes. Its own answer says it cannot load the model now: the model is out of every lane for MEMORY_HOLD (memory
# frees, so the hold is short), then asked again. Any status but 401/408/429; the words of the guard or of the runtime itself.
MEMORY_HOLD = 1800.0
MEMORY_REFUSED_RE = re.compile(
    r"needs about [\d,.]+\s*[MG]i?B\b[^\n]{0,200}?\bavailable\b|requires more system memory|"
    r"not enough (?:free |system )?memory (?:to load|for)|insufficient (?:system )?memory (?:to load|for)", re.I)


def memory_refusal(text):
    """True when an answer's words say the runtime has no memory to load the model now (MEMORY_REFUSED_RE)."""
    return bool(MEMORY_REFUSED_RE.search(str(text or "")))


def model_refusal(code, text):
    """The answer's words, cut short, when it says this account does not serve this ONE model, else "": a 404 or 410 that names a
    model (a bare "page not found" is a wrong address, not a model), or a 400, 402 or 403 whose words say the model is not supported,
    not included, unavailable, has no provider or does not exist - and no word of the account (a balance, a budget, a key); or a runtime that
    says it has no memory to load the model (`memory_refusal`, held for MEMORY_HOLD only). `code` is
    the HTTP status when the caller has it, else it is read from the text."""
    text = str(text or "")
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    if code not in NOT_REFUSALS and memory_refusal(text):
        words = " ".join(text.split())[:160]
        return "the runtime cannot load the model: %s" % words
    if code not in MODEL_REFUSAL_CODES and code not in NOT_REFUSALS:
        code = next((int(c) for c in STATUS_RE.findall(text) if int(c) in MODEL_REFUSAL_CODES), None)
    if code not in MODEL_REFUSAL_CODES:
        return ""
    paid_model = code == 402 and PAID_MODEL_RE.search(text) and not KEY_WORDS_RE.search(text)
    if ACCOUNT_WORDS_RE.search(text) and not paid_model:
        return ""
    if paid_model or MODEL_REFUSED_RE.search(text) or (code in (404, 410) and GONE_SUBJECT_RE.search(text)):
        words = " ".join(text.split())[:160]
        return words if words.upper().startswith("HTTP %d" % code) else "HTTP %d %s" % (code, words)
    return ""


def refuse(store, key, model, provider, why, now, hold=REFUSED_HOLD):
    """Remember that the account behind `key` refused `model` (`model_refusal`'s words in `why`), held for `hold` seconds; True when
    the store changed. A refusal on file whose hold has not ended is left as it is: a burst of refused calls writes once."""
    row = store["models"].setdefault("%s|%s" % (key, model), {"key": key, "model": model})
    if unusable(row, now):
        return False                                        # held already, or refused without a hold (a learned 0, a plan verdict)
    if memory_refusal(why):
        hold = min(hold, MEMORY_HOLD)                       # memory frees: the model is asked again soon, whoever filed the refusal
    row.update(usable=False, at=round(now, 1), refused_until=round(now + hold, 1), refused_why=str(why)[:200])
    if provider:
        row["provider"] = provider
    return True


def _zero_a_day(limits):
    return any((window or {}).get("day") == 0 for window in (limits or {}).values())


def record(store, key, model, provider, limits, now):
    """Remember what a 429 named for (`key`, `model`); True when the store changed. A per-day limit of 0 makes the model unusable on
    this plan; a positive one on a model that was unusable gives it back."""
    name = "%s|%s" % (key, model)
    row = store["models"].setdefault(name, {"key": key, "model": model})
    if now - float(row.get("at") or now) >= RECHECK:        # not believed any more: a plan may have changed, so start again
        row = store["models"][name] = {"key": key, "model": model}
    before = json.dumps(row, sort_keys=True)
    merged = row.setdefault("limits", {})
    for unit, windows in limits.items():
        merged.setdefault(unit, {}).update(windows)
    if provider:
        row["provider"] = provider
    if _zero_a_day(merged):
        row["usable"] = False
    elif row.get("usable") is False:
        row.pop("usable")
    changed = json.dumps(row, sort_keys=True) != before
    if changed or now - float(row.get("at") or 0) >= REFRESH:
        row["at"] = round(now, 1)
        changed = True
    return changed


def verdict(store, key, model, usable, now, provider=None):
    """Remember that a call to `model` was answered (`usable` True) or refused by the plan (False)."""
    row = store["models"].setdefault("%s|%s" % (key, model), {"key": key, "model": model})
    row.update(usable=bool(usable), at=round(now, 1))
    if provider:
        row["provider"] = provider


# What a model can do besides answer: the same rows carry `tools` (True | False) and `tools_at`, the verdict of ONE tool-call
# probe (`capability_carry`). It is believed for RECHECK like every other row, and a plan change drops it with the rest (`plan`).
PROBES_PER_DAY = 5           # tool-call probes one provider is asked per day of its own (`day_window`)
PROBE_HOLD = 3600.0          # a provider that answered a probe with a 429 is not asked again for this long


def tools_verdict(store, key, model, ok, now, provider=None):
    """Remember what one tool-call probe of `model` showed: a tool call came back (`ok` True) or it did not (False)."""
    row = store["models"].setdefault("%s|%s" % (key, model), {"key": key, "model": model})
    row.update(tools=bool(ok), tools_at=round(now, 1))
    row.setdefault("at", round(now, 1))
    if provider:
        row["provider"] = provider


def tools_of(store, key, model, now):
    """True / False when a probe showed it less than RECHECK ago, else None (never asked, or asked too long ago). The EXACT model id:
    a probe answers for the id it asked, and `vendor-a/x` is not `vendor-b/x` (the last-part rule of `row_for` is for 429 bodies)."""
    row = (store.get("models") or {}).get("%s|%s" % (key, model))
    if row is None or row.get("tools") is None or now - float(row.get("tools_at") or 0) >= RECHECK:
        return None
    return bool(row["tools"])


def probes_left(store, provider, now, limit=PROBES_PER_DAY):
    """How many probes `provider` may still be asked today (in its own day: `day_window`)."""
    row = (store.get("probes") or {}).get(provider) or {}
    return max(0, limit - (int(row.get("n") or 0) if row.get("day") == day_window.day_key(provider, now) else 0))


def probe_spent(store, provider, now):
    """Count one probe against today's budget of `provider`."""
    row = store.setdefault("probes", {}).setdefault(provider, {})
    today = day_window.day_key(provider, now)
    if row.get("day") != today:
        row["day"], row["n"] = today, 0
    row["n"] = int(row.get("n") or 0) + 1


def probes_hold(store, provider, now):
    """A 429 answered the probe: leave `provider` alone for PROBE_HOLD. Nothing else is recorded, and the probe is not counted."""
    store.setdefault("probes", {}).setdefault(provider, {})["hold_until"] = round(now + PROBE_HOLD, 1)


def probes_held(store, provider, now):
    return float(((store.get("probes") or {}).get(provider) or {}).get("hold_until") or 0) > now


def plan(store, key, name, period=None):
    """`store["plans"][key]` for the plan `name` in `period`; a different plan or period drops every row of `key` first (nothing learned
    under the old one holds) and starts a fresh probe count."""
    state = store["plans"].get(key)
    if not state or state.get("plan") != name or state.get("period") != period:
        store["models"] = {k: row for k, row in store["models"].items() if row.get("key") != key}
        state = store["plans"][key] = {"plan": name, "period": period, "probes": 0}
    return state


# A local runtime can refuse a model with nothing wrong in the model: the machine has not the memory to load it (or to load it at the window the
# gateway asks). The runtime's own answer is an error the router counts as a broken endpoint, and the log shows a model that has not answered once.
# `served` turns that evidence into the verdict the plan gives a model it will not serve (`usable` False), but a held one: memory comes back,
# so the verdict lasts REFUSAL_HOLD, and after it the model is placed again until it has failed MORE than it had when it was refused.
REFUSAL_HOLD = 3600.0        # a refused local model is not placed for this long, then asked again
REFUSAL_MIN = 5              # failures with no answer at all that count as evidence


def served(store, key, model, provider, ok, broken, now, why="", hold=REFUSAL_HOLD, minimum=REFUSAL_MIN):
    """Decide from the log's own counts whether `model` is being served: `ok` answers and `broken` endpoint failures in the log's window.
    Returns (refused, changed): `refused` True while the model must not be placed; `changed` True when the store was edited. A model
    that has answered, or failed fewer than `minimum` times, is served (a verdict this function wrote is lifted). Pure over the dict."""
    name = "%s|%s" % (key, model)
    row = (store.get("models") or {}).get(name)

    def lift(found):
        if found.get("usable") is False and not found.get("limits"):
            found.pop("usable")
    if ok or broken < minimum:
        if row is None or not any(k.startswith("refused_") for k in row):
            return False, False
        for k in [k for k in row if k.startswith("refused_")]:
            row.pop(k)
        lift(row)
        return False, True
    row = store["models"].setdefault(name, {"key": key, "model": model})
    if now < float(row.get("refused_until") or 0):
        return True, False
    if "refused_broken" in row and broken <= int(row["refused_broken"]):
        # the hold is over and nothing new has failed since: place it again, and let the next failures speak
        changed = row.pop("refused_until", None) is not None or row.get("usable") is False
        lift(row)
        return False, changed
    row.update(usable=False, at=round(now, 1), refused_until=round(now + hold, 1), refused_broken=int(broken), refused_why=str(why)[:200])
    if provider:
        row["provider"] = provider
    return True, True
