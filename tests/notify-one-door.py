# -*- coding: utf-8 -*-
"""The core never notifies by itself: every notice leaves through `lib/notify.py` (AGENTS.md rule 4, docs/contract.md section 5).

Measured 2026-11-21: `model-repair` and `model-autoroute` each carried a private `notify()` that POSTed to an `ntfy` URL read from
`/etc/model-autoroute.conf` with `urllib.request.urlopen`. The file does not exist on the gateway (so the branch never sent anything) and
the hook `FREE_LLM_NOTIFY` is set there, so the second door was dead code that would have bypassed the consumer's own channel the day
someone created the file.

Plain assertions, no pytest, no network: `python3 tests/notify-one-door.py`. It parses every Python script under `litellm/` and `lib/`
(except `lib/notify.py`, the one door) and fails on
  1. a string or a name that is a messenger's setting or host (ntfy, the Telegram / Slack / Discord webhook hosts, a Telegram bot call);
  2. a function that is named like a notice (notify, alert, announce, tell, ...) and calls `urlopen`, `requests`, `http.client` or `smtplib`
     in its own body.
A seeded bad file proves that the scan sees both.
"""
import ast
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
DOOR = os.path.join("lib", "notify.py")

MESSENGER = re.compile(r"ntfy|api\.telegram\.org|hooks\.slack\.com|discord(?:app)?\.com/api/webhooks|/sendMessage\b|api\.pushover\.net|gotify",
                       re.IGNORECASE)
NOTICE_NAME = re.compile(r"(^|_)(notify|notif\w*|alert|announce|tell|warn_human)($|_)", re.IGNORECASE)
SENDERS = {"urlopen", "urlretrieve", "smtplib", "SMTP", "HTTPConnection", "HTTPSConnection"}
SENDER_MODULES = {"requests", "httpx", "smtplib"}


def python_files(root):
    for folder in ("litellm", "lib"):
        for base, dirs, names in os.walk(os.path.join(root, folder)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "fixtures")]
            for name in names:
                path = os.path.join(base, name)
                if os.path.relpath(path, root) == DOOR:
                    continue
                try:
                    with open(path, encoding="utf-8") as handle:
                        text = handle.read()
                except (OSError, UnicodeError):
                    continue
                first = text.split("\n", 1)[0]
                if name.endswith(".py") or ("python" in first and first.startswith("#!")):
                    yield path, text


def docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
                found.add(id(body[0].value))
    return found


def calls_a_sender(function):
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Attribute):
                root = target
                while isinstance(root, ast.Attribute):
                    root = root.value
                if target.attr in SENDERS or (isinstance(root, ast.Name) and root.id in SENDER_MODULES):
                    return True
            elif isinstance(target, ast.Name) and target.id in SENDERS:
                return True
    return False


def findings(root):
    out = []
    for path, text in python_files(root):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        shown = os.path.relpath(path, root)
        skip = docstrings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip and MESSENGER.search(node.value):
                out.append("%s:%d a messenger in a string: %r" % (shown, node.lineno, node.value[:60]))
            elif isinstance(node, ast.Name) and MESSENGER.search(node.id):
                out.append("%s:%d a messenger in a name: %s" % (shown, node.lineno, node.id))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and NOTICE_NAME.search(node.name) and calls_a_sender(node):
                out.append("%s:%d `%s` sends over the network itself instead of through lib/notify.py" % (shown, node.lineno, node.name))
    return sorted(set(out))


failed = []


def check(claim, ok, detail=""):
    print("  %-100s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


# the scan sees what it is meant to see, on a seeded tree
with tempfile.TemporaryDirectory(prefix="tmp-notify-one-door-") as seed:
    os.makedirs(os.path.join(seed, "litellm"))
    os.makedirs(os.path.join(seed, "lib"))
    with open(os.path.join(seed, "litellm", "model-bad"), "w", encoding="utf-8") as handle:
        handle.write("#!/usr/bin/env python3\nimport urllib.request\n\n\ndef notify(title, body):\n"
                     "    url = settings().get('ntfy')\n    urllib.request.urlopen(url, timeout=15)\n")
    with open(os.path.join(seed, "litellm", "hook.py"), "w", encoding="utf-8") as handle:
        handle.write("import requests\n\n\ndef alert(text):\n    requests.post('https://api.telegram.org/bot1/sendMessage', data=text)\n")
    with open(os.path.join(seed, "litellm", "fine.py"), "w", encoding="utf-8") as handle:
        handle.write('"""Says nothing about ntfy in a docstring."""\nimport urllib.request\n\n\ndef ask(url):\n'
                     "    return urllib.request.urlopen(url).read()\n\n\ndef notify(text):\n    import notify as door\n    return door.notify(text, 'x')\n")
    with open(os.path.join(seed, "lib", "notify.py"), "w", encoding="utf-8") as handle:
        handle.write("import urllib.request\n\n\ndef notify(text):\n    urllib.request.urlopen('http://ntfy.example/x')\n")
    seeded = findings(seed)
    check("the scan finds a private notify() that POSTs to an ntfy URL", any("model-bad" in line and "sends over the network" in line for line in seeded), seeded)
    check("the scan finds the ntfy setting by name", any("model-bad" in line and "ntfy" in line and "string" in line for line in seeded), seeded)
    check("the scan finds a Telegram bot call in an alert()", any("hook.py" in line and "telegram" in line for line in seeded), seeded)
    check("a docstring, an ordinary urlopen and a notify() that calls the door are not findings", not any("fine.py" in line for line in seeded), seeded)
    check("lib/notify.py itself is the one door and is not scanned", not any(line.startswith(DOOR) for line in seeded), seeded)

# the tree
real = findings(ROOT)
check("no tool or module under litellm/ or lib/ reaches a messenger outside lib/notify.py", not real, "\n    " + "\n    ".join(real))

print("FAILED: %s" % ", ".join(failed) if failed else "all ok")
sys.exit(1 if failed else 0)
