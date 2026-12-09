"""The only code that writes the gateway's `config.yaml` and the policy `providers.yaml`.

Lanes got the wrong head model when several scripts each loaded the config, edited it, dumped it and swapped
it in with a private copy of the atomic write - `litellm-unpin`, `model-watch`, `last-chance-scrub`,
`model-guard`, `model-prune`, `provider-apply`, `model-plan --adapt` - and none of them applied the planner's
rules. Owner, 2026-10-07: no direct writes, only through central functions. This module is the central
functions; `tests/test_single_writer.py` fails when any other script opens either file for writing.

What every write gets, whoever asks:

  * one lock (`hold_the_lock`, `/run/model-plan.lock`, the lock the planner already takes), so two writers
    never interleave;
  * one atomic install (`filestore.atomic_write`: temporary file, flushed to disk, renamed over, mode kept), because the proxy
    re-reads the config on a timer and deletes the deployments a half-written file does not mention;
  * a backup of what was there, a parse check of what is written, and for the config the planner's own
    validations (`check_config`): no lane that was served is left empty, no chain row names a deployment that
    does not exist, and - for every writer that is not the planner - no lane's order changes (`preserve_order`);
  * a copy for the running proxy (`publish`, `config.running.yaml`), made now only when the proxy can apply the
    change by itself (a dropped link, a removed row, a chain order, a timeout) and otherwise while it is stopped;
  * the reload, through `litellm-reload --why`.

Lane membership and order are decided by `model-plan` alone. A script that has a decision about them (pin a
head, deny a model, scrub a provider out of a lane) records it as planner input with `write_policy` and calls
`request_plan`; it never edits the lanes. What may go through `update_config` is what cannot choose a head:
parameters (timeouts, the alias table), removing a dead deployment (the next row is the planner's own next
choice - `preserve_order` proves it), and restoring a previous planner output.

The same rule holds for every other store the gateway keeps (the section "the JSON stores" below): one entry, one exit.
`STORES` names each file once - where it lives, which env var moves it, how it is dumped - and `read_json` / `write_json` /
`update_json` / `append_line` are the only code that opens one. A store with rules of its own keeps the rules in its owner module
(`quota_state`: quota-state and step-size; `lane_demand`: lane-demand;`plan_limits`: model-limits; `tool_probe`: bench-big, probe, probe-spend; `strip_thinking`:
continuation-signatures) and calls these for the bytes. `tests/test_one_door_for_json_stores.py` fails when a script names a store file
or writes a file by its own hand. The bytes go through `filestore` (the one file copied beside this one): no primitive of its own here.
"""
import contextlib
import copy
import difflib
import hashlib
import json
import io
import os
import re
import shlex
import stat
import sys
import subprocess
import threading
import time

# The one store helper, the single file `filestore.py`: the one beside this file (/etc/litellm), else a checkout's `lib/` beside the tools'
# directory, else the one in $FREE_LLM_LIB (default /usr/local/lib/free-llm). A checkout's own library comes before the installed one: this
# directory goes to the FRONT of the path and `identity` is imported from it just below, so a test of a checkout on a host that also has the
# gateway installed (a test host) read the installed, older `identity` and missed a function the checkout had (2026-11-09).
_LIB = os.environ.get("FREE_LLM_LIB") or "/usr/local/lib/free-llm"
sys.path.append(_LIB)                                             # the gateway's shared libraries, as this module has always put them on the path
for _dir in (os.path.dirname(os.path.abspath(__file__)), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"), _LIB):
    if os.path.isfile(os.path.join(_dir, "filestore.py")):
        sys.path.insert(0, _dir)
        break
import filestore as _fs                                           # noqa: E402
try:
    import identity                                               # noqa: E402  (a public name `<account>:<model>` is a deployment, not a lane)
except ImportError:                                               # pragma: no cover
    identity = None
try:
    import key_slots                                             # noqa: E402  (the names a provider's several keys go by: `key_twins`)
except ImportError:                                               # pragma: no cover - a host without the library writes rows as they are
    key_slots = None

try:                                  # the proxy imports this module for the JSON stores; the config helpers need yaml
    import yaml
except ImportError:                   # pragma: no cover
    yaml = None

CONFIG = os.environ.get("LITELLM_CONFIG", "/etc/litellm/config.yaml")
POLICY = os.environ.get("LITELLM_POLICY", "/etc/litellm/providers.yaml")
PLAN_LOCK = os.environ.get("LITELLM_PLAN_LOCK", "/run/model-plan.lock")
RELOAD = "/usr/local/bin/litellm-reload"
PLAN = "/usr/local/bin/model-plan"

# compat: the old names of the variables below, read when the new one is unset. Removed before the public release, with `legacy_env`'s fallback.
LEGACY_ENV = {"FREE_LLM_COOLDOWN_CEILING": "RIG_COOLDOWN_CEILING", "FREE_LLM_COOLDOWN_SNAPSHOT": "RIG_COOLDOWN_SNAPSHOT",
              "FREE_LLM_RELOAD_URGENT": "RIG_RELOAD_URGENT"}


def legacy_env(name, default=""):
    """The environment variable `name` (a key of LEGACY_ENV), else its old name, else `default`; an empty one is unset."""
    return os.environ.get(name) or os.environ.get(LEGACY_ENV[name]) or default

CHAIN_KINDS = ("fallbacks", "content_policy_fallbacks", "context_window_fallbacks")


PLAN_LOCK_WAIT = float(os.environ.get("LITELLM_PLAN_LOCK_WAIT", "300"))   # about one planner run


class Refused(Exception):
    """A write that would break an invariant. `args[0]` is the list of sentences saying which."""


class PlanBusy(RuntimeError):
    """The planner (or another config writer) still holds the plan lock after the wait; the message says what to do."""


def _slug(why):
    return re.sub(r"[^a-z0-9]+", "-", str(why).lower()).strip("-")[:40] or "write"


# ------------------------------------------------------------------------------------------------ lock, atomic write
def hold_the_lock(path=None):
    """One writer at a time. Returns the handle, or None when somebody else is writing.

    Measured: two guards started in the same second three times in a day, each followed by six restarts in
    seven minutes, when three guards held three different locks.
    """
    return _fs.try_lock(path or PLAN_LOCK)


def _backup(path, why, suffix):
    """Keep what `path` holds beside it as `<path><suffix>` (default `.bak-<why>`): the same mode, put there whole."""
    old = _fs.read_text(path, default=None)
    if old is not None:
        _fs.atomic_write(path + (suffix or ".bak-" + _slug(why)), old, mode=stat.S_IMODE(os.stat(path).st_mode),
                         keep=False)


# ------------------------------------------------------------------------------------------------ chain helpers
def resolvable_names(cfg):
    """Every name a chain link may legitimately hold: a real deployment group, or an alias onto one.

    `model_group_alias` counts: filtering links against deployment names alone would delete rows that resolve
    perfectly well, including `{"plan": ["plan-fb1"]}`, the lane's own first hop.
    """
    settings = cfg.get("router_settings") or {}
    names = {str(item.get("model_name")) for item in (cfg.get("model_list") or [])}
    return names | {str(key) for key in (settings.get("model_group_alias") or {})}


def chain_row_absent(rows, head, tail):
    """True when `rows` gives `head` no chain yet - so `{head: tail}` is worth appending.

    A repeated row is not load balancing - the router reads the first row that names a group and the rest are
    dead weight (222 rows for 61 unique pairs, 21 KB to 33.7 KB over two days of ordinary runs).
    """
    head = str(head or "")
    if not [str(link) for link in (tail or [])]:
        return False
    for row in rows or []:
        if isinstance(row, dict) and head in row:
            return False
    return True


def prune_chain_links(cfg, kinds=CHAIN_KINDS):
    """Drop every chain row naming something this config does not have, and every duplicate row.

    Returns `(rows_dropped, rows_deduped)`. `model_group_alias` is left alone on purpose - a name it maps onto
    a live group still resolves, and that is what keeps an older caller working.
    """
    settings = cfg.setdefault("router_settings", {})
    known = resolvable_names(cfg)
    lost = dups = 0
    for kind in kinds:
        rows = settings.get(kind)
        if not rows:
            continue
        fresh = []
        for row in rows:
            if not isinstance(row, dict):
                lost += 1
                continue
            for head, links in row.items():
                if str(head) not in known:
                    lost += 1
                    continue
                left = [link for link in (links or []) if str(link) in known]
                if not left:
                    lost += 1
                elif chain_row_absent(fresh, head, left):
                    fresh.append({head: left})
                else:
                    dups += 1
        settings[kind] = fresh
    return lost, dups


def chain_links(cfg, lane):
    """The lane's own `<lane>-fbN` groups in the order the router tries them: the lane's `fallbacks` row.

    The number in a name is not a position: a link keeps its name from plan to plan (`link_names`), so after
    `-fb2` is dropped the chain is `[-fb1, -fb3]`. A config with no row for the lane (hand-written, a test) is
    read by number, `-fb1`, `-fb2`, ... while they exist.
    """
    own = re.compile(r"^%s-fb\d+$" % re.escape(str(lane)))
    for row in ((cfg.get("router_settings") or {}).get("fallbacks") or []):
        if isinstance(row, dict) and lane in row:
            return [str(name) for name in (row.get(lane) or []) if own.match(str(name))]
    names = {str(e.get("model_name")) for e in (cfg.get("model_list") or [])}
    links, step = [], 1
    while "%s-fb%d" % (lane, step) in names:
        links.append("%s-fb%d" % (lane, step))
        step += 1
    return links


def lane_chain(cfg, lane):
    """`(chain, mirrors)` for one lane: the order the router actually tries, and the standby copies.

    A lane group holds its head at the head weight and a copy of its first link at the standby weight. The copy
    mirrors the next step rather than being a step of its own, so the chain is the weighted head followed by
    the links (`chain_links`), and the mirrors come back separately because whatever reorders the chain rewrites them.
    """
    entries = cfg.get("model_list") or []
    twins = twin_rows(entries)
    if twins:                                                     # a second key's row is its first key's step, not a step or a standby of its own
        entries = [e for e in entries if id(e) not in twins]
    group = sorted((e for e in entries if str(e.get("model_name")) == lane),
                   key=lambda e: -int((e.get("litellm_params") or {}).get("weight") or 0))
    rows = [e for link in chain_links(cfg, lane) for e in entries if str(e.get("model_name")) == link]
    return (group[:1] if group else []) + rows, group[1:]


def link_names(before, lane, members):
    """`<lane>-fbN` names for `members` (the lane's link rows in chain order): each keeps the name it has in `before`.

    The running proxy identifies a row by a hash of its name and params (`Router.generate_model_id`). Numbering
    links by position renamed every row behind a removed one (`-fb3` became `-fb2`), so one dropped link changed
    every later row and needed a restart; worse, while that write waited for its restart the proxy's 30 s
    reconcile deleted the renamed rows (2026-10-11 00:12:48, `400 Invalid model name`). A member already in
    `before` keeps its name; a new one takes the lowest number no kept member holds.
    """
    own = re.compile(r"^%s-fb\d+$" % re.escape(str(lane)))
    held = {}
    for row in (before or {}).get("model_list") or []:
        if own.match(str(row.get("model_name"))):
            held.setdefault(_identity(row), str(row.get("model_name")))
    wanted = [held.get(_identity(row)) for row in members]
    used, out = {name for name in wanted if name}, []
    for name in wanted:
        if not name or name in out:
            number = 1
            while "%s-fb%d" % (lane, number) in used:
                number += 1
            name = "%s-fb%d" % (lane, number)
            used.add(name)
        out.append(name)
    return out


# ------------------------------------------------------------------------------------------------ validations
def lane_names(cfg):
    """The lane groups a config serves: every `model_name` that is not a `-fbN` step and not a public `<account>:<model>` name (one deployment, no chain)."""
    return {str(e.get("model_name")) for e in (cfg.get("model_list") or [])
            if not re.search(r"-fb\d+$", str(e.get("model_name"))) and not (identity and identity.is_public_name(e.get("model_name")))}


def emptied_lanes(before, cfg, lanes):
    """The lanes of `lanes` that `before` served and `cfg` no longer does.

    A lane led by a slower model is a degradation; a lane that does not exist answers `Invalid model name` to
    every caller and kills every room using it (measured 2026-09-21: four refusals on `review` in thirty
    minutes), so a write that empties one is refused.
    """
    served_before = served_names(before)
    served_after = served_names(cfg)
    return sorted(name for name in lanes if name in served_before and name not in served_after)


def served_names(cfg):
    """Every name the proxy answers to for `cfg`: the `model_name`s and the `model_group_alias` keys.

    `/v1/models` lists both, so a lane that became an alias is still served and one that is in neither is not.
    """
    names = {str(e.get("model_name")) for e in (cfg.get("model_list") or []) if e.get("model_name")}
    names.update(str(k) for k in (((cfg.get("router_settings") or {}).get("model_group_alias")) or {}))
    return names


def _identity(entry):
    params = entry.get("litellm_params") or {}
    return (str(params.get("model") or ""), str(params.get("api_base") or ""), str(params.get("api_key") or ""))


# ------------------------------------------------------------------------------------------------ several keys
# A provider may hold several accounts (`key_slots`: its whole credential set, every name of it with `_2` .. `_9` after it). The planner and
# every other writer place the row under the FIRST account; this door adds a copy of it for each other account `.env` sets - the same
# `model_name` and params, every `os.environ/NAME` of them read as `NAME_n` (the key, and a base URL built from that account's id) - so the
# router spreads the group's calls over the accounts and each key is counted and held by its own name (`quota_gate`). The copies are no
# rows of anyone's: every write takes them out and makes them again from their first account's row (`key_twins`), and `lane_chain` leaves
# them out, so a chain, its standby and its order read as with one key. With one key nothing here changes a byte.
def _key_var(row):
    key = str(((row or {}).get("litellm_params") or {}).get("api_key") or "")
    return key.split("os.environ/", 1)[1].strip() if key.startswith("os.environ/") else ""


def _route_of(row, name, slot=1):
    """`(key name, route, address)` of a row, its address in the first account's spelling (`key_slots.first_ref`: account `slot`'s
    `os.environ/BASE_<slot>` is the first account's `os.environ/BASE`)."""
    params = (row or {}).get("litellm_params") or {}
    return (name, str(params.get("model") or ""), str(key_slots.first_ref(str(params.get("api_base") or ""), slot)))


def twin_rows(rows):
    """`{id(row)}` of the rows that are another account's copy of a row under a first key: the key is slot 2+ of a name (`key_slots.slot_of`)
    and some row carries the same route and address (read in the first account) under that first name. A lone `_2` key with no such row is a
    row of its own."""
    if key_slots is None:
        return set()
    seconds = [(row, key_slots.slot_of(_key_var(row))) for row in rows if isinstance(row, dict) and key_slots.slot_of(_key_var(row))[1] > 1]
    if not seconds:
        return set()
    firsts = {_route_of(row, _key_var(row)) for row in rows if isinstance(row, dict) and _key_var(row) and key_slots.slot_of(_key_var(row))[1] == 1}
    return {id(row) for row, (first, slot) in seconds if _route_of(row, first, slot) in firsts}


def env_present(path=None):
    """The names the gateway's `.env` (beside the config `path`) gives a value; None when it cannot be read - then no key's row is added
    or taken away. Names only: a value never leaves this function."""
    try:
        import envfile
        text = _fs.read_text(os.path.join(os.path.dirname(os.path.abspath(path or CONFIG)), ".env"), default=None)
        return None if text is None else {name for name, value in envfile.parse(text).items() if str(value or "").strip()}
    except Exception:                                             # noqa: BLE001 - unreadable: the rows stay as they are
        return None


def key_twins(cfg, present):
    """Make `cfg`'s rows one per account: the copies of a row for its provider's other accounts are taken out, and every row under a first key
    gets a copy, right behind it, for each other slot `n` whose every `os.environ/NAME` the row reads `present` names as `NAME_n` (`.env`,
    `env_present`): the key, and an address built from that account's own id - an account short of one of them gets no row. True when the
    list changed. `present` None changes nothing."""
    rows = cfg.get("model_list") if isinstance(cfg, dict) else None
    if key_slots is None or present is None or not isinstance(rows, list):
        return False
    twins = twin_rows(rows)
    out = []
    for row in rows:
        if id(row) in twins:
            continue
        out.append(row)
        name = _key_var(row)
        if not name or key_slots.slot_of(name)[1] > 1:
            continue
        for slot in range(2, key_slots.KEY_SLOTS + 1):
            params = {key: key_slots.slot_ref(value, slot) for key, value in row["litellm_params"].items()}
            refs = [value.split("os.environ/", 1)[1].strip() for value in params.values() if isinstance(value, str) and value.startswith("os.environ/")]
            if all(ref in present for ref in refs):
                copy_ = copy.deepcopy(row)
                copy_["litellm_params"].update((key, value) for key, value in params.items() if value != row["litellm_params"][key])
                out.append(copy_)
    if out == rows:
        return False
    cfg["model_list"] = out
    return True


def _steps(cfg, lane):
    """The lane's chain as distinct steps: a standby copy of `-fb1` is the same step as `-fb1`, so a run of equal
    identities is one. Without this, removing a dead head leaves `[x, x, ...]` (the standby copy now leads, and `-fb1`
    still follows) which no subsequence of `[head, x, ...]` matches, and a plain removal reads as a reorder."""
    steps = []
    for entry in lane_chain(cfg, lane)[0]:
        identity = _identity(entry)
        if not steps or steps[-1] != identity:
            steps.append(identity)
    return steps


def reordered_lanes(before, after):
    """The lanes whose order after is not the order before with some rows removed.

    This is what "only `model-plan` decides lane order" means mechanically: a writer that may only remove or
    retune rows cannot make a different row the head, because what is left keeps the planner's own order.
    """
    out = []
    for lane in sorted(lane_names(before) | lane_names(after)):
        was = _steps(before, lane)
        now = _steps(after, lane)
        remaining = iter(was)
        if not all(any(row == old for old in remaining) for row in now):
            out.append(lane)
    return out


def guarded_lanes(before, lanes=None, retire=()):
    """The lanes a write may not empty: every lane `before` serves, plus any named in `lanes`, less `retire`.

    A writer cannot narrow this to the lanes it plans (the 2026-10-08 hole: the planner passed only its own
    plan and tiers, so a served lane outside them could vanish). `retire` is the one way out, named by the
    writer that owns the lane's removal. `lanes=()` is the first-write opt-out (nothing before to keep).
    """
    if lanes is not None and not lanes:
        return set()
    return (lane_names(before) | set(lanes or ())) - set(retire or ())


def check_config(before, cfg, lanes=None, preserve_order=True, retire=()):
    """Sentences naming every invariant `cfg` breaks relative to `before`; empty when it may be written."""
    problems = []
    lanes = guarded_lanes(before, lanes, retire)
    emptied = emptied_lanes(before, cfg, lanes)
    if emptied:
        problems.append("lane(s) left with no deployment at all: %s" % ", ".join(emptied))
    if preserve_order:
        moved = reordered_lanes(before, cfg)
        if moved:
            problems.append("lane order changed by a writer that is not the planner: %s" % ", ".join(moved))
    return problems


# ------------------------------------------------------------------------------------------------ config
def load_config(path=None):
    with io.open(path or CONFIG, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def stamp_heads(before, cfg, now):
    """`model_info.head_since` on the head row of every lane of `cfg` (a group with a chain, `chain_links`): carried from `before`
    while the same route leads the lane, `now` when another route took the head. A head with no stamp in `before` keeps none: it led
    before the record, so it has served its tenure. A row that does not lead carries none. Returns the lanes whose head changed now.

    The planner's one rule for the head (`modelplan.stability.keep_head_tenure`, `plan_gate`'s dwell) counts from this stamp, not from
    `since` (when the route entered the lane): a member of many days that took the head an hour ago had always "served its dwell", so
    any swing moved the head again - measured 2026-10-26 on a live gateway, 222 head changes in 7 days and 89 of them back to a
    head that had left the lane in the 6 h before. Written by every writer (`write_config`), so a head a repair placed has its tenure too."""
    def head(config, lane):
        chain, _mirrors = lane_chain(config, lane)
        return chain[0] if chain else None

    def route(row):
        return str((row.get("litellm_params") or {}).get("model") or "")

    rows = [row for row in cfg.get("model_list") or [] if isinstance(row, dict)]
    lanes = {str(row.get("model_name")) for row in rows if not re.search(r"-fb\d+$", str(row.get("model_name")))}
    heads = {}
    for lane in sorted(lanes):
        if chain_links(cfg, lane):
            row = head(cfg, lane)
            if row is not None:
                heads[id(row)] = lane
    changed = []
    for row in rows:
        info = dict(row["model_info"]) if isinstance(row.get("model_info"), dict) else {}
        lane = heads.get(id(row))
        since = None
        if lane is not None:
            old = head(before, lane)
            if old is not None and route(old) == route(row):
                since = (old.get("model_info") or {}).get("head_since") if isinstance(old.get("model_info"), dict) else None
            else:
                since = int(now)
                changed.append(lane)
        if since is None and "head_since" not in info:
            continue
        if since is None:
            info.pop("head_since")
        else:
            info["head_since"] = since
        row["model_info"] = info                                   # a copy: two rows may share one model_info dict
    return changed


def write_config(cfg, why, path=None, before=None, lanes=None, preserve_order=True, backup=None, header="", retire=()):
    """Validate, back up and install `cfg` as the gateway config. Returns the text written.

    `before` is the config being replaced (read from `path` when not given; `{}` for a first write). The chain
    rows are pruned of dangling names first, so no writer can leave one. Raises `Refused` (and writes nothing)
    when `check_config` finds a problem; the planner passes `preserve_order=False` because ordering is its job.
    `lanes` can only add to the guarded set (every lane `before` serves); `retire` names lanes the writer owns
    removing. `backup` overrides the backup file's suffix. The reload is the caller's: `reload_gateway`.
    """
    path = path or CONFIG
    if before is None:
        try:
            before = load_config(path)
        except OSError:
            before = {}
    if before.get("model_list"):
        prune_chain_links(cfg)
        problems = check_config(before, cfg, lanes, preserve_order, retire)
        if problems:
            raise Refused(problems)
        stamp_heads(before, cfg, time.time())                      # every writer: a head placed by a repair holds its tenure too
    key_twins(cfg, env_present(path))                              # every writer: a row per key the provider holds (after the stamps, which the copies carry)
    text = header + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    yaml.safe_load(text)                                          # refuse to produce something the proxy cannot parse
    _backup(path, why, backup)
    _fs.atomic_write(path, text)
    publish(path)
    return text


def hold_the_lock_waiting(wait):
    """`hold_the_lock`, retried once a second for up to `wait` seconds (a planner run is minutes, not milliseconds)."""
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        handle = hold_the_lock()
        if handle is not None or time.monotonic() >= deadline:
            return handle
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


_HELD_LOCK = []                       # the open handle while this process holds the plan lock (re-entrant)
_THREADS = threading.RLock()          # ...and the one thread that holds it: a second thread of this process waits, it is not "re-entering"


@contextlib.contextmanager
def plan_lock(wait=None):
    """The one lock of every write to `/etc/litellm` policy and config: held for the read, the edit and the atomic
    install, so two writers take turns and none loses the other's change. Re-entrant inside one thread; another thread
    of the same process waits its turn like another process does. Raises `PlanBusy` when the planner (or another
    writer) still holds it after `wait` seconds (default `PLAN_LOCK_WAIT`).

    Lock order, everywhere: this lock first, then a store's own `<path>.lock` (`file_lock`, taken by `update_json`) -
    never the reverse, so the two cannot deadlock. A callback handed to `update_json` or run under `file_lock` must not
    call anything that takes this lock (`update_config`, `update_policy`, `write_policy`, `restore_config`, `plan_lock`,
    `request_plan`); `tests/test_policy_writers_take_turns.py` fails when one does."""
    budget = PLAN_LOCK_WAIT if wait is None else wait
    if not _THREADS.acquire(timeout=max(0.0, float(budget))):
        raise PlanBusy("the planner (or another config writer) holds %s: try again when it is done" % PLAN_LOCK)
    try:
        if _HELD_LOCK:
            yield
            return
        handle = hold_the_lock_waiting(budget)
        if handle is None:
            raise PlanBusy("the planner (or another config writer) holds %s: try again when it is done" % PLAN_LOCK)
        _HELD_LOCK.append(handle)
        try:
            yield
        finally:
            _HELD_LOCK.clear()
            handle.close()
    finally:
        _THREADS.release()


def copy_config(destination, path=None):
    """Keep the config as it is now at `destination` (a rollback point): the whole file, atomically, the mode kept."""
    path = path or CONFIG
    _fs.atomic_write(destination, _fs.read_text(path, default=""), mode=stat.S_IMODE(os.stat(path).st_mode), keep=False)


def update_config(mutate, why, path=None, lanes=None, preserve_order=True, reload=None, lock=True, lock_wait=None,
                  retire=()):
    """Load the config, let `mutate(cfg)` edit it, and write it only when it changed.

    `reload` is None (no restart), "debounced" or "now". Returns True when a write happened. Raises `Refused`
    (nothing written) when the edit breaks an invariant, and `PlanBusy` (a RuntimeError) when the planner still holds
    the lock after `lock_wait` seconds (default `PLAN_LOCK_WAIT`; 0 = do not wait).
    """
    with (plan_lock(lock_wait) if lock else contextlib.nullcontext()):
        before = load_config(path)
        cfg = copy.deepcopy(before)
        mutate(cfg)
        if cfg == before:
            return False
        write_config(cfg, why, path=path, before=before, lanes=lanes, preserve_order=preserve_order,
                     retire=retire)
    if reload:
        reload_gateway(why, now=reload == "now")
    return True


def restore_config(snapshot, why, path=None):
    """Put a copy taken earlier of the planner's own output back (a rollback). No order check: the content was
    the planner's, and the point is to be back where it was. Returns "" when restored, else a sentence saying why not
    (the plan lock stayed held: a rollback caller says so rather than crash)."""
    text = io.open(snapshot, encoding="utf-8").read()
    yaml.safe_load(text)
    path = path or CONFIG
    try:
        with plan_lock():
            _backup(path, why, None)
            _fs.atomic_write(path, text)
    except PlanBusy as busy:
        return str(busy)
    publish(path)
    return ""


# ------------------------------------------------------------------------------------------------ what needs a restart
# Read from LiteLLM 1.99.0 on 104 (`proxy_server.py` `_update_llm_router`, every PROXY_CONFIG_RELOAD_INTERVAL_SECONDS = 30 s):
# the running proxy re-reads its config file, deletes every router row whose id the file no longer has
# (`_delete_deployment`) and never adds a config row back, then re-applies `router_settings` through
# `Router.update_settings`, whose allowed list has `fallbacks`, `context_window_fallbacks` and `model_group_alias` (and
# not `content_policy_fallbacks`). So a chain edit and a removed row are live within 30 s; a new or changed row, and
# anything else, waits for a restart.
LIVE_ROUTER_KEYS = ("fallbacks", "context_window_fallbacks", "model_group_alias")
# Left out of a deployment's id (live_timeout.keep_ids_stable) and read at call time or at the next restart.
ID_FREE_PARAMS = ("timeout", "rpm", "tpm")
# `model_info` keys the proxy never needs refreshed: `adapt` (model-plan --adapt, read at call time), `since` (plan_gate:
# when the route entered its lane) and `head_since` (`stamp_heads`: when it took the lane's head), the last two read only by the
# planner. `Router.generate_model_id` hashes model_name and litellm_params, not model_info, so stamping any of them is not a new
# deployment and must not count as one here. `room_start` (the weight a new room starts on a link by, `modelplan.chain._book`) moves with the
# day's bookings on every plan and is read by `room_sticky` from config.yaml at call time (`live_timeout.start_weights`), never from the router.
PLANNER_INFO = ("adapt", "since", "head_since", "room_start")


def _row_digest(row):
    """One row as the running proxy tells rows apart.

    The id part is built the way `Router.generate_model_id` (router.py:7613) builds the id: `model_name`, then
    `litellm_params` in their written order, less ID_FREE_PARAMS (live_timeout.stable_id_params). The id hashes the
    params in insertion order, so a writer that only reorders a row's keys makes a new id. The reconcile deletes the
    old one and never adds the new one, so a reordered row must count as not held. The rest of the row (`model_info`
    less PLANNER_INFO) is compared by value: the reconcile never refreshes it.
    """
    row = row if isinstance(row, dict) else {"row": row}
    params = row.get("litellm_params")
    ident = [str(row.get("model_name")),
             [[k, v] for k, v in params.items() if k not in ID_FREE_PARAMS] if isinstance(params, dict) else params]
    rest = {k: v for k, v in row.items() if k not in ("model_name", "litellm_params")}
    if isinstance(rest.get("model_info"), dict):
        rest["model_info"] = {k: v for k, v in rest["model_info"].items() if k not in PLANNER_INFO}
        if not rest["model_info"]:
            del rest["model_info"]                                 # a model_info of planner stamps only is no model_info
    text = json.dumps(ident, default=str) + "\0" + json.dumps(rest, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def restart_view(cfg):
    """`(rows, rest)` of a config: a digest per `model_list` row (less what a restart does not need), and everything
    else with the values of the router keys the proxy re-applies by itself left out. Two configs with equal `rest`
    whose rows are a subset of the other's differ only in what the running proxy applies without a restart.

    Only the value of a live key is live. `update_settings` sets the keys it is given and skips an absent one, so
    dropping `context_window_fallbacks` or `model_group_alias` keeps the old value until a restart. Whether each
    key is present stays in `rest`."""
    rest = copy.deepcopy(cfg) if isinstance(cfg, dict) else {}
    rows = {_row_digest(row) for row in (rest.pop("model_list", None) or [])}
    settings = rest.get("router_settings")
    if isinstance(settings, dict):
        for key in LIVE_ROUTER_KEYS:
            if key in settings:
                settings[key] = "present"
    return rows, rest


def needs_restart(running, cfg):
    """True when a proxy reconciling against `running` cannot serve `cfg` by itself: `cfg` has a row it does not
    hold, or differs outside the rows and LIVE_ROUTER_KEYS."""
    rows_now, rest_now = restart_view(running)
    rows, rest = restart_view(cfg)
    return rest != rest_now or not rows <= rows_now


def running_path(path=None):
    """The file the proxy is started with and reconciles against (`--config`, systemd/litellm.service):
    `config.running.yaml` beside `config.yaml`."""
    path = path or CONFIG
    return (path[:-5] if path.endswith(".yaml") else path) + ".running.yaml"


def serving_path(path=None):
    """The config file that says what the running proxy serves: its own copy (`running_path`) when there is one, else
    `path`. A probe or a check that asks "which head does the proxy serve" or "which names does it list" reads this,
    not config.yaml: a change `litellm-reload` is holding for a restart that happens anyway (a `-fbN` row, a head
    that waits) is in config.yaml and not yet served, so reading the file marked a head the proxy never loaded as dead."""
    path = path or CONFIG
    running = running_path(path)
    return running if os.path.exists(running) else path


def note_restart(keep=20):
    """Record that the gateway is starting now, in `gateway-restarts.json` beside guard.json (which syncs to the
    app host): a room client's lane-follow reads it to tell a room a restart interrupted from one that failed on its own, and
    `per_day` is how many starts each of the last 14 days had.
    Never raises - a restart must not wait on a bookkeeping write."""
    try:
        def record(d):
            d = d if isinstance(d, dict) else {}
            import day_calendar                                    # one calendar for every daily counter, whatever the host clock says (the UTC day)
            today = day_calendar.key_in(None, time.time())
            days = dict(d.get("per_day") or {})
            days[today] = days.get(today, 0) + 1
            return {"at": (d.get("at") or [])[-(keep - 1):] + [round(time.time(), 1)],
                    "per_day": {day: days[day] for day in sorted(days)[-14:]}}      # the count a regression shows in
        update_json("gateway-restarts", record, default={})
    except Exception as error:                                     # noqa: BLE001
        _log("could not record the restart: %s" % str(error)[:80])


def removals_only(running, cfg):
    """`running` with what `cfg` takes away and no addition: the config the proxy can go on with while `cfg` waits for its
    restart. A row `cfg` no longer has is dropped, unless `cfg` still serves that group by rows the proxy lacks (a changed
    row): dropping the old one would leave the group empty until the restart. The live router keys take `cfg`'s value,
    pruned of every name this config does not serve, so no chain points at a row that waits to be added."""
    new_rows = {_row_digest(row) for row in cfg.get("model_list") or []}
    new_names = {str(row.get("model_name")) for row in cfg.get("model_list") or []}
    held = {}
    for row in running.get("model_list") or []:
        held.setdefault(str(row.get("model_name")), []).append(row)
    out = copy.deepcopy(running)
    # Only a lane head keeps its old rows by name. A `-fbN` group's name is reused by `link_names` (the lowest free
    # number, usually the slot a removed member just freed), so keeping rows by that name would keep the removed member
    # serving; its absent rows go and `prune_chain_links` shortens the chain.
    heads = lane_names(cfg)
    out["model_list"] = [row for name, rows in held.items() for row in rows
                         if _row_digest(row) in new_rows
                         or (name in new_names and name in heads and not any(_row_digest(r) in new_rows for r in rows))]
    settings, source = out.setdefault("router_settings", {}), cfg.get("router_settings") or {}
    for key in LIVE_ROUTER_KEYS:
        if key in source:
            settings[key] = copy.deepcopy(source[key])
    _prune_alias_targets(out)
    prune_chain_links(out)
    return out


def _prune_alias_targets(cfg):
    """Drop `model_group_alias` entries whose target group `cfg` does not serve (a copy of the alias map must not point
    at a group that waits for its restart)."""
    settings = cfg.get("router_settings") or {}
    aliases = settings.get("model_group_alias")
    if not isinstance(aliases, dict):
        return
    groups = {str(row.get("model_name")) for row in cfg.get("model_list") or []}

    def served(target):
        if isinstance(target, dict):
            target = target.get("model")
        if isinstance(target, (list, tuple)):
            return any(served(t) for t in target)
        return str(target) in groups
    settings["model_group_alias"] = {alias: target for alias, target in aliases.items() if served(target)}


def publish(path=None, force=False):
    """Copy `path` over the file the running proxy reconciles against. True when the copy changed.

    Measured 2026-10-11 00:12:48 (model-guard: `400 Invalid model name`): a write that needs a restart sat in the
    proxy's own config file for up to 150 s (litellm-reload waits that long for in-flight requests). Meanwhile the
    30 s reconcile deleted every row whose name or params had changed and pointed the fallbacks at names nothing
    served any more. So the proxy reads a copy instead. A change the running proxy applies by itself
    (`needs_restart` false) is copied now. Any other change is copied by `litellm-reload --publish` (the unit's
    ExecStartPre) while the proxy is stopped (`force`); until then the copy takes the removals and chain edits alone
    (`removals_only`), because they need no restart and a removal must not wait hours behind an addition. With no
    copy yet, the unit still reads `config.yaml` (litellm.service before 2026-10-11), and there is nothing to do.
    """
    path = path or CONFIG
    running = running_path(path)
    if not force and not os.path.exists(running):
        return False
    # One lock round both callers: the non-force copy (write_config, litellm-reload, restore_config) reads the running
    # copy and writes a partial one; without it that write could land just after the restart's full copy (`force`) and
    # start the proxy on a partial file. Under the lock the running copy is read again, so the partial is made from
    # what is there now.
    with _publish_lock(running):
        return _publish(path, running, force)


def _publish_lock(running):
    """The directory lock of `filestore` on the directory of the running copy (no lock file left beside it)."""
    return _fs.dir_lock(running)


def _publish(path, running, force):
    if not force and not os.path.exists(running):
        return False
    text = _fs.read_text(path, default=None)
    if text is None:
        return False
    if not force:
        try:
            now, cfg = yaml.safe_load(_fs.read_text(running)) or {}, yaml.safe_load(text) or {}
            if needs_restart(now, cfg):
                partial = removals_only(now, cfg)
                if partial == now:
                    return False
                text = yaml.safe_dump(partial, allow_unicode=True, sort_keys=False)
        except Exception:                                         # noqa: BLE001 - unreadable: the restart copies it
            return False
    _fs.atomic_write(running, text)
    return True


# ------------------------------------------------------------------------------------------------ policy
def comments_in(text):
    """How many comments a policy text carries, whole-line and trailing alike."""
    total = 0
    for line in text.splitlines():
        if line.strip().startswith("#") or re.search(r"\S\s+#", line):
            total += 1
    return total


def merge_text(base, mine, theirs):
    """Three-way merge by lines: what `mine` changed against `base`, laid onto `theirs`. None when the two edited the same
    lines differently. Two insertions at the same line both stay (`theirs` first): two writers each adding a deny entry at
    the head of the block is no conflict."""
    base, mine, theirs = (t.splitlines(True) for t in (base, mine, theirs))

    def edits(other):
        return [(i1, i2, other[j1:j2]) for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, other, autojunk=False)
                .get_opcodes() if tag != "equal"]
    steps = sorted([(i1, i2, 0, new) for i1, i2, new in edits(theirs)] + [(i1, i2, 1, new) for i1, i2, new in edits(mine)])
    out, at, last = [], 0, None
    for i1, i2, _who, new in steps:
        if last and last[:2] == (i1, i2) and last[2] == new:
            continue                                              # both made the same edit
        if i1 < at:
            return None                                           # edits of the same lines
        out += base[at:i1] + new
        at, last = i2, (i1, i2, new)
    merged = "".join(out + base[at:])
    if _duplicate_keys(merged) > _duplicate_keys("".join(base)):
        return None                                           # two insertions at one line made a key twice: the next run retries
    return merged


def _duplicate_keys(text):
    """How many mapping keys `text` repeats inside one mapping (0 when it does not parse: the callers check that)."""
    seen = []

    class Loader(yaml.SafeLoader):
        pass

    def construct(loader, node, deep=False):
        keys = [loader.construct_object(k, deep=True) for k, _v in node.value]
        try:
            seen.append(len(keys) - len(set(keys)))
        except TypeError:                                     # an unhashable key: not a plain policy mapping
            pass
        return yaml.SafeLoader.construct_mapping(loader, node, deep)
    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct)
    try:
        yaml.load(text, Loader=Loader)
    except Exception:                                         # noqa: BLE001
        return 0
    return sum(seen)


def update_policy(change, why, path=None, keep_comments=False, drop_comments=0, require=(), lock_wait=None):
    """Read the policy, let `change(text)` return the text to install, and install it, all under the plan lock.
    Returns "" when written, else a sentence saying why not (the plan lock stayed held, `change` returned None, the text would
    not parse, lacks a `require`d section, or erases comments).

    Every writer of the policy goes through here (or `write_policy`), so a read taken before somebody else's write is
    never written back over it: `change` sees the file as it is once the lock is ours.

    `keep_comments` refuses a text holding fewer comments than the file does (less `drop_comments`): a comment
    is the durable record of why a number is what it is, and a dump erased all 65 of them once.
    `require` names top-level sections that must still be there. The caller edits lines, not the whole file.

    Inside a run of `model-policy` (a door is open, see "the policy loop's door" below) a stage's write of the policy is
    checked the same way against the policy as the run's earlier stages leave it, and kept for the run's one write.
    """
    path = path or POLICY
    door = _door(path)
    if door is not None:
        return door.policy(change, why, keep_comments=keep_comments, drop_comments=drop_comments, require=require)
    try:
        with plan_lock(lock_wait):
            try:
                old = io.open(path, encoding="utf-8").read()
            except OSError:
                old = None
            text = change(old or "")
            refusal = policy_refusal(old, text, path, keep_comments, drop_comments, require)
            if refusal:
                return refusal
            _backup(path, why, None)
            _fs.atomic_write(path, text)
    except PlanBusy as busy:
        return str(busy)
    return ""


def policy_refusal(old, text, path=None, keep_comments=False, drop_comments=0, require=()):
    """Why `text` may not replace the policy `old` ("" when it may): the checks of every policy write. `old` is None when
    there was no file; `text` None when the change had nothing to change."""
    path = path or POLICY
    if text is None:
        return "nothing to change in %s - nothing written" % path
    try:
        parsed = yaml.safe_load(text)
    except Exception as error:                                    # noqa: BLE001
        return "the policy would not parse (%s) - nothing written" % str(error)[:70]
    missing = [name for name in require if not isinstance(parsed, dict) or name not in parsed]
    if missing:
        return "the policy would lack %s - nothing written" % ", ".join(missing)
    if keep_comments and old is not None:
        lost = comments_in(old) - comments_in(text) - int(drop_comments or 0)
        if lost > 0:
            return ("this write would erase %d comment(s) from %s - refused. Edit the lines you mean to change "
                    "rather than dumping the whole file back over it." % (lost, path))
    return ""


def write_policy(text, why, path=None, keep_comments=False, drop_comments=0, require=(), base=None):
    """Install a policy text (`update_policy`, which says what it returns). `base` is the text `text` was made from, when
    a long step lay between reading it and writing: the lines changed since then by somebody else are kept
    and only what `text` changed against `base` is laid onto them (a clash says so and writes nothing)."""
    def change(fresh):
        if base is None or fresh == base:
            return text
        merged = merge_text(base, text, fresh)
        if merged is None:
            raise Refused(["the policy changed under this run, on the lines it also changed - nothing written"])
        return merged
    try:
        return update_policy(change, why, path=path, keep_comments=keep_comments, drop_comments=drop_comments,
                             require=require)
    except Refused as clash:
        return clash.args[0][0]


def update_yaml(path, mutate, why, header="", lock_wait=None):
    """A small YAML mapping the gateway keeps beside the policy (the prune quarantine): `mutate(data)` edits the mapping as it is
    once the plan lock is ours, and it is installed atomically with `header` (comment lines) on top. Returns "" when written, else a
    sentence saying why not (the lock stayed held, or the file is not a mapping and is left as it is). A file that is not there yet
    starts as `{}`. A run that read the file minutes ago and writes it back whole erased what was changed meanwhile; this reads
    again under the lock."""
    problem = []

    def change(old):
        try:
            data = yaml.safe_load(old) if old.strip() else {}
        except yaml.YAMLError as error:
            problem.append("%s does not parse (%s) - nothing written" % (path, str(error)[:60]))
            return None
        if data is None:
            data = {}
        if not isinstance(data, dict):
            problem.append("%s is not a mapping - nothing written" % path)
            return None
        replacement = mutate(data)
        data = data if replacement is None else replacement
        return header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    refusal = update_policy(change, why, path=path, lock_wait=lock_wait)
    return (problem[0] if problem else refusal)


# ------------------------------------------------------------------------------------------------ the JSON stores
# Owner, 2026-10-07: every persisted store has ONE entry (write) and ONE exit (read). The gateway's JSON stores are
# named here once; a script or module that reads or writes one calls `read_json` / `write_json` / `update_json`
# with the name (or, in a test, a path) and nothing else - no private `open`, no private temporary file, no private
# `json.load` with a silent `{}`. The stores that have rules of their own (`quota_state`, `plan_limits`, `tool_probe`,
# `provider_map`) keep the rules and call these for the bytes. The low level is `filestore` (`atomic_write`, `path_lock`)
# and nothing here has a primitive of its own.
#
# name -> (file, the env var that moves it, dump options). The directory is the config's, so a test that points
# LITELLM_CONFIG at a temporary directory moves every store with it. `sort`: sorted keys (default); `mode`: 0o600
# for a file that holds key names.
STORES = {
    "quota-state": ("quota-state.json", "QUOTA_STATE_FILE", {}),
    "step-size": ("step-size.json", "STEP_SIZE_FILE", {}),
    "lane-demand": ("lane-demand.json", "LANE_DEMAND_FILE", {"sort": False}),     # lane_demand: what each lane is asked for, per call shape
    # written on a consumer's host (`model-outcomes`, a room client's profile publisher) and carried here by `litellm-usage-push`; the gateway only reads them
    "model-outcomes": ("model-outcomes.json", "MODEL_OUTCOMES_FILE", {}),
    "room-window": ("room-window.json", "ROOM_WINDOW_FILE", {}),
    "model-limits": ("model-limits.json", "QUOTA_GATE_LIMITS_FILE", {"indent": 1}),
    "bench-big": ("bench-big.json", "BENCH_BIG_FILE", {}),
    "bench": ("bench.json", "BENCH_FILE", {}),
    "tokens": ("tokens.json", "TOKENS_FILE", {"sort": False}),
    "reliability": ("reliability.json", "RELIABILITY_FILE", {"sort": False}),
    "quality-index": ("quality-index.json", "QUALITY_INDEX_FILE", {}),
    "favours": ("favours.json", "FAVOURS_FILE", {"sort": False}),       # favours: the deployments the owner put first in some lanes until a date
    "measured-rating": ("measured-rating.json", "MEASURED_RATING_FILE", {"sort": False}),   # measured_rating: our own score of an unrated model
    "probe-spend": ("probe-spend.json", "PROBE_SPEND_FILE", {}),
    "probe": ("probe.json", "PROBE_FILE", {}),
    "health": ("health.json", "HEALTH_FILE", {"sort": False}),
    "slow-routes": ("slow-routes.json", "SLOW_ROUTES_FILE", {"sort": False}),
    "answer-seen": ("answer-seen.json", "ANSWER_SEEN_FILE", {}),
    "plan-membership": ("plan-membership.json", "PLAN_MEMBERSHIP_FILE", {}),
    "stepped-off": ("stepped-off.json", "STEPPED_OFF_FILE", {"mode": 0o600}),
    "usage": ("usage.json", "USAGE_FILE", {"sort": False}),
    "guard": ("guard.json", "GUARD_FILE", {"sort": False}),
    "gateway-restarts": ("gateway-restarts.json", "GATEWAY_RESTARTS_FILE", {}),
    "providers-state": ("providers-state.json", "PROVIDERS_STATE_FILE", {"sort": False}),
    "key-health": ("key-health.json", "KEY_HEALTH_FILE", {}),        # key_health: per provider, the refusals of its key and the episode they opened
    "param-refusals": ("param-refusals.json", "PARAM_REFUSALS_FILE", {}),     # param_refusal: per deployment, the request parameters it refused and the fix (drop or set)
    "model-catalog": ("model-catalog.json", "LITELLM_CATALOG", {"sort": False}),
    "quota-replan": ("quota-replan.json", "QUOTA_REPLAN_FILE", {}),
    "providers-registry-merged": ("providers-registry.merged.json", "PROVIDER_REGISTRY_MERGED", {}),   # provider_map.publish: shipped + overlay + `_hash`, the one registry the panel reads
    "model-snapshot": ("model-snapshot.json", "MODEL_SNAPSHOT_FILE", {"sort": False}),
    "continuation-signatures": ("continuation-signatures.json", "STRIP_THINKING_SIGNATURE_FILE", {}),
    "policy-loop": ("policy-loop.json", "POLICY_LOOP_FILE", {"sort": False}),     # model-policy: when each stage last ran, what it answered
}


class Corrupt(Exception):
    """A store that exists but does not parse. It has been moved aside (`<name>.corrupt-<ts>`) and logged."""


HEAD_EVIDENCE_HOURS = 24     # the spend log keeps a day; a shorter policy value uses only the hour, the probes and the sightings


def evidence_hours(pol):
    """How long a sighting of a route answering counts: the policy's `head_evidence_hours`, else HEAD_EVIDENCE_HOURS."""
    try:
        return max(0.0, float((pol or {}).get("head_evidence_hours", HEAD_EVIDENCE_HOURS)))
    except (TypeError, ValueError):
        return float(HEAD_EVIDENCE_HOURS)


def last_answered(route, beside=None):
    """Epoch seconds when `route` (a deployment's `litellm_params.model`) was last seen answering, from the planner's
    answer-seen store, or None. The planner writes it; the guard and the planner read the same record."""
    stamp = ((read_json(store_path("answer-seen", beside), {}) or {}).get("routes") or {}).get(route)
    try:
        return float(stamp) if stamp else None
    except (TypeError, ValueError):
        return None


def store_path(where, beside=None, directory=None):
    """The file of a named store: its env var, else `directory`, else the directory of `beside` (a config a caller plans against),
    else the gateway config's. `where` itself when it is already a path."""
    if where in STORES:
        name, env, _ = STORES[where]
        return os.environ.get(env) or os.path.join(directory or os.path.dirname(beside or CONFIG) or ".", name)
    return where


def _options(where):
    """The dump options of a store, named or given by path (the file name tells which)."""
    if where in STORES:
        return STORES[where][2]
    base = os.path.basename(str(where))
    return next((spec[2] for spec in STORES.values() if spec[0] == base), {})


def _log(sentence):
    print("gateway_store: " + sentence, file=sys.stderr)


def file_lock(path, wait=15.0):
    """The lock of one store: `filestore.path_lock` (`<path>.lock`), taken for a read-modify-write. TimeoutError (an
    OSError) after `wait` seconds.

    Two writers of one file (the proxy and a timer script) each read, edited and replaced it, and the later one
    erased what the earlier had learned. The planner's `/run/model-plan.lock` is NOT used: it is held for a whole
    planning run, and a proxy call must not wait for that.
    """
    return _fs.path_lock(path, wait)


def read_json(where, default=None, strict=False, raise_unreadable=False):
    """The parsed store, `default` when there is none yet, and a loud answer when there is one that is not valid.

    Missing and corrupt are different facts: a missing file is a store nobody has written (`default`), a corrupt one
    is moved to `<name>.corrupt-<ts>` and said on stderr, so what it held is kept and its absence is not mistaken for
    "never learned". `strict` raises `Corrupt` instead of returning `default`, for a caller that must not carry on
    from nothing. An unreadable file (permissions, I/O) is said and gives `default` to a plain reader, raises `Corrupt`
    with `strict`, and re-raises the OSError with `raise_unreadable` (a writer must never take "could not read" for
    "empty" and write its default over the real file).
    """
    path = store_path(where)
    try:
        with io.open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return default
    except OSError as error:
        _log("%s cannot be read: %s" % (path, str(error)[:120]))
        if raise_unreadable:
            raise
        if strict:
            raise Corrupt(path)
        return default
    try:
        return json.loads(text)
    except ValueError as error:
        aside = "%s.corrupt-%s" % (path, time.strftime("%Y%m%dT%H%M%S"))
        try:
            _fs.move(path, os.path.dirname(path) or ".", os.path.basename(aside))
        except OSError:
            aside = "(not moved)"
        _log("%s is not valid JSON (%s); kept as %s" % (path, str(error)[:80], aside))
        if strict:
            raise Corrupt(path)
        return default


def dump_json(where, data):
    """The text `write_json` writes for `data` under the store's own dump options."""
    options = _options(where)
    return json.dumps(data, ensure_ascii=False, indent=options.get("indent", 1),
                      sort_keys=options.get("sort", True), default=str) + "\n"


def write_json(where, data, backup=None):
    """Replace the store with `data`, atomically (no reader sees half a file). Raises OSError when it cannot.
    `backup` is a suffix (`.bak-merge`): the file as it was is kept beside it first."""
    path = store_path(where)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if backup:
        _backup(path, "", backup)
    mode = _options(where).get("mode")
    _fs.atomic_write(path, dump_json(where, data), mode=mode or 0o644, keep=mode is None)


def update_json(where, mutate, default=None, wait=15.0, backup=None):
    """Read the store, let `mutate(data)` edit it (or return a replacement), and write it when it changed.

    The one read-modify-write: it runs under the store's lock, so two writers never lose each other's change. A store
    that is corrupt is moved aside and starts again from `default` - the data was already unusable. `default` is a
    value or a zero-argument callable. Returns True when a write happened. Raises OSError when the lock is not
    got in `wait` seconds, or the file exists and cannot be read (it is left untouched), or cannot be written; the
    caller decides whether that is fatal.
    """
    path = store_path(where)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with file_lock(path, wait):
        fresh = default() if callable(default) else copy.deepcopy(default)
        data = read_json(where, fresh, raise_unreadable=True)         # an unreadable file raises: never overwritten
        before = json.dumps(data, sort_keys=True, default=str)
        replacement = mutate(data)
        data = data if replacement is None else replacement
        if json.dumps(data, sort_keys=True, default=str) == before and os.path.exists(path):
            return False
        write_json(where, data, backup)
    return True


def append_line(where, line):
    """Append one line to a log in one `write` (O_APPEND: concurrent appenders do not interleave a short line)."""
    path = store_path(where)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(descriptor, (str(line).rstrip("\n") + "\n").encode("utf-8"))
    finally:
        os.close(descriptor)


# ------------------------------------------------------------------------------------------------ reload, plan
def reload_gateway(why, now=False, timeout=900, force=False, urgent=False):
    """Ask `litellm-reload` to apply the config on disk. `now` skips its debounce and waits for readiness;
    `force` restarts even when the file matches what was last applied (the proxy is what is wrong); `urgent` says
    the write replaces a dead head, so it is not one that may wait for a restart that happens anyway."""
    command = ([RELOAD] + (["--now"] if now else []) + (["--force"] if force else []) + (["--urgent"] if urgent else [])
               + ["--why", str(why)[:120]])
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def reload_pending():
    """Is a deferred `litellm-reload` still waiting to restart the proxy? (its timer or its service is active)

    `litellm-reload --now` returns at once when requests are in flight ("deferring the restart 30s") and
    leaves a systemd callback to do it; until that callback has run, `/health/readiness` answers for the OLD
    proxy. Measured 2026-10-04 05:24:51-05:25:22: model-autoroute-apply's `settle()` saw readiness at once,
    verified six tiers against a proxy that restarted under it (`Connection refused` on fast and bulk, 429 on
    review and reasoning) and rolled a good weekly plan back, exit 1. A caller that waits for readiness must
    also wait for this to be False.
    """
    for unit in ("litellm-reload-pending.timer", "litellm-reload-pending.service"):
        try:
            if subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0:
                return True
        except OSError:                                           # no systemd here: nothing is waiting
            return False
    return False


def plan_command(lanes=(), urgent=None, verify=None, reprobe=False, probe_timeout=None, plan=None):
    """The `model-plan --apply --write` argument list for one request (see `request_plan`)."""
    command = [plan or PLAN, "--apply", "--write"]
    if lanes:
        command += ["--lanes", ",".join(sorted(set(str(lane) for lane in lanes)))]
    for lane, route in sorted((urgent or {}).items()):
        command += ["--urgent", "%s=%s" % (lane, route or "")]
    if verify is True:
        command += ["--verify"]
    elif verify is False:
        command += ["--no-verify"]
    if reprobe:
        command += ["--reprobe"]
    if probe_timeout:
        command += ["--probe-timeout", str(int(probe_timeout))]
    return command


def request_plan(lanes=(), urgent=None, verify=None, reprobe=False, probe_timeout=None, timeout=1800, plan=None,
                 reload_urgent=False):
    """Run `model-plan --apply --write`: how a decision about lane membership or order takes effect. Every caller asks
    here (`model-repair`, `quota-replan`, `quota-watch`, `model-daily-cap`, `model-guard`, `model-refusals`,
    `model-autoroute`, `litellm-unpin`, `last-chance-scrub`, `measured_rating`, `model-favour`), so a plan request has one shape;
    on a timer only `model-policy` asks (its stages are the first eight), `model-autoroute` weekly and `measured_rating` hourly.

    `lanes` narrows the run to the lanes the caller's fact is about. Measured on 104, 2026-10-10: quota-replan re-ran
    the whole planner with live probes 7 times for one row's slow mark each, and a transient probe moved members of
    unrelated lanes; model-repair asked once per tier, 3 restarts in 3 minutes (09:36-09:39). `urgent` maps a lane
    to the route its caller measured dead at its head ("" = the whole lane is dead): the planner replaces that head
    even when its own re-probe reads busy (a 429 is "busy, kept", so a dead head that answers 429 stayed the head).

    Returns the finished process (output captured). The planner takes its own lock and refuses what breaks an
    invariant, so a caller that has recorded its decision (a deny, a pin, a pause) only asks.

    `reload_urgent`: the reason is a route that is broken, spent, refusing or capped (the caller has no dead head to name
    in `urgent`), so the restart that applies the write may not wait for one that happens anyway (`litellm-reload
    --urgent`). It reaches the planner as FREE_LLM_RELOAD_URGENT=1 (`modelplan.write`).

    Inside a run of `model-policy` the request waits for the run's one planner run (merged with the other stages' requests,
    `merge_plan_asks`) and returns that run's process: the same object, its real exit code and output.
    """
    ask = {"lanes": tuple(lanes or ()), "urgent": dict(urgent or {}), "verify": verify, "reprobe": bool(reprobe),
           "probe_timeout": probe_timeout, "timeout": timeout, "plan": plan, "reload_urgent": bool(reload_urgent)}
    door = _door()
    if door is not None:
        return door.plan(ask)
    command = " ".join(shlex.quote(part) for part in plan_command(lanes, urgent, verify, reprobe, probe_timeout, plan))
    flag = "export FREE_LLM_RELOAD_URGENT=1; " if reload_urgent else ""          # not `exec VAR=1 cmd`: exec takes no assignment
    return subprocess.run(["bash", "-lc", "set -a; . /etc/litellm/.env 2>/dev/null; set +a; %sexec %s" % (flag, command)],
                          capture_output=True, text=True, timeout=timeout)


def merge_plan_asks(asks):
    """The one `request_plan` that answers several: the lanes of all (no lanes in any ask = the whole plan), every urgent head (a
    whole dead lane, "", wins over one dead route), verification and a re-probe when any asked, the longest timeouts, and an urgent
    restart when any reason was urgent. `asks` are the argument dicts `request_plan` builds. Pure."""
    asks = [dict(a) for a in asks]
    if not asks:
        return {}
    lanes = () if any(not a.get("lanes") for a in asks) else tuple(sorted({str(l) for a in asks for l in a["lanes"]}))
    urgent = {}
    for ask in asks:
        for lane, route in (ask.get("urgent") or {}).items():
            if lane not in urgent or not route:
                urgent[lane] = route or ""                        # the first dead head named stays, unless the lane is wholly dead
    verifies = [a.get("verify") for a in asks]
    verify = True if True in verifies else (False if verifies and all(v is False for v in verifies) else None)
    timeouts = [a["probe_timeout"] for a in asks if a.get("probe_timeout")]
    return {"lanes": lanes, "urgent": urgent, "verify": verify, "reprobe": any(a.get("reprobe") for a in asks),
            "probe_timeout": max(timeouts) if timeouts else None, "timeout": max(int(a.get("timeout") or 1800) for a in asks),
            "plan": next((a["plan"] for a in asks if a.get("plan")), None),
            "reload_urgent": any(a.get("reload_urgent") for a in asks)}


# ------------------------------------------------------------------------------------------------ the policy loop's door
# `model-policy` runs the policy writers (quota-watch, quota-replan, model-daily-cap, model-refusals, litellm-unpin,
# last-chance-scrub, model-guard, model-repair) as stages of ONE process, on one timer. While it runs it holds a door open here:
# a stage's `update_policy` / `write_policy` is checked against the policy as the run's earlier stages leave it and kept, and its
# `request_plan` waits. When every stage has finished or waits, the loop writes the policy ONCE (each kept change applied again,
# in stage order, to the file as it is under the plan lock) and runs the planner ONCE for all the waiting requests; each waiting
# stage then goes on with that run's real result. Nine timers each re-planning and restarting the proxy on their own clock is what
# this replaces. Outside that process - a tool run by hand, the panel, the weekly autoroute - no door is open and nothing changes.
# The door takes only calls made by a stage's own thread (`door.takes`); any other thread of the process writes as before.
_DOORS = []


def open_door(door):
    """Install the loop's door (one at a time). `door.takes(path)` says whether the calling thread is a stage of the loop and
    `path` (None for a plan request) is the policy it keeps; `door.policy(change, why, **checks)` and `door.plan(ask)` answer for
    `update_policy` and `request_plan`."""
    if _DOORS:
        raise RuntimeError("a policy loop door is already open in this process")
    _DOORS.append(door)


def close_door(door):
    if door in _DOORS:
        _DOORS.remove(door)


def _door(path=None):
    """The open door, when it takes this call: a policy write of the policy it keeps (`path`), or a plan request (no path)."""
    if not _DOORS:
        return None
    door = _DOORS[0]
    try:
        return door if door.takes(path) else None
    except Exception:                                             # noqa: BLE001 - a door that cannot say is not open
        return None
