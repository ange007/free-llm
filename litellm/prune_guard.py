# -*- coding: utf-8 -*-
"""Whether a route is safe to remove. One answer, for every tool on this gateway that removes one.

Why a module and not a check inside each tool: on 2026-09-13 `model-watch` was found to be two drifted
copies of a single tool, and the merged result was then found to contain a second remover -
`prune_dead` - carrying none of `model-prune`'s protections. It could have stripped the
local floor, a keep-listed alias, or a chain's last surviving link, and it could do so precisely because
the judgment lived *inside* `model-prune` rather than beside it. Written once, here, a disagreement between
the two removers stops being possible rather than merely unlikely.

Three things are never removed, whatever a probe reports:

  * **the local floor** - what this machine serves itself, the last resort at the end of every chain. It
    fails while ollama loads weights and answers again a minute later; a remover that believes the probe
    deletes the one route that does not depend on somebody else's uptime.
  * **anything named in `keep:`** in the quarantine file - the override for what these rules do not cover.
  * **the last surviving route** - removing it turns "slow" into "no such model", which is the single
    failure the fallback chain existed to prevent.

The first two are the same question wherever they are asked, and are answered here in full. The third is
one principle asked at two levels: `model-prune` removes an alias from `model_list`, `prune_dead` removes
a link from one fallback chain. So the caller passes `survivors` - whatever would still answer once the
thing is gone - and `refusal()` decides. One function, three checks, both removers.

Nothing here writes anything. `model-prune` owns the quarantine file; this module only reads its keep-list.
"""
import io
import os

import provider_map                                                # (beside this module)

QUARANTINE = "/etc/litellm/quarantine.yaml"


def local_aliases(config):
    """Every alias the machine itself serves (a registry `access: local` deployment) - the floor every fallback
    chain ends on."""
    names = set()
    for entry in (config or {}).get("model_list") or []:
        params = entry.get("litellm_params") or {}
        if provider_map.is_local(params.get("model"), params.get("api_base")):
            names.add(entry.get("model_name"))
    names.discard(None)
    return names


def keep_aliases(quarantine=None, path=None):
    """The `keep:` list - aliases never to touch. Pass a loaded quarantine, or let this read the file.

    A quarantine that is missing or unreadable yields an empty keep-list, which is how `model-prune` has
    always treated it. That is a real weakening of one protection, so it is said out loud rather than
    hidden: the other two guards do not read this file at all and are unaffected by losing it.

    `path` is resolved at call time, not bound as a default, so a test can point the whole gateway's keep-list
    at a fixture by setting `prune_guard.QUARANTINE` - and so exercise this function rather than a stub
    standing in for it.
    """
    if quarantine is None:
        try:
            import yaml
            quarantine = yaml.safe_load(io.open(path or QUARANTINE, encoding="utf-8").read()) or {}
        except Exception:                                    # noqa: BLE001 - no keep-list is not an error
            quarantine = {}
    return set(quarantine.get("keep") or [])


def protected_by(alias, keep=(), local=()):
    """Why `alias` may never be removed at all, or None. The two exemptions no counter can overrule."""
    if alias in set(keep or ()):
        return "on the keep-list"
    if alias in set(local or ()):
        return "the local floor"
    return None


def refusal(alias, survivors, keep=(), local=()):
    """Why `alias` must not be removed here, or None when it may be.

    `survivors` is whatever would still answer once it is gone - the config's other aliases for
    `model-prune`, the chain's other links for `prune_dead`. Empty means this is the last route there is.
    """
    why = protected_by(alias, keep, local)
    if why:
        return why
    if not survivors:
        return "the last surviving route"
    return None
