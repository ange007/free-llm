# -*- coding: utf-8 -*-
"""install.sh installs LiteLLM from the core's own pin and lock, migrates through `migrate deploy`, and switches the proxy's own migration off.

Plain assertions, offline, nothing installed: `python3 tests/install-pins.py`.

  1. release.toml pins litellm exactly, names a lock that exists, and the lock is a lock (every line name==version with a sha256) of the pinned version
  2. `lib/pins.py uv-args` gives the spec, each --with, --python and --with-requirements with the lock's absolute path; `version` gives the pin's version
  3. `pins.py diff` is silent when a freeze equals the lock, and names a missing, an extra and a different package
  4. no file of the repository runs `prisma db push` or passes --accept-data-loss (comments that say why not are fine), and install.sh runs `migrate deploy`
  5. the env step: `envfile.py set` twice on a .env holding two secrets leaves one DISABLE_SCHEMA_UPDATE=true, the secrets byte-equal, mode 0600, and prints no secret;
     on a missing .env it creates one with mode 0600
  6. install.sh writes the switch through envfile.py, never by printf >>
"""
import os
import re
import stat
import subprocess
import sys
import tempfile

if sys.version_info < (3, 11):
    # lib/pins.py reads release.toml with tomllib (3.11+); release.toml pins 3.12.
    print("skip: install-pins needs Python 3.11+ (release.toml pins 3.12); this is %d.%d"
          % sys.version_info[:2])
    sys.exit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
PINS = os.path.join(ROOT, "lib", "pins.py")
ENVFILE = os.path.join(ROOT, "lib", "envfile.py")
failed = []


def check(name, ok, detail=""):
    print(("ok:   " if ok else "FAIL: ") + name + ("" if ok else "  " + detail))
    if not ok:
        failed.append(name)


def run(*args, stdin=""):
    env = dict(os.environ, FREE_LLM_LIB=os.path.join(ROOT, "lib"))
    done = subprocess.run([sys.executable, *args], input=stdin, capture_output=True, text=True, env=env)
    return done.returncode, done.stdout, done.stderr


sys.path.insert(0, os.path.join(ROOT, "lib"))
import pins  # noqa: E402

# 1
release = os.path.join(ROOT, "release.toml")
table = pins.pin(release, "litellm")
version = re.search(r"==([0-9][^\s,;\]]*)", table["spec"])
check("the pin is an exact version", bool(version), table["spec"])
lock = pins.lock_path(release, table)
check("the lock exists", os.path.isfile(lock), lock)
parsed = pins.parse_lock(open(lock, encoding="utf-8").read())
check("the lock holds the pinned litellm", parsed.get("litellm", ("",))[0] == (version.group(1) if version else None), str(parsed.get("litellm")))
check("every `with` package is in the lock", all(pins.canon(re.split(r"[\[=<>]", w)[0]) in parsed for w in table.get("with") or []))

# 2
code, out, _ = run(PINS, "uv-args", release, "litellm")
lines = out.splitlines()
check("uv-args starts with the spec", code == 0 and lines[:1] == [table["spec"]], out)
for item in table.get("with") or []:
    check("uv-args passes --with " + item, "--with" in lines and item in lines)
check("uv-args passes the python", "--python" in lines and table["python"] in lines)
check("uv-args passes the lock by absolute path", lines[-2:] == ["--with-requirements", lock] and os.path.isabs(lock), out)
check("version prints the pin's version", run(PINS, "version", release, "litellm")[1].strip() == version.group(1))
check("check-lock accepts the lock", run(PINS, "check-lock", lock)[0] == 0)

# 3
freeze = "\n".join("%s==%s" % (name, ver) for name, (ver, _hashes) in parsed.items()) + "\n"
code, out, _ = run(PINS, "diff", lock, stdin=freeze)
check("diff is silent when the freeze equals the lock", code == 0 and not out.strip(), out[:200])
names = sorted(parsed)
changed = freeze.replace("%s==%s\n" % (names[0], parsed[names[0]][0]), "%s==9.9.9\n" % names[0])
changed = changed.replace("%s==%s\n" % (names[1], parsed[names[1]][0]), "") + "extra-package==1.0\n"
code, out, _ = run(PINS, "diff", lock, stdin=changed)
check("diff names a different, a missing and an extra package", code == 1 and names[0] in out and names[1] in out and "extra-package" in out, out)
with tempfile.TemporaryDirectory() as tmp:
    notlock = os.path.join(tmp, "x.lock")
    open(notlock, "w").write("requests>=2\n")
    check("check-lock refuses a line with no exact version and no hash", run(PINS, "check-lock", notlock)[0] == 1)

# 4
bad = []
for base, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d not in (".git", ".claude", "docs", "measurements")]
    for name in files:
        path = os.path.join(base, name)
        if path == os.path.abspath(__file__):
            continue
        try:
            text = open(path, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if (re.search(r"prisma[\"']?\s+db\s+push|--accept-data-loss", line)) and not line.lstrip().startswith(("#", "//", "*")):
                bad.append("%s:%d" % (os.path.relpath(path, ROOT), number))
check("nothing runs `prisma db push` or --accept-data-loss", not bad, ", ".join(bad))
install = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
check("install.sh runs migrate deploy", re.search(r'"\$LITELLM_BIN/prisma" migrate deploy', install) is not None)

# 5
SECRETS = {"LITELLM_MASTER_KEY": "sk-" "secret-one-0123456789", "NVIDIA_NIM_API_KEY": "nvapi-" "secret-two-abcdef"}
with tempfile.TemporaryDirectory() as tmp:
    env_path = os.path.join(tmp, ".env")
    original = "".join('%s="%s"\n' % item for item in SECRETS.items())
    with open(os.open(env_path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
        fh.write(original)
    outputs = ""
    after = []
    for _ in range(2):
        code, out, err = run(ENVFILE, "set", env_path, "DISABLE_SCHEMA_UPDATE", "true")
        outputs += out + err
        after.append(open(env_path, encoding="utf-8").read())
        check("env step run %d succeeded" % len(after), code == 0, err[:120])
    check("a second run changes no byte", after[0] == after[1])
    check("one assignment", len(re.findall(r"^DISABLE_SCHEMA_UPDATE=", after[1], re.M)) == 1)
    check("the secrets are byte-equal", after[1].startswith(original))
    check("mode 0600", stat.S_IMODE(os.stat(env_path).st_mode) == 0o600, oct(os.stat(env_path).st_mode))
    check("no secret on stdout or stderr", not any(value in outputs for value in SECRETS.values()))
    fresh = os.path.join(tmp, "fresh.env")
    code, _, err = run(ENVFILE, "set", fresh, "DISABLE_SCHEMA_UPDATE", "true")
    check("a missing .env is created with the switch at 0600", code == 0 and open(fresh).read().strip() == "DISABLE_SCHEMA_UPDATE=true"
          and stat.S_IMODE(os.stat(fresh).st_mode) == 0o600, err[:120])

# 6
check("install.sh sets the switch through envfile.py", re.search(r'envfile\.py" set "\$ETC/\.env" DISABLE_SCHEMA_UPDATE true', install) is not None)
check("install.sh never appends it with printf", not re.search(r"printf[^\n]*DISABLE_SCHEMA_UPDATE", install))

# 7: a fresh install gets the local LiteLLM fixes, from the tree's own copy, after the locked install and before anything uses LiteLLM
fix_at = install.find('litellm/litellm-local-fixes" --tool-dir "$(uv tool dir)/litellm"')
check("install.sh applies litellm-local-fixes to the tool environment it just installed", fix_at > 0)
check("... after the lock's hashes and the environment check, before litellm is used",
      install.find("--require-hashes") < install.find('diff "$LOCK"') < fix_at < install.find("litellm is still not on the path"))
check("... and a refusal stops the install", re.search(r"litellm-local-fixes[^\n]*\\\n\s*\|\| die ", install) is not None)
manifest = open(os.path.join(ROOT, "install", "manifest.tsv"), encoding="utf-8").read()
check("litellm-local-fixes is a manifest row, so it is laid for the update tool's `--post-install` too",
      re.search(r"^litellm/litellm-local-fixes\t\{prefix\}/bin/litellm-local-fixes\t755\ttool", manifest, re.M) is not None)
check("the tool and the install agree on the environment: the default of the tool is `uv tool dir`'s litellm",
      "/.local/share/uv/tools/litellm" in open(os.path.join(ROOT, "litellm", "litellm-local-fixes"), encoding="utf-8").read())

print("\n%s" % ("all passed" if not failed else "FAILED: %d" % len(failed)))
sys.exit(1 if failed else 0)
