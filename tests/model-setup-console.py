# -*- coding: utf-8 -*-
"""`model-setup` is how a core-only host (no panel) adds providers: its flags, its plain-prompt mode and its write must do what they say.

Offline, plain assertions, a scratch directory and fake keys only: `python3 tests/model-setup-console.py`. The tool is run as a subprocess for
what a script sees (exit code, stdout, stderr, the files), and loaded in-process where the network boundary (`urllib.request.urlopen`, the
ollama listing) has to be replaced.
"""
import atexit
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
LITELLM = os.path.join(ROOT, "litellm")
TOOL = os.path.join(LITELLM, "model-setup")
SCRATCH = tempfile.mkdtemp(prefix="tmp-model-setup-console-")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
sys.path[:0] = [os.path.join(ROOT, "lib"), LITELLM]

ENV = dict(os.environ,
           PROVIDER_REGISTRY=os.path.join(LITELLM, "providers-registry.json"),
           PROVIDER_REGISTRY_LOCAL=os.path.join(SCRATCH, "registry.local.json"),
           FREE_LLM_LIB=os.path.join(ROOT, "lib"),
           LITELLM_POLICY=os.path.join(SCRATCH, "providers.yaml"),
           LITELLM_ENV=os.path.join(SCRATCH, ".env"),
           QUOTA_REPLAN_LOCK=os.path.join(SCRATCH, "quota-replan.lock"),
           LITELLM_PLAN_LOCK=os.path.join(SCRATCH, "model-plan.lock"), LITELLM_PLAN_LOCK_WAIT="5",
           FREE_LLM_ETC=SCRATCH)
os.environ.update({k: ENV[k] for k in ENV if k.startswith(("LITELLM_", "PROVIDER_", "QUOTA_", "FREE_LLM"))})
POLICY, ENVFILE = ENV["LITELLM_POLICY"], ENV["LITELLM_ENV"]

import yaml                                                  # noqa: E402

failed = []
SECRET = "sk-fake-SECRETVALUE-0123456789"


def check(claim, ok, detail=""):
    print("  %-120s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:600] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def load_tool():
    loader = importlib.machinery.SourceFileLoader("model_setup_under_test", TOOL)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


setup = load_tool()
FREE = [n for n, v in setup.SERVICES.items() if v[1]]          # services that take a key
PRICED = list(setup.PAID)
LOCAL = [n for n in setup.SERVICES if not setup.SERVICES[n][1]]
if len(FREE) < 3 or not PRICED:
    sys.exit("the registry offers too few key-taking services for this test: %s %s" % (FREE, PRICED))
A, B = [n for n in FREE if n not in PRICED][:2]
P = PRICED[0]
VAR = {n: v[1] for n, v in setup.SERVICES.items()}


def seed(policy=None, env_text=None):
    """A clean policy and env file in the scratch directory (None leaves the file absent)."""
    for path, text in ((POLICY, None if policy is None else yaml.safe_dump(policy)), (ENVFILE, env_text)):
        if os.path.exists(path):
            os.remove(path)
        if text is not None:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)


def snapshot():
    return tuple(open(p, "rb").read() if os.path.exists(p) else None for p in (POLICY, ENVFILE))


def policy():
    if not os.path.exists(POLICY):
        return {}
    with open(POLICY, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def env_value(var):
    import envfile
    return envfile.get(ENVFILE, var)


def run(*args, stdin=""):
    done = subprocess.run([sys.executable, TOOL] + list(args), input=stdin, capture_output=True, text=True, env=ENV, timeout=120)
    return done.returncode, done.stdout, done.stderr


OWNER_KEYS = {"deny": [{"model": "acme/bad-model", "reason": "refuses tool calls"}], "agent_unfit": ["acme/slow"],
              "request_tokens": {"plan": 9000}, "paused": {"acme": "owner holiday"}}


def owner_policy(**more):
    return dict({"enabled": [B], "paid": {}, "min_context": 30000, "local_models": [], "local_floor": None}, **OWNER_KEYS, **more)


print("1. flags: --add, --remove, the paid switch")
seed(owner_policy(), "")
code, out, err = run("--add", A, "--key-stdin", "--no-check", stdin=SECRET + "\n")
check("--add with --key-stdin exits 0, enables the service and stores its key", code == 0 and A in policy()["enabled"] and env_value(VAR[A]) == SECRET, (code, err))
check("the key value appears in neither stdout nor stderr", code == 0 and SECRET not in out + err, (out, err))
check("--add keeps the services that were already enabled", A in policy()["enabled"] and B in policy()["enabled"])
check("--add keeps the owner's other policy keys (deny with its reason survives)", A in policy()["enabled"] and all(policy().get(k) == v for k, v in OWNER_KEYS.items()), policy())

seed(owner_policy(), "")
code, out, err = run("--add", A, "--no-check")
check("--add without a key enables the service and warns `no key` on stderr", code == 0 and A in policy()["enabled"] and "no key" in err.lower(), (code, err))

seed(owner_policy(enabled=[A, B], paid={P: True}), "")
code, out, err = run("--remove", A, "--no-check")
check("--remove disables only that service", code == 0 and policy()["enabled"] == [B], (code, err, policy()))
check("--remove keeps the owner's other policy keys (deny with its reason survives)", A not in policy()["enabled"] and all(policy().get(k) == v for k, v in OWNER_KEYS.items()), policy())
seed(owner_policy(enabled=[P, B], paid={P: True}), "")
run("--remove", P, "--no-check")
check("--remove of an account also turns its paid switch off", policy()["paid"].get(P) is False and P not in policy()["enabled"], policy())

seed(owner_policy(), "")
run("--add", P, "--no-check")
check("--add of a priced-capable account leaves paid off", not policy().get("paid", {}).get(P) and P in policy()["enabled"], policy())
code, out, err = run("--allow-paid", P, "--no-check")
check("--allow-paid turns paid on for that account", code == 0 and policy()["paid"][P] is True, (code, err))
run("--deny-paid", P, "--no-check")
check("--deny-paid turns it off again", policy().get("paid", {}).get(P) is False, policy())

print("2. refusals: exit 2, a message on stderr, nothing written")
REFUSALS = {
    "an unknown service name": ["--add", "no-such-service", "--no-check"],
    "an unknown name among known ones": ["--add", A, "no-such-service", "--no-check"],
    "--remove of an unknown name": ["--remove", "no-such-service"],
    "--allow-paid of a name that is not priced-capable": ["--allow-paid", A],
    "--key-stdin with two names": ["--add", A, B, "--key-stdin", "--no-check"],
    "--key-stdin without --add": ["--key-stdin"],
    "the same name added and removed": ["--add", A, "--remove", A, "--no-check"],
    "a floor outside the local list": ["--local-models", "m1,m2", "--floor", "m3"],
    "a key on the command line": ["--add", A, "--key", SECRET],
}
for claim, args in REFUSALS.items():
    seed(owner_policy(), "KEEP=1\n")
    before = snapshot()
    code, out, err = run(*args, stdin=SECRET + "\n")
    check("%s exits 2 with a message on stderr and leaves policy and .env byte-identical" % claim,
          code == 2 and err.strip() and snapshot() == before, (code, err[-200:]))
seed(None, None)
run("--add", "no-such-service")
check("a refusal does not create the policy or the .env", snapshot() == (None, None))

print("3. --local-models and --floor")
seed(owner_policy(), "")
code, out, err = run("--local-models", "m1:1b,m2:7b", "--floor", "m1:1b", "--no-check")
check("--local-models with --floor writes the list and the floor", code == 0 and policy()["local_models"] == ["m1:1b", "m2:7b"] and policy()["local_floor"] == "m1:1b", (code, err))

print("4. --list")
seed(owner_policy(enabled=[A]), "%s=%s\n" % (VAR[A], SECRET))
code, out, err = run("--list")
rows = {line.split()[0]: line for line in out.splitlines() if line.split()}
check("--list shows every service the wizard knows with enabled and key present, and never a key value",
      code == 0 and SECRET not in out + err and all(n in rows for n in setup.SERVICES), out)
check("--list marks the enabled service with a key as enabled yes and key yes", rows.get(A, "").split()[-2:] == ["yes", "yes"], rows.get(A))
check("--list marks a service without a key as key no", rows.get(B, "x").split()[-1] == "no", rows.get(B))

print("5. the check of a changed service (the network call is the boundary)")


def in_process(argv, stdin_text, urlopen):
    tool = load_tool()
    tool.urllib.request.urlopen = urlopen
    old_stdin, sys.stdin = sys.stdin, io.StringIO(stdin_text)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(argv)
    except Exception as error:                               # noqa: BLE001 - a tool that cannot run these flags fails the check, not the file
        code = -1
        err.write(repr(error))
    finally:
        sys.stdin = old_stdin
    return code, out.getvalue(), err.getvalue()


class Answer:
    def __init__(self, data=b"{}"):
        self.data = data

    def read(self, n=-1):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def refused(req, timeout=0):
    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)


seed(owner_policy(), "")
code, out, err = in_process(["--add", A, "--key-stdin"], SECRET + "\n", refused)
check("a key the provider refuses is reported FAIL, the exit stays 0 and the service is still enabled", code == 0 and "FAIL" in out and A in policy()["enabled"], (code, out, err))
check("the report does not print the key", SECRET not in out + err)
seed(owner_policy(), "")
code, out, err = in_process(["--add", A, "--key-stdin"], SECRET + "\n", lambda req, timeout=0: Answer())
check("a key the provider accepts is reported ok", code == 0 and "FAIL" not in out and " ok" in out, (code, out, err))
seed(owner_policy(), "")
asked = []
in_process(["--add", A, "--key-stdin", "--no-check"], SECRET + "\n", lambda req, timeout=0: asked.append(req) or Answer())
check("--no-check makes no network call", asked == [], asked)

seed(owner_policy(), "")
odd = os.path.join(SCRATCH, "env dir $(touch pwned) 'q'")
os.makedirs(odd)
seen = []
old_env, os.environ["LITELLM_ENV"] = os.environ["LITELLM_ENV"], os.path.join(odd, ".env")
try:
    with open(os.environ["LITELLM_ENV"], "w", encoding="utf-8") as handle:
        handle.write("%s=%s\n" % (VAR[A], SECRET))
    code, out, err = in_process(["--plain"], "\n".join([str(list(setup.SERVICES).index(A) + 1)] + ["n"] * len(PRICED)) + "\n",
                                lambda req, timeout=0: seen.append(req.get_header("Authorization")) or Answer())
finally:
    os.environ["LITELLM_ENV"] = old_env
check("the wizard reads the stored key for its check from an env path with spaces, quotes and `$(...)`, without a shell", seen == ["Bearer " + SECRET], (seen, out[-200:], err))
check("a shell metacharacter in the env path runs nothing", not os.path.exists("pwned") and not os.path.exists(os.path.join(odd, "pwned")))

print("6. plain-prompt mode")
seed(None, "")
code, out, err = run("--add", A, "--key-stdin", "--no-check", stdin=SECRET + "\n")
by_flags = (policy(), env_value(VAR[A]))
seed(None, "")
choice = str(list(setup.SERVICES).index(A) + 1)
answers = "\n".join([choice, SECRET] + ["n"] * len(PRICED)) + "\n"
code, out, err = run("--plain", "--no-check", stdin=answers)
check("--plain with the answers piped gives the same policy and key as the equivalent flags", code == 0 and (policy(), env_value(VAR[A])) == by_flags, (code, out[-300:], err))
check("--plain does not echo the key", SECRET not in out + err)

seed(owner_policy(enabled=[A, B]), "")
code, out, err = run("--plain", "--no-check", stdin="\n" * 20)
check("--plain with Enter everywhere keeps the current set and the owner's other keys",
      code == 0 and sorted(policy()["enabled"]) == sorted([A, B]) and policy()["deny"] == OWNER_KEYS["deny"], (code, out[-300:], err))


def plain_with_local(answer_lines):
    tool = load_tool()
    tool.ollama_models = lambda: ["m1:1b", "m2:7b", "m3:14b"]
    old_stdin, sys.stdin = sys.stdin, io.StringIO("\n".join(answer_lines) + "\n")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return tool.main(["--plain", "--no-check"])
    except Exception as error:                               # noqa: BLE001
        return repr(error)
    finally:
        sys.stdin = old_stdin


if LOCAL:
    seed(owner_policy(enabled=[B]), "")
    ollama_at = str(list(setup.SERVICES).index(LOCAL[0]) + 1)
    # services, one `n` per priced account, the local models (2 and 3), the floor (the 2nd of those)
    code = plain_with_local([ollama_at] + ["n"] * len(PRICED) + ["2,3", "2"])
    check("--plain asks the local models and the floor: the numbers chosen land in the policy",
          code == 0 and policy()["local_models"] == ["m2:7b", "m3:14b"] and policy()["local_floor"] == "m3:14b", (code, policy()))

print("7. the wizard's write keeps what it does not own")
seed(owner_policy(enabled=[B], capacity={"acme": 7}, lanes={"fast": ["x"]}), "")
setup = load_tool()
setup.write_policy({A}, {P: False}, [], None, setup.read_policy())
doc = policy()
check("a re-run keeps every other top-level key (deny, paused, agent_unfit, request_tokens, lanes) and the capacity it did not own",
      all(doc.get(k) == v for k, v in OWNER_KEYS.items()) and doc.get("lanes") == {"fast": ["x"]} and doc["capacity"].get("acme") == 7, doc)
check("a re-run still writes the keys it owns: enabled and paid", A in doc["enabled"] and doc["paid"] == {P: False}, doc)

if failed:
    print("\n%d FAILED" % len(failed))
    for claim in failed:
        print("  " + claim)
    sys.exit(1)
print("\nall ok")
