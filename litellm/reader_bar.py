# -*- coding: utf-8 -*-
"""A request that asks for a READER at a bar is answered by one: no route of the author's model, none rated under the bar.

Measured on one deployment's merge gate (an independent review of its review loop, 2026-11-03): a reviewer room is sent to a lane and the lane's
chain falls through to whatever answers. 217 of 587 review rounds were weak, all 103 `same_model_first` rows were answered by the author's own
model through a link of the lane the reviewer was sent to, and every weak approval asked a second review (178, 85 % of which agreed), about 95
minutes more to a merge. The reviewer was chosen right; the chain served someone else.

The ask. A caller states it in the request's spend-log metadata under `reader` (the spend-logs metadata header of the gateway, or the key's own
`spend_logs_metadata`, which the proxy merges in): `{"exclude": [model ids], "min": number}` - the models that wrote what is read, and the
published `overall` rating a reader must reach (absent or null: no bar). The ask only narrows the caller's own chain: no route is added and
none is moved ahead of another.

The rule. A deployment READS when its model is none of `exclude` - the same deployment (`identity.deployment_key`), the same weights
(`lane_served.family`) or the same rated model (one key of the quality index, matched exactly: `rating_match`) - and, with a bar, its published
rating is known and at least `min` (`rating_match` over the quality index; a family match discounted as `rating_match.rate` discounts it for
every reader). A group of a lane's chain reads when one of its deployments does (`plan`). The room-sticky wrap walks only those groups
(`room_sticky.route`), and the deployment filter keeps only the deployments that read inside them (`kept`: a weight-0 standby of another model
does not answer in a reader's place). A chain with NO group that reads drops the ask for that request: it goes as it would have gone (fail
open, one journal line per caller and lane an hour, the record says `open`) - a review is never refused here.

Switch: the host's `READER_BAR` (the environment, then hooks.env; read at each request) - `on` (default) | `off`: every request as before.
Record: `spend_logs_metadata.fl_reader` on each request the ask reached - `{"fit": groups that read, "open": bool, "out": deployments left
out, "min": the bar, "excluded": how many models}`. Stdlib only besides the core's own modules; nothing here names a provider or a model.
"""
import math
import os
import sys
import time

for _base in (os.path.dirname(os.path.abspath(__file__)), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"),
              "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isfile(os.path.join(_base, "rating_match.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import callers                                               # noqa: E402  (the host's settings, read at each request)

SETTING = "READER_BAR"
ASK = "reader"                                               # the key of the ask in `spend_logs_metadata`
STAMP = "fl_reader"                                         # the record this module writes beside it
KEEP = "fl_reader_keep"                                     # the deployment ids that read, on the request's own metadata (the filter reads them)
MAX_EXCLUDED = 16
CHECK_EVERY = 60.0                                           # seconds between two looks at the quality index's file
SAY_EVERY = 3600.0                                           # one `open` line per caller and lane in this long

_RATED = {"stamp": None, "checked": 0.0, "matcher": None, "memo": {}}
_SAID = {}


def _say(text):
    try:
        sys.stderr.write("reader_bar: %s\n" % text)
        sys.stderr.flush()
    except Exception:                                        # noqa: BLE001 - never break a request
        pass


def on():
    """True unless the host set `READER_BAR` to off (a word it does not know is on: the ask is the caller's, the switch only turns it away)."""
    try:
        words = callers.patterns(SETTING, "on")
    except Exception:                                        # noqa: BLE001
        return True
    return not (words and words[0].lower() in ("off", "0", "false", "no"))


def _holders(kwargs):
    for name in ("litellm_metadata", "metadata"):
        meta = (kwargs or {}).get(name)
        if isinstance(meta, dict):
            yield meta


def ask_of(kwargs):
    """`{"exclude": (model ids), "min": float or None}` the request asks for, or None when it asks nothing (no `reader`, nothing excluded and no bar)."""
    for meta in _holders(kwargs):
        tag = meta.get("spend_logs_metadata")
        found = tag.get(ASK) if isinstance(tag, dict) else None
        if not isinstance(found, dict):
            continue
        exclude = tuple(str(m) for m in (found.get("exclude") or ()) if isinstance(m, str) and m.strip())[:MAX_EXCLUDED]
        bar = found.get("min")
        bar = float(bar) if isinstance(bar, (int, float)) and not isinstance(bar, bool) and math.isfinite(bar) and bar > 0 else None
        return {"exclude": exclude, "min": bar} if exclude or bar is not None else None
    return None


# ---- what a model is ----------------------------------------------------------------------------------------------------------------------------------
def _matcher():
    """The quality index's matcher, built again when the index file changed (looked at every CHECK_EVERY seconds); None when there is no index."""
    now = time.time()
    if _RATED["matcher"] is not None and now - _RATED["checked"] < CHECK_EVERY:
        return _RATED["matcher"]
    _RATED["checked"] = now
    try:
        import gateway_store
        import rating_match
        path = gateway_store.store_path("quality-index")
        stamp = os.stat(path).st_mtime
        if stamp != _RATED["stamp"]:
            _RATED.update(stamp=stamp, memo={}, matcher=rating_match.Matcher(gateway_store.read_json("quality-index", {}) or {}))
    except Exception:                                        # noqa: BLE001 - no index: nothing is rated, so no route reaches a bar
        _RATED.update(stamp=None, memo={}, matcher=None)
    return _RATED["matcher"]


def rated(model):
    """`(index key or None, overall or None)` of a model id: the key only for an exact match (a family match is another release), the rating with a
    family match discounted as `rating_match.rate` does."""
    matcher = _matcher()
    if matcher is None:
        return None, None
    memo = _RATED["memo"]
    if model not in memo:
        try:
            import rating_match
            hit = matcher.match(model)
        except Exception:                                    # noqa: BLE001
            hit = None
        if not hit:
            memo[model] = (None, None)
        else:
            key, entry, kind, _by = hit
            overall = entry.get("overall") if isinstance(entry, dict) else entry
            weight = rating_match.FAMILY_WEIGHT if kind == "family" else 1.0
            ok = isinstance(overall, (int, float)) and not isinstance(overall, bool)
            memo[model] = (key if kind == "exact" else None, round(float(overall) * weight, 1) if ok else None)
    return memo[model]


def _names(model):
    """`(deployment key, family)` of a model id: the spellings one deployment answers to, and the same weights at any provider."""
    out = []
    try:
        import identity
        out.append(identity.deployment_key(model))
    except Exception:                                        # noqa: BLE001
        out.append(str(model or "").lower())
    try:
        import lane_served
        out.append(lane_served.family(model))
    except Exception:                                        # noqa: BLE001
        out.append("")
    return tuple(out)


def same_model(first, second, rate=None):
    """True when two model ids are one model: the same deployment key, the same family, or the same index key matched exactly."""
    if not first or not second:
        return False
    a, b = _names(first), _names(second)
    if a[0] == b[0] or (a[1] and a[1] == b[1]):
        return True
    rate = rate or rated
    key_a, key_b = rate(first)[0], rate(second)[0]
    return bool(key_a) and key_a == key_b


def reads(model, ask, rate=None):
    """True when a deployment serving `model` may answer the ask: none of its excluded models, and rated at least its bar (unknown is under it)."""
    rate = rate or rated
    if any(same_model(model, other, rate) for other in ask.get("exclude") or ()):
        return False
    if ask.get("min") is None:
        return True
    overall = rate(model)[1]
    return overall is not None and overall >= ask["min"]


# ---- a request ---------------------------------------------------------------------------------------------------------------------------------------
def _model(deployment):
    return str((deployment.get("litellm_params") or {}).get("model") or "")


def _id(deployment):
    return str((deployment.get("model_info") or {}).get("id") or "")


def plan(router, chain, kwargs, rate=None):
    """`{"groups", "keep", "open", "out", "ask"}` for a request of `chain` that asks for a reader, else None (no ask, or the switch is off).
    `groups` the groups of `chain` that hold a deployment that reads, in the chain's order; `keep` those deployments' ids; `open` True when no group
    reads (the ask is dropped for this request); `out` how many deployments of the chain were left out."""
    ask = ask_of(kwargs)
    if ask is None or not on():
        return None
    groups, keep, out = [], [], 0
    for group in chain:
        mine = [d for d in (router.get_model_list(model_name=group) or []) if isinstance(d, dict)]
        fit = [_id(d) for d in mine if _id(d) and reads(_model(d), ask, rate)]
        out += len(mine) - len(fit)
        if fit:
            groups.append(group)
            keep.extend(fit)
    return {"groups": groups, "keep": keep, "open": not groups, "out": out, "ask": ask}


def mark(kwargs, found, alias="", lane=""):
    """Put the plan on the request: the ids that read on its own metadata (`KEEP`, for `kept`) and the record on its spend-log row (`STAMP`). An
    open plan keeps no ids and says so once per caller and lane an hour. A request with no metadata dict gets nothing (no argument is invented)."""
    for meta in _holders(kwargs):
        if not found["open"]:
            meta[KEEP] = list(found["keep"])
        tag = meta.get("spend_logs_metadata")
        if not isinstance(tag, dict):
            tag = meta["spend_logs_metadata"] = {}
        tag[STAMP] = {"fit": len(found["groups"]), "open": found["open"], "out": found["out"], "min": found["ask"]["min"],
                      "excluded": len(found["ask"]["exclude"])}
        break
    if found["open"]:
        now, key = time.time(), (alias, lane)
        if now - _SAID.get(key, 0.0) > SAY_EVERY:
            _SAID[key] = now
            _say("%s on %s: no route of the chain reads at %s without %s - the chain stands (fail open)"
                 % (alias or "?", lane or "?", found["ask"]["min"], ", ".join(found["ask"]["exclude"]) or "no excluded model"))


def kept(healthy, request_kwargs):
    """`healthy` without the deployments a reader's request does not keep (`KEEP` on its metadata); every one when the request keeps none. An
    empty answer is the router's "no deployment here": it walks on to the next group of the request's fallbacks."""
    for meta in _holders(request_kwargs):
        keep = meta.get(KEEP)
        if isinstance(keep, list) and keep:
            wanted = set(str(i) for i in keep)
            return [d for d in healthy if isinstance(d, dict) and _id(d) in wanted]
    return healthy
