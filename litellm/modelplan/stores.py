"""`modelplan.stores` - how the planner reads what is stored: the YAML and JSON files, the policy, the one loader of a sibling module (`load_module`),
the `.env` key names, and the warning it sends the owner. Level 1: it may import `settings` and `state`.

The environment variable a key lives in and the prefix a provider goes by are `provider_map`'s answers; this module only words them for a LiteLLM
entry (`key_env`, `prefix_word`). `_ENV_NAMES` is the cache of `env_names` and is rebound by it, which is why it lives here and not in `state`.
"""

import io
import os
import sys
import time

import gateway_store
import lane_policy
import lane_roles
import plan_gate
import provider_map
try:
    import key_slots                                              # (the names of a provider's several keys)
except ImportError:                                               # a library older than them: the first key alone
    key_slots = None
try:
    import quota_state                                            # (the one quota state: used-up windows, scarce allowances, purses)
except ImportError:                                               # then no window is known spent and only the registry says what is scarce
    quota_state = None

try:
    import measured_rating                                        # (models measured on our own tests; absent on a host that has not got it: then no pass is known)
except ImportError:
    measured_rating = None

from modelplan import settings as _settings
from modelplan import state as _state


def same_ids(item):
    """The catalogue id of `item` and every other id of the same deployment (`limits.one_per_deployment` filed them in `_same_as`): the names a store
    may hold its evidence under."""
    return [str(item.get("id") or "")] + [str(other) for other in item.get("_same_as") or ()]


def key_env(provider):
    """`os.environ/NAME` for the variable holding this provider's key, or None (a local runtime has none)."""
    name = provider_map.env_of(provider)
    return "os.environ/" + name if name else None


def keys_held(provider):
    """The names of the keys this provider holds in `.env` (`key_slots.keys_held`), the first first: the names its learned rows may be filed
    under (a model's facts are the account's, whichever key the gateway learned them on). Its first key's name alone when `.env` names no
    other or cannot be read; () for a provider with no key."""
    first = provider_map.env_of(provider)
    known = env_names()
    held = (key_slots.keys_held(provider_map.entry_of(provider) or {}, known)
            if known is not None and key_slots is not None else ())
    return held or ((first,) if first else ())


def prefix_word(provider):
    """The LiteLLM prefix word of a basket's deployments (the spend log's `prefix/model`); the name itself when it has none."""
    return provider_map.prefix_of(provider) or provider


def load_yaml(path):
    import yaml
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_policy():
    """The policy, with the old `paid:` / `lead:` / `last_chance:` views `lanes:` implies laid over it (`lane_policy.normalise`)."""
    pol = lane_policy.normalise(load_yaml(gateway_store.POLICY))
    if isinstance(pol.get("tiers"), dict):
        lane_roles.variant_tiers(pol, pol["tiers"])               # a `<lane>-free` / `-paid` variant is planned from its base lane's tier
    return pol


def step_tokens(pol):
    """Tokens one room step carries, for the rules that SIZE a step (tokens per minute, a purse's steps): the p90 `quota-watch` measured
    from the spend log, never above the policy's `step_context_tokens` (an upper bound, or the exact figure under `step_context_pin`);
    55000 until a reading exists. Measured 2026-10-06: room calls p50 46k, p90 53k, against a policy figure of 100000 that demoted a
    250000 tokens/minute provider for "3 steps need 300000". `max_step_cost` keeps the policy figure: it prices the worst step."""
    path = gateway_store.store_path("step-size", gateway_store.CONFIG)
    if quota_state is None:
        bound = (pol or {}).get("step_context_tokens")
        return int(min(55000, float(bound))) if bound else 55000
    return quota_state.step_tokens(pol or {}, path)


def load_usage():
    """{alias: calls per day} from `model-usage`'s own file - flattened, because callers ask by tier name.

    The file is `{version, written, history, failures, error, hour, day{rows,totals}, allowances, limits}`
    and every caller did `usage.get(tier_name)`, which is always `None`. So `BOOKED` - the arithmetic that
    keeps two heavy tiers off one provider - added `int(None or 0)` all day, `primary_share` was never
    read, and every lane printed "the role's default (no measurements)" while `day.rows` held
    `reasoning: 1320 calls` and `reasoning-fb1: 3793`.
    """
    if "d" not in _state._USAGE_CACHE:
        raw = gateway_store.read_json(_settings.USAGE, {}) or {}
        flat = {}
        for row in ((raw.get("day") or {}).get("rows") or []):
            alias = str(row.get("alias") or "")
            if not alias:
                continue
            try:
                calls = int(row.get("calls") or 0)
            except (TypeError, ValueError):
                calls = 0
            # A tier's demand is its own calls, not its chain's: `reasoning-fb1` is a different alias and
            # its traffic is what the *fallback* carried, which the reservation must not double-count.
            flat[alias] = max(flat.get(alias, 0), calls)
        # The raw document stays reachable for anything that wants the totals or the allowances.
        flat["_raw"] = raw
        _state._USAGE_CACHE["d"] = flat
    return _state._USAGE_CACHE["d"]


def lane_demand(name, now=None):
    """Calls a day lane `name` is really asked for, its links' calls counted: `lane-demand.json` (`lane_demand.py`: the spend log over a week, `-fbN` folded,
    so what the lane's callers asked for and not what its head managed to serve), else the calls of the lane and its links in the day `usage.json` holds
    (`load_usage`); 0 when neither says. A reading older than two days is no reading."""
    doc = gateway_store.read_json(gateway_store.store_path("lane-demand"), {})
    doc = doc if isinstance(doc, dict) else {}
    try:
        fresh = (time.time() if now is None else now) - float(doc.get("written")) <= 2 * 86400
    except (TypeError, ValueError):
        fresh = False
    shapes = ((doc.get("lanes") or {}).get(name) or {}) if fresh else {}
    try:
        seen = sum(float((row or {}).get("calls_per_day") or 0) for row in shapes.values())
    except (TypeError, ValueError, AttributeError):
        seen = 0.0
    if seen:
        return int(round(seen))
    return sum(calls for alias, calls in (load_usage() or {}).items() if isinstance(calls, int) and plan_gate.lane_of(alias) == name)


def load_module(name, paths, say=None, check=None):
    """The one loader of this file: import the first of `paths` (a path or a list of them) that exists, as module `name`, and return it;
    None when none exists or none runs. The explicit loader serves a script with no `.py` suffix (`model-probe`) as well as a module.
    A module that is not installed is simply absent. One that is installed and fails (to run, or `check(module)` raising) is told to
    `say(sentence)` when given, and the next path is tried. It had six hand-written copies, each with its own rule for that failure."""
    import importlib.util
    from importlib.machinery import SourceFileLoader
    for path in ([paths] if isinstance(paths, str) else list(paths)):
        if not os.path.isfile(path):
            continue
        loader = SourceFileLoader(name, path)
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
        try:
            loader.exec_module(module)
            if check is not None:
                check(module)
        except Exception as error:                                # noqa: BLE001
            if say is not None:
                say("  [!!] %s: %s" % (path, str(error)[:90]))
            continue
        return module
    return None


def installed(file, live_first=True):
    """Where a sibling module may be: the gateway's directory (installed) and the one `provider_map` was imported from (a checkout's own;
    the gateway's again when installed), in the order a caller wants - the live copy first for a rule the running gateway shares, the
    checkout's first for the rules this file is released with."""
    both = [os.path.join(_settings.LITELLM_DIR, file), os.path.join(os.path.dirname(os.path.abspath(provider_map.__file__)), file)]
    return both if live_first else both[::-1]


def load_prober():
    """The prober is a script, not a package; load it by path so its cache and endpoints are shared."""
    return load_module("model_probe", "/usr/local/bin/model-probe")


def load_json_cached(path):
    if path not in _state._JSON_CACHE:
        _state._JSON_CACHE[path] = gateway_store.read_json(path, {}) or {}
    return _state._JSON_CACHE[path]


def notify_warn(text, kind):
    """One warn notice through the consumer's notice hook, `lib/notify.py` (the hook FREE_LLM_NOTIFY names; with no hook the
    notice is recorded in the local notices file). The module is found when there is something to say, not at import: the
    package may not run a loop or touch `sys.path` at import, and a planner that has nothing to report never needs it."""
    for lib in (os.environ.get("FREE_LLM_LIB"), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"),
                "/usr/local/lib/free-llm"):
        if lib and os.path.isfile(os.path.join(lib, "notify.py")):
            if lib not in sys.path:
                sys.path.append(lib)
            break
    try:
        import notify as hook
    except ImportError:                                           # a refusal is never silent, and never fatal to the plan
        sys.stderr.write("model-plan: lib/notify.py is not installed, so this warning is not sent: %s\n" % text)
        return
    hook.notify(text, "model-plan", severity="warning", kind=kind, category="models")
_ENV_NAMES = None


def env_names(path=None):
    """The variable names `.env` defines. Cached: the planner asks this once per candidate.

    `path` defaults to the module-level `ENV_FILE` - read here, at call time, rather than bound as
    the parameter's default at function-definition time. A default of `path=ENV_FILE` freezes onto
    whatever `ENV_FILE` was when this `def` executed (module import), which a caller that overwrites
    `module.ENV_FILE` afterwards (`conftest.load_model_plan`, redirecting every live-file constant
    under `tmp_path` for a hermetic test) can never see - every no-arg call still opened the literal
    `/etc/litellm/.env`. Harmless on a dev box with no such file (`env_names()` fails safe to `None`),
    but real and populated on a gateway host: measured on a host whose `/etc/litellm/.env`
    carries `TG_BOT_TOKEN`/`TG_ALLOWED_CHATS` and no provider key at all, so every fixture model's
    `os.environ/<PROVIDER>_API_KEY` looked "missing" and `eligible()` denied it - 17 of this file's own
    tests, none touching a live host on purpose, failing there and nowhere else.
    """
    global _ENV_NAMES
    if path is None:
        path = _settings.ENV_FILE
    if _ENV_NAMES is not None:
        return _ENV_NAMES
    names = set()
    try:
        for line in io.open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            names.add(line.split("=", 1)[0].strip())
    except OSError:
        # No `.env` at all is not evidence that every key is missing - that would empty the config on a
        # host where the keys arrive another way. An unreadable file means this check does not apply.
        _ENV_NAMES = None
        return None
    _ENV_NAMES = names
    return names


def env_name_of(value):
    """`os.environ/FOO` -> `FOO`; anything else -> "" (a literal key or a keyless endpoint)."""
    text = str(value or "")
    return text.split("/", 1)[1].strip() if text.startswith("os.environ/") else ""


def missing_key_name(params):
    """The `os.environ/` name this deployment reads that `.env` does not define, or ""."""
    known = env_names()
    if known is None:
        return ""
    for value in (params or {}).values():
        name = env_name_of(value) if isinstance(value, str) else ""
        if name and name not in known:
            return name
    return ""


def missing_key_for_provider(provider):
    """The absent variable a provider's deployments would read, or ""."""
    return missing_key_name({"api_key": key_env(provider) or ""})

def measured_pass_routes(pol, lane):
    """`{(provider, id)}` of the models whose measured pass (`measured_rating`: our own tests, for a model with no public rating) places
    them on `lane` as an audition. Empty while the policy's `measured_rating_shadow` is on (the default) and when the module or the store is
    absent: a measurement the owner has not switched on never changes a chain."""
    return set(measured_pass_expiry(pol, lane))


def measured_pass_expiry(pol, lane):
    """`measured_pass_routes` with the moment (epoch) each pass stops counting: `{(provider, id): until}`. The planner writes it beside the
    deployment it places (`model_info.measured_pass`), so a reader of the config alone can tell a fresh placement from a stale one."""
    if measured_rating is None:
        return {}
    try:
        return measured_rating.pass_expiry(measured_rating.read_store(), lane, time.time(), shadow=measured_rating.shadow_on(pol))
    except Exception:                                             # noqa: BLE001 - the planner never fails on a side store
        return {}

__all__ = ['_ENV_NAMES', 'env_name_of', 'env_names', 'installed', 'key_env', 'keys_held', 'lane_demand', 'load_json_cached', 'load_module', 'load_policy', 'load_prober', 'load_usage', 'load_yaml', 'measured_pass_expiry', 'measured_pass_routes', 'missing_key_for_provider', 'missing_key_name', 'notify_warn', 'prefix_word', 'same_ids', 'step_tokens']
