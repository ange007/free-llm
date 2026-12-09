# -*- coding: utf-8 -*-
"""Synthetic key aliases and call counts for `tests/caller-classes.py`: the shapes of the callers a gateway sees, generated with a fixed seed.

`rows()` returns [(alias or None, calls)]: None is a call with no key alias (the master key). The shapes the class patterns must tell apart:
  room-<8 hex>-s   an agent's key (`-s` stands for a task slug; only that a slug is present matters to a pattern), many of them
  room-<8 hex>     a room key with no slug: the old patterns needed the trailing `-`, so it was never pinned and never waited
  chat-bot-1       a bridge key (a service), by far the busiest
  last-resort-1, overseer-1   single-purpose keys
  ide-1, workstation, pc      client keys with no calls, listed so that the test covers them
Nothing here comes from a real system. Run it as a script to print the rows.
"""
import hashlib
import random

SEED = 20261208
ROOMS, ROOMS_WITHOUT_SLUG = 180, 6


def hex8(n):
    return hashlib.sha256(("room-%d" % n).encode()).hexdigest()[:8]


def rows():
    rng = random.Random(SEED)
    out = [("chat-bot-1", 4400), (None, 1600), ("last-resort-1", 700), ("overseer-1", 6), ("ide-1", 0), ("workstation", 0), ("pc", 0)]
    for n in range(ROOMS + ROOMS_WITHOUT_SLUG):
        out.append(("room-%s%s" % (hex8(n), "-s" if n < ROOMS else ""), int(rng.lognormvariate(4.5, 1.2)) + 1))
    return out


if __name__ == "__main__":
    for alias, calls in rows():
        print("%s\t%d" % (alias or "(master key: no alias)", calls))
