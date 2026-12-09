# -*- coding: utf-8 -*-
"""A lane and the groups its fallbacks can reach: the one place that reads the router's fallbacks as a chain.

A lane is a model group (`code`) whose router fallbacks name further groups (`code-fb1`, `code-fb2`, ...); a link of the chain
may list its own fallbacks too. `lane_wait` (which asks when any link of the chain can take a request) and `room_sticky` (which
starts a request at the link that holds a room's prompt cache) both need the chain in the router's own order, so the reading is
here. Stdlib only, no side effects at import.
"""
import re

MAX_CHAIN = 16                      # a chain longer than this is a cycle or a mistake
_LINK = re.compile(r"-fb\d+$")


def lane_of(model):
    """`code` for `code` and for `code-fb3`: the group a request asked for, without the link that answered."""
    return _LINK.sub("", str(model or ""))


def chain_of(router, alias):
    """`alias` and every group its fallbacks can reach, in order, without repeating."""
    fallbacks = getattr(router, "fallbacks", None) or []
    seen, order, pending = set(), [], [str(alias)]
    while pending and len(order) < MAX_CHAIN:
        name = pending.pop(0)
        if name in seen:
            continue
        seen.add(name)
        order.append(name)
        for entry in fallbacks:
            if not isinstance(entry, dict):
                continue
            for key, targets in entry.items():
                if str(key) == name and isinstance(targets, (list, tuple)):
                    pending.extend(str(target) for target in targets)
    return order
