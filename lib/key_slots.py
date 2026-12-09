# -*- coding: utf-8 -*-
"""The names a provider's accounts go by: one answer, from a registry entry and the names `.env` sets, for the gateway, the planner and the panel.

A provider may hold several accounts. Free limits are often per key (one provider documents 10 requests and 4M input / 100k output tokens a
minute per API key, `limits.rpm_scope: key`), so a second account doubles what it may be sent. An account is the provider's whole CREDENTIAL
SET: every `env` name of its registry entry (the key, and every other field - an account id, a login) and every name it derives from them
(`env_derived`: a base URL holding the account id). The first account holds those names as the registry spells them, as it always has; account
`n` (2 .. 9) holds every one of them with `_n` after it (`slot_name`, `credential_set`), so a second account's id builds a second account's URL.
An account counts only when every `env` name of it is set (`slot_complete`); the first is the provider's and the others add to it: none counts
while the first does not (`keys_held`). An account is named by its KEY's name (`key_names`: the first `env` name, then `_2` .. `_9`).

Two accounts of one model are ONE model for ratings, outcomes and every rule of `identity.deployment_key` (the same weights answer at the same
route), and two deployments for limits: the config door writes a row per account (`gateway_store.key_twins`, every `os.environ/NAME` of the row
read as `NAME_n`), and every counter that holds a key (the gateway's `call_meter` and holds, the learned limits, `key_health`) is filed under
the key's NAME, so each account is counted, held and judged on its own. A key's name is found from its value (`key_name`): the router resolves
`os.environ/NAME` when it loads, so a call carries the value.

Pure: stdlib only, no file and no environment read here (an environment is passed in). Nothing here names a provider.
"""
import re

KEY_SLOTS = 9
_SLOT = re.compile(r"^(.+)_([2-9])$")
_REF = "os.environ/"


def key_slots(name):
    """The names a key may be held under: `name` itself, then `name_2` .. `name_<KEY_SLOTS>`; () for no name."""
    name = str(name or "").strip()
    return (name,) + tuple("%s_%d" % (name, n) for n in range(2, KEY_SLOTS + 1)) if name else ()


def slot_name(name, slot):
    """The name `name` (a first account's spelling) goes by in account `slot`: itself for the first, `name_<slot>` for another."""
    return str(name) if slot == 1 else "%s_%d" % (name, slot)


def slot_of(name):
    """`(first name, slot)` of a key name: `("X", 2)` for `X_2`, `("X", 1)` for anything else. Read from the name alone: a caller that must be
    sure a `_2` name is a second key also finds its first one (`gateway_store.twin_rows` asks for a row under the first)."""
    found = _SLOT.match(str(name or ""))
    return (found.group(1), int(found.group(2))) if found else (str(name or ""), 1)


def key_names(entry):
    """Every name a registry entry's key may be held under (`key_slots` of its first `env` name), the first first; () for a provider with no
    key (`secret: false`, a local runtime, a sign-in). Account `n` is named by the `n`th."""
    if not isinstance(entry, dict) or entry.get("secret") is False:
        return ()
    return key_slots((entry.get("env") or [None])[0])


def required_names(entry):
    """The names one account of the entry must set, in the first account's spelling: every `env` name (the key first); () with no key."""
    if not key_names(entry):
        return ()
    return tuple(str(name) for name in entry.get("env") or [] if name)


def field_names(entry):
    """Every name one account of the entry holds, in the first account's spelling: its `required_names`, then the names it derives
    (`env_derived`); () with no key."""
    names = list(required_names(entry))
    return tuple(names + [str(name) for name in (entry.get("env_derived") or {}) if name and name not in names]) if names else ()


def credential_set(entry, slot):
    """`{first account's name: account slot's name}` for every name of `field_names(entry)`; {} with no key or a slot out of 1 .. KEY_SLOTS."""
    if not isinstance(slot, int) or isinstance(slot, bool) or not 1 <= slot <= KEY_SLOTS:
        return {}
    return {name: slot_name(name, slot) for name in field_names(entry)}


def slot_complete(entry, slot, present):
    """True when `present` (the names `.env` gives a value) holds every required name of account `slot`."""
    names = required_names(entry)
    present = set(present or ())
    return bool(names) and all(slot_name(name, slot) in present for name in names)


def keys_held(entry, present):
    """The key names of the accounts `present` holds whole (`slot_complete`), in slot order; none while the first account is not whole."""
    names = key_names(entry)
    present = set(present or ())
    if not names or not slot_complete(entry, 1, present):
        return ()
    return tuple(name for slot, name in enumerate(names, 1) if slot_complete(entry, slot, present))


def slot_ref(value, slot):
    """An `os.environ/NAME` reference read in account `slot` (`os.environ/NAME_<slot>`); any other value, and the first account, as it is."""
    text = value if isinstance(value, str) else ""
    if slot == 1 or not text.startswith(_REF):
        return value
    return _REF + slot_name(text[len(_REF):].strip(), slot)


def first_ref(value, slot):
    """The first account's spelling of an `os.environ/NAME_<slot>` reference (`os.environ/NAME`); any other value as it is."""
    text = value if isinstance(value, str) else ""
    if slot == 1 or not text.startswith(_REF):
        return value
    first, found = slot_of(text[len(_REF):].strip())
    return _REF + first if found == slot else value


def first_value(value, slot, environ):
    """The value the first account holds where `value` is what account `slot` holds (a resolved base URL holding the account id): the value
    of `NAME` for the first name `NAME_<slot>` in sorted order holding `value`; `value` itself when none does, or for the first account."""
    if slot == 1 or not value:
        return value
    for name in sorted(environ or {}):
        first, found = slot_of(name)
        if found == slot and environ[name] == value and first in environ:
            return environ[first]
    return value


def key_name(value, environ):
    """The NAME of the variable in `environ` holding the key `value`: the first in sorted order of the names with `KEY` in them, else None.
    The rule `quota_gate` files a call's pool under. Never the value."""
    value = str(value or "")
    if not value:
        return None
    names = sorted(name for name, held in (environ or {}).items() if held == value and "KEY" in name.upper())
    return names[0] if names else None
