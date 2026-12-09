#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tell the consumer of the gateway something - through a hook the consumer names, never by itself. Stdlib only; core-bound.

The core does not notify (docs/contract.md section 5): every deployment has its own opinion about messengers. A
tool that has something to say calls

    notify.notify(text, source, urgent=False)

and this module does one of two things.

  hook      `FREE_LLM_NOTIFY` (environment, else hooks.env - see `env.py`) names an executable. It is run as

                $FREE_LLM_NOTIFY --quiet --source SOURCE [--urgent] [--severity S] [--kind K] [--category C] [--markdown]
                                 [--no-hold] TEXT

            which is the command line of a typical notify command. A hook may ignore an option it
            does not know. It must exit 0 when it kept the notice.
  no hook   the notice is appended, as one JSON line, to `FREE_LLM_NOTICES` (default
            /var/lib/free-llm/notices.jsonl), or - when that cannot be written - to stderr, which a systemd unit
            sends to the journal. Nothing leaves the host. A silent core is the contract, not a fault.

A hook that is named but missing, not executable, slow or failing does not lose the notice: it is recorded the
way a no-hook notice is, with the reason in `hook_error`. `notify()` never raises and returns True when the
notice went somewhere (the hook kept it, or the local record did).

As a command (a quick delivery check on a host):

    python3 /usr/local/lib/free-llm/notify.py --source core-test "hook test"

Exit 0 when delivered, 1 when it was not.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import env  # noqa: E402  (the settings reader that sits beside this file)

DEFAULT_NOTICES = "/var/lib/free-llm/notices.jsonl"
HOOK_TIMEOUT = 60                      # seconds; a notify hook may talk to a chat service


def hook_state():
    """(path, why): the executable FREE_LLM_NOTIFY names, or None with the reason it cannot be used.
    why is "" when no hook is named at all (that is a choice, not a fault)."""
    named = (env.setting("FREE_LLM_NOTIFY", "") or "").strip()
    if not named:
        return None, ""
    path = named if os.sep in named else (shutil.which(named) or named)
    if not os.path.isfile(path):
        return None, "FREE_LLM_NOTIFY names %s, which does not exist" % named
    if not os.access(path, os.X_OK):
        return None, "FREE_LLM_NOTIFY names %s, which is not executable" % named
    return path, ""


def _argv(hook, text, source, urgent, severity, kind, markdown, no_hold, category=None):
    argv = [hook, "--quiet", "--source", str(source)]
    if urgent:
        argv.append("--urgent")
    if severity:
        argv += ["--severity", str(severity)]
    if kind:
        argv += ["--kind", str(kind)]
    if category:
        argv += ["--category", str(category)]
    if markdown:
        argv.append("--markdown")
    if no_hold:
        argv.append("--no-hold")
    argv.append(str(text))
    return argv


def _record(row):
    """Append `row` to the notices file; stderr when that fails. True when either took it."""
    line = json.dumps(row, ensure_ascii=False, sort_keys=True)
    path = env.setting("FREE_LLM_NOTICES", DEFAULT_NOTICES)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # One O_APPEND write of one line: atomic on a local file, so two tools never tear each other's line and
        # nothing is read back and rewritten (the hazard the persisted-writes ratchet guards against).
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except OSError:
        pass
    try:
        sys.stderr.write("free-llm notice: %s\n" % line)
        sys.stderr.flush()
        return True
    except (OSError, ValueError):
        return False


def notify(text, source, urgent=False, severity=None, kind=None, markdown=False, no_hold=False, category=None):
    hook, why = hook_state()
    if hook:
        try:
            done = subprocess.run(_argv(hook, text, source, urgent, severity, kind, markdown, no_hold, category),
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=HOOK_TIMEOUT)
            if done.returncode == 0:
                return True
            why = "%s exited %d" % (hook, done.returncode)
        except (OSError, subprocess.SubprocessError) as e:
            why = "%s failed: %s" % (hook, str(e)[:120])
    row = {"v": 1, "at": int(time.time()), "source": str(source), "urgent": bool(urgent), "text": str(text)}
    if severity:
        row["severity"] = str(severity)
    if kind:
        row["kind"] = str(kind)
    if category:
        row["category"] = str(category)
    if why:
        row["hook_error"] = why
    return _record(row)


def main(argv=None):
    p = argparse.ArgumentParser(description="send one notice through FREE_LLM_NOTIFY, or record it locally")
    p.add_argument("--source", required=True)
    p.add_argument("--urgent", action="store_true")
    p.add_argument("--severity")
    p.add_argument("--kind")
    p.add_argument("--category", "--event")
    p.add_argument("--markdown", action="store_true")
    p.add_argument("--no-hold", action="store_true")
    p.add_argument("--quiet", action="store_true", help="accepted so a notify-hook command line works unchanged")
    p.add_argument("text", nargs="+")
    a = p.parse_args(argv)
    ok = notify(" ".join(a.text), a.source, urgent=a.urgent, severity=a.severity, kind=a.kind,
                markdown=a.markdown, no_hold=a.no_hold, category=a.category)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
