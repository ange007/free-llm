# -*- coding: utf-8 -*-
"""What one model's own 429s say it may be sent: a concurrency or a calls-a-minute limit, learned as data, never a constant for a named model.

Measured on one gateway 2026-10-19..20: a model answered 429 207 times in 20 h at a median of 3 calls of its own in the minute before - while its account
allows 40 a minute and peaked at 21. Each 429 held it for 60 s and sent the lane down its chain. Nothing recorded what the model was carrying when it
refused, so it could not be told whether the refusals were its LIMIT (the model refuses what carries more than it can) or only its weather (it refuses a
share of what it is sent, at any load: a provider's capacity that comes and goes).

Now each 429 is recorded with the calls of that model in flight and the calls it was sent in the last 60 s (`call_meter.sample`), read at the moment the 429
arrives (the refused call itself included, so a reading of L + 1 means the limit is L), and the gateway keeps what the model carried each time a call was sent
(`call_meter.load`). The readings live on the model's row of the learned-limits store (`plan_limits`, `model-limits.json`):
`row["throttle"] = {"samples": [[at, in_flight, calls_60s], ...], "limit": {...}, "at": last sample, "load": the counts the limit was judged on}`.

A limit is read from them in two steps. First the dimension, by agreement: a concurrency limit refuses at about the same number of calls in flight whatever
the minute looked like, a rate limit at about the same number of calls in the minute whatever was in flight; each dimension's lower quartile and its relative
spread are taken, the dimension whose readings agree most is the candidate, at its lower quartile less the refused call. A reading below MIN_READING says
nothing about our rate (a model refusing a lone call is down, not throttled): such a dimension is not a candidate. Then the CONTRAST: a limit is real only
when the model refuses what carries more than it, so among the calls sent at a reading above the candidate at least MIN_PREDICT must have been refused.
Measured on the model above: of its calls sent with 3 or more in the minute, about 1 in 10 was refused, and of those sent with one in flight, 13%: its
429s came in hours, at any load (none in the busiest hour of the day), so a limit of 2 a minute would have held 79% of the calls it answered. That is weather,
and no limit is learned for it; the hold after each 429 stays the only thing that answers it.

The limit is believed LAPSE seconds after its last 429, then the model is sent as before; the readings are kept SAMPLE_TTL so that the next 429 re-learns it
at once. With too little load counted (a fresh proxy), nothing is learned and nothing is un-learned: a limit already in force stands until it lapses.
Stdlib only, pure over a row.
"""
SAMPLE_KEEP = 30           # readings kept per model
SAMPLE_TTL = 48 * 3600.0   # a reading older than this is forgotten
MIN_SAMPLES = 5            # readings needed before a limit is read from them
MIN_READING = 2            # a 429 with only the refused call around says nothing about the rate we sent
MIN_LOAD = 30              # calls counted before a limit can be judged against the load the model carried
MIN_PREDICT = 0.5          # of the calls sent above the candidate limit, the share that must have been refused
LAPSE = 12 * 3600.0        # the limit is held this long after the last 429, then the model is tried again
SAMPLE_GAP = 10.0          # two 429s of one model closer than this are one reading (the calls in flight when a hold began all fail together)

DIMENSIONS = (("concurrency", 1, "flight"), ("rpm", 2, "calls"))      # name, index in a sample, name in a load


def _quartile(values, share):
    ordered = sorted(values)
    return ordered[int(share * (len(ordered) - 1))]


def _counts(table):
    """{reading: count} with integer readings (a load that went through JSON has string keys)."""
    return {int(reading): int(count) for reading, count in (table or {}).items()}


def predictive(load, name, limit):
    """True / False / None: among the calls sent above `limit` in dimension `name` ('flight' or 'calls'), the share that were refused is at least
    MIN_PREDICT / is not / cannot be said (not enough load counted, or no refusal above the limit)."""
    if not load or int(load.get("n") or 0) < MIN_LOAD:
        return None
    sent = sum(count for reading, count in _counts(load.get(name)).items() if reading > limit)
    refused = sum(count for reading, count in _counts((load.get("refused") or {}).get(name)).items() if reading > limit)
    if not refused:
        return None
    return refused / float(max(sent, refused)) >= MIN_PREDICT


def estimate(samples, load=None):
    """`(limit, judged)`: `{"concurrency": n}` or `{"rpm": n}` the readings agree on and the load confirms, else None; `judged` is False when the load
    could not say (then a limit already in force is left alone) and True when it could. Without `load`, only the agreement is asked."""
    if len(samples or ()) < MIN_SAMPLES:
        return None, False
    best, undecided = None, False
    for name, index, kind in DIMENSIONS:
        values = [int(sample[index]) for sample in samples]
        low, middle, high = _quartile(values, 0.25), _quartile(values, 0.5), _quartile(values, 0.75)
        if low < MIN_READING:
            continue                                                # the readings alone say: not a limit of this dimension
        if load is not None:
            verdict = predictive(load, kind, low - 1)
            if verdict is None:
                undecided = True                                    # a candidate the load cannot yet confirm or refuse
                continue
            if not verdict:
                continue
        agreement = ((high - low) / float(middle), index)           # the smaller the spread, the more the readings agree; concurrency wins a tie
        if best is None or agreement < best[0]:
            best = (agreement, name, low - 1)
    return ({best[1]: best[2]} if best else None), best is not None or not undecided


def add_sample(row, now, in_flight, calls_60, load=None):
    """Record one reading on `row` (a model's row of the learned-limits store) and re-read the limit; True when the row changed.
    A reading within SAMPLE_GAP of the last one is not another refusal of the limit but the same hold's stragglers: it is left out."""
    held = row.setdefault("throttle", {})
    samples = [list(s) for s in (held.get("samples") or []) if now - float(s[0]) < SAMPLE_TTL]
    if samples and now - float(samples[-1][0]) < SAMPLE_GAP:
        return False
    samples.append([round(now, 1), int(in_flight), int(calls_60)])
    held["samples"] = samples[-SAMPLE_KEEP:]
    held["at"] = round(now, 1)
    if load is not None:
        held["load"] = load
    limit, judged = estimate(held["samples"], load)
    if limit:
        held["limit"] = limit
    elif judged:
        held.pop("limit", None)                  # the load says the refusals are not a function of it: whatever was believed before is not
    return True


def active(row, now):
    """The limit in force for `row` now: `{"concurrency": n}` or `{"rpm": n}`, else {} (none learned, or no 429 for LAPSE seconds)."""
    held = (row or {}).get("throttle") or {}
    if not held.get("limit") or now - float(held.get("at") or 0) >= LAPSE:
        return {}
    return {name: int(value) for name, value in held["limit"].items() if int(value) > 0}


def describe(held):
    """A sentence for a journal line or a hold's reason: the limit and the readings it was read from."""
    held = held or {}
    samples = held.get("samples") or []
    name, value = next(iter((held.get("limit") or {}).items()), ("", 0))
    unit = {"concurrency": "in flight", "rpm": "a minute"}.get(name, "")
    index = {"concurrency": 1, "rpm": 2}.get(name, 1)
    shown = [s[index] for s in samples] or [0]
    return "model limit of %s %s, learned from %d 429s (%d to %d %s at the 429, lower quartile; %d calls counted)" % (
        value, unit, len(samples), min(shown), max(shown), unit, int((held.get("load") or {}).get("n") or 0))
