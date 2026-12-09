"""Read-only lane capabilities from the gateway's configuration and measured catalog."""
import datetime
import json
import os
import re
import time

# Weakest first: a lane's basis for a figure is the weakest source over every deployment its chain can reach.
BASIS_ORDER = ("unknown", "declared", "configured", "inherited", "measured_direct", "measured")
BASIS_KEYS = ("toolCall", "contextTokens", "outputTokens", "advanced_reasoning", "vision")
CARDS_MAX_AGE_SEC = 86400      # a published `lane_cards` older than this is not served; the door builds as before


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _weakest(sources):
    sources = [source if source in BASIS_ORDER else "unknown" for source in sources]
    return min(sources, key=BASIS_ORDER.index) if sources else "unknown"


def _band(classes, complete):
    """free: all free; included: all included; priced: all in {included, priced} with some priced; mixed: free with a paid class; else unknown."""
    if not complete or not classes or not classes <= {"free", "included", "priced"}:
        return "unknown"
    if classes == {"free"}:
        return "free"
    if classes == {"included"}:
        return "included"
    if "free" in classes:
        return "mixed"
    return "priced"


def build_snapshot(config, facts_for, origin="free-llm-gateway", now=None, names=None, is_public_name=None, checked_at=None):
    groups = {}
    for row in config.get("model_list") or []:
        groups.setdefault(row["model_name"], []).append(row)
    edges = {}

    def link(name, targets):
        ordered = edges.setdefault(name, [])
        ordered.extend(target for target in targets if target not in ordered)

    for kind in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        for mapping in (config.get("router_settings") or {}).get(kind) or []:
            for name, targets in mapping.items():
                link(name, targets)
    aliases = (config.get("router_settings") or {}).get("model_group_alias") or {}

    def alias_targets(value):
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return alias_targets(value.get("model"))
        if isinstance(value, (list, tuple)):
            return [target for item in value for target in alias_targets(item)]
        return []

    for name, target in aliases.items():
        link(name, alias_targets(target))
    generated = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat()

    def card(name):
        order, pending = [], [name]                      # the chain, head first: the group itself, then its fallbacks depth-first in listed order
        while pending:
            current = pending.pop()
            if current in order:
                continue
            order.append(current)
            pending.extend(reversed(edges.get(current, ())))
        seen = set(order)
        rows = [row for target in order for row in groups.get(target, ())]
        facts = [facts_for(row) for row in rows]
        complete = bool(rows) and all(target in groups or (target in aliases and alias_targets(aliases[target])) for target in seen)
        classes = {(row.get("model_info") or {}).get("price_class", "unknown") for row in rows}
        price = "unknown"
        if complete and classes == {"free"}:
            price = "free"
        elif complete and classes and classes <= {"included", "priced"}:
            price = "premium"
        elif complete and len(classes) > 1:
            price = "mixed"
        contexts = [fact.get("contextTokens") for fact in facts]
        outputs = [fact.get("outputTokens") for fact in facts]
        capabilities = set(facts[0].get("capabilities", ())) if facts else set()
        for fact in facts[1:]:
            capabilities.intersection_update(fact.get("capabilities", ()))
        limits = complete and all(map(_positive, contexts)) and all(map(_positive, outputs))
        families = []
        for fact in facts:
            if fact.get("family") and fact["family"] not in families:
                families.append(fact["family"])
        basis = {key: _weakest([(fact.get("sources") or {}).get(key) for fact in facts] if complete else []) for key in BASIS_KEYS}
        stamps = [fact["checkedAt"] for fact in facts if fact.get("checkedAt")]
        return {
            "priceClass": price,
            "band": _band(classes, complete),
            "toolCall": complete and all(fact.get("toolCall") is True for fact in facts),
            "contextTokens": min(contexts) if complete and all(map(_positive, contexts)) else 0,
            "headContextTokens": contexts[0] if facts and _positive(contexts[0]) else 0,
            "outputTokens": min(outputs) if complete and all(map(_positive, outputs)) else 0,
            "limitsComplete": bool(limits),
            "capabilities": sorted(capabilities),
            "families": families,
            "basis": basis,
            "checkedAt": max(stamps) if stamps else (checked_at or generated),
            "deploymentCount": len(rows),
            "fallbackGroupCount": len(seen),
        }

    lanes = {}
    for name in sorted(set(groups) | set(aliases) if names is None else names):
        lanes[name] = card(name)
    for name, lane in lanes.items():                     # `<base>-free` / `<base>-paid` next to a lane `<base>`
        base = re.sub(r"-(free|paid)$", "", name)
        if base != name and base in lanes:
            lane["variantOf"] = base
    public = []
    for name in sorted(groups):
        if is_public_name is not None and is_public_name(name):
            one = card(name)
            public.append({"id": name, "band": one["band"], "contextTokens": one["contextTokens"], "outputTokens": one["outputTokens"],
                           "toolCall": one["toolCall"], "basis": {key: one["basis"][key] for key in ("toolCall", "contextTokens", "outputTokens")}})
    return {"schemaVersion": 1, "gatewayOrigin": origin, "generatedAt": generated, "lanes": lanes, "publicModels": public}


def load_facts():
    """`(facts_for, checked_at)` over the gateway's catalogue and bench. `facts_for(deployment)` returns the figures and, in `sources`, where each came from."""
    import capability_carry
    import gateway_store
    import provider_map

    catalog = gateway_store.read_json("model-catalog", {}, strict=True).get("models", {})
    bench = gateway_store.read_json("bench-big", {}, strict=True)
    measured = capability_carry.bench_verdict(bench)
    catalog_index = {(provider, row["id"]): row for provider, rows in catalog.items() for row in rows}
    stamps = []
    for store in ("model-catalog", "bench-big"):
        try:
            stamps.append(os.path.getmtime(gateway_store.store_path(store)))
        except OSError:
            pass
    checked = datetime.datetime.fromtimestamp(max(stamps), datetime.timezone.utc).isoformat() if stamps else None

    def tool_source(provider, model, row):
        """measured (the gateway bench), measured_direct (`tools_ok_direct`), inherited, declared or unknown: where `own_tools` took its answer from."""
        direct = False
        for name in [provider] + sorted(provider_map.account_names(provider) - {provider}):
            for candidate in (model, provider_map.without_free_tag(model)):
                entry = bench.get("%s|%s" % (name, candidate)) or {}
                if entry.get("tools_ok") is not None:
                    return "measured"
                direct = direct or entry.get("tools_ok_direct") is True
        if direct:
            return "measured_direct"
        if capability_carry.own_tools(row, None) is None:
            return "unknown"
        return "inherited" if row.get("tools_inherited_from") else "declared"

    def catalog_source(row, field):
        value = row.get(field)
        if value is None or value == [] or value == "":
            return "unknown"
        return "inherited" if row.get(field + "_inherited_from") else "declared"

    def facts_for(deployment):
        info = deployment.get("model_info") or {}
        params = deployment.get("litellm_params") or {}
        provider = provider_map.store_basket_of_params(params)
        model = provider_map.upstream_id(params)
        matches = [catalog_index[(name, model)] for name in sorted(provider_map.names_of(provider))
                   if (name, model) in catalog_index]
        row = matches[0] if matches else {}
        context, context_source = row.get("context"), catalog_source(row, "context")
        window = capability_carry.context_limit(context, info.get("max_input_tokens"))
        if window is not None and window != context:
            context, context_source = window, "configured"
        output, output_source = row.get("max_output"), catalog_source(row, "max_output")
        limit = capability_carry.output_limit(output, params)
        if limit is not None and limit != output:
            output, output_source = limit, "configured"
        modalities = row.get("input_modalities")
        sees = isinstance(modalities, list) and "image" in modalities
        caps = (["advanced_reasoning"] if row.get("reasoning") is True else []) + (["vision"] if sees else [])
        stamp = row.get("identity") if isinstance(row.get("identity"), dict) else {}
        family = stamp.get("family")
        if not family and model:
            try:
                import lane_served
                family = lane_served.family(model)
            except Exception:                           # noqa: BLE001 - no family is no claim, never a crash
                family = None
        return {"toolCall": capability_carry.own_tools(row, measured(provider, model)),
                "contextTokens": context, "outputTokens": output, "capabilities": caps, "family": family or None, "checkedAt": checked,
                "sources": {"toolCall": tool_source(provider, model, row), "contextTokens": context_source, "outputTokens": output_source,
                            "advanced_reasoning": catalog_source(row, "reasoning"), "vision": catalog_source(row, "input_modalities")}}
    return facts_for, checked


def cards_document(config):
    """The lane cards of `config`, built from the gateway's evidence: what the planner publishes (`lane_rules.publish_cards`) and the door builds when
    nothing fresh is published."""
    import env
    import identity

    facts_for, checked = load_facts()
    return build_snapshot(config, facts_for, origin=env.setting("TASK_CAPABILITIES_ORIGIN", "free-llm-gateway"),
                          names=lane_names(config, identity.is_public_name), is_public_name=identity.is_public_name, checked_at=checked)


def config_digest(config):
    """SHA-256 of what the cards are computed from: every `model_list` row (name, params, model_info) and the router's chains and alias map. Canonical JSON
    (sorted keys), so a reordered dict hashes alike; the rest of the config (keys, general settings) does not move the cards and is left out."""
    import hashlib

    router = (config or {}).get("router_settings") or {}
    parts = {"model_list": (config or {}).get("model_list") or [],
             "router": {key: router.get(key) for key in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks", "model_group_alias")}}
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()


def published_cards(now=None):
    """The document the planner put into guard.json (`lane_cards`) when it is there, fresh and computed from the config the gateway holds now, else None.
    Tools that edit config.yaml without a planner run (`model-guard` alias re-point, `model-prune`, `provider-apply`, `model-watch`) change the digest."""
    import env
    import gateway_store

    cards = (gateway_store.read_json("guard", {}) or {}).get("lane_cards")
    if not isinstance(cards, dict) or not isinstance(cards.get("lanes"), dict) or not cards["lanes"] or not isinstance(cards.get("publicModels"), list):
        return None
    try:
        limit = float(env.setting("TASK_CAPABILITIES_CARDS_MAX_AGE_SEC", CARDS_MAX_AGE_SEC))
        age = (time.time() if now is None else now) - float(cards.get("written"))
    except (TypeError, ValueError):
        return None
    if age < 0 or age > limit:
        return None
    if not cards.get("configDigest") or cards["configDigest"] != config_digest(gateway_store.load_config()):
        return None
    return {"schemaVersion": 1, "gatewayOrigin": cards.get("gatewayOrigin") or "free-llm-gateway", "generatedAt": cards.get("generatedAt"),
            "lanes": cards["lanes"], "publicModels": cards["publicModels"]}


def read_snapshot():
    import gateway_store

    return published_cards() or cards_document(gateway_store.load_config())


def lane_names(config, is_public_name):
    """The names a client is shown: lane groups and aliases, never a public `<account>:<model>` name and never a
    fallback step (`<lane>-fbN`). A step can be a group or an alias key - on a live gateway `code-fb6` arrives as
    a `model_group_alias` key (2026-11-18) - so both are filtered alike."""
    def shown(name):
        return not is_public_name(name) and not re.search(r"-fb\d+$", str(name))
    names = {row["model_name"] for row in config.get("model_list") or [] if shown(row["model_name"])}
    names.update(name for name in (config.get("router_settings") or {}).get("model_group_alias") or {} if shown(name))
    return names
