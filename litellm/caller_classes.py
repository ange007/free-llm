# -*- coding: utf-8 -*-
"""What each class of caller is allowed and held to: ONE table, read by `callers.class_policy`.

The gateway tells its callers apart by the virtual key they present (`callers`). Before this table four settings each said, for the same callers, one behaviour:
who is kept on the link that holds their prompt cache (`ROOM_STICKY_CALLERS`), who may wait for a lane (`LANE_WAIT_CALLERS`) and so on. A caller now belongs to
one CLASS, and the class says all of it:

    class     who (match)                                         sticky          wait                  price     key defaults (a key tool's, `limits`)
    agent     `AGENT_CALLERS`, default `room-*`                   yes (non-stream) chain               lane      rpm 120, paid_budget 2 a 24h
    service   `SERVICE_CALLERS`, default none                     no              chain                 lane      -
    client    key metadata `free_llm_class: client`, else         yes             20 s                  client    rpm 30, paid_budget 0 a 24h
              `CLIENT_CALLERS`, default `client-*`
    other     everything else, the master key included           no              chain                 lane      -

`sticky`: the caller's lane is held to the link that answered last (`room_sticky`). `wait`: how long a request that found its lane out of quota may sleep for the return
of a link (`lane_wait`): `chain` is the present bound (`min(deadline, start + CHAIN) - MIN_LINK`), a number is the seconds the sleeping may take from the first failed walk, inside
that bound, and 0 is never. `price`: `lane` - the role's own `paid` rule decides, as before; `client` - the client price rule (priced rows only under the key's paid budget,
included and unknown rows never). `limits`: what a key tool gives a new key of the class. `key_wait`: how long a request whose group the gateway's counter holds out
whole (a key at its account limit, a model at its learned one or at its day's pace: `quota_gate.meter_gate`) may wait in the filter for the hold to end instead of falling
to the next link; None is the gateway's `KEY_RATE_WAIT_SECONDS` (5). An agent waits 10 s: a room's prompt is cached on its link (~22k of 25k tokens on a code step), so a
few seconds at the link are cheaper than a cold fallback; `callers: {agent: {key_wait: 5}}` puts it back to what every class waited before 2026-11-04.

A key's own metadata may name ONE class, `client` (`KEY_CLASSES`), because that can only move a key down: a client is held to the client price rule and a short wait. `agent` and `service`
are no business of a key's metadata (a key's owner can update its own metadata, and an agent is held to less); they come from the host's patterns only. `rung` (the last-chance purse)
and `lead` (the strong single-shot lane) are not classes at all, they stay host patterns (`LAST_CHANCE_CALLERS`, `LEAD_CALLERS`), so no key metadata can reach them.

The host's policy (`providers.yaml`) may override any behaviour field of a class with a `callers:` block, `callers: {other: {wait: 0}}`; a value a field cannot hold is ignored.

Stdlib only; imported by the gateway callbacks, which the proxy loads from its own directory.
"""
import os
import sys

for _base in (os.path.dirname(os.path.abspath(__file__)), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"),
              os.environ.get("FREE_LLM_LIB") or "/usr/local/lib/free-llm"):   # beside this file (/etc/litellm), a checkout's lib/, else $FREE_LLM_LIB
    if os.path.isfile(os.path.join(_base, "filestore.py")):
        if _base not in sys.path:
            sys.path.insert(0, _base)
        break
import filestore as fs                                           # noqa: E402  (the one door every file is written through; stdlib only)

CLASSES = ("agent", "service", "client", "other")
KEY_CLASSES = ("client",)                                # the only class a key's metadata may name: it can only move a key down
MATCH_ORDER = ("agent", "service", "client")           # the first class whose patterns fit the alias wins; `other` is what no class claims

TABLE = {
    "agent": {"match": "AGENT_CALLERS", "default": "room-*", "sticky": True, "wait": "chain", "price": "lane",
              "limits": {"rpm": 120, "paid_budget": 2.0, "window": "24h"}, "key_wait": 10.0},
    "service": {"match": "SERVICE_CALLERS", "default": "", "sticky": False, "wait": "chain", "price": "lane", "limits": None, "key_wait": None},
    "client": {"match": "CLIENT_CALLERS", "default": "client-*", "sticky": True, "wait": 20.0, "price": "client",
               "limits": {"rpm": 30, "paid_budget": 0.0, "window": "24h"}, "key_wait": None},
    "other": {"match": None, "default": "", "sticky": False, "wait": "chain", "price": "lane", "limits": None, "key_wait": None},
}
PRICES = ("lane", "client")

_LAST = {"block": {}}                                  # the last `callers:` block that was read from a policy that could be read


def _seconds(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _valid(field, value):
    """True when `field` can hold `value` (a typo in the policy is ignored, never a crash or a new meaning)."""
    if field == "sticky":
        return isinstance(value, bool)
    if field == "wait":
        return value == "chain" or _seconds(value)
    if field == "price":
        return value in PRICES
    if field == "limits":
        return value is None or (isinstance(value, dict) and all(k in ("rpm", "paid_budget", "window") for k in value))
    if field == "key_wait":
        return value is None or _seconds(value)
    return False


def _host_block():
    """The policy's `callers:` block: the last one read from a policy that could be read (an unreadable or empty file is not a decision to forget it)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.append(here)
    try:
        import pool_limits
        pol = pool_limits.policy()
    except Exception:                                  # noqa: BLE001 - no policy reader: the shipped table
        return _LAST["block"]
    if isinstance(pol, dict) and pol:
        block = pol.get("callers")
        _LAST["block"] = block if isinstance(block, dict) else {}
    return _LAST["block"]


def policy_of(cls, block=None):
    """The behaviour of class `cls`: the shipped row, with the fields the policy's `callers:` block (`block`, else the host's) states for it laid over. A copy."""
    cls = cls if cls in TABLE else "other"
    out = dict(TABLE[cls])
    own = (_host_block() if block is None else block)
    own = own.get(cls) if isinstance(own, dict) else None
    for field, value in (own.items() if isinstance(own, dict) else ()):
        if field in out and field not in ("match", "default") and _valid(field, value):
            out[field] = value
    return out


def waits(policy):
    """The wait of a class policy as `None` (never) | `"chain"` | seconds (> 0)."""
    value = policy.get("wait")
    if value == "chain":
        return "chain"
    return float(value) if _seconds(value) and value > 0 else None


# ---- the one-off translation of the two settings this table replaced (install.sh runs it; it does nothing on a host that set neither) ---------------------------------
LEGACY = ("ROOM_STICKY_CALLERS", "LANE_WAIT_CALLERS")
LEGACY_DEFAULTS = {"ROOM_STICKY_CALLERS": "room-*", "LANE_WAIT_CALLERS": "*"}
NEW = ("AGENT_CALLERS", "SERVICE_CALLERS", "CLIENT_CALLERS")


def _words(value):
    return tuple(str(value).replace(",", " ").split())


def translate(env):
    """`(settings, callers)` for a host whose hooks.env (`env`, a dict) still sets `ROOM_STICKY_CALLERS` or `LANE_WAIT_CALLERS`, else None.

    `settings` is `{name: value}` to write to hooks.env, `callers` the policy's `callers:` block to add. What each old pattern was decides its class:
      * pinned AND waited: `AGENT_CALLERS`;
      * waited, not pinned: `SERVICE_CALLERS`;
      * pinned, did not wait: `CLIENT_CALLERS` (the shipped client pattern kept) - and because a client waits 20 s and these never waited, `client: {wait: 0}` goes into the
        policy, so the translation changes nobody's behaviour. A host that wants the client's short wait for them deletes that line;
      * `LANE_WAIT_CALLERS` that was not `*`: `other: {wait: 0}` (the master key and every key no class claims never waited);
      * an empty `ROOM_STICKY_CALLERS` (the pin was off): `sticky: false` for the classes that are pinned by default."""
    if not any(name in env for name in LEGACY):
        return None
    sticky = _words(env.get("ROOM_STICKY_CALLERS", LEGACY_DEFAULTS["ROOM_STICKY_CALLERS"]))
    wait = _words(env.get("LANE_WAIT_CALLERS", LEGACY_DEFAULTS["LANE_WAIT_CALLERS"]))
    every = "*" in wait
    agent = [p for p in sticky if every or p in wait]
    client = [p for p in sticky if p not in agent]
    service = [p for p in wait if p != "*" and p not in sticky]
    settings = {"AGENT_CALLERS": ",".join(agent)}
    if service:
        settings["SERVICE_CALLERS"] = ",".join(service)
    if client:
        settings["CLIENT_CALLERS"] = ",".join(client + [p for p in _words(TABLE["client"]["default"]) if p not in client])
    block = {}
    if not every:
        block["other"] = {"wait": 0}
    if client:
        block["client"] = {"wait": 0}
    if not sticky:
        block["agent"] = {"sticky": False}
        block["client"] = {"sticky": False}
    return settings, block


def _write_through(path, body):
    """Replace the file at `path` (its link target when it is a symlink: the link stays a link) with `body`, atomically, keeping its mode and owner; a new file is 0644."""
    fs.atomic_write(os.path.realpath(path), body, mode=0o644)    # an existing file keeps its mode and owner (a non-root caller cannot give the owner back: the mode protects it)


def migrate(hooks_path, policy_path=None, write=True):
    """Translate `hooks_path` once; the old lines stay as comments. Returns the lines that say what was done ([] when nothing was).

    Order: the policy first, the hooks.env after, so a failure leaves the old lines active and a re-run tries again. When the translation needs a policy block and the policy file
    is missing or cannot be written, nothing is changed and the line says so. A name of the new settings that hooks.env already sets is the operator's: then the old lines are
    only commented out, no line is appended (a later line would win over the operator's)."""
    import re
    try:
        with open(hooks_path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return []
    env, present = {}, set()
    for raw in text.splitlines():
        found = re.match(r"\s*(?:export\s+)?(%s)=(.*)$" % "|".join(LEGACY + NEW), raw)
        if not found:
            continue
        if found.group(1) in NEW:
            present.add(found.group(1))
            continue
        value = found.group(2).strip()
        env[found.group(1)] = value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"" else value
    done = translate(env)
    if done is None:
        return []
    settings, block = done
    old = ", ".join("%s=%s" % (k, env[k]) for k in LEGACY if k in env)
    new = re.sub(r"(?m)^(\s*(?:export\s+)?(?:%s)=.*)$" % "|".join(LEGACY), r"#migrated to caller classes: \1", text)
    if present:
        said = ["hooks.env: %s commented out; %s already set there and left as it is (nothing appended)" % (old, ", ".join(sorted(present)))]
    else:
        said = ["hooks.env: %s -> %s" % (old, ", ".join("%s=%s" % kv for kv in settings.items()))]
        new = new.rstrip("\n") + "\n\n# caller classes (litellm/caller_classes.py), translated from ROOM_STICKY_CALLERS / LANE_WAIT_CALLERS\n" + "".join('%s="%s"\n' % kv for kv in settings.items())
    policy_new = None
    if block:
        try:
            with open(policy_path or "", encoding="utf-8") as handle:
                policy_text = handle.read()
        except OSError:
            return ["not migrated: the old settings need `callers: %s` in the policy and %s cannot be read; hooks.env is untouched, install again once it exists" % (block, policy_path or "(no policy given)")]
        if re.search(r"(?m)^callers:", policy_text):
            said.append("providers.yaml: has a `callers:` block already; not touched (the translation wanted %s)" % block)
        else:
            policy_new = policy_text.rstrip("\n") + "\n\ncallers:\n" + "".join(
                "  %s:\n%s" % (c, "".join("    %s: %s\n" % (f, str(v).lower() if isinstance(v, bool) else v) for f, v in b.items())) for c, b in block.items())
            said.append("providers.yaml: callers: %s" % block)
    if write:
        try:
            if policy_new is not None:
                _write_through(policy_path, policy_new)
            _write_through(hooks_path, new)
        except OSError as error:
            return ["not migrated: %s (the old settings stay active; install again)" % error]
    return said


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--migrate":
        for line in migrate(args[1], args[2] if len(args) > 2 else None):
            print("caller classes: " + line)
    else:
        print("usage: caller_classes.py --migrate HOOKS_ENV [PROVIDERS_YAML]")
        sys.exit(2)
