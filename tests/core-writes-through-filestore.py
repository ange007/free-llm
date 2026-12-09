# -*- coding: utf-8 -*-
"""The core's tools write through `lib/filestore.py`, and a provider is listed through its sign-in because its registry entry says so.

Before: five tools took their whole-run lock with a hand-written `fcntl.flock`, four wrote a file by a private tmp + `os.replace`, the model
catalogue's cache and the planner's `config.yaml.proposed` were written in place, and `provider-discover` read the keyword `discover: copilot`
to decide a provider lists through its signed-in account. Now the bytes go through `filestore` (`try_lock`, `atomic_write`, `write_json`,
`move`) and the decision is the registry's `adapter.signin` (its `listing`: the module that holds the account's credentials).

Plain assertions, no pytest, no network: `python3 tests/core-writes-through-filestore.py`.
  1. none of the tools that hold a lock or write a file by hand names `fcntl.flock`, `os.replace` or `tempfile.mkstemp` any more
  2. a held lock answers `another pass is running` (model-guard, model-refusals, model-repair, quota-replan; litellm-reload's `hold` is None)
     and is taken again once the holder lets go
  3. a torn write leaves the old file whole and no temporary file beside it; an existing file keeps its mode, a new one is made 0644
  4. `provider-discover` lists through the account when the registry's `adapter.signin` names a listing module, for any provider; the registry
     has no `discover` keyword; a sign-in with no `listing` is listed as its class says
  5. `model-setup` words its services from the registry (label, key variable, limits) and notes a local model from the bench's verdict
  6. the strict lock: only contention answers None, a broken file answers its own error
  7. a refusal at the wrap of the descriptor the open made leaks no descriptor (a subprocess with an audit hook at the wrap)
"""
import atexit
import contextlib
import errno
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
LITELLM = os.path.join(ROOT, "litellm")
SCRATCH = tempfile.mkdtemp(prefix="core-writes-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
sys.path[:0] = [os.path.join(ROOT, "lib"), LITELLM]
os.environ["PROVIDER_REGISTRY"] = os.path.join(LITELLM, "providers-registry.json")
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(SCRATCH, "registry.local.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_ENV"] = os.path.join(SCRATCH, ".env")
os.environ["QUOTA_REPLAN_LOCK"] = os.path.join(SCRATCH, "quota-replan.lock")

import filestore as fs                                       # noqa: E402
import provider_map                                          # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-120s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:500] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def tool(name):
    loader = importlib.machinery.SourceFileLoader(re.sub(r"\W", "_", name), os.path.join(LITELLM, name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def said(function, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = function(*args)
    return result, out.getvalue()


print("1. no hand-written lock or replace in the tools")
HAND = re.compile(r"fcntl\.flock|os\.replace|tempfile\.mkstemp")
for name in ("litellm-reload", "model-guard", "model-refusals", "model-repair", "quota-replan", "caller_classes.py", "litellm-engine-watch",
             "model-catalog", os.path.join("modelplan", "write.py")):
    text = open(os.path.join(LITELLM, name), encoding="utf-8").read()
    check("%s names no flock, replace or mkstemp" % name, not HAND.search(text), HAND.findall(text))
text = open(os.path.join(LITELLM, "provider-apply"), encoding="utf-8").read()
check("provider-apply writes its relay results with write_json and sets a poisonous request aside with move",
      "fs.write_json" in text and "fs.move(" in text and "os.replace" not in text)

print("2. a held lock answers 'another pass is running'")
for name, attribute, words in (("model-guard", "LOCK", "another pass is running"), ("model-refusals", "LOCK", "another pass is running"),
                               ("model-repair", "LOCK", "another repair is already running"), ("quota-replan", "LOCK_FILE", "another run holds the lock")):
    module = tool(name)
    path = os.path.join(SCRATCH, name + ".lock")
    setattr(module, attribute, path)
    holder = fs.try_lock(path)
    old_argv, sys.argv = sys.argv, [name, "--dry-run"]
    try:
        code, out = said(module.main)
    finally:
        sys.argv = old_argv
    check("%s: held lock answers and exits 0" % name, holder is not None and code == 0 and words in out, (code, out))
    holder.close()
    again = fs.try_lock(path)
    check("%s: the lock is free once its holder is gone" % name, again is not None)
    again.close()
reload_tool = tool("litellm-reload")
reload_tool.LOCK = os.path.join(SCRATCH, "reload.lock")
first = reload_tool.hold()
check("litellm-reload: a second hold() while one is held is None", first is not None and reload_tool.hold() is None)
first.close()
second = reload_tool.hold()
check("litellm-reload: hold() works again after the first is closed", second is not None)
second.close()

print("3. a torn write leaves the old file; modes")
classes = tool("caller_classes.py")
target = os.path.join(SCRATCH, "hooks.env")
fs.atomic_write(target, "old\n", mode=0o640)
real_replace, broken = os.replace, [True]


def torn(*args):
    if broken[0]:
        raise OSError("the disk went away")
    return real_replace(*args)


os.replace = torn
try:
    try:
        classes._write_through(target, "new\n")
        raised = False
    except OSError:
        raised = True
finally:
    os.replace = real_replace
check("a failed replace raises and the old file is whole", raised and open(target).read() == "old\n")
check("no temporary file is left beside it", sorted(os.listdir(SCRATCH)).count("hooks.env") == 1
      and not [n for n in os.listdir(SCRATCH) if n.startswith(".hooks.env")], os.listdir(SCRATCH))
classes._write_through(target, "new\n")
check("a write that works replaces it and keeps its mode", open(target).read() == "new\n" and stat.S_IMODE(os.stat(target).st_mode) == 0o640)
fresh = os.path.join(SCRATCH, "fresh.env")
classes._write_through(fresh, "x\n")
check("a new file is made 0644 (the umask does not narrow it)", stat.S_IMODE(os.stat(fresh).st_mode) == 0o644)
link = os.path.join(SCRATCH, "link.env")
os.symlink(target, link)
classes._write_through(link, "through\n")
check("a symlink stays a link and its target is written", os.path.islink(link) and open(target).read() == "through\n")
cache = os.path.join(SCRATCH, "cache", "x.json")
fs.write_json(cache, {"a": 1})
check("write_json makes the folder and the file", json.load(open(cache)) == {"a": 1})

print("4. provider-discover lists through the sign-in the registry names")
registry = json.load(open(os.environ["PROVIDER_REGISTRY"], encoding="utf-8"))
entries = {e["id"]: e for e in registry["providers"]}
check("no registry entry carries a `discover` keyword", not [i for i, e in entries.items() if "discover" in e])
signed = {i: provider_map.signin(e) for i, e in entries.items() if provider_map.signin(e)}
check("two accounts are connected by a sign-in, one of them names its listing module", len(signed) >= 2 and sum(1 for s in signed.values() if s.get("listing")) == 1, signed)
discover = tool("provider-discover")
asked = []
discover.copilot_module = lambda name="copilot_quota": asked.append(name)
for provider, flow in signed.items():
    asked.clear()
    answer = discover.discover(dict(entries[provider]), registry["classes"], False)
    if flow.get("listing"):
        check("%s lists through its account: module %s asked for, and its absence is said" % (provider, flow["listing"]),
              asked == [flow["listing"]] and answer[0] is None and flow["listing"] in answer[1], (asked, answer))
    else:
        check("%s has a sign-in and no listing: the account path is not taken" % provider, asked == [], (asked, answer))
fake = {"id": "acme", "class": "subscription", "adapter": {"signin": {"auth_provider": "acme", "listing": "acme_quota"}}}
asked.clear()
answer = discover.discover(fake, registry["classes"], False)
check("a provider added by registry data alone is listed through its account too", asked == ["acme_quota"] and "acme_quota.py" in str(answer[1]), (asked, answer))

print("5. model-setup words its services from the registry")
setup = tool("model-setup")
names = {n: v for n, v in setup.SERVICES.items()}
check("every free service is an installed registry entry, its label and key variable the entry's",
      names and all(provider_map.env_of(n) or provider_map.is_local(n) for n in names)
      and all(v[0].startswith((provider_map.entry_of(n) or {}).get("name", "?")) for n, v in names.items()), names)
check("no limit is written in the wizard: the note carries the entry's own numbers",
      all(str((provider_map.entry_of(n) or {}).get("limits", {}).get("day")) in v[2] for n, v in names.items() if not provider_map.is_local(n)))
check("the priced option is an account a top-up opens, its note from the registry", list(setup.PAID) == ["openrouter"] and "10 USD" in setup.PAID["openrouter"][2], setup.PAID)
src = open(os.path.join(LITELLM, "model-setup"), encoding="utf-8").read()
check("no model name decides a note", "qwen2.5-coder" not in src and "startswith(" not in src.split("def local_note")[1].split("def ")[0])
local = next(n for n in setup.SERVICES if provider_map.is_local(n))
bench = os.path.join(SCRATCH, "bench-big.json")
json.dump({"%s|broken-model:1b" % local: {"tools_ok": False}, "%s|good-model:1b" % local: {"tools_ok": True}}, open(bench, "w"))
os.environ["BENCH_BIG_FILE"] = bench
check("a local model whose measured verdict is False is noted, one that passed or was never measured is not",
      setup.local_note("broken-model:1b") and not setup.local_note("good-model:1b") and not setup.local_note("never-seen:7b"))

print("6. the strict lock: only contention answers None, a broken file answers its own error")
strict_path = os.path.join(SCRATCH, "strict.lock")
old_umask = os.umask(0o022)
try:
    held = fs.try_lock(strict_path, strict=True, mode=0o644)
    check("strict takes the lock of a free file and makes it 0644 & umask",
          held is not None and stat.S_IMODE(os.stat(strict_path).st_mode) == 0o644)
    waiting = fs.try_lock(strict_path, strict=True, mode=0o644)
    check("strict answers None for a lock another process holds", waiting is None)
    held.close()
    again = fs.try_lock(strict_path, strict=True, mode=0o644)
    check("strict takes it again once its holder is gone", again is not None)
    again.close()
    os.umask(0o077)
    os.remove(strict_path)
    narrow = fs.try_lock(strict_path, strict=True, mode=0o644)
    check("strict's mode is 0644 & umask, not a fixed chmod: 0o077 leaves 0600",
          narrow is not None and stat.S_IMODE(os.stat(strict_path).st_mode) == 0o600)
    narrow.close()
    os.umask(0o002)
    plain_path = os.path.join(SCRATCH, "plain.lock")
    plain = fs.try_lock(plain_path)
    check("a caller with no arguments still makes its file the append open's 0666 & umask (0664 here)",
          plain is not None and stat.S_IMODE(os.stat(plain_path).st_mode) == 0o664)
    plain.close()
finally:
    os.umask(old_umask)

def open_fds_of(path):
    out = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink("/proc/self/fd/" + fd) == path:
                out.append(fd)
        except OSError:
            pass
    return out

real_flock, seen = fcntl.flock, []


def interrupted_flock(fd, operation):
    if len(seen) == 0:
        seen.append(fd)
        raise InterruptedError(errno.EINTR, "interrupted")             # a signal at the flock, not a refused lock
    return real_flock(fd, operation)


def no_locks_flock(fd, operation):
    seen.append(fd)
    raise OSError(errno.ENOLCK, "no locks available")                   # the kernel cannot grant any lock at all


def with_flock(flock, body):
    fcntl.flock = flock
    try:
        return body()
    finally:
        fcntl.flock = real_flock


def strict_call():
    return fs.try_lock(strict_path, strict=True, mode=0o644)


answer = with_flock(interrupted_flock, strict_call)
check("strict answers None for a flock a signal interrupted", answer is None)
check("a failed flock closes its handle: no descriptor to the lock file is left", open_fds_of(strict_path) == [])

seen.clear()
raised_errno = None
try:
    with_flock(no_locks_flock, strict_call)
except OSError as exc:
    raised_errno = exc.errno
check("strict propagates a flock error that is not contention, with its own errno",
      raised_errno == errno.ENOLCK, raised_errno)
check("a refused flock leaves no descriptor to the lock file", open_fds_of(strict_path) == [])

real_open = os.open


def no_space(path, flags, mode=0o777, **kw):
    if str(path).endswith("broken.lock"):
        raise OSError(errno.ENOSPC, "No space left on device")
    if str(path).endswith("denied.lock"):
        raise OSError(errno.EACCES, "Permission denied")
    return real_open(path, flags, mode, **kw)


os.open = no_space
try:
    broken = {}
    for name, want in (("broken.lock", errno.ENOSPC), ("denied.lock", errno.EACCES)):
        try:
            fs.try_lock(os.path.join(SCRATCH, name), strict=True, mode=0o644)
            broken[name] = None
        except OSError as exc:
            broken[name] = exc.errno
    check("strict propagates the open's own error - ENOSPC and EACCES alike, immediately",
          broken == {"broken.lock": errno.ENOSPC, "denied.lock": errno.EACCES}, broken)
    lenient_path = os.path.join(SCRATCH, "broken.lock")
    real_builtin, had_open, saved_open = open, hasattr(fs, "open"), getattr(fs, "open", None)

    def no_space_builtin(path, *a, **kw):
        if str(path).endswith("broken.lock"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_builtin(path, *a, **kw)

    fs.open = no_space_builtin
    try:
        lenient = fs.try_lock(lenient_path)
        check("a caller with no arguments still answers None for a file it cannot open", lenient is None)
    finally:
        if had_open:
            fs.open = saved_open
        else:
            del fs.open
finally:
    os.open = real_open


print("7. a refusal at the wrap of the descriptor the open made leaks no descriptor")
wrap_lock = os.path.join(SCRATCH, "wrap.lock")
WRAP_LEAK_CHECK = r'''
import os, sys
libdir, path = sys.argv[1], sys.argv[2]
sys.path.insert(0, libdir)
import filestore as fs
wrap_refused, error = [], None

def hook(event, args):
    if event == "open" and args and isinstance(args[0], int) and args[0] >= 0:
        try:
            if os.readlink("/proc/self/fd/%d" % args[0]) == path:   # the very descriptor this lock file is made with
                wrap_refused.append(True)
                raise RuntimeError("audit: this descriptor may not be wrapped")
        except OSError:
            pass

sys.addaudithook(hook)
try:
    handle = fs.try_lock(path, strict=True, mode=0o644)
    if handle is not None:
        handle.close()
except BaseException as exc:
    error = "%s: %s" % (type(exc).__name__, str(exc)[:80])
leaked = []
for fd in os.listdir("/proc/self/fd"):
    try:
        if os.readlink("/proc/self/fd/" + fd) == path:
            leaked.append(fd)
    except OSError:
        pass
import json
print("REPORT " + json.dumps({"wrap_refused": bool(wrap_refused), "error": error, "leaked": leaked}))
'''
child = subprocess.run([sys.executable, "-c", WRAP_LEAK_CHECK, os.path.dirname(os.path.abspath(fs.__file__)), wrap_lock],
                       capture_output=True, text=True)
report = {}
for line in child.stdout.splitlines():
    if line.startswith("REPORT "):
        try:
            report = json.loads(line[len("REPORT "):])
        except ValueError:
            pass
check("the probe ran and reported (not a silently passing test)",
      "wrap_refused" in report and "leaked" in report, (child.returncode, child.stdout, child.stderr))
check("no descriptor to the lock file is left behind: the open owned it to the last failure",
      report.get("leaked") == [], (child.stdout, child.stderr))


print("\nFAILED: %d" % len(failed) if failed else "\nall ok")
sys.exit(1 if failed else 0)
