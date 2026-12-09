# -*- coding: utf-8 -*-
"""A model with no public rating is measured on our own tests, within hours, while it lasts.

Design and its independent review: this is the REDUCED version the review left.

Free and stealth models with no public rating appear and disappear within about two days. The planner orders by a public index, so
such a model lands last or is not placed, however strong. This module measures it on a fixed, universal set - no model or provider
named anywhere - and, when it passes, makes it an AUDITION candidate (a late link, never the head) of the lanes the measurement
speaks for; for `lead` alone a pass clears the lane's `min_quality` as its second link.

What runs (hourly, `measured-rating.timer`; by hand: `python3 /etc/litellm/measured_rating.py --only PROVIDER:MODEL`):

  1. its own cheap `/models` GET per free provider of the registry, so a new id is seen within the hour and does not wait for the daily
     catalogue;
  2. `qualifies`: no usable public rating (an ambiguous match counts as none), free (or inside a free allowance), not measured in
     REMEASURE_DAYS, and not a model the owner denied. A model a SUBSCRIPTION account includes (the catalogue's `included`, the
     registry's class `subscription`; priced outside the plan, so not free) qualifies too, from its own budget (`included_daily` calls a
     day per account, counted apart from the free calls) and only while the account's quota windows are not spent or paced out;
  3. the tool gate - model-widen's own check (`model-context-bench --tools-only`), without its public-rating ordering. A model that
     cannot call a tool is not measured further;
  4. the test set, `rating-set/`: model-score's own CHECKS (7 checkable tasks, reused, not copied) and 12 review items made by
     MUTATING clean synthetic code (8 with one planted defect, 4 clean that must get `ok`). Scoring is deterministic: the verdict, and
     for a defect the blocker's file and a line within REVIEW_LINE_SLACK; at most REVIEW_FINDINGS findings count, so a model that says
     `changes` to everything fails the clean items and one that says `ok` to everything fails the defects;
  5. placement without calibration: pass = >= 80% of the review items AND >= 5 of the 7 checks AND the tool call measured. The lanes
     are those whose role category the test speaks for (`lane_roles`: `overall` and `reasoning` - review items judge a change; the
     coding checks alone say too little about `code`), among the CANDIDATE_LANES. A pass of an included model auditions only on the
     PURSE_LANES (few calls of high value: the purse is paced over the month, a room loop would burn it), and the planner keeps it
     behind the same pace as the account's other paid models: a spent or paced-out account's models are out of the pool, audition included.

Caps: MAX_MODELS_PER_RUN models per run, MAX_CALLS_PER_MODEL calls per model, and in a day at most SHARE_OF_ALLOWANCE of the
provider's daily free allowance in all (from the registry: the tier's `rpd`, else the entry's `limits`); a provider that states none
is not measured (an unknown allowance is not a free one). An included model's budget is its own: INCLUDED_DAILY calls a day per
account (policy `measured_rating_included_daily`), all of it usable, kept in the store's `spend` under `<account>|included`.

SHADOW (policy `measured_rating_shadow`, default true): everything above runs and is stored and logged, the planner ignores the store
(`pass_routes` is empty) and no plan is requested. Switch it off in providers.yaml when the shadow log has earned trust.

Getting it live (shadow off): after a pass the narrow plan write for the affected lanes goes through `gateway_store.request_plan`
(the one entry every decision uses; the planner keeps its lock, its checks and its rollback), at most once per PLAN_REQUEST_HOURS.
The audition link is written by the planner (`chain.audition_candidates`, `marked.plan_lead`) from this store and drops by itself when
the model leaves the catalogue - nothing here has to remove it.

The store is `measured-rating.json` (one door: gateway_store). The pure functions come first; everything that touches a file, the
network or a process is below the line `# ---- the shell` and is never run by a test.
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _base in (HERE, "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "gateway_store.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import free_tier                                                   # noqa: E402
import day_window                                                    # noqa: E402  (the day a provider counts its allowance in: its registry `adapter.day_zone`)
import gateway_store                                               # noqa: E402  (the one door to every JSON store)
import lane_roles                                                  # noqa: E402

SOURCE = "measured-on-rig"            # the `rating_source` the panel shows
STORE_NAME = "measured-rating"
REMEASURE_DAYS = 7                    # a measured model is not measured again before this
INCONCLUSIVE_HOURS = 3                # a run a busy provider cut short is retried after this
TTL_DAYS = 14                         # a pass older than this no longer places the model (a model that is not re-measured is not trusted)
MAX_MODELS_PER_RUN = 3
UNKNOWN_PER_RUN = 2                   # models per run whose modality no data states: the tool gate decides, so they are few (policy `measured_rating_unknown_per_run`)
MARKED_FREE_DAILY = 300               # (a tenth of it must cover one measurement, 22 calls) daily calls a free-marked model of a subscription may be given when its account states none (policy `measured_rating_marked_daily`)
INCLUDED_DAILY = 30                   # (one measurement is 22 calls) calls a day a subscription account's included models may use in all (policy `measured_rating_included_daily`)
INCLUDED_SPEND = "|included"          # added to the account's name in the store's `spend`: the included calls draw on the purse, the free ones do not
MAX_CALLS_PER_MODEL = 40
SHARE_OF_ALLOWANCE = 0.10             # of the provider's daily free allowance, over a whole day
PLAN_REQUEST_HOURS = 4                # at most one plan write requested per this many hours
REVIEW_PASS = 0.80                    # share of the review items answered right
CHECKS_PASS = 5                       # of the 7 checks (and at least this many must have been checkable)
REVIEW_LINE_SLACK = 5                 # lines either side of the blocker
REVIEW_FINDINGS = 3                   # findings that count per item; the rest are ignored
TOOL_GATE_CALLS = 3                   # what `model-context-bench --tools-only` spends
CANDIDATE_LANES = ("lead", "review", "plan")      # the lanes a measured pass may audition on (no model or provider named: lanes are roles)
MEASURED_CATEGORIES = ("overall", "reasoning")    # the rating categories the review items speak for (lane_roles' `category` of a lane)
PURSE_LANES = ("lead", "review", "plan")          # the lanes a subscription purse serves: few calls of high value, paced over the month - never a room's step loop
MIN_QUALITY_LANE = "lead"             # the one lane where a pass may clear `min_quality`, as its second link
REVIEW_MAX_TOKENS = 1200
SKIP_STAGES = ("tools", "inconclusive")


# ------------------------------------------------------------------------------------------------ settings
def setting(pol, key, default):
    """A tunable the policy may override (`measured_rating_<key>`); a value that does not parse as the default's type is the default."""
    raw = (pol or {}).get("measured_rating_" + key, default)
    try:
        return type(default)(raw) if not isinstance(default, bool) else bool(raw)
    except (TypeError, ValueError):
        return default


def shadow_on(pol):
    """True while the planner must ignore the store (policy `measured_rating_shadow`, default true)."""
    return setting(pol, "shadow", True)


# ------------------------------------------------------------------------------------------------ the store
def store_path(beside=None):
    """Where the store lives: the one door, `gateway_store.STORES`."""
    return gateway_store.store_path(STORE_NAME, beside)


def read_store(path=None):
    """The store as a dict with `models`, `seen`, `spend` (every one present)."""
    data = gateway_store.read_json(path or store_path(), {})
    data = data if isinstance(data, dict) else {}
    for part in ("models", "seen", "spend"):
        if not isinstance(data.get(part), dict):
            data[part] = {}
    return data


def route_key(provider, model):
    return "%s|%s" % (provider, model)


# ------------------------------------------------------------------------------------------------ who qualifies
def has_public_rating(row):
    """True when the catalogue row carries a usable public number: a `quality`, or any category score."""
    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    cats = row.get("categories") or {}
    return number(row.get("quality")) or any(number(v) for v in cats.values())


def age_ok(entry, now):
    """True when a stored measurement is still inside the window that keeps the model from being measured again."""
    if not isinstance(entry, dict):
        return False
    try:
        age = float(now) - float(entry.get("when") or 0)
    except (TypeError, ValueError):
        return False
    window = INCONCLUSIVE_HOURS * 3600 if entry.get("stage") == "inconclusive" else REMEASURE_DAYS * 86400
    return age < window


def purse_account(entry):
    """True when the registry calls the account a subscription (`class`): a paid monthly purse, whose models the catalogue marks `included`."""
    return str((entry or {}).get("class") or "") == "subscription"


def included_of(row):
    """True for a model a subscription account includes and that is not free outright (`_included`, which the caller settles from the
    catalogue's `included` and the registry's class): it costs the purse a call, not money, and is priced outside the plan."""
    return row.get("_included") is True and row.get("free") is not True


def purse_rows(catalogue, names):
    """`{id: catalogue row}` of the account's models (any of its `names`: basket, registry id, prefix): the facts its price class reads."""
    models = (catalogue or {}).get("models") if isinstance((catalogue or {}).get("models"), dict) else {}
    return {str(m.get("id")): m for name in names for m in (models.get(name) or ()) if isinstance(m, dict) and m.get("id")}


def draws_on_the_purse(klass, source):
    """True for a model its subscription account includes and that draws on the purse: its class is `included` and not rated at nothing (a 0x
    model costs the purse no call)."""
    return klass == "included" and source != "zero_rated"


def spend_key(row):
    """Where a row's calls are counted in the store's `spend`: the account, and apart from it the calls an included model draws on the purse."""
    return str(row.get("provider")) + (INCLUDED_SPEND if included_of(row) else "")


def qualifies(row, store, now, ambiguous=False, denied=False, local=False, purse_spent=False):
    """`(ok, why)`: whether `row` (`provider`, `id`, `free`, `quality`, `categories`) is to be measured now.

    No usable public rating - an ambiguous match (`rating_match` found more than one key and left it unrated) is none; free, or inside a
    free allowance (the caller settles that into `free`), or included by a subscription account (`included_of`) whose quota windows are
    not spent or paced out (`purse_spent`: the quota gate says the account is held now); not denied; not local; not measured within
    REMEASURE_DAYS. The call budget of either kind is `plan_run`'s.
    """
    if local:
        return False, "local runtime"
    if denied:
        return False, "denied by the owner"
    if has_public_rating(row) and not ambiguous:
        return False, "has a public rating"
    if included_of(row):
        if purse_spent:
            return False, "its account's quota is spent or paced out for now"
    elif row.get("free") is not True:
        return False, "not free"
    entry = ((store or {}).get("models") or {}).get(route_key(row.get("provider"), row.get("id")))
    if age_ok(entry, now):
        return False, "measured recently"
    return True, ""


def listing_class(provider, item, catalogued=None, free_accounts=(), tier_open=None):
    """`(class, source)` of a model a /models listing names: `identity.price_class` of its catalogue row (`catalogued`, the facts the catalogue
    holds - a subscription's 0x flag) with the listing's price, the owner's free accounts and whether the account's free tier has answered. The one
    answer the planner and the gate read; a measurement costs nothing when `identity.costs_nothing` says so."""
    import provider_map
    row = dict(catalogued or {}, provider=provider, id=item["id"], pricing=item.get("pricing"))
    return provider_map.row_price_class(row, free_accounts=set(free_accounts or ()), tier_open=tier_open)


def models_url(chat_url):
    """The listing endpoint beside a chat-completions endpoint ('' for anything else)."""
    text = str(chat_url or "").rstrip("/")
    return text[:-len("/chat/completions")] + "/models" if text.endswith("/chat/completions") else ""


def parse_listing(payload):
    """`[{"id", "pricing": (prompt, completion) or None}]` from a /models answer (`data` or `models`, ids without a `models/` prefix)."""
    rows = []
    if isinstance(payload, dict):
        payload = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    for item in payload if isinstance(payload, list) else ():
        if not isinstance(item, dict) or not item.get("id") and not item.get("name"):
            continue
        mid = str(item.get("id") or item.get("name"))
        mid = mid[len("models/"):] if mid.startswith("models/") else mid
        price = item.get("pricing")
        pair = None
        if isinstance(price, dict) and "prompt" in price and "completion" in price:
            pair = (price["prompt"], price["completion"])
        rows.append({"id": mid, "pricing": pair, "raw": item})
    return rows


def marker_of(entry):
    """The free marker the provider's catalogue states (registry `adapter.catalog.free_marker`: a suffix of an id), or ''."""
    return str((((entry or {}).get("adapter") or {}).get("catalog") or {}).get("free_marker") or "")


def listing_url(entry, chat_url):
    """Where a provider lists its models: the registry's own `adapter.catalog.url` when it names one (a subscription's listing is not always
    beside its chat endpoint), else the listing beside the chat-completions endpoint."""
    return str((((entry or {}).get("adapter") or {}).get("catalog") or {}).get("url") or "") or models_url(chat_url)


def free_providers(entries, enabled, paused, free_accounts, metered):
    """The baskets whose /models listing is worth reading: enabled (or with its paid switch on - a subscription is not in `enabled`), not
    paused, not local, and one of: a free account (the owner's list, never a metered one), a registry free tier, a stated free marker
    (a subscription's `-free` models cost it nothing, so they are read even though the account is paid), or a subscription (its included
    models are measured from a budget of their own). `entries` are registry entries;
    `metered(name)` says whether the registry calls the account per-use."""
    out = []
    for entry in entries:
        name = str(entry.get("allowance") or entry.get("id") or "")
        if not name or name not in enabled or name in paused or entry.get("access") == "local":
            continue
        if (name in free_accounts and not metered(name)) or free_tier.spec_of(entry) or marker_of(entry) or purse_account(entry):
            out.append(name)
    return out


NOT_CHAT_TYPES = ("embedding", "embeddings", "rerank", "reranker", "image", "audio", "speech", "tts", "stt", "transcription", "moderation", "video")


def chat_verdict(raw, dev_output=None):
    """True / False / None: does DATA say the listed model is a text chat model? None is "nothing says" (never guessed from the name).

    Read, in this order, from what a listing carries: the generation methods (`supportedGenerationMethods`), the endpoints it serves
    (`endpoints`), a `type`, the output modalities (`output_modalities`, `modalities.output`, `architecture.output_modalities`, or the
    right side of `architecture.modality` "a->b"); then `dev_output`, the output modalities models.dev lists for it. A model that
    serves the generate endpoint but, by models.dev, does not output text (an image model) is not a chat model either."""
    found = _listing_verdict(raw, dev_output)
    if found is True and isinstance(dev_output, list) and dev_output and "text" not in [str(m).strip().lower() for m in dev_output]:
        return False
    return found


def _listing_verdict(raw, dev_output):
    raw = raw if isinstance(raw, dict) else {}
    methods = raw.get("supportedGenerationMethods")
    if isinstance(methods, list):
        return any(str(m).lower() in ("generatecontent", "streamgeneratecontent") for m in methods)
    endpoints = raw.get("endpoints")
    if isinstance(endpoints, list):
        return any(str(e).lower() in ("chat", "chat/completions", "responses") for e in endpoints)
    kind = str(raw.get("type") or raw.get("object_type") or "").lower()
    if kind in NOT_CHAT_TYPES:
        return False
    if kind in ("chat", "text", "llm", "language"):
        return True
    arch = raw.get("architecture") if isinstance(raw.get("architecture"), dict) else {}
    modalities = raw.get("modalities") if isinstance(raw.get("modalities"), dict) else {}
    out = raw.get("output_modalities") or arch.get("output_modalities") or modalities.get("output")
    if not isinstance(out, list) and "->" in str(arch.get("modality") or ""):
        out = str(arch["modality"]).split("->", 1)[1].replace("+", ",").split(",")
    if not isinstance(out, list) and isinstance(dev_output, list):
        out = dev_output
    if isinstance(out, list) and out:
        return "text" in [str(m).strip().lower() for m in out]
    return None


def order_candidates(rows, store, now):
    """Newest first: the id that appeared in its provider's listing most recently (the store's `seen` holds the first sighting; an id not in
    it is first seen now) goes first; among ids seen together, the ones the provider's own free marker names; then by provider and id."""
    seen = (store or {}).get("seen") or {}

    def first_seen(row):
        return float((seen.get(row.get("provider")) or {}).get(row.get("id")) or now)
    return sorted(rows, key=lambda r: (-first_seen(r), not r.get("_marked_free"), str(r.get("provider")), str(r.get("id"))))


# ------------------------------------------------------------------------------------------------ caps
def allowance_of(entry, model_id="", marked_default=MARKED_FREE_DAILY, included_daily=None):
    """The daily free requests a provider states for a model, from its registry entry: the free tier's `rpd` for a covered model; for a
    model its free marker names (a free model of a subscription - its calls do not move the purse), the account's `adapter.quota.free_daily`,
    else `marked_default`, a small fixed number; else the entry's `limits` (`rpd`, our own `our_day`, the documented `day`). None when
    it states no number. For a model the account includes (`included_daily` is given: the owner's number of purse calls a day) that
    number is the allowance, and None when it is not above zero."""
    if included_daily is not None:
        return int(included_daily) if int(included_daily) > 0 else None
    spec = free_tier.spec_of(entry)
    if spec and free_tier.covers(spec, model_id):
        rpd = free_tier.limits(spec).get("rpd")
        if rpd:
            return int(rpd)
    marker = marker_of(entry)
    if marker and str(model_id).endswith(marker):
        try:
            stated = int((((entry or {}).get("adapter") or {}).get("quota") or {}).get("free_daily"))
        except (TypeError, ValueError):
            stated = 0
        return stated if stated > 0 else int(marked_default)
    limits = (entry or {}).get("limits") or {}
    for key in ("rpd", "our_day", "day"):
        try:
            value = int(limits.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def day_of(now, provider=None):
    """The ISO date of `now` in the day `provider`'s allowance is counted in (`day_window`); the UTC date without a provider or a zone."""
    return day_window.day_key(provider, now)


def spent_today(store, provider, now):
    """Calls counted against `provider` today (its own day); `provider` may carry the `INCLUDED_SPEND` suffix of a purse row."""
    row = ((store or {}).get("spend") or {}).get(provider) or {}
    return int(row.get("calls") or 0) if row.get("day") == day_of(now, str(provider).split(INCLUDED_SPEND)[0]) else 0


def call_budget(allowance, share, spent):
    """Calls a model of this provider may use now: MAX_CALLS_PER_MODEL, or what is left of `share` of the day's allowance after
    `spent` today; 0 when the allowance is unknown (an unknown allowance is not a free one)."""
    if not allowance:
        return 0
    left = int(allowance * share) - int(spent)
    return max(0, min(MAX_CALLS_PER_MODEL, left))


def needed_calls(n_checks, n_review):
    """Calls one complete measurement takes: the tool gate, the checks, the review items."""
    return TOOL_GATE_CALLS + n_checks + n_review


def plan_run(rows, store, now, allowance_for, needed, per_run=MAX_MODELS_PER_RUN, share=SHARE_OF_ALLOWANCE, unknown_per_run=UNKNOWN_PER_RUN):
    """`(picks, skipped)`: at most `per_run` rows to measure, each with its call budget, and `(key, why)` for the rows a cap turned away.
    A row is taken only when its provider's budget covers a complete measurement; what a pick will use is counted against the provider
    for the picks after it, so one run never over-draws a day. A row whose modality no data states (`_chat` is None) has a cap of its own,
    `unknown_per_run`: the tool gate settles it, and a few of those a run keep it from eating the main cap. An included row is counted
    under its own `spend_key` and may use all of its allowance (the owner's small purse number, not a share of a provider's free one)."""
    picks, skipped, planned = [], [], {}
    unknown = 0
    for row in rows:
        key = route_key(row.get("provider"), row.get("id"))
        counted = spend_key(row)
        row_share = 1.0 if included_of(row) else share
        is_unknown = row.get("_chat", True) is None
        if len(picks) >= per_run:
            skipped.append((key, "run cap %d" % per_run))
            continue
        if is_unknown and unknown >= unknown_per_run:
            skipped.append((key, "modality unknown, unknown cap %d" % unknown_per_run))
            continue
        allowance = allowance_for(row)
        budget = call_budget(allowance, row_share, spent_today(store, counted, now) + planned.get(counted, 0))
        if allowance is None:
            skipped.append((key, "the provider states no daily allowance"))
        elif budget < needed:
            skipped.append((key, "its day's share of the allowance (%d%% of %d) is spent: %d calls left, %d needed"
                            % (round(row_share * 100), allowance, budget, needed)))
        else:
            picks.append((row, budget))
            unknown += 1 if is_unknown else 0
            planned[counted] = planned.get(counted, 0) + needed
    return picks, skipped


# ------------------------------------------------------------------------------------------------ the test set
def render_item(item, instructions):
    """The prompt of one review item: the instructions, the brief, and the file with its line numbers (the mutation applied)."""
    lines = list(item["lines"])
    mutation = item.get("mutation")
    if mutation:
        lines[int(mutation["line"]) - 1] = mutation["to"]
    body = "\n".join("%d %s" % (number, text) for number, text in enumerate(lines, 1))
    return "%s\n\nBrief: %s\n\nFile %s:\n%s" % (instructions, item["brief"], item["file"], body)


def expected_verdict(item):
    return "changes" if item.get("mutation") else "ok"


def blocker_line(item):
    """The line of the planted defect (the answer the item is scored against), or None for a clean item."""
    mutation = item.get("mutation")
    return int(mutation["line"]) if mutation else None


def _as_line(value):
    found = re.search(r"\d+", str(value))
    return int(found.group(0)) if found else None


def parse_review_answer(text):
    """`{"verdict": "ok"|"changes", "findings": [(file, line)]}` from an answer, or None when it is not that JSON. Fences and words
    around the object are tolerated; a verdict other than the two is not an answer."""
    found = re.search(r"\{.*\}", re.sub(r"```[a-z]*", "", str(text or "")), re.S)
    if not found:
        return None
    try:
        data = json.loads(found.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict not in ("ok", "changes"):
        return None
    findings = []
    for one in data.get("findings") if isinstance(data.get("findings"), list) else ():
        if isinstance(one, dict):
            findings.append((os.path.basename(str(one.get("file") or "")).lower(), _as_line(one.get("line"))))
    return {"verdict": verdict, "findings": findings}


def score_review_item(item, parsed):
    """True when the answer is right: a clean item needs `ok` and no finding; a defect needs `changes` and, among the first
    REVIEW_FINDINGS findings, one that names the item's file and a line within REVIEW_LINE_SLACK of the blocker."""
    if not parsed:
        return False
    if expected_verdict(item) == "ok":
        return parsed["verdict"] == "ok" and not parsed["findings"]
    if parsed["verdict"] != "changes":
        return False
    blocker, name = blocker_line(item), os.path.basename(item["file"]).lower()
    return any(file == name and line is not None and abs(line - blocker) <= REVIEW_LINE_SLACK
               for file, line in parsed["findings"][:REVIEW_FINDINGS])


def review_summary(results):
    """`{"got", "n", "items": {id: bool}}` from `{id: bool}` (an item that was not answered is False, never absent)."""
    return {"got": sum(1 for ok in results.values() if ok), "n": len(results), "items": dict(results)}


def checks_summary(marks):
    """`{"got", "checked", "marks"}` from `{name: True|False|None}` (None: nothing could check it - it is not counted either way)."""
    checked = [v for v in marks.values() if v is not None]
    return {"got": sum(1 for v in checked if v), "checked": len(checked),
            "marks": "".join("?" if v is None else ("+" if v else "-") for v in marks.values())}


def passes(tools, review, checks, review_total):
    """The placement rule, without calibration: the tool call measured true, at least REVIEW_PASS of ALL the review items right (an item
    not asked counts wrong), and at least CHECKS_PASS checks right with at least CHECKS_PASS of them checkable."""
    if tools is not True or review_total <= 0 or review.get("n", 0) < review_total:
        return False
    return (review["got"] >= REVIEW_PASS * review_total and checks["checked"] >= CHECKS_PASS and checks["got"] >= CHECKS_PASS)


def lanes_for(pol=None, candidates=CANDIDATE_LANES, included=False):
    """The lanes a measured pass auditions on: the candidates whose role's rating category the test speaks for (`lane_roles`). A model a
    subscription includes is placed only on the PURSE_LANES among them."""
    return [lane for lane in candidates if lane_roles.role_of(lane, pol)["category"] in MEASURED_CATEGORIES and (not included or lane in PURSE_LANES)]


TRANSIENT = ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "TimeoutError", "timeout", "URLError", "ConnectionError", "skipped:")


def transient(err):
    """True for an error that says the provider was busy or away, not that the model answered badly."""
    return bool(err) and any(str(err).startswith(word) for word in TRANSIENT)


def measure(provider, model, budget, ask, tasks, check_for, review_items, instructions, tool_gate, now):
    """One measurement, over injected callables (a test passes fakes):

      ask(provider, model, prompt, max_tokens) -> (text, ms, error or None)
      tool_gate(provider, model) -> (True | False | None, calls spent)
      check_for(name) -> function(text) -> True | False | None

    Returns the stored record. `stage` is `done`, `tools` (could not call a tool: stopped there) or `inconclusive` (the provider was busy
    or the budget ran out: not a verdict on the model, retried after INCONCLUSIVE_HOURS)."""
    record = {"provider": provider, "id": model, "when": int(now), "date": day_of(now), "rating_source": SOURCE, "tools": None,
              "stage": "done", "passed": False, "calls": 0, "latency_ms": 0, "lanes": []}

    def finish(stage):
        record["stage"] = stage
        record["n"] = (record.get("checks") or {}).get("checked", 0) + (record.get("review") or {}).get("n", 0)
        return record

    verdict, spent = tool_gate(provider, model)
    record["calls"] += spent
    record["tools"] = verdict
    if verdict is not True:
        return finish("tools" if verdict is False else "inconclusive")
    marks = {}
    for name, prompt in tasks:
        if record["calls"] >= budget:
            record["checks"] = checks_summary(marks)
            return finish("inconclusive")
        text, ms, err = ask(provider, model, prompt, 900)
        record["calls"] += 1
        record["latency_ms"] += int(ms or 0)
        if transient(err):
            record["checks"] = checks_summary(marks)
            return finish("inconclusive")
        marks[name] = False if err else check_for(name)(text)
    record["checks"] = checks_summary(marks)
    results = {}
    for item in review_items:
        if record["calls"] >= budget:
            record["review"] = review_summary(results)
            return finish("inconclusive")
        text, ms, err = ask(provider, model, render_item(item, instructions), REVIEW_MAX_TOKENS)
        record["calls"] += 1
        record["latency_ms"] += int(ms or 0)
        if transient(err):
            record["review"] = review_summary(results)
            return finish("inconclusive")
        results[item["id"]] = False if err else score_review_item(item, parse_review_answer(text))
    record["review"] = review_summary(results)
    record["passed"] = passes(verdict, record["review"], record["checks"], len(review_items))
    return finish("done")


# ------------------------------------------------------------------------------------------------ what the planner reads
def pass_expiry(store, lane, now, shadow=False, ttl_days=TTL_DAYS):
    """`{(provider, id): epoch}` of the models whose fresh measured pass places them on `lane`, each with the moment its pass stops
    counting (`when` + `ttl_days`). Empty while shadow is on - the planner ignores the store then - and for a pass older than `ttl_days`
    (a model that is not re-measured is not trusted). A pass of an included model places it on a PURSE_LANE only, whatever lanes were
    stored with it."""
    if shadow:
        return {}
    out = {}
    for entry in ((store or {}).get("models") or {}).values():
        if (isinstance(entry, dict) and entry.get("passed") and lane in (entry.get("lanes") or ())
                and (lane in PURSE_LANES or not entry.get("included"))
                and float(now) - float(entry.get("when") or 0) < ttl_days * 86400):
            out[(entry.get("provider"), entry.get("id"))] = float(entry.get("when") or 0) + ttl_days * 86400
    return out


def pass_routes(store, lane, now, shadow=False, ttl_days=TTL_DAYS):
    """`{(provider, id)}` of the models whose fresh measured pass places them on `lane` (`pass_expiry` without the moments)."""
    return set(pass_expiry(store, lane, now, shadow=shadow, ttl_days=ttl_days))


def chip(entry):
    """The panel's chip data for a model's stored measurement: `{"source", "date", "n", "passed"}`, or None when nothing was measured to a
    verdict (a stopped or inconclusive run is no rating)."""
    if not isinstance(entry, dict) or entry.get("stage") != "done":
        return None
    return {"source": SOURCE, "date": entry.get("date"), "n": entry.get("n"), "passed": bool(entry.get("passed"))}


# ---- the shell: files, the network, processes. Nothing below runs in a test. ----------------------------------------------------------
LOCK = os.environ.get("MEASURED_RATING_LOCK", "/run/measured-rating.lock")
DEV_CACHE = os.environ.get("MODELS_DEV_CACHE", "/etc/litellm/cache/models.dev.json")   # the catalogue's daily copy of models.dev


def load_script(name, filename):
    """A sibling script with no `.py` suffix (`model-score`, `model-widen`) as a module: beside this file, else /usr/local/bin."""
    from importlib.machinery import SourceFileLoader
    import importlib.util
    for base in (HERE, "/usr/local/bin"):
        path = os.path.join(base, filename)
        if os.path.isfile(path):
            loader = SourceFileLoader(name, path)
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
            loader.exec_module(module)
            return module
    raise ImportError("%s is not installed" % filename)


def load_set(directory=None):
    """`(set_version, check_names, review_items, instructions)` from `rating-set/`."""
    base = directory or os.path.join(HERE, "rating-set")
    with open(os.path.join(base, "set.json"), encoding="utf-8") as fh:
        spec = json.load(fh)
    with open(os.path.join(base, spec.get("review") or "review.json"), encoding="utf-8") as fh:
        review = json.load(fh)
    version = "%s.%s" % (spec.get("version"), review.get("version"))
    return version, list(spec.get("checks") or ()), list(review.get("items") or ()), str(review.get("instructions") or "")


def http_listing(url, key, timeout=20):
    import urllib.request
    headers = {"User-Agent": "free-llm/1.0 (+https://github.com/free-llm; model routing gateway)"}
    if key:
        headers["Authorization"] = "Bearer " + key
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ambiguous_ids(ids, index, scoring=None):
    """The ids among `ids` that the planner's own backfill reads as fitting more than one index key. `scoring` is the planner's `modelplan.scoring`,
    handed in by the shell (`main`: `model-widen` loads the planner) because the planner imports this module; without it, or without the planner
    package, nothing is called ambiguous (the id is simply unrated)."""
    try:
        groups = scoring.index_groups(index)                       # made once for every id
        return {i for i in ids if scoring.near_index_key(i, index, groups)[1] == "ambiguous"}
    except Exception:                                              # noqa: BLE001
        return set()


def discover(score, widen, pol, say=print, scoring=None):
    """The rows to consider: every id of every free provider's own listing that no public rating covers, as
    `{provider, id, free, quality, categories}`; first sightings go into the store's `seen`."""
    import rating_match
    import lane_policy
    import provider_map
    index = gateway_store.read_json(gateway_store.store_path("quality-index"), {})
    if not index:
        say("  no quality index: every model would look unrated, so nothing is measured")
        return []
    matcher = rating_match.Matcher(index)
    entries = provider_map.load().entries
    by_name = {str(e.get("allowance") or e.get("id")): e for e in entries}
    state = (gateway_store.read_json(gateway_store.store_path("providers-state"), {}) or {}).get("providers") or {}
    # a subscription is not in `enabled`; its paid switch is what turns it on
    on = set(pol.get("enabled") or ()) | lane_policy.paid_accounts(pol)
    names = free_providers(entries, on, set(pol.get("paused") or ()), set(pol.get("free_providers") or ()), lane_policy.is_metered)
    dev = dev_outputs(gateway_store.read_json(DEV_CACHE, {}))
    catalogue = gateway_store.read_json(gateway_store.store_path("model-catalog"), {})     # its `included` rows: what a subscription account prepays
    rows, dropped = [], 0
    for provider in names:
        entry = by_name.get(provider) or {}
        catalogued = purse_rows(catalogue, provider_map.names_of(provider) | {provider})
        pair = score.endpoint_for(provider)
        url = listing_url(entry, pair[0]) if pair else ""
        key = score.key(pair[1]) if pair else ""
        if not url or (pair[1] and not key):
            continue
        try:
            listing = parse_listing(http_listing(url, key))
        except Exception as error:                                 # noqa: BLE001
            say("  %s: listing failed (%s)" % (provider, type(error).__name__))
            continue
        marker = marker_of(entry)
        spec = free_tier.spec_of(entry)
        account_open = bool(spec) and free_tier.account_open(_state_row(state, entry))
        dev_key = str(((entry.get("adapter") or {}).get("catalog") or {}).get("models_dev") or "")
        unclear = ambiguous_ids([i["id"] for i in listing], index, scoring)
        for item in listing:
            seen_as = dev.get("%s/%s" % (dev_key, item["id"])) if dev_key else None
            chat = chat_verdict(item.get("raw"), seen_as if seen_as is not None else dev.get(item["id"].lower()))
            if chat is False:
                dropped += 1                                       # data says it is not a chat model: it never takes a place in the run
                continue
            hit = matcher.match(item["id"])
            klass, source = listing_class(provider, item, catalogued.get(item["id"]), pol.get("free_providers") or (), bool(spec) and account_open)
            free = klass == "free" or source == "zero_rated"          # `identity.costs_nothing`: a measurement here spends no money and no window
            rows.append({"provider": provider, "id": item["id"], "free": free, "quality": overall_of(hit), "categories": {},
                         "_ambiguous": item["id"] in unclear, "_chat": chat, "_marked_free": bool(marker) and item["id"].endswith(marker),
                         "_included": draws_on_the_purse(klass, source)})
    say("  listings read: %d models kept, %d dropped (data says not chat), %d with modality unknown"
        % (len(rows), dropped, sum(1 for r in rows if r["_chat"] is None)))
    return rows


def dev_outputs(data):
    """`{"<models.dev provider>/<id>": output modalities, "<id lower>": output modalities}` from the models.dev table (the catalogue's own
    cache); the bare-id key keeps the first provider that lists it."""
    out = {}
    for provider, body in (data.items() if isinstance(data, dict) else ()):
        for mid, model in ((body or {}).get("models") or {}).items() if isinstance(body, dict) else ():
            modal = (model.get("modalities") or {}).get("output") if isinstance(model, dict) and isinstance(model.get("modalities"), dict) else None
            if isinstance(modal, list):
                out["%s/%s" % (provider, mid)] = modal
                out.setdefault(str(mid).lower(), modal)
    return out


def overall_of(hit):
    """The public overall number of a `rating_match` hit `(key, entry, kind, by)`, or None for no hit or an entry with no number."""
    if not hit:
        return None
    entry = hit[1]
    value = entry.get("overall") if isinstance(entry, dict) else entry
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _state_row(state, entry):
    names = {str(entry.get("id") or ""), str(entry.get("allowance") or "")}
    return next((row for key, row in state.items() if isinstance(row, dict) and (key in names or row.get("basket") in names)), {})


def tool_gate_for(widen):
    """model-widen's gate as a callable: a verdict already stored (either way, inside its retry window) costs nothing; otherwise
    `model-context-bench --tools-only` runs (TOOL_GATE_CALLS) and the outcome is filed where model-widen files it."""
    import datetime as _dt

    def gate(provider, model):
        key, route = route_key(provider, model), "%s:%s" % (provider, model)
        rows = widen.rows_of(widen.tool_probe.load_store(widen.BENCH_BIG)) or {}
        seen, when, _field = widen.known_verdict(rows.get(key) or {})
        today = _dt.date.today()
        if seen is True or (seen is False and widen.days_since(when, today) < widen.RETRY_AFTER_DAYS):
            return seen, 0
        result = widen.run("model-context-bench --tools-only %s" % route, timeout=900)
        line = next((" ".join(l.split())[:90] for l in (result.stdout or "").splitlines() if "tool call" in l), "")
        fresh = (widen.rows_of(widen.tool_probe.load_store(widen.BENCH_BIG)) or {}).get(key) or {}
        seen, _when, field = widen.known_verdict(fresh)
        if seen is True:
            widen.record_gate(key, "ok", line, route)
        elif seen is False:
            widen.record_gate(key, "failed", "%s (%s is false)" % (line, field), route)
        else:
            widen.record_gate(key, "unaskable", line or "no answer", route)
        return seen, TOOL_GATE_CALLS
    return gate


def record(result, shadow, pol):
    """Write one measurement and the calls it spent (under the store's own lock)."""
    result = dict(result, shadow=bool(shadow), set_version=result.get("set_version"))
    if result.get("passed"):
        result["lanes"] = lanes_for(pol, included=bool(result.get("included")))
    counted = spend_key({"provider": result["provider"], "_included": result.get("included")})

    def mutate(store):
        for part in ("models", "seen", "spend"):
            store.setdefault(part, {})
        store["models"][route_key(result["provider"], result["id"])] = result
        row = store["spend"].get(counted) or {}
        today = day_of(result["when"], result["provider"])
        store["spend"][counted] = {"day": today, "calls": (int(row.get("calls") or 0) if row.get("day") == today else 0) + result["calls"]}
    gateway_store.update_json(store_path(), mutate, {})
    return result


def note_seen(rows, now):
    def mutate(store):
        seen = store.setdefault("seen", {})
        for row in rows:
            seen.setdefault(row["provider"], {}).setdefault(row["id"], int(now))
    gateway_store.update_json(store_path(), mutate, {})


def request_plan_for(lanes, now, say=print):
    """The narrow plan write for `lanes` (`gateway_store.request_plan`), at most once per PLAN_REQUEST_HOURS. True when asked."""
    store = read_store()
    if float(now) - float(store.get("plan_requested") or 0) < PLAN_REQUEST_HOURS * 3600:
        say("  plan write for %s not asked: one was asked less than %d h ago" % (",".join(lanes), PLAN_REQUEST_HOURS))
        return False
    gateway_store.update_json(store_path(), lambda s: s.__setitem__("plan_requested", int(now)), {})
    done = gateway_store.request_plan(lanes=lanes)
    say("  plan write for %s asked (exit %s)" % (",".join(lanes), done.returncode))
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", metavar="PROVIDER:MODEL", help="measure this one model now (still skips a model with a public rating unless --force)")
    ap.add_argument("--force", action="store_true", help="with --only: measure even a rated or recently measured model")
    ap.add_argument("--dry-run", action="store_true", help="list who would be measured and what each call budget is; make no model call")
    ap.add_argument("--list", action="store_true", help="show the stored measurements")
    args = ap.parse_args(argv)
    now = time.time()
    if args.list:
        for key, entry in sorted(read_store()["models"].items()):
            print("%-52s %-12s passed=%s n=%s %s%s" % (key[:52], entry.get("stage"), entry.get("passed"), entry.get("n"), entry.get("date"),
                                                       " (shadow)" if entry.get("shadow") else ""))
        return 0
    lock = gateway_store.hold_the_lock(LOCK)
    if lock is None:
        print("measured-rating: another run holds the lock; nothing done")
        return 0
    import lane_policy
    import yaml
    score = load_script("model_score_for_rating", "model-score")
    widen = load_script("model_widen_for_rating", "model-widen")
    with open(gateway_store.POLICY, encoding="utf-8") as fh:
        pol = lane_policy.normalise(yaml.safe_load(fh) or {})
    shadow = shadow_on(pol)
    version, check_names, items, instructions = load_set()
    needed = needed_calls(len(check_names), len(items))
    store = read_store()
    rows = discover(score, widen, pol, scoring=widen.planner_scoring())
    note_seen([r for r in rows if not has_public_rating(r)], now)
    store = read_store()
    denied = dict(pol.get("deny") or {})

    def is_denied(row):
        return any(lane_policy.deny_matches(rule, body, (row["id"], row["id"].split("/")[-1])) for rule, body in denied.items())
    purse_notes = {}

    def purse_spent(row):
        """True while the quota gate holds a subscription account an included model draws on (spent, or today's pace used); one read per account.
        Never overridden by --force: the pace is the owner's guard on the purse, not a property of the model."""
        if not included_of(row):
            return False
        if row["provider"] not in purse_notes:
            purse_notes[row["provider"]] = score._spent_note(row["provider"], row["id"])
        return bool(purse_notes[row["provider"]])
    if args.only:
        provider, model = args.only.split(":", 1)
        wanted = next((r for r in rows if r["provider"] == provider and r["id"] == model), {"provider": provider, "id": model, "free": True})
        ok, why = qualifies(wanted, store, now, wanted.get("_ambiguous", False), is_denied(wanted), purse_spent=purse_spent(wanted))
        if not ok and not args.force:
            print("measured-rating: %s is not measured now: %s (--force overrides)" % (args.only, why))
        held = purse_spent(wanted)
        if held and args.force:
            print("measured-rating: %s is not measured now: %s (--force does not lift the pace)" % (args.only, purse_notes[provider]))
        queue = [wanted] if (ok or args.force) and not held else []
    else:
        queue = [r for r in rows if qualifies(r, store, now, r.get("_ambiguous", False), is_denied(r), purse_spent=purse_spent(r))[0]]
    queue = order_candidates(queue, store, now)
    import provider_map
    marked_daily = int(setting(pol, "marked_daily", MARKED_FREE_DAILY))
    included_daily = int(setting(pol, "included_daily", INCLUDED_DAILY))
    picks, skipped = plan_run(queue, store, now,
                              lambda r: allowance_of(provider_map.entry_of(r["provider"]), r["id"], marked_daily, included_daily if included_of(r) else None), needed,
                              int(setting(pol, "per_run", MAX_MODELS_PER_RUN)), float(setting(pol, "share", SHARE_OF_ALLOWANCE)),
                              int(setting(pol, "unknown_per_run", UNKNOWN_PER_RUN)))
    print("measured-rating: %d listed unrated/free candidates, %d to measure now (shadow %s, set %s)" % (len(queue), len(picks), "ON" if shadow else "off", version))
    for key, why in skipped[:10]:
        print("   not now: %-46s %s" % (key[:46], why))
    if args.dry_run:
        for row, budget in picks:
            print("   would measure %s|%s with up to %d calls%s%s%s" % (
                row["provider"], row["id"], budget, " [free marker]" if row.get("_marked_free") else "", " [included: the purse]" if included_of(row) else "",
                " [modality unknown: the tool gate decides]" if row.get("_chat", True) is None else ""))
        return 0
    passed_lanes = set()
    gate = tool_gate_for(widen)
    for row, budget in picks:
        result = measure(row["provider"], row["id"], budget, lambda p, m, prompt, tokens: score.ask(p, m, prompt, 120, tokens),
                         [(n, p) for n, p in score.TASKS if n in check_names], lambda name: score.CHECKS[name], items, instructions, gate, time.time())
        result["set_version"] = version
        result["included"] = included_of(row)
        saved = record(result, shadow, pol)
        print("   %s|%s: %s tools=%s checks=%s review=%s calls=%d%s" % (
            row["provider"], row["id"], "PASS" if saved["passed"] else saved["stage"], saved["tools"], (saved.get("checks") or {}).get("marks"),
            "%s/%s" % ((saved.get("review") or {}).get("got"), (saved.get("review") or {}).get("n")), saved["calls"],
            " -> would audition on %s (shadow: the planner ignores it)" % ",".join(saved["lanes"]) if saved["passed"] and shadow
            else (" -> audition on %s" % ",".join(saved["lanes"]) if saved["passed"] else "")))
        if saved["passed"] and not shadow:
            passed_lanes.update(saved["lanes"])
    if passed_lanes:
        request_plan_for(sorted(passed_lanes), time.time())
        print("  note: a model that is not yet in the catalogue is placed by the first plan after the next catalogue refresh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
