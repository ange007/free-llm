# -*- coding: utf-8 -*-
"""A provider whose daily allowance is known to be spent is not asked until its clock resets.

Measured on the gateway 2026-10-04: the OpenRouter `:free` band was spent (0 of 1000 left, reset at 00:00 UTC)
and the gateway still sent 2831 requests there in 30 minutes, each answered with a 429 - a round-trip per
request for an answer the account's own reading had already given.

This is a `CustomLogger.async_filter_deployments` hook: the router asks it for the candidate list of the
requested group and it returns the list without the deployments of every provider that is spent. A request
therefore never opens a spent provider; the router moves to the next link at once.

A provider is spent when, and only until its own reset:
  * any basket with a spent window in `quota-state.json` (the one file `quota-watch` writes from every provider's
    `adapter.quota`; `quota_state.spent_all`): the provider's own status says so, the used share reached the
    window's stop, what is left is down to its floor, or the watcher derived a hold. Out until the window's own
    reset. A window marked `free_only` (OpenRouter's `:free` band) takes out the free deployments only: a priced
    model draws on the credit balance instead.
    A window measured in money, or in a share of a paid or subscription budget (`quota_state.paid_only`: `unit: usd`, or `percent` of a budget with a dollar
    figure on a billed account, or the registry meter saying `paid_only`), takes out the priced and included deployments only - the mirror of `free_only`:
    a deployment that costs nothing (the vendor's own free row `model_info.free`, its free marker, a `:free` id) does not move it. Rate limits and holds (a key or a model
    after a 429) still hold the free deployments: only the money window exempts them.
  * a provider in `providers.yaml` `paused:` with a `retry_after` date (a Mistral quota 402, the OpenRouter
    band): out until that date starts in the provider's own day (`day_window`), the moment `model-plan` itself stops treating it as paused.
    A pause that says `free_only: true` takes out the free deployments of its provider only.

  * a provider whose `providers-state.json` row is failing with HTTP 402 - a spent allowance (a Mistral
    month), not a ban: out until its
    return time (`quota_402`), unless `quota-replan` has since seen it answer. Only a 402 that is still there
    after the return time is permanent (`permanent` in quota-replan.json); `model-plan` reads the same facts.
    A 402 whose words say ONE model is outside the plan ("this model is not included in your free usage") is not this: see below.
  * a MODEL its account refuses while the account answers others (`plan_limits.model_refusal`, by the answer's code and words: a 402
    "not included in your plan", a 400 "has no provider supported", a 404; measured 2026-11-01 on two accounts): out of every lane for
    `plan_limits.REFUSED_HOLD` (a hold with its reason, `hold_refused`), and refused on its row of the learned-limits store
    (`plan_limits.refuse`, which the planner reads), so the next plan leaves it out. The account stays in the candidate lists.
  * a free day band, learned from the 429 itself: a body with the words its account's registry entry gives (`spent_words` of its free-only meter) says the band is spent now,
    whatever the quota state (refreshed every few minutes) still claims; out until the reset header, or the next
    the end of the provider's day. Held in memory only - a restart forgets it, which fails open.

  * a MODEL after any 429 from it, whatever the provider (NIM: measured 2026-10-04, `glm-5.3` failed 43 of 48 attempts
    with 429 while the other models on the same key failed none; Gemini limits RPM, TPM and RPD per model): out of every
    lane for 60 s, doubling to 15 min while the 429s continue, forgotten at the first success. The pool is (key env var
    NAME, upstream model), never the provider: a provider-wide limit is the paths above (a spent band, a 402). When the
    429 says when its limit lifts, that is the hold (`hold_hint`): Gemini's `retryDelay` (a per-minute quota, capped at
    15 min; a per-day one, `PerDay` in its quotaId, until the reset the body gives, else the end of the provider's day),
    OpenRouter's `X-RateLimit-Reset`, a `Retry-After` header. In memory only - a restart forgets it, which fails open -
    but every change (and a refresh each minute while requests arrive) is also written to /run/litellm/holds.json by
    `publish_holds`, for the scripts outside the proxy: `model-cooldowns --json` joins it to the router's config
    (`deployment_links`: which deployment of which lane is held or spent, until when), `model-usage-json` carries it
    to the dispatcher (usage.json `cooldowns.holds`). `lane_wait` reads it
    through `spent_now` / `provider_of` / `keep` like any other spent provider, so a lane whose every link is held waits
    for the earliest hold end. One journal line per hold change (`quota_gate: hold ...`, counted by `llm-stats --stall`).
  * what the 429 says the limit IS: `limits_from_429` reads the figure a body or header names (Google's `quotaValue`, a
    `Limit N` sentence, `X-RateLimit-Limit`) and `plan_limits` keeps it per (key env var NAME, model, unit, window) in ONE
    file (model-limits.json, carried out of this host by litellm-usage-push). `model-plan` plans by it; a per-day 0 means the
    model is not on this plan. One journal line per change (`quota_gate: limit learned ...`).
  * a KEY at its account limit (`call_meter`, `pool_limits`): measured 2026-10-19..20, a key the provider limits to 10 requests a minute
    served six lanes and reached 11 in a clock minute and 12 in a sliding 60 s, because LiteLLM counts `rpm` per deployment and the planner
    leaves lanes uncapped. The calls started on each key are counted once, across every deployment and lane; a key whose registry entry says
    `limits.rpm_scope: key` (or the operator lists in `key_scoped_providers`; its `provider_rpm` or a per-minute limit its 429s named on two models then lowers the figure) is held under its
    figure. A key at it leaves the candidate lists until its oldest call is a minute old (`hold <KEY> *`, read by `lane_wait` like any
    hold, with the reason in `why`). The filter waits up to KEY_RATE_WAIT_SECONDS (default 5) when that would leave a lane no deployment and the slot opens
    that soon, and holds a place for the call it lets through, so concurrent requests cannot all take the last one. Nothing is refused from
    `async_pre_call_check`: LiteLLM cools a deployment that raises there, and the wait there would hold the router's concurrency slot.
    Counted in memory (a restart forgets: fails open); the per-key counts and the busiest minute are published in the holds file (`meter`).
  * a MODEL at the limit its own 429s taught (`model_throttle`): measured 2026-10-19..20, one model answered 429 207 times in 20 h at a median of 3 calls
    of its own in the preceding minute while its account allowed 40 a minute and peaked at 21 - a per-model throttle, and each 429 sent the lane down its
    chain for 60 s. Each 429 that names no limit of its own is recorded with the calls of that model in flight and the calls it was sent in the last 60 s (the
    refused call included), on the model's row of the learned-limits store (`plan_limits`, `row["throttle"]`); a concurrency or calls-a-minute limit is read
    from those readings (the dimension they agree on, at their lower quartile less the refused call) and kept only if the load confirms it: among the calls sent
    above it, at least half must have been refused (`call_meter.load` counts what the model carried when each call was sent). A model that refuses a share of
    what it is sent at ANY load (a provider's capacity that comes and goes) is not throttled by our rate, and no limit is learned for it. A limit that holds is
    held like the account's: the model leaves the candidate lists while it carries that many (a hold with the reason, `lane_wait` reads its end), instead of
    being sent into the next 429. It is believed for 12 h after its last 429, then the model is tried again and the next 429 re-learns it at once. Data of one
    row; no model is named here.
  * a MODEL at its day's pace (`call_meter.day_next`, `pool_limits.day_cap`): a model whose 429s named a per-day request limit is counted in its provider's
    day and its calls are spread over it (the policy's `day_pace:`), instead of spending the day by the afternoon and answering 429 for the rest of it; once
    the day's limit is used it is held until the day ends. A hold of the counter like the two above; the day's count is carried over a restart of the proxy
    by the holds file (`days`, `restore_days`). A request whose group the counter holds out whole may wait for the hold's end as long as its caller's class
    says (`key_wait`: an agent 10 s, the rest KEY_WAIT) and otherwise goes on to the next link.
  * a LINK `model-plan --adapt` marks failing on its lane (`failing_filter`; `model_info.adapt.failing`, read from config.yaml at call time by `live_timeout.failing_links`): out of that
    lane's candidate list while the mark stands, the call goes to the next link, and nothing is re-planned or restarted. The hold is half open: one call per `TRICKLE_SECONDS` (300) per (lane, link) goes
    through, never one that has a pin (a room's cache is on its link), so the mark sees fresh calls and clears when the route answers; the lane's last live link (every other link marked, spent or held) stays usable. The mark is the planner's evidence (an hour of answered share, the
    6 h share of calls that ran out their time) and its clearing rules (dwell, restore margin, max age) end the hold; a lane whose every link is marked holds none. The planner does not
    read it: it is load-dependent (a head carries the load, collects the refusals and loses the head), so it is no input of the order. One journal line per change.

Fails open. A file that is missing, unreadable or not what it should be gives no verdict, and a hook that
raises returns the list it was given: the gate may only ever remove a deployment on positive evidence.

Also `provider_spent(basket, model)` for the scripts that call a provider directly (model-probe, model-score,
model-context-bench): they asked a spent OpenRouter band the same questions the router did.

One journal line per provider per state change (spent / back), never per request.
"""
import asyncio
import calendar
import json
import os
import re
import sys
import time
import traceback
import types

for _base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        sys.path.insert(0, _base)
        break
import provider_map                                                # noqa: E402  (loud when the registry cannot be read)
import identity                                                    # noqa: E402  (provider_map put its directory on the path: the label a call carries)
import gateway_store                                               # noqa: E402  (the one door to every JSON store: read, lock, atomic write)
import day_window                                                  # noqa: E402  (the day a provider's allowance is counted in: its registry `adapter.day_zone`)
try:
    import plan_limits                                            # noqa: E402  (the learned limits: no module, no learning)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    plan_limits = None
try:
    import quota_state                                            # noqa: E402  (the one quota state: no module, no verdict)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    quota_state = None

try:
    import lane_policy                                            # noqa: E402  (the owner's paid switch as the planner reads it, `lanes:` included)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    lane_policy = None

try:
    import key_health                                           # noqa: E402  (a refused key: counted per provider, so the owner is told)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    key_health = None

try:
    import call_meter                                             # noqa: E402  (the calls started per key: what an account's own limit is counted on)
    import model_throttle                                         # noqa: E402  (what a model's own 429s say it may be sent: the limit read from its readings)
    import pool_limits                                            # noqa: E402  (what an account and a model may be sent: registry, policy, learned)
except ImportError:                                               # pragma: no cover - the proxy has them beside this file
    call_meter = model_throttle = pool_limits = None

try:
    import live_timeout                                           # noqa: E402  (config.yaml at call time: the links `model-plan --adapt` marks failing on a lane)
except ImportError:                                               # pragma: no cover - the proxy has it beside this file
    live_timeout = None

provider_map.load()      # at start-up: a wrong basket spends the wrong allowance, so no registry is an error, not a fallback

try:
    from litellm.integrations.custom_logger import CustomLogger
except Exception:                                           # noqa: BLE001 - tests import this without litellm
    class CustomLogger(object):                             # type: ignore[no-redef]
        pass

ETC = os.environ.get("QUOTA_GATE_DIR", "/etc/litellm")
QUOTA_FILE = gateway_store.store_path("quota-state", directory=ETC)          # written by quota-watch: every provider's allowance
POLICY_FILE = os.environ.get("LITELLM_POLICY", os.path.join(ETC, "providers.yaml"))
PROVIDER_STATE_FILE = gateway_store.store_path("providers-state", directory=ETC)
STATE_FILE = gateway_store.store_path("quota-replan", directory=ETC)       # written by quota-replan: permanent / cleared / checked
RECHECK_HOURS = 6                      # a 402 whose reset nobody knows is asked again this often
MONTHLY_RECHECK_HOURS = 24             # a monthly allowance: the billing date is not ours to know, ask daily
RESET_HEADER_RE = re.compile(r'X-RateLimit-Reset"\s*:\s*"?(\d{10,13})', re.I)
HTTP_402_RE = re.compile(r"\b402\b")
BALANCE_RE = re.compile(r"insufficient[ _](balance|credit|funds)|balance (is )?(too low|exhausted|insufficient)|out of credits", re.I)
READ_EVERY = float(os.environ.get("QUOTA_GATE_READ_EVERY", "20"))   # seconds the answer is reused

# A model is held after a 429 from it (a 429 on one model says nothing about its neighbours; a limit that is account-wide
# is the spent-provider paths above): HOLD_FIRST seconds, doubling on every further 429 up to HOLD_MAX, unless the 429
# names its own end (`hold_hint`).
HOLD_FIRST = 60.0
HOLD_MAX = 900.0
HOLD_DAY_MAX = 25 * 3600.0             # a per-day hold lasts until the reset, never longer than a day and an hour
RETRY_AFTER_BODY_RE = re.compile(r'"retry_after_seconds"\s*:\s*"?(\d+(?:\.\d+)?)')                    # a body that carries the Retry-After figure itself
RETRY_DELAY_RE = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')    # Google's RetryInfo, in seconds
PER_DAY_RE = re.compile(r"PerDay|per-day", re.I)                         # a Google quotaId, OpenRouter's band
GOOGLE_QUOTA_RE = re.compile(r'"quotaId"\s*:\s*"([^"]+)"\s*,?\s*(?:"quotaDimensions"\s*:\s*\{[^{}]*\}\s*,?\s*)?(?:"quotaValue"\s*:\s*"?(\d+)"?\s*)?\}')
ZERO_LIMIT_RE = re.compile(r"metric:\s*\S*?(request|token)\S*,\s*limit:\s*0\b", re.I)   # "... free_tier_requests, limit: 0, model: x"
WORDS_LIMIT_RE = re.compile(r"(request|token)s?\s+per\s+(day|minute)\b[^:\n]{0,24}:\s*limit\s+(\d+)", re.I)   # "requests per day (RPD): Limit 1000"
HEADER_LIMIT_RE = re.compile(r'x-ratelimit-limit(?:-(request|token)s?)?"?\s*[:=]\s*"?(\d+)', re.I)   # a header, or one a body carries
WINDOW_RE = re.compile(r"per[ _-]?(day|minute|min)\b|\b(daily)\b", re.I)
QUOTA_MODEL_RE = re.compile(r'(?:\\?"model\\?"\s*:\s*\\?"|\bmodel:\s*)(?:models/)?([A-Za-z0-9][\w./:-]*?)(?=[\\"\s,;)]|$)')   # the model a quota names: a QuotaFailure dimension, "model: x"
# litellm loads a callback by file path WITHOUT registering the module, so the gateway has two copies of this file (the
# callback's, and the one `lane_wait` imports): the holds live in a module both find in sys.modules.
HOLDS = sys.modules.setdefault("free_llm_quota_holds", types.ModuleType("free_llm_quota_holds")).__dict__.setdefault("rows", {})
HOLD_TAG = "hold "                     # the key of a hold in `spent_now`'s answer starts with this
SCOPE_SAYS = {"free": " [its free models only]", "paid": " [its priced and included models; the free ones stay]"}      # what the journal line adds for a window that holds part of an account
PUBLISH_EVERY = 60.0                   # seconds between two refreshes of the holds file while requests arrive (a restart is seen within this)
HOLDS_FILE = os.environ.get("QUOTA_GATE_HOLDS_FILE", "/run/litellm/holds.json")   # the holds, published for scripts outside the proxy
_KEY_NAMES = {}                        # key value -> env var name (the value is only a dict key, never printed)


def _monthly(basket):
    """True when the basket's allowance renews by the calendar month (registry `adapter.reset: calendar_month`)."""
    return provider_map.adapter(basket).get("reset") == "calendar_month"


def _name(word, default=None):
    """The provider name this file uses for a basket, or for the prefix word of a route (`nim` and `nvidia_nim` are
    `nvidia_nim`): the LiteLLM prefix of its registry entry, else `default`
    (else the word itself) - the basket names the policy pauses, the prefix names the deployments."""
    return provider_map.prefix_of(word) or (word if default is None else default)


def _json(path):
    data = gateway_store.read_json(path)                    # no file, no verdict
    return data if isinstance(data, dict) else None


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _paused(path, free_only=False):
    """{basket: epoch of the return} from `providers.yaml` `paused:`, only rows with a return date; with `free_only`, only the rows that say
    `free_only: true` (the pause takes out the free deployments of the provider, not the ones its balance pays for)."""
    try:
        import yaml
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        rows = data.get("paused") or {}
        out = {}
        for name, rule in rows.items():
            until = str((rule or {}).get("retry_after") or "") if isinstance(rule, dict) else ""
            if not until:
                continue
            if free_only and not (isinstance(rule, dict) and rule.get("free_only") is True):
                continue
            out[str(name)] = day_window.starts_at(name, until)      # a `paused` date is a date of the PROVIDER's calendar (`day_window`), read so by the planner too
        return out
    except Exception:                                       # noqa: BLE001
        return {}


def _month_start_after(epoch):
    """Epoch of 00:00 UTC on the 1st of the month after the one `epoch` falls in."""
    stamp = time.gmtime(epoch)
    year, month = stamp.tm_year, stamp.tm_mon + 1
    if month == 13:
        year, month = year + 1, 1
    return float(calendar.timegm((year, month, 1, 0, 0, 0)))


def quota_rows(quota=None):
    """{basket: row} of the quota state: the rows given (a test's), else the file; {} without the module or the file."""
    if quota is not None:
        return quota
    return quota_state.load(QUOTA_FILE) if quota_state is not None else {}


def quota_row(rows, basket):
    """The quota-state row that describes `basket` (under any name the account is filed under: its basket, its id, a former name), else None."""
    basket = str(basket)
    for name in (basket, *sorted(provider_map.names_of(basket) - {basket})):
        if name in rows:
            return rows[name]
    return None


def return_time(basket, anchor, now, state=None, quota=None, monthly=False):
    """`(retry_at, next_check, source)` of a quota 402 first seen at `anchor` (epoch).

    retry_at is when the allowance comes back by the provider's own clock: the soonest window reset after `anchor` in the
    basket's quota-state row, a calendar month for a basket whose registry `adapter.reset` says so (or whose refusal said its allowance is a
    month's, `monthly`), else `anchor` plus `RECHECK_HOURS` (nobody knows). next_check is when `quota-replan` asks one cheap question: the return
    time, or for a monthly allowance (whose billing date we do not know) at most a day after the last ask.
    """
    state = state or {}
    monthly = monthly or _monthly(basket)
    retry_at, source = None, ""
    row = quota_row(quota_rows(quota), basket)
    if row and quota_state is not None:
        resets = [r for r in (_number(w.get("reset")) for w in quota_state.windows_of(row)) if r and r > anchor]
        if resets:
            retry_at, source = min(resets), "the allowance resets (quota-state.json)"
    if retry_at is None and monthly:
        retry_at, source = _month_start_after(anchor), "the monthly allowance renews on the 1st (UTC)"
    if retry_at is None:
        retry_at, source = anchor + RECHECK_HOURS * 3600, "reset unknown: asked again every %d h" % RECHECK_HOURS
    next_check = retry_at
    if monthly and source.startswith("the monthly"):
        asked = _number((state.get("checked") or {}).get(basket)) or anchor
        next_check = min(retry_at, max(asked, anchor) + MONTHLY_RECHECK_HOURS * 3600)
    return retry_at, next_check, source


# A 402 is two different things. "Spent" comes back by
# the provider's own clock (a month of tokens, a daily budget). "Needs the owner" asks for a payment method, a card, an invoice or
# a billing page: no clock brings it back, a person does - so it is held until a probe or a real call answers, never read as a
# ban (`permanent`) and never as an allowance that resets. Classified by the words of the refusal, no provider named.
OWNER_WORDS_RE = re.compile(
    r"payment[ _-]?method|(add|attach|enter|provide|link)\s+(a\s+|one\s+|your\s+)?(credit\s+|debit\s+|payment\s+)?(card|payment)|"
    r"\b(credit|debit)[ _-]?cards?\b|\bcard (is )?(required|needed|on file)|\binvoices?\b|"
    r"billing[ _-]?(portal|url|page|details|address|information|account|setup)|set up billing|PAYMENT_METHOD", re.I)
RESET_WORDS_RE = re.compile(r"\bresets?\b|try again|retry after|per[ -](day|month|minute)|monthly|daily|quota (exceeded|reached)|budget (is )?exhausted", re.I)
# A spent BUDGET (a dollar allowance, free credits): the body's type or message says the budget is exhausted. It comes back at the
# period's reset like any spent allowance; the word only tells the window which unit to learn its limit in (`quota-watch`).
BUDGET_WORDS_RE = re.compile(r"budget[ _-]?(is[ _-]?)?(exhausted|exceeded|spent|used[ _-]?up|depleted)|(exhausted|exceeded)[ _-]budget", re.I)
BILLING_KEY_URL_RE =re.compile(r'"[A-Za-z_]*(?:billing|portal|payment|invoice|checkout)[A-Za-z_]*"\s*:\s*"(https?://[^"\s]+)"', re.I)
ANY_URL_RE = re.compile(r"https?://[^\s\"'<>)\]\\,]+")
BILLING_URL_WORDS = ("billing", "payment", "invoice", "checkout", "portal", "/plans", "subscribe")
OWNER_RECHECK_HOURS = 1                 # a provider that needs the owner is asked again this often: the owner may have done it


def classify_402(text):
    """`{"kind": "model" | "needs_owner" | "spent", "billing_url": str, "reason": str}` for the words of one 402.

    model: the refusal says this ONE model is outside the account's plan (`plan_limits.model_refusal`) - the account stays open and
    the model is refused on it. needs_owner: the refusal names a payment method, a card, an invoice or a billing page (or carries a
    billing URL and says nothing about a reset). Anything else is a spent allowance, as before."""
    text = str(text or "")
    if plan_limits is not None and plan_limits.model_refusal(402, text):
        return {"kind": "model", "billing_url": "", "reason": "the model is outside the account's plan", "budget": False}
    found = BILLING_KEY_URL_RE.search(text)
    url = found.group(1) if found else next(
        (u.rstrip(".") for u in ANY_URL_RE.findall(text) if any(w in u.lower() for w in BILLING_URL_WORDS)), "")
    words = OWNER_WORDS_RE.search(text)
    owner = bool(words) or bool(url and not RESET_WORDS_RE.search(text))
    reason = ""
    if owner:
        flat = text.lower().replace("_", " ")
        reason = next((label for label, pattern in (("a payment method", r"payment method"), ("a card", r"\bcards?\b"),
                                                    ("an invoice", r"\binvoices?\b"), ("a billing page", r"billing"))
                       if re.search(pattern, flat)), "a billing step")
    return {"kind": "needs_owner" if owner else "spent", "billing_url": url, "reason": reason,
            "budget": bool(not owner and BUDGET_WORDS_RE.search(text))}


def is_permanent(basket, state=None):
    """True once `quota-replan` has seen a 402 stay after the return time: only that one is a ban."""
    state = state if state is not None else (_json(STATE_FILE) or {})
    return bool((state.get("permanent") or {}).get(str(basket)))


def quota_402(now=None, pstate=None, state=None, quota=None):
    """{basket: {"retry_at", "next_check", "source", "anchor", "detail", "provider"}} for each provider that
    `providers-state.json` reports failing with HTTP 402 and whose return time is still ahead.

    A 402 is first a spent allowance (Mistral: a month of tokens; OpenRouter: a balance under zero), which
    comes back; model-plan used to read every 402 as permanent and dropped 46 Mistral models until somebody
    re-planned by hand. Left out: a 402 `quota-replan` confirmed permanent, one it saw answer since the failure
    (`cleared`), and one whose return time has passed (due: the timer's question, not a pause).
    A failing row whose words say a MONTHLY allowance is used (`spent_month`, whatever the status) is the same spent allowance, back on the 1st.
    """
    now = time.time() if now is None else now
    data = pstate if pstate is not None else (_json(PROVIDER_STATE_FILE) or {})
    state = state if state is not None else (_json(STATE_FILE) or {})
    anchor = _number(data.get("written")) or now
    out = {}
    for name, row in (data.get("providers") or {}).items():
        if not isinstance(row, dict) or row.get("state") != "failing":
            continue
        detail = "%s %s" % (row.get("last_error") or "", row.get("note") or "")
        month = spent_month("%s %s" % (detail, row.get("error_text") or ""))
        if not HTTP_402_RE.search(detail) and not month:
            continue
        basket = str(row.get("basket") or name)
        if is_permanent(basket, state):
            continue
        if (_number((state.get("cleared") or {}).get(basket)) or 0) >= anchor:
            continue
        info = classify_402("%s %s" % (detail, row.get("error_text") or ""))
        if info["kind"] == "model" or row.get("error_kind") == "model":
            continue                                         # one model outside the plan: refused on its own row (`plan_limits.refuse`), not the account
        if row.get("error_kind") in ("needs_owner", "spent"):
            info["kind"] = row["error_kind"]                # provider-state read the whole body: its reading stands
        info["billing_url"] = row.get("billing_url") or info["billing_url"]
        if info["kind"] == "needs_owner":
            # No clock brings it back: held until a probe answers (`quota-replan` asks every OWNER_RECHECK_HOURS, and a
            # failing probe moves the next question on), never permanent and never an allowance that resets.
            asked = _number((state.get("checked") or {}).get(basket)) or anchor
            next_check = max(asked, anchor) + OWNER_RECHECK_HOURS * 3600
            if now >= next_check:
                continue                                     # due: the timer's question, as for a spent allowance
            out[basket] = {"retry_at": next_check, "next_check": next_check, "anchor": anchor, "kind": "needs_owner",
                           "source": "the owner has to act: %s" % (info["reason"] or "billing"),
                           "reason": info["reason"], "billing_url": info["billing_url"],
                           "detail": " ".join(detail.split())[:120], "provider": _name(basket, str(name))}
            continue
        retry_at, next_check, source = return_time(basket, anchor, now, state, quota, monthly=month)
        if now >= retry_at:
            continue
        if month and not HTTP_402_RE.search(detail):
            detail = "%s %s" % (row.get("last_error") or "", row.get("error_text") or "")     # the words that said so, not a bare status
        out[basket] = {"retry_at": retry_at, "next_check": next_check, "source": source, "anchor": anchor,
                       "kind": "spent", "budget": bool(info.get("budget")), "billing_url": info["billing_url"],
                       "detail": " ".join(detail.split())[:120], "provider": _name(basket, str(name))}
    return out


def spent_words(basket):
    """The words a 429 of the account `basket` says when its free band is spent for the day: the `spent_words` of its registry quota meters that are `free_only`
    (a pattern, case-insensitive), else none. A provider's own wording is its registry entry's data, never a name in this file."""
    return provider_map.spent_words(basket)


def learn_429(model, api_base, text, now):
    """`(provider, until)` when a failed call's text says its account's free day band is spent (the words its registry entry gives, `spent_words`), else None."""
    if not text:
        return None
    basket = provider_map.basket_of_params({"model": model, "api_base": api_base})
    if not basket or not any(re.search(words, text, re.I) for words in spent_words(basket)):
        return None
    match = RESET_HEADER_RE.search(text)
    until = None
    if match:
        raw = float(match.group(1))
        until = raw / 1000.0 if raw > 1e11 else raw
    if until is None or until <= now:
        until = day_window.day_window(provider_map.basket_of_params({"model": model, "api_base": api_base}), now)[1]      # the end of the provider's own day
    return _name(basket), until


# A room ended on a 429 "You exceeded your current
# quota, please check your plan and billing details": a provider's allowance is spent. Read as an ordinary 429 it held one model
# for 60 s and the provider headed its lanes again at once, so the room's resume met it first, again. The same sentence is also
# what a per-minute 429 says - but that one names its window (`PerMinute`, "per minute") or says when to retry (`retryDelay`,
# "try again in"), and is a wait. A quota sentence that names no window and gives no retry time is the account's allowance.
SPENT_QUOTA_RE = re.compile(r"exceeded your current quota|insufficient[ _]quota", re.I)
WAIT_WORDS_RE = re.compile(r"per[ _-]?min(ute)?\b|retry[ _-]?(in|after|delay)|try again in|quotaId", re.I)


def spent_allowance(text):
    """True when a 429's words say the account's allowance is spent (not a per-minute wait): see SPENT_QUOTA_RE."""
    text = str(text or "")
    return bool(SPENT_QUOTA_RE.search(text)) and not WAIT_WORDS_RE.search(text) and not PER_DAY_RE.search(text)


def spent_budget(text):
    """True when a 402's words say the account's budget is spent (BUDGET_WORDS_RE: "API budget exhausted"). Measured 2026-11-05: an account's
    budget ran out mid-day and every model of it answered such a 402 in 0.2 s; provider-state judges a day's totals, so the morning's answers
    kept the provider `working` and nothing held it. `failing_filter` then counted it a live link of `strong`, held the lane's marked links out
    for it, and the walk ended on its refusal in milliseconds (70-77 % of the lane's requests failed for 8 h)."""
    text = str(text or "")
    return bool(HTTP_402_RE.search(text) and BUDGET_WORDS_RE.search(text))


# A refusal whose words say the account's allowance for the MONTH is used, whatever its status: measured 2026-11-02..09, one trial key
# answered every call "You are using a Trial key, which is limited to 1000 API calls / month" (LiteLLM mapped it to a 500 APIConnectionError,
# so no 402 and no 429 rule saw it): 0 answers in 7 days while three lanes kept it as a link. The same account's per-minute limit names
# "/ minute" and is a wait, not this.
MONTH_ALLOWANCE_RE = re.compile(
    r"limited to [\d,.]+\s*(?:api\s+)?(?:calls|requests|messages|tokens)\s*(?:/|per|a|each)\s*month\b|"
    r"\bmonthly\s+(?:usage\s+)?(?:limit|quota|allowance)\s+(?:has\s+been\s+|is\s+)?(?:reached|exceeded|exhausted|used\s+up|spent)", re.I)


# LiteLLM appends the errors of the fallbacks a failed walk tried after these words: from there on the text is OTHER providers' answers.
# Measured 2026-11-09: a failed row of one account carried a trial key's "limited to 1000 API calls / month" of another account in that tail,
# and the account was read as spent for the month.
FALLBACK_TAIL_RE = re.compile(r"Received Model Group=|Error doing the fallback")


def own_words(text):
    """The words of a failed call's own answer: `text` up to the fallbacks' tail (FALLBACK_TAIL_RE)."""
    text = str(text or "")
    found = FALLBACK_TAIL_RE.search(text)
    return text[:found.start()] if found else text


def spent_month(text):
    """True when a refusal's OWN words (`own_words`) say the account's monthly allowance is used (MONTH_ALLOWANCE_RE): out until the month
    renews (`quota_402`)."""
    return bool(MONTH_ALLOWANCE_RE.search(own_words(text)))


# A 404 that names its model group (`Received Model Group=reasoning ... Nvidia_nimException 404`)
# says the model behind a lane was removed upstream. The proxy cannot re-plan itself (a plan restarts it), so it asks
# `model-repair` - the unit that re-plans a lane and drops the dead head - for that one lane, at most once per REPAIR_EVERY.
GONE_RE = re.compile(r"NotFound.{0,400}?Model Group=([\w.\-]+)|Model Group=([\w.\-]+).{0,400}?\b404\b", re.I | re.S)
REPAIR_EVERY = 900.0
REPAIR_ASKED = {}                      # lane -> when model-repair was last asked about it


def gone_lane(text):
    """The lane a gateway 404 for a removed model names, else None."""
    found = GONE_RE.search(str(text or ""))
    return (found.group(1) or found.group(2)) if found else None


def ask_lane_repair(lane, now, runner=None):
    """Start `model-repair --assume-bad <lane>` (detached) unless it was asked about this lane within REPAIR_EVERY; True when started.
    Never raises: the 404 is already the caller's error, this only asks for the fix."""
    if not lane or now - REPAIR_ASKED.get(lane, 0.0) < REPAIR_EVERY:
        return False
    REPAIR_ASKED[lane] = now
    try:
        import subprocess
        (runner or subprocess.Popen)(["/usr/local/bin/model-repair", "--assume-bad", lane, "--force"], start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("quota_gate: a 404 says the model behind lane %s is gone - asked model-repair to re-place it" % lane)
        return True
    except Exception:                                       # noqa: BLE001
        return False


def learn_balance(params, text, now):
    """`(provider, until)` when a refusal says the ACCOUNT's balance is spent, else None - any provider, named by its endpoint.

    Measured 2026-10-06: ModelScope answered every model `429 {"message": "insufficient balance"}`. Read as an ordinary 429 it
    held one model at a time for 4-8 minutes, so after each hold the provider headed five lanes again and every request
    met it first. A balance is the whole account: the provider leaves the candidate lists, and is asked again after
    RECHECK_HOURS (nobody says when it refills) - unless the registry describes the allowance's refill clock
    (`adapter.quota.credits.refill`): then the provider is out until the next refill. Either way it is back earlier on the first
    reading of its balance that affords a call (`balance_back`). A monthly allowance (`spent_month`) is out until the 1st of the next month (UTC)."""
    month = spent_month(text)
    if not (BALANCE_RE.search(text or "") or spent_allowance(text) or spent_budget(text) or month):
        return None
    basket = provider_map.basket_of_params(params or {}) or _route_basket(params)
    if not basket:
        return None
    return _name(basket), (_month_start_after(now) if month else balance_return(basket, now))


def _route_basket(params):
    """The basket of the deployment a failure event came from, read from its route (`_ROUTE_BY_ID`, else `metadata.deployment`): a failure
    event's own params may name only the endpoint LiteLLM called. Measured 2026-11-09: a native provider's event carried the endpoint
    `https://api.cohere.com/v2/chat`, LiteLLM's own provider word and no route, which names no basket, so its monthly refusal was never
    learned; the route `cohere/<model>` does."""
    params = params or {}
    ident = str((params.get("model_info") or {}).get("id") or "")
    route = _ROUTE_BY_ID.get(ident) or (params.get("metadata") or {}).get("deployment")
    if not route:
        return None
    try:
        return provider_map.basket_of_params({"model": str(route), "api_base": params.get("api_base") or ""})
    except Exception:                                        # noqa: BLE001 - no basket, no hold
        return None


def balance_return(basket, now):
    """When a balance refusal's hold ends by the provider's own refill clock, else RECHECK_HOURS from `now`."""
    if quota_state is not None:
        quota = provider_map.adapter(basket).get("quota")
        following = quota_state.refill_bounds(quota_state.credits_conf(quota), now)[1] if isinstance(quota, dict) else None
        if following and following > now:
            return following
    return now + RECHECK_HOURS * 3600


def balance_back(basket, since, quota=None):
    """True when the provider's balance was read after `since` and affords a call - the first reading above the cheapest call
    ends a hold that a refusal began (the measured balance outranks the guess)."""
    try:
        row = quota_row(quota_rows(quota), basket)
        return bool(row) and quota_state is not None and quota_state.credits_back(row, since)
    except Exception:                                       # noqa: BLE001 - no verdict, the hold stands
        return False


def _key_name(value):
    """The NAME of the env var holding `value` (a deployment's api_key is resolved when the router loads, so the name is
    recovered from the environment), else a short fingerprint. Never the value."""
    value = str(value or "")
    if not value:
        return "-"
    if value not in _KEY_NAMES:
        names = sorted(name for name, held in os.environ.items() if held == value and "KEY" in name.upper())   # = key_slots.key_name
        _KEY_NAMES[value] = names[0] if names else "key:%08x" % (hash(value) & 0xffffffff)     # a second key is its own name (`X_2`): its own pool
    return _KEY_NAMES[value]


def pool_of(provider, model, api_key):
    """`(key env name, upstream model)` of a call, the provider's own prefix taken off the model; None without a model."""
    model = provider_map.upstream_of(provider, model) if model else ""      # `identity.upstream_id`: its provider's prefix, or a generic one, once
    return (_key_name(api_key), model) if model else None


def hold_label(pool):
    return "%s%s %s" % (HOLD_TAG, pool[0], pool[1])


# The counter (`call_meter`, `pool_limits`): a key whose provider limits what the ACCOUNT may be sent a minute is held under it across every
# deployment and lane that carries the key, and a model that has taught the gateway its own limit (`model_throttle`: the calls in flight or the calls a minute
# its 429s were read at) is held under that. It acts in the FILTER, which the router awaits before it picks a deployment and outside any of its slots:
# `async_filter_deployments` takes a key at its limit out of the candidate list (the router moves to the next link at once, `lane_wait` reads when the key
# frees), waits up to KEY_WAIT seconds when that would leave the list empty and the slot opens that soon, and holds a place for the call it lets through
# (`call_meter.reserve`), so that concurrent requests that all saw one place left cannot all be sent. `async_pre_call_check` only counts the call as it starts
# and never refuses: LiteLLM answers any exception raised there by cooling the deployment and counting the failure toward its allowed fails, together with the
# provider's own 429s (measured on 1.99.0: `async_routing_strategy_pre_call_checks` calls `_set_cooldown_deployments` for a RateLimitError, and the failure
# callbacks count any exception), so a refusal from there would take a healthy deployment out of every lane for a minute.
ACCOUNT_MODEL = "*"                    # the model of a hold on a whole key
KEY_WAIT = float(os.environ.get("KEY_RATE_WAIT_SECONDS", "5"))
_METER_SAID = {}                       # (key, model) -> True while its hold was last said


_FAILING_SAID = {}                     # (lane, model) -> True while the hold of a failing link was last said
# The hold is half open: a held DEPLOYMENT is let through for one call at a time, so the mark's own rules (`latency_plan.failing_verdict`: the answered share,
# the restore margin, the dwell, the streak of answered calls) see fresh calls and clear it as soon as the route answers again, instead of waiting for `max_age`.
# One probe stream per deployment (`trickle_key`: its address and `identity.deployment_key` of its route), not per (lane, link): measured live 2026-11-03
# 21:58-23:29 UTC, one dead deployment held on five lanes was five probe streams, and every probe that timed out cost its caller the full head timeout (9 x
# 151 s on one lane in 91 min). The wait starts at TRICKLE_SECONDS and doubles with every probe that fails, up to TRICKLE_MAX_SECONDS; a probe that answers
# sets it back. 300 s first: a lane's hour still holds the probes the share rule wants (`min_calls`) while the route is coming back, and the streak rule
# (two answered calls) clears a mark that answers from two probes. A call that already has a pin (a room's: its cache is on that link) never is the probe.
TRICKLE_SECONDS = 300.0
TRICKLE_MAX_SECONDS = 3600.0
_TRICKLE = {}                          # trickle_key -> {"at": last probe, "every": the wait now, "lanes": lanes holding it, "probe": the call awaited, or None}
_TRICKLE_LINKS = {}                    # (lane, model) -> trickle_key of the held link: how a hold that ends finds its deployment
_TRICKLE_IDS = {}                      # router deployment id -> trickle_key: how the end of a call finds the probe it answers
try:
    import identity                                               # noqa: E402  (provider_map put its directory on the path: one deployment rule)
except ImportError:                                               # pragma: no cover
    identity = None
try:
    import key_slots as _keys                                     # noqa: E402  (the names of a provider's several keys)
except ImportError:                                               # pragma: no cover - a library older than them: one key each
    _keys = None


def trickle_key(params):
    """The deployment a held link is: its address and `identity.deployment_key` of its route, so one deployment held on several lanes, or spelled two
    ways, is one probe stream."""
    params = params if isinstance(params, dict) else {}
    model = str(params.get("model") or "")
    return (str(params.get("api_base") or "").rstrip("/"), identity.deployment_key(model) if identity is not None else model.lower())


def _call_id(kwargs):
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    for holder in (kwargs, kwargs.get("litellm_params") or {}, kwargs.get("metadata") or {}, kwargs.get("litellm_metadata") or {}):
        if isinstance(holder, dict) and holder.get("litellm_call_id"):
            return str(holder["litellm_call_id"])
    return None


# One request, one try per deployment across its chain's groups. The planner keeps one route per deployment in a chain, but the head group's standby
# (`writer.add_standbys`) is a copy of the lane's first link by design, so a group's row can be the deployment a request already tried in another
# group of its chain: measured live 2026-11-04, `review`'s standby and `review-fb1` were one hetzner Qwen3.8-27B under one key, and a request whose head
# was held or cooled tried it twice in a row. The attempts a request made are on its own metadata (`chain_deadline`: the stamped failed links, and the
# attempt open now when it is not the first); a group's row that is one of them is left out, as a spent provider is, and the router moves on. A retry
# inside one group is the router's own business and is untouched.
_SEEN_TWICE = {}                       # (group, model) -> True while it was last said


def other_key(name):
    """`name` when it is a provider's second (third, ...) key (`key_slots.slot_of`), else None: what tells a deployment under another key
    apart from its first key's in `once_per_request` - two keys of one model are two deployments for limits, so a request that tried the
    model under one key may still try it under another. A first key is None, so a record without a key reads as before."""
    if not name or _keys is None:
        return None
    return str(name) if _keys.slot_of(name)[1] > 1 else None


def _params_key(params):
    """`other_key` of a deployment's key: written `os.environ/NAME` in a config row, the value itself in the router's."""
    value = str((params or {}).get("api_key") or "")
    return other_key(value.split("os.environ/", 1)[1] if value.startswith("os.environ/") else (_key_name(value) if value else None))


def tried_elsewhere(group, request_kwargs):
    """`(trickle_key, other_key)` of the deployments this request already tried in another group of its chain."""
    kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    out = set()
    for name in ("litellm_metadata", "metadata"):
        meta = kwargs.get(name)
        if not isinstance(meta, dict):
            continue
        tag = meta.get("spend_logs_metadata") if isinstance(meta.get("spend_logs_metadata"), dict) else {}
        records = list(tag.get("fl_failed_links") or []) if isinstance(tag.get("fl_failed_links"), list) else []
        state = meta.get("fl_chain")
        if isinstance(state, dict) and (state.get("attempts") or 0) > 0 and isinstance(state.get("link"), dict):
            records.append(state["link"])
        for record in records:
            if isinstance(record, dict) and record.get("model") and str(record.get("group") or "") != str(group or ""):
                out.add((trickle_key(record), other_key(record.get("key"))))
    return out


def held_out(request_kwargs):
    """The filter left the attempt now open no deployment of the ones the router offered: this gate's books hold its whole group out. Marked `held` on the
    request's `fl_chain` record (`chain_deadline` counts such an attempt as one another try could not change, and lane_wait does not walk such a walk
    again for nothing). Never raises; a request with no record is left alone."""
    try:
        state = chain_record(request_kwargs)
        if state is not None:
            state["held"] = True
    except Exception:                                       # noqa: BLE001 - an unmarked attempt counts as one that could change
        pass


def once_per_request(group, deployments, request_kwargs):
    """`deployments` of `group` without the deployments this request already tried in another group of its chain (`tried_elsewhere`). Fails open."""
    try:
        tried = tried_elsewhere(group, request_kwargs)
        if not tried:
            return list(deployments)
        kept = []
        for deployment in deployments:
            params = (deployment or {}).get("litellm_params") or {}
            if (trickle_key(params), _params_key(params)) not in tried:
                kept.append(deployment)
            elif not _SEEN_TWICE.get((group, str(params.get("model") or ""))):
                _SEEN_TWICE[(group, str(params.get("model") or ""))] = True
                print("quota_gate: %s %s skipped for a request that already tried that deployment in another group of its chain" % (group, params.get("model")))
        return kept
    except Exception:                                       # noqa: BLE001 - only ever remove on positive evidence
        return list(deployments)


def _trickle_due(lane, deployment, now, request_kwargs):
    """True when this call is the held deployment's probe: the wait since its last probe is over. The call is remembered, so its end can set the wait."""
    params = (deployment or {}).get("litellm_params") or {}
    key = trickle_key(params)
    state = _TRICKLE.setdefault(key, {"at": 0.0, "every": TRICKLE_SECONDS, "lanes": set(), "probe": None})
    state["lanes"].add(lane)
    _TRICKLE_LINKS[(lane, str(params.get("model") or ""))] = key
    ident = str(((deployment or {}).get("model_info") or {}).get("id") or "")
    if ident:
        _TRICKLE_IDS[ident] = key
    if now - state["at"] < state["every"]:
        return False
    state["at"], state["probe"] = now, _call_id(request_kwargs) or True
    return True


def _trickle_release(lane, model):
    """The hold of `model` on `lane` ended: the lane lets go of the deployment's probe stream, and the stream goes with the last lane that held it."""
    key = _TRICKLE_LINKS.pop((lane, model), None)
    state = _TRICKLE.get(key) if key is not None else None
    if state is not None:
        state["lanes"].discard(lane)
        if not state["lanes"]:
            del _TRICKLE[key]


def trickle_outcome(kwargs, failed):
    """The end of a call: when it is the probe a held deployment awaits, a failure doubles the deployment's wait (up to TRICKLE_MAX_SECONDS) and an answer
    sets it back to TRICKLE_SECONDS. The call is found by its router deployment id (else its route and address) and, when both carry one, its call id."""
    if not _TRICKLE:
        return
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    params = kwargs.get("litellm_params") or {}
    key = _TRICKLE_IDS.get(str((params.get("model_info") or {}).get("id") or ""))
    if key is None:
        route = (params.get("metadata") or {}).get("deployment")
        key = trickle_key({"model": route, "api_base": params.get("api_base") or kwargs.get("api_base")}) if route else None
    state = _TRICKLE.get(key) if key is not None else None
    if state is None or state["probe"] is None:
        return
    call = _call_id(kwargs)
    if state["probe"] is not True and call is not None and call != state["probe"]:
        return
    state["probe"] = None
    state["every"] = min(state["every"] * 2, TRICKLE_MAX_SECONDS) if failed else TRICKLE_SECONDS


def _pinned_call(request_kwargs):
    """True for a call that already has a pin elsewhere: the room-sticky wrapper marked its metadata (`fl_pinned`), or it is a sticky-class caller that was started at a
    chosen link (`fallbacks` in its kwargs: a pin, or a home other than the head). Such a call is never the probe: its prompt cache is on the link it is pinned to.
    A client that writes `fl_pinned` itself only keeps its own calls from being the probe."""
    kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    for name in ("litellm_metadata", "metadata"):
        meta = kwargs.get(name)
        if isinstance(meta, dict) and meta.get("fl_pinned"):
            return True
    try:
        import callers
        return bool("fallbacks" in kwargs and callers.alias_of(kwargs) and callers.class_policy(kwargs)["sticky"])
    except Exception:                                       # noqa: BLE001 - no reading of the class: the call is treated as pinned, which only withholds the probe
        return True


def _other_link_usable(group, held, spent, now):
    """True when the lane of `group` has a link that is not marked and is not out of the candidate lists for another reason (a spent provider, a hold, a key at its limit):
    the books `keep` reads. Without one, the marked link is the lane's last live link and stays usable."""
    for row in live_timeout.lane_links(group, now):
        params = row.get("litellm_params") or {}
        if str(params.get("model") or "") not in held and keep({"litellm_params": params, "model_info": row.get("model_info")}, spent or {}, now):
            return True
    return False


def failing_filter(group, deployments, now=None, request_kwargs=None, spent=None):
    """`deployments` of the group `group` without the links `model-plan --adapt` marks failing on its lane (`live_timeout.failing_links`: config.yaml at call time, so a mark
    or its clearing is seen within READ_EVERY seconds, with no re-plan and no restart). The call goes to the next link of the chain: an empty list is the no-deployment answer the router
    moves on from, as for a spent provider. The hold is half open: one call per held deployment is let through when its wait is over (TRICKLE_SECONDS, doubling per failed
    probe up to TRICKLE_MAX_SECONDS: `trickle_outcome`) so the mark sees fresh evidence (and never a call that has a pin, `_pinned_call`); a lane whose every link is marked,
    or whose other links are all spent or held, holds none (the last live link is never skipped). The mark's own
    clearing rules (dwell, restore margin, max age: `latency_plan.failing_verdict`) end the hold. One journal line per change. Fails open: on any error the list is returned whole.

    "Another link is usable" is judged on the lane's books, but what is left for ONE request is narrower: a reader's bar (`reader_bar`), a key at its
    limit, a context window, a link it already tried. So a marked link this filter holds out is counted on the request's `fl_chain` record
    (`FAILING_SKIPPED`), and a walk that then found nothing else (`open_failing`, lane_wait) is walked once more with the marked links let in
    (`FAILING_OPEN`): a marked link is the request's last resort, never a reason to refuse it. Measured 2026-11-09: a reviewer asked for a reader
    rated 71+, which left two groups of `review` - one model paced to 20 calls a day and one marked failing - and the mark was kept because the
    lane's unrated links were usable; 355 requests in 3.5 h were refused in about 5 s each with no call sent."""
    try:
        if live_timeout is None:
            return list(deployments)
        now = time.time() if now is None else now
        lane = re.sub(r"-fb\d+$", "", str(group or ""))
        held = live_timeout.failing_links(group, now)
        record = chain_record(request_kwargs)
        opened = bool(record is not None and record.get(FAILING_OPEN))
        for name in [name for name in _FAILING_SAID if name[0] == lane and name[1] not in held]:
            del _FAILING_SAID[name]
            _trickle_release(*name)
            print("quota_gate: hold %s %s ends - it no longer fails its calls on the lane" % name)
        usable = None
        kept = []
        for deployment in deployments:
            model = str(((deployment or {}).get("litellm_params") or {}).get("model") or "")
            if model not in held:
                kept.append(deployment)
                continue
            if not _FAILING_SAID.get((lane, model)):
                _FAILING_SAID[(lane, model)] = True
                print("quota_gate: hold %s %s - it fails its recent calls on the lane (`model-plan --adapt`); one probe call per deployment every %d s (doubling while "
                      "it fails, up to %d s) still goes there, the rest to the next link" % (lane, model, TRICKLE_SECONDS, TRICKLE_MAX_SECONDS))
            if usable is None:
                usable = _other_link_usable(group, held, spent, now)
            if opened or not usable:
                kept.append(deployment)                         # the request's last resort, or the lane's last live link
            elif not _pinned_call(request_kwargs) and _trickle_due(lane, deployment, now, request_kwargs):
                kept.append(deployment)                         # the probe
            elif record is not None:
                record[FAILING_SKIPPED] = int(record.get(FAILING_SKIPPED) or 0) + 1
        return kept
    except Exception:                                       # noqa: BLE001 - the mark may only ever remove a link on positive evidence
        return list(deployments)


FAILING_SKIPPED = "failing_skipped"    # on a request's `fl_chain`: marked links `failing_filter` held out of its walk
FAILING_OPEN = "failing_open"          # on a request's `fl_chain`: its walk lets the marked links in (`open_failing`)


def chain_record(request_kwargs):
    """The request's `fl_chain` record (chain_deadline's), or None."""
    kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    for name in ("litellm_metadata", "metadata"):
        meta = kwargs.get(name)
        state = meta.get("fl_chain") if isinstance(meta, dict) else None
        if isinstance(state, dict):
            return state
    return None


def open_failing(state):
    """True when a request's walk held out a link marked failing and has not yet been walked with them: the record now lets them in, and the
    caller walks once more. False otherwise (nothing was held out for a mark, or the marked links were already in)."""
    if not isinstance(state, dict) or state.get(FAILING_OPEN) or not state.get(FAILING_SKIPPED):
        return False
    state[FAILING_OPEN] = True
    return True


_POOL_BY_ID = {}                       # router deployment id -> its pool (key env name, upstream model): what a success or failure event of that deployment is filed under
_ROUTE_BY_ID = sys.modules["free_llm_quota_holds"].__dict__.setdefault("routes", {})   # router deployment id -> its route string: what an event LiteLLM never made (`learn_open_failure`) is built from; shared like HOLDS
_GATES = sys.modules["free_llm_quota_holds"].__dict__.setdefault("gates", [])   # the proxy's QuotaGate (the one LiteLLM calls back), for the failures the router sees and LiteLLM does not log


def deployment_pool(deployment):
    """`((key env name, upstream model), basket)` of one router deployment, from its LiteLLM params; the pool is None without a model.
    The ONE derivation of a pool from a route string: the filter, the check as a call starts, the holds and (through `event_pool`) the events that end a call
    all come here, so a call that was counted at its start is found again at its end. The route is the deployment's own `litellm_params.model`, whose provider
    prefix is taken off once - the model of a LiteLLM event has had it taken off already, and taking it off again turns `openai/openai/gpt-oss-x` into `gpt-oss-x`."""
    params = (deployment or {}).get("litellm_params") or {}
    model = str(params.get("model") or "")
    basket = provider_map.basket_of_params(params)
    upstream = provider_map.upstream_id(params) if model else ""         # `identity.upstream_id`: the prefix its provider writes, taken off once
    pool = (_key_name(params.get("api_key")), upstream) if upstream else None
    ident = ((deployment or {}).get("model_info") or {}).get("id")
    if pool is not None and ident and pool[0] != "-":
        _POOL_BY_ID[str(ident)] = pool
        _ROUTE_BY_ID[str(ident)] = model
    return pool, basket


def event_pool(kwargs, params=None):
    """The pool of a LiteLLM success or failure event, found the way the deployment it came from is: by the deployment's id when the filter or the check has
    seen it, else by its route string (`litellm_params.metadata.deployment`, the full `openai/openai/gpt-oss-x` of the config) through `deployment_pool`. Only an
    event that carries neither (a test's, an old shape) is read from its `model`, which LiteLLM has already stripped of the provider prefix, and is then
    stripped no further than the pool rule says."""
    kwargs = kwargs or {}
    params = params or kwargs.get("litellm_params") or {}
    info = params.get("model_info") or {}
    ident = str(info.get("id") or "")
    if ident and ident in _POOL_BY_ID:
        return _POOL_BY_ID[ident]
    route = (params.get("metadata") or {}).get("deployment")
    if route:
        pool, _basket = deployment_pool({"litellm_params": {"model": route, "api_base": params.get("api_base") or kwargs.get("api_base") or "",
                                                            "api_key": params.get("api_key") or kwargs.get("api_key")}, "model_info": info})
        if pool is not None:
            return pool
    model = str(kwargs.get("model") or params.get("model") or "")
    return pool_of(_event_provider(kwargs, params), model, kwargs.get("api_key") or params.get("api_key"))


def _event_provider(kwargs, params):
    """This file's name (`_name`) of the provider a success or failure event came from: the deployment's (`basket_of_params` of the address and the
    route the event names, else `_route_basket`), else the label LiteLLM carried when the registry knows it as one provider; '' when nothing proves
    one. Never the head of a model string by itself: twenty providers share `openai/`, and that head named none of them."""
    kwargs, params = kwargs or {}, params or {}
    basket = provider_map.basket_of_params({"model": str(kwargs.get("model") or params.get("model") or ""),
                                            "api_base": params.get("api_base") or kwargs.get("api_base") or ""}) or _route_basket(params)
    if not basket:
        label = identity.carried_provider(params, kwargs)
        basket = provider_map.basket_of(label) if label and not provider_map.is_generic(label) else None
    if not basket:                                      # identity's rule for a route alone: an unknown prefix as written, a generic one nobody
        basket = provider_map.deployment_basket({"model": str((params.get("metadata") or {}).get("deployment") or kwargs.get("model") or "")}) or None
    return _name(basket) if basket else ""


def _meter_state(deployment, now):
    """`(pool, caps)` of a deployment: the limits the counter holds it to (`pool_limits.caps`), remembered for the holds list. `(None, {})` when there are none or
    anything fails: the counter fails open."""
    try:
        if call_meter is None or pool_limits is None:
            return None, {}
        pool, basket = deployment_pool(deployment)
        if pool is None:
            return None, {}
        caps = pool_limits.caps(pool[0], basket, now, model=pool[1])
        call_meter.see(pool[0], pool[1], caps)
        return pool, caps
    except Exception:                                       # noqa: BLE001 - no verdict, nothing held
        return None, {}


def meter_block(deployment, now=None):
    """The `call_meter.Block` that keeps a call to this deployment from being sent now (its key is at the account's limit, or its model at its learned
    one), else None. Reads only; fails open (no module, no reading, no limit)."""
    now = time.time() if now is None else now
    pool, caps = _meter_state(deployment, now)
    try:
        return call_meter.blocked(pool[0], pool[1], caps, now) if pool and caps else None
    except Exception:                                       # noqa: BLE001
        return None


def meter_label(block):
    return hold_label((block.key, block.model))


def is_meter_label(label, now=None):
    """True when `label` (a key of `spent_now`'s answer) is a hold of the account counter: a key or a model at its limit, whose end is exact and at most a
    minute and a second away - not a hold after a provider's 429, whose end is a guess, and not a model at its day's pace, whose end can be an hour away
    (`lane_wait` counts it far like a 429's)."""
    now = time.time() if now is None else now
    try:
        return call_meter is not None and any(meter_label(block) == label and block.kind != "day" for block in call_meter.holds(now))
    except Exception:                                       # noqa: BLE001
        return False


def meter_why(block):
    return "%s: %s, held until %s" % (block.key, block.why, time.strftime("%H:%M:%S UTC", time.gmtime(block.until)))


def one_key_each(entries, now):
    """`entries` (`meter_filter`'s `(deployment, pool, caps, block)`, none held) with one deployment per set of key twins: the rows of one route,
    address and weight under a provider's first key and its other keys (`key_slots.slot_of` of the pool's key name; `gateway_store.key_twins` wrote
    them) are one choice, and the key that started the fewest calls in the last minute takes it (ties: the first key first). The calls of a group
    therefore spread over its keys by what each has left, and a list left on one key is reserved on it, as with one key. Anything else is untouched."""
    if _keys is None or call_meter is None or len(entries) < 2:
        return entries
    sets = {}
    for entry in entries:
        deployment, pool = entry[0], entry[1]
        if not pool or pool[0] == "-" or pool[0].startswith("key:"):
            continue
        first, slot = _keys.slot_of(pool[0])
        params = (deployment or {}).get("litellm_params") or {}
        base = str(params.get("api_base") or "")
        base = _keys.first_value(base, slot, os.environ) if slot > 1 else base     # another account's address (its own id in it) read as the first's
        sets.setdefault((first, pool[1], str(base).rstrip("/"), str(params.get("weight"))), []).append((slot, entry))
    drop = set()
    for members in sets.values():
        if len({slot for slot, _entry in members}) < 2:
            continue
        best = min(members, key=lambda member: (call_meter.calls(member[1][1][0], call_meter.ACCOUNT, now), member[0]))
        drop.update(id(entry) for _slot, entry in members if entry is not best[1])
    return [entry for entry in entries if id(entry) not in drop] if drop else entries


def meter_filter(deployments, now=None):
    """`(kept, blocks)`: `deployments` without the ones whose key is at its account limit or whose model is at its learned one, and `{(key, model): Block}` of
    what was taken out. When every deployment that is left is on one key the call that is about to be sent takes a place on it (`call_meter.reserve`, the
    check and the place in one step); a list that mixes keys cannot say which the router will pick and takes none. One journal line when a hold begins;
    one count per key and candidate list in the counter's `held`. Fails open: on any error the list is returned whole."""
    now = time.time() if now is None else now
    try:
        entries = []
        for deployment in deployments:
            pool, caps = _meter_state(deployment, now)
            block = call_meter.blocked(pool[0], pool[1], caps, now) if pool and caps else None
            entries.append((deployment, pool, caps, block))
        kept = one_key_each([entry for entry in entries if entry[3] is None], now)
        blocks = {(entry[3].key, entry[3].model): entry[3] for entry in entries if entry[3] is not None}
        keys = {entry[1][0] if entry[1] and entry[2] else None for entry in kept}
        if kept and len(keys) == 1 and None not in keys:
            models = {entry[1][1] for entry in kept}
            model = next(iter(models)) if len(models) == 1 else ACCOUNT_MODEL
            caps = kept[0][2] if model != ACCOUNT_MODEL else {k: v for k, v in kept[0][2].items() if k.startswith("account_")}
            block = call_meter.reserve(next(iter(keys)), model, caps, now)
            if block is not None:                           # another request took the last place between the check and here
                blocks[(block.key, block.model)] = block
                kept = []
        for key in {block.key for block in blocks.values()}:
            call_meter.note_held(key)
        for name, block in blocks.items():
            if not _METER_SAID.get(name):
                _METER_SAID[name] = True
                print("quota_gate: hold %s %s for %d s until %s - %s" % (block.key, block.model, max(0, block.until - now),
                      time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(block.until)), block.why))
        active = {(block.key, block.model) for block in call_meter.holds(now)}
        for name in [k for k in _METER_SAID if k not in active]:     # said again only once the hold has really ended, not when a list has none of its links
            del _METER_SAID[name]
        return [entry[0] for entry in kept], blocks
    except Exception:                                       # noqa: BLE001 - the counter may only ever remove a deployment on positive evidence
        return list(deployments), {}


def key_wait(request_kwargs):
    """Seconds the caller of a request may wait in the filter for a counter's hold to end (`caller_classes` `key_wait`: an agent 10, the rest KEY_WAIT)."""
    try:
        import callers
        value = callers.class_policy(request_kwargs if isinstance(request_kwargs, dict) else {}).get("key_wait")
    except Exception:                                       # noqa: BLE001 - no reading of the class: the wait every caller had
        return KEY_WAIT
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else KEY_WAIT


async def meter_gate(deployments, sleep=asyncio.sleep, clock=time.time, wait_max=None):
    """`meter_filter`, and when it would leave NO deployment because the counter holds them all, a wait of up to `wait_max` seconds (KEY_WAIT when None; the
    caller's class says it, `key_wait`) for the slot that opens first (once: then the list is whatever the second look leaves). The wait is here, in the filter
    the router awaits before it picks a deployment, and not in `async_pre_call_check`, which runs inside the router's concurrency slot."""
    kept, blocks = meter_filter(deployments, clock())
    if kept or not blocks:
        return kept
    wait = min(block.until for block in blocks.values()) - clock()
    if wait > (KEY_WAIT if wait_max is None else wait_max):
        return kept
    await sleep(max(0.0, wait) + 0.05)
    return meter_filter(deployments, clock())[0]


METER_WAIT_SAY_S = 1.0             # a counter wait at least this long has its journal line (a shorter one is only on the spend-log row)


def note_meter_wait(group, request_kwargs, seconds):
    """`meter_gate`'s wait, recorded where the request's latency is read: `chain_deadline.note_wait(..., "meter", in_link=True)` stamps it on the spend log
    and moves the attempt's start past it (the filter runs inside the attempt), and a wait of METER_WAIT_SAY_S or more says one journal line. chain_deadline
    is asked only when the proxy loaded it (it imports this module, so this one never imports it). Never raises."""
    try:
        chain = sys.modules.get("chain_deadline")
        if chain is not None and hasattr(chain, "note_wait"):
            chain.note_wait(request_kwargs, "meter", seconds, in_link=True)
        if seconds >= METER_WAIT_SAY_S:
            import callers
            print("quota_gate: waited %.1f s in the filter for a held counter slot of %s (%s)"
                  % (seconds, group, callers.alias_of(request_kwargs if isinstance(request_kwargs, dict) else {}) or "no key alias"))
    except Exception:                                       # noqa: BLE001 - the record never costs the call
        pass


def count_call(deployment, clock=time.time):
    """Count the call that is starting on its key and model (`call_meter.start`); the place the filter held for it, if any, is the one it takes. Never raises."""
    try:
        now = clock()
        pool, _caps = _meter_state(deployment, now)        # also tells the counter what the key is held to, so a hold can be listed before the next filter
        if pool is not None:
            call_meter.start(pool[0], pool[1], now)
    except Exception:                                       # noqa: BLE001 - the call matters more than its count
        return


def _epoch_of(raw, now):
    """A reset given as a number: milliseconds or seconds since the epoch, else seconds from now."""
    raw = _number(raw)
    if raw is None or raw <= 0:
        return None
    return raw / 1000.0 if raw > 1e11 else raw if raw > 1e9 else now + raw


def hold_hint(provider, text, headers, now):
    """The epoch a 429 says its limit lifts, else None. Google: `retryDelay`; a per-day quota (`PerDay`) holds until that
    reset, else the next midnight of the provider's day, never past HOLD_DAY_MAX; any other hint is capped at HOLD_MAX.
    OpenRouter: `X-RateLimit-Reset` in the body. Headers (lower-case names): `retry-after`, `x-ratelimit-reset`.

    A `Retry-After` (the header, or the body's `retry_after_seconds` where the header did not reach us) is the provider saying exactly
    when its window reopens: the hold lasts that long, not the 15 minutes any other hint is capped at, never past HOLD_DAY_MAX (a
    window that resets at 00:00 UTC is hours away, and asking again every 15 minutes only collects more 429s)."""
    text, headers = text or "", headers or {}
    until = None
    exact = False
    found = RETRY_DELAY_RE.search(text)
    if found:
        until = now + float(found.group(1))
    else:
        found = RESET_HEADER_RE.search(text)
        until = _epoch_of(found.group(1), now) if found else None
    if until is None:
        until = _epoch_of(headers.get("retry-after"), now)
        if until is None:
            found = RETRY_AFTER_BODY_RE.search(text)
            until = _epoch_of(found.group(1), now) if found else None
        exact = until is not None
    if until is None:
        until = _epoch_of(headers.get("x-ratelimit-reset"), now)
    if exact and not PER_DAY_RE.search(text):
        return min(until, now + HOLD_DAY_MAX)
    if PER_DAY_RE.search(text):
        if until is None or until <= now:
            until = day_window.day_window(provider, now)[1]                # the end of the provider's own day
        return min(until, now + HOLD_DAY_MAX)
    return None if until is None else min(until, now + HOLD_MAX)


def _window_of(text):
    """`day` or `minute` for the first window a text names (`per-day`, `PerMinute`, `daily`), else None."""
    found = WINDOW_RE.search(text or "")
    return None if not found else ("day" if (found.group(2) or found.group(1)).lower() in ("day", "daily") else "minute")


def limits_from_429(text, headers=None):
    """{unit: {window: value}} for every limit a 429 names, else {} - unit `requests` | `tokens`, window `minute` | `day`, value what
    the provider says the limit IS (0 included: the plan does not give the model). Three shapes, any provider: a QuotaFailure
    (`quotaId` + `quotaValue`; no value is 0), "<requests|tokens> per <day|minute> ...: Limit N", and an `X-RateLimit-Limit[-requests|-tokens]` header
    (or one a body carries) whose window the text names. The first figure for a unit and window stands. Headers: lower-case names."""
    text, headers, out = text or "", headers or {}, {}

    def put(unit, window, value):
        if window:
            out.setdefault(unit, {}).setdefault(window, int(value))
    for quota_id, value in GOOGLE_QUOTA_RE.findall(text):       # a violation closed by `}`; protobuf leaves a value of 0 out
        put("tokens" if "token" in quota_id.lower() else "requests", "day" if "PerDay" in quota_id else "minute" if "PerMinute" in quota_id else None, value or 0)
    for unit in ZERO_LIMIT_RE.findall(text):                    # a body cut short loses its details but not its message: a zero is a zero in any window
        put(unit.lower() + "s", "day", 0)
    for unit, window, value in WORDS_LIMIT_RE.findall(text):
        put(unit.lower() + "s", window.lower(), value)
    named = list(HEADER_LIMIT_RE.findall(text))
    named += [(name[len("x-ratelimit-limit-"):].rstrip("s"), str(value)) for name, value in headers.items()
              if name.startswith("x-ratelimit-limit") and str(value).isdigit()]
    for unit, value in named:
        put((unit or "request") + "s", _window_of(text), value)
    return out


def hold_on_429(pool, now, until=None):
    """Hold `pool` after a 429 from it; `(length, until)` when the hold changed, None for a 429 that was already in flight
    when the hold began. `until` is what the 429 itself said (`hold_hint`); a hold already as long is left alone. Without
    one, a 429 within one step after the hold ended is the model still failing: the step doubles; a later one (or the
    first) starts again at HOLD_FIRST."""
    row = HOLDS.get(pool)
    step = HOLD_FIRST
    if until is not None:
        until = max(until, now + 1.0)
        if row and until <= row[0] + 1.0:
            return None
    else:
        if row and now < row[0]:
            return None
        if row and now - row[0] <= row[1]:
            step = min(row[1] * 2, HOLD_MAX)
        until = now + step
    HOLDS[pool] = (until, step)
    return until - now, until


def hold_refused(pool, now, until, why):
    """Hold `pool` until `until` because its account refused the model (`plan_limits.model_refusal`); True when the hold is new. The
    planner's next run leaves the model out (`plan_limits.refuse`); this keeps it out of the candidate lists until then."""
    row = HOLDS.get(pool)
    if row and (row[0] >= until - 1.0 or (len(row) > 2 and now < row[0])):
        return False                                         # held as long already, or refused already: a burst of refused calls says it once
    HOLDS[pool] = (until, until - now, why)
    return True


def quota_models(text, own):
    """The models other than `own` that a 429 names as the owner of the quota it refused (Google: a QuotaFailure's `quotaDimensions.model`, "limit: 20, model: x"),
    in the order they appear. Measured 2026-11-03: the 429 of `gemini-3.5-flash` names `gemini-3.6-flash`, the two share one daily quota."""
    own = str(own or "").lower()
    out = []
    for name in QUOTA_MODEL_RE.findall(text or ""):
        name = name.rstrip(".")
        if name and name.lower() != own and name not in out:
            out.append(name)
    return out


def _stream_opening(error):
    """True when `error` was raised while the router opened a stream (`CustomStreamWrapper.fetch_stream`, which `Router._acompletion` awaits for the first
    chunk): LiteLLM 1.99 runs no failure callback for it (measured on 104 with a fake provider answering 429: the callback ran for a call that was not streamed
    and for a stream iterated without the router, never for a streamed call through the router)."""
    tb = getattr(error, "__traceback__", None)
    while tb is not None:
        if tb.tb_frame.f_code.co_name == "fetch_stream":
            return True
        tb = tb.tb_next
    return False


async def learn_open_failure(error, deployment_id=None):
    """A failure the router saw while opening a stream, which LiteLLM never reports to a callback: handed to the proxy's gate as the event LiteLLM would have
    made (the route of the deployment that failed, the exception), so the 429 holds its model, the call leaves flight and the key's health counts it. The
    deployment is the id the router stamped on the exception (`failed_deployment_id`) as the filter had seen it (`_POOL_BY_ID`). True when it was handed over."""
    try:
        ident = str(deployment_id or getattr(error, "failed_deployment_id", "") or "")
        route = _ROUTE_BY_ID.get(ident)
        if not _GATES or not route or getattr(error, "_rig_quota_learned", False) or not _stream_opening(error):
            return False
        prefix, _, model = route.partition("/")
        if not model:
            prefix, model = "", route
        params = {"api_base": "", identity.PROVIDER_FIELD: prefix, "model_info": {"id": ident}, "metadata": {"deployment": route}}
        kwargs = {"model": model, identity.PROVIDER_FIELD: prefix, "litellm_params": params, "exception": error,
                  "traceback_exception": "".join(traceback.format_exception(error))[-4000:]}
        await asyncio.to_thread(_GATES[0]._learn_from_failure, kwargs)
        return True
    except Exception:                                       # noqa: BLE001 - learning is a bonus
        return False


def hold_released(pool):
    """Forget `pool` after a success; True when it was held (or had a step to forget)."""
    return HOLDS.pop(pool, None) is not None


def _hold_why(pool, row):
    return row[2] if len(row) > 2 else "%s answered 429, held until %s" % (pool[1], time.strftime("%H:%M UTC", time.gmtime(row[0])))


def holds_now(now):
    """{label: (until, why, False)} for every hold still running; one a whole step past its end is dropped."""
    for pool in [p for p, row in HOLDS.items() if row[0] + row[1] <= now]:
        del HOLDS[pool]
    out = {hold_label(p): (row[0], _hold_why(p, row), False) for p, row in list(HOLDS.items()) if now < row[0]}
    try:
        for block in (call_meter.holds(now) if call_meter is not None else ()):          # a key at its account limit: held until its oldest call leaves the minute
            label = meter_label(block)
            if label not in out or out[label][0] < block.until:                 # a model held by a 429 and by its learned limit: the later end stands
                out[label] = (block.until, meter_why(block), False)
    except Exception:                                       # noqa: BLE001 - the counter's holds are a bonus: the 429 holds and every other book stand without them
        pass
    return out


def publish_holds(now=None, path=None):
    """Write the holds still running to HOLDS_FILE (atomically; pid and time inside), so a script outside the proxy -
    `model-cooldowns --json`, which `model-usage-json` carries to the dispatcher - sees what the router's memory holds.
    Called when a hold changes and once when the proxy loads (an empty list is an answer: nothing held). Never raises.
    Only key env var NAMES and upstream model names are written, never a key."""
    now = time.time() if now is None else now
    path = path or HOLDS_FILE
    try:
        rows = [dict({"key": pool[0], "model": pool[1], "until": round(row[0], 1), "step": row[1]}, **({"why": row[2]} if len(row) > 2 else {}))
                for pool, row in sorted(HOLDS.items()) if now < row[0]]
        rows += [{"key": block.key, "model": block.model, "until": round(block.until, 1), "step": 0, "why": block.why}
                 for block in (call_meter.holds(now) if call_meter is not None else ())]
        gateway_store.write_json(path, {"version": 1, "pid": os.getpid(), "written": round(now, 1), "holds": rows,
                                        "meter": call_meter.snapshot(now) if call_meter is not None else {},
                                        "days": call_meter.days(now) if call_meter is not None else {}})
    except Exception:                                       # noqa: BLE001 - publishing is a bonus, the hold itself stands
        pass


def restore_days(now=None, path=None):
    """Take back the day counts the proxy published before it restarted (`call_meter.restore_days`): a restart inside a provider's day must not hand a
    model its day's limit again. Never raises: without them the day is counted from the restart on (fails open)."""
    try:
        data = gateway_store.read_json(path or HOLDS_FILE, None)
        if call_meter is not None and isinstance(data, dict):
            call_meter.restore_days(data.get("days"), time.time() if now is None else now)
    except Exception:                                       # noqa: BLE001
        pass


def deployment_links(model_list, now=None, holds=None, spent=None):
    """{alias: [row per deployment, in config order]} - what keeps each deployment of every alias out, from the
    router's own config (`model_list`: the parsed config.yaml list) and the two things that keep one out: a hold
    published by the proxy (`holds`: the rows of HOLDS_FILE) and a provider that is spent (`spent`: `spent_now()`).
    A row is `{"model", "provider", "until", "why", "kind"}`; `until` is 0 and `kind` "" for a deployment nothing
    holds. Nothing here names a provider: the provider, the pool (key env var NAME, upstream model) and the free route
    come from the helpers the router's own gate uses."""
    now = time.time() if now is None else now
    held = {(row.get("key"), row.get("model")): row for row in (holds or []) if now < (_number(row.get("until")) or 0)}
    spent = spent if spent is not None else spent_now(now)
    out = {}
    for entry in model_list or []:
        params = (entry or {}).get("litellm_params") or {}
        deployment = {"litellm_params": {"model": params.get("model"), "api_base": params.get("api_base")}, "model_info": (entry or {}).get("model_info")}
        provider, free = provider_of(deployment)
        key = str(params.get("api_key") or "")
        key = key.split("os.environ/", 1)[1] if key.startswith("os.environ/") else "-"
        pool = pool_of(provider, params.get("model"), key)
        model = pool[1] if pool else str(params.get("model") or "")
        row = {"model": model, "provider": provider, "until": 0, "why": "", "kind": ""}
        hit = spent.get(provider)
        if hit and holds_row(hit, provider, free, deployment):
            row.update(until=hit[0], why=hit[1], kind="spent")
        for name, why in (((key, model), "a 429 held it"), ((key, ACCOUNT_MODEL), "the key is at its account limit")):
            pooled = held.get(name)
            if pooled and pooled["until"] > row["until"]:
                row.update(until=pooled["until"], why=pooled.get("why") or why, kind="held")
        out.setdefault(str((entry or {}).get("model_name") or ""), []).append(row)
    return out


def spent_402_why(row):
    """The sentence for a `quota_402` row: what the gate journals and what the quota state keeps as the window's `hold_why`."""
    what = "the owner has to act" if row.get("kind") == "needs_owner" else "a budget spent" if row.get("budget") else "an allowance spent"
    return "HTTP 402, %s (%s)" % (what, row["source"])


def _wider(old, new):
    """The record of one provider that two baskets of it spent: the one of the wider scope; two records of different scopes (a free band and a paid window)
    hold the whole account until the later of the two ends."""
    if quota_state is None or quota_state.scope(old) == quota_state.scope(new):
        return new if quota_state is None or quota_state.scope(new) == "all" or new[0] > old[0] else old
    if "all" in (quota_state.scope(old), quota_state.scope(new)):
        return old if quota_state.scope(old) == "all" else new
    return (max(old[0], new[0]), "%s; %s" % (old[1], new[1]), False, False)


def spent_now(now=None, quota=None, policy=None, pstate=None, state=None):
    """{provider: (until epoch, why, free_only[, paid_only])} for every provider known to be out until its reset; `quota_state.scope` reads what a record holds out.

    `quota` is `{basket: row}` of the quota state (the file when None); the paths are parameters so a test can point
    them at a fixture. A reading that cannot be made leaves its provider out of the answer - which is what "fail open" means here.
    """
    now = time.time() if now is None else now
    out = {}
    try:
        rows = quota_rows(quota)
        hits = quota_state.spent_all(now, rows) if quota_state is not None else {}
    except Exception:                                       # noqa: BLE001 - no verdict, nothing removed
        rows, hits = {}, {}
    for basket, (until, why, free_only, *rest) in hits.items():
        provider = _name(basket)
        found = (until, "%s (%s)" % (why, basket), bool(free_only), bool(rest and rest[0]))
        out[provider] = _wider(out[provider], found) if provider in out else found
    paused_free = set(_paused(policy or POLICY_FILE, free_only=True))
    for basket, until in _paused(policy or POLICY_FILE).items():
        if now >= until:
            continue
        free_only = basket in paused_free
        provider = _name(basket)
        if provider not in out:
            out[provider] = (until, "paused in providers.yaml (%s)" % basket, free_only)
    try:
        pending = quota_402(now, pstate, state, rows)
    except Exception:                                       # noqa: BLE001 - no verdict, nothing removed
        pending = {}
    for basket, row in pending.items():
        provider = _name(basket, row["provider"])
        if provider not in out:
            out[provider] = (row["retry_at"], spent_402_why(row), False)
    out.update(holds_now(now))
    return out


def provider_spent(basket, model="", spent=None, now=None):
    """`(until epoch, why)` when a direct call to `basket`/`model` would hit a provider known to be spent, else
    None. For the scripts that talk to a provider without the router (probes, scorers, the context bench):
    the router's gate cannot reach them, and they asked a spent band the same questions it did.
    Fails open: no verdict is None.
    """
    try:
        spent = spent if spent is not None else spent_now(now)
        basket, model = str(basket or ""), str(model or "")
        provider = _name(basket)
        hit = spent.get(provider)
        if not hit:
            return None
        klass, source = provider_map.row_price_class({"provider": basket, "id": model})     # the id alone: no price is known to such a caller
        if not holds(hit, provider_map.free_route_of(basket, model), provider_map.costs_nothing(klass, source), source == "marker",
                     provider.startswith(HOLD_TAG)):
            return None
        return hit[0], hit[1]
    except Exception:                                       # noqa: BLE001
        return None


def provider_of(deployment, now=None):
    """(provider, is_free_route) of one router deployment, from its LiteLLM params. A deployment whose model is held
    answers with the hold's key from `spent_now`, so `keep` drops it and `lane_wait` reads when it returns."""
    now = time.time() if now is None else now
    params = (deployment or {}).get("litellm_params") or {}
    basket = provider_map.basket_of_params(params)        # the endpoint first: twenty providers share `openai/`, and their head names none of them
    provider = _name(basket) if basket else provider_map.deployment_basket(params)     # else identity's rule: an unknown prefix as written, a generic one nobody
    if HOLDS:
        pool = deployment_pool(deployment)[0]
        if pool in HOLDS and now < HOLDS[pool][0]:
            return hold_label(pool), False
    block = meter_block(deployment, now)                          # a key at its account limit is held like a model after a 429
    if block is not None:
        return meter_label(block), False
    return provider, provider_map.free_route(params)      # a free route: registry data, no suffix in code


def holds(hit, free_route, free_row, marker, hold):
    """`quota_state.holds`, with the rule it had before it existed when that module cannot be imported (a free band holds the free routes, any other record
    the account but its vendor-marked rows)."""
    if quota_state is not None:
        return quota_state.holds(hit, free_route, free_row, marker, hold)
    return bool(free_route) if hit[2] else bool(free_route or hold or not marker)


def free_row_event(params, now=None):
    """True when the deployment a failure event came from is a free row of a PAID account: written with price class free (`model_info.price_class`, the identity
    layer's answer, stamped by the planner) on an account the owner's paid switch names (`paid:`, read as the planner reads it). Such a row costs the account
    nothing, so what it is refused for is its own limit and not the account's balance; a free row of an account that is free as a whole is not this - a spent
    balance there is the whole account's (measured 2026-10-06, a free account answered every model "insufficient balance")."""
    info = (params or {}).get("model_info")
    if not isinstance(info, dict) or info.get("price_class") != identity.FREE or pool_limits is None or lane_policy is None:
        return False
    paid = lane_policy.paid_accounts(lane_policy.normalise(dict(pool_limits.policy(now))))
    basket = provider_map.basket_of_params(params) or _route_basket(params)          # as `learn_balance` names the account
    return bool(basket) and bool(provider_map.names_of(basket) & paid)


def holds_row(hit, provider, free_route, deployment):
    """True when the spent record `hit` of `provider` keeps this deployment out: by the record's scope (`quota_state.holds`; a free band holds the free rows,
    a window of money or of a paid budget the priced and included ones, any other window the account but the rows its vendor marks free) and never by
    a hold (a key at its limit, a model after a 429), which holds a free row as it holds any other. Which row is free is its price class alone
    (`provider_map.entry_price_class`: the class the planner stamped, `identity.costs_nothing`), the planner's own answer for the same row."""
    klass, source = provider_map.entry_price_class(deployment)
    return holds(hit, free_route, provider_map.costs_nothing(klass, source), source == "marker", provider.startswith(HOLD_TAG))


def keep(deployment, spent, now=None):
    """False when this deployment belongs to a provider that is spent and the record's scope holds it (a free row of an account whose window is
    money or a paid budget stays, so does a vendor-marked one of an account spent as a whole)."""
    provider, free = provider_of(deployment, now)
    hit = spent.get(provider)
    if not hit:
        return True
    return not holds_row(hit, provider, free, deployment)


class QuotaGate(CustomLogger):
    def __init__(self):
        super().__init__()
        self._read_at = 0.0
        self._spent = {}
        self._said = {}                                      # provider -> True while it was last said spent
        self._learned = {}                                   # provider -> (until, why, free_only) from a 429 body
        self._balance = {}                                   # provider -> (basket, when) of a learned balance refusal
        self._published = 0.0                           # when the holds file was last written by `_verdict`
        self._limits = {}                                    # pool -> (the limits its last 429 named, when): an unchanged one costs no file read
        self._kinds = {}                                     # pool -> the allowance kind its last refusal named: an unchanged one costs no file read
        self._refused = {}                                   # pool -> until when its account's refusal of the model is on file: a burst writes once
        _GATES[:] = [self]
        # A fresh proxy publishes at once: until it does, the holds file names the dead pid and the dispatcher
        # refuses every tick ("the gateway has not said"), for as long as no hold changes - hours on a quiet night.
        # Only the proxy itself: model-cooldowns, model-plan, llm-stats and model-daily-cap import this module too,
        # and their pid in the file would read as "the proxy restarted and has not published".
        if os.path.basename(sys.argv[0] if sys.argv else "") == "litellm":
            try:
                restore_days()                               # before the first publish overwrites what the last proxy counted
                publish_holds()
            except Exception:
                pass

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        """A 429 that says the OpenRouter day band is spent closes it at once, without waiting for the
        credits file (15 minutes old at worst - the band went from 779 left to 0 between two reads).

        The learning writes files under locks that can wait seconds, so it runs in a worker thread: the event loop
        that serves every request never waits on a lock or an fsync."""
        await asyncio.to_thread(self._learn_from_failure, kwargs)

    def _learn_from_failure(self, kwargs):
        try:
            kwargs = kwargs or {}
            params = kwargs.get("litellm_params") or {}
            try:
                kwargs["exception"]._rig_quota_learned = True     # the router's own report (`learn_open_failure`) then leaves this one alone
            except Exception:                               # noqa: BLE001 - no exception, or one that takes no attribute
                pass
            text = "%s %s" % (kwargs.get("exception") or "", kwargs.get("traceback_exception") or "")
            found = learn_429(str(kwargs.get("model") or params.get("model") or ""),
                              str(params.get("api_base") or kwargs.get("api_base") or ""), text, time.time())
            if found:
                self._learned[found[0]] = (found[1], "a 429 said the day's band is spent", True)
                self._read_at = 0.0                          # the next request re-reads and says so once
            # A free row (`free_row_event`: its price class is free) that says "insufficient balance" or "quota exceeded" is refused for ITS OWN allowance, which nobody
            # publishes: its (key, model) is held (`_hold_from`) and its limits are learned (`_learn_limits`); the account's priced rows stay in the candidate lists.
            spent = None if self._learn_refusal(kwargs, params, text) or free_row_event(params) else learn_balance(params, text, time.time())
            if spent and spent[0] not in self._learned:
                self._learned[spent[0]] = (spent[1], "a refusal said the account's balance is spent (until %s)"
                                           % time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(spent[1])), False)
                self._balance[spent[0]] = (provider_map.basket_of_params(params) or spent[0], time.time())
                self._read_at = 0.0
            lane = gone_lane(text)
            if not lane and "notfound" in text.lower() and re.search(r"\b404\b", text):   # the router adds the group's name later
                lane = str((params.get("metadata") or {}).get("model_group") or "") or None
            if lane:
                ask_lane_repair(lane, time.time())
            self._hold_from(kwargs, params, failed=True)
        except Exception:                                   # noqa: BLE001 - learning is a bonus
            pass
        try:
            trickle_outcome(kwargs, failed=True)            # a held deployment's probe failed: its next one waits twice as long
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if key_health is not None:
                key_health.on_failure(kwargs)               # a 401, or a 403 that says the KEY: one more count for its provider
        except Exception:                                   # noqa: BLE001
            pass

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        await asyncio.to_thread(self._release_on_success, kwargs)    # a released hold rewrites the holds file: off the loop

    def _release_on_success(self, kwargs):
        try:
            self._hold_from(kwargs or {}, (kwargs or {}).get("litellm_params") or {}, failed=False)
        except Exception:                                   # noqa: BLE001
            pass
        try:
            trickle_outcome(kwargs, failed=False)           # a held deployment's probe answered: its probes are every TRICKLE_SECONDS again
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if key_health is not None:
                key_health.on_success(kwargs)               # the key answered: its provider's refusals are over
        except Exception:                                   # noqa: BLE001
            pass

    def _hold_from(self, kwargs, params, failed, now=None):
        """A 429 from a model holds it (as long as the 429 says, else growing); any success from it ends the hold. Every end of a call, answered or
        failed, is counted as the call leaving flight, and a 429 that names no limit of its own is recorded with what the model was carrying."""
        now = time.time() if now is None else now
        provider = _event_provider(kwargs, params)
        pool = event_pool(kwargs, params)
        if pool is None:
            return
        if not failed:
            if call_meter is not None:
                call_meter.finished(pool[0], pool[1], now)
            if hold_released(pool):
                self._read_at = 0.0
                publish_holds()
                print("quota_gate: hold released %s %s after a success" % pool)
            return
        error = kwargs.get("exception")
        is_429 = (getattr(error, "status_code", None) == 429 or type(error).__name__ == "RateLimitError"
                  or str(error).startswith("litellm.RateLimitError"))
        carrying = call_meter.sample(pool[0], pool[1], now) if call_meter is not None and is_429 else None   # before the refused call leaves flight
        if call_meter is not None:
            call_meter.finished(pool[0], pool[1], now)
        if not is_429:
            return
        try:                                                # litellm keeps the upstream's headers here; `.response` is a stand-in
            headers = {str(k).lower(): v for k, v in dict(getattr(error, "litellm_response_headers", None) or {}).items()}
        except Exception:                                   # noqa: BLE001 - no headers is no hint
            headers = {}
        text = "%s %s" % (error, kwargs.get("traceback_exception") or "")
        hint = hold_hint(provider, text, headers, now)
        named = limits_from_429(text, headers)
        self._learn_limits(pool, provider, named, now)
        if carrying and not named and not spent_allowance(text) and not BALANCE_RE.search(text) and not PER_DAY_RE.search(text):
            self._learn_throttle(pool, provider, carrying, now)    # a 429 that names no limit: read what the model carried, against what it carried when it was answered
        self._learn_kind(pool, provider, text, now)
        changed = hold_on_429(pool, now, hint)
        if changed:
            self._read_at = 0.0
            publish_holds()
            print("quota_gate: hold %s %s for %d s until %s (429%s)"
                  % (pool[0], pool[1], changed[0], time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(changed[1])),
                     ", as the 429 said" if hint else ""))
        for other in (quota_models(text, pool[1]) if hint else ()):      # the quota the 429 names is another model's: that model is out until it lifts too
            held_pool = (pool[0], other)
            if hold_refused(held_pool, now, hint, "%s's 429 names its quota, held until %s" % (pool[1], time.strftime("%H:%M UTC", time.gmtime(hint)))):
                self._read_at = 0.0
                publish_holds()
                print("quota_gate: hold %s %s until %s (the 429 of %s names its quota)"
                      % (held_pool[0], held_pool[1], time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(hint)), pool[1]))

    def _learn_refusal(self, kwargs, params, text, now=None):
        """A refusal that says this account does not serve this ONE model (`plan_limits.model_refusal`: a 402 "not included in your plan",
        a 400 "no provider supported", a 404): the model is held out of every lane at once (`hold_refused`) and refused on its row of the
        plan-availability store, which the planner reads, for `plan_limits.REFUSED_HOLD`. The account stays open. True when it was one."""
        if plan_limits is None:
            return False
        error = kwargs.get("exception")
        why = plan_limits.model_refusal(getattr(error, "status_code", None), text)
        if not why:
            return False
        pool = event_pool(kwargs, params)
        memory = plan_limits.memory_refusal(text)            # a runtime with no memory to load the model: held while it refuses, keyless or not
        if pool is None or (pool[0] == "-" and not memory):  # no key: a refusal of the proxy itself, or a keyless runtime with rules of its own
            return True
        now = time.time() if now is None else now
        until = now + (plan_limits.MEMORY_HOLD if memory else plan_limits.REFUSED_HOLD)
        who = "its runtime" if memory else "its account"
        if hold_refused(pool, now, until, "%s refused it (%s)" % (who, why[:80])):
            self._read_at = 0.0
            publish_holds()
        if self._refused.get(pool, 0) > now:
            return True
        self._refused[pool] = until
        provider = provider_map.basket_of_params(params) or ""
        if plan_limits.update(lambda store: plan_limits.refuse(store, pool[0], pool[1], provider, why, now, hold=until - now)):
            print("quota_gate: %s %s is refused by %s until %s - %s; the account stays in the candidate lists"
                  % (pool[0], pool[1], who, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(until)), why[:120]))
        return True

    def _learn_limits(self, pool, provider, limits, now):
        """Write the limits a 429 named for `pool` to the one limits file (`plan_limits`); one journal line when they changed."""
        last = self._limits.get(pool)
        if not limits or plan_limits is None or (last and last[0] == limits and now - last[1] < plan_limits.REFRESH):
            return
        self._limits[pool] = (limits, now)
        seen = {}

        def learn(store):
            seen["store"] = store
            return plan_limits.record(store, pool[0], pool[1], provider, limits, now)
        if plan_limits.update(learn):
            store = seen["store"]
            print("quota_gate: limit learned %s %s %s%s" % (pool[0], pool[1], json.dumps(limits, sort_keys=True),
                  " - not on this plan" if plan_limits.unusable(store["models"].get("%s|%s" % pool)) else ""))

    def _learn_throttle(self, pool, provider, carrying, now):
        """Record what `pool` was carrying when a 429 refused it - the calls in flight and the calls of the last minute, the refused call included - in the
        learned-limits store (`plan_limits.record_throttle`), and say it when the limit read from the readings changes. The next call re-reads the store."""
        if plan_limits is None or pool[0] == "-":
            return
        if call_meter is not None:
            call_meter.refused(pool[0], pool[1], carrying[0], carrying[1])
        load = call_meter.load(pool[0], pool[1]) if call_meter is not None else None
        seen = {}

        def learn(store):
            before = (plan_limits.throttle_of(store, pool[0], pool[1], now) or {})
            seen["before"] = dict(before)
            changed = plan_limits.record_throttle(store, pool[0], pool[1], provider, carrying[0], carrying[1], now, load)
            seen["row"] = store["models"].get("%s|%s" % pool) or {}
            return changed
        if not plan_limits.update(learn):
            return
        if pool_limits is not None:
            pool_limits.forget_learned()
        now_in_force = model_throttle.active(seen.get("row"), now)
        held = (seen.get("row") or {}).get("throttle") or {}
        print("quota_gate: 429 recorded %s %s: %d in flight, %d calls in the last 60 s (%d readings)%s"
              % (pool[0], pool[1], carrying[0], carrying[1], len(held.get("samples") or []),
                 "; %s" % model_throttle.describe(held) if now_in_force and now_in_force != seen.get("before") else ""))

    def _learn_kind(self, pool, provider, text, now):
        """Record in the quota state which allowance kind a refusal names for `pool` (the registry's `adapter.kinds`: the text that
        means `free`, the text that means `paid`); a provider whose entry has none teaches nothing. One journal line per change."""
        patterns = provider_map.adapter(provider).get("kinds")
        kind = quota_state.kind_from_text(text, patterns) if quota_state is not None and patterns else None
        if kind is None or self._kinds.get(pool) == kind:
            return
        self._kinds[pool] = kind
        if quota_state.record_kind(pool[0], pool[1], kind, "refusal text", now, QUOTA_FILE):
            print("quota_gate: allowance kind learned %s %s: %s" % (pool[0], pool[1], kind))

    def _verdict(self):
        now = time.time()
        if now - self._read_at >= READ_EVERY:
            self._read_at = now
            if now - self._published >= PUBLISH_EVERY:       # only the proxy filters, so only the proxy writes the file
                self._published = now                        # (model-plan, probes import this module too: no write on import)
                publish_holds(now)
            try:
                self._spent = spent_now(now)
            except Exception:                               # noqa: BLE001 - no verdict, nothing filtered
                self._spent = {}
            for provider in [p for p, row in self._learned.items() if row[0] <= now]:
                del self._learned[provider]
            for provider, (basket, since) in list(self._balance.items()):
                if provider not in self._learned:
                    del self._balance[provider]
                elif balance_back(basket, since):            # the balance, read after the refusal, affords a call again
                    del self._learned[provider], self._balance[provider]
            for provider, row in self._learned.items():
                self._spent.setdefault(provider, row)
            for provider, hit in self._spent.items():
                if provider.startswith(HOLD_TAG):            # a hold has its own journal line, when it changes
                    continue
                if not self._said.get(provider):
                    self._said[provider] = True
                    print("quota_gate: %s is out of the candidate lists until %s - %s%s"
                          % (provider, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(hit[0])), hit[1], SCOPE_SAYS.get(quota_state.scope(hit) if quota_state else "all", "")))
            for provider in [p for p, said in self._said.items() if said and p not in self._spent]:
                self._said[provider] = False
                print("quota_gate: %s is back in the candidate lists" % provider)
        return self._spent

    async def async_filter_deployments(self, model, healthy_deployments, messages,
                                       request_kwargs=None, parent_otel_span=None):
        try:
            spent = self._verdict()
            kept = [d for d in healthy_deployments if keep(d, spent)] if spent else healthy_deployments
            kept = failing_filter(model, kept, request_kwargs=request_kwargs, spent=spent)                  # a link marked failing on its lane is held out, as a spent provider is (the lane's last live link excepted)
            kept = once_per_request(model, kept, request_kwargs)            # a deployment this request already tried in another group of its chain
            if call_meter is not None:
                began = time.time()
                kept = await meter_gate(kept, wait_max=key_wait(request_kwargs))      # the counter is read at once, not from the 20 s verdict
                note_meter_wait(model, request_kwargs, time.time() - began)
            if healthy_deployments and not kept:
                held_out(request_kwargs)
            return kept
        except Exception:                                   # noqa: BLE001 - never remove on an error
            return healthy_deployments

    async def async_pre_call_check(self, deployment, parent_otel_span=None):
        """The router calls this for the deployment it chose, just before the call: the call is counted here as it starts (it takes the place the filter held
        for it). It never raises and never waits - an exception from here is answered by cooling the deployment, and a wait would hold the router's slot."""
        count_call(deployment)


handler = QuotaGate()
try:
    import hookstate
    hookstate.loaded("quota_gate")
except Exception:                                                 # noqa: BLE001 - recording never stops a hook
    pass
