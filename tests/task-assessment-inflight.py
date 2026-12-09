#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The server-wide in-flight bound of the Task Assessment door, with a blocking stub engine.

Sequence under test (max_inflight=1):
  1. a slow analysis exceeds the server deadline -> 504 to the client, the WORKER keeps running
  2. a second request arrives while the worker still holds the slot -> 429, no queueing
  3. the worker finishes -> the slot is released (exactly once) -> a new request succeeds
  4. all slots are free again: the door can take max_inflight requests at once

Loopback only, no network, no model calls. Exits non-zero on any failure.
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "litellm"))
sys.path.insert(0, os.path.join(REPO, "lib"))

os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN", None)
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN_FILE", None)

import task_assessment_http as door_mod          # noqa: E402

TEST_CODE = "test-assessment-credential-xyz"
FAILURES = []
CHECKS = 0
DEADLINE_S = 0.3                                 # server deadline: short enough for a 504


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
    try:
        doc = json.loads(payload.decode("utf-8"))
        err = doc["error"]
        if set(err) >= {"code", "message", "request_id"}:
            return err
    except Exception:
        pass
    return None


class BlockingEngine(object):
    """Blocks until released; counts calls; signals completion. One call at a time here."""

    def __init__(self):
        self.release = threading.Event()
        self.done = threading.Event()
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        self.release.wait(timeout=15.0)
        self.done.set()
        return {"schema_version": "1.1", "policy_version": "1.1",
                "analysis": {}, "recommendation": {"strategy": "direct", "stages": []}}


GOOD = {"task": "Analyze a deliberately slow task", "mode": "heuristic"}


def main():
    engine = BlockingEngine()
    port = free_port()
    server = door_mod.AssessmentServer(
        "127.0.0.1", port,
        heuristic_deadline=DEADLINE_S,
        max_inflight=1,
        **{"token": TEST_CODE},
        analyzer=engine,
    )
    server.start()
    path = "http://127.0.0.1:%d%s" % (port, door_mod.ALLOWED_PATH)
    auth = {"Authorization": "Bearer " + TEST_CODE, "Content-Type": "application/json"}
    try:
        # 1. the slow analysis exceeds the server deadline: a 504, the worker keeps running
        t0 = time.monotonic()
        status, body, _ = post(path, GOOD, auth)
        elapsed = time.monotonic() - t0
        err = error_doc(body)
        check("slow analysis is 504", status == 504, "got %s" % status)
        check("504 carries DEADLINE_EXCEEDED",
              err and err["code"] == "DEADLINE_EXCEEDED", repr(err))
        check("504 came at the deadline, not before",
              elapsed >= DEADLINE_S * 0.9, "elapsed=%.2f" % elapsed)
        check("the worker is still running", not engine.done.is_set())

        # 2. while the worker holds the only slot: 429, no queueing
        status, body, _ = post(path, GOOD, auth, timeout=5.0)
        err = error_doc(body)
        check("second request is 429", status == 429, "got %s" % status)
        check("429 carries RATE_LIMITED", err and err["code"] == "RATE_LIMITED", repr(err))
        check("the 429 did not start another analysis", engine.calls == 1,
              "calls=%d" % engine.calls)

        # 3. release the worker: it finishes, releases the slot exactly once
        engine.release.set()
        finished = engine.done.wait(timeout=10.0)
        check("the worker finished", finished)
        status, body, _ = post(path, GOOD, auth)
        check("after the worker finishes, a request succeeds", status == 200, "got %s" % status)
        check("the second analysis ran", engine.calls == 2, "calls=%d" % engine.calls)

        # 4. slot accounting: after everything, all slots are free (released exactly once)
        door = server.door
        taken = 0
        for _ in range(door.max_inflight):
            if door.slots.acquire(blocking=False):
                taken += 1
            else:
                break
        for _ in range(taken):
            door.slots.release()
        check("all slots are free again", taken == door.max_inflight, "taken=%d" % taken)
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
