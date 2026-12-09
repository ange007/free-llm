"""What a provider's model listing holds and says a model costs: one reading for every tool that reads a listing (`model-catalog`,
`provider-discover`, the orchestrator's `oh-model-audit`). Which models a payload lists is `listed_items`, by the registry's listing description
(`provider_map.listing`): no tool writes a parser of one provider's listing.

Two shapes are in use. A flat `pricing: {prompt, completion}` of per-token figures (OpenRouter prints them as strings), and a
`pricings: {prompt: [tier, ...], completion: [...]}` of tiers, each `{value, unit, currency, conditions?}` - a long-prompt tier carries
`conditions.prompt_tokens.gte`. Both come out as USD per million tokens, or None where the listing states none.
"""
import re

UNIT_TO_MILLION = {"permtokens": 1.0, "permillion": 1.0, "pertokens": 1e6, "pertoken": 1e6, "perktokens": 1e3}


def listed_items(payload, spec=None):
    """`[(id, item)]` a model listing holds, read as the registry's description says (`provider_map.listing`): the list under `root` (else `data`,
    `models` or `items`, or the payload itself), the id under `id` (else `id`, `name` or `model`) without the `strip` prefix, and only the items
    whose `methods.field` names one of `methods.any` (an item that names none is kept). A plain string is an id. None for a payload that is no listing."""
    spec = spec or {}
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get(spec["root"]) if spec.get("root") else (payload.get("data") or payload.get("models") or payload.get("items"))
    else:
        items = None
    if not isinstance(items, list):
        return None
    methods = spec.get("methods") if isinstance(spec.get("methods"), dict) else {}
    strip, out = str(spec.get("strip") or ""), []
    for item in items:
        item = {"id": item} if isinstance(item, str) else item
        if not isinstance(item, dict):
            continue
        mid = str((item.get(spec["id"]) if spec.get("id") else (item.get("id") or item.get("name") or item.get("model"))) or "").strip()
        mid = mid[len(strip):] if strip and mid.startswith(strip) else mid
        named = item.get(methods.get("field")) if methods.get("field") else None
        if mid and not (named and not set(named) & set(methods.get("any") or ())):
            out.append((mid, item))
    return out


def listed_context(item, spec=None):
    """The context window an item states under the description's `context` field (else `context_length`), or 0."""
    value = (item or {}).get((spec or {}).get("context") or "context_length")
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def per_million(value):
    """USD per million tokens from a per-token price printed as a string (`"0.000002"`); None when it printed none."""
    try:
        return None if value in (None, "") else float(value) * 1e6
    except (TypeError, ValueError):
        return None


def _bound(raw):
    """A tier's `gte` as a number: a listing may print it as a string; missing or unreadable is 0."""
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def tiered_price(tiers):
    """USD per million tokens out of `pricings.<kind>`. The base tier (lowest `gte`, or none) is the price; a model is free only when
    EVERY tier is zero, so a zero base tier with a paid tier above it is priced at the cheapest paid tier. A tier in a unit that is not
    per token (per second, per count) states no token price and is skipped. None when nothing usable."""
    values = []
    for tier in tiers if isinstance(tiers, list) else []:
        if not isinstance(tier, dict):
            continue
        factor = UNIT_TO_MILLION.get(re.sub(r"[^a-z]", "", str(tier.get("unit") or "").lower()))
        try:
            value = float(tier["value"]) * factor
        except (KeyError, TypeError, ValueError):
            continue
        condition = (tier.get("conditions") or {}).get("prompt_tokens") if isinstance(tier.get("conditions"), dict) else None
        values.append((_bound((condition or {}).get("gte")), value))
    if not values:
        return None
    values.sort()
    paid = [value for _, value in values if value > 0]
    return values[0][1] if values[0][1] or not paid else min(paid)


def listing_prices(item):
    """`(price_in, price_out)` in USD per million tokens as the listing states them, each None when it states none."""
    flat = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    tiers = item.get("pricings") if isinstance(item.get("pricings"), dict) else {}
    pin, pout = per_million(flat.get("prompt")), per_million(flat.get("completion"))
    if pin is None:
        pin = tiered_price(tiers.get("prompt"))
    if pout is None:
        pout = tiered_price(tiers.get("completion"))
    return pin, pout
