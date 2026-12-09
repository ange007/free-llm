# -*- coding: utf-8 -*-
"""The central collector of the fl-orchestrate "problems journal": the store behind `POST /v1/orchestrate-problems`
and `GET /v1/orchestrate-problems` on the Task Assessment door (`task_assessment_http`).

The OpenCode plugin records the problems the orchestrator and its stage agents meet (something did not start, did not
recover, hit a limit, was refused, had no access, got a gateway error) and, best effort, sends a folded entry here at most
once per fingerprint per hour. This module only validates, appends, folds and lists; it holds no network code.

* shape     `{"schema": 1, "client": {"name", "version", "platform", "machine"}, "problems": [ {...} ]}`; at most
            MAX_PROBLEMS_PER_POST problems, every text bounded, the fingerprint a 16-hex digest made by the client (kind +
            code + normalized message). The client never sends a user name, host name or path (the machine is a random per-install id);
            this side still replaces credential-shaped text and refuses nothing else it does not understand.
* store     one JSONL file next to the door's other state (the etc directory, the one place the unit may write), one line
            per received problem, written under a path lock with an fsync. When the file passes COMPACT_BYTES it is folded
            into one line per fingerprint (newest MAX_FINGERPRINTS kept) and replaced atomically.
* rows      a batch is accepted row by row: a valid row is stored, an invalid one is skipped, the answer carries both counts
            (only a bad envelope, or a batch with no valid row at all, is refused).
* fold      by fingerprint: count (sum of the clients' new occurrences), firstSeen (earliest), lastSeen (latest), up to
            three example run ids, up to MAX_MACHINES distinct hashed machines, the latest message and proposal.
"""
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _base in (HERE, "/usr/local/lib/free-llm", "/etc/litellm"):
    if os.path.isdir(_base) and _base not in sys.path:
        sys.path.append(_base)

import filestore                                          # noqa: E402

try:
    import env as _env                                    # noqa: E402  (lib/env.py: the one setting reader)
except ImportError:
    _env = None

PATH = "/v1/orchestrate-problems"
MAX_BODY_BYTES = 64 * 1024            # the request bound (checked before the body is read)
MAX_PROBLEMS_PER_POST = 50
MAX_MESSAGE_CHARS = 300
MAX_SUGGESTION_CHARS = 300
MAX_FINGERPRINTS = 1000
MAX_STAGE_FINGERPRINTS = 200          # stage-reported entries are capped apart, so they cannot push real problems out
MAX_MACHINES = 50
MAX_EXAMPLES = 3
COMPACT_BYTES = 2 * 1024 * 1024
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SOURCES = ("runner", "stage", "setup")

_FINGERPRINT = re.compile(r"^[0-9a-f]{16}$")
_WORD = re.compile(r"^[a-z][a-z_]{0,23}$")
_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_NAME = re.compile(r"^[^\x00-\x1f\x7f<>\"'`\\]{1,80}$")      # lane, model and run ids: any printable text (a client-truncated one ends in the ellipsis)
_MACHINE = re.compile(r"^[0-9a-f]{8,64}$")
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRETS = [re.compile(p, re.I) for p in (
    r"\bBEGIN [A-Z ]*PRIVATE KEY\b", r"\bsk-[A-Za-z0-9_-]{20,}\b", r"\bgh[pousr]_[A-Za-z0-9]{16,}\b", r"\bAKIA[0-9A-Z]{16}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", r"\bAIza[0-9A-Za-z_-]{30,}\b",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b",
    r"Authorization:\s*Bearer\s+\S{16,}", r"api[_-]?key\s*[:=]\s*\S{16,}")]
REDACTED = "[redacted: credential-shaped text]"


def store_path():
    """The journal file: ORCHESTRATE_PROBLEMS_FILE, else `orchestrate-problems.jsonl` in the etc directory (the door's own
    writable state, beside the assessment token)."""
    configured = _env.setting("ORCHESTRATE_PROBLEMS_FILE") if _env else os.environ.get("ORCHESTRATE_PROBLEMS_FILE")
    if configured:
        return str(configured)
    etc_dir = _env.etc_dir() if _env else os.environ.get("FREE_LLM_ETC") or "/etc/litellm"
    return os.path.join(etc_dir, "orchestrate-problems.jsonl")


def _text(value, limit, name, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError("`%s` must be a string" % name)
    value = _CONTROL.sub(" ", value).strip()
    if required and not value:
        raise ValueError("`%s` must not be empty" % name)
    if any(pattern.search(value) for pattern in _SECRETS):
        return REDACTED
    return value[:limit]


def _word(value, pattern, name, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError("`%s` is missing or malformed" % name)
    return value


def _stamp(value, name):
    if not isinstance(value, str) or not _STAMP.match(value):
        raise ValueError("`%s` must be an ISO UTC time like 2026-11-25T10:00:00Z" % name)
    return value


def validate(body):
    """(client, [valid problem, ...], skipped) from a decoded request body. ValueError when the envelope is bad or no row is valid;
    one bad row only counts in `skipped`."""
    if not isinstance(body, dict):
        raise ValueError("the request must be a JSON object")
    if body.get("schema") != 1:
        raise ValueError("`schema` must be 1")
    client = body.get("client")
    if not isinstance(client, dict):
        raise ValueError("`client` must be an object")
    clean_client = {
        "name": _text(client.get("name"), 40, "client.name", True),
        "version": _text(client.get("version"), 32, "client.version", True),
        "platform": _text(client.get("platform"), 32, "client.platform", True),
        "machine": _word(client.get("machine"), _MACHINE, "client.machine"),
    }
    problems = body.get("problems")
    if not isinstance(problems, list) or not problems:
        raise ValueError("`problems` must be a non-empty array")
    if len(problems) > MAX_PROBLEMS_PER_POST:
        raise ValueError("`problems` may carry at most %d items" % MAX_PROBLEMS_PER_POST)
    clean = []
    first_error = None
    for index, item in enumerate(problems):
        try:
            clean.append(_row(item, index))
        except ValueError as err:
            first_error = first_error or err
    if not clean:
        raise first_error
    return clean_client, clean, len(problems) - len(clean)


def _row(item, index):
    if not isinstance(item, dict):
        raise ValueError("problems[%d] must be an object" % index)
    count = item.get("count", 1)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100000:
        raise ValueError("problems[%d].count must be an integer 1..100000" % index)
    source = item.get("source", "runner")
    if source not in SOURCES:
        raise ValueError("problems[%d].source must be one of %s" % (index, ", ".join(SOURCES)))
    examples = item.get("examples", [])
    if not isinstance(examples, list) or len(examples) > MAX_EXAMPLES or not all(isinstance(e, str) and _NAME.match(e) for e in examples):
        raise ValueError("problems[%d].examples must be up to %d run ids" % (index, MAX_EXAMPLES))
    row = {
        "fp": _word(item.get("fingerprint"), _FINGERPRINT, "problems[%d].fingerprint" % index),
        "kind": _word(item.get("kind"), _WORD, "problems[%d].kind" % index),
        "code": _word(item.get("code"), _CODE, "problems[%d].code" % index),
        "message": _text(item.get("message"), MAX_MESSAGE_CHARS, "problems[%d].message" % index, True),
        "source": source,
        "count": count,
        "firstSeen": _stamp(item.get("firstSeen"), "problems[%d].firstSeen" % index),
        "lastSeen": _stamp(item.get("lastSeen"), "problems[%d].lastSeen" % index),
        "examples": list(examples),
    }
    suggestion = _text(item.get("suggestion"), MAX_SUGGESTION_CHARS, "problems[%d].suggestion" % index)
    if suggestion:
        row["suggestion"] = suggestion
    for key in ("role", "lane", "model"):
        value = item.get(key)
        if value is not None:
            row[key] = _word(value, _NAME, "problems[%d].%s" % (index, key))
    return row


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row_machines(row):
    machines = row.get("machines")
    if isinstance(machines, list):
        return [m for m in machines if isinstance(m, str)]
    machine = row.get("machine")
    return [machine] if isinstance(machine, str) else []


def fold(rows):
    """{fingerprint: entry} from event rows (a compacted row carries `count` and `machines` already)."""
    out = {}
    for row in rows:
        fp = row.get("fp")
        if not isinstance(fp, str):
            continue
        count = row.get("count") if isinstance(row.get("count"), int) and row.get("count") > 0 else 1
        first = row.get("firstSeen") or row.get("ts") or ""
        last = row.get("lastSeen") or row.get("ts") or ""
        entry = out.get(fp)
        if entry is None:
            entry = out[fp] = {"fingerprint": fp, "kind": row.get("kind"), "code": row.get("code"), "message": row.get("message"),
                               "count": 0, "firstSeen": first, "lastSeen": last, "examples": [], "machines": [],
                               "source": row.get("source", "runner")}
        entry["count"] += count
        if first and (not entry["firstSeen"] or first < entry["firstSeen"]):
            entry["firstSeen"] = first
        if last >= entry["lastSeen"]:
            entry["lastSeen"] = last
            entry["message"] = row.get("message") or entry["message"]
            for key in ("role", "lane", "model", "version", "platform"):
                if row.get(key):
                    entry[key] = row[key]
        # the proposal of the newest row of THIS fingerprint that has one
        if row.get("suggestion") and (not entry.get("suggestion") or last >= entry.get("_suggestion_at", "")):
            entry["suggestion"] = row["suggestion"]
            entry["_suggestion_at"] = last
        for example in row.get("examples") or []:
            if isinstance(example, str):
                entry["examples"] = [e for e in entry["examples"] if e != example] + [example]
        entry["examples"] = entry["examples"][-MAX_EXAMPLES:]
        for machine in _row_machines(row):
            if machine not in entry["machines"] and len(entry["machines"]) < MAX_MACHINES:
                entry["machines"].append(machine)
    for entry in out.values():
        entry.pop("_suggestion_at", None)
    return out


def select_kept(entries, max_fingerprints, max_stage):
    """The entries a compaction keeps: real problems first (count desc, then newest), stage-reported ones only in the room left and
    at most max_stage; a quiet old low-count entry goes before a busy one."""
    def rank(e):
        return (e["count"], e["lastSeen"])
    real = sorted((e for e in entries if e.get("source") != "stage"), key=rank, reverse=True)[:max_fingerprints]
    stage = sorted((e for e in entries if e.get("source") == "stage"), key=rank, reverse=True)
    stage = stage[:max(0, min(max_stage, max_fingerprints - len(real)))]
    return sorted(real + stage, key=lambda e: e["lastSeen"], reverse=True)


class Store(object):
    """The journal file. Every method is safe to call from the door's handler threads (the path lock serializes writers)."""

    def __init__(self, path=None, compact_bytes=COMPACT_BYTES, max_fingerprints=MAX_FINGERPRINTS, max_stage=None):
        self.path = path or store_path()
        self.max_stage = MAX_STAGE_FINGERPRINTS if max_stage is None else max_stage
        self.compact_bytes = compact_bytes
        self.max_fingerprints = max_fingerprints

    def append(self, client, problems):
        """Append one event row per problem under the path lock (one fsync'd write each); compact when the file is over its cap."""
        received = _now()
        if not os.path.exists(self.path):                  # created private (0600) from the start
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
        for problem in problems:
            row = dict(problem)
            row.update({"ts": received, "machine": client["machine"], "version": client["version"], "platform": client["platform"]})
            filestore.append_jsonl(self.path, row)
        try:
            if os.path.getsize(self.path) > self.compact_bytes:
                self.compact()
        except OSError:
            pass

    def compact(self):
        """Fold the file to one row per fingerprint (the newest max_fingerprints) and replace it atomically."""
        with filestore.path_lock(self.path):
            entries = select_kept(list(fold(filestore.read_jsonl(self.path)).values()), self.max_fingerprints, self.max_stage)
            lines = []
            for e in entries:
                row = {"fp": e["fingerprint"], "ts": e["lastSeen"], "kind": e["kind"], "code": e["code"], "message": e["message"],
                       "source": e["source"], "count": e["count"], "firstSeen": e["firstSeen"], "lastSeen": e["lastSeen"],
                       "examples": e["examples"], "machines": e["machines"]}
                for key in ("suggestion", "role", "lane", "model", "version", "platform"):
                    if e.get(key):
                        row[key] = e[key]
                lines.append(json.dumps(row, ensure_ascii=False))
            filestore.atomic_write(self.path, "".join(line + "\n" for line in lines), mode=0o600, keep=False)

    def entries(self, limit=DEFAULT_LIMIT):
        """The folded entries, newest (lastSeen) first."""
        rows = sorted(fold(filestore.read_jsonl(self.path)).values(), key=lambda e: (e["lastSeen"], e["count"]), reverse=True)
        out = []
        for entry in rows[:max(1, min(int(limit), MAX_LIMIT))]:
            shown = dict(entry)
            shown["machines"] = len(entry["machines"])
            out.append(shown)
        return out, len(rows)

    def document(self, limit, max_bytes):
        """The GET answer as bytes: `{"problems": [...], "total": N}`, trimmed from the oldest end to fit `max_bytes`."""
        entries, total = self.entries(limit)
        while True:
            body = json.dumps({"problems": entries, "total": total, "returned": len(entries)}, ensure_ascii=False).encode("utf-8")
            if len(body) <= max_bytes or not entries:
                return body
            entries = entries[:max(0, len(entries) - max(1, len(entries) // 10))]


def parse_limit(query):
    """`limit=N` from a query string -> int in 1..MAX_LIMIT (default DEFAULT_LIMIT); ValueError on a malformed value."""
    for part in str(query or "").split("&"):
        if part.startswith("limit="):
            value = part[len("limit="):]
            if not value.isdigit() or not 1 <= int(value) <= 100000:
                raise ValueError("`limit` must be a positive integer")
            return min(int(value), MAX_LIMIT)
    return DEFAULT_LIMIT
