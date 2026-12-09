# -*- coding: utf-8 -*-
"""`litellm/caller_classes.py` and `callers.class_of`: a caller belongs to one class, and the class says whether it is pinned to a link and how long it waits.

Plain assertions, no pytest, no litellm, no network: `python3 tests/caller-classes.py`. It needs PyYAML (the policy is read as the proxy reads it).

  1. the class is read from the key (its metadata, then the host's patterns), from proxy-set fields only: a body cannot name its own class
  2. the metadata of a key may name `client` and no other class (it can only move a key down): `agent`, `service`, `rung` and `lead` stay host patterns
  3. the shipped table, the policy's `callers:` block over it, and a block that cannot be read
  4. `room_sticky` and `lane_wait` act on the class: who is pinned, how long a short-patience caller may sleep
  5. THE GOLDEN: the hooks.env of the deployment this was built for (ROOM_STICKY_CALLERS, LANE_WAIT_CALLERS) is translated by `caller_classes.migrate`, and then every key alias seen in
     a week of synthetic key aliases (`tests/fixtures-gen/caller_aliases.py`, aliases and counts only) is pinned and waits exactly as it did under the two settings, except the
     client keys, which become `client` (pinned, 20 s)
"""
import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
LITELLM = os.path.join(HERE, "..", "litellm")
SCRATCH = tempfile.mkdtemp(prefix="caller-classes-")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
sys.path.insert(0, LITELLM)
os.environ["FREE_LLM_LIB"] = os.path.join(HERE, "..", "lib")
os.environ["FREE_LLM_ETC"] = SCRATCH                         # hooks.env is read from here
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
for name in ("ROOM_STICKY_CALLERS", "LANE_WAIT_CALLERS", "AGENT_CALLERS", "SERVICE_CALLERS", "CLIENT_CALLERS", "LEAD_CALLERS", "LAST_CHANCE_CALLERS"):
    os.environ.pop(name, None)

import callers                                               # noqa: E402
import caller_classes                                        # noqa: E402

failed = []


def check(what, condition, detail=""):
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))
    if not condition:
        failed.append(what)


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LITELLM, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rs = load("room_sticky_under_test", "room_sticky.py")
lw = load("lane_wait_under_test", "lane_wait.py")


class Auth(object):
    """What the proxy stores: an object with the key's fields (UserAPIKeyAuth), not a dict."""

    def __init__(self, alias, metadata=None, api_key="hashed-token"):
        self.key_alias, self.api_key, self.metadata = alias, api_key, metadata


def chat(alias, key_meta=None, body=None):
    """`/chat/completions`: the proxy's dict is `metadata` (the body's own merged in)."""
    return {"metadata": dict(body or {}, user_api_key_auth=Auth(alias, key_meta), user_api_key_alias=alias)}


def messages(alias, key_meta=None, body=None):
    """`/v1/messages`: the proxy's dict is `litellm_metadata`, `metadata` is the request body's own."""
    return {"litellm_metadata": {"user_api_key_auth": Auth(alias, key_meta), "user_api_key_alias": alias}, "metadata": dict(body or {})}


def write(name, text):
    with open(os.path.join(SCRATCH, name), "w", encoding="utf-8") as handle:
        handle.write(text)
    callers.reset()                                          # hooks.env is read again only when its stat changes: two writes inside one clock tick must not be taken for one


def settings(**lines):
    write("hooks.env", "".join("%s=%s\n" % kv for kv in lines.items()))


def reset(policy_text="enabled: []\n"):
    write("providers.yaml", policy_text)
    caller_classes._LAST["block"] = {}
    try:
        import pool_limits
        pool_limits.reset()
        pool_limits.POLICY_FILE = os.environ["LITELLM_POLICY"]
    except ImportError:
        pass


try:
    # ---- 1. who is a client, an agent, a service -------------------------------------------------------------------------------------
    reset()
    settings()
    check("a room key is an agent by the shipped pattern, on both routes", callers.class_of(chat("room-a1b2c3d4-x")) == "agent" and callers.class_of(messages("room-a1b2c3d4-x")) == "agent")
    check("`client-*` is a client, every other key is `other`, and the master key (no alias) is `other`",
          callers.class_of(chat("client-ide")) == "client" and callers.class_of(chat("pc")) == "other" and callers.class_of(chat(None)) == "other" and callers.class_of({}) == "other")
    check("a key whose metadata says `free_llm_class: client` is a client whatever its alias", callers.class_of(chat("pc", {"free_llm_class": "client"})) == "client"
          and callers.class_of(messages("pc", {"free_llm_class": "client"})) == "client")
    settings(AGENT_CALLERS="batch-*", SERVICE_CALLERS="bridge-*,batch-*", CLIENT_CALLERS="ide,batch-*")
    check("... the first class whose patterns fit wins, and `room-*` is no longer an agent once the host names its own",
          callers.class_of(chat("batch-1")) == "agent" and callers.class_of(chat("bridge-1")) == "service" and callers.class_of(chat("ide")) == "client"
          and callers.class_of(chat("room-a1b2c3d4-x")) == "other")
    settings(AGENT_CALLERS="*")
    check("a `*` pattern claims every key with an alias, never the master key", callers.class_of(chat("anything")) == "agent" and callers.class_of(chat(None)) == "other")
    settings()
    spoof = {"free_llm_class": "client", "user_api_key_metadata": {"free_llm_class": "client"}, "user_api_key_alias": "client-spoof"}
    check("the request body cannot name its own class (`metadata` of /v1/messages, the chat body's metadata, a flat field)",
          callers.class_of(messages("pc", None, spoof)) == "other" and callers.class_of(chat("pc", None, spoof)) == "other" and callers.class_of(chat("pc", {}, spoof)) == "other")
    check("without the proxy's object the proxy-named dict's `user_api_key_metadata` is read, and a body that has a `litellm_metadata` beside it is not",
          callers.class_of({"metadata": {"user_api_key_alias": "pc", "user_api_key_metadata": {"free_llm_class": "client"}}}) == "client"
          and callers.class_of({"litellm_metadata": {"user_api_key_alias": "pc"}, "metadata": {"user_api_key_metadata": {"free_llm_class": "client"}}}) == "other")
    check("odd input is `other`", all(callers.class_of(k) == "other" for k in (None, {"metadata": "text"}, {"litellm_params": 5}, {"metadata": {"user_api_key_auth": {"metadata": {}}}})))

    # ---- 2. what a key's metadata may name ---------------------------------------------------------------------------------------------
    check("the one class a key's metadata may name is `client` (it can only move a key down)", tuple(caller_classes.KEY_CLASSES) == ("client",))
    check("a key cannot name `agent`, `service`, `other`, `rung`, `lead` or anything else: the host patterns decide (a key owner can update its own metadata)",
          all(callers.class_of(chat("pc", {"free_llm_class": c})) == "other" for c in ("agent", "service", "other", "rung", "lead", "last-chance", "admin", "", None, 5, ["client"]))
          and callers.class_of(chat("room-a1b2c3d4-x", {"free_llm_class": "service"})) == "agent")
    check("a key with the metadata `client` is held down even where a host pattern says `agent`", callers.class_of(chat("room-a1b2c3d4-x", {"free_llm_class": "client"})) == "client")
    check("a key that says `agent` is no `rung`: the gates read the alias and the host patterns, never the class",
          callers.alias_of(chat("last-resort-1", {"free_llm_class": "agent"})) == "last-resort-1" and callers.class_of(chat("last-resort-1", {"free_llm_class": "agent"})) == "other"
          and "class_of" not in open(os.path.join(LITELLM, "last_chance.py"), encoding="utf-8").read() + open(os.path.join(LITELLM, "lead_lane.py"), encoding="utf-8").read())

    # ---- 3. the table, the policy over it, a policy that cannot be read ------------------------------------------------------------------
    shipped = {c: caller_classes.policy_of(c) for c in caller_classes.CLASSES}
    check("shipped: agent and client are pinned, service and other are not; agent, service and other wait the chain, a client 20 s; the client price rule is the client's",
          [shipped[c]["sticky"] for c in caller_classes.CLASSES] == [True, False, True, False]
          and [shipped[c]["wait"] for c in caller_classes.CLASSES] == ["chain", "chain", 20.0, "chain"] and [shipped[c]["price"] for c in caller_classes.CLASSES] == ["lane", "lane", "client", "lane"],
          shipped)
    check("key defaults: a client key is rpm 30 and $0 a 24h, an agent key rpm 120 and $2; the others have none", shipped["client"]["limits"] == {"rpm": 30, "paid_budget": 0.0, "window": "24h"}
          and shipped["agent"]["limits"]["rpm"] == 120 and shipped["other"]["limits"] is None and shipped["service"]["limits"] is None)
    reset("callers:\n  other:\n    wait: 0\n  client:\n    wait: 5\n    sticky: false\n    price: bogus\n  agent:\n    wait: -1\n  nonsense:\n    wait: 1\n")
    block = {c: caller_classes.policy_of(c) for c in caller_classes.CLASSES}
    check("the policy's `callers:` block overrides a field of a class, and what a field cannot hold is ignored",
          block["other"]["wait"] == 0 and block["client"]["wait"] == 5 and block["client"]["sticky"] is False and block["client"]["price"] == "client" and block["agent"]["wait"] == "chain",
          block)
    check("`waits`: never for 0, the chain, or seconds", caller_classes.waits({"wait": 0}) is None and caller_classes.waits({"wait": "chain"}) == "chain" and caller_classes.waits({"wait": 20.0}) == 20.0)
    check("a request is told its class and that class's behaviour", callers.class_policy(chat("client-x"))["class"] == "client" and callers.class_policy(chat("client-x"))["wait"] == 5
          and callers.class_policy(chat(None))["wait"] == 0)
    os.remove(os.path.join(SCRATCH, "providers.yaml"))
    caller_classes._LAST["block"] = {"other": {"wait": 0}}
    try:
        import pool_limits
        pool_limits.reset()                                  # the cache of the policy it read a moment ago would answer for the file that is gone
    except ImportError:
        pass
    check("a policy that cannot be read keeps the last block it read, it does not forget it", caller_classes.policy_of("other")["wait"] == 0)
    reset()
    check("a policy with no `callers:` block is the shipped table", caller_classes.policy_of("other")["wait"] == "chain")

    # ---- 4. the modules that act on the class --------------------------------------------------------------------------------------------
    class Router(object):
        groups = {"lane": ["d0"], "lane-fb1": ["d1"]}
        fallbacks = [{"lane": ["lane-fb1"]}]

        def get_model_list(self, model_name=None):
            return [{"model_info": {"id": i}} for i in self.groups.get(model_name, [])]

    def pinned(kwargs, stream=False):
        return rs.decide(Router(), "lane", stream, kwargs, 1_000_000.0) is not None

    settings()
    check("room_sticky pins an agent and a client, not a service or an `other` key, and no stream",
          pinned(chat("room-a1b2c3d4-x")) and pinned(chat("client-ide")) and not pinned(chat("pc")) and not pinned(chat(None)) and not pinned(chat("client-ide"), stream=True)
          and pinned(chat("pc", {"free_llm_class": "client"})))
    settings(SERVICE_CALLERS="bridge-*")
    check("... and not a service", not pinned(chat("bridge-1")))
    reset("callers:\n  agent:\n    sticky: false\n")
    check("the policy can switch a class's pin off", not pinned(chat("room-a1b2c3d4-x")) and pinned(chat("client-ide")))
    reset()

    T0 = 1_000_000.0
    clock, slept = [T0], []

    async def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    lw._now, lw._sleep, lw.JITTER, lw.STAGGER = (lambda: clock[0]), fake_sleep, 0.0, 0.0
    lw._spent_now = lambda: {}
    state = {"deadline": T0 + 1000, "start": T0, "patience": 300}           # the chain's bound is T0 + 280

    def walk(returns_in, limit):
        clock[0], slept[:] = T0, []
        lw.live_rows = lambda router, alias, now, spent=None, keep=None: ([("d0", T0 + returns_in)], {})
        try:
            asyncio.run(lw._walk_again(None, "lane", Exception("429"), state, 1, limit))
            return "slept %.0f" % sum(slept)
        except lw.LaneOutOfQuota:
            return "gave up"

    check("lane_wait: the chain bound waits for a link that returns in 60 s", walk(60, None) == "slept 60", walk(60, None))
    check("... a client's 20 s waits for one that returns in 15 s and gives up on one that returns in 60 s: a short patience ends by its limit, inside the chain bound",
          walk(15, T0 + 20) == "slept 15" and walk(60, T0 + 20) == "gave up", (walk(15, T0 + 20), walk(60, T0 + 20)))
    check("... and the chain bound still wins over a longer limit", walk(290, T0 + 1000) == "gave up")
    source = open(os.path.join(LITELLM, "lane_wait.py"), encoding="utf-8").read()
    check("the per-behaviour settings are gone from the readers (the classes' patterns are the only reading)",
          "ROOM_STICKY_CALLERS" not in open(os.path.join(LITELLM, "room_sticky.py"), encoding="utf-8").read().replace("`ROOM_STICKY_CALLERS`", "")
          and "waits_allowed" not in source and "wait_callers" not in source and not hasattr(rs, "sticks") and not hasattr(lw, "waits_allowed"))

    # ---- 5. the golden: the two old settings, translated, against a week of key aliases ------------------------------------------------
    HEX = "[0-9a-f]" * 8
    OLD_STICKY = "room-%s-*,ide-1" % HEX
    OLD_WAIT = "room-%s-*,chat-bot-*" % HEX
    HOOKS, POLICY = os.path.join(SCRATCH, "hooks.env"), os.path.join(SCRATCH, "providers.yaml")
    write("hooks.env", "FREE_LLM_NOTIFY=\nLANE_WAIT_CALLERS=\"%s\"\nLEAD_CALLERS=\"lead-1,chat-bot-*\"\nLAST_CHANCE_CALLERS=\"last-resort-1\"\nROOM_STICKY_CALLERS=\"%s\"\n" % (OLD_WAIT, OLD_STICKY))
    write("providers.yaml", "enabled: []\n")
    said = caller_classes.migrate(HOOKS, POLICY)
    hooks_after = open(HOOKS, encoding="utf-8").read()
    policy_after = open(POLICY, encoding="utf-8").read()
    print("      migration said: " + " | ".join(said))
    check("the translation: the patterns that were pinned AND waited are AGENT_CALLERS, the rest of the waiters SERVICE_CALLERS, the rest of the pinned CLIENT_CALLERS (with the shipped one kept)",
          'AGENT_CALLERS="room-%s-*"\n' % HEX in hooks_after and 'SERVICE_CALLERS="chat-bot-*"\n' in hooks_after and 'CLIENT_CALLERS="ide-1,client-*"\n' in hooks_after, hooks_after)
    check("... the old settings are comments and the other lines stand", "#migrated to caller classes: ROOM_STICKY_CALLERS=" in hooks_after and "#migrated to caller classes: LANE_WAIT_CALLERS=" in hooks_after
          and 'LEAD_CALLERS="lead-1,chat-bot-*"' in hooks_after and "FREE_LLM_NOTIFY=" in hooks_after)
    check("... a narrowed LANE_WAIT_CALLERS adds `other: {wait: 0}` to the policy, and the pinned patterns that never waited keep not waiting (`client: {wait: 0}`); a second run changes nothing",
          "callers:\n  other:\n    wait: 0\n  client:\n    wait: 0\n" in policy_after and caller_classes.migrate(HOOKS, POLICY) == [] and open(HOOKS, encoding="utf-8").read() == hooks_after, policy_after)
    check("a hooks.env that sets neither is left alone", caller_classes.translate({"FREE_LLM_NOTIFY": ""}) is None
          and caller_classes.translate({"LANE_WAIT_CALLERS": "*", "ROOM_STICKY_CALLERS": "room-*"}) == ({"AGENT_CALLERS": "room-*"}, {}))
    check("an empty ROOM_STICKY_CALLERS (the pin was off) becomes `sticky: false`", caller_classes.translate({"ROOM_STICKY_CALLERS": ""})[1].get("agent") == {"sticky": False})

    def fresh():
        caller_classes._LAST["block"] = {}
        callers.reset()
        try:
            import pool_limits
            pool_limits.reset()
        except ImportError:
            pass

    # what the operator adds by hand: the client keys, beside the translated one
    with open(HOOKS, "a", encoding="utf-8") as handle:
        handle.write("CLIENT_CALLERS=client-*,ide-1,workstation,pc\n")
    fresh()

    CLIENT_KEYS = ("ide-1", "workstation", "pc")
    sys.path.insert(0, os.path.join(HERE, "fixtures-gen"))
    import caller_aliases                                    # the synthetic aliases of a week of calls: fixed seed, no recorded data
    rows = caller_aliases.rows()
    EXTRA = ("lead-1", "room-5e8f0a7b", "room-5e8f0a7b-x", "chat-bot-2", "client-new")           # a lead caller, a room with no slug and with one, another bridge key, a new client key

    def before(alias):                                       # the two settings, as the readers read them
        return bool(alias) and callers.fits(callers.patterns("X", OLD_STICKY), alias), callers.fits(callers.patterns("X", OLD_WAIT), alias or "")

    def concrete(alias):                                     # a folded room alias back to the shape the patterns see: `-s` is a slug, no `-s` is none
        if alias and alias.startswith("room-") and alias.endswith("-s"):
            return alias[:-1] + "task"
        return alias

    def compare():
        differ, clients = [], {}
        for alias in [concrete(a) for a, _c in rows] + list(EXTRA):
            for route in (chat, messages):                   # the answer is the same on both routes
                pol = callers.class_policy(route(alias))
                now = (bool(alias) and pol["sticky"], caller_classes.waits(pol) is not None)
                if alias in CLIENT_KEYS or alias == "client-new":
                    clients[(alias, route.__name__)] = (pol["class"], pol["sticky"], pol["wait"])
                elif now != before(alias):
                    differ.append((alias, route.__name__, before(alias), now))
        return differ, clients

    differ, clients = compare()
    check("%d synthetic aliases (%d calls) and %d more (a lead caller, rooms with and without a task slug, a second bridge key), on chat/completions AND /v1/messages: every one but the client keys is pinned and waits exactly as before"
          % (len(rows), sum(c for _a, c in rows), len(EXTRA) - 1), not differ and len(rows) > 150, differ[:5])
    check("... the rooms are agents, the bridge is a service (waits, not pinned), the master key, the rung, the overseer and the lead caller are `other` (do not wait)",
          callers.class_policy(chat("room-0a1b2c3d-task"))["class"] == "agent" and callers.class_policy(chat("chat-bot-1"))["class"] == "service"
          and callers.class_policy(chat("chat-bot-1"))["sticky"] is False
          and [callers.class_policy(chat(a))["class"] for a in (None, "last-resort-1", "overseer-1", "lead-1")] == ["other"] * 4
          and all(caller_classes.waits(callers.class_policy(chat(a))) is None for a in (None, "last-resort-1", "overseer-1", "lead-1")))
    check("... the rooms whose alias has no task slug (`room-<8 hex>`) were never pinned and never waited, and still are not (the old pattern needs the trailing `-`); with a slug they are agents",
          callers.class_policy(chat("room-5e8f0a7b"))["class"] == "other" and callers.class_policy(chat("room-5e8f0a7b-x"))["class"] == "agent")
    check("translated only: `ide-1` is a client that is pinned as before and still does not wait; `workstation`, `pc` and a new `client-*` key are clients, pinned (new), not waiting",
          clients == {(k, r): ("client", True, 0) for k in CLIENT_KEYS + ("client-new",) for r in ("chat", "messages")}, clients)
    with open(POLICY, "w", encoding="utf-8") as handle:                                       # the operator takes `client: {wait: 0}` out: the client's own short wait
        handle.write("enabled: []\ncallers:\n  other:\n    wait: 0\n")
    fresh()
    differ, clients = compare()
    check("with that line removed the client keys wait 20 s (new), and nothing else moves",
          not differ and clients == {(k, r): ("client", True, 20.0) for k in CLIENT_KEYS + ("client-new",) for r in ("chat", "messages")}, (differ[:3], clients))

    # ---- 6. migrating around what the operator already has ----------------------------------------------------------------------------------------
    def attempt(hooks_text, policy_text, link=False, run=True):
        for leftover in ("real-hooks.env",):
            if os.path.lexists(os.path.join(SCRATCH, leftover)):
                os.remove(os.path.join(SCRATCH, leftover))
        if os.path.lexists(HOOKS):
            os.remove(HOOKS)
        write("hooks.env", hooks_text)
        if policy_text is None:
            if os.path.exists(POLICY):
                os.remove(POLICY)
        else:
            write("providers.yaml", policy_text)
        if link:                                              # hooks.env a symlink to a file elsewhere (a deployment keeps it in a repo checkout)
            target = os.path.join(SCRATCH, "real-hooks.env")
            os.replace(HOOKS, target)
            os.symlink(target, HOOKS)
        return caller_classes.migrate(HOOKS, POLICY) if run else None

    legacy = 'ROOM_STICKY_CALLERS="room-*,ide"\nLANE_WAIT_CALLERS="room-*"\n'
    mine = 'CLIENT_CALLERS="client-*,ide-1,workstation,pc"\n'
    said = attempt(legacy + mine, "enabled: []\n")
    text = open(HOOKS, encoding="utf-8").read()
    check("a name of the new settings the operator already set is never appended after (a later line wins): the old lines are only commented out, the operator's line is the only one",
          text.count("CLIENT_CALLERS=") == 1 and 'CLIENT_CALLERS="client-*,ide-1,workstation,pc"' in text and "AGENT_CALLERS" not in text and "#migrated" in text
          and text.count("ROOM_STICKY_CALLERS=") == 1 and text.count("#migrated to caller classes: ROOM_STICKY_CALLERS=") == 1, text)
    said = attempt(legacy, None)
    check("with no policy file to put `callers:` in nothing is migrated at all: hooks.env stays as it was and the line says why, so a later install tries again",
          open(HOOKS, encoding="utf-8").read() == legacy and said and said[0].startswith("not migrated"), said)
    if os.geteuid() != 0:                                     # the policy cannot be written (not for root: the check is skipped there)
        attempt(legacy, "enabled: []\n", run=False)           # set the files up WITHOUT migrating: a first migrate would already have rewritten hooks.env, and the second would have nothing to refuse
        os.chmod(SCRATCH, 0o500)
        said = caller_classes.migrate(HOOKS, POLICY)
        os.chmod(SCRATCH, 0o700)
        check("a policy that cannot be written leaves the old lines active, and says so", open(HOOKS, encoding="utf-8").read() == legacy and said and said[0].startswith("not migrated"), said)
    said = attempt(legacy, "enabled: []\n")
    check("policy first, hooks.env after: both are written, the block is in the policy and the old lines are comments",
          "callers:" in open(POLICY, encoding="utf-8").read() and "#migrated" in open(HOOKS, encoding="utf-8").read(), said)
    said = attempt(legacy, "enabled: []\n", link=True)
    real = os.path.join(SCRATCH, "real-hooks.env")
    check("a hooks.env that is a symlink stays a symlink (the target is rewritten), and a file made new is readable by the services (0644)",
          os.path.islink(HOOKS) and "#migrated" in open(real, encoding="utf-8").read() and (os.stat(real).st_mode & 0o044) == 0o044, said)
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)

print()
print("%d failed: %s" % (len(failed), ", ".join(failed)) if failed else "all passed")
sys.exit(1 if failed else 0)
