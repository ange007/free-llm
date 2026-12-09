# -*- coding: utf-8 -*-
"""A signed-in account's token, and the per-model verdict call of a provider whose plan does not say what it gives.

What is LEFT of an allowance is not read here any more: `quota-watch` reads every provider's quota where its registry
entry says (`adapter.quota`, GitHub Copilot's from the token file below) and writes the one quota state
(`quota_state.py`, /etc/litellm/quota-state.json) - the owner's reserve, the plan's monthly figure and the daily spread
are registry data and quota_state rules.

What stays here:
  * `read_token` - the plan name and expiry of the cached token LiteLLM keeps for a signed-in account (the secret is
    dropped as it is read);
  * `credentials` - the live token from LiteLLM's own `Authenticator`, only to LIST models (`provider-discover`);
  * the usability verdicts - `probe_call`, `classify`, `verified`: for a provider whose registry quota says
    `verify: "call"` (`model-plan` decides which), one tiny call per model tells whether the plan gives it.

Pure rules take plain dicts and a clock; the only I/O is `read_token`, `credentials`, `probe_call` and the verdict store
(`plan_limits`). Nothing here returns or prints a secret except `credentials`, whose result goes straight into a header.
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan_limits                                              # noqa: E402  (the one plan-availability store, every provider's)

TOKEN_FILE = os.environ.get("COPILOT_TOKEN_FILE", "/root/.config/litellm/github_copilot/api-key.json")
LITELLM_PYTHON = "/root/.local/share/uv/tools/litellm/bin/python"

PROBES_PER_MONTH = 5             # tiny calls the orchestrator may spend on finding out, per plan and period
USABLE_WANTED = 2                # usable models that end the search: `lead` takes two, `last-chance` needs one
NOT_SUPPORTED = ("requested model is not supported", "model_not_supported")


def read_token(path=None):
    """`{"sku", "expires_at"}` of the cached token, or None when it is absent or unreadable. The secret is dropped
    here: what comes back is safe to log."""
    try:
        with open(path or TOKEN_FILE, encoding="utf-8") as handle:
            raw = json.load(handle)
    except Exception:                                           # noqa: BLE001 - no token, no verdict
        return None
    if not isinstance(raw, dict):
        return None
    return {"sku": str(raw.get("sku") or ""), "expires_at": raw.get("expires_at")}


def _from_litellm():
    from litellm.llms.github_copilot.authenticator import Authenticator
    from litellm.llms.github_copilot.common_utils import get_copilot_default_headers
    authenticator = Authenticator()
    key = authenticator.get_api_key()
    return {"key": key, "base": authenticator.get_api_base(), "headers": get_copilot_default_headers(key)}


def credentials():
    """`(api_key, api_base, headers)` from LiteLLM's own `Authenticator` - it refreshes the token itself - or
    raises. Used only to LIST models; the key goes straight into a request header and nowhere else.

    In the litellm venv it is an import; anywhere else the venv's interpreter is asked, over a pipe."""
    try:
        data = _from_litellm()
    except ImportError:
        here = os.path.dirname(os.path.abspath(__file__))
        code = ("import json, sys; sys.path.insert(0, %r); import copilot_quota; "
                "print(json.dumps(copilot_quota._from_litellm()))" % here)
        done = subprocess.run([LITELLM_PYTHON, "-c", code], capture_output=True, text=True, timeout=90)
        if done.returncode != 0:
            raise RuntimeError("LiteLLM's Authenticator could not give a token: %s" % done.stderr.strip()[-160:])
        data = json.loads(done.stdout.strip().splitlines()[-1])
    return data["key"], (data.get("base") or "https://api.githubcopilot.com"), data.get("headers") or {}


# ----------------------------------------------------------------------------------- usability verdicts
# `/models` does not say which models a plan may call: measured 2026-10-04 on Copilot's `free_limited_copilot`,
# kimi-k3, gpt-5-mini and gpt-4.1 all read `policy.state: enabled`, `model_picker_enabled: false`, no `billing`, and
# the first two answer "The requested model is not supported." while gpt-4.1 answers. Only a call tells, and a call
# spends a small monthly allowance shared with the owner's own use. So a verdict per model is kept in the
# plan-availability store (`plan_limits`, the same rows a 429's limit of 0 writes) and asked for with ONE tiny call
# (max_tokens 8, through LiteLLM's own provider), only for a model placement would use, best first, until
# USABLE_WANTED are known, at most PROBES_PER_MONTH calls per plan and period, and only while the orchestrator's share of the
# quota (above the owner's reserve) lasts. "not supported" is a verdict (refused); an answer is a verdict (usable);
# anything else - 429, a timeout - is no verdict, and the model is asked again on a later run. The rows are dropped
# when the plan changes or the period resets. `model-plan` places only the usable ones.

def classify(ok, error=""):
    """True (the model answered), False (this plan refuses it) or None (no verdict: 429, timeout, anything)."""
    if ok:
        return True
    text = str(error or "").lower()
    return False if any(mark in text for mark in NOT_SUPPORTED) else None


def probe_call(model, timeout=45):
    """`(ok, error)` of ONE call with max_tokens 8 to the LiteLLM route `model` (prefix and id) through LiteLLM's own
    provider, in the LiteLLM venv's interpreter. The error is cut short and goes only to `classify`, never to a log."""
    code = ("import json, litellm\n"
            "try:\n"
            "    litellm.completion(model=%r, messages=[{'role': 'user', 'content': 'ok'}], max_tokens=8, timeout=%d)\n"
            "    print(json.dumps({'ok': True}))\n"
            "except Exception as error:\n"
            "    print(json.dumps({'ok': False, 'error': (type(error).__name__ + ': ' + str(error))[:300]}))\n"
            % (model, timeout))
    try:
        done = subprocess.run([LITELLM_PYTHON, "-c", code], capture_output=True, text=True, timeout=timeout + 30)
        said = json.loads(done.stdout.strip().splitlines()[-1])
        return bool(said.get("ok")), said.get("error") or ""
    except Exception as error:                                  # noqa: BLE001 - no verdict
        return False, type(error).__name__


def verified(models, answer, path=None, now=None, provider=None, prefix="", key=None):
    """`(usable, refused, unknown)` for the model ids given best first, probing only what is missing.

    `answer` is built from the provider's quota-state row: `sku` (the plan's name), `reset` (the end of the period
    the verdicts hold for), `spent` (bool) and `usable` (requests left above the owner's reserve). A probe calls
    `prefix + model`; the verdict is filed under `key` (the provider's key variable name, else plan_limits.KEYLESS)
    and the model id. Walks the list, asking for a verdict only while fewer than USABLE_WANTED are usable, the
    period's PROBES_PER_MONTH are not spent, and the orchestrator's share still has a request in it (`usable` less the calls
    made in this run, whose cost the quota reading does not show yet). No answer (no reading, no plan name): nothing
    is asked and nothing is usable. A model with no verdict is `unknown`."""
    models = list(models)
    if not answer or not answer.get("sku"):
        return [], [], models
    now = time.time() if now is None else now
    key = key or plan_limits.KEYLESS
    store = plan_limits.load(path)
    state = plan_limits.plan(store, key, answer["sku"], answer.get("reset"))

    def known(model):
        return (plan_limits.row_for(store, key, model, now) or {}).get("usable")
    made = 0
    for model in models:
        if sum(1 for m in models if known(m)) >= USABLE_WANTED:
            break
        if known(model) is not None:
            continue
        if state["probes"] >= PROBES_PER_MONTH or answer.get("spent") or int(answer.get("usable") or 0) - made < 1:
            continue
        state["probes"] += 1
        made += 1
        verdict = classify(*probe_call(str(prefix or "") + model))
        if verdict is not None:
            plan_limits.verdict(store, key, model, verdict, now, provider)

        def spend(fresh, model=model, verdict=verdict):
            plan_limits.plan(fresh, key, answer["sku"], answer.get("reset"))["probes"] += 1
            if verdict is not None:
                plan_limits.verdict(fresh, key, model, verdict, now, provider)
            return True
        plan_limits.update(spend, path)       # the spend is written down before the next call can be made, under the file's lock
    return ([m for m in models if known(m)], [m for m in models if known(m) is False],
            [m for m in models if known(m) is None])


if __name__ == "__main__":
    # Shows the plan the token names; it never makes a call.
    print(json.dumps({"token": read_token()}, indent=1, sort_keys=True))
