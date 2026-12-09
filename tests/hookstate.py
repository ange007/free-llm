# -*- coding: utf-8 -*-
"""`litellm/hookstate.py`: what each hook and patch did at this proxy start is a file, and a failed one says FAILED.

Plain assertions, no pytest, no litellm, no network: `python3 tests/hookstate.py`. Cases: a module that loads and a patch of each state are
written; an unknown state is FAILED; the lock's hash is carried; no temporary file is left; an unwritable file never raises into the hook; and
a hook module with a planted import failure (a dependency that is gone) leaves no `loaded` entry, which is what the updater reads as a
configured callback that is missing.
"""
import atexit
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="hookstate-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
FILE = os.path.join(SCRATCH, "run", "hooks.json")
LOCK = os.path.join(SCRATCH, "litellm.lock")
with open(LOCK, "w", encoding="utf-8") as handle:
    handle.write("litellm==1.99.0\n")
os.environ["FREE_LLM_HOOKSTATE_FILE"] = FILE
os.environ["FREE_LLM_LITELLM_LOCK"] = LOCK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import hookstate                                          # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-100s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def read():
    with open(FILE, encoding="utf-8") as handle:
        return json.load(handle)


hookstate.loaded("mod_a")
hookstate.patch("mod_a", "wrapper", "applied")
hookstate.patch("mod_a", "already fixed upstream", "inert", "upstream behaves so")
hookstate.patch("mod_b", "broken", "FAILED", "no such attribute")
hookstate.patch("mod_b", "odd", "maybe")
state = read()
check("the file names this process", state["pid"] == os.getpid() and state["started_at"] > 0)
check("the lock's hash is carried", len(state["lock_sha"]) == 64, state["lock_sha"])
check("a loaded module is recorded", state["hooks"]["mod_a"]["loaded"] is True)
check("applied and inert are kept", state["hooks"]["mod_a"]["patches"]["wrapper"]["state"] == "applied"
      and state["hooks"]["mod_a"]["patches"]["already fixed upstream"]["state"] == "inert")
check("a FAILED patch says FAILED and why",
      state["hooks"]["mod_b"]["patches"]["broken"] == {"state": "FAILED", "why": "no such attribute"})
check("an unknown state is FAILED", state["hooks"]["mod_b"]["patches"]["odd"]["state"] == "FAILED")
check("a module with only a patch is not loaded", state["hooks"]["mod_b"]["loaded"] is False)
check("no temporary file is left", os.listdir(os.path.dirname(FILE)) == ["hooks.json"], os.listdir(os.path.dirname(FILE)))

# a hook module whose import fails writes nothing: its absence from `hooks` is the signal
planted = os.path.join(SCRATCH, "mod_c.py")
with open(planted, "w", encoding="utf-8") as handle:
    handle.write("import a_dependency_that_is_gone\nimport hookstate\nhookstate.loaded('mod_c')\n")
spec = importlib.util.spec_from_file_location("mod_c", planted)
try:
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    raised = False
except ImportError:
    raised = True
check("the planted import failure raises", raised)
check("and the module is absent from hooks", "mod_c" not in read()["hooks"])

# a real hook module records itself when it is imported (room_gate needs no litellm)
sys.modules["litellm"] = None
import room_gate                                              # noqa: E402,F401
check("a real hook module records itself at import", read()["hooks"].get("room_gate", {}).get("loaded") is True, read()["hooks"].keys())

# a plain process (model-plan, a tool, a test without the file named) writes nothing: only the running proxy describes its start
hookstate.FORCED = False
hookstate.FILE = os.path.join(SCRATCH, "plain", "hooks.json")
sys.modules.pop("litellm.proxy.proxy_server", None)
hookstate.loaded("mod_plain")
hookstate.patch("mod_plain", "x", "applied")
check("importing a hook module in a plain process writes nothing", not os.path.exists(os.path.dirname(hookstate.FILE)))
sys.modules["litellm.proxy.proxy_server"] = type("S", (), {})()
hookstate.loaded("mod_stub")
check("a stub of the proxy module does not count", not os.path.exists(hookstate.FILE))
sys.modules["litellm.proxy.proxy_server"] = type("S", (), {"ProxyConfig": object})()
hookstate.loaded("mod_proxy")
check("inside the proxy it writes", os.path.exists(hookstate.FILE))
del sys.modules["litellm.proxy.proxy_server"]

# recording never raises into a hook
hookstate.FORCED = True
hookstate.FILE = os.path.join(LOCK, "no", "dir", "hooks.json")        # a path under a regular file
try:
    hookstate.loaded("mod_d")
    hookstate.patch("mod_d", "x", "applied")
    quiet = True
except Exception:                                             # noqa: BLE001
    quiet = False
check("an unwritable file never raises", quiet)

# compat: the old variable names and the old module name still work (removed with the compat code before the public release)
old_file = os.path.join(SCRATCH, "old", "hooks.json")
old_lock = os.path.join(SCRATCH, "old.lock")
saved = {name: os.environ.pop(name) for name in ("FREE_LLM_HOOKSTATE_FILE", "FREE_LLM_LITELLM_LOCK")}
os.environ["RIG_HOOKSTATE_FILE"], os.environ["RIG_LITELLM_LOCK"] = old_file, old_lock
spec = importlib.util.spec_from_file_location("hookstate_old_env", os.path.join(ROOT, "litellm", "hookstate.py"))
old_env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old_env)
check("the old RIG_HOOKSTATE_FILE and RIG_LITELLM_LOCK still name the file and the lock",
      (old_env.FILE, old_env.LOCK, old_env.FORCED) == (old_file, old_lock, True), (old_env.FILE, old_env.LOCK, old_env.FORCED))
os.environ.update(saved)
os.environ.pop("RIG_HOOKSTATE_FILE"), os.environ.pop("RIG_LITELLM_LOCK")
import rig_hookstate                                          # noqa: E402 - the compat shim
check("the old module name gives the same module", rig_hookstate is hookstate)

print("\n%s" % ("all ok" if not failed else "FAILED: %d" % len(failed)))
sys.exit(1 if failed else 0)
