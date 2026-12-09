# -*- coding: utf-8 -*-
"""The standalone Task Assessment door: `POST /v1/task-assessment`.

One narrow HTTP handler over the existing Task Analysis Engine (`task_analysis.analyze`), with
the integration contract of `docs/opencode-integration/01-architecture-and-spec.md` section 7.1:

* auth      `Authorization: Bearer *** the token explicitly carrying `assessment:invoke`.
            Fail closed: no token configured on the host answers 503, it does not open. A
            wrong bearer is answered 403 and the request STOPS there - a rejection is one
            response, and the engine is never called after a refusal (never twice).
* transport `Content-Type: application/json`, no redirects, a byte bound on the request
            (default 16 KiB) and on the answer (default 128 KiB). The bound is on the BYTES and
            is checked BEFORE the body is read, so an over-bound body never reaches the engine.
* request   `task` (required, bounded), `mode` (`heuristic` the default), optional `context`.
            The engine keeps its own strict validation, size limits and recursion guard; this
            door adds the integration's stricter `task` bound, the strict JSON body and a
            recursion pre-check so the refusal carries its stable code.
* in-flight one bound shared by the whole server: at most `max_inflight` analyses run at once.
            Over the bound is a 429 with NO queueing (a refused request never waits behind a
            running one). The slot is held until the WORKER finishes - a 504 answers the client
            but the analysis may keep running, so the slot is released in the worker, exactly
            once, not in the handler.
* deadline  the server's own bound, SHORTER than the client's (heuristic 5 s / auto 30 s by
            default). `heuristic` never calls a model, so it is fast and deterministic; `auto`
            may call the classifier once and degrades to the heuristic reading when it cannot.
            `model` always calls it (the model decides, heuristics only extract facts): a
            classifier that is not configured at all is a 503 `CLASSIFIER_UNAVAILABLE`, a
            classifier that did not decide is a 200 document with blocking questions.
* errors    JSON `{"error": {"code", "message", "request_id"}}` with a STABLE code; no raw
            upstream body in the message. A model failure that degrades to a valid heuristic
            document is a 200 with `metadata.fallback_used`, not an error.

This is a MINIMAL supported process: stdlib `http.server`, no FastAPI, no monkey-patch of the
proxy's router (the spec rules that out as a contract). It also serves the fl-orchestrate problems journal collector,
`POST` and `GET /v1/orchestrate-problems` (module `orchestrate_problems`), behind the same bearer token, with its own
64 KiB request bound and a JSONL store in the etc directory. Run it with `task-assessment-http` or as
a systemd unit; it binds one host:port and answers one path. Settings read through lib/env.py
(the environment, then hooks.env, then the default; an empty value is unset): ASSESSMENT_HOST (default
127.0.0.1), ASSESSMENT_PORT (4100) and ASSESSMENT_ALLOW, the comma list of IPs/CIDRs admitted besides loopback.
Loopback is always admitted; with no list a loopback-bound door is unchanged and a wider bind admits loopback
only; an entry that does not parse stops the start. A source not admitted gets 403 before the body is read.
"""
import argparse
import collections
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
for _base in (HERE, "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isdir(_base) and _base not in sys.path:
        sys.path.append(_base)

try:
    import env as _env                                    # noqa: E402  (lib/env.py: the one setting reader)
except ImportError:
    _env = None

import filestore
import orchestrate_problems as op_store                    # noqa: E402  (the problems-journal collector's store)
import task_analysis as ta                                # noqa: E402

# ---------------------------------------------------------------- integration bounds
# The integration's own limits (stricter than the engine's): a brief, not a payload.
INTEGRATION_MAX_TASK_CHARS = 8000
INTEGRATION_MAX_REPOSITORY_SUMMARY_CHARS = 500
INTEGRATION_MAX_CONSTRAINTS = 12
INTEGRATION_MAX_CONSTRAINT_CHARS = 200
DEFAULT_MAX_REQUEST_BYTES = 16 * 1024       # 16 KiB
DEFAULT_MAX_RESPONSE_BYTES = 128 * 1024     # 128 KiB
DEFAULT_HEURISTIC_DEADLINE_S = 5.0          # shorter than the client's 6 s
DEFAULT_AUTO_DEADLINE_S = 30.0              # shorter than the client's 35 s
DEFAULT_MAX_INFLIGHT = 4                    # the shared bound on simultaneous analyses
ALLOWED_PATH = "/v1/task-assessment"
CAPABILITIES_PATH = "/v1/task-capabilities"
# GET /v1/task-capabilities also takes a client's generation key (P2-11): checked by one loopback `GET /v1/models`.
DEFAULT_LITELLM_BASE = "http://127.0.0.1:4000"
KEY_CHECK_TIMEOUT_S = 3.0
KEY_CACHE_TTL_S = 60.0          # a valid key's allowed-model set, and a rejected key's refusal
KEY_CACHE_MAX = 256             # bounded LRU (entries are 32-byte HMACs, never the keys)
KEY_CHECK_MAX_CONCURRENT = 4    # simultaneous loopback checks; over it is a 429
KEY_MAX_CHARS = 512

# Stable error codes (section 7.1). The code drives the client's action; the message is short.
E_INVALID_REQUEST = "INVALID_REQUEST"
E_RECURSION_REFUSED = "RECURSION_REFUSED"
E_UNAUTHENTICATED = "UNAUTHENTICATED"
E_FORBIDDEN = "FORBIDDEN"
E_PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
E_UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
E_RATE_LIMITED = "RATE_LIMITED"
E_ASSESSMENT_UNAVAILABLE = "ASSESSMENT_UNAVAILABLE"
E_DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
E_CLASSIFIER_UNAVAILABLE = "CLASSIFIER_UNAVAILABLE"

# The door's own recursion tripwire: the engine's markers (its proxy alias) plus this door's
# endpoint path. A task that names this endpoint is a request to analyze a request, refused
# with its stable code. The exact path is used (not a loose "task-assessment" substring) so a
# legitimate task like "fix the task-assessment-http launcher" is not refused.
DOOR_RECURSION_MARKERS = ta.RECURSION_MARKERS + (ALLOWED_PATH,)


def _setting(name, default=None):
    return _env.setting(name, default) if _env else os.environ.get(name) or default


def _is_loopback_host(host):
    """True when a bind host can only be reached from this machine."""
    name = str(host or "").strip().lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False                    # "", 0.0.0.0, ::, a LAN address or a name: not loopback-only


def parse_allow(text):
    """The source allowlist: a comma list of IPs/CIDRs -> list of networks. An entry that does not parse
    raises ValueError (the door refuses to start rather than guess: fail closed)."""
    nets = []
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise ValueError("ASSESSMENT_ALLOW: %r is not an IP address or CIDR" % part)
    return nets


def source_admitted(address, nets, host):
    """May a client at `address` talk to a door bound to `host` with allowlist `nets`? Loopback always. Listed
    sources when there is a list. With no list, a loopback-bound door stays as it was (only loopback can reach it)
    and a door bound wider admits loopback only. An unreadable address is refused."""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    if nets:
        return any(ip.version == net.version and ip in net for net in nets)
    return _is_loopback_host(host)


def _assessment_token_path():
    configured_file = _setting("FREE_LLM_ASSESSMENT_TOKEN_FILE")
    etc_dir = _env.etc_dir() if _env else os.environ.get("FREE_LLM_ETC") or "/etc/litellm"
    return configured_file or os.path.join(etc_dir, "assessment-token")


def _token_from_host():
    """Use an explicit bearer first, then the configured or default token file."""
    value = str(_setting("FREE_LLM_ASSESSMENT_TOKEN", "") or "").strip()
    if value:
        return value
    try:
        with open(_assessment_token_path(), encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _provision_token():
    """Generate a default bearer exactly once, preserving operator-managed credentials."""
    if str(_setting("FREE_LLM_ASSESSMENT_TOKEN", "") or "").strip():
        return
    if _setting("FREE_LLM_ASSESSMENT_TOKEN_FILE"):
        if not _token_from_host():
            raise ValueError("the configured assessment token file is empty or unreadable")
        return
    path = _assessment_token_path()
    with filestore.path_lock(path):
        if os.path.lexists(path):
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("the default assessment token must be a private regular file")
            if not _token_from_host():
                raise ValueError("the default assessment token file is empty or unreadable")
            return
        filestore.atomic_write(path, secrets.token_hex(32) + "\n", mode=0o600, keep=False)


def _rotate_token():
    """Rotate only the default, service-managed token file; never touch operator overrides."""
    if str(_setting("FREE_LLM_ASSESSMENT_TOKEN", "") or "").strip():
        raise ValueError("cannot rotate while FREE_LLM_ASSESSMENT_TOKEN is configured")
    if _setting("FREE_LLM_ASSESSMENT_TOKEN_FILE"):
        raise ValueError("cannot rotate an operator-configured assessment token file")
    path = _assessment_token_path()
    with filestore.path_lock(path):
        if not os.path.lexists(path):
            raise ValueError("the default assessment token does not exist; provision it first")
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("the default assessment token must be a private regular file")
        try:
            with open(path, encoding="utf-8") as handle:
                if not handle.read().strip():
                    raise ValueError("the default assessment token file is empty")
        except UnicodeError as error:
            raise ValueError("the default assessment token file is unreadable") from error
        filestore.atomic_write(path, secrets.token_hex(32) + "\n", mode=0o600, keep=False)


def _safe_equal(a, b):
    """Constant-time comparison of two strings (no early exit on the first differing byte)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# The pools whose lanes a gate admits by the caller's key alias (`lead_gate`, `last_chance_gate`): a key may see such a lane in
# /v1/models and still get 403 on a call, so its card is never shown to a generation key. `client == "no"` is NOT a gate - `plan`,
# `review` and `bulk` are closed to a person's IDE profile yet granted to workstation keys, and hiding them broke planning (2026-11-18).
GATED_POOLS = ("presiding", "last_resort", "paid_by_design")


def _default_gated_lanes():
    """Lanes a generation key's card document never shows: the alias-gated pools and the lanes paid by design. Read from data - the
    planner's guard.json `lane_roles.pools`, else `lane_roles.pools()` - never from names."""
    pools = None
    try:
        import gateway_store
        pools = ((gateway_store.read_json("guard", {}) or {}).get("lane_roles") or {}).get("pools")
    except Exception:                                      # noqa: BLE001
        pools = None
    if not isinstance(pools, dict) or not pools:
        import lane_roles
        pools = lane_roles.pools()
    return {lane for name in GATED_POOLS for lane in (pools.get(name) or []) if isinstance(lane, str)}


class RecursionRefused(ValueError):
    """A task that names this endpoint: refused with its own stable code, before the engine."""


def _validate_integration(body):
    """The integration's stricter gate before the engine's own validation. Returns a cleaned
    payload or raises `ValueError` with the reason (or `RecursionRefused`). Drops unknown
    context fields (the engine does too; this only bounds the ones it keeps)."""
    if not isinstance(body, dict):
        raise ValueError("the request must be a JSON object")
    task = body.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("`task` is required and must be a non-empty string")
    if len(task.strip()) > INTEGRATION_MAX_TASK_CHARS:
        raise ValueError("`task` is over the %d-character bound" % INTEGRATION_MAX_TASK_CHARS)
    if any(marker in task.lower() for marker in DOOR_RECURSION_MARKERS):
        raise RecursionRefused()
    mode = body.get("mode", "heuristic")
    if mode not in ta.MODES:
        raise ValueError("`mode` must be one of %s" % (", ".join(ta.MODES)))
    cleaned = {"task": task.strip(), "mode": mode}
    context = body.get("context")
    if context is not None:
        if not isinstance(context, dict):
            raise ValueError("`context` must be a JSON object")
        out = {}
        repo = context.get("repository_summary")
        if isinstance(repo, str):
            out["repository_summary"] = repo[:INTEGRATION_MAX_REPOSITORY_SUMMARY_CHARS]
        for key in ("language", "affected_files", "changed_lines",
                    "tests_available", "production_critical", "classification", "classification_notes", "project",
                    "paths", "has_tokens", "has_preview", "onbase_red", "readiness_gap"):
            if key in context:
                out[key] = context[key]
        if "has_images" in context:
            if not isinstance(context["has_images"], bool):
                raise ValueError("`context.has_images` must be a boolean")
            out["has_images"] = context["has_images"]
        constraints = context.get("constraints")
        if constraints is not None:
            if not isinstance(constraints, list):
                raise ValueError("`context.constraints` must be an array of strings")
            if len(constraints) > INTEGRATION_MAX_CONSTRAINTS:
                raise ValueError("`context.constraints` may carry at most %d items"
                                 % INTEGRATION_MAX_CONSTRAINTS)
            out["constraints"] = [str(c)[:INTEGRATION_MAX_CONSTRAINT_CHARS] for c in constraints
                                  if isinstance(c, str)]
        if out:
            cleaned["context"] = out
    return cleaned


def _classify_error(message):
    """Map an engine `InputError` message to a stable code. The recursion tripwire is its own
    code; everything else the engine refuses is a bad request."""
    low = message.lower()
    if "recursive" in low or "recursion" in low:
        return E_RECURSION_REFUSED
    return E_INVALID_REQUEST


class Door(object):
    """The state of one served door: the credential, the limits, the shared in-flight slot and
    the bounded worker pool that runs the engine under the deadline. One instance per server;
    the handler delegates to it, so every request sees the SAME slot and the SAME pool."""

    def __init__(self, token=None, max_request_bytes=DEFAULT_MAX_REQUEST_BYTES,
                 max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,
                 heuristic_deadline=DEFAULT_HEURISTIC_DEADLINE_S,
                 auto_deadline=DEFAULT_AUTO_DEADLINE_S, max_inflight=DEFAULT_MAX_INFLIGHT,
                 analyzer=None, litellm_base=None, gated_lanes=None, host="127.0.0.1", allow=None,
                 problems_file=None, max_problems_bytes=op_store.MAX_BODY_BYTES):
        self.token = token if token is not None else _token_from_host()
        self.problems = op_store.Store(problems_file)
        self.max_problems_bytes = int(max_problems_bytes)
        self.host = host
        self.allow_nets = parse_allow(allow if allow is not None else _setting("ASSESSMENT_ALLOW", ""))
        self.litellm_base = str(litellm_base or _setting("ASSESSMENT_LITELLM_BASE", DEFAULT_LITELLM_BASE)).rstrip("/")
        self.gated_lanes = gated_lanes if gated_lanes is not None else _default_gated_lanes
        # generation-key checks: HMAC(key, per-process salt) -> (allowed ids or None for a rejected key, expiry); the salt never leaves the process
        self._salt = secrets.token_bytes(32)
        self._key_cache = collections.OrderedDict()
        self._key_lock = threading.Lock()
        self._key_slots = threading.BoundedSemaphore(KEY_CHECK_MAX_CONCURRENT)
        self.max_request_bytes = max_request_bytes
        self.max_response_bytes = max_response_bytes
        self._cap_lock = threading.Lock()
        self._cap_cache = None            # (monotonic stamp, payload bytes)
        self.heuristic_deadline = heuristic_deadline
        self.auto_deadline = auto_deadline
        self.max_inflight = max(1, int(max_inflight))
        # The slot is the single server-wide bound on simultaneous analyses.
        self.slots = threading.BoundedSemaphore(self.max_inflight)
        # The pool is as wide as the slot: a request that holds a slot always finds a free
        # worker, so a refused request never queues behind a running one.
        self.pool = ThreadPoolExecutor(max_workers=self.max_inflight,
                                       thread_name_prefix="assessment")
        # Injectable for the offline tests: a stub stands in for `task_analysis.analyze`.
        self.analyzer = analyzer if analyzer is not None else ta.analyze

    def source_allowed(self, address):
        return source_admitted(address, self.allow_nets, self.host)

    def authorized(self, header):
        """(status, code, message) to answer when the request may NOT proceed, or `None` when it
        may. A rejection IS the answer: the handler must stop after sending it. The configured
        state (no credential) is answered before the presented token is checked, so an absent
        credential is not probeable by trying tokens."""
        if self.token is None:
            return 503, E_ASSESSMENT_UNAVAILABLE, "no assessment credential is configured"
        if not isinstance(header, str) or not header.startswith("Bearer "):
            return 401, E_UNAUTHENTICATED, "a Bearer token is required"
        presented = header[len("Bearer "):].strip()
        if not presented or not _safe_equal(presented, self.token):
            return 403, E_FORBIDDEN, "the token does not carry assessment:invoke"
        return None

    def _key_id(self, key):
        return hmac.new(self._salt, key.encode("utf-8"), hashlib.sha256).digest()

    def generation_access(self, header, now=time.monotonic):
        """(status, code, message, allowed_ids) for GET /v1/task-capabilities with a non-assessment bearer. `allowed_ids` is a frozenset on 200 and
        None otherwise. A rejected key is refused from the negative cache for KEY_CACHE_TTL_S; an unreachable LiteLLM is a 503 and is never cached
        and never answered with the full document. The key and its HMAC are never logged or returned."""
        presented = header[len("Bearer "):].strip() if isinstance(header, str) and header.startswith("Bearer ") else ""
        if not presented or len(presented) > KEY_MAX_CHARS:
            return 401, E_UNAUTHENTICATED, "a Bearer token is required", None
        ident = self._key_id(presented)
        with self._key_lock:
            hit = self._key_cache.get(ident)
            if hit is not None and hit[1] > now():
                self._key_cache.move_to_end(ident)
                if hit[0] is None:
                    return 401, E_UNAUTHENTICATED, "the key is not accepted by the gateway", None
                return 200, "", "", hit[0]
            if hit is not None:
                del self._key_cache[ident]
        if not self._key_slots.acquire(blocking=False):
            return 429, E_RATE_LIMITED, "too many key checks are in flight", None
        try:
            outcome = self._check_key(presented)
        finally:
            self._key_slots.release()
        if outcome == "down":
            return 503, E_ASSESSMENT_UNAVAILABLE, "the gateway could not check the key", None
        with self._key_lock:
            self._key_cache[ident] = (None if outcome == "denied" else outcome, now() + KEY_CACHE_TTL_S)
            self._key_cache.move_to_end(ident)
            while len(self._key_cache) > KEY_CACHE_MAX:
                self._key_cache.popitem(last=False)
        if outcome == "denied":
            return 401, E_UNAUTHENTICATED, "the key is not accepted by the gateway", None
        return 200, "", "", outcome

    def _check_key(self, key):
        """One loopback `GET <litellm>/v1/models` with the key: a frozenset of model ids, `"denied"` (401/403) or `"down"` (anything else)."""
        request = urllib.request.Request(self.litellm_base + "/v1/models", headers={"Authorization": "Bearer " + key})
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=KEY_CHECK_TIMEOUT_S) as response:
                if response.status != 200:
                    return "down"
                data = json.loads(response.read(1024 * 1024).decode("utf-8")).get("data")
            if not isinstance(data, list):
                return "down"
            return frozenset(row["id"] for row in data if isinstance(row, dict) and isinstance(row.get("id"), str))
        except urllib.error.HTTPError as error:
            return "denied" if error.code in (401, 403) else "down"
        except Exception:                                  # noqa: BLE001 - unreachable, timeout, bad body: never the full document
            return "down"

    def filter_cards(self, document, allowed):
        """The card document restricted to the lanes `allowed` names and without gated lanes; `publicModels` restricted to `allowed` ids."""
        gated = set(self.gated_lanes())
        # A `-paid` variant is gated for everyone but the key whose own model list names it: the gateway gives such a list to the paid client key
        # alone (`paid_variant_gate` refuses every other caller), so the list is the proof - `/key/info` is not open to a non-admin key.
        def shown(name, card):
            variant = isinstance(card, dict) and card.get("variantOf")
            return name in allowed and (name not in gated or (bool(variant) and name.endswith("-paid"))) and (not variant or variant not in gated)
        lanes = {name: card for name, card in (document.get("lanes") or {}).items() if shown(name, card)}
        out = dict(document)
        out["lanes"] = lanes
        out["publicModels"] = [row for row in document.get("publicModels") or []
                               if isinstance(row, dict) and row.get("id") in allowed]
        return out

    def analyze_bounded(self, payload, deadline_s):
        """(status, code, message, body_bytes_or_None) under the shared slot and the deadline.
        Non-blocking acquire: over the bound is a 429 with no queueing. The slot is released in
        the worker's `finally` - so a 504 answers the client but the slot stays held until the
        analysis actually finishes, and it is released exactly once."""
        if not self.slots.acquire(blocking=False):
            return 429, E_RATE_LIMITED, "too many analyses are in flight", None
        future = self.pool.submit(self._analyze_release, payload)
        try:
            return future.result(timeout=deadline_s)
        except FutureTimeout:
            # the worker keeps running and releases the slot itself when it finishes
            return 504, E_DEADLINE_EXCEEDED, "the analysis exceeded the server deadline", None

    def _analyze_release(self, payload):
        try:
            document = self.analyzer(payload)
            body = json.dumps(document, ensure_ascii=False).encode("utf-8")
            if len(body) > self.max_response_bytes:
                return 503, E_ASSESSMENT_UNAVAILABLE, "the document exceeds the response budget", None
            return 200, "", "", body
        except RecursionRefused:
            return 400, E_RECURSION_REFUSED, "a task that names this endpoint is not analyzed", None
        except ta.ClassifierUnavailable as err:
            return 503, E_CLASSIFIER_UNAVAILABLE, str(err)[:300], None
        except ta.InputError as err:
            return 400, _classify_error(str(err)), str(err)[:300], None
        except Exception:                                  # noqa: BLE001 - a refusal, never a crash
            return 503, E_ASSESSMENT_UNAVAILABLE, "the engine failed; nothing was analyzed", None
        finally:
            self.slots.release()


    def capability_payload(self, build, now=time.monotonic):
        """The serialized capability snapshot, cached in-process for TASK_CAPABILITIES_CACHE_SEC
        (default 30, 0 disables). Failures are never cached. Callers authenticate first."""
        try:
            ttl = float(_setting("TASK_CAPABILITIES_CACHE_SEC", 30))
        except (TypeError, ValueError):
            ttl = 30.0
        with self._cap_lock:
            cached = self._cap_cache
            if ttl > 0 and cached is not None and 0 <= now() - cached[0] < ttl:
                return cached[1]
            payload = json.dumps(build(), ensure_ascii=False).encode("utf-8")
            self._cap_cache = (now(), payload) if ttl > 0 else None
            return payload


class AssessmentRequestHandler(BaseHTTPRequestHandler):
    """One handler, one path. Everything else is a 404 (no redirects, no discovery)."""

    server_version = "free-llm-task-assessment/1"
    protocol_version = "HTTP/1.1"
    door = None                                           # set by the server factory

    def log_message(self, fmt, *args):      # no request logging (no bodies, no secrets)
        pass

    def _send(self, status, payload, close=False, extra_headers=None):
        if not isinstance(payload, (bytes, bytearray)):
            payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(payload) > self.door.max_response_bytes:
            payload = payload[: self.door.max_response_bytes]
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            # the caller aborted: the analysis either happened or the wait ended; there is
            # nothing to report to a closed socket
            self.close_connection = True

    def _source_refused(self, request_id):
        """403 for a source that is not admitted, answered before the path, the headers' content or the body are looked at."""
        if self.door.source_allowed(self.client_address[0]):
            return False
        self._error(403, E_FORBIDDEN, "this source address is not admitted", request_id)
        return True

    def _error(self, status, code, message, request_id):
        # close=True: an early refusal (413 before the body is read, 401/403 before analysis)
        # leaves the socket mid-stream; closing it is the only way to keep the client clean.
        self._send(status, {"error": {"code": code, "message": message,
                                      "request_id": request_id}}, close=True)

    def do_POST(self):
        request_id = secrets.token_hex(12)
        if self._source_refused(request_id):
            return
        route = self.path.split("?", 1)[0]
        if route == op_store.PATH:
            self._post_problems(request_id)
            return
        if route != ALLOWED_PATH:
            self._error(404, E_INVALID_REQUEST, "not found", request_id)
            return
        # auth first: a refusal ANSWERS the request, so the handler stops after it - the engine
        # is never called after a 401/403/503, and never called twice for one request
        auth = self.door.authorized(self.headers.get("Authorization"))
        if auth is not None:
            status, code, message = auth
            self._error(status, code, message, request_id)
            return
        # transport: strict JSON, no redirects
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._error(415, E_UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json",
                        request_id)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, E_INVALID_REQUEST, "missing or invalid Content-Length", request_id)
            return
        if length <= 0:
            self._error(400, E_INVALID_REQUEST, "a request body is required", request_id)
            return
        if length > self.door.max_request_bytes:
            # refused BEFORE the body is read, then the socket is closed (close=True) so the
            # unread body does not corrupt a keep-alive connection
            self._error(413, E_PAYLOAD_TOO_LARGE, "the request is over the byte bound",
                        request_id)
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, E_INVALID_REQUEST, "the body is not valid JSON", request_id)
            return
        try:
            payload = _validate_integration(body)
        except RecursionRefused:
            self._error(400, E_RECURSION_REFUSED,
                        "a task that names this endpoint is not analyzed", request_id)
            return
        except ValueError as err:
            self._error(400, E_INVALID_REQUEST, str(err), request_id)
            return
        # the deadline is on the whole analysis, run on the shared pool under the shared slot
        deadline = (self.door.auto_deadline if payload["mode"] in ("auto", "llm", "model")
                    else self.door.heuristic_deadline)
        status, code, message, document = self.door.analyze_bounded(payload, deadline)
        if status == 200:
            self._send(200, document, extra_headers={"X-Request-Id": request_id})
        else:
            self._error(status, code, message, request_id)


    def _post_problems(self, request_id):
        """POST /v1/orchestrate-problems: the plugin's problems journal. Same auth (the assessment token) and transport rules as the
        assessment; the request bound is its own and is checked before the body is read."""
        auth = self.door.authorized(self.headers.get("Authorization"))
        if auth is not None:
            self._error(*auth, request_id)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._error(415, E_UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json", request_id)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, E_INVALID_REQUEST, "missing or invalid Content-Length", request_id)
            return
        if length <= 0:
            self._error(400, E_INVALID_REQUEST, "a request body is required", request_id)
            return
        if length > self.door.max_problems_bytes:
            self._error(413, E_PAYLOAD_TOO_LARGE, "the request is over the byte bound", request_id)
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, E_INVALID_REQUEST, "the body is not valid JSON", request_id)
            return
        try:
            client, problems, skipped = op_store.validate(body)
        except ValueError as err:
            self._error(400, E_INVALID_REQUEST, str(err)[:300], request_id)
            return
        try:
            self.door.problems.append(client, problems)
        except OSError:
            self._error(503, E_ASSESSMENT_UNAVAILABLE, "the problems store is unavailable", request_id)
            return
        self._send(200, {"accepted": len(problems), "skipped": skipped}, extra_headers={"X-Request-Id": request_id})

    def _get_problems(self, request_id, query):
        """GET /v1/orchestrate-problems?limit=N: the folded entries, newest first. Same auth as the assessment (the assessment token)."""
        auth = self.door.authorized(self.headers.get("Authorization"))
        if auth is not None:
            self._error(*auth, request_id)
            return
        try:
            limit = op_store.parse_limit(query)
        except ValueError as err:
            self._error(400, E_INVALID_REQUEST, str(err), request_id)
            return
        try:
            document = self.door.problems.document(limit, self.door.max_response_bytes)
        except OSError:
            self._error(503, E_ASSESSMENT_UNAVAILABLE, "the problems store is unavailable", request_id)
            return
        self._send(200, document, extra_headers={"X-Request-Id": request_id})

    def do_GET(self):
        request_id = secrets.token_hex(12)
        if self._source_refused(request_id):
            return
        if self.path.split("?", 1)[0] == op_store.PATH:
            self._get_problems(request_id, self.path.partition("?")[2])
            return
        if self.path != CAPABILITIES_PATH:
            self._error(404, E_INVALID_REQUEST, "not found", request_id)
            return
        header = self.headers.get("Authorization")
        auth = self.door.authorized(header)
        allowed = None
        if auth is not None:
            # not the assessment token: a bearer may still be a client's generation key (cards only, filtered to its lanes)
            if isinstance(header, str) and header.startswith("Bearer ") and header[len("Bearer "):].strip():
                status, code, message, allowed = self.door.generation_access(header)
                if allowed is None:
                    self._error(status, code, message, request_id)
                    return
            else:
                self._error(*auth, request_id)
                return
        try:
            from task_capabilities import read_snapshot
            payload = self.door.capability_payload(read_snapshot)
            if allowed is not None:
                payload = json.dumps(self.door.filter_cards(json.loads(payload.decode("utf-8")), allowed),
                                     ensure_ascii=False).encode("utf-8")
            if len(payload) > self.door.max_response_bytes:
                self._error(503, E_ASSESSMENT_UNAVAILABLE, "capability response exceeds the byte bound", request_id)
                return
        except Exception:
            self._error(503, E_ASSESSMENT_UNAVAILABLE, "gateway capability data is unavailable", request_id)
            return
        self._send(200, payload)


def _build_handler(door):
    # one handler class per door, so a test's servers keep separate doors
    return type("_BoundHandler", (AssessmentRequestHandler,), {"door": door})


class AssessmentServer:
    """The server the tool runs. Bind, serve, stop cleanly."""

    def __init__(self, host, port, token=None, max_request_bytes=DEFAULT_MAX_REQUEST_BYTES,
                 max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,
                 heuristic_deadline=DEFAULT_HEURISTIC_DEADLINE_S,
                 auto_deadline=DEFAULT_AUTO_DEADLINE_S, max_inflight=DEFAULT_MAX_INFLIGHT,
                 analyzer=None, litellm_base=None, gated_lanes=None, allow=None,
                 problems_file=None, max_problems_bytes=op_store.MAX_BODY_BYTES):
        self.door = Door(host=host, allow=allow, token=token, max_request_bytes=max_request_bytes,
                         problems_file=problems_file, max_problems_bytes=max_problems_bytes,
                         max_response_bytes=max_response_bytes,
                         heuristic_deadline=heuristic_deadline,
                         auto_deadline=auto_deadline, max_inflight=max_inflight,
                         analyzer=analyzer, litellm_base=litellm_base, gated_lanes=gated_lanes)
        self.httpd = ThreadingHTTPServer((host, port), _build_handler(self.door))
        self.httpd.daemon_threads = True
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def serve_forever(self):
        self.httpd.serve_forever()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.door.pool.shutdown(wait=False, cancel_futures=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default=str(_setting("ASSESSMENT_HOST", "127.0.0.1")))
    ap.add_argument("--port", type=int, default=int(_setting("ASSESSMENT_PORT", 4100)))
    ap.add_argument("--token", help="the assessment bearer token (else from the host setting)")
    ap.add_argument("--max-request-bytes", type=int, default=DEFAULT_MAX_REQUEST_BYTES)
    ap.add_argument("--max-response-bytes", type=int, default=DEFAULT_MAX_RESPONSE_BYTES)
    ap.add_argument("--heuristic-deadline", type=float, default=DEFAULT_HEURISTIC_DEADLINE_S)
    ap.add_argument("--auto-deadline", type=float, default=DEFAULT_AUTO_DEADLINE_S)
    ap.add_argument("--max-inflight", type=int, default=DEFAULT_MAX_INFLIGHT)
    ap.add_argument("--check", action="store_true",
                    help="print the resolved configuration (no secret) and exit")
    credentials = ap.add_mutually_exclusive_group()
    credentials.add_argument("--provision-token", action="store_true",
                             help="create the default token if needed, without printing it")
    credentials.add_argument("--export-token", action="store_true",
                             help="emit the configured token to an authorized local caller")
    credentials.add_argument("--rotate-token", action="store_true",
                             help="rotate only the default managed token file; service restart and client reconnect required")
    args = ap.parse_args()

    if args.rotate_token and (args.check or args.token is not None):
        ap.error("--rotate-token cannot be combined with --check or --token")

    if args.provision_token or args.export_token or args.rotate_token:
        try:
            if args.provision_token:
                _provision_token()
            elif args.rotate_token:
                _rotate_token()
                print("default assessment token rotated; restart task-assessment-http and reconnect all clients", file=sys.stderr)
            else:
                token = _token_from_host()
                if not token:
                    raise ValueError("no assessment token is configured")
                print(token)
            return 0
        except (OSError, ValueError, TimeoutError) as error:
            print("task-assessment-http: %s" % error, file=sys.stderr)
            return 1

    try:
        server = AssessmentServer(args.host, args.port, **{"token": args.token},
                                  max_request_bytes=args.max_request_bytes,
                                  max_response_bytes=args.max_response_bytes,
                                  heuristic_deadline=args.heuristic_deadline,
                                  auto_deadline=args.auto_deadline,
                                  max_inflight=args.max_inflight)
    except ValueError as error:
        print("task-assessment-http: %s" % error, file=sys.stderr)
        return 1
    if args.check:
        print(json.dumps({
            "path": ALLOWED_PATH,
            "problems_path": op_store.PATH,
            "problems_store": server.door.problems.path,
            "host": args.host, "port": args.port,
            "allow": [str(n) for n in server.door.allow_nets],
            "auth_configured": server.door.token is not None,
            "max_request_bytes": args.max_request_bytes,
            "max_response_bytes": args.max_response_bytes,
            "heuristic_deadline_s": args.heuristic_deadline,
            "auto_deadline_s": args.auto_deadline,
            "max_inflight": server.door.max_inflight,
            "schema_version": ta.SCHEMA_VERSION,
            "policy_version": ta.POLICY_VERSION,
        }, ensure_ascii=False, indent=2))
        return 0
    print("task-assessment-http listening on %s:%d path %s (auth %s, in-flight %d)"
          % (args.host, args.port, ALLOWED_PATH,
             "configured" if server.door.token is not None else "ABSENT - failing closed",
             server.door.max_inflight),
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
