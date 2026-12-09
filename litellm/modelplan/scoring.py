"""`modelplan.scoring` - how a route is scored: the weights, what a lane is for (`role`, `is_loop`, `needs_tools`, `paid_tail` over `lane_roles`), the
measures a pool is normalised by (`measures`, `normalize_pool`), `score`, `rating_of` and the rating backfill from the index (`near_index_key`,
`backfill_ratings`). Level 3: it may import levels 0-2.
"""

import re

import gateway_store
import lane_roles

from modelplan import evidence as _evidence
from modelplan import quota as _quota
from modelplan import settings as _settings
from modelplan import state as _state
from modelplan import stores as _stores


def _log_scale(value, lo, hi):
    """0..1 on a log scale: 300 ms vs 3 s is a real difference, 30 s vs 33 s is not."""
    import math
    if not value or value <= 0:
        return None
    v = max(lo, min(hi, float(value)))
    return (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))


def role(name, pol=None):
    """What lane `name` is for (`lane_roles.role_of`) under `pol`, else under the policy this run loaded."""
    return lane_roles.role_of(name, _state.POLICY_CACHE if pol is None else pol)


def is_loop(name, pol=None):
    """A lane a room runs a loop of steps on (role `shape: loop`)."""
    return role(name, pol)["shape"] == "loop"


def needs_tools(name, pol=None):
    """A lane where a model must call tools reliably (role `tools: true`)."""
    return role(name, pol)["tools"] is True


def paid_tail(name, pol=None):
    """A lane where a priced deployment may only stand behind every free one (role `paid: tail`)."""
    return role(name, pol)["paid"] == "tail"


def monthly_cost(item, tier_name):
    """Dollars a month at this tier's measured size and peak, or 0.0 for a free model."""
    if item.get("free"):
        return 0.0
    tok = (_stores.load_json_cached(_settings.TOKENS) or {}).get(tier_name) or {}
    peak = (_stores.load_usage() or {}).get(tier_name) or 0
    if not peak:
        return None
    per_call = ((tok.get("in") or 0) * (item.get("price_in") or 0)
                + (tok.get("out") or 0) * (item.get("price_out") or 0)) / 1e6
    return round(per_call * peak * 30, 2)


def measured_agentic(item):
    """Our agentic score from measurements: tool calls, correctness at 30k, and speed at that size.

    Needed where the external index is silent or imputes. The formula is deliberately simple: making a
    tool call weighs most (that is what agentic means), correctness at our own size comes next.
    The ceiling of 70 means "it works for us", not "better than everything else".
    """
    big = _evidence.big_for(item)
    rate = big.get("tools_rate")
    if big.get("tools_ok") is not True and not rate:
        return None
    score = 0.0
    score += 40.0 * float(rate if rate is not None else 1.0)          # the main thing: does it really call a tool
    tries, correct = big.get("big_ok") or 0, big.get("big_correct") or 0
    if tries:
        score += 20.0 * (float(correct) / float(tries))               # and does it lie at our size
    # Speed weighs almost as much as correctness: a 17-second step multiplied by a hundred steps is a
    # different job from a half-second one. The first version of this formula gave speed almost nothing,
    # and the `code` tier ended up led by a 17 s model while a 0.5 s one stood next to it.
    latency = big.get("big_latency")
    if latency:
        seconds = max(0.2, float(latency) / 1000.0)
        if seconds <= 1:
            score += 25.0
        elif seconds <= 3:
            score += 20.0
        elif seconds <= 6:
            score += 14.0
        elif seconds <= 10:
            score += 9.0
        elif seconds <= 20:
            score += 4.0
        else:
            score += 1.0
    bench = item.get("bench")
    checked = item.get("checked") or 4
    if bench is not None and checked:
        score += 10.0 * min(1.0, float(bench) / float(checked))       # our four tasks, when they exist
    # Calibration: our scale must not be more generous than the index's, or a measured mediocrity
    # outranks a published strong one. A ceiling of 50 means "proven to work for us" — enough for a
    # tier's threshold (55 minus the 10-point relief), and not enough to overtake a genuine 52+ in `flash-lite`.
    return min(50.0, round(score * 0.55, 1))


def rating_of(item, tier_name, tier):
    """The score for the capability this tier needs, falling back to the overall one.

    A value the index derived from another benchmark is discounted: it carries the error of the fit on top of
    the error of the source, so it should not beat a published number it is a point or two above.
    """
    want_cat = (tier or {}).get("rating_category") or role(tier_name)["category"]
    cats = item.get("categories") or {}
    published = None
    if want_cat != "overall" and cats.get(want_cat) is not None:
        published = cats[want_cat]
        if want_cat in (cats.get("imputed") or []):
            item["_rating_imputed"] = True
            published = published * 0.85
    if want_cat == "agentic":
        # Our measurement fills the gap where the index is silent or imputes: 107 of 260 agentic scores
        # in it are fitted, and for NIM models they are often absent entirely. A measurement is about our own work.
        ours = measured_agentic(item)
        if ours is not None and (published is None or item.get("_rating_imputed")):
            if published is None or ours > published:
                item["_rating_measured"] = True
                return ours, "agentic (our measurement)"
    if published is not None:
        return published, want_cat
    return item.get("quality"), "overall"


# bulk-is-scored-on-a-benchmark-its-own-requests-never-reach >>
def _relevant_latency(item, tier):
    """Which measured latency describes what THIS lane's requests actually feel: the ~30k-token bench
    for a lane that carries that much context, the small liveness probe for one that does not.

    `fast` and `bulk` ask `request_tokens: 6000` - a fifth of the size the big bench holds. Scoring
    them by `big_latency` anyway ranks every candidate on a request none of them will ever serve at
    that lane, which is how a 550B model (measured fast exactly once, at 30k, alongside a 120B one
    within 200 ms of it) tied a throughput lane's dominant `capacity` term instead of losing it on the
    speed a 6000-token request would actually show. Preserves the existing choice for a tier that
    really does carry ~30k+ (every role of agent steps): nothing there changes.
    """
    req = (tier or {}).get("request_tokens")
    big, small = _evidence.big_latency(item), item.get("latency")
    if req is not None and req < 20000:
        return small or big
    return big or small


def measures(item, tier_name="", tier=None):
    """Every criterion as 0..1, or None when unknown — unknown must not read as zero."""
    q, used_cat = rating_of(item, tier_name, tier)
    item["_rating_cat"] = used_cat
    bench, checked = item.get("bench"), item.get("checked") or 4
    cap = item.get("capacity")
    # The subscription's free band: it does not spend the purse, and the service publishes no daily
    # allowance. Without a number the capacity was zero, and the plan's best models never became primaries.
    # Only a **known** zero counts: a model with no published price costs an unknown amount, and giving it
    # a daily allowance would mean spending the purse through the most expensive of them. The figure is the
    # registry's (`adapter.quota.free_daily` of the account).
    free_daily = float(_quota.quota_spec(item.get("provider")).get("free_daily") or 0) if not cap else 0
    if free_daily and not float(item.get("purse_in") or 0) and not item.get("purse_unknown"):
        item["capacity"] = cap = int(free_daily)
        item["_capacity_free_lane"] = int(free_daily)
    # For a subscription the account is more accurate than a hand-written number: the purse knows what is left.
    derived = _quota.purse_capacity(item, _state.POLICY_CACHE or {})
    if derived is not None and (not cap or derived < cap):
        item["capacity"] = cap = derived
        item["_capacity_from_purse"] = derived
    if cap:
        cap = max(0, cap - _state.BOOKED.get(item.get("provider"), 0))
    price = item.get("price_in") or 0
    # Inside a subscription a call costs nothing, but the purse ($60/month across all models) is debited
    # at the published price. So between two models of the plan, the one leaving more purse behind wins.
    if not price and item.get("purse_in"):
        price = float(item["purse_in"])
    # No external ranking: our own tasks stand in for it at a discount. Four small tasks passed is
    # evidence of competence, so 4/4 is worth about 60% of the scale — not the top of it. Without this an
    # unranked model wins a thinking tier on speed alone, because the missing criterion is renormalised away.
    rating = (min(q, _settings.BEST_SCORE) / _settings.BEST_SCORE) if q is not None else None
    imputed = False
    # Our own tasks can also *raise* a rating, not only stand in for a missing one: three of four passed is
    # evidence about our work that no index has. Still discounted to 0.6 of the scale, because four small tasks
    # cannot show whether a model holds a twenty-step task together — that is what the agentic score is for.
    if bench is not None and checked:
        from_bench = min(1.0, bench / float(checked)) * 0.6
        if rating is None or from_bench > rating:
            imputed = rating is None
            rating = from_bench
    return {
        "rating": rating,
        "rating_imputed": imputed,
        "bench": min(1.0, bench / float(checked)) if bench is not None and checked else None,
        # inverted: lower latency is better
        # A slow verdict is a measurement, not a gap: scoring it as unknown lets the weights rescale and a
        # 40-second model wins a thinking tier on rating alone. That is how it happened.
        # Latency at ~30k matters more than a two-token probe: that one said 0.53 s for a route which
        # then spent 250 s on a step. Unusable at our size — speed 0. The probe speaks only for a route real traffic has not timed (`evidence.timed`).
        "speed": (0.0 if (item.get("probe_slow") and _evidence.timed(item) is None) or _evidence.big_unusable(item)
                  else ((1 - _log_scale(_relevant_latency(item, tier), 200, 60000))
                        if _relevant_latency(item, tier) else None)),
        "capacity": _log_scale(cap, 50, 100000) if cap else None,
        "price": 1.0 if item.get("free") else (1.0 / (1.0 + price)),
        "reliability": _evidence.reliability_of(item),
    }


def normalize_pool(models, tier_name, tier):
    """Rescale every criterion to the spread it actually has among these candidates.

    Without this, weight and influence are different things: a criterion ranging 0 to 1 beats one ranging
    0.64 to 0.86 however much weight the latter is given. And a criterion identical for everyone
    (reliability 1.00 for almost all) now contributes nothing instead of quietly taking its share.
    """
    parts = {}
    for m in models:
        parts[id(m)] = measures(m, tier_name, tier)
    ranges = {}
    for key in _settings.POOL_KEYS:
        values = [p.get(key) for p in parts.values() if p.get(key) is not None]
        if len(values) >= 2:
            low, high = min(values), max(values)
            if high - low > 1e-9:
                ranges[key] = (low, high)
    for m in models:
        row = dict(parts[id(m)])
        for key in _settings.POOL_KEYS:
            if row.get(key) is None:
                continue
            if key in ranges:
                low, high = ranges[key]
                row[key] = (row[key] - low) / (high - low)
            else:
                row[key] = None            # identical for everyone is a constant, not a criterion
        m["_pool_measures"] = row
    return models


def weighted_score(item, want, tier, tier_name=""):
    """Weighted sum of what is known, renormalised by the weight actually used.

    A model missing a criterion is neither rewarded nor punished for it: the weights of the criteria we do
    have are rescaled. Otherwise an unmeasured model would always lose to a measured one on every axis at
    once, which is a different claim than «we have not measured it».
    """
    weights = dict(_settings.DEFAULT_WEIGHTS.get(want) or _settings.DEFAULT_WEIGHTS["quality"])
    weights.update(role(tier_name)["weights"] or {})        # a role that ranks by one rating alone (`lane_roles.RATING_ONLY`); the policy's tier says it last
    weights.update((tier or {}).get("weights") or {})
    if role(tier_name)["few_calls"]:
        weights["capacity"] = 0
    # Pool-normalised values when they were computed: without them a criterion's weight does not equal
    # its influence — a wider spread beats a bigger weight (capacity 0.00-0.93 against rating 0.64-0.86).
    vals = item.get("_pool_measures") or measures(item, tier_name, tier)
    total, used = 0.0, 0.0
    for name, w in weights.items():
        v = vals.get(name)
        if name == "rating_imputed" or v is None or not w:
            continue
        total += w * v
        used += w
    item["_measures"] = vals
    raw = (total / used) if used else 0.0
    # Measured health, as a drift rather than a verdict: only `broken` failures move this, so a model that
    # spent the day rate-limited is not punished for somebody else's window.
    factor = _evidence.health_factor(item)
    if factor < 1.0:
        item["_health_factor"] = factor
    item["_score"] = raw * factor
    return item["_score"]


def score(item, want):
    """One number per model for the tier being filled, so the ordering is explicit rather than implied.

    Quality carries the ordering. Our bench adjusts it by a few points — four checkable tasks are evidence of
    competence, not a substitute for a capability index — and measured latency breaks ties, because the same
    model at two providers has differed twelvefold here.
    """
    bench = item.get("bench")
    quality = item.get("quality") or 0
    latency = item.get("latency") or 0
    # 4/4 is worth +6, 2/4 nothing, 0/4 costs 6: a nudge, not a verdict
    measured = ((bench - 2) * 3) if bench is not None else 0
    if want == "speed":
        # fast is about answering now; quality only has to clear the tier's floor
        return (latency or 10_000, -quality, -measured)
    if want == "throughput":
        # bulk is measured in steps finished per hour: how many the provider allows, then how fast each is
        return (-(item.get("capacity") or 0), item.get("latency") or 10_000, -quality)
    if want == "balance":
        return (-(quality + measured), latency or 10_000)
    # equal quality, unequal service: the same model at two providers differed by 12x when measured
    # equal quality, unequal service: the same model at two providers differed by 12x when measured
    return (-(quality + measured), item.get("latency") or 10_000, item.get("price_in") or 0)


def _flat_name(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def id_stem(model_id):
    """(flat id, flat stem): the id without provider directory, `:free`-style tag, precision tag and a
    flagship's size tail. Variant words (`super`, `ultra`, `flash`, `lite`, `pro`) stay in both."""
    raw = str(model_id or "").lower()
    if "latest" in raw or raw.split("/")[-1].startswith("~"):
        return "", ""          # a moving alias names whatever the vendor points it at this week
    text = raw.split("/")[-1].lstrip("~").split(":")[0]
    whole = _flat_name(text)
    stripped = _settings._NOISE_TAIL.sub("", text)
    stripped = _settings._SIZE_TAIL.sub("", stripped)
    stripped = _settings._NOISE_TAIL.sub("", stripped)
    return whole, _flat_name(stripped)


def key_stem(key):
    """The same reduction for an index key, which is already flat: vendor word, precision and size tail off."""
    flat = _flat_name(key)
    flat = _settings._FLAT_QUANT.sub("", flat)
    flat = _settings._FLAT_SIZE_TAIL.sub("", flat)
    flat = _settings._FLAT_QUANT.sub("", flat)
    for vendor in _settings.INDEX_VENDORS:
        if flat.startswith(vendor) and len(flat) > len(vendor) + 3:
            flat = flat[len(vendor):]
            break
    return flat


def index_groups(index):
    """({flat key: [keys]}, {key stem: [keys]}) of the index's rated rows, in index order: what `near_index_key` matches an id against. Made once
    for a pass over many ids (`backfill_ratings`: ~500 ids against ~1,000 keys was 457,000 stem reductions a planner run)."""
    by_flat, by_stem = {}, {}
    for key in index:
        if not isinstance(index[key], (dict, int, float)):
            continue
        by_flat.setdefault(_flat_name(key), []).append(key)
        by_stem.setdefault(key_stem(key), []).append(key)
    return by_flat, by_stem


def near_index_key(model_id, index, groups=None):
    """(key, status) for an id the catalogue left unrated. `status` is "exact", "variants", "none" or "ambiguous".

    Only noise is stripped: the provider directory, `:free`, a precision tag, and a flagship's size tail
    (`-120b-a12b`). A variant word or a small size is part of the name, so `nemotron-3-super` never takes
    `nemotron-3-ultra`'s row, `flash` never `flash-lite`'s, `20b` never `120b`'s. Two keys that disagree
    on the rating are reported ambiguous and none is returned; nothing is guessed - unless they are one model in several precisions
    (`quantization_variants`): the status is then "variants" and the keys come back as a list.
    """
    whole, stem = id_stem(model_id)
    if not whole:
        return None, "none"
    by_flat, by_stem = groups if groups is not None else index_groups(index)
    for options in (by_flat.get(whole), by_flat.get(stem) if stem != whole else None,
                    by_stem.get(stem) if stem else None):
        if not options:
            continue
        def numbers(key):
            row = index[key]
            if not isinstance(row, dict):
                return (row,)
            return tuple(row.get(c) for c in ("overall", "agentic", "coding", "reasoning"))
        distinct = {numbers(k) for k in options}
        if len(distinct) == 1:
            return sorted(options)[0], "exact"
        # BenchLM keys one row under several spellings of its name (`x-3.5-y`, `x-35-y`): rows that carry the same numbers are one
        curated = [k for k in options if isinstance(index[k], dict) and index[k].get("source") == "benchlm"]
        if curated and len({numbers(k) for k in curated}) == 1:
            return sorted(curated)[0], "exact"
        if quantization_variants(options, index):
            return sorted(options), "variants"
        return sorted(options), "ambiguous"
    return None, "none"


def quantization_variants(options, index):
    """`(base key or None, row)` when every key in `options` is ONE model in different precisions or packagings, else None.

    The same weights published as `x`, `x-fp8`, `x-nvfp4` are three index rows, and a deployment called `x-free` fits all three. That is
    not an ambiguity between models, so it is not left unrated. The test is by data, never by name: every row is a dict with the SAME
    non-empty `family_key`, and the keys are the same flat name once a tail from `settings.QUANT_VARIANT_SUFFIXES` is taken off. A
    different family, or one family at a different size (`x-8b`, `x-70b`), is not matched here and stays ambiguous.

    The base is the key with no such tail, when it is among the options: that is the unquantized model. With no base the row is the most
    conservative one: per category the lowest value any variant carries, and only a category every variant carries (a number missing from
    one of them is not guessed), flagged `imputed` when every variant that sets the lowest value has it imputed. Nothing here is a model name.
    """
    keys = sorted(options)
    rows = [index.get(k) for k in keys]
    if len(keys) < 2 or not all(isinstance(r, dict) for r in rows):
        return None
    families = {r.get("family_key") for r in rows}
    if len(families) != 1 or not next(iter(families)):
        return None
    flats = {k: _flat_name(k) for k in keys}
    stems = {k: _settings._FLAT_QUANT_VARIANT.sub("", flats[k]) for k in keys}
    if len(set(stems.values())) != 1 or not next(iter(stems.values())):
        return None
    bases = [k for k in keys if stems[k] == flats[k]]
    if len(bases) == 1:
        return bases[0], index[bases[0]]

    def number(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    merged = {f: v for f, v in rows[0].items() if f in _settings.INDEX_META and not number(v)}
    imputed = []
    for field in sorted({f for r in rows for f in r if f not in _settings.INDEX_META or f == "overall"}):
        values = [r.get(field) for r in rows]
        if not all(number(v) for v in values):
            continue
        merged[field] = low = min(values)
        if all(field in (r.get("imputed") or []) for r, v in zip(rows, values) if v == low):
            imputed.append(field)
    if not number(merged.get("overall")):
        return None
    if imputed:
        merged["imputed"] = imputed
    return None, merged


def backfill_ratings(models, index=None, speak=print):
    """Rate a row the catalogue left with no score at all from the index, by `near_index_key`. Returns
    how many were rated. A row that already has a quality or a category score is never touched."""
    if index is None:
        index = gateway_store.read_json(_settings.QUALITY_INDEX, {})
    if not isinstance(index, dict) or not index:
        return 0
    done, unclear, groups = 0, [], None
    for m in models:
        cats = m.get("categories") or {}
        if m.get("quality") is not None or any(isinstance(v, (int, float)) and not isinstance(v, bool)
                                               for v in cats.values()):
            continue
        groups = groups if groups is not None else index_groups(index)       # the index is not changed by this pass: its groups are made once
        key, status = near_index_key(m.get("id"), index, groups)
        if status == "ambiguous":
            unclear.append((m.get("id"), key))
            continue
        by = None
        if status == "variants":
            # one model in several precisions: the unquantized key when it is there, else the lowest value per category
            base, row = quantization_variants(key, index)
            by = ("model-plan quantization-variants: base %s" % base if base
                  else "model-plan quantization-variants: lowest of %s" % ", ".join(key))
            key = base or ", ".join(key)
        elif status != "exact":
            continue
        else:
            row = index[key]
        if isinstance(row, dict):
            overall = row.get("overall")
            cats = {k: v for k, v in row.items() if k not in _settings.INDEX_META}
        else:
            overall, cats = row, {}
        if not isinstance(overall, (int, float)):
            continue
        m["quality"] = round(float(overall), 1)
        m["categories"] = cats
        m["matched_as"] = "exact"
        m["matched_by"] = by or "model-plan near key %s" % key
        done += 1
        if done <= 10:
            speak("  rating: %s read as %s (%.1f)" % (m.get("id"), ("index key %s" % key) if not by else by.replace("model-plan ", "", 1), float(overall)))
    for mid, keys in unclear[:10]:
        speak("  rating: %s fits more than one index key (%s) - left unrated, not guessed"
              % (mid, ", ".join(keys[:4])))
    return done


def published_rating(item, name, tier):
    """The index's number for what this lane is judged on, or None when the index has none for the row.
    Our own measurement (`measured_agentic`) is evidence, not a rating, and is never returned here."""
    want_cat = (tier or {}).get("rating_category") or role(name)["category"]
    cats = item.get("categories") or {}
    if want_cat != "overall" and isinstance(cats.get(want_cat), (int, float)):
        value = float(cats[want_cat])
        if want_cat in (cats.get("imputed") or []):
            value *= 0.85                  # the same discount rating_of() gives a fitted score
        return value
    quality = item.get("quality")
    return float(quality) if isinstance(quality, (int, float)) and not isinstance(quality, bool) else None


def quality_class(item, name, tier):
    """0: rated at or above the lane's floor; 1: rated under it; 2: no rating."""
    value = published_rating(item, name, tier)
    if value is None:
        return 2
    return 0 if value >= float((tier or {}).get("min_quality") or 0) else 1

__all__ = ['_flat_name', '_log_scale', '_relevant_latency', 'backfill_ratings', 'id_stem', 'index_groups', 'is_loop', 'key_stem', 'measured_agentic', 'measures', 'monthly_cost', 'near_index_key', 'needs_tools', 'normalize_pool', 'paid_tail', 'published_rating', 'quality_class', 'quantization_variants', 'rating_of', 'role', 'score', 'weighted_score']
