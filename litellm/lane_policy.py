# -*- coding: utf-8 -*-
"""Where a provider's models may be used: ONE setting per provider and per price class.

`providers.yaml` holds, per provider (its allowance basket):

    lanes:
      openrouter:
        free: all                 # where its FREE models may be used
        paid: strong_last         # where its PRICED models may be used (an unknown price counts as priced)
        order: 2                  # its place among the strong-lane / last-chance providers (1 first); absent = the back
        owner_set: {free: false, paid: true}     # a class the OWNER chose by hand: a recommendation never overwrites it

Each class takes one value:

    all           every lane (the room lanes, the strong single-shot lane `lead`, `last-chance`)
    strong_last   the strong single-shot lane (internal name `lead`) and `last-chance` only - no room lane
    last          `last-chance` only
    off           nowhere

This module is the ONE reader. Nothing else parses the block: the planner, the gateway tools and the writers ask `setting`,
`queued`, `lead_marked` or take the legacy views `legacy`/`normalise` give, which let every reader written for the three older
blocks (`paid:`, `lead:`, `last_chance:`) serve a policy that holds `lanes:` without a change of its own. A basket that `lanes:`
does not name is read the old way, so a policy migrates one provider at a time or all at once (`migrate_text`), and a policy
with no `lanes:` at all plans exactly as before.

Pure rules over plain dicts and text; the registry is read only through `provider_map` (two names of one account are one).
No provider is named here: what a lane means follows the setting, the recommendation follows the facts it is given.
"""
import os
import re
import sys

for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "provider_map.py")):
        sys.path.insert(0, _base)
        break
import provider_map                                                # noqa: E402
try:
    import key_slots                                              # noqa: E402  (the names of a provider's several keys)
except ImportError:                                               # pragma: no cover - a library older than them: the first key's rows only
    key_slots = None

VALUES = ("all", "strong_last", "last", "off")
KINDS = ("free", "paid")
ROOM, LEAD, LAST = "room", "lead", "last"
LANES_OF = {"all": (ROOM, LEAD, LAST), "strong_last": (LEAD, LAST), "last": (LAST,), "off": ()}
NO_ORDER = 10 ** 6
LEGACY_BLOCKS = ("paid", "lead", "last_chance", "last_hope")        # the keys `lanes:` replaces (`last_hope` was already unread)


# --- one matcher for a pattern written against a model name (deny list, model_capacity) -----------------------------------
# A hand-written pattern is a family fragment matched by substring on purpose (`gemma` catches every Gemma). A pattern a TOOL
# wrote names one model: `gemini-x-flash` parked for its daily limit must not ban `gemini-x-flash-lite`. Auto vs owner is told
# apart by the entry itself: `exact: true`, or what every earlier `model-daily-cap` entry already carries - `kind: temporal` and
# a reason that starts `daily limit`. Everything else (owner text, bare strings, structural/policy/capability kinds) keeps the
# substring rule.

def is_daily_limit(reason):
    """True for the reason `model-daily-cap` gives a model parked for the day: `daily limit (<day>), spent N of N`. A fact about
    the account's allowance that a clock lifts, not about the model."""
    return str(reason or "").startswith("daily limit")


def is_exact_deny(rule):
    """True when a deny entry was written by a tool for one exact model (see the block comment above)."""
    if not isinstance(rule, dict):
        return False
    if rule.get("exact") is True:
        return True
    return str(rule.get("kind") or "") == "temporal" and is_daily_limit(rule.get("reason"))


def name_matches(pattern, names, exact=False):
    """Does `pattern` name one of `names` (every spelling a route goes by)? `exact`: equality; otherwise substring."""
    pattern = str(pattern)
    if exact:
        return any(pattern == str(name) for name in names)
    return any(pattern in str(name) for name in names)


def deny_matches(pattern, rule, names):
    """The deny list's one matcher: exact for a tool-written entry, substring for everything the owner wrote."""
    return name_matches(pattern, names, exact=is_exact_deny(rule))


def pick_pattern(patterns, names):
    """The key of `patterns` that names this model best: an exact name first, else the longest substring (ties: declared
    order). `None` when none matches. `model-daily-cap.allowance` reads `model_capacity` through this, so a short family
    fragment declared first cannot shadow the longer name of a sibling."""
    best = None
    for pattern in patterns:
        if name_matches(pattern, names, exact=True):
            return pattern
        if name_matches(pattern, names) and (best is None or len(str(pattern)) > len(str(best))):
            best = pattern
    return best


# ------------------------------------------------------------------------------------------------ the reader
def lanes_of(pol):
    """`{basket: settings}` of the policy's `lanes:` block ({} when it has none or it is not a mapping)."""
    raw = (pol or {}).get("lanes") if isinstance(pol, dict) else None
    return {str(b): c for b, c in raw.items() if isinstance(c, dict)} if isinstance(raw, dict) else {}


def entry_key(lanes, name):
    """The key of `lanes` that holds the account `name` (any spelling of it), else None. The account's own name comes first, then the one given,
    then a former name: in the period between a rename and `allowance-rename` a policy can hold two entries, and `normalise` keeps the one under
    the account's own name - so does every reader of the raw text."""
    names = {str(name)} | provider_map.account_names(name)
    own = provider_map.basket_of(str(name))
    for key in [own, str(name)] + sorted(names):
        if key and key in lanes and key in names:
            return key
    return None


def explicit(pol, name):
    """The `lanes:` entry of the account `name` names (either spelling of it), else None."""
    lanes = lanes_of(pol)
    if not lanes or not name:
        return None
    key = entry_key(lanes, name)
    return lanes[key] if key in lanes else None


def norm(found):
    """A class value as `VALUES` spells it, else None. YAML 1.1 reads an unquoted `off` as False (and `on` as True), so a person who
    writes `paid: off` by hand means `off`: False is `off`, True is `all`."""
    if found is False:
        return "off"
    if found is True:
        return "all"
    return found if found in VALUES else None


def value_of(cfg, kind):
    """The class value an entry holds, else None (absent or not one of `VALUES`)."""
    return norm((cfg or {}).get(kind))


def is_metered(name):
    """True when the registry says the account bills per use, so a model with no stated price there is paid whatever the owner's
    list of free providers says: the entry is `free: false`, or its quota adapter's `billing` is `metered`. An unknown name, or an
    entry that says neither, is not metered."""
    entry = provider_map.entry_of(name)
    if not entry:
        return False
    quota = (entry.get("adapter") or {}).get("quota")
    return entry.get("free") is False or (isinstance(quota, dict) and quota.get("billing") == "metered")


def is_usd_budget(name):
    """True when the registry says the account's free access is a dollar budget: its quota adapter's `billing` is `free` and a meter
    counts `unit: usd` (free credits charged against a budget at list price). Such a model is free to us, but a call still costs list
    price, so the gateway must not price it at zero: measured 2026-10-07, all 3,582 calls of one such account had spend 0 while its
    console estimated $10.02, and the dollar estimate had nothing to measure. An unknown name, or an entry that says neither, is not."""
    entry = provider_map.entry_of(name)
    quota = ((entry or {}).get("adapter") or {}).get("quota")
    if not isinstance(quota, dict) or quota.get("billing") != "free":
        return False
    return any(isinstance(m, dict) and m.get("unit") == "usd" for m in quota.get("meters") or [])


def money_ceilings(pol):
    """`{basket: usd}` of the policy's `paid_daily_usd:` block: the most the OWNER lets one account charge in the account provider's day (`day_window`: UTC unless its registry entry says otherwise) (the list price of
    its calls in the gateway's spend log). A name is read as the account's basket (an id or a former name is the same account); a value
    that is no positive number is no ceiling. `quota-watch` turns each into a window of the quota state, `quota_gate` holds the account
    when it is spent: this is the one reader of the block, `provider-apply` the one writer."""
    raw = (pol or {}).get("paid_daily_usd") if isinstance(pol, dict) else None
    out = {}
    for name, value in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(value, bool):
            continue
        try:
            usd = float(value)
        except (TypeError, ValueError):
            continue
        if usd > 0:
            out[provider_map.basket_of(str(name)) or str(name)] = usd
    return out


def money_ceiling(pol, basket, now, entry=None):
    """`{usd, resets_at, reset_label, day_zone}` of the account's money ceiling (`money_ceilings`), None when the policy sets none: `resets_at` the epoch its
    day ends at - the provider's own day (`day_window`, its registry `adapter.day_zone`; UTC when it states none), when the gateway's hold on it lifts -
    and `reset_label` that moment as a person reads it (`00:00 UTC`, `00:00 <zone> (HH:MM UTC)`). `entry` (its registry entry) saves a registry lookup.
    `provider-state` publishes it for the panel, so no reader words the end of a ceiling's day by itself."""
    usd = money_ceilings(pol).get(provider_map.basket_of(str(basket)) or str(basket))
    if usd is None:
        return None
    import day_window                                             # the provider's own day: one reading, the one `quota-watch` holds the ceiling by
    who = entry if isinstance(entry, dict) else basket
    return {"usd": usd, "resets_at": int(day_window.window_in(day_window.zone_of(who), now)[1]), "reset_label": day_window.label(who, now),
            "day_zone": day_window.zone_of(who)}


def _raw_switches(pol):
    """`{account: bool}` of the policy's own `paid:` block as written (the legacy block `lanes:` replaces); {} when there is none."""
    raw = (pol or {}).get("paid") if isinstance(pol, dict) else None
    return {str(b): bool(v) for b, v in raw.items()} if isinstance(raw, dict) else {}


def paid_switches(pol):
    """`{account: bool}`: the owner's paid switch per account - the ONE reading of it (with `paid_accounts`). A policy that holds `lanes:` says it there (the
    priced class is not `off`; the live policy has no `paid:` block at all), an account `lanes:` does not name keeps the old `paid:` value; a policy
    `normalise` already read gives the same answer. Every "is this account paid" question starts here, so a tool that reads the raw block of a policy with
    `lanes:` cannot see no paid account at all. Whether a ROW is paid is `identity.paid_row` over this and the row's price class."""
    out = _raw_switches(pol)
    lanes = lanes_of(pol)
    if not lanes:
        return out
    # The answer of one policy text under one registry view is kept: the planner asks it for every row it weighs (measured 2026-11-11 on one gateway, 1.2 ms
    # a reading of the live `lanes:`, some ten thousand readings a run). The key is the two blocks' content, so a policy changed in place is read again.
    try:
        key = (id(provider_map.load()), repr(pol.get("paid")), repr(pol.get("lanes")))
    except Exception:                                             # noqa: BLE001 - no registry view: read it every time
        key = None
    if key is not None and key in _SWITCHES:
        return dict(_SWITCHES[key])
    named = set()
    for basket in lanes:
        named |= {basket} | provider_map.account_names(basket)       # either spelling of an account `lanes:` names
    out = {b: v for b, v in out.items() if b not in named}
    out.update({basket: setting(pol, basket, "paid") != "off" for basket in sorted(lanes)})
    if key is not None:
        if len(_SWITCHES) >= 32:
            _SWITCHES.clear()
        _SWITCHES[key] = dict(out)
    return out


_SWITCHES = {}


def paid_accounts(pol):
    """The accounts the owner's paid switch turns on (`paid_switches`, a true value): the set every "is this row paid" question starts from."""
    return {name for name, on in paid_switches(pol).items() if on}


def written_queue(links, marked):
    """usage.json's `queue` of a lane (`lead`, `last-chance`): the providers in the lane's WRITTEN order (`links`, the planner's guard.json `lane_order` rows of the
    lane, head first), each once at its first link, `{provider, order, place, model}` (`order` the policy's number for it, `place` 1 for the head's provider), then
    the providers the policy marks (`marked`: `{basket: order}`, the `lead` / `last_chance` view) with nothing written, `place` None, by their order. A provider is
    matched under any of its names, so the written row's account and the policy's spelling are one."""
    def order_of(value):
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    marked = {str(b): v for b, v in (marked or {}).items() if v not in (False, None, 0)}
    spelled = {}
    for basket in marked:
        for name in {basket} | provider_map.account_names(basket):
            spelled.setdefault(name, basket)
    queue, seen = [], set()
    for link in links or ():
        provider = str((link or {}).get("provider") or "")
        if not provider:
            continue
        basket = spelled.get(provider) or next((spelled[n] for n in provider_map.account_names(provider) if n in spelled), None) or provider
        if basket in seen:
            continue
        seen.add(basket)
        queue.append({"provider": basket, "order": order_of(marked.get(basket)), "place": len(queue) + 1, "model": str(link.get("model") or "")})
    rest = [{"provider": b, "order": order_of(v), "place": None, "model": None} for b, v in marked.items() if b not in seen]
    rest.sort(key=lambda row: (row["order"] is None, row["order"] or 0, row["provider"]))
    return queue + rest


def split_account(names):
    """True when the account has a free daily band beside its paid balance (its registry quota meters say `free_only`, `provider_map.free_band`):
    the legacy `last_chance:` mark covered only the priced band of such an account. Used to read an old policy as settings."""
    return any(provider_map.free_band(name) for name in names)


def _legacy_order(raw, name):
    """The place a legacy block gives `name` (a number; NO_ORDER for a bare `true`), None when it is off or absent."""
    names = {str(name)} | provider_map.account_names(name)
    for basket, value in (raw or {}).items() if isinstance(raw, dict) else ():
        if str(basket) not in names:
            continue
        if isinstance(value, dict):
            if value.get("on") is False:
                return None
            value = value.get("order", True)
        if value is False or value is None or value == 0:
            return None
        if value is True:
            return NO_ORDER
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return None


def derived(pol, name, kind):
    """What a basket the policy does not name in `lanes:` is set to, read from the three old blocks. Returns a value of `VALUES`."""
    names = {str(name)} | provider_map.account_names(name)
    mark = ("strong_last" if _legacy_order((pol or {}).get("lead"), name) is not None
            else "last" if _legacy_order((pol or {}).get("last_chance"), name) is not None else None)
    if kind == "paid":
        on = any(v for b, v in _raw_switches(pol).items() if b in names)
        return (mark or "all") if on else "off"
    # a provider with one band was wholly the queue's when marked; one with a free band under its own name kept that band in the room lanes
    return mark if mark and not split_account(names) else "all"


def setting(pol, name, kind):
    """The value of class `kind` ("free" | "paid") for the account `name`: `lanes:` where it names the account, else the old blocks."""
    cfg = explicit(pol, name)
    if cfg is not None:
        found = value_of(cfg, kind)
        if found is not None:
            return found
        return "all" if kind == "free" else "off"          # a class nobody set: free models are usable, an unpriced one is paid
    return derived(pol, name, kind)


def allows(pol, name, kind, lane):
    """May the account's `kind` models be used in `lane` (ROOM | LEAD | LAST)?"""
    return lane in LANES_OF[setting(pol, name, kind)]


def queued(pol, name, is_free):
    """True when the account's `is_free` / priced rows belong to the `last-chance` queue and NOT to the room lanes, False when they stay
    in the room lanes, None when `lanes:` does not name the account (the legacy rule decides)."""
    cfg = explicit(pol, name)
    if cfg is None:
        return None
    return setting(pol, name, "free" if is_free else "paid") in ("last", "strong_last")


def lead_marked(pol, name, is_free):
    """True when the account's `is_free` / priced rows are the strong lane's own (`strong_last`), False when they are not, None when
    `lanes:` does not name the account (the legacy mark decides)."""
    cfg = explicit(pol, name)
    if cfg is None:
        return None
    return setting(pol, name, "free" if is_free else "paid") == "strong_last"


def priced_blocked(pol, name, row):
    """True when `row` (a catalogue row of the account `name`) is priced - or has no stated price on an account nobody called free - and the
    account's priced class is `off`: nothing may call it. The planner's own rule (`modelplan.preview`: the paid switch gates PRICED models
    only), for the tools that walk the catalogue without it (`model-widen`, `model-advise`, `model-context-bench`): one account, one list,
    so a sweep must not ask a priced model of an account whose paid switch is off. A local runtime is never blocked."""
    free = (row or {}).get("free")
    if free is True or provider_map.is_local(name):
        return False
    if free is None:
        listed = {str(n) for n in ((pol or {}).get("free_providers") or [])}
        if ({str(name)} | provider_map.account_names(name)) & listed and not is_metered(name):
            return False                      # the owner's own word that this account is a free one
    return setting(pol, name, "paid") == "off"


def is_off(pol, name, is_free):
    """True when the account's `is_free` / priced rows are switched off by `lanes:`; False otherwise, also for an unnamed account."""
    cfg = explicit(pol, name)
    return cfg is not None and setting(pol, name, "free" if is_free else "paid") == "off"


def _order_of(cfg, key="order"):
    raw = cfg.get(key, cfg.get("order"))
    if raw is True or raw is None:
        return NO_ORDER
    try:
        return int(raw)
    except (TypeError, ValueError):
        return NO_ORDER


def legacy(pol):
    """The three old views of the `lanes:` block: `{"paid": {basket: bool}, "lead": {basket: order}, "last_chance": {basket: order}}`.

    A basket is in `last_chance` when either class is `last` or `strong_last`, in `lead` when either is `strong_last`; `paid` is on
    when the priced class is anything but `off`. The order is `order` (`lead_order` for the strong lane when the two differ)."""
    out = {"paid": {}, "lead": {}, "last_chance": {}}
    for basket, cfg in sorted(lanes_of(pol).items()):
        values = [setting(pol, basket, kind) for kind in KINDS]
        out["paid"][basket] = setting(pol, basket, "paid") != "off"
        if any(v in ("last", "strong_last") for v in values):
            out["last_chance"][basket] = _order_of(cfg)
        if "strong_last" in values:
            out["lead"][basket] = _order_of(cfg, "lead_order")
    return out


def normalise(pol):
    """Give every reader written for the old blocks what it expects: the views `legacy` derives from `lanes:` are put over the policy's
    own `paid`, `lead` and `last_chance` for the baskets `lanes:` names (it wins there); the others stay as they are. A bare `true`
    order is the back of the queue. `last_hope`, unread for a long time, is dropped. Returns `pol` (changed in place)."""
    if not isinstance(pol, dict):
        return pol
    try:
        fixed = provider_map.rename_tree(pol)          # a name the registry lists under `aliases` is the account it names (`allowance-rename` writes it down)
    except provider_map.RegistryError:
        fixed = pol
    if fixed is not pol and fixed != pol:
        pol.clear()
        pol.update(fixed)
    pol.pop("last_hope", None)
    if not lanes_of(pol):
        return pol
    views = legacy(pol)
    named = set()
    for basket in views["paid"]:
        named |= {basket} | provider_map.account_names(basket)       # either spelling of an account `lanes:` names
    for key in ("paid", "lead", "last_chance"):
        merged = {b: v for b, v in (pol.get(key) or {}).items() if str(b) not in named} if isinstance(pol.get(key), dict) else {}
        merged.update({b: (True if v == NO_ORDER else v) for b, v in views[key].items()})
        pol[key] = merged
    return pol


# ------------------------------------------------------------------------------------------------ the migration
def migrate(pol):
    """`{basket: {free, paid, owner_set, order[, lead_order]}}` - the old blocks read as settings, for every basket they mention.

    `paid: true` -> the priced class takes the mark (`lead` -> `strong_last`, `last_chance` only -> `last`, neither -> `all`),
    `paid: false` (or absent) -> `off`; a provider with one band marked last chance is wholly the queue's (free class too), one
    with a free band under its own name keeps that band in the room lanes (`all`). The queue order moves over unchanged. An account
    the old blocks spell two ways (its basket and its registry id) becomes ONE entry, keyed by its basket. A class the old blocks set
    explicitly (the provider has a `paid:` entry, or is marked lead / last chance) is the OWNER's choice and is recorded as such
    (`owner_set`), so no recommendation ever replaces it."""
    baskets = set()
    for key in ("paid", "lead", "last_chance"):
        raw = (pol or {}).get(key)
        baskets |= {provider_map.basket_of(str(b)) or str(b) for b in raw} if isinstance(raw, dict) else set()
    out = {}
    for basket in sorted(baskets):
        entry = {"free": derived(pol, basket, "free"), "paid": derived(pol, basket, "paid")}
        keys = {basket} | provider_map.account_names(basket)
        entry["owner_set"] = {"free": any(_legacy_order((pol or {}).get(k), basket) is not None for k in ("lead", "last_chance")),
                              "paid": any(b in keys for b in _raw_switches(pol))}
        last, lead = _legacy_order((pol or {}).get("last_chance"), basket), _legacy_order((pol or {}).get("lead"), basket)
        place = last if last is not None else lead
        if place is not None and place != NO_ORDER:
            entry["order"] = place
        if lead is not None and last is not None and lead != last and lead != NO_ORDER:
            entry["lead_order"] = lead
        out[basket] = entry
    return out


def render(lanes):
    """The `lanes:` block as text, baskets sorted, each field on its own line."""
    lines = ["lanes:\n"]
    for basket in sorted(lanes):
        lines.extend(render_entry(basket, lanes[basket]))
    return "".join(lines)


def render_entry(basket, cfg):
    """One basket's lines (without the `lanes:` header)."""
    lines = ["  %s:\n" % basket]
    for key in ("free", "paid", "order", "lead_order"):
        if cfg.get(key) is not None:
            # a class value is quoted when it is `off`: YAML 1.1 would read the bare word as False (`norm` accepts both)
            shown = (norm(cfg[key]) or cfg[key]) if key in KINDS else cfg[key]
            lines.append('    %s: %s\n' % (key, '"off"' if shown == "off" else shown))
    owner = cfg.get("owner_set")
    if isinstance(owner, dict) and any(owner.values()):
        lines.append("    owner_set: {free: %s, paid: %s}\n" % (str(bool(owner.get("free"))).lower(), str(bool(owner.get("paid"))).lower()))
    return lines


# a top-level key's whole block: the header line (an inline `{...}` value too) and every indented or blank line after it
_BLOCK = r"^%s:[ \t]*(?:\{[^\n]*\}[ \t]*)?(?:#[^\n]*)?\n(?:[ \t][^\n]*\n|[ \t]*\n)*"


def migrate_text(text, note="owner: one lane setting per provider and price class"):
    """`providers.yaml` text with the old `paid:`, `lead:`, `last_chance:` and `last_hope:` blocks replaced by one `lanes:` block.

    The `lanes:` block stands where `paid:` stood (else at the end), the other old blocks are removed whole; every other line,
    comments included, is untouched. Returns `(new text, lanes)`; the text unchanged when there is nothing to migrate or the
    policy already holds `lanes:` for every basket the old blocks mention."""
    import yaml
    pol = yaml.safe_load(text) or {}
    old = migrate(pol)
    have = {b: dict(c, **{k: norm(c[k]) for k in KINDS if norm(c.get(k)) is not None}) for b, c in lanes_of(pol).items()}
    todo = {b: c for b, c in old.items() if b not in have}
    has_blocks = any(re.search(_BLOCK % key, text, re.M) for key in LEGACY_BLOCKS)
    if not todo and not has_blocks:
        return text, have
    merged = dict(have)
    merged.update(todo)
    out = text
    for key in ("lead", "last_chance", "last_hope"):
        out = re.sub(_BLOCK % key, "", out, flags=re.M)
    found = re.search(_BLOCK % "paid", out, re.M)
    existing = re.search(_BLOCK % "lanes", out, re.M)
    if existing:                                  # a half-migrated policy: the block stays where it is, the old `paid:` goes
        out = out.replace(existing.group(0), render(merged), 1)
        if found:
            out = out.replace(found.group(0), "", 1)
    elif found:
        out = out.replace(found.group(0), "# %s\n%s" % (note, render(merged)), 1)
    else:
        out = out.rstrip("\n") + "\n\n# %s\n%s" % (note, render(merged))
    return out, merged


def set_entry_text(text, basket, values):
    """`text` with the `lanes:` entry of `basket` set to `values` (`free`, `paid`, `order`, `lead_order`, `owner_set`; a key not given
    stays). Only that basket's lines are rewritten: the rest of the policy, comments included, is untouched."""
    import yaml
    pol = yaml.safe_load(text) or {}
    held = entry_key(lanes_of(pol), basket)
    basket = held or basket                    # an entry already there is set under its own key (a former name until `allowance-rename`), never beside it
    cfg = dict(lanes_of(pol).get(basket) or {})
    for key, value in values.items():
        if key == "owner_set":
            owner = {"free": False, "paid": False}
            owner.update({k: bool(v) for k, v in (cfg.get("owner_set") or {}).items()})
            owner.update({k: bool(v) for k, v in value.items()})
            cfg["owner_set"] = owner
        else:
            cfg[key] = value
    new = "".join(render_entry(basket, cfg))
    block = re.search(_BLOCK % "lanes", text, re.M)
    if not block:
        return text.rstrip("\n") + "\n\nlanes:\n" + new
    body = block.group(0)
    own = re.search(r"^  %s:[ \t]*(?:#.*)?\n(?:    .*\n|[ \t]*\n)*" % re.escape(basket), body, re.M)
    if own:
        body_new = body.replace(own.group(0), new, 1)
    else:
        body_new = body.rstrip("\n") + "\n" + new
    return text.replace(body, body_new, 1)


# ------------------------------------------------------------------------------------------------ the recommendation
CUTOFFS = {
    "strong_quality": 70.0,          # a model must rate this high to be offered to the strong single-shot lane (that lane's own floor)
    "large_per_day": 1000,           # an allowance of this many requests a day is large
    "small_per_day": 100,            # under this many a day it is scarce even when the gateway has no monthly reading
    "priced_last_quality": 80.0,     # a priced model at least this good is worth the ladder's last rung
    "priced_last_margin": 10.0,      # ... or this many points better than the best free one
}


def cutoffs(pol=None):
    """The thresholds: the policy's `recommend:` block over `CUTOFFS`; a value that is not a sensible number is ignored."""
    block = (pol or {}).get("recommend") if isinstance(pol, dict) else None
    block = block if isinstance(block, dict) else {}
    out = dict(CUTOFFS)
    for name, base in CUTOFFS.items():
        try:
            number = float(block.get(name))
            if number > 0:
                out[name] = type(base)(number)
        except (TypeError, ValueError):
            pass
    return out


def facts_of(rows, per_day=None, scarce=False, free_account=False, flat=False, unusable=()):
    """`{per_day, scarce, flat, free: {n, best, median}, priced: {n, best}}` for one provider from its catalogue `rows`.

    A row is free on a stated price of zero (`free` True), priced on a stated price (`free` False); one with no stated price is
    free only while the account is a free one (`free_account`: the owner calls it free and the registry does not call it metered);
    otherwise it is priced - unknown counts as priced, never free by default. A subscription's model (`included` without a stated
    zero price, or every model of a `flat` account) is prepaid: of the priced class. A model a probe saw refuse tool calls, or one the
    gateway learned it cannot use (`unusable`, model ids), is not counted."""
    free, priced = [], []
    unusable = set(unusable or ())
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("id") or row.get("tool_call") is False or str(row["id"]) in unusable:
            continue
        quality = row.get("quality") if isinstance(row.get("quality"), (int, float)) and not isinstance(row.get("quality"), bool) else None
        known = row.get("free")
        if flat or (row.get("included") and known is not True):
            known = False
        (free if (known if known is not None else free_account) else priced).append(quality)
    rated_free, rated_priced = sorted(q for q in free if q is not None), sorted(q for q in priced if q is not None)
    return {"per_day": per_day, "scarce": bool(scarce), "flat": bool(flat),
            "free": {"n": len(free), "best": rated_free[-1] if rated_free else None,
                     "median": rated_free[len(rated_free) // 2] if rated_free else None},
            "priced": {"n": len(priced), "best": rated_priced[-1] if rated_priced else None}}


FLAT_BILLING = ("flat", "prepaid")      # a subscription: its models are paid for in advance, whatever price each one states
LEARNED_DAYS = 30                       # a learned limit nobody confirmed for this long is not believed (plan_limits.RECHECK)


def fact_stores(catalogue=None):
    """What the gateway knows that a recommendation is made from, read once: `{catalogue, quota, limits}` (the model catalogue's
    `models` - from `catalogue`, a path, when given - quota-state rows, model-limits rows). A store that cannot be read is a fact the
    gateway does not have: empty."""
    out = {"catalogue": {}, "quota": {}, "limits": {}}
    try:
        import gateway_store
        out["catalogue"] = (gateway_store.read_json(catalogue or gateway_store.store_path("model-catalog"), {}) or {}).get("models") or {}
    except Exception:                                             # noqa: BLE001
        pass
    try:
        import quota_state
        out["quota"] = quota_state.load() or {}
    except Exception:                                             # noqa: BLE001
        pass
    try:
        import plan_limits
        out["limits"] = (plan_limits.load() or {}).get("models") or {}
    except Exception:                                             # noqa: BLE001
        pass
    return out


def _owned_limits(limits, entry, now):
    """The believed model-limits rows of this provider: the ones filed under a key variable its registry entry names (a keyless
    provider: under its prefix word). A provider's other keys (`key_slots.key_names`) file its rows too."""
    env = set(entry.get("env") or []) | set(key_slots.key_names(entry) if key_slots is not None else ())
    word = str(entry.get("prefix") or "").rstrip("/")
    for row in (limits or {}).values():
        if not isinstance(row, dict) or now - float(row.get("at") or 0) >= LEARNED_DAYS * 86400:
            continue
        if (row.get("key") in env) if env else (row.get("key") == "-" and row.get("provider") == word):
            yield row


def recommend_for(basket, pol, stores=None, now=None):
    """The recommendation for one provider, from what the gateway knows of it - the ONE recommender: `provider-apply` writes it into
    a class nobody chose, `provider-state` publishes it for the panel's card. Facts: its catalogue rows (price class, rating, tool
    refusals), what the gateway learned it cannot use, its allowance (the quota reading's requests a day, else the largest daily
    request limit a 429 named, else the registry's figure), whether that allowance is scarce (the registry's monthly mark or the quota
    reading), whether it is a subscription (`flat`), and whether the account is a free one."""
    import time
    now = time.time() if now is None else now
    stores = stores if stores is not None else fact_stores()
    entry = provider_map.entry_of(basket) or {}
    names = {str(basket)} | provider_map.account_names(basket)
    rows = next((r for n, r in (stores.get("catalogue") or {}).items() if str(n) in names and isinstance(r, list)), [])
    quota_row = next((r for n, r in (stores.get("quota") or {}).items() if str(n) in names and isinstance(r, dict)), None)
    adapter_quota = (entry.get("adapter") or {}).get("quota") or {}
    threshold = adapter_quota.get("scarce_monthly") if isinstance(adapter_quota, dict) else None
    per_day, scarce = None, bool(threshold)
    if quota_row:
        try:
            import quota_state
            per_day = quota_state.per_day(quota_row)
            scarce = scarce or bool(quota_state.is_scarce(quota_row, threshold, now))
        except Exception:                                         # noqa: BLE001 - no reading is no allowance known
            pass
    owned = list(_owned_limits(stores.get("limits"), entry, now))
    if per_day is None:
        learned = [((r.get("limits") or {}).get("requests") or {}).get("day") for r in owned]
        learned = [v for v in learned if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
        per_day = int(max(learned)) if learned else provider_map.declared_day(entry)
    flat = (isinstance(adapter_quota, dict) and adapter_quota.get("billing") in FLAT_BILLING) \
        or (quota_row or {}).get("billing") in FLAT_BILLING
    try:
        import plan_limits                                        # the one reading of a refused model: a held refusal ends with its hold
        refused = lambda row: plan_limits.unusable(row, now)      # noqa: E731
    except Exception:                                             # noqa: BLE001 - without it, the verdict as written
        refused = lambda row: row.get("usable") is False          # noqa: E731
    unusable = {str(r.get("model")) for r in owned if refused(r) or r.get("tools") is False}
    free_account = bool(names & {str(n) for n in ((pol or {}).get("free_providers") or [])}) and not is_metered(basket)
    return recommend(facts_of(rows, per_day, scarce, free_account, flat, unusable), pol)


def recommend(facts, pol=None):
    """`{free, paid, free_reason, paid_reason}` - the values to offer a provider's free models and its priced ones, each reason a code
    plus the numbers (the panel words the code). The rules:

      free    none usable                                               -> off
              scarce allowance, best >= strong_quality                  -> strong_last
              scarce allowance, best below it                           -> last
              otherwise                                                 -> all
      priced  none                                                      -> off
              best >= priced_last_quality, or beats the best free one
              by priced_last_margin                                     -> last
              otherwise                                                 -> off

    A subscription's (`flat`) priced class is its prepaid models: the same values, its own reason codes (`prepaid_*`)."""
    cfg = cutoffs(pol)
    free, priced = facts.get("free") or {}, facts.get("priced") or {}
    per_day = facts.get("per_day")
    scarce = bool(facts.get("scarce")) or (per_day is not None and per_day < cfg["small_per_day"])
    best = free.get("best")
    nums = {"n": free.get("n") or 0, "best": best, "median": free.get("median"), "per_day": per_day}
    if not nums["n"]:
        lane, why = "off", ("no_free_models", {})
    elif scarce:
        strong = best is not None and best >= cfg["strong_quality"]
        lane, why = ("strong_last", ("scarce_strong", nums)) if strong else ("last", ("scarce_weak", dict(nums, floor=cfg["strong_quality"])))
    elif per_day is not None and per_day >= cfg["large_per_day"]:
        lane, why = "all", ("large_allowance", nums)
    else:
        lane, why = "all", ("enough_allowance", nums)
    out = {"free": lane, "free_reason": {"code": why[0], "vars": why[1]}}
    pbest = priced.get("best")
    kind = "prepaid" if facts.get("flat") else "priced"
    if not priced.get("n"):
        paid, pwhy = "off", ("no_%s_models" % kind, {})
    elif pbest is not None and (pbest >= cfg["priced_last_quality"] or (best is not None and pbest - best >= cfg["priced_last_margin"])):
        paid, pwhy = "last", ("%s_strong" % kind, {"n": priced["n"], "best": pbest, "free_best": best})
    else:
        paid, pwhy = "off", ("%s_not_worth" % kind, {"n": priced["n"], "best": pbest, "free_best": best})
    out.update(paid=paid, paid_reason={"code": pwhy[0], "vars": pwhy[1]})
    return out


def settle(current, recommended):
    """`(values, changed)` - what to store for a provider's two classes given the current entry and the recommendation.

    A class the OWNER set (`owner_set`) is kept exactly, whatever the facts say; a class nobody set (absent, or written by an earlier
    recommendation) takes the recommendation. `changed` names the classes whose value is now different and never contains an owner's
    choice. `values` is `{free, paid, owner_set}`."""
    current = current if isinstance(current, dict) else {}
    owner = current.get("owner_set") if isinstance(current.get("owner_set"), dict) else {}
    values = {"owner_set": {"free": bool(owner.get("free")), "paid": bool(owner.get("paid"))}}
    changed = []
    for kind in KINDS:
        have = norm(current.get(kind))
        values[kind] = have if owner.get(kind) and have else recommended[kind]
        if values[kind] != have:
            changed.append(kind)
    return values, changed
