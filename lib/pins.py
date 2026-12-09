"""Reads the third-party pins of `release.toml` for install.sh (and anything else that installs from them).

    pins.py uv-args RELEASE.toml COMPONENT   the arguments of `uv tool install`, one per line: the spec, `--with X`..., `--python V`,
                                             `--with-requirements LOCK` (the lock beside the manifest, an absolute path)
    pins.py lock RELEASE.toml COMPONENT      the lock file's absolute path
    pins.py version RELEASE.toml COMPONENT   the exact version the spec pins ("" when it pins none)
    pins.py check-lock LOCK                  exit 1 unless every line is `name==version` with a sha256 (then it is a lock)
    pins.py diff LOCK < freeze               what `uv pip freeze` (stdin) differs in from the lock, one line each; exit 1 when it does

Standard library only (tomllib: Python 3.11+). It reads no environment file and prints no secret.
"""
import os
import re
import sys

LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)((?:\s+--hash=sha256:[0-9a-f]{64})*)\s*$")


def canon(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def pin(path, component):
    import tomllib
    with open(path, "rb") as fh:
        table = (tomllib.load(fh).get("third_party") or {}).get(component)
    if not table:
        raise SystemExit("no [third_party.%s] in %s" % (component, path))
    return table


def lock_path(path, table):
    return os.path.join(os.path.dirname(os.path.abspath(path)), table["lock"]) if table.get("lock") else ""


def parse_lock(text):
    """{canon name: (version, [sha256])}; a line that is not `name==version --hash=...` is refused."""
    out = {}
    for raw in re.sub(r"\\\s*\n", " ", text).splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        found = LINE.match(line)
        if not found or not found.group(3):
            raise ValueError("not a lock line (name==version --hash=sha256:...): %s" % line[:100])
        out[canon(found.group(1))] = (found.group(2), re.findall(r"sha256:([0-9a-f]{64})", found.group(3)))
    return out


def diff(lock, freeze_text):
    """Where an environment differs from its lock; empty when they agree."""
    env = {}
    for line in freeze_text.splitlines():
        found = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)$", line.strip())
        if line.strip():
            env[canon(found.group(1)) if found else line.strip()] = found.group(2) if found else ""
    out = []
    for name in sorted(set(lock) | set(env)):
        if name not in env:
            out.append("%s==%s is in the lock, not in the environment" % (name, lock[name][0]))
        elif name not in lock:
            out.append("%s is in the environment, not in the lock" % name)
        elif env[name] != lock[name][0]:
            out.append("%s: environment %s, lock %s" % (name, env[name], lock[name][0]))
    return out


def main(argv):
    if len(argv) == 3 and argv[1] in ("check-lock", "diff"):
        try:
            lock = parse_lock(open(argv[2], encoding="utf-8").read())
        except (OSError, ValueError) as error:
            print(error)
            return 1
        problems = diff(lock, sys.stdin.read()) if argv[1] == "diff" else []
        if problems:
            print("\n".join(problems))
        return 1 if problems else 0
    if len(argv) == 4 and argv[1] in ("uv-args", "lock", "version"):
        table = pin(argv[2], argv[3])
        if argv[1] == "lock":
            print(lock_path(argv[2], table))
        elif argv[1] == "version":
            found = re.search(r"==\s*([0-9][^\s,;\]]*)", str(table.get("spec") or ""))
            print(found.group(1) if found else "")
        else:
            args = [table["spec"]]
            for item in table.get("with") or []:
                args += ["--with", item]
            if table.get("python"):
                args += ["--python", table["python"]]
            if table.get("lock"):
                args += ["--with-requirements", lock_path(argv[2], table)]
            print("\n".join(args))
        return 0
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
