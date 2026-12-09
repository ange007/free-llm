#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline test for the central collector of the fl-orchestrate problems journal:
`POST` and `GET /v1/orchestrate-problems` on the Task Assessment door.

Auth is the assessment token (none 401, wrong 403, no credential on the host 503, a refused request writes nothing); the
request bound is 64 KiB and is checked before the body is read (413); the shape is validated (400); an accepted batch is
appended to a JSONL store and folded by fingerprint (count, firstSeen, lastSeen, examples, machines); the file is
compacted when it passes its cap; GET returns the folded entries newest first under the same auth. The assessment path
itself is not touched (the engine is a stub that must never be called here).

Loopback only, a temporary directory for the store, no /etc/litellm. Exits non-zero on any failure.
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "litellm"))
sys.path.insert(0, os.path.join(REPO, "lib"))

os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN", None)
os.environ.pop("FREE_LLM_ASSESSMENT_TOKEN_FILE", None)
os.environ.pop("ORCHESTRATE_PROBLEMS_FILE", None)

import orchestrate_problems as store_mod          # noqa: E402
import task_assessment_http as door_mod           # noqa: E402

TOKEN = "test-problems-credential-xyz"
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


def call(method, url, body=None, headers=None, timeout=10.0):
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read(), dict(err.headers)


def code_of(payload):
    try:
        return json.loads(payload.decode("utf-8"))["error"]["code"]
    except Exception:
        return None


class NeverEngine(object):
    calls = 0

    def __call__(self, payload):
        NeverEngine.calls += 1
        raise AssertionError("the assessment engine must not be called by the problems route")


AUTH = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}


def problem(fp="0123456789abcdef", **over):
    row = {"fingerprint": fp, "kind": "gateway", "code": "RATE_LIMITED", "message": "assessment error (HTTP #) after # ms",
           "count": 2, "firstSeen": "2026-11-25T10:00:00Z", "lastSeen": "2026-11-25T10:05:00Z", "source": "runner",
           "role": "planner", "lane": "plan-free", "examples": ["fl-run-1"], "suggestion": "wait for Retry-After"}
    row.update(over)
    return row


def batch(*problems, machine="aaaaaaaaaaaaaaaa", **client):
    info = {"name": "fl-orchestrate", "version": "0.2.0", "platform": "linux", "machine": machine}
    info.update(client)
    return {"schema": 1, "client": info, "problems": list(problems)}


def main():
    tmp = tempfile.mkdtemp(prefix="tmp-orchestrate-problems-test-")
    journal = os.path.join(tmp, "orchestrate-problems.jsonl")
    port = free_port()
    server = door_mod.AssessmentServer("127.0.0.1", port, token=TOKEN, analyzer=NeverEngine(), problems_file=journal)
    server.start()
    url = "http://127.0.0.1:%d%s" % (port, store_mod.PATH)
    try:
        print("auth")
        status, body, _ = call("POST", url, batch(problem()), {"Content-Type": "application/json"})
        check("POST without a bearer is 401", status == 401 and code_of(body) == "UNAUTHENTICATED", "%s %r" % (status, body))
        status, body, _ = call("POST", url, batch(problem()), {"Authorization": "Bearer wrong", "Content-Type": "application/json"})
        check("POST with a wrong bearer is 403", status == 403 and code_of(body) == "FORBIDDEN", "%s" % status)
        status, body, _ = call("GET", url + "?limit=5", None, {})
        check("GET without a bearer is 401", status == 401, "%s" % status)
        status, body, _ = call("GET", url, None, {"Authorization": "Bearer wrong"})
        check("GET with a wrong bearer is 403", status == 403, "%s" % status)
        check("a refused request writes nothing", not os.path.exists(journal), "")

        print("transport")
        status, body, _ = call("POST", url, batch(problem()), {"Authorization": "Bearer " + TOKEN, "Content-Type": "text/plain"})
        check("a non-JSON content type is 415", status == 415 and code_of(body) == "UNSUPPORTED_MEDIA_TYPE", "%s" % status)
        status, body, _ = call("POST", url, b"{not json", AUTH)
        check("a body that is not JSON is 400", status == 400 and code_of(body) == "INVALID_REQUEST", "%s" % status)
        big = json.dumps(batch(problem(message="x" * (store_mod.MAX_BODY_BYTES + 10)))).encode("utf-8")
        status, body, _ = call("POST", url, big, AUTH)
        check("a body over 64 KiB is 413 before it is read", status == 413 and code_of(body) == "PAYLOAD_TOO_LARGE", "%s" % status)
        check("the limit is 64 KiB", store_mod.MAX_BODY_BYTES == 64 * 1024, "")
        status, _, _ = call("POST", url, b"", AUTH)
        check("an empty body is 400", status == 400, "%s" % status)

        print("validation")
        for label, bad in (
            ("no schema", {"client": batch(problem())["client"], "problems": [problem()]}),
            ("no problems", batch()),
            ("a fingerprint that is not 16 hex", batch(problem(fp="NOTHEX"))),
            ("an empty message", batch(problem(message=""))),
            ("a count of zero", batch(problem(count=0))),
            ("a bad source", batch(problem(source="user"))),
            ("a bad time", batch(problem(lastSeen="yesterday"))),
            ("more than 3 examples", batch(problem(examples=["a", "b", "c", "d"]))),
            ("a bad machine id", batch(problem(), machine="user@host")),
            ("51 problems", batch(*[problem(fp="%016x" % i) for i in range(51)])),
        ):
            status, body, _ = call("POST", url, bad, AUTH)
            check("rejected: %s" % label, status == 400 and code_of(body) == "INVALID_REQUEST", "%s %r" % (status, body[:100]))
        check("nothing invalid was stored", not os.path.exists(journal), "")

        print("append and fold")
        status, body, headers = call("POST", url, batch(problem(), problem(fp="fedcba9876543210", kind="child", code="CHILD_ERROR", message="session create failed",
                                                                         lastSeen="2026-11-25T11:00:00Z", examples=[], role=None, lane=None, suggestion=None)), AUTH)
        check("a valid batch is 200 with the accepted and skipped counts", status == 200 and json.loads(body.decode()).get("accepted") == 2 and json.loads(body.decode()).get("skipped") == 0 and "X-Request-Id" in headers, "%s %r" % (status, body))
        status, _, _ = call("POST", url, batch(problem(count=3, firstSeen="2026-11-25T09:00:00Z", lastSeen="2026-11-25T12:00:00Z", examples=["fl-run-2", "fl-run-3"],
                                                        message="assessment error (HTTP #) after # ms", suggestion="the latest proposal"), machine="bbbbbbbbbbbbbbbb"), AUTH)
        check("a repeat from another machine is accepted", status == 200, "%s" % status)
        secret = "sk-" + "a1B2c3D4" * 4
        status, _, _ = call("POST", url, batch(problem(fp="1111222233334444", message="leaked " + secret + " here", suggestion=None)), AUTH)
        check("a credential-shaped message is accepted but stored redacted", status == 200, "%s" % status)
        with open(journal, encoding="utf-8") as handle:
            raw = handle.read()
        check("the secret never reaches the file", secret not in raw and "[redacted" in raw, "")
        check("the journal is one JSON line per received problem", len(raw.splitlines()) == 4 and all(json.loads(line)["fp"] for line in raw.splitlines()), "")
        check("the journal file is private", (os.stat(journal).st_mode & 0o077) == 0, oct(os.stat(journal).st_mode))

        print("one bad row does not reject the batch")
        before = os.path.getsize(journal)
        status, body, _ = call("POST", url, batch(problem(fp="aaaabbbbccccdddd", message="the good row"), problem(fp="NOTHEX", message="a bad fingerprint"),
                                                  problem(fp="bbbbccccddddeeee", source="user"), problem(fp="ccccddddeeeeffff", count=0)), AUTH)
        answer = json.loads(body.decode()) if status == 200 else {}
        check("valid rows are accepted, invalid ones skipped, both counted", status == 200 and answer.get("accepted") == 1 and answer.get("skipped") == 3, "%s %r" % (status, body))
        with open(journal, encoding="utf-8") as handle:
            handle.seek(before)
            added = [json.loads(line) for line in handle.read().splitlines()]
        check("only the valid row was stored", len(added) == 1 and added[0]["fp"] == "aaaabbbbccccdddd", repr(added))
        status, body, _ = call("POST", url, batch(problem(fp="NOTHEX"), problem(fp="ALSOBAD", count=0)), AUTH)
        check("a batch with no valid row is still 400", status == 400 and code_of(body) == "INVALID_REQUEST", "%s %r" % (status, body[:100]))
        status, body, _ = call("POST", url, batch(problem(fp="ddddeeeeffff0000", lane="plan free (v2) \u2026", role="tester", model="provider/some model:1",
                                                          examples=["fl-run 7 \u2026", "ses_abc.def:9@x"], message="truncated \u2026")), AUTH)
        check("free-form lane, model and run ids, and a client-truncated ellipsis, validate", status == 200 and json.loads(body.decode()).get("accepted") == 1, "%s %r" % (status, body))
        status, body, _ = call("POST", url, batch(problem(fp="eeeeffff00001111", lane="x" * 81)), AUTH)
        check("a lane over 80 characters is skipped (here the only row: 400)", status == 400, "%s" % status)
        status, body, _ = call("POST", url, batch(problem(fp="eeeeffff00002222", lane="bad\nlane")), AUTH)
        check("a control character in a name is refused", status == 400, "%s" % status)
        client_row = store_mod.validate(batch(problem(fp="eeeeffff00003333", model="m/1")))[1][0]
        check("model is kept on the row", client_row.get("model") == "m/1", repr(client_row))

        print("GET")
        status, body, headers = call("GET", url, None, {"Authorization": "Bearer " + TOKEN})
        doc = json.loads(body.decode())
        entries = doc["problems"]
        check("GET is 200 JSON", status == 200 and headers.get("Content-Type") == "application/json" and doc["total"] == 5, "%s total=%s" % (status, doc.get("total")))
        check("newest first (lastSeen)", all(entries[i]["lastSeen"] >= entries[i + 1]["lastSeen"] for i in range(len(entries) - 1)), repr([e["lastSeen"] for e in entries]))
        top = [e for e in entries if e["fingerprint"] == "0123456789abcdef"][0]
        check("the fold sums the counts (2 + 3)", top["count"] == 5, repr(top))
        check("the fold keeps the earliest firstSeen and the latest lastSeen", top["firstSeen"] == "2026-11-25T09:00:00Z" and top["lastSeen"] == "2026-11-25T12:00:00Z", repr(top))
        check("the fold keeps the newest examples and the latest proposal", top["examples"] == ["fl-run-1", "fl-run-2", "fl-run-3"] and top["suggestion"] == "the latest proposal", repr(top))
        check("distinct machines are counted, not listed", top["machines"] == 2 and "aaaaaaaaaaaaaaaa" not in body.decode(), repr(top.get("machines")))
        status, body, _ = call("GET", url + "?limit=1", None, {"Authorization": "Bearer " + TOKEN})
        doc = json.loads(body.decode())
        check("?limit=N limits the list", status == 200 and doc["returned"] == 1 and doc["total"] == 5, repr(doc)[:200])
        status, _, _ = call("GET", url + "?limit=abc", None, {"Authorization": "Bearer " + TOKEN})
        check("a malformed limit is 400", status == 400, "%s" % status)
        status, _, _ = call("GET", url + "?limit=5000", None, {"Authorization": "Bearer " + TOKEN})
        check("a huge limit is capped, not refused", status == 200, "%s" % status)

        print("compaction and bounds")
        small = store_mod.Store(os.path.join(tmp, "small.jsonl"), compact_bytes=3000, max_fingerprints=5)
        client = {"machine": "cccccccccccccccc", "version": "0.2.0", "platform": "linux"}
        for index in range(30):
            small.append(client, store_mod.validate(batch(problem(fp="%016x" % index, message="problem %d" % index, lastSeen="2026-11-25T10:%02d:00Z" % index)))[1])
        size = os.path.getsize(small.path)
        check("the file stays bounded by compaction", size < 3000 + 800, "%d bytes" % size)
        small.compact()
        kept, total = small.entries(50)
        check("compaction keeps the newest max_fingerprints", total == 5 and kept[0]["fingerprint"] == "%016x" % 29, "%d %r" % (total, [e["fingerprint"] for e in kept]))
        document = small.document(50, 600)
        check("GET output is trimmed to the response bound", len(document) <= 600 and json.loads(document.decode())["returned"] < 5, "%d" % len(document))
        check("parse_limit", store_mod.parse_limit("") == store_mod.DEFAULT_LIMIT and store_mod.parse_limit("limit=7") == 7 and store_mod.parse_limit("limit=99999") == store_mod.MAX_LIMIT, "")

        print("eviction and the proposal of the newest row")
        evict = store_mod.Store(os.path.join(tmp, "evict.jsonl"), compact_bytes=10 ** 9, max_fingerprints=6, max_stage=2)
        rows = []
        for index in range(4):
            rows.append(problem(fp="%016x" % (100 + index), message="real %d" % index, count=1 + index, lastSeen="2026-11-25T10:%02d:00Z" % index))
        for index in range(10):
            rows.append(problem(fp="%016x" % (200 + index), message="stage %d" % index, source="stage", count=1 + (index == 3) * 4,
                                lastSeen="2026-11-25T11:%02d:00Z" % index))
        for chunk in (rows[:7], rows[7:]):
            evict.append(client, store_mod.validate(batch(*chunk))[1])
        evict.compact()
        kept, total = evict.entries(50)
        stage_kept = [e for e in kept if e["source"] == "stage"]
        check("compaction caps stage entries apart and keeps every real one", total == 6 and len(stage_kept) == 2 and len(kept) - len(stage_kept) == 4, "%d %r" % (total, [(e["source"], e["count"]) for e in kept]))
        check("the busier stage entry outlives the newer one-offs (count, then age)", any(e["count"] == 5 for e in stage_kept), repr([e["count"] for e in stage_kept]))
        kept_rows = store_mod.select_kept([{"source": "stage", "count": 9, "lastSeen": "b"}, {"source": "runner", "count": 1, "lastSeen": "a"}, {"source": "runner", "count": 1, "lastSeen": "c"}], 2, 5)
        check("select_kept: stage entries never displace real ones", [e["source"] for e in kept_rows] == ["runner", "runner"], repr(kept_rows))
        busy = store_mod.Store(os.path.join(tmp, "busy.jsonl"), compact_bytes=10 ** 9, max_fingerprints=2)
        busy.append(client, store_mod.validate(batch(problem(fp="%016x" % 1, count=50, lastSeen="2026-11-25T08:00:00Z"), problem(fp="%016x" % 2, count=1, lastSeen="2026-11-25T09:00:00Z"),
                                                     problem(fp="%016x" % 3, count=1, lastSeen="2026-11-25T10:00:00Z")))[1])
        busy.compact()
        names = sorted(e["fingerprint"] for e in busy.entries(10)[0])
        check("eviction is by count first, then lastSeen (the old busy entry stays, the oldest one-off goes)", names == ["%016x" % 1, "%016x" % 3], repr(names))
        advice = store_mod.fold([{"fp": "f", "lastSeen": "2026-11-25T10:00:00Z", "suggestion": "new", "message": "m", "count": 1},
                                 {"fp": "f", "lastSeen": "2026-11-25T09:00:00Z", "suggestion": "old", "message": "m", "count": 1},
                                 {"fp": "g", "lastSeen": "2026-11-25T11:00:00Z", "suggestion": "other", "message": "m", "count": 1}])
        check("the proposal is the newest one of its own fingerprint", advice["f"]["suggestion"] == "new" and advice["g"]["suggestion"] == "other" and "_suggestion_at" not in advice["f"], repr(advice))

        print("the door is otherwise unchanged")
        status, body, _ = call("GET", "http://127.0.0.1:%d/v1/other" % port, None, {"Authorization": "Bearer " + TOKEN})
        check("another path is still 404", status == 404, "%s" % status)
        status, body, _ = call("POST", "http://127.0.0.1:%d/v1/other" % port, batch(problem()), AUTH)
        check("another POST path is still 404", status == 404, "%s" % status)
        check("the assessment engine was never called by the problems route", NeverEngine.calls == 0, "calls=%d" % NeverEngine.calls)
    finally:
        server.stop()

    # no credential on the host: 503, nothing stored (fail closed)
    port2 = free_port()
    journal2 = os.path.join(tmp, "closed.jsonl")
    server2 = door_mod.AssessmentServer("127.0.0.1", port2, token=None, analyzer=NeverEngine(), problems_file=journal2)
    server2.door.token = None
    server2.start()
    try:
        status, body, _ = call("POST", "http://127.0.0.1:%d%s" % (port2, store_mod.PATH), batch(problem()), AUTH)
        check("no credential configured on the host is 503 (fail closed)", status == 503 and not os.path.exists(journal2), "%s" % status)
    finally:
        server2.stop()
        shutil.rmtree(tmp, ignore_errors=True)

    print("%d checks, %d failures" % (CHECKS, len(FAILURES)))
    if FAILURES:
        for failure in FAILURES:
            print("FAILED: %s" % failure)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
