"""`hookstate` - what the proxy's hooks and patches really did at this start, in one file that outlives the log.

Every hook module of the gateway "continues unpatched" when a patch cannot apply, and says so once in a log line that rotates away. This module
is the durable half: each hook module calls `loaded(module)` when it has been imported and `patch(module, name, state, why)` for each patch of
LiteLLM it applies, and the whole picture is rewritten, atomically, to `/run/litellm/hooks.json` (`FREE_LLM_HOOKSTATE_FILE` moves it):

    {"pid": 123, "started_at": 1790000000.0, "lock_sha": "<sha256 of litellm.lock or empty>",
     "hooks": {"<module>": {"loaded": true, "patches": {"<name>": {"state": "applied|inert|FAILED", "why": "<text>"}}}}}

`applied`: the patch is in. `inert`: nothing to do (the upstream already behaves so). `FAILED`: it could not apply and the request path runs
unpatched. A module that could not even be imported writes nothing, which is how a reader finds it: it is in `litellm_settings.callbacks` of
the config and not in `hooks`. the updater reads the file in verify and in status; `/run` is a tmpfs, so a file older than the proxy's start
is the previous run's and means nothing.

One process writes the file (the proxy imports every hook module once, in one process; `pid` names it). Stdlib only, and it never raises: a
hook that cannot record itself still works.
"""
import hashlib
import os
import sys
import threading
import time

LEGACY_ENV = {"FREE_LLM_HOOKSTATE_FILE": "RIG_HOOKSTATE_FILE", "FREE_LLM_LITELLM_LOCK": "RIG_LITELLM_LOCK"}   # compat: old names, removed before the public release


def _env(name):
    """The variable `name`, else its old name (LEGACY_ENV), else empty."""
    return os.environ.get(name) or os.environ.get(LEGACY_ENV[name]) or ""


FILE = _env("FREE_LLM_HOOKSTATE_FILE") or "/run/litellm/hooks.json"
LOCK = _env("FREE_LLM_LITELLM_LOCK") or "/usr/local/lib/free-llm/litellm.lock"
FORCED = bool(_env("FREE_LLM_HOOKSTATE_FILE"))
STATES = ("applied", "inert", "FAILED")

_lock = threading.Lock()
_started = time.time()
_hooks = {}


def _lock_sha():
    try:
        with open(LOCK, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return ""


def _in_proxy():
    """Only the running proxy describes its own start. A tool that imports a hook module (model-plan, a test, a script) must not write
    hooks.json, or it would replace the live proxy's record with its own pid. The signal is the real `litellm.proxy.proxy_server` in sys.modules (it has `ProxyConfig`; a test stub of the module has not):
    the proxy loads its callbacks from inside that module (config load at startup), so it is always present then, and no tool imports it.
    It needs no flag the proxy would have to set, so a unit that starts the proxy any way (CLI, uvicorn, workers) is covered. A test
    names its own file with FREE_LLM_HOOKSTATE_FILE, which also switches recording on."""
    server = sys.modules.get("litellm.proxy.proxy_server")
    return FORCED or hasattr(server, "ProxyConfig")


def _write():
    if not _in_proxy():
        return
    body = {"pid": os.getpid(), "started_at": round(_started, 1), "lock_sha": _lock_sha(), "hooks": _hooks}
    for base in (os.path.dirname(os.path.abspath(__file__)), "/etc/litellm"):
        if os.path.isfile(os.path.join(base, "gateway_store.py")):
            if base not in sys.path:
                sys.path.insert(0, base)
            break
    import gateway_store                                           # the one door to every JSON store: an atomic write
    gateway_store.write_json(FILE, body)


def _entry(module):
    return _hooks.setdefault(module, {"loaded": False, "patches": {}})


def loaded(module):
    """The module finished importing: its handler exists."""
    try:
        with _lock:
            _entry(module)["loaded"] = True
            _write()
    except Exception as error:                                     # noqa: BLE001 - recording must never break the hook
        sys.stderr.write("hookstate: could not record %s: %s\n" % (module, str(error)[:120]))


def patch(module, name, state, why=""):
    """One patch of this module: `state` is applied, inert or FAILED, `why` a short text (the error for FAILED)."""
    try:
        if state not in STATES:
            state = "FAILED"
        with _lock:
            _entry(module)["patches"][name] = {"state": state, "why": str(why)[:200]}
            _write()
    except Exception as error:                                     # noqa: BLE001 - recording must never break the hook
        sys.stderr.write("hookstate: could not record %s/%s: %s\n" % (module, name, str(error)[:120]))
