"""`modelplan.limits` - the rates and caps a basket may be planned at: per-minute limits, the request caps, the way accounts share a rate
(`share_account_rates`), the basket maps (`chain_rank`, `capacity_for`), `route_key` and `deny_names`.
Level 2: it may import `settings`, `state` and `stores`, and no module of its own level.
"""


import lane_policy
import plan_gate
import provider_map
import identity                           # provider_map has put its directory on the path
from modelplan import state as _state
from modelplan import stores as _stores

_POOL_LIMITS = []        # [module or None], loaded once: `pool_limits` is a gateway module beside the planner, so it is found the way `quota_gate` is


def _pool_limits():
    """`pool_limits` (what an account may be sent a minute: the figure the gateway's account counter holds a key to), or None where it is not installed."""
    if not _POOL_LIMITS:
        _POOL_LIMITS.append(_stores.load_module("pool_limits", _stores.installed("pool_limits.py")))
    return _POOL_LIMITS[0]


def deny_names(item):
    """The three names a deny pattern could have been written with.

    The guards write what the config routes (`nvidia_nim/moonshotai/kimi-k3`); the catalogue holds
    `moonshotai/kimi-k3`; a person writes `kimi-k3`. Measured: 9 of 29 patterns matched no catalogue id and
    18 matched no deployment, including one route that took 3,793 calls at 84% failure.
    """
    model = str(item.get("id") or "")
    provider = str(item.get("provider") or "")
    prefix = _stores.prefix_word(provider)
    return (model, model.split("/")[-1], "%s/%s" % (prefix, model), "%s/%s" % (provider, model))


def canonical_route(route):
    """A written route as the one key every spelling of its deployment shares (`identity.deployment_key`), without `:free`: `model-outcomes`
    files a room's calls under the route as written, and two ids one endpoint accepts for one model are one row of it."""
    head, slash, rest = provider_map.without_free_tag(str(route or "")).partition("/")
    return head + slash + identity.deployment_key(rest) if slash else identity.deployment_key(head)    # the route's own prefix is never a repeated directory


def route_key(item):
    """`canonical_route` of the route the planner writes for a row (`provider_map.route_prefix` + id): the key `model-outcomes` is read by."""
    return canonical_route(provider_map.route_prefix(item.get("provider")) + str(item.get("id") or ""))


def row_key(item):
    """The key the live chain and a route-keyed store file a candidate row under: `provider_map.store_key` of the deployment it is written as
    (`<store name>|<deployment key>`: two providers serving one route string are two), else its route as written (no provider proven)."""
    params = provider_map.written_params(item.get("provider"), item.get("id"))
    return provider_map.store_key(params) or params["model"]


def store_keys(item):
    """The keys the outcomes store (and the live chain's record) is read by for a row, the new one first: `row_key` (written since 2026-11-10), then the
    legacy `route_key` while rows written under it remain. A reader sums or takes the first; nothing is re-keyed by guess. The outcomes store counts the
    rooms of 30 days and its writer keys only the rooms since the store key: measured 2026-11-10 on one gateway, 11 cells of 130 rooms still sit under a
    route string a proven provider writes (`code`: 83 rooms of one route against 2 under its store key), so the second key stays until they have aged out
    (the latency and cache-share stores are rebuilt each run and read the store key alone: `evidence._store_names`)."""
    return list(dict.fromkeys((row_key(item), route_key(item))))


def stored(table, item):
    """The first value of `table` (a dict keyed by route or store key) under one of `store_keys(item)`, else None."""
    return next((table[key] for key in store_keys(item) if isinstance(table, dict) and key in table), None)


def stored_key(key):
    """A key as a route-keyed store's reader files it: a store key (`<store>|<id>`) as written, a legacy route made `canonical_route`."""
    return str(key) if "|" in str(key) else canonical_route(key)


def stored_sum(table, item, fields):
    """`{field: sum}` over the cells of `table` filed under one of `store_keys(item)`: a store moving from the route to the store key keeps
    what the legacy cell holds while it exists. None when no key has a cell."""
    cells = [table[key] for key in store_keys(item) if isinstance(table, dict) and isinstance(table.get(key), dict)]
    return {field: sum(int(cell.get(field) or 0) for cell in cells) for field in fields} if cells else None


def deployment_id(item):
    """`(route prefix, key variable, address, deployment_key)` of a row: what one endpoint, under one key, accepts as one model."""
    provider = item.get("provider")
    return (provider_map.route_prefix(provider), provider_map.env_of(provider) or str(provider or ""), provider_map.base_of(provider) or "",
            identity.deployment_key(str(item.get("id") or "")))


def one_per_deployment(rows, say=None):
    """`rows` with one row per deployment (`deployment_id`): the first spelling that carries no repeated directory (`Acme3` over `Acme/Acme3`),
    else the first listed, stands for the others, which are filed in its `_same_as` (their evidence is read with its own: `stores.same_ids`). Order
    is kept. Two rows of one deployment in a chain eat a link: the same endpoint and key refuse the same call twice."""
    groups = {}
    for row in rows:
        groups.setdefault(deployment_id(row), []).append(row)
    out = []
    for row in rows:
        group = groups.get(deployment_id(row))
        if group is None:
            continue
        del groups[deployment_id(row)]
        keep = next((r for r in group if identity.deployment_key(str(r.get("id") or "")) == str(r.get("id") or "").lower()), group[0])
        others = [r for r in group if r is not keep]
        if others:
            keep["_same_as"] = sorted(str(r.get("id") or "") for r in others)
            if say is not None:
                say("%s: %s is the same deployment as %s - one route, their evidence read together" % (
                    keep.get("provider"), keep.get("id"), ", ".join(keep["_same_as"])))
        out.append(keep)
    return out


def entry_request_cap(item, pol):
    """The request-size cap for this route, so that LiteLLM's checks filter it out before sending."""
    caps = pol.get("provider_request_cap") or {}
    return caps.get(item.get("provider"))


def per_minute_limits(item, pol):
    """`tpm`/`rpm` for a route, so the router switches by itself once the per-minute budget is spent.

    Without them the limit is learnt from an error: Google returns its 429 inside a 400, LiteLLM sees
    only "a bad request", applies neither retries nor fallbacks — and a tier with six working links
    """
    short = str(item.get("id") or "").split("/")[-1]
    # `rpm` is the tighter of the provider's and the model's figure; 0 or absent at a level is no limit
    # there (`rpm_levels`, `effective_rpm`).
    rpm = effective_rpm(*rpm_levels(pol, item.get("provider"), item.get("id")))
    # provider-limits >>
    hit = model_limit(pol, {item.get("provider")}, item.get("id"))
    if hit and (hit[2].get("rpm") or hit[2].get("tpm")):
        return hit[2].get("tpm") or (pol.get("provider_tpm") or {}).get(item.get("provider")), rpm
    # << provider-limits
    tpm = None
    for pattern, value in (pol.get("model_tpm") or {}).items():
        if pattern in short:
            tpm = value
            break
    if tpm is None:
        tpm = (pol.get("provider_tpm") or {}).get(item.get("provider"))
    # The documented rate is written whole here and divided by `share_account_rates` once the whole
    # `model_list` is known - the account's allowance cannot be divided by looking at one entry.
    return tpm, rpm


# gateway-rpm-two-levels >>
def limit_of(value):
    """A per-minute figure as a positive int. Absent, 0, negative or not a number: None - no limit."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def rpm_levels(pol, provider, model_id):
    """`(provider_level, model_level)` request-per-minute ceilings of one route; None = no limit at that level.

    Two levels, 0 or absent meaning unlimited at both: the provider's (`provider_rpm`, shared by all of that
    provider's models and lanes) and the model's (`model_limits.<provider>.<model>.rpm`, else `model_rpm`).
    The effective ceiling is the smaller of the two (`effective_rpm`).

    A provider in `per_model_providers` counts per model (its own headers and quota ids), so its
    `provider_rpm` is not a shared figure there but each model's DEFAULT: a model's own figure replaces it,
    0 included (that model is unlimited). Then the first level is None.
    """
    per_model = str(provider) in set(str(name) for name in (pol.get("per_model_providers") or ()))
    provider_level = limit_of((pol.get("provider_rpm") or {}).get(provider))
    short = str(model_id or "").split("/")[-1]
    defined, value = False, None
    hit = model_limit(pol, {provider}, model_id)
    if hit and "rpm" in hit[2]:
        defined, value = True, hit[2]["rpm"]
    else:
        for pattern, figure in (pol.get("model_rpm") or {}).items():
            if str(pattern) in short:
                defined, value = True, figure
                break
    model_level = limit_of(value) if defined else None
    if per_model:
        return None, (model_level if defined else provider_level)
    return provider_level, model_level


def effective_rpm(provider_level, model_level):
    """The tighter of the levels that are set; None when neither is."""
    return min([level for level in (provider_level, model_level) if level is not None], default=None)


# provider-limits >>
def model_limit(pol, providers, model_id):
    """`(provider, pattern, row)` from the policy's `model_limits` for this model, or None.

    Groq, Mistral and Google count their limits per model (each model answers with its own
    `x-ratelimit-*` figures, and Google's 429 names `...PerModel...` quota ids), so the policy states them
    per model: `model_limits: {groq: {gpt-oss-120b: {rpm: 30, tpm: 8000, request_cap: 7000}}}`.
    """
    table = pol.get("model_limits") or {}
    bare = str(model_id or "").split("/")[-1]
    for provider in sorted(str(name) for name in (providers or ()) if name):
        rows = table.get(provider) or {}
        if not isinstance(rows, dict):
            continue
        for pattern, row in rows.items():
            if isinstance(row, dict) and str(pattern) in bare:
                return provider, str(pattern), row
    return None


def request_cap_of(pol, providers, model):
    """The tightest per-request cap the policy states for this route: per model, by pattern, per provider."""
    caps = []
    hit = model_limit(pol, providers, model)
    if hit and hit[2].get("request_cap"):
        caps.append(int(hit[2]["request_cap"]))
    for pattern, value in (pol.get("model_request_cap") or {}).items():
        if str(pattern) in str(model or ""):
            caps.append(int(value))
    for provider in providers or ():
        value = (pol.get("provider_request_cap") or {}).get(provider)
        if value:
            caps.append(int(value))
    return min(caps) if caps else None


def request_caps_on_deployments(cfg, pol):
    """Write each route's per-request cap as `model_info.max_input_tokens` - the one number LiteLLM's
    pre-call check refuses on before sending. Returns "<name> <cap>" for every row it tightened.

    The caps were read by the planner only, so a 9,570-token request went to Groq with
    `max_input_tokens: 131042` on the row, came back 413 "Request too large ... Limit 8000" and was retried
    for 31-73 s (2026-09-23). A row whose own window is already tighter is left alone; local rows belong
    to `local_window_rows`.
    """
    changed = []
    for item in cfg.get("model_list") or []:
        params = item.get("litellm_params") or {}
        model = str(params.get("model") or "")
        if not model or provider_map.is_local(model, params.get("api_base")):
            continue
        info = item.get("model_info") if isinstance(item.get("model_info"), dict) else {}
        if str(info.get("mode") or "chat") not in ("chat", "completion", "responses"):
            continue                              # a transcription row has no prompt to count
        cap = request_cap_of(pol, provider_map.names_of_params(params), model)
        if not cap:
            continue
        current = info.get("max_input_tokens")
        if isinstance(current, int) and 0 < current <= cap:
            continue
        info["max_input_tokens"] = int(cap)
        item["model_info"] = info
        changed.append("%s %d" % (item.get("model_name"), cap))
    return changed


def account_counter_lines(cfg, pol, plan):
    """One line per account whose per-minute limit the gateway holds across lanes: how many lanes share its key, the figure and where it comes from, and
    the busiest minute the gateway's counter saw against it (the `meter` of the holds file the proxy publishes; none read yet is said so).

    Measured 2026-10-19..20: a key allowed 10 a minute served six lanes and reached 11 in a clock minute, and this text said `lanes uncapped`.
    The counter is `call_meter` in the proxy (`quota_gate` holds a key at its limit); the figure is `pool_limits.account_rpm`, the same one."""
    pool_limits = _pool_limits()
    if pool_limits is None:
        return []
    lanes = set(plan or {}) | set(str(name) for name in (pol.get("tiers") or {}))
    accounts = {}
    for item in cfg.get("model_list") or []:
        params = item.get("litellm_params") or {}
        key = str(params.get("api_key") or "")
        basket = provider_map.basket_of_params(params)
        if not key.startswith("os.environ/") or not basket:
            continue
        name = str(item.get("model_name") or "")
        who = plan_gate.lane_of(name)
        accounts.setdefault((basket, key.split("os.environ/", 1)[1]), set()).add(who if who in lanes else name)
    seen = pool_limits.published()
    out = []
    for (basket, key), consumers in sorted(accounts.items()):
        limit, why = pool_limits.account_rpm(basket, key, pol=pol)
        if not limit:
            continue
        shared = sorted(who for who in consumers if who in lanes)
        peak = (seen.get(key) or {}).get("peak")
        out.append("   %s (%s): held at %d a minute across %d lane(s) that use the key (%s) - %s; %s"
                   % (basket, key, limit, len(shared), ", ".join(shared) or "none", why,
                      "the gateway's counter saw a busiest minute of %d" % peak if peak else "no busiest minute read yet"))
    return out


def share_account_rates(cfg, pol, plan):
    """Hand each provider's documented per-minute allowance to the consumers in proportion to their traffic.

    `provider_rpm` is what the *account* may send. Written whole onto every deployment of that provider it
    told the router it could send 149 a minute to Google against a documented 15, and 440 to NIM against
    40 - so the limit was learnt from 429s instead of respected, and the lanes flapped between `ok` and
    `dead HTTP 429` all evening.

    Divided equally it was just as wrong in the other direction: measured over a day, a standalone
    deployment takes nine calls (a probe) while `reasoning` takes 7,395 across its chain - so an equal
    share gave thirteen probe entries thirteen of Google's fifteen.

    `rpm` is a ceiling and not a reservation, so the shares may be over-subscribed: what must stay inside
    the account is the sum over the consumers that are busy, and the idle ones never spend their minute.
    Each consumer therefore gets its measured fraction, floored at 1 so a by-name call still works and
    capped at the account's own rate. A lane is one consumer including its fallbacks - `reasoning` and
    `reasoning-fb1` are the same traffic seen at two positions. A per-model limit from the policy is left
    untouched: that one is a statement about the model, and it is already the tighter number.
    """
    doc_rpm = pol.get("provider_rpm") or {}
    doc_tpm = pol.get("provider_tpm") or {}
    if not doc_rpm and not doc_tpm:
        return
    lanes = set(plan or {})
    # provider-limits >>
    # Every tier of the policy, not only the ones this run planned: `model-repair` runs
    # `model-plan --tier <t>`, and the other lanes' rows were then divided as by-name groups - measured
    # 2026-09-23, `code-fb1..5`, `review-fb1..5`, `plan-fb1..5` at `rpm: 1` in the live config.
    lanes |= set(str(name) for name in (pol.get("tiers") or {}))
    # << provider-limits
    # snippet-lane >>
    # A hand-written chain whose rows carry `model_info.hand_lane` is a lane here too. Rationed per
    # name, a quiet group gets `rpm: 1, tpm: 1000`: measured on `codestral`, the second 2.5k request
    # in a minute is refused, and a router refusal does not walk the chain (`add_standbys`).
    for item in cfg.get("model_list") or []:
        info = item.get("model_info") if isinstance(item.get("model_info"), dict) else {}
        if info.get("hand_lane"):
            lanes.add(str(info["hand_lane"]))
    # << snippet-lane
    usage = _stores.load_usage()

    def demand(name):
        """Calls a day for this consumer: a lane counts its whole chain, a deployment counts itself."""
        total = 0
        for alias, calls in (usage or {}).items():
            if not isinstance(calls, int):
                continue                                  # `_raw` keeps the whole document
            alias = str(alias)
            if alias == name or (name in lanes and plan_gate.lane_of(alias) == name):
                total += calls
        return total

    # provider-limits >>
    # The pool a deployment spends. Groq, Mistral and Google count per model (their own headers and
    # quota ids, 2026-09-23), so for `per_model_providers` the pool is (provider, model) and the
    # provider's figure is the model's; a `model_limits` row states the model's own figure outright.
    per_model = set(str(name) for name in (pol.get("per_model_providers") or ()))

    def pools_of(params):
        """`[((provider, pool), rpm allowance or None, tpm allowance or None)]` this deployment spends from.

        Up to two: the model's own pool and, for a provider whose
        limit is shared (not in `per_model_providers`), the provider's pool too - the provider's allowance is
        one budget across all of its models and lanes, and the deployment gets the smaller of its two shares.
        """
        # `provider_map.names_of_params` is the resolver the deny filter already trusts: it knows that two providers
        # share the openrouter/ prefix and that llm7 is openai/ with its own address.
        names = provider_map.names_of_params(params)
        model = str(params.get("model") or "")
        hit = model_limit(pol, names, model)
        if hit and ("rpm" in hit[2] or hit[2].get("tpm")):
            provider, pattern, row = hit
            provider_level, model_level = rpm_levels(pol, provider, model)
            out = [((provider, pattern), model_level, row.get("tpm") or doc_tpm.get(provider))]
            if provider_level is not None:
                out.append(((provider, "*"), provider_level, None))
            return out
        for name in sorted(names):
            if name in doc_rpm or name in doc_tpm:
                provider_level, model_level = rpm_levels(pol, name, model)
                if name in per_model:
                    return [((name, model.split("/")[-1]), model_level, doc_tpm.get(name))]
                return [((name, "*"), provider_level, doc_tpm.get(name))]
        return []

    # {(provider, pool): {consumer: [params, ...]}} - one consumer may hold several deployments (a chain).
    fleet, allowance_of = {}, {}
    for item in cfg.get("model_list") or []:
        params = item.get("litellm_params") or {}
        name = str(item.get("model_name") or "")
        who = plan_gate.lane_of(name)
        if who not in lanes:
            who = name
        for key, rpm_allowed, tpm_allowed in pools_of(params):
            fleet.setdefault(key, {}).setdefault(who, []).append(params)
            allowance_of[key] = (rpm_allowed, tpm_allowed)
    shares_of = {}                                  # id(params) -> (params, [rpm share in each of its pools])

    for key, consumers in sorted(fleet.items()):
        provider, pool = key
        rpm_allowed, tpm_allowed = allowance_of[key]
        weights = {who: max(0, demand(who)) for who in consumers}
        total = sum(weights.values())
        count = max(1, len(consumers))
        shares = {}
        for who, deployments in consumers.items():
            for params in deployments:
                bare = str(params.get("model") or "").split("/")[-1]
                fixed_rpm = any(rule in bare for rule in (pol.get("model_rpm") or {}))
                fixed_tpm = any(rule in bare for rule in (pol.get("model_tpm") or {}))
                # A lane group holds one deployment, and `rpm` is enforced by filtering it out - which
                # empties the group and returns a hard 429 instead of walking the chain (measured: 14 of 14
                # requests to `reasoning` refused, 12 of them by the router itself). For a lane the chain is
                # the rate limiter: a provider's own 429 is an APIError and does drive the fallbacks.
                if who in lanes:
                    params.pop("rpm", None)
                    if tpm_allowed and not fixed_tpm:
                        # The token ceiling stays: it never binds under simple-shuffle, and it is what keeps
                        # Google's 429-inside-a-400 from being learnt the hard way.
                        params["tpm"] = int(tpm_allowed)
                    shares[who] = 0
                    continue
                # A by-name group: its measured fraction of the pool, and never less than an equal share.
                # The fraction alone gave every hop 1 a minute - the group nobody calls by name is exactly
                # the one other chains fall into, and a refused hop never earns the traffic that would
                # raise its share.
                if rpm_allowed and not fixed_rpm:
                    allowance = int(rpm_allowed)
                    want = int(allowance * weights[who] / float(total)) if total > 0 else 0
                    want = max(1, allowance // count, min(allowance, want))
                    params["rpm"] = want
                    shares_of.setdefault(id(params), (params, []))[1].append(want)
                    shares[who] = want
                if tpm_allowed and not fixed_tpm:
                    allowance = int(tpm_allowed)
                    want = int(allowance * weights[who] / float(total)) if total > 0 else 0
                    params["tpm"] = min(allowance, max(1000, allowance // count, want))
        if not shares or not rpm_allowed:
            continue
        by_name = {who: rpm for who, rpm in shares.items() if who not in lanes}
        on_lanes = sorted(who for who in shares if who in lanes)
        label = provider if pool == "*" else "%s %s" % (provider, pool)
        # A lane carries no router `rpm` (its chain is its limiter). Where the account's limit is one budget for the key, the gateway counts it across
        # every lane that uses the key (account_counter_lines says how many and what it saw); otherwise nothing holds the lanes to it.
        counted = _pool_limits() is not None and _pool_limits().scope(provider, pol) == "key"
        print("   %s: %s rpm -> by name: %s; lanes %s (%s)"
              % (label, rpm_allowed,
                 ", ".join("%s %d" % row for row in sorted(by_name.items(), key=lambda row: -row[1])[:6])
                 or "none",
                 "held at the account by the gateway's counter" if counted else "uncapped",
                 ", ".join(on_lanes) or "none"))
    # A deployment that spends from two pools (its model's and its provider's shared one) is held to the
    # smaller of its two shares: the effective ceiling is the minimum of the levels.
    for params, wants in shares_of.values():
        params["rpm"] = min(wants)


def chain_rank(entry, pol, paid):
    """0 a free deployment, 1 a paid one, 2 the local floor. A legal chain never decreases.

    Three classes rather than two because the local model is the documented floor of every chain - *"a
    chain never ends on a provider that can run out - the local model is the floor, always last"* - and a
    rule that pushed the subscription behind an 8B would contradict the thing this file opens with.

    Paid is a property of the ROW (`identity.paid_row`): the account is one of `paid` AND the row's stamped price class (`model_info.price_class`, the identity
    layer's answer) is not free. A deployment the account serves at a stated price of zero is free whatever account serves it, favoured or not (measured
    2026-11-09: 30 calls and 760 thousand prompt tokens to three such models on a subscription left every window of it unchanged); a row with no stamped
    class (a hand-written alias, a file an older planner wrote) is paid, as an unknown price always was.
    """
    service = provider_map.deployment_basket(entry.get("litellm_params") or {})
    if provider_map.is_local(service):
        return 2
    info = entry.get("model_info") if isinstance(entry.get("model_info"), dict) else {}
    return 1 if identity.paid_row(service in paid, info.get("price_class")) else 0


def deployment_key(entry):
    """What identifies a written deployment: the route and the address it goes to (twenty-three providers share the
    `openai/` prefix, so the route alone does not say which account)."""
    params = entry.get("litellm_params") or {}
    return (str(params.get("model") or ""), str(params.get("api_base") or ""))


def candidate_key(item):
    """`deployment_key` of the row a planned candidate is written as (`writer.as_entry`): its route and its provider's address."""
    return (provider_map.route_prefix(item.get("provider")) + str(item.get("id") or ""), provider_map.base_of(item.get("provider")) or "")


def free_share(item):
    """The share of the route's daily band (`capacity`, requests a day) that the lanes booked so far (`BOOKED`, busiest lane first, `chain._book`) left
    free on its provider: 1.0 with no band known, 0.0 when it is booked full. A room-start weight is multiplied by it, so a provider near its day's limit
    is given fewer new rooms and one booked full none: the spread respects the limits the plan books by (`ordering.lane_booking`), and never sends
    rooms to an allowance another lane has taken."""
    band = int((item or {}).get("capacity") or 0)
    if band <= 0:
        return 1.0
    return max(0.0, 1.0 - float(_state.BOOKED.get((item or {}).get("provider"), 0)) / band)


def capacity_for(prov, mid, per_model, capacity):
    """The daily capacity this model plans at: `model_capacity`'s per-model override where a pattern
    names it, or the provider's own blanket number.

    A pattern is usually a family fragment matched by substring on purpose (`gemma` catches every
    Gemma variant, on Google and Nim both) - but some entries name one exact model on one exact
    provider (a subscription's own daily count, distinct from any unrelated copy elsewhere sharing the
    same short name): those are written `{value: N, providers: [...]}` rather than a bare number, and
    only apply when the candidate's own provider is in that list. Measured 2026-09-29:
    `model_capacity.kimi-k3: 16` (an opencode-go subscription figure) matched nim's unrelated
    `moonshotai/kimi-k3` by bare substring and made a model with nim's own ~57600/day allowance look
    "16, spent" - the scoped form fixes that without touching any of the deliberately-unscoped family
    patterns still written as a bare number.

    A provider the policy's `capacity:` does not name plans at what its registry entry declares
    (`provider_map.declared_day`), else 0. Measured 2026-10-26 on one gateway: a provider added from the
    panel got no `capacity:` line, so its best route (rated 78.2 on `strong`, 1,700 calls a day served as a
    fallback) planned at "daily allowance 0" and could head no lane, while its entry declares 2,000 a day.
    """
    for pattern, value in per_model.items():
        if pattern not in mid:
            continue
        if isinstance(value, dict):
            providers = value.get("providers")
            if providers and prov not in providers:
                continue
            return value.get("value", 0)
        return value
    if prov in capacity:
        return capacity[prov]
    return provider_map.declared_day(prov) or 0


def unscoped_deny_spread(models, pol):
    """`[(pattern, [providers])]` for the deny rules with no `providers:` (a bare string is one) that hold the copies of one model at more
    than one provider. A pattern is matched by substring against every name a route goes by, so a rule written for one provider's
    copy stops every provider's: measured 2026-10-06, `glm-5.3-flash: the free window closed ...` held the subscription's copy and nim's alike."""
    found = []
    for pattern, rule in (pol.get("deny") or {}).items():
        if isinstance(rule, dict) and rule.get("providers"):
            continue
        spread = sorted({str(m.get("provider")) for m in models if lane_policy.deny_matches(pattern, rule, deny_names(m))})
        if len(spread) > 1:
            found.append((str(pattern), spread))
    return found


FREE_VARIANT_MIN_CONTEXT = 8192


def free_variant_min_context(pol):
    """The smallest context window a row may have and stand in a strict-free `<lane>-free` variant: the policy's `free_variant_min_context`, default 8192 (an
    external orchestrator's admission floor; a lane card reports the minimum over the whole chain, so one smaller row makes the lane unusable to it)."""
    return int((pol or {}).get("free_variant_min_context") or FREE_VARIANT_MIN_CONTEXT)


def request_tokens_for(tier, pol):
    """How many tokens a typical request of this tier carries: an agent step, unless the tier says otherwise."""
    if isinstance(tier, dict) and tier.get("request_tokens"):
        return int(tier["request_tokens"])
    return int(pol.get("min_context") or 0)

# Does a cached prefix save anything on a route metered in this unit? Only where the unit counts TOKENS. An unknown unit is not token-bound.
UNIT_COUNTS_TOKENS = {
    "tokens": True,      # plan_limits (a provider's own 429 named a token limit): the prefix is part of what is counted
    "neurons": True,     # a neuron is a token-derived count of what a request processes, so its size decides what it spends
    "requests": False,   # per call (a daily/minute request band, a subscription of N requests): a warm prefix costs the same as a cold one
    "usd": False,        # money alone says nothing about the basis; a route priced per token is caught by its price below
    "percent": False,    # a share of a window that is itself in dollars or calls: the same, decided by the price
    "magicubes": False,  # a per-call credit: not stated per token anywhere, so not assumed to be
}


def token_bound(item, pol, learned=None, tier_limits=None, units=()):
    """True when a prompt-cache hit can save this route something: its price or one of its limits is counted in TOKENS. A route
    billed or limited per REQUEST (rpm/rpd-only limits, a subscription of N requests, a request band), or free with no token limit,
    gets False - there a cached prefix saves nothing, and its latency is already in the measured speed rank.

    Token-bound (any one is enough, so a route with request AND token limits is token-bound):
      * a per-token price: `price_in`/`price_out` (USD per million tokens), `purse_in`/`purse_out` (a subscription's purse is debited at
        the published per-token price) or the raw `input_cost_per_token`/`output_cost_per_token`;
      * `tpm` (`per_minute_limits`: model_limits, model_tpm, provider_tpm);
      * a learned limit in unit `tokens` (`learned`, a `plan_limits` row) in any window;
      * a free tier's `tpd` (`tier_limits`, `free_tier.limits`);
      * an account meter whose unit counts tokens (`units`, the units of the quota windows; table `UNIT_COUNTS_TOKENS`: `neurons` yes;
        `requests`, `usd`, `percent`, `magicubes` no - usd and percent are decided by the price, the others are per call).
    Not read from names: only from the row, the policy and the stored limits."""
    if any(float(item.get(key) or 0) > 0 for key in ("price_in", "price_out", "purse_in", "purse_out",
                                                     "input_cost_per_token", "output_cost_per_token")):
        return True
    if per_minute_limits(item, pol or {})[0] or (tier_limits or {}).get("tpd"):
        return True
    tokens = ((learned or {}).get("limits") or {}).get("tokens") or {}
    if any(limit_of(value) for value in tokens.values()):
        return True
    return any(UNIT_COUNTS_TOKENS.get(str(unit), False) for unit in units)


__all__ = ['UNIT_COUNTS_TOKENS', 'row_key', 'store_keys', 'stored', 'stored_key', 'stored_sum', 'account_counter_lines', 'candidate_key', 'canonical_route', 'capacity_for', 'chain_rank', 'deny_names', 'deployment_id', 'deployment_key', 'effective_rpm', 'entry_request_cap', 'free_share', 'limit_of', 'model_limit', 'one_per_deployment', 'per_minute_limits', 'request_cap_of', 'request_caps_on_deployments', 'request_tokens_for', 'route_key', 'rpm_levels', 'share_account_rates', 'token_bound', 'unscoped_deny_spread']
