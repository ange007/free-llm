# -*- coding: utf-8 -*-
"""What a model can do is a fact about the model, not about the provider that lists it - ONE place carries it across.

Measured 2026-10-05 on the live catalogue: ModelScope lists 33 models, its discovery says "0 claim tools", and the planner placed none
of them in a room lane (a room lane needs tool calls). Yet seven of the 33 are the same model as one that calls tools at another
provider (deepseek-v4.1-flash on one, qwen3.8-27b on four, deepseek-v4-pro, glm-5.2 and glm-4.7-flash on a fifth). The quality index
already knows they are the same model (`rating_match.Matcher`: the match is `exact` or `family`); tool calling, the context window,
the output limit and the input modalities were not carried over.

`carry(models, matcher)` fills, for every row, the capability fields the row's own provider left empty, from the other rows the SAME
matcher says are the same model (an `exact` match; a `family` match is another snapshot and carries nothing). Who wins:

    a measurement  >  the provider's own statement  >  an inherited value

and an inherited value is always marked with where it came from (`<field>_inherited_from`), so nothing inherited is mistaken for a
statement. A donor is only ever a row's OWN or MEASURED value, never an inherited one, so nothing is inherited twice.

  tools            `tools_inherited_from` (+ `tools_inherited_basis`: measured | declared). It means "likely", not "yes": it
                   changes nothing for a lane that needs tool calls until ONE probe has shown a tool call come back (`settle`),
  context          the SMALLEST window any donor states (a provider may cap a model lower than the next one),
  max_output       likewise,
  input_modalities the modalities every donor states (the intersection: an image is not promised that one donor does not take).

`settle` is the confirmation. One tool-call probe per (provider, model), best-rated first, at most PROBES_PER_DAY per provider per UTC
day; the verdict is a row of the plan-verdict store (`plan_limits`: `tools`, `tools_at`), believed for RECHECK and dropped with the rest
of a key's rows when its plan changes. A probe answered with a 429 records nothing, is not counted, and holds the provider for an hour.

Pure rules over dicts; the only I/O is `ask_live` (one request) and the committer's read-modify-write of the verdict store.
"""
import os
import sys

# Every directory that holds one of the gateway's modules: plan_limits sits beside this file in /etc/litellm,
# tool_probe lives in /usr/local/lib/free-llm (2026-10-05: requiring plan_limits.py in a directory left tool_probe
# unimportable, so no inherited model was ever probed).
for _base in (os.path.dirname(os.path.abspath(__file__)), "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isdir(_base) and _base not in sys.path:
        sys.path.append(_base)
import plan_limits                                                 # noqa: E402

PROBE_TOKENS = 1024          # room for a reasoning model to think and still call; the probe is one request either way
SUMMARY_SHOWN = 40           # names per list in `tools_summary`

MIN_FIELDS = ("context", "max_output")        # a number: the smallest one seen wins
LIST_FIELDS = ("input_modalities",)           # a list: what every donor states


# ------------------------------------------------------------------------------------------------ inheritance
def identity(matcher, model_id):
    """The quality index's key for this model, or None. Only an `exact` match is the same model."""
    hit = matcher.match(model_id)
    return hit[0] if hit and hit[2] == "exact" else None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def output_limit(max_output, *params):
    """The output limit a row is known to have, or None. ONE definition for the lane cards (`task_capabilities.facts_for`) and the strict-free lane pool
    (`modelplan.eligibility.lane_pool`), so the number a card reports and the rows a lane admits cannot drift: the smallest positive of the catalogue's
    `max_output` (after `carry`) and any configured `max_tokens` / `max_completion_tokens` found in the given dicts (a deployment's `litellm_params`, a planner row).
    No positive figure anywhere is None: a limit is never copied from another snapshot or line of a model to fill the gap."""
    found = [max_output] if _number(max_output) else []
    for source in params:
        for key in ("max_tokens", "max_completion_tokens"):
            if isinstance(source, dict) and _number(source.get(key)):
                found.append(source[key])
    return min(found) if found else None


def context_limit(context, *boxes):
    """The context window a row is known to have, or None: the catalogue's `context` (after `carry`) min'd with any configured `max_input_tokens` box given
    (numbers: a deployment's `model_info`, a planner row). ONE definition for the lane cards and the strict-free lane pool, beside `output_limit`. No positive
    figure is None."""
    found = [context] if _number(context) else []
    found.extend(box for box in boxes if _number(box))
    return min(found) if found else None


def _own(row, field):
    """The row states `field` itself (a value that is not one it inherited)."""
    value = row.get(field)
    return bool(value) and (_number(value) or isinstance(value, list)) and not row.get(field + "_inherited_from")


def own_tools(row, measured):
    """What the row's own provider, or a measurement, says about tool calls: True / False / None."""
    if measured is not None:
        return measured
    for field in ("tool_call", "tools_claimed"):
        if row.get(field) is not None:
            return bool(row[field])
    return None


def bench_verdict(bench):
    """`measured(provider, model_id)` over the gateway bench (`bench-big.json`, keyed `provider|model`; `tools_ok` is the verdict):
    True / False, or None when this provider's model, under any name its account goes by, was never measured. A route in no deployment has no
    gateway verdict, only the provider's own endpoint's: a call that came back there (`tools_ok_direct` True) counts, a direct failure does not."""
    import provider_map

    def measured(provider, model_id):
        direct = None
        for name in [provider] + sorted(provider_map.account_names(provider) - {provider}):
            for model in (model_id, provider_map.without_free_tag(model_id)):
                row = bench.get("%s|%s" % (name, model)) or {}
                if row.get("tools_ok") is not None:
                    return bool(row["tools_ok"])
                if row.get("tools_ok_direct") is True:
                    direct = True
        return direct
    return measured


def carry(models, matcher, measured=None):
    """Fill the empty capability fields of `models` ({provider: [row]}) from the same model elsewhere. Returns
    `{provider: {field: rows that now carry an inherited value}}` - providers with nothing left out.

    `measured(provider, model_id)` -> True / False / None is a measured tool verdict (the gateway bench); None when nothing is."""
    measured = measured or (lambda provider, model_id: None)
    groups = {}
    for provider, rows in models.items():
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            for field in ("tools_inherited_from", "tools_inherited_basis"):
                row.pop(field, None)                    # recomputed below: evidence that is gone takes its inheritance with it
            key = identity(matcher, row["id"])
            if key:
                groups.setdefault(key, []).append((provider, row))
    counts = {}

    def bump(provider, field):
        counts.setdefault(provider, {})[field] = counts.setdefault(provider, {}).get(field, 0) + 1

    for members in groups.values():
        if len(members) < 2:
            continue
        stated = [(provider, row, measured(provider, row["id"])) for provider, row in members]
        for provider, row, own_measure in stated:
            others = [(p, r, m) for p, r, m in stated if r is not row]
            if own_tools(row, own_measure) is None:
                proof = sorted(((0 if m is True else 1, p, r["id"]) for p, r, m in others
                                if m is True or (m is None and (r.get("tool_call") is True or r.get("tools_claimed") is True))))
                if proof:
                    row["tools_inherited_from"] = proof[0][1]
                    row["tools_inherited_basis"] = "measured" if proof[0][0] == 0 else "declared"
                    bump(provider, "tools")
            for field in MIN_FIELDS:
                if _own(row, field):
                    continue
                seen = [(r[field], p) for p, r, _m in others if _own(r, field) and _number(r[field])]
                if seen:
                    value, donor = min(seen)
                    row[field], row[field + "_inherited_from"] = value, donor
                    bump(provider, field)
            for field in LIST_FIELDS:
                if _own(row, field):
                    continue
                seen = [(p, set(r[field])) for p, r, _m in others if _own(r, field) and isinstance(r[field], list)]
                common = set.intersection(*[s for _p, s in seen]) if seen else set()
                if common:
                    row[field], row[field + "_inherited_from"] = sorted(common), sorted(p for p, _s in seen)[0]
                    bump(provider, field)
    return counts


# ------------------------------------------------------------------------------------------------ confirmation
def is_rate_limited(note):
    return str(note or "").startswith("HTTP 429")


def was_asked(note):
    """A request went out (and spent a slot of the day's budget). Not asked: no key, or the provider's allowance is known spent."""
    return not str(note or "").startswith(("no key", "skipped", "no endpoint"))


def ask_live(provider, model, timeout=60):
    """(ok, note) from ONE tool-call request straight at the provider: `ok` True when a tool call came back, False when only text did,
    None when we could not ask (the note says why). The fixture, the judgement and the transport are `tool_probe`'s."""
    import provider_map
    import tool_probe
    entry = provider_map.entry_of(provider) or {}
    base = str(entry.get("api_base") or "")
    if not base.startswith(("http://", "https://")):
        return None, "no endpoint"
    return tool_probe.direct_attempt(base.rstrip("/") + "/chat/completions", provider_map.env_of(provider), model,
                                     max_tokens=PROBE_TOKENS, timeout=timeout, provider=provider)


def key_of(provider):
    """The key a provider's verdict rows are filed under: its key variable's NAME (never the secret), else the keyless mark."""
    import provider_map
    return provider_map.env_of(provider) or plan_limits.KEYLESS


def committer(limits, path=None):
    """`commit(update)`: apply `update(store)` to the working store and to the file as it is right now (a probe takes seconds; the
    gateway writes the same file from its 429s meanwhile), then write the file."""
    def commit(update):
        update(limits)
        plan_limits.update(lambda fresh: update(fresh) or True, path)
    return commit


def settle(rows, limits, now, key_of=key_of, ask=None, commit=None, say=print):
    """Decide, for each row that inherited its tool calling, whether it is confirmed.

    A stored verdict decides at once: `tools` True marks the row `_tools_confirmed` and `tool_call` True (a lane may place it), False
    sets `tool_call` False (a lane that needs tool calls never does). With `ask` given, the rows still without a verdict are probed,
    best-rated first, within each provider's budget of the day. Returns `[(provider, model, ok)]` for the probes answered."""
    waiting = []
    for row in rows:
        if not row.get("tools_inherited_from") or row.get("tool_call") is not None:
            continue
        verdict = plan_limits.tools_of(limits, key_of(row.get("provider")), row["id"], now)
        if verdict is None:
            waiting.append(row)
        else:
            row["tool_call"] = verdict
            if verdict:
                row["_tools_confirmed"] = True
    answered = []
    if ask is None:
        return answered
    by_provider = {}
    for row in waiting:
        by_provider.setdefault(str(row.get("provider") or ""), []).append(row)
    for provider, group in sorted(by_provider.items()):
        group.sort(key=lambda r: (-(r.get("quality") or 0), r["id"]))
        for row in group:
            if plan_limits.probes_held(limits, provider, now) or plan_limits.probes_left(limits, provider, now) <= 0:
                break
            ok, note = ask(provider, row["id"])
            if ok is None and is_rate_limited(note):
                commit(lambda store, p=provider: plan_limits.probes_hold(store, p, now))
                say("   tools probe: %s answered 429 - nothing recorded, asked again later" % provider)
                break

            def record(store, p=provider, r=row, verdict=ok, asked=was_asked(note)):
                if asked:
                    plan_limits.probe_spent(store, p, now)
                if verdict is not None:
                    plan_limits.tools_verdict(store, key_of(p), r["id"], verdict, now, provider=p)
            if ok is None and not was_asked(note):
                continue
            commit(record)
            if ok is None:
                continue
            row["tool_call"] = bool(ok)
            if ok:
                row["_tools_confirmed"] = True
            answered.append((provider, row["id"], bool(ok)))
            say("   tools probe: %s/%s %s (inherited from %s)" % (
                provider, row["id"], "calls a tool" if ok else "did not call a tool", row.get("tools_inherited_from")))
    return answered


# ------------------------------------------------------------------------------------------------ the panel
def tools_state(row, provider, limits, now, measured=None, key_of=key_of):
    """`measured` | `refused` | `inherited` | None for one catalogue row: a gateway measurement or a confirming probe, a measured or
    probed refusal (or the provider's own `tool_call: false`), a still unconfirmed inheritance, else nothing to say."""
    if measured is not None:
        return "measured" if measured else "refused"
    verdict = plan_limits.tools_of(limits, key_of(provider), row.get("id"), now)
    if verdict is not None:
        return "measured" if verdict else "refused"
    if row.get("tool_call") is False:
        return "refused"
    if row.get("tools_inherited_from"):
        return "inherited"
    return None


def tools_summary(rows, provider, limits, now, measured=lambda provider, model_id: None, key_of=key_of):
    """`{measured: [model], inherited: [{model, from}], refused: [model], <each>_more}` for one provider's rows, or None when empty."""
    out = {"measured": [], "inherited": [], "refused": []}
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        state = tools_state(row, provider, limits, now, measured(provider, row["id"]), key_of)
        if state == "inherited":
            out["inherited"].append({"model": row["id"], "from": row.get("tools_inherited_from")})
        elif state:
            out[state].append(row["id"])
    if not any(out.values()):
        return None
    for name in ("measured", "inherited", "refused"):
        out[name + "_more"] = max(0, len(out[name]) - SUMMARY_SHOWN)
        out[name] = out[name][:SUMMARY_SHOWN]
    return out
