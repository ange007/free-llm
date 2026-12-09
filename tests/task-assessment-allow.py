#!/usr/bin/env python3
"""Task Assessment door source allowlist (ASSESSMENT_ALLOW): parsing, loopback always admitted, defaults unchanged,
and a refused source gets 403 before the body is read or the engine runs. Offline, loopback only."""
import json
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "litellm"))
sys.path.insert(0, os.path.join(REPO, "lib"))
for name in ("FREE_LLM_ASSESSMENT_TOKEN", "FREE_LLM_ASSESSMENT_TOKEN_FILE", "ASSESSMENT_ALLOW", "ASSESSMENT_HOST"):
    os.environ.pop(name, None)

import task_assessment_http as mod  # noqa: E402

n = 0


def check(name, cond):
    global n
    n += 1
    assert cond, name


# parsing
check("empty is no list", mod.parse_allow("") == [] and mod.parse_allow(None) == [] and mod.parse_allow(" , ") == [])
nets = mod.parse_allow("192.0.2.10, 198.51.100.0/24 ,2001:db8::/32")
check("three entries", [str(x) for x in nets] == ["192.0.2.10/32", "198.51.100.0/24", "2001:db8::/32"])
for bad in ("not-an-ip", "192.0.2.10,300.1.1.1", "192.0.2.0/99"):
    try:
        mod.parse_allow(bad)
    except ValueError:
        pass
    else:
        check("bad entry refused: %s" % bad, False)
    try:
        mod.Door(token="t", host="0.0.0.0", allow=bad)
    except ValueError:
        pass
    else:
        check("door refuses to start on %s" % bad, False)

# decisions
adm = mod.source_admitted
check("loopback v4 always, even with a list", adm("127.0.0.1", nets, "0.0.0.0"))
check("loopback v6 always", adm("::1", nets, "0.0.0.0"))
check("mapped loopback", adm("::ffff:127.0.0.1", [], "0.0.0.0"))
check("listed host", adm("192.0.2.10", nets, "0.0.0.0"))
check("listed cidr", adm("198.51.100.77", nets, "0.0.0.0"))
check("mapped listed host", adm("::ffff:192.0.2.10", nets, "0.0.0.0"))
check("unlisted host refused", not adm("192.0.2.11", nets, "0.0.0.0"))
check("version mismatch refused", not adm("203.0.113.5", nets, "0.0.0.0"))
check("wide bind, no list: loopback only", not adm("192.0.2.10", [], "0.0.0.0") and adm("127.0.0.1", [], "0.0.0.0"))
check("empty bind host counts as wide", not adm("192.0.2.10", [], ""))
check("loopback bind, no list: as today", adm("192.0.2.10", [], "127.0.0.1") and adm("192.0.2.10", [], "localhost"))
check("loopback bind with a list still applies it", not adm("192.0.2.11", nets, "127.0.0.1"))
check("garbage address refused", not adm("not-an-ip", [], "127.0.0.1") and not adm("", nets, "0.0.0.0"))

# defaults unchanged with nothing set
door = mod.Door(token="t")
check("default host loopback, no list", door.host == "127.0.0.1" and door.allow_nets == [])
check("default door admits any peer as before", door.source_allowed("192.0.2.10"))
check("default setting values", mod._setting("ASSESSMENT_HOST", "127.0.0.1") == "127.0.0.1")

# deny before read: a refused source is answered with 403 though the request promised a body that never comes,
# and the engine is never called
calls = []


def engine(payload):
    calls.append(payload)
    raise AssertionError("engine must not run for a refused source")


s0 = socket.socket()
s0.bind(("127.0.0.1", 0))
port = s0.getsockname()[1]
s0.close()
server = mod.AssessmentServer("127.0.0.1", port, token="t", analyzer=engine, allow="")
server.door.source_allowed = lambda address: False        # stands in for a non-admitted peer
server.start()
try:
    for method, path in (("POST", mod.ALLOWED_PATH), ("GET", mod.CAPABILITIES_PATH), ("POST", "/nowhere")):
        c = socket.create_connection(("127.0.0.1", port), timeout=5)
        head = ("%s %s HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nContent-Type: application/json\r\n"
                "Content-Length: 4000\r\n\r\n" % (method, path))
        c.sendall(head.encode())                         # no body follows
        data = b""
        while b"\r\n\r\n" not in data or b"error" not in data:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        c.close()
        check("%s %s is 403" % (method, path), data.startswith(b"HTTP/1.1 403"))
        check("%s %s code FORBIDDEN, no body read" % (method, path), json.loads(data.split(b"\r\n\r\n", 1)[1])["error"]["code"] == "FORBIDDEN")
    check("engine never called", calls == [])
finally:
    server.stop()
print("task-assessment-allow: %d checks passed" % n)
