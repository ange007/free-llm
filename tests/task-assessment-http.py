#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline test for the standalone Task Assessment HTTP door (`task-assessment-http`).

Part A - stub engine with a call counter: a refused request is ONE response and the engine is
never called after (or because of) the refusal; a good request is exactly one call.
Part B - the real heuristic engine (deterministic, zero model calls): the v1.1 document
contract, the byte bounds, the stable error codes, determinism.

Loopback only, no network, no /etc/litellm. Exits non-zero on any failure.
"""
import json
import os
import socket
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "litellm"))
sys.path.insert(0, os.path.join(REPO, "lib"))

# Deterministic host state: the door sees exactly what this test sets, nothing else.
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN", None)
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN_FILE", None)

import task_assessment_http as door_mod          # noqa: E402
import task_analysis as ta                        # noqa: E402

TEST_CODE = "test-assessment-credential-xyz"
FAILURES = []
CHECKS = 0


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


def post(url, body, headers, timeout=10.0):
    """(status, body_bytes, headers). An error status is a result, not an exception."""
    data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read(), dict(err.headers)


def error_doc(payload):
    """The error object of a refusal, or None when it is not a well-formed refusal."""
    try:
        doc = json.loads(payload.decode("utf-8"))
        err = doc["error"]
        if set(err) >= {"code", "message", "request_id"}:
            return err
    except Exception:
        pass
    return None


class StubEngine(object):
    """Counts its calls and answers with a fixed valid v1.1 document."""

    DOCUMENT = {
        "schema_version": "1.1",
        "policy_version": "1.1",
        "analysis": {"complexity": "simple"},
        "recommendation": {"strategy": "direct", "stages": []},
        "metadata": {"analysis_mode": "heuristic"},
    }

    def __init__(self):
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        return json.loads(json.dumps(self.DOCUMENT))


GOOD = {"task": "Refactor the settings loader to validate on read", "mode": "heuristic"}
AUTH_OK = {"Authorization": "Bearer " + TEST_CODE, "Content-Type": "application/json"}


def main():
    global CHECKS

    # --------------------------------------------------------------- part A: auth
    print("part A - auth (stub engine with a call counter)")
    stub = StubEngine()
    port = free_port()
    auth_kwargs = {"token": TEST_CODE}
    server = door_mod.AssessmentServer("127.0.0.1", port, analyzer=stub, **auth_kwargs)
    server.start()
    base = "http://127.0.0.1:%d" % port
    path = base + door_mod.ALLOWED_PATH
    try:
        # a wrong bearer: exactly one 403, zero engine calls
        status, body, _ = post(path, GOOD, {"Authorization": "Bearer wrong-token-here",
                                            "Content-Type": "application/json"})
        err = error_doc(body)
        check("wrong bearer is 403", status == 403, "got %s" % status)
        check("403 carries FORBIDDEN", err and err["code"] == "FORBIDDEN", repr(err))
        check("wrong bearer: zero engine calls", stub.calls == 0, "calls=%d" % stub.calls)

        # no bearer at all: one 401, zero engine calls
        status, body, _ = post(path, GOOD, {"Content-Type": "application/json"})
        err = error_doc(body)
        check("missing bearer is 401", status == 401, "got %s" % status)
        check("401 carries UNAUTHENTICATED", err and err["code"] == "UNAUTHENTICATED", repr(err))
        check("missing bearer: zero engine calls", stub.calls == 0, "calls=%d" % stub.calls)

        # a good bearer: exactly one call and a valid JSON document
        status, body, _ = post(path, GOOD, AUTH_OK)
        doc = json.loads(body.decode("utf-8")) if status == 200 else None
        check("good bearer is 200", status == 200, "got %s" % status)
        check("good bearer: exactly one engine call", stub.calls == 1, "calls=%d" % stub.calls)
        check("response is a valid v1.1 document",
              doc and doc.get("schema_version") == "1.1" and doc.get("policy_version") == "1.1",
              repr(doc))

        # a task naming this endpoint: 400 RECURSION_REFUSED, zero engine calls
        recursive = dict(GOOD, task="Please call POST /v1/task-assessment to rate this task")
        status, body, _ = post(path, recursive, AUTH_OK)
        err = error_doc(body)
        check("recursive task is 400", status == 400, "got %s" % status)
        check("recursive task carries RECURSION_REFUSED",
              err and err["code"] == "RECURSION_REFUSED", repr(err))
        check("recursive task: zero engine calls", stub.calls == 1, "calls=%d" % stub.calls)
    finally:
        server.stop()

    # unconfigured credential: the door fails closed (503) and never probes the engine
    print("part A2 - no credential configured (fail closed)")
    stub2 = StubEngine()
    port = free_port()
    server = door_mod.AssessmentServer("127.0.0.1", port, analyzer=stub2, **{"token": None})
    # token None means "read from the host"; the host state was cleared above, so: no credential
    server.start()
    base = "http://127.0.0.1:%d" % port
    path = base + door_mod.ALLOWED_PATH
    try:
        status, body, _ = post(path, GOOD, AUTH_OK)
        err = error_doc(body)
        check("no credential is 503", status == 503, "got %s" % status)
        check("503 carries ASSESSMENT_UNAVAILABLE",
              err and err["code"] == "ASSESSMENT_UNAVAILABLE", repr(err))
        check("no credential: zero engine calls", stub2.calls == 0, "calls=%d" % stub2.calls)
    finally:
        server.stop()

    # --------------------------------------------------------------- part B: contract
    print("part B - contract (real heuristic engine, deterministic)")
    port = free_port()
    server = door_mod.AssessmentServer("127.0.0.1", port, **auth_kwargs)
    server.start()
    base = "http://127.0.0.1:%d" % port
    path = base + door_mod.ALLOWED_PATH
    try:
        # a full valid document with the real engine
        status, body, headers = post(path, GOOD, AUTH_OK)
        doc = json.loads(body.decode("utf-8")) if status == 200 else None
        check("heuristic is 200", status == 200, "got %s" % status)
        check("document carries schema/policy 1.1",
              doc and doc.get("schema_version") == ta.SCHEMA_VERSION
              and doc.get("policy_version") == ta.POLICY_VERSION, repr(doc))
        for key in ("analysis", "recommendation", "metadata", "findings",
                    "missing_information", "limitations", "explanations"):
            check("document has `%s`" % key, bool(doc) and key in doc)
        check("heuristic uses no classifier",
              bool(doc) and doc["metadata"].get("llm_used") is False,
              repr(doc and doc.get("metadata")))
        check("X-Request-Id header is set", "X-Request-Id" in headers)

        # determinism: the same request twice, the same document
        status2, body2, _ = post(path, GOOD, AUTH_OK)
        check("deterministic document",
              status2 == 200 and json.loads(body2.decode("utf-8")) == doc)

        # context.has_images: a bool passes the door, a non-bool is refused (400)
        status, body, _ = post(path, dict(GOOD, context={"has_images": True}), AUTH_OK)
        idoc = json.loads(body.decode("utf-8")) if status == 200 else None
        check("has_images true passes the door",
              status == 200 and idoc and "images_attached" in idoc.get("signals", []),
              "got %s" % status)
        status, body, _ = post(path, dict(GOOD, context={"has_images": "yes"}), AUTH_OK)
        check("a non-bool has_images is refused (400)", status == 400, "got %s" % status)

        # wrong content type
        status, body, _ = post(path, GOOD, {"Authorization": "Bearer " + TEST_CODE,
                                            "Content-Type": "text/plain"})
        err = error_doc(body)
        check("wrong content type is 415", status == 415, "got %s" % status)
        check("415 carries UNSUPPORTED_MEDIA_TYPE",
              err and err["code"] == "UNSUPPORTED_MEDIA_TYPE", repr(err))

        # over the byte bound: refused before the body is read
        big = json.dumps({"task": "x" * 20000, "mode": "heuristic"}).encode("utf-8")
        status, body, _ = post(path, big, AUTH_OK)
        err = error_doc(body)
        check("oversized body is 413", status == 413, "got %s" % status)
        check("413 carries PAYLOAD_TOO_LARGE",
              err and err["code"] == "PAYLOAD_TOO_LARGE", repr(err))

        # invalid JSON
        status, body, _ = post(path, b"{not json", AUTH_OK)
        err = error_doc(body)
        check("invalid JSON is 400", status == 400, "got %s" % status)
        check("400 carries INVALID_REQUEST", err and err["code"] == "INVALID_REQUEST", repr(err))

        # empty task
        status, body, _ = post(path, {"task": "   ", "mode": "heuristic"}, AUTH_OK)
        err = error_doc(body)
        check("empty task is 400", status == 400, "got %s" % status)
        check("empty task carries INVALID_REQUEST",
              err and err["code"] == "INVALID_REQUEST", repr(err))

        # over the integration task bound (a valid body, an over-long task)
        status, body, _ = post(path, {"task": "x" * (door_mod.INTEGRATION_MAX_TASK_CHARS + 1)},
                               AUTH_OK)
        err = error_doc(body)
        check("over-bound task is 400", status == 400, "got %s" % status)
        check("over-bound task carries INVALID_REQUEST",
              err and err["code"] == "INVALID_REQUEST", repr(err))

        # a wrong path is a 404, one response
        status, body, _ = post(base + "/v1/other", GOOD, AUTH_OK)
        err = error_doc(body)
        check("wrong path is 404", status == 404, "got %s" % status)
        check("404 carries INVALID_REQUEST", err and err["code"] == "INVALID_REQUEST", repr(err))
    finally:
        server.stop()

    print("%d checks, %d failures" % (CHECKS, len(FAILURES)))
    if FAILURES:
        print("FAILED:")
        for failure in FAILURES:
            print("  - " + failure)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
