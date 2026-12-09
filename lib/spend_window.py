# -*- coding: utf-8 -*-
"""One reader of the gateway's spend log for every tool: the narrow columns of the calls in a window, behind one call.

    spend_window(columns, since, until=None, key_alias=None)   ->  [{column: value}] in start order

The log ("LiteLLM_SpendLogs") is wide - 167,000 rows were 914 MB on one busy gateway, 451 MB of it the metadata JSON, 361 MB of that
LiteLLM's own model map - and its readers want a few columns of a few thousand calls. This module names those columns once (`COLUMNS`) and
reads them one way: from the database where the gateway's DATABASE_URL is readable (the gateway host: one index range on "startTime", the
URL's password in psql's environment, never on a command line), else through the narrow route this module serves on the gateway host
(`serve`, behind an endpoint of the gateway host's own: a host with the route's address and a root-only token), else through the gateway's management route
`/spend/logs/v2` (paged, the same rows mapped to the same columns, but the gateway reads the wide row for it). The plan replay's narrow copy of a window is made from the same
definitions (`copy_select_sql`), so what a replay can read is what this module serves.

Times are UTC. `start_us`, `end_us` are the row's instants in integer microseconds since the epoch (exact: a difference of two is the
request's duration to the microsecond, as the database computes it); `startTime`, `endTime` the same as float seconds. Standard library only.
Nothing here names a provider, a model or a lane.
"""
import datetime
import importlib
import json
import os
import subprocess
import urllib.parse

import env                             # the one reader of a host setting: environment, then hooks.env
import identity                        # the provider column is named there and read nowhere else

SPEND_TABLE = '"LiteLLM_SpendLogs"'
ENV_FILE = os.environ.get("SPEND_WINDOW_ENV") or "/etc/litellm/.env"
PAGE_SIZE = 1000                       # rows a page of the management route (a reader asks the same)
MAX_PAGES = 200


def _us(column):
    return '(extract(epoch from %s) * 1000000)::bigint' % column


# logical name -> (SQL expression over the log's own row, reader of one `/spend/logs/v2` row)
def _meta(row):
    meta = row.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = None
    return meta if isinstance(meta, dict) else {}


def _stamp_us(value):
    """Integer microseconds of an ISO stamp of the route (`2026-11-03T21:58:01.123000`, with or without a zone: UTC), or None."""
    if not value:
        return None
    text = str(value).replace("Z", "+00:00").replace(" ", "T")
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    delta = when - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def _plain(name, column=None):
    column = column or name
    return (column, lambda row, _n=name: row.get(_n))


COLUMNS = {
    "request_id": _plain("request_id"), "call_type": _plain("call_type"), "spend": _plain("spend"), "total_tokens": _plain("total_tokens"),
    "prompt_tokens": _plain("prompt_tokens"), "completion_tokens": _plain("completion_tokens"), "model": _plain("model"), "model_id": _plain("model_id"),
    "model_group": _plain("model_group"), identity.PROVIDER_FIELD: _plain(identity.PROVIDER_FIELD), "api_base": _plain("api_base"),
    "user": _plain("user", '"user"'), "status": ("status", lambda row: row.get("status") or _meta(row).get("status")),
    "session_id": _plain("session_id"), "end_user": _plain("end_user"), "request_duration_ms": _plain("request_duration_ms"),
    "start_us": (_us('"startTime"'), lambda row: _stamp_us(row.get("startTime"))),
    "end_us": (_us('"endTime"'), lambda row: _stamp_us(row.get("endTime"))),
    "completion_start_us": (_us('"completionStartTime"'), lambda row: _stamp_us(row.get("completionStartTime"))),
    "startTime": ('extract(epoch from "startTime")::float8', lambda row: (_stamp_us(row.get("startTime")) or 0) / 1e6 if row.get("startTime") else None),
    "endTime": ('extract(epoch from "endTime")::float8', lambda row: (_stamp_us(row.get("endTime")) or 0) / 1e6 if row.get("endTime") else None),
    "key_alias": ("metadata->>'user_api_key_alias'", lambda row: _meta(row).get("user_api_key_alias")),
    "spend_logs_metadata": ("metadata->'spend_logs_metadata'", lambda row: _meta(row).get("spend_logs_metadata")),
    "error_information": ("metadata->'error_information'", lambda row: _meta(row).get("error_information")),
    "error_class": ("metadata->'error_information'->>'error_class'", lambda row: (_meta(row).get("error_information") or {}).get("error_class")),
    "error_code": ("metadata->'error_information'->>'error_code'", lambda row: (_meta(row).get("error_information") or {}).get("error_code")),
    "cached_tokens": ("metadata->'usage_object'->'prompt_tokens_details'->>'cached_tokens'",
                      lambda row: (((_meta(row).get("usage_object") or {}).get("prompt_tokens_details") or {}).get("cached_tokens"))),
}

# ---------------------------------------------------------------------------------------------- the narrow copy (the plan replay's)
# What a copy of the log keeps for readers that run their own SQL over it: the columns they name, and of metadata the keys they read
# (whole) and of `usage_object` the one value read. The rest of metadata is ~90% of its size.
COPIED_COLUMNS = ("request_id", "call_type", "api_key", "spend", "total_tokens", "prompt_tokens", "completion_tokens", '"startTime"',
                  '"endTime"', '"completionStartTime"', "model", "model_id", "model_group", identity.PROVIDER_FIELD, "api_base", '"user"',
                  "status", "request_duration_ms", "end_user", "session_id", "request_tags", "mcp_namespaced_tool_name")
NOT_COPIED = ("messages", "response", "proxy_server_request", "cache_hit", "cache_key", "team_id", "requester_ip_address", "agent_id",
              "organization_id", "created_at", "updated_at")
METADATA_KEYS = ("spend_logs_metadata", "error_information", "user_api_key_alias")
METADATA_PATHS = (("usage_object", "prompt_tokens_details", "cached_tokens"),)


def stamp(epoch):
    """`2026-11-03 21:58:00.000000`: an epoch as the log's naive-UTC timestamp, to the microsecond."""
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def metadata_sql():
    """The narrow metadata: an object of METADATA_KEYS (as they are, a JSON null kept) and METADATA_PATHS (that value only); a NULL or a
    non-object metadata as it is."""
    keys = ", ".join("'%s'" % key for key in METADATA_KEYS)
    narrow = "(SELECT coalesce(jsonb_object_agg(key, value), '{}'::jsonb) FROM jsonb_each(metadata) WHERE key IN (%s))" % keys
    for path in METADATA_PATHS:
        value = "metadata" + "".join("->'%s'" % part for part in path)
        nested = "to_jsonb(%s)" % value
        for depth in range(len(path) - 1, 0, -1):
            nested = "jsonb_build_object('%s', %s)" % (path[depth], nested)
        narrow = "(%s || CASE WHEN %s IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('%s', %s) END)" % (narrow, value, path[0], nested)
    return "CASE WHEN jsonb_typeof(metadata) = 'object' THEN %s ELSE metadata END" % narrow


def window_where(since, until=None, key_alias=None):
    """The rows that started in [since, until), of one key alias when given: an index range on "startTime"."""
    out = '"startTime" >= TIMESTAMP \'%s\'' % stamp(since)
    if until is not None:
        out += ' AND "startTime" < TIMESTAMP \'%s\'' % stamp(until)
    if key_alias:
        out += " AND metadata->>'user_api_key_alias' = '%s'" % str(key_alias).replace("'", "''")
    return out


def copy_select_sql(start, end, table=SPEND_TABLE):
    """The SELECT a narrow copy of the rows that started in [start, end] is made of (`CREATE TABLE ... AS`), its columns named as the log's."""
    return ('SELECT %s, %s AS metadata FROM %s WHERE "startTime" >= TIMESTAMP \'%s\' AND "startTime" <= TIMESTAMP \'%s\''
            % (", ".join(COPIED_COLUMNS), metadata_sql(), table, stamp(start)[:-3], stamp(end)[:-3]))


# ---------------------------------------------------------------------------------------------- the one read
def select_sql(columns, since, until=None, key_alias=None, table=SPEND_TABLE):
    """The one statement of a database read: a JSON array of [values in `columns` order] per row, in start order."""
    unknown = [name for name in columns if name not in COLUMNS]
    if unknown:
        raise ValueError("spend_window has no column %s" % ", ".join(unknown))
    values = ", ".join(COLUMNS[name][0] for name in columns)
    return ('SELECT coalesce(json_agg(json_build_array(%s) ORDER BY "startTime", request_id), \'[]\'::json) FROM %s WHERE %s'
            % (values, table, window_where(since, until, key_alias)))


def database_env(path=None):
    """PG* variables for the log from DATABASE_URL (the environment's, else the gateway's environment file), or None. Never printed."""
    url = os.environ.get("DATABASE_URL") or ""
    if not url:
        try:
            with open(path or ENV_FILE, encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("DATABASE_URL="):
                        url = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            return None
    if not url:
        return None
    parts = urllib.parse.urlparse(url)
    env = {}
    for name, value in (("PGHOST", parts.hostname), ("PGPORT", parts.port), ("PGUSER", urllib.parse.unquote(parts.username or "")),
                        ("PGPASSWORD", urllib.parse.unquote(parts.password or "")), ("PGDATABASE", (parts.path or "/").lstrip("/"))):
        if value:
            env[name] = str(value)
    return env


def read_db(columns, since, until=None, key_alias=None, env=None, timeout=120):
    """The window from the database (psql; the password in its environment). Raises RuntimeError when it cannot be read."""
    env = env if env is not None else database_env()
    if env is None:
        raise RuntimeError("no DATABASE_URL: the spend log cannot be read from here")
    done = subprocess.run(["psql", "-X", "-At", "-c", select_sql(columns, since, until, key_alias)], capture_output=True, text=True,
                          timeout=timeout, env=dict(os.environ, **env))
    if done.returncode != 0:
        raise RuntimeError("psql failed (exit %d)" % done.returncode)         # its message could carry the address
    return [dict(zip(columns, row)) for row in json.loads(done.stdout.strip() or "[]")]


def _compat_management_call():
    """compat: a host that has the older management-route caller installed beside this module (a module named `room_keys`, whose `call` it
    takes) still reads through it when the caller of `spend_window` passes none; removed before the public release. Looked up by name on the
    call, not imported, so this module depends on nothing outside `lib/`."""
    try:
        return importlib.import_module("room_keys").call
    except (ImportError, AttributeError):
        raise RuntimeError("no management-route caller: pass `call=` (a function `call(query, timeout=)` -> JSON)") from None


def read_http(columns, since, until=None, key_alias=None, call=None):
    """The window through `/spend/logs/v2` (paged, `call(query, timeout=)` -> its JSON, given by the caller), mapped to `columns`, in start order. The route takes
    whole seconds; rows outside [since, until) are dropped here."""
    call = call or _compat_management_call()
    end = until if until is not None else datetime.datetime.now(datetime.timezone.utc).timestamp() + 60
    first = datetime.datetime.fromtimestamp(float(since), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    last = datetime.datetime.fromtimestamp(float(end) + 1, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows, page = [], 1
    while page <= MAX_PAGES:
        query = "/spend/logs/v2?start_date=%s&end_date=%s&page=%d&page_size=%d" % (urllib.parse.quote(first), urllib.parse.quote(last), page, PAGE_SIZE)
        if key_alias:
            query += "&key_alias=%s" % urllib.parse.quote(str(key_alias))
        got = call(query, timeout=60) or {}
        rows.extend(got.get("data") or [])
        if page >= int(got.get("total_pages") or 1):
            break
        page += 1
    low, high = int(round(float(since) * 1e6)), (int(round(float(until) * 1e6)) if until is not None else None)
    out = []
    for row in rows:
        start = _stamp_us(row.get("startTime"))
        if start is None or start < low or (high is not None and start >= high):
            continue
        if key_alias and _meta(row).get("user_api_key_alias") not in (None, key_alias):
            continue
        out.append((start, str(row.get("request_id") or ""), {name: COLUMNS[name][1](row) for name in columns}))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


# ---------------------------------------------------------------------------------------------- the narrow route (a host with no database)
# `/spend/logs/v2` answers the wide row (its Prisma SELECT names every column), so a reader on another host that pages it costs the gateway
# what this module exists to save. The narrow route is this module's own read served on the gateway host by an endpoint of that host
# (`POST /spend-window`, its own token, LAN only): `serve` is the whole of it. A host with the route's address and token reads through it.
ROUTE_URL_FILE = os.environ.get("SPEND_WINDOW_URL_FILE") or "/etc/free-llm/spend-window.url"
ROUTE_TOKEN_FILE = os.environ.get("SPEND_WINDOW_TOKEN_FILE") or "/etc/free-llm/spend-window.token"
DEFAULT_ROUTE_HEADER = "X-Free-Llm-Api-Token"
COMPAT_ROUTE_HEADER = "X-Rig-Api-Token"      # compat: the service that answers the route accepts only this one today; sent too, removed before the public release
ROUTE_MAX_DAYS = 31                    # the longest window the route serves (the log keeps 30 days)


def route_headers(token):
    """The headers of a request to the narrow route: the token under the header `SPEND_WINDOW_TOKEN_HEADER` names (environment or hooks.env;
    default X-Free-Llm-Api-Token), and under the compat header."""
    name = env.setting("SPEND_WINDOW_TOKEN_HEADER", DEFAULT_ROUTE_HEADER)
    return {name: token, COMPAT_ROUTE_HEADER: token, "Content-Type": "application/json"}


def route_config():
    """(url, token) of the narrow route, or None: the URL from SPEND_WINDOW_URL or its file, the token from a file only root can read (a token
    another user can read is not used: it would let that user read the log)."""
    url = os.environ.get("SPEND_WINDOW_URL") or ""
    try:
        if not url:
            with open(ROUTE_URL_FILE, encoding="utf-8") as handle:
                url = handle.read().strip()
        info = os.stat(ROUTE_TOKEN_FILE)
        if info.st_mode & 0o077:
            return None
        with open(ROUTE_TOKEN_FILE, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError:
        return None
    return (url, token) if url and token else None


def serve(request, read=None):
    """`(status, answer)` of one request of the narrow route: `{"columns": [...], "since": epoch, "until": epoch or null, "key_alias": text or
    null}` -> `{"ok": true, "columns": [...], "rows": [[values in that order], ...]}` from the database of this host. Only the module's own
    columns, a window of at most ROUTE_MAX_DAYS; anything else is a 400 with no detail of the log."""
    try:
        columns = [str(name) for name in request.get("columns") or []]
        since = float(request["since"])
        until = None if request.get("until") is None else float(request["until"])
        alias = request.get("key_alias")
        if (not columns or any(name not in COLUMNS for name in columns) or (until is not None and until < since)
                or (until if until is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()) - since > ROUTE_MAX_DAYS * 86400
                or (alias is not None and (not isinstance(alias, str) or len(alias) > 200))):
            return 400, {"ok": False, "error": "bad request"}
    except (AttributeError, KeyError, TypeError, ValueError):
        return 400, {"ok": False, "error": "bad request"}
    try:
        rows = (read or read_db)(columns, since, until, alias)
    except Exception:                                                          # noqa: BLE001 - its message could carry the database's address
        return 503, {"ok": False, "error": "the spend log could not be read"}
    return 200, {"ok": True, "columns": columns, "rows": [[row.get(name) for name in columns] for row in rows]}


def read_route(columns, since, until=None, key_alias=None, config=None, post=None):
    """The window through the narrow route (`serve` on the gateway host). `post(url, headers, body)` -> (status, JSON) replaces the HTTP call in tests."""
    url, token = config or route_config() or (None, None)
    if not url:
        raise RuntimeError("no narrow route configured")
    body = json.dumps({"columns": list(columns), "since": since, "until": until, "key_alias": key_alias}).encode("utf-8")
    status, answer = (post or _post)(url, route_headers(token), body)
    if status != 200 or not isinstance(answer, dict) or not answer.get("ok"):
        raise RuntimeError("the narrow route answered %s" % status)
    names = answer.get("columns") or list(columns)
    return [dict(zip(names, values)) for values in answer.get("rows") or []]


def _post(url, headers, body, timeout=120):
    import urllib.error                                                        # noqa: PLC0415
    import urllib.request                                                      # noqa: PLC0415
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.status, json.loads(answer.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as error:
        return error.code, None


def spend_window(columns, since, until=None, key_alias=None, source=None, env=None, call=None):
    """[{column: value}] of the calls that started in [since, until) (epoch seconds, UTC; until None: up to now), of one key alias when given,
    in start order. `source` "db", "route" or "http"; None: the database when its URL is readable here, else the narrow route when its address
    and token are (`route_config`), else the management route `/spend/logs/v2`."""
    columns = list(columns)
    if source == "db" or (source is None and (env is not None or database_env() is not None)):
        return read_db(columns, since, until, key_alias, env=env)
    if source == "route" or (source is None and route_config() is not None):
        return read_route(columns, since, until, key_alias)
    return read_http(columns, since, until, key_alias, call=call)


# ---------------------------------------------------------------------------------------------- what the rows say, by who (one grouping for the reports)
def reliability_report(reg, rows):
    """How each provider answered, from rows of the columns `start_us, end_us, model, model_id, model_group, <provider column>, api_base, status,
    error_class`, with every "who" asked of `identity` (`spend_lane`, `of_spend` with the endpoints the answered rows prove):

      providers     {name: {"calls", "failed", "secs"}}  the account of a SURE answer; a lane's requests are no provider's
      lanes         {lane: {error_class: n}}             requests that exhausted a lane (`identity.spend_lane`): their own section, by error class
      unattributed  {error_class: n}                     failed calls whose provider nothing proves (a generic route and no known endpoint)
      daily         {"providers": {name: {day: [calls, answered]}}, "deployments": {route: {day: [calls, answered]}}}   rows that name a deployment
                    (`model_id`) and a route; a provider is the account, a deployment is the route as logged

    A row that carries a `calls` count counts that many calls (a grouped read)."""
    known = identity.known_endpoints(rows)
    providers, lanes, unattributed = {}, {}, {}
    daily = {"providers": {}, "deployments": {}}
    for row in rows:
        calls, ok = int(row.get("calls") or 1), row.get("status") == "success"
        klass = "" if ok else str(row.get("error_class") or "unclassified")
        lane = identity.spend_lane(row)
        who = None if lane else identity.of_spend(reg, row, None, known)
        name = identity.spend_account(who)
        if lane:
            lanes.setdefault(lane, {})[klass] = lanes.get(lane, {}).get(klass, 0) + calls
            continue
        if name is None:
            unattributed[klass] = unattributed.get(klass, 0) + calls
        else:
            bucket = providers.setdefault(name, {"calls": 0, "failed": 0, "secs": 0.0})
            bucket["calls"] += calls
            bucket["failed"] += 0 if ok else calls
            if row.get("start_us") is not None and row.get("end_us") is not None:
                bucket["secs"] += (row["end_us"] - row["start_us"]) / 1e6 * calls
        route = str(row.get("model") or "")
        if str(row.get("model_id") or "") and "/" in route and row.get("start_us") is not None:
            day = datetime.datetime.fromtimestamp(row["start_us"] / 1e6, datetime.timezone.utc).date().isoformat()
            for table, key in (("providers", name), ("deployments", route)):
                if key:
                    cell = daily[table].setdefault(key, {}).setdefault(day, [0, 0])
                    cell[0] += calls
                    cell[1] += calls if ok else 0
    return {"providers": providers, "lanes": lanes, "unattributed": unattributed, "daily": daily}
