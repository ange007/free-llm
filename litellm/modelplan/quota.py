"""`modelplan.quota` - what the planner knows about money and allowances: which providers fail for good, which are paused, the quota rows (`quota_state`)
and the allowances they say are spent, scarce or paced, the purse a provider can still afford, the free tier of a model, and the live answer that
verifies a tail (`verify_answer`). Level 2: it may import `settings`, `state` and `stores`, and no module of its own level.

The rule follows the reading: nothing here names a provider; what is scarce, paced or spent is what `quota_state` and the registry say.
"""

import time

import day_window                          # a provider's day: its registry `adapter.day_zone`, UTC without one
import gateway_store
import lane_policy
import provider_map
import identity                           # provider_map has put its directory on the path (one answer to "what does this cost")

try:
    import free_tier                      # a free tier behind a card: which models are free once an account answers, and its limits
except ImportError:                   # the models stay as the registry's `free` says
    free_tier = None

try:
    import quota_state                      # the one quota state: used-up windows, scarce allowances, purses
except ImportError:                   # then no window is known spent and only the registry says what is scarce
    quota_state = None

try:
    import copilot_quota as plan_verdicts                      # the per-model verdict call of a provider whose quota says `verify: call`
except ImportError:                   # then a tail is placed unverified, as before the verdicts existed
    plan_verdicts = None

from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def purse_capacity(item, pol):
    """How many steps a day the subscription's purse still affords, if they are made with this model; None for a
    model with no purse price or an account with no dollar window in the quota state.

    The purse is shared, so splitting it evenly between models makes no sense: every dollar window of the account
    (`quota_state.purse_capacity`) gives what is left up to its `stop_percent`, spread over the days to its reset (a
    window of a day or less refills: its whole budget times 24/hours), and the smallest wins. The windows, their dollar
    sizes and their stop are the registry's (`adapter.quota`), read by `quota-watch`; nothing about them is written here.
    """
    price_in = float(item.get("purse_in") or 0)
    row = quota_row(item.get("provider"))
    if not price_in or row is None or quota_state is None:
        return None
    return quota_state.purse_capacity(row, price_in, float(item.get("purse_out") or 0),
                                      _stores.step_tokens(pol))


def key_invalid_providers():
    """{basket: why} for providers whose key `provider-state` holds invalid (key_health): the provider's own answers say the KEY is
    refused. Unlike a failing provider, a paid switch never brings one back into the planning."""
    out = {}
    data = _stores.load_json_cached(_settings.PROVIDER_STATE_FILE) or {}
    for name, row in (data.get("providers") or {}).items():
        if isinstance(row, dict) and row.get("state") == "key_invalid":
            err = row.get("key_error") if isinstance(row.get("key_error"), dict) else {}
            out[str(row.get("basket") or name)] = "its key is rejected (%s)" % (err.get("code") or "unauthorized")
    return out


def failing_providers():
    """{basket: why} for providers `provider-state` measured as failing for a permanent reason, or whose key it holds invalid.

    Transient failures are deliberately not here: a provider having a bad hour is what fallbacks and the
    health machinery are for, and dropping it would empty lanes for the wrong reason.
    """
    out = key_invalid_providers()
    data = _stores.load_json_cached(_settings.PROVIDER_STATE_FILE) or {}
    gate = _stores.load_module("quota_gate", _stores.installed("quota_gate.py"))      # the shared reader of spent-allowance state; None: the old reading
    for name, row in (data.get("providers") or {}).items():
        if not isinstance(row, dict) or row.get("state") != "failing":
            continue
        detail = "%s %s" % (row.get("last_error") or "", row.get("note") or "")
        for code, why in _settings.PERMANENT_PROVIDER:
            if code in detail:
                basket = str(row.get("basket") or name)
                # a-spent-allowance-is-planned-as-a-dead-provider >>
                # A 402 is first a spent allowance, which comes back (`quota_pauses`); only one that stayed
                # after its return time - `quota-replan` records that - is a ban.
                if code == "402":
                    if gate is None:
                        pass                                  # no gate module: the old reading, a ban
                    elif gate.is_permanent(basket):
                        why = "payment required: still refused after its return time"
                    else:
                        break
                # << a-spent-allowance-is-planned-as-a-dead-provider
                out[basket] = "HTTP %s - %s" % (code, why)
                break
    return out


# a-spent-allowance-is-planned-as-a-dead-provider >>
def quota_pauses(now=None):
    """{basket: rule} for providers that answer 402 because an allowance is spent, shaped like a `paused`
    row: `reason`, `retry_after` (the date in the provider's own day, `day_window`), plus `retry_at` and `next_check` (epoch) and `back_at` /
    `check_at` (HH:MM UTC) for the panel and the notice. Empty without the gate module."""
    gate = _stores.load_module("quota_gate", _stores.installed("quota_gate.py"))      # the shared reader of spent-allowance state; None: the old reading
    if gate is None:
        return {}
    import time as _time
    out = {}
    try:
        pending = gate.quota_402(now)
    except Exception:                                         # noqa: BLE001
        return {}
    for basket, row in pending.items():
        if row.get("kind") == "needs_owner":
            # Not a clock: the owner has to act (a payment method, a billing page). Held until a probe or a call answers.
            out[basket] = {
                "reason": "the owner has to act (%s); %s" % (row["detail"], row["source"]),
                "retry_after": day_window.key_in(day_window.zone_of(basket), row["retry_at"]),
                "retry_at": row["retry_at"], "next_check": row["next_check"], "derived": True, "needs_owner": True,
                "owner_reason": row.get("reason") or "", "billing_url": row.get("billing_url") or "",
                "back_at": None, "check_at": _time.strftime("%Y-%m-%d %H:%M", _time.gmtime(row["next_check"])) + " UTC"}
            continue
        out[basket] = {
            "reason": "an allowance is spent (%s); %s" % (row["detail"], row["source"]),
            "retry_after": day_window.key_in(day_window.zone_of(basket), row["retry_at"]),
            "retry_at": row["retry_at"], "next_check": row["next_check"], "derived": True,
            "back_at": _time.strftime("%Y-%m-%d %H:%M", _time.gmtime(row["retry_at"])) + " UTC",
            "check_at": _time.strftime("%Y-%m-%d %H:%M", _time.gmtime(row["next_check"])) + " UTC"}
    return out


def paused_now(pol, today=None):
    """Providers and models currently paused: an exhausted window with a date to come back.

    A pause is not a ban: a 402 from Mistral means the monthly allowance (1 billion tokens) is spent, not that
    the model is bad. So the entry lives in `paused` with the date it will be re-checked, instead of vanishing.
    """
    # The date a pause lasts until is a date of the PROVIDER's calendar (`day_window`: its registry `adapter.day_zone`, UTC without one),
    # because that is when its daily allowance resets. The host's local date turned over three hours early on a +03 clock and
    # un-paused OpenRouter into a spent allowance: 4,818 attempts against a documented 1,000 on the UTC day it was still inside.
    # `today` (a test's, an ISO date) stands in for every provider's current date.
    now = time.time()
    out = {}
    for name, rule in (pol.get("paused") or {}).items():
        if not isinstance(rule, dict):
            out[name] = {"reason": str(rule)}
            continue
        until = str(rule.get("retry_after") or "")
        if until and (until <= today if today else day_window.arrived(name, until, now)):
            continue                                   # time to check — let the checker decide
        out[name] = rule
    return out


def quota_rows():
    """`{basket: row}` of the quota state, read once per run; {} without the module or the file. The file is
    `QUOTA_STATE_FILE`, else `quota-state.json` beside the config this run plans (/etc/litellm on the gateway; a
    test that points CONFIG elsewhere reads its own)."""
    if not _state.QUOTA_ROWS and quota_state is not None:
        _state.QUOTA_ROWS.update(quota_state.load(gateway_store.store_path("quota-state", gateway_store.CONFIG)))
    return _state.QUOTA_ROWS


def quota_row(name):
    """The quota-state row of the account `name` names (a basket, registry id or prefix), else None."""
    rows = quota_rows()
    return rows.get(provider_map.basket_of(name) or str(name or "")) or rows.get(str(name or ""))


def meter_units(name):
    """The units the quota windows of the account `name` names count in (`quota_state.windows_of`; a window with no unit counts
    requests); empty without a row or the module."""
    row = quota_row(name)
    if row is None or quota_state is None:
        return set()
    return {str(w.get("unit") or "requests") for w in quota_state.windows_of(row)}


def quota_spec(name):
    """The registry's `adapter.quota` of the account `name` names; {} when it declares none."""
    spec = provider_map.adapter(name).get("quota")
    return spec if isinstance(spec, dict) else {}


def registry_quota():
    """`{basket: adapter.quota}` for every registry entry that declares a quota."""
    out = {}
    for entry in provider_map.load().entries:
        spec = (entry.get("adapter") or {}).get("quota")
        if isinstance(spec, dict):
            out.setdefault(str(entry.get("allowance") or entry["id"]), spec)
    return out


def flat_rate_baskets():
    """The accounts paid for in advance (`billing: flat` or `prepaid`): a call there costs nothing until a window is
    used up, so the planner does not count them as paid while they are not spent."""
    return {basket for basket, spec in registry_quota().items() if spec.get("billing") in ("flat", "prepaid")}


SCOPE_WORDS = {"all": "", "free": "free-band ", "paid": "priced and included "}      # what a spent window takes out of the lanes, for the planner's line


def spent_scope(hit):
    """`"free"`, `"paid"` or `"all"`: which models a spent record of `spent_quotas` takes out (`quota_state.scope`; there is no record without the module)."""
    return quota_state.scope(hit)


def _zero(value):
    try:
        return value is not None and float(value) == 0.0
    except (TypeError, ValueError):
        return False


def _positive(value):
    try:
        return value is not None and float(value) > 0.0
    except (TypeError, ValueError):
        return False


def holds_model(hit, prov, model):
    """True when the spent record `hit` of the account `prov` keeps catalogue row `model` out of every lane: the scope of the window decides
    (`quota_state.holds`, the rule the gateway's quota gate applies at call time to the same row): a free band the free rows, a window of money or of a paid
    budget the priced and included ones (a row that costs nothing - `identity.costs_nothing` of its price class - stays), any other window the account but
    the rows its vendor marks free. Which row is free is the price class's answer alone (`row_class`)."""
    klass, source = row_class(dict(model, provider=prov))
    return quota_state.holds(hit, provider_map.free_route_of(prov, str(model.get("id") or "")), identity.costs_nothing(klass, source), source == "marker")


def spent_quotas(now=None):
    """`{basket: (until, why, free_only)}` for every account whose quota state has a used-up window now.

    The consequence is the planner's: no NEW member of the account until `until`; a live one stays listed (the gateway's quota
    gate drops it at call time by the same record, `lane_wait` waits; `stability.hold_members`). `free_only`: only the free band is used up (a priced model draws
    on the credit); `paid_only` (a fourth field): only money, or a share of a paid budget, is used up - the models that cost nothing stay (`holds_model`)."""
    if quota_state is None:
        return {}
    return quota_state.spent_all(now, quota_rows())


def provider_state_row(prov):
    """The `providers-state.json` row of the provider `prov` names (by basket or registry id), or {}."""
    rows = (_stores.load_json_cached(_settings.PROVIDER_STATE_FILE) or {}).get("providers") or {}
    entry = provider_map.entry_of(prov) or {}
    names = provider_map.names_of(prov) | {str(entry.get("id") or "")}
    return next((row for key, row in rows.items() if isinstance(row, dict) and (key in names or row.get("basket") in names)), {})


def free_tier_of(prov, model_id):
    """The registry's `free_tier` data when `prov` sells `model_id` free behind a payment method (`access: free_tier_card`) AND a call has
    shown the account answers (`free_tier.account_open`); None otherwise - then the row is as priced as its entry says."""
    if free_tier is None:
        return None
    spec = free_tier.spec_of(provider_map.entry_of(prov))
    if spec is None or (provider_map.entry_of(prov) or {}).get("access") != "free_tier_card" or not free_tier.covers(spec, model_id):
        return None
    return spec if free_tier.account_open(provider_state_row(prov)) else None


def settled_free(row, prov, free_accounts, now=None):
    """Does a call on this catalogue row cost the lane nothing? `identity.costs_nothing` of its price class (`row_class`): a price the provider stated,
    the row's flag, the kind a refusal named for this key and model, the owner's statement that the account is a free one (`free_providers`), a local
    runtime - in the class's order. Anything else is unknown, and unknown is paid - never free by default."""
    return identity.costs_nothing(*row_class(dict(row, provider=prov), free_accounts, now))


def free_class(row):
    """The key of a settled row for the `lanes:` setting (`free` True, `paid` False): `identity.costs_nothing` of its price class, so a prepaid row
    (`_prepaid`, an included model of a subscription) is of the paid key and a zero-rated one of the free key."""
    return identity.costs_nothing(*row_class(row))


def free_account(prov, free_accounts):
    """Is `prov`'s account a free one? The owner's list (`free_providers`) says so AND the registry does not call the account
    metered (`lane_policy.is_metered`): a per-use account bills a model nobody priced, whatever the list holds - measured
    2026-10-05, two metered accounts (a pay-per-use router with free models, a per-token inference service) were in the list."""
    return prov in free_accounts and not lane_policy.is_metered(prov)


def class_of(item, params, free_accounts, now=None):
    """`(class, source)`: `identity.price_class` of a planned row `item` as it is written (`params`, its `litellm_params`). The account is the one the written route
    names (a generic route head with no known endpoint names none, and the answer is `unknown`); the learned kinds are the quota state's, believed for
    `KIND_BELIEVED`; whether the account has answered is its `providers-state` row. Never raises: a row this cannot judge is `unknown`."""
    now = time.time() if now is None else now
    try:
        who = identity.of_params(provider_map.load().registry, params)
        if not who.sure:
            return identity.UNKNOWN, "unsure"
        kinds = {}
        if quota_state is not None:
            if "rows" not in _state.QUOTA_KINDS:
                _state.QUOTA_KINDS["rows"] = quota_state.load_kinds(gateway_store.store_path("quota-state", gateway_store.CONFIG))
            kinds = {slot: row for slot, row in _state.QUOTA_KINDS["rows"].items() if now - float(row.get("at") or 0) < quota_state.KIND_BELIEVED}
        opened = free_tier is not None and free_tier.account_open(provider_state_row(item.get("provider")))
        free = {name for name in (free_accounts or ()) if not lane_policy.is_metered(name)}      # a per-use account bills a model nobody priced (`free_account`)
        return identity.price_class(params.get("model"), who, dict(item, litellm_params=params), kinds, free, opened)
    except Exception:                                         # noqa: BLE001 - a mark that could not be worked out is no mark: unknown, never free
        return identity.UNKNOWN, "error"


def price_class_of(item, params, pol, now=None):
    """`free` | `included` | `priced` | `unknown` of a planned row as it is written (`class_of`) - the mark a gateway reads to tell what a call may cost (a client
    key is never sent an `included` or `unknown` row)."""
    return class_of(item, params, set((pol or {}).get("free_providers") or ()), now)[0]


def row_class(item, free_accounts=None, now=None):
    """`(class, source)` of a catalogue or candidate row as the planner would write it (`class_of` over `written_params`). `free_accounts` defaults to the
    policy's `free_providers` (`POLICY_CACHE`)."""
    if free_accounts is None:
        free_accounts = set((_state.POLICY_CACHE or {}).get("free_providers") or ())
    return class_of(item, provider_map.written_params(item.get("provider"), item.get("id")), free_accounts, now)


def paid_accounts(pol):
    """The accounts the owner's paid switch turns on: `lane_policy.paid_accounts`, the one reading of it (`lanes:` or the old `paid:`)."""
    return lane_policy.paid_accounts(pol)


def row_price_class(item, pol):
    """The price class of a planned candidate row: the one `build_pool` stamped (`_price_class`), else `price_class_of` of the row as the planner would write it
    (the route its provider's registry entry gives, its endpoint). Never raises: `unknown`."""
    stamped = item.get("_price_class")
    if stamped:
        return stamped
    return price_class_of(item, provider_map.written_params(item.get("provider"), item.get("id")), pol)


def row_paid(item, pol, accounts=None):
    """True when the planned candidate row `item` is a PAID row (`identity.paid_row`: its account is paid AND its price class is above free). `accounts` replaces the
    policy's paid accounts for a caller that reads a narrower set. The class is only worked out for a row of a paid account."""
    paid = paid_accounts(pol) if accounts is None else accounts
    return item.get("provider") in paid and identity.paid_row(True, row_price_class(item, pol))


def _counts_requests_now(row, now):
    """True when the row holds a counted window (`unit: requests`, a limit) whose period has not ended."""
    return any(w.get("unit") == "requests" and w.get("limit") and float(w.get("reset") or 0) > now
               for w in quota_state.windows_of(row))


def paced_names(now=None):
    """Every name of the prepaid or flat-rate accounts whose quota state carries a window with a daily budget: `quota-watch` paces every
    window with days in it, and such an account's allowance is the premium one the room lanes must not spend alone."""
    if quota_state is None:
        return set()
    names = set()
    for basket, row in quota_rows().items():
        if row.get("billing") in ("flat", "prepaid") and any(w.get("day_budget") is not None for w in quota_state.windows_of(row)):
            names |= provider_map.names_of(basket)
    return names


def scarce_baskets(pol, now=None):
    """The accounts whose allowance is scarce (`quota_state.is_scarce`): a monthly count of requests under the policy's
    `scarce_monthly_requests`, else the registry's `adapter.quota.scarce_monthly`, else quota_state's default.

    Without a current counted reading (no quota-watch run yet, a period that ended unread) an account whose registry
    quota declares `scarce_monthly` is held scarce: an unread small allowance must not fall into the room lanes."""
    now = time.time() if now is None else now
    rows = quota_rows()
    threshold = pol.get("scarce_monthly_requests")
    found = set()
    for basket in sorted(set(rows) | set(registry_quota())):
        spec = quota_spec(basket)
        row = rows.get(basket)
        if quota_state is not None and row is not None and _counts_requests_now(row, now):
            if quota_state.is_scarce(row, threshold if threshold is not None else spec.get("scarce_monthly"), now):
                found.add(basket)
        elif spec.get("scarce_monthly"):
            found.add(basket)
    return found


def scarce_names(pol, now=None):
    """Every name a scarce account goes by (basket, registry id, LiteLLM prefix): a catalogue row is matched by any."""
    names = set()
    for basket in scarce_baskets(pol, now):
        names |= provider_map.names_of(basket)
    return names


def scarce_capacity(prov, row):
    """Requests per day for a row of a scarce account: the quota state's daily spread of what is left above the owner's
    reserve (`quota_state.per_day`), divided by what one call costs (`premium_multiplier`). None without a reading -
    the policy's figure, or zero, then stands, and a provider whose allowance is unknown leads nothing."""
    per_day = quota_state.per_day(quota_row(prov)) if quota_state is not None else None
    if per_day is None:
        return None
    try:
        cost = max(1, int(-(-float(row.get("premium_multiplier")) // 1))) if row.get("premium_multiplier") else 1
    except (TypeError, ValueError):
        cost = 1
    return int(per_day) // cost


def credit_capacity(prov, row):
    """Calls a day the account's credit allowance affords this model: the day's budget (credits, fixed when the day started by
    `quota-watch`) over the model's cost class, from the registry's `adapter.quota.credits`. The allowance is per account, so a
    dearer model gets fewer calls of the same budget and the plan places it lower. None for an account with no such allowance
    or no reading."""
    if quota_state is None:
        return None
    conf = quota_state.credits_conf(quota_spec(prov))
    if conf is None or quota_row(prov) is None:
        return None
    return quota_state.credits_day_capacity(quota_row(prov), conf, row.get("id"))


def verify_answer(row, now=None):
    """What `plan_verdicts.verified` needs from a quota-state row: the plan's name (`sku`), the reset of its counted
    window (the period the verdicts hold for), whether it is spent, and the requests left above the owner's reserve
    (`usable`, the most the probes may spend). None without a row."""
    if not row or quota_state is None:
        return None
    windows = quota_state.windows_of(row)
    window = next((w for w in windows if w.get("unit") == "requests"), windows[0] if windows else {})
    left, reserve = window.get("left"), window.get("reserve") or 0
    try:
        usable = max(0, int(float(left) - float(reserve))) if left is not None else 0
    except (TypeError, ValueError):
        usable = 0
    reset = window.get("reset")
    return {"sku": str(row.get("plan") or ""), "reset": int(float(reset)) if reset else None,
            "spent": bool(quota_state.spent(row, now)), "usable": usable}


def tail_verified(rows, lane):
    """`rows` (a lane's tail candidates, best first) without the models a provider's plan refuses or has not been
    shown to allow, for each provider whose registry quota says `verify: "call"`. Its `/models` cannot tell them
    apart (on Copilot's free plan kimi-k3 and gpt-5-mini read like gpt-4.1 and answer "The requested model is not
    supported."), so `plan_verdicts.verified` asks - one tiny call per model, best first, only until two are usable,
    kept for the plan and its period - and what it refused or could not ask is said here. Rows of any other provider
    pass untouched."""
    if plan_verdicts is None:
        return rows
    dropped = set()
    for prov in sorted({str(row.get("provider") or "") for row in rows}):
        if quota_spec(prov).get("verify") != "call":
            continue
        ids = [str(row.get("id")) for row in rows if str(row.get("provider") or "") == prov]
        answer = verify_answer(quota_row(prov))
        usable, refused, unknown = plan_verdicts.verified(
            ids, answer, provider=provider_map.basket_of(prov) or prov, prefix=provider_map.route_prefix(prov),
            key=provider_map.env_of(prov))
        sku = (answer or {}).get("sku") or "no quota reading"
        if refused:
            print("   %s: %s refused on %s: %s" % (lane, prov, sku, ", ".join(refused)))
        if unknown and len(usable) < plan_verdicts.USABLE_WANTED:      # beyond that, the rest are simply not needed
            print("   %s: %s not verified (probe budget, quota or no answer): %s" % (lane, prov, ", ".join(unknown)))
        if not usable:
            print("  [!!] %s: no %s model is usable on %s - %s is left out" % (lane, prov, sku, prov))
        dropped |= {(prov, mid) for mid in ids if mid not in usable}
    return [row for row in rows if (str(row.get("provider") or ""), str(row.get("id"))) not in dropped]

__all__ = ['_counts_requests_now', 'class_of', 'credit_capacity', 'failing_providers', 'flat_rate_baskets', 'free_account', 'free_class', 'free_tier_of', 'key_invalid_providers', 'meter_units', 'paced_names', 'price_class_of', 'paid_accounts', 'paused_now', 'provider_state_row', 'purse_capacity', 'quota_pauses', 'quota_row', 'quota_rows', 'quota_spec', 'row_class', 'registry_quota', 'row_paid', 'row_price_class', 'scarce_baskets', 'scarce_capacity', 'scarce_names', 'settled_free', 'spent_quotas', 'tail_verified', 'verify_answer']
