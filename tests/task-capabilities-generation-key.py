#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline test for P2-11: GET /v1/task-capabilities with a client's generation key.

A stub LiteLLM (loopback) answers `GET /v1/models`; the door is real; the card snapshot is a fixture. Checks: a valid key sees only its lanes
(gated lanes removed, publicModels filtered); a rejected key is 401 and its repeat does not reach LiteLLM (negative cache); LiteLLM down is 503;
POST with a generation key is 403; the assessment token still gets the full document; the semaphore overflows to 429; the key and its HMAC are
never written to stdout/stderr.
"""
import contextlib
import io
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "litellm"))
sys.path.insert(0, os.path.join(REPO, "lib"))
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN", None)
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN_FILE", None)

import task_assessment_http as door_mod          # noqa: E402
import task_capabilities                          # noqa: E402

TOKEN = "assessment-token-for-test"
GOOD_KEY = "sk-generation-good-key"
BAD_KEY = "sk-generation-bad-key"
FAILURES = []
CHECKS = 0

CARD = {"priceClass": "free", "toolCall": True, "contextTokens": 1, "outputTokens": 1}
DOCUMENT = {"schemaVersion": 1, "gatewayOrigin": "t", "generatedAt": "2026-11-18T00:00:00+00:00",
            "lanes": {"code": dict(CARD), "strong": dict(CARD), "lead": dict(CARD), "last-chance": dict(CARD), "code-free": dict(CARD, variantOf="code")},
            "publicModels": [{"id": "acct:a"}, {"id": "acct:b"}]}
# the key may call code, lead and last-chance by its model list, but the door hides the gated ones
KEY_MODELS = ["code", "lead", "last-chance", "code-free", "acct:a"]


def check(name, condition, detail=""):
    global CHECKS
    CHECKS += 1
    if condition:
        print("  ok: %s" % name)
    else:
        FAILURES.append("%s %s" % (name, detail))
        print("  FAIL: %s %s" % (name, detail))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StubLiteLLM(object):
    def __init__(self):
        self.calls = 0
        self.mode = "ok"                  # ok | slow
        self.gate = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.calls += 1
                if outer.mode == "slow":
                    outer.gate.wait(10)
                key = (self.headers.get("Authorization") or "")[len("Bearer "):]
                if key == GOOD_KEY or outer.mode == "slow":
                    body = json.dumps({"data": [{"id": m} for m in KEY_MODELS]}).encode()
                    self.send_response(200)
                else:
                    body = b'{"error":"bad key"}'
                    self.send_response(401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.gate.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def request(url, key=None, method="GET", body=None):
    req = urllib.request.Request(url, data=body, method=method)
    if key:
        req.add_header("Authorization", "Bearer " + key)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def main():
    task_capabilities.read_snapshot = lambda: json.loads(json.dumps(DOCUMENT))
    stub = StubLiteLLM()
    port = free_port()
    server = door_mod.AssessmentServer("127.0.0.1", port, token=TOKEN, analyzer=lambda payload: {},
                                       litellm_base="http://127.0.0.1:%d" % stub.port,
                                       gated_lanes=lambda: {"lead", "last-chance"})
    server.door._cap_cache = None
    server.start()
    url = "http://127.0.0.1:%d%s" % (port, door_mod.CAPABILITIES_PATH)
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            status, body = request(url, GOOD_KEY)
            doc = json.loads(body) if status == 200 else {}
            door_key_ident = server.door._key_id(GOOD_KEY)
        check("valid key is 200", status == 200, "got %s" % status)
        check("only the key's lanes, gated lanes removed", sorted(doc.get("lanes", {})) == ["code", "code-free"], repr(sorted(doc.get("lanes", {}))))
        check("publicModels filtered to the key's ids", [m["id"] for m in doc.get("publicModels", [])] == ["acct:a"])
        check("response keeps the schema", doc.get("schemaVersion") == 1 and doc.get("gatewayOrigin") == "t")
        before = stub.calls
        status, _ = request(url, GOOD_KEY)
        check("valid key repeat is served from the cache", status == 200 and stub.calls == before)

        status, body = request(url, BAD_KEY)
        check("invalid key is 401", status == 401, "got %s" % status)
        check("401 carries UNAUTHENTICATED", json.loads(body)["error"]["code"] == "UNAUTHENTICATED")
        before = stub.calls
        status, _ = request(url, BAD_KEY)
        check("invalid key repeat is 401 without reaching LiteLLM", status == 401 and stub.calls == before, "calls %d->%d" % (before, stub.calls))

        status, body = request(url, TOKEN)
        doc = json.loads(body)
        check("assessment token gets the full document", status == 200 and sorted(doc["lanes"]) == sorted(DOCUMENT["lanes"])
              and len(doc["publicModels"]) == 2)
        status, _ = request(url)
        check("no bearer is 401", status == 401)

        status, _ = request(door_mod.ALLOWED_PATH.join(["http://127.0.0.1:%d" % port, ""]), GOOD_KEY, "POST", b'{"task": "x"}')
        check("POST with a generation key is 403", status == 403, "got %s" % status)

        # LiteLLM unreachable: 503, never the full document, and not cached
        down = door_mod.AssessmentServer("127.0.0.1", free_port(), token=TOKEN, litellm_base="http://127.0.0.1:%d" % free_port(),
                                         gated_lanes=lambda: set())
        down.start()
        try:
            status, body = request("http://127.0.0.1:%d%s" % (down.httpd.server_address[1], door_mod.CAPABILITIES_PATH), "sk-other-key")
            check("LiteLLM down is 503", status == 503, "got %s" % status)
            check("503 carries ASSESSMENT_UNAVAILABLE and no cards", json.loads(body)["error"]["code"] == "ASSESSMENT_UNAVAILABLE" and b"lanes" not in body)
        finally:
            down.stop()

        # semaphore: hold every loopback check, the next distinct key is 429
        stub.mode = "slow"
        stub.calls = 0
        held = []
        results = []

        def hold(i):
            results.append(request(url, "sk-held-%d" % i)[0])

        for i in range(door_mod.KEY_CHECK_MAX_CONCURRENT):
            thread = threading.Thread(target=hold, args=(i,))
            thread.start()
            held.append(thread)
        for _ in range(200):
            if stub.calls >= door_mod.KEY_CHECK_MAX_CONCURRENT:
                break
            threading.Event().wait(0.02)
        status, body = request(url, "sk-overflow")
        check("over the check bound is 429", status == 429 and json.loads(body)["error"]["code"] == "RATE_LIMITED", "got %s" % status)
        stub.gate.set()
        for thread in held:
            thread.join(10)
        check("held checks finish 200", results == [200] * door_mod.KEY_CHECK_MAX_CONCURRENT, repr(results))

        out = captured.getvalue()
        check("no key or HMAC in captured output", GOOD_KEY not in out and BAD_KEY not in out and door_key_ident.hex() not in out)
        check("the cache holds HMACs, not keys", all(isinstance(k, bytes) and len(k) == 32 for k in server.door._key_cache)
              and not any(GOOD_KEY.encode() in k for k in server.door._key_cache))
    finally:
        server.stop()
        stub.stop()
    # The default gate comes from the role table's pools: alias-gated and paid-by-design lanes are hidden; the lanes a
    # workstation key works on (plan, review, bulk have client "no" but are granted) stay visible (2026-11-18).
    import lane_roles
    import task_assessment_http as http_mod
    real_read = None
    try:
        import gateway_store
        real_read = gateway_store.read_json
        gateway_store.read_json = lambda name, default=None, **kw: {}     # no guard.json offline: the role table decides
        gated = http_mod._default_gated_lanes()
    finally:
        if real_read is not None:
            gateway_store.read_json = real_read
    pools = lane_roles.pools()
    check("alias-gated lanes are hidden from a generation key",
          set(pools.get("presiding") or []) | set(pools.get("last_resort") or []) <= gated, repr(sorted(gated)))
    check("lanes paid by design are hidden", set(pools.get("paid_by_design") or []) <= gated, repr(sorted(gated)))
    check("plan, review, bulk and code stay visible", not ({"plan", "review", "bulk", "code"} & gated), repr(sorted(gated)))
    print("%d checks, %d failures" % (CHECKS, len(FAILURES)))
    for failure in FAILURES:
        print("  - " + failure)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
