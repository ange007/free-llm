# -*- coding: utf-8 -*-
"""Is a provider's KEY the problem? The one place that decides it, from what the provider answered - never from its name.

Measured 2026-10-17: the OpenCode Go key expired (HTTP 401, code `api_key_expired`) and nobody was told: the gateway fell
back to other providers, `providers-state.json` kept the provider "working" with a few failures, and no notice was sent. The
replacement key then answered 403 "This API key can't call models" on every model - again a key problem, again silent.

What is here:

  * `classify(status, text)` - the code of a key refusal, or None. ONE table (`KEY_REFUSALS`) of patterns over the status and
    the provider's own words, and ONE list (`NOT_THE_KEY`) of refusals that look the same but are about a model, a tier or
    a plan (`FreeTierError`, "model not available on your plan"): those say the model is unusable, not that the key is bad.
  * `note_failure` / `note_success` - the episode of one provider in the `key-health` store (`key-health.json`): auth failures
    since the last success, and, once MIN_FAILS of them fall inside WINDOW_S with no success between, `since` - the start of
    the episode, which stays until a success or a key change ends it (a provider the planner has dropped gets no calls, so
    the window must not be what clears it). Each row remembers the fingerprint of the key it was learned under: a new key
    is a new row.
  * `invalid(row)` - the verdict `provider-state` publishes as the state `key_invalid`.
  * A provider that holds several keys (`key_slots`) has a row per key (`row_id`): its first key's row is filed under the basket as
    before, a second key's under `basket|NAME`. A success on one key ends only that key's episode; `provider-state` judges the provider by
    its first key and tells the owner once about any other key that is refused.

The gateway's quota gate calls `on_failure` / `on_success` from its failure and success hooks (the router fires them for every
attempt, including the ones a fallback then hides); `provider-state` reads the verdict, probes a flagged provider to learn when it
answers again, sends the one notice per episode and clears the row on a success or a key change.

Never a key, a token or a chat id is stored: the key is a 12-character md5 fingerprint, the error text is trimmed and masked.
"""
import hashlib
import os
import re
import time

try:
    import key_slots                                              # (the names of a provider's several keys; the library its importers put on the path)
except ImportError:                                               # pragma: no cover - a library older than them: one row per provider
    key_slots = None


WINDOW_S = 30 * 60        # auth failures count when they fall inside this window ...
MIN_FAILS = 3             # ... and there are at least this many of them with no success between
KEEP = 20                 # failure times kept per provider
TEXT_MAX = 160            # the error text kept for the card and the notice
EPISODE_TTL_S = float(os.environ.get("KEY_HEALTH_TTL_S", str(6 * 3600)))     # an episode nothing has refreshed for this long is dropped: real traffic re-tests the key
READ_EVERY = float(os.environ.get("KEY_HEALTH_READ_EVERY", "20"))      # seconds the in-process view of the store is reused

# The statuses a key refusal can come in. 401 is always about who is asking; 403 (and the odd 400) only when the words say the KEY.
KEY_STATUSES = (400, 401, 403)

# One table: (pattern over the refusal text, code). A 401 with no pattern matching is still `unauthorized`.
KEY_REFUSALS = (
    (re.compile(r"api[_ ]?key[_ ]?expired|key (has )?expired|expired (api )?key", re.I), "api_key_expired"),
    (re.compile(r"invalid[_ ]?api[_ ]?key|incorrect api key|api[_ ]?key[_ ]?invalid|api key not valid|invalid[_ ]?token|bad token", re.I),
     "invalid_api_key"),
    (re.compile(r"key (can'?t|cannot|can not|may not) (call|use|access) (any |the )?models?", re.I), "key_cannot_call_models"),
    (re.compile(r"(revoked|disabled|deactivated|suspended|banned|deleted).{0,30}\b(api[ _])?key\b|\b(api[ _])?key\b.{0,30}(revoked|disabled|deactivated|suspended|banned)", re.I),
     "key_revoked"),
    (re.compile(r"insufficient_quota.{0,200}\bkey\b|\bkey\b.{0,200}insufficient_quota", re.I | re.S), "insufficient_quota"),
    (re.compile(r"permission_error.{0,200}\b(api[ _])?(key|token)\b|\b(api[ _])?(key|token)\b.{0,200}permission_error", re.I | re.S),
     "permission_error"),
    (re.compile(r"authentication_error", re.I), "authentication_error"),     # the provider's own type; litellm's class name is not enough
)

# Refusals that are about ONE model, a tier, a plan or the gateway itself, never about the key. Checked FIRST, before the table.
NOT_THE_KEY = re.compile(
    r"FreeTierError|free[ _-]?tier|\btier\b|access to (the )?(this )?model|\bmodels?\b[^\n]{0,80}?(not (available|supported|allowed|enabled|found)|does not exist)"
    r"|not (available|supported) (on|for|in) (this|your) (plan|account|tier|region)|upgrade your plan|per-model|model[_ ]not[_ ]found"
    r"|proxy server token|Invalid proxy server|Virtual Key expected|the lane `", re.I)

_STATUS_IN_TEXT = re.compile(r"(?:error code|http|status(?: code)?)[: ]+(40[013])\b|\b(40[013])\b[ :-]", re.I)
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_\-]{24,}")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+|\bsk-\S+|\b(api[_-]?key|token)[=:]\s*\S+")


def status_of(status, text):
    """The HTTP status: `status` when it is a number, else one named in the text ("Error code: 401", "HTTP 403 - ..."), else None."""
    try:
        return int(status)
    except (TypeError, ValueError):
        found = _STATUS_IN_TEXT.search(str(text or ""))
        return int(found.group(1) or found.group(2)) if found else None


def trim(text, limit=TEXT_MAX):
    """The error text as one short line with anything key-shaped masked: safe for a file, a card and a notice."""
    flat = " ".join(str(text or "").split())
    return _LONG_TOKEN.sub("<masked>", _BEARER.sub("<masked>", flat))[:limit]


_MESSAGE = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')


def message_of(text):
    """The provider's own sentence from a JSON error body (`"message": "..."`), else the whole text: what the card and the notice say."""
    found = _MESSAGE.search(str(text or ""))
    return found.group(1) if found else str(text or "")


def classify(status, text):
    """The code of a KEY refusal (`api_key_expired`, `invalid_api_key`, `key_cannot_call_models`, `unauthorized`, ...), or None
    when the answer says nothing about the key. `status` is the HTTP status (None: read from the text)."""
    text = str(text or "")
    code = status_of(status, text)
    if code not in KEY_STATUSES or NOT_THE_KEY.search(text):
        return None
    for pattern, name in KEY_REFUSALS:
        if pattern.search(text):
            return name
    return "unauthorized" if code == 401 else None


def fingerprint(key):
    """12 hex of the md5 of a key value: enough to tell one key from the next, nothing to use it with. "" for no key."""
    key = str(key or "")
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:12] if key else ""


# ---------------------------------------------------------------- the episode of one provider (pure: the store is passed in)

def note_failure(store, basket, fp, code, text, now, decisive=False):
    """Count one auth failure of `basket` under key `fp`. A row learned under another key starts again. `decisive`: a direct probe
    with only this key counts as MIN_FAILS (nothing else could have caused it). Returns True when this failure opened the episode."""
    row = store.get(basket)
    if not isinstance(row, dict) or row.get("key") != fp:
        row = store[basket] = {"key": fp, "fails": []}
    fails = [t for t in row.get("fails") or [] if now - t <= WINDOW_S]
    fails = (fails + [now] * (MIN_FAILS if decisive else 1))[-KEEP:]
    row.update(fails=fails, code=code, error=trim(message_of(text)), last=now)
    if not row.get("since") and len(fails) >= MIN_FAILS:
        row["since"] = now
        return True
    return False


def note_success(store, basket):
    """A call of `basket` answered: the key works, the episode (and the count) is over. True when there was a row to drop."""
    return store.pop(basket, None) is not None


def expired(row, now):
    """Has an open episode gone EPISODE_TTL_S with nothing refreshing it (no refusal counted, no probe refused)? A provider whose
    probe cannot run (no endpoint, no model to ask with) would otherwise stay flagged for ever: dropping the row lets the planner
    route to it again, and a key that is still bad reopens the episode within MIN_FAILS calls."""
    return bool(invalid(row) and now - float(row.get("last") or row.get("since") or 0) > EPISODE_TTL_S)


def authenticated(status, text):
    """Did a refusal show the key was accepted? True for any HTTP refusal that is not about the key: a 429, a 5xx, a 402, a model
    that is not found, or a 400/403 that names a model, tier or plan. False for a key refusal and for no status at all."""
    code = status_of(status, text)
    if code is None or classify(code, text):
        return False
    return code not in KEY_STATUSES or bool(NOT_THE_KEY.search(str(text or "")))


def invalid(row):
    """Is this provider's key held invalid (an episode is open)?"""
    return bool(isinstance(row, dict) and row.get("since"))


def forget_changed(store, basket, fps):
    """Drop the row of `basket` when its key is none of the current fingerprints `fps` (the key was replaced). True when dropped."""
    row = store.get(basket)
    if isinstance(row, dict) and row.get("key") not in set(fps or ()):
        del store[basket]
        return True
    return False


def notice_text(name, row):
    """The one owner notice of an episode: which provider, what it said, what to do. No key, no id."""
    what = "%s: %s" % (row.get("code") or "unauthorized", row.get("error") or "no detail") if row.get("error") else (row.get("code") or "unauthorized")
    return "provider %s: its key is rejected (%s) - replace it on the providers page" % (name, what)


# ---------------------------------------------------------------- the store (the gateway process and provider-state share it)

def load():
    """`{basket: row}` from the store; {} when there is none."""
    import gateway_store
    data = gateway_store.read_json("key-health", {})
    return data.get("providers") if isinstance(data, dict) and isinstance(data.get("providers"), dict) else {}


def update(mutate):
    """Run `mutate(rows)` on the store's rows under its lock; written back when they changed. True when written."""
    def edit(data):
        rows = data.get("providers")
        if not isinstance(rows, dict):
            rows = data["providers"] = {}
        mutate(rows)
    import gateway_store
    return gateway_store.update_json("key-health", edit, {})


_view = {"at": 0.0, "rows": {}}


def _rows(now):
    if now - _view["at"] >= READ_EVERY:
        _view["at"], _view["rows"] = now, load()
    return _view["rows"]


def row_id(basket, name=None):
    """The store's name for the row of one key: the provider's basket for its first key (as it has always been), `basket|NAME` for a second
    (third, ...) key (`key_slots.slot_of`), so a key that works never ends the episode of one that is refused, and each is judged alone."""
    other = bool(name) and key_slots is not None and key_slots.slot_of(name)[1] > 1
    return "%s|%s" % (basket, name) if other else basket


def _call(kwargs):
    """`(row id, fingerprint)` of the upstream call an event describes (`row_id`: the key's NAME is found from its value in the environment),
    or (None, "") for one that names no provider or no key."""
    import provider_map
    params = (kwargs or {}).get("litellm_params") or {}
    basket = provider_map.basket_of_params(params)
    value = (kwargs or {}).get("api_key") or params.get("api_key")
    if not basket:
        return basket, fingerprint(value)
    fp = fingerprint(value)
    if fp not in _NAMES:                                          # by fingerprint: the value itself is never a key of anything kept
        _NAMES[fp] = key_slots.key_name(value, os.environ) if key_slots is not None else None
    return row_id(basket, _NAMES[fp]), fp


_NAMES = {}                           # key fingerprint -> the env var NAME holding it (None: none found)


def on_failure(kwargs, now=None):
    """The router's failure hook: classify the refusal; an auth one is counted under its provider and key."""
    now = time.time() if now is None else now
    error = (kwargs or {}).get("exception")
    text = "%s %s" % (error, getattr(error, "body", "") or "")
    code = classify(getattr(error, "status_code", None), text)
    if not code:
        return False
    basket, fp = _call(kwargs)
    if not basket or not fp:
        return False
    update(lambda rows: note_failure(rows, basket, fp, code, text, now))
    _view["at"] = 0.0
    return True


def on_success(kwargs, now=None):
    """The router's success hook: a provider with an open row (or a count) that answers is healthy again."""
    now = time.time() if now is None else now
    basket, fp = _call(kwargs)
    if not basket or basket not in _rows(now):
        return False
    update(lambda rows: note_success(rows, basket))
    _view["at"] = 0.0
    return True
