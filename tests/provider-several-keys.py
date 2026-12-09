# -*- coding: utf-8 -*-
"""A provider can hold several keys: a row per key, and every rule that holds a key holds each key on its own.

Measured 2026-11-03: a free provider documents its limits per API key (10 requests and 4M input / 100k output tokens a minute), one key of
it served nine lanes and the gateway's own counter held that key 16 times in 24 h at the 10-a-minute line; every reader of a provider's key
took only the first name of its `env` list. A second key of such a provider doubles what it may be sent.

Plain assertions, no pytest, no litellm, no network: `python3 tests/provider-several-keys.py`. No key value is printed; the provider is the
registry's own per-key one, read as DATA (`limits.rpm_scope: key`).

  1. the names: a key's slots are its name, then `_2` .. `_9`; the provider's key is its first `env` name; the other keys count only with the
     first; a value is found by name; a model and its route are ONE model whatever the key (`deployment_key` has no key in it),
  2. the config door: one row per key held (the copy right behind its first key's row), made again on every write, taken out when the key
     goes; a chain, its standby and its order read as with one key (`lane_chain`); with one key nothing changes a byte,
  3. the gateway: each key is its own pool, counted and held at its own limit; a group's calls go to the key with the most room, so twenty
     calls a minute fit where ten did; a request that tried the model under one key may still try it under the other, not under the same,
  4. the learned limits: a second key is paced by its first key's day and throttle until its own 429s say otherwise,
  5. key health: a key that is refused is judged alone - an answer on another key does not end its episode; the owner is told once,
  6. the panel's door (`provider-apply`): a new key lands in the first free slot, the same key twice is refused, a key taken out moves the
     later ones down, and the provider's removal takes every slot with it,
  7. the planner reads a model's learned facts under any key of its provider, the first first.
"""
import copy
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="several-keys-")
os.environ["PROVIDER_REGISTRY"] = os.path.join(ROOT, "litellm", "providers-registry.json")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ["QUOTA_GATE_DIR"] = SCRATCH
os.environ["QUOTA_GATE_HOLDS_FILE"] = os.path.join(SCRATCH, "holds.json")
os.environ["QUOTA_GATE_LIMITS_FILE"] = os.path.join(SCRATCH, "model-limits.json")
os.environ["KEY_HEALTH_FILE"] = os.path.join(SCRATCH, "key-health.json")
os.environ["LITELLM_POLICY"] = os.path.join(SCRATCH, "providers.yaml")
os.environ["LITELLM_CONFIG"] = os.path.join(SCRATCH, "config.yaml")
os.environ["LITELLM_PLAN_LOCK"] = os.path.join(SCRATCH, "plan.lock")
sys.modules["litellm"] = None                                # `import litellm` fails: the pure parts only, whatever the host has
with open(os.environ["LITELLM_POLICY"], "w", encoding="utf-8") as handle:
    handle.write("enabled: [hetzner, nim]\n")

import identity                                              # noqa: E402
import key_slots                                             # noqa: E402
import provider_map                                          # noqa: E402

ENTRY = next(e for e in provider_map.load().entries if (e.get("limits") or {}).get("rpm_scope") == "key")    # the registry's per-key provider
BASKET = str(ENTRY.get("allowance") or ENTRY["id"])
KEY = ENTRY["env"][0]
KEY2, KEY3 = KEY + "_2", KEY + "_3"
OTHER = next(e for e in provider_map.load().entries if e is not ENTRY and e.get("env") and e.get("secret") is not False and e.get("api_base")
             and not str(e.get("api_base")).startswith("os.environ/") and len(e.get("env")) == 1)
OTHER_KEY = OTHER["env"][0]
os.environ[KEY] = "fixture-first-key-of-the-per-key-provider"
os.environ[KEY2] = "fixture-second-key-of-the-per-key-provider"
os.environ.pop(KEY3, None)
os.environ[OTHER_KEY] = "fixture-key-of-another-provider"
BASE = ENTRY["api_base"]
ROUTE = provider_map.route_prefix(BASKET) + "Qwen3.8-27B"
MODEL = "Qwen3.8-27B"

import call_meter                                            # noqa: E402
import gateway_store                                         # noqa: E402
import key_health                                            # noqa: E402
import lane_policy                                           # noqa: E402
import plan_limits                                           # noqa: E402
import pool_limits                                           # noqa: E402
import quota_gate                                            # noqa: E402

failed = []


def check(claim, ok, detail=""):
    print("  %-120s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail) if detail and not ok else ""))
    if not ok:
        failed.append(claim)


def tool(name, module):
    path = os.path.join(ROOT, "litellm", name)
    loader = importlib.machinery.SourceFileLoader(module, path)
    spec = importlib.util.spec_from_loader(module, loader)
    loaded = importlib.util.module_from_spec(spec)
    loader.exec_module(loaded)
    return loaded


def write_env(path, names):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("".join("%s=%s\n" % (name, os.environ.get(name) or "fixture-" + name.lower()) for name in names))


# 1 -------------------------------------------------------------------------------------------------------------------------------------
print("1. the names")
check("a key's slots: its name, then _2 .. _9", key_slots.key_slots(KEY) == (KEY,) + tuple("%s_%d" % (KEY, n) for n in range(2, 10)) and key_slots.key_slots("") == ())
check("a slot is read from the name: X_2 is the second key of X, X is a first key",
      key_slots.slot_of(KEY2) == (KEY, 2) and key_slots.slot_of(KEY) == (KEY, 1) and key_slots.slot_of("NO_SUFFIX") == ("NO_SUFFIX", 1))
check("the provider's key is its first env name; a provider with no key has no slot",
      key_slots.key_names(ENTRY)[0] == KEY and key_slots.key_names({"env": ["X"], "secret": False}) == () and key_slots.key_names({}) == ())
check("the other keys count only with the first, in slot order",
      key_slots.keys_held(ENTRY, {KEY, KEY2}) == (KEY, KEY2) and key_slots.keys_held(ENTRY, {KEY2}) == () and key_slots.keys_held(ENTRY, {KEY}) == (KEY,))
check("a value is found by its name, never printed", key_slots.key_name(os.environ[KEY2], os.environ) == KEY2 and key_slots.key_name("", os.environ) is None)
kinds = {"%s|%s" % (KEY2, MODEL): {"kind": "paid"}}
check("a price kind the gateway learned under the second key is the account's answer for the model",
      identity._kind(kinds, ENTRY, (MODEL,)) == "paid" and identity._kind({"%s|%s" % (KEY, MODEL): "free", "%s|%s" % (KEY2, MODEL): "paid"}, ENTRY, (MODEL,)) == "free")

# 2 -------------------------------------------------------------------------------------------------------------------------------------
print("2. the config door")


def row(name, route, key, base, weight=None):
    params = {"model": route, "timeout": 120, "api_key": "os.environ/" + key, "api_base": base, "input_cost_per_token": 0, "output_cost_per_token": 0}
    if weight is not None:
        params["weight"] = weight
    return {"model_name": name, "litellm_params": params, "model_info": {"price_class": "free", "client": False}}


OTHER_ROUTE = provider_map.route_prefix(str(OTHER.get("allowance") or OTHER["id"])) + "some-model"
CFG = {"model_list": [row("code", ROUTE, KEY, BASE, 10), row("code", OTHER_ROUTE, OTHER_KEY, OTHER["api_base"], 0),
                      row("code-fb1", OTHER_ROUTE, OTHER_KEY, OTHER["api_base"]),
                      row("review", OTHER_ROUTE, OTHER_KEY, OTHER["api_base"]), row("review-fb1", ROUTE, KEY, BASE)],
       "router_settings": {"fallbacks": [{"code": ["code-fb1"]}, {"review": ["review-fb1"]}]}}
one = copy.deepcopy(CFG)
check("one key: nothing changes, not a byte", gateway_store.key_twins(one, {KEY, OTHER_KEY}) is False
      and yaml.safe_dump(one, sort_keys=False) == yaml.safe_dump(CFG, sort_keys=False))
two = copy.deepcopy(CFG)
check("a second key: the list changed", gateway_store.key_twins(two, {KEY, KEY2, OTHER_KEY}) is True)
keys_of = [(r["model_name"], r["litellm_params"]["api_key"].split("/", 1)[1]) for r in two["model_list"]]
check("a row per key, the copy right behind its first key's row; the other provider's rows untouched",
      keys_of == [("code", KEY), ("code", KEY2), ("code", OTHER_KEY), ("code-fb1", OTHER_KEY), ("review", OTHER_KEY), ("review-fb1", KEY), ("review-fb1", KEY2)], keys_of)
copy_row = two["model_list"][1]
first = dict(two["model_list"][0]["litellm_params"], api_key=None)
check("the copy is its first key's row with another key: same group, route, address, weight, timeout, price",
      dict(copy_row["litellm_params"], api_key=None) == first and copy_row["model_name"] == "code" and copy_row["model_info"] == two["model_list"][0]["model_info"])
check("made again, it changes nothing (idempotent)", gateway_store.key_twins(two, {KEY, KEY2, OTHER_KEY}) is False)
check("a chain, its head, its standby and its order read as with one key",
      all(gateway_store.lane_chain(two, lane) == gateway_store.lane_chain(CFG, lane) for lane in ("code", "review")))
check("the router's ids differ (another key is another deployment for limits): the store's identity of a row carries its key",
      gateway_store._identity(two["model_list"][0]) != gateway_store._identity(two["model_list"][1]))
check("...and it is ONE model: the copy's route is its first key's, so `deployment_key` (ratings, outcomes, a reader's exclusion, the probe stream) reads one",
      identity.deployment_key(copy_row["litellm_params"]["model"]) == identity.deployment_key(two["model_list"][0]["litellm_params"]["model"])
      and quota_gate.trickle_key(copy_row["litellm_params"]) == quota_gate.trickle_key(two["model_list"][0]["litellm_params"]))
gone = copy.deepcopy(two)
gateway_store.key_twins(gone, {KEY, OTHER_KEY})
check("the second key taken out of .env: its rows go, the config is the one-key config again",
      yaml.safe_dump(gone, sort_keys=False) == yaml.safe_dump(CFG, sort_keys=False))
check(".env unreadable: nothing is added or taken away", gateway_store.key_twins(copy.deepcopy(two), None) is False)
moved = copy.deepcopy(two)
moved["model_list"][5]["model_name"] = "review-fb2"            # a writer moved the first key's row: its old copy is no row of anyone's
moved["router_settings"]["fallbacks"][1]["review"] = ["review-fb2"]
gateway_store.key_twins(moved, {KEY, KEY2, OTHER_KEY})
check("a first key's row that moved takes its copy with it; none is left behind",
      [(r["model_name"], gateway_store._key_var(r)) for r in moved["model_list"] if gateway_store._key_var(r) in (KEY, KEY2) and r["model_name"].startswith("review")]
      == [("review-fb2", KEY), ("review-fb2", KEY2)])
lone = {"model_list": [row("solo", ROUTE, "SOMEONE_ELSES_KEY_2", BASE)]}
check("a lone `_2` key with no first key's row is a row of its own: kept, never copied, still in the chain",
      gateway_store.key_twins(lone, {"SOMEONE_ELSES_KEY_2"}) is False and gateway_store.lane_chain(lone, "solo")[0] == lone["model_list"])
live = os.path.join(SCRATCH, "live")
os.makedirs(live)
path = os.path.join(live, "config.yaml")
write_env(os.path.join(live, ".env"), [KEY, KEY2, OTHER_KEY])
gateway_store.write_config(copy.deepcopy(CFG), "test", path=path, before={})
written = gateway_store.load_config(path)
check("every writer gets it: the store's write puts a row per key the `.env` beside the config holds",
      [gateway_store._key_var(r) for r in written["model_list"]].count(KEY2) == 2, [gateway_store._key_var(r) for r in written["model_list"]])
plain = os.path.join(SCRATCH, "plain")
os.makedirs(plain)
write_env(os.path.join(plain, ".env"), [KEY, OTHER_KEY])
text = gateway_store.write_config(copy.deepcopy(CFG), "test", path=os.path.join(plain, "config.yaml"), before={})
check("...and with one key the file is the one written before this change", text == yaml.safe_dump(CFG, allow_unicode=True, sort_keys=False))

# 3 -------------------------------------------------------------------------------------------------------------------------------------
print("3. the gateway")


def deployment(group, key_name, ident):
    return {"model_name": group, "litellm_params": {"model": ROUTE, "api_base": BASE, "api_key": os.environ[key_name]}, "model_info": {"id": ident}}


A, B = deployment("code", KEY, "a"), deployment("code", KEY2, "b")
pool_a, pool_b = quota_gate.deployment_pool(A)[0], quota_gate.deployment_pool(B)[0]
check("each key is its own pool, by name", pool_a == (KEY, MODEL) and pool_b == (KEY2, MODEL), (pool_a, pool_b))
check("each key is held to the per-key limit the registry documents", pool_limits.account_rpm(BASKET, KEY)[0] == pool_limits.account_rpm(BASKET, KEY2)[0] == ENTRY["limits"]["rpm"])
call_meter.reset()
pool_limits.reset()
T = 1793800000.0
limit = ENTRY["limits"]["rpm"]
sent = []
for i in range(2 * limit):
    kept, blocks = quota_gate.meter_filter([A, B], T + i * 0.1)
    if len(kept) == 1:
        sent.append(quota_gate.deployment_pool(kept[0])[0][0])
        quota_gate.count_call(kept[0], clock=lambda: T + i * 0.1)
check("a group's calls go to the key with the most room, one key per call (so the place is reserved, as with one key)",
      len(sent) == 2 * limit and sent[:4] == [KEY, KEY2, KEY, KEY2], sent[:6])
check("twice the limit in a minute fits on two keys, each at its own limit",
      call_meter.calls(KEY, call_meter.ACCOUNT, T + 2 * limit * 0.1) == limit and call_meter.calls(KEY2, call_meter.ACCOUNT, T + 2 * limit * 0.1) == limit)
kept, blocks = quota_gate.meter_filter([A, B], T + 2 * limit * 0.1)
check("one more: both keys at their limit, each a hold of its own", kept == [] and {block.key for block in blocks.values()} == {KEY, KEY2}, blocks)
call_meter.reset()
X = deployment("code", OTHER_KEY, "x")
entries = [(A, quota_gate.deployment_pool(A)[0], {}, None), (X, quota_gate.deployment_pool(X)[0], {}, None)]
check("a list with no key twins is passed through as it is", quota_gate.one_key_each(entries, T) is entries)
LINK_A, LINK_B = deployment("code-fb1", KEY, "fa"), deployment("code-fb1", KEY2, "fb")


def tried(key=None):
    link = {"model": ROUTE, "group": "code", "api_base": BASE}
    if key:
        link["key"] = key
    return {"metadata": {"spend_logs_metadata": {"fl_failed_links": [link]}}}


check("a request that tried the model under the first key in another group does not try it there again, but may under the second",
      quota_gate.once_per_request("code-fb1", [LINK_A, LINK_B], tried()) == [LINK_B])
check("...and one that tried it under the second key may still try it under the first",
      quota_gate.once_per_request("code-fb1", [LINK_A, LINK_B], tried(KEY2)) == [LINK_A])
check("the key of an attempt is its NAME, and only a second key's (a first key's record reads as before)",
      quota_gate._params_key({"api_key": "os.environ/" + KEY2}) == KEY2 and quota_gate._params_key(B["litellm_params"]) == KEY2
      and quota_gate._params_key(A["litellm_params"]) is None)

# 4 -------------------------------------------------------------------------------------------------------------------------------------
print("4. the learned limits")
plan_limits.save({"version": 1, "plans": {}, "models": {"%s|%s" % (KEY, MODEL): {"key": KEY, "model": MODEL, "at": T, "limits": {"requests": {"day": 20}}}}})
pool_limits.reset()
check("a key's siblings are the keys of its provider this process holds, itself first",
      pool_limits.keys_of(KEY2) == (KEY2, KEY) and pool_limits.keys_of(KEY) == (KEY, KEY2))
day = pool_limits.day_cap(KEY2, BASKET, MODEL, T)
check("a second key is paced by its first key's learned day until its own 429s say otherwise", day is not None and day["limit"] == 20, day)
check("...and the first key's own figure stands for it", (pool_limits.day_cap(KEY, BASKET, MODEL, T) or {}).get("limit") == 20)
os.environ.pop(KEY2)
check("one key: only its own row is read", pool_limits.keys_of(KEY) == (KEY,))
os.environ[KEY2] = "fixture-second-key-of-the-per-key-provider"

# 5 -------------------------------------------------------------------------------------------------------------------------------------
print("5. key health")
check("a first key's row is filed under the basket, as before; a second key's under basket|NAME",
      key_health.row_id(BASKET, KEY) == BASKET and key_health.row_id(BASKET, KEY2) == "%s|%s" % (BASKET, KEY2) and key_health.row_id(BASKET) == BASKET)


class Refused(Exception):
    status_code = 401


def event(deployment_):
    return {"litellm_params": {"model": ROUTE, "api_base": BASE, "api_key": deployment_["litellm_params"]["api_key"]},
            "api_key": deployment_["litellm_params"]["api_key"], "exception": Refused("Incorrect API key provided")}


for i in range(key_health.MIN_FAILS):
    key_health.on_failure(event(B), now=T + i)
key_health.on_success(event(A), now=T + 10)
rows = key_health.load()
second = rows.get("%s|%s" % (BASKET, KEY2))
check("the second key refused three times: its episode is open, and the first key's answer does not end it",
      key_health.invalid(second) and BASKET not in rows and second["key"] == key_health.fingerprint(os.environ[KEY2]), rows)
check("no key value in the store", os.environ[KEY2] not in open(os.environ["KEY_HEALTH_FILE"], encoding="utf-8").read())
key_health.on_success(event(B), now=T + 11)
check("the second key's own answer ends it", "%s|%s" % (BASKET, KEY2) not in key_health.load())
for i in range(key_health.MIN_FAILS):
    key_health.on_failure(event(B), now=T + 20 + i)
pstate = tool("provider-state", "provider_state_several_keys")
pstate.ENV_FILE = os.path.join(live, ".env")
told = []
pstate.hook.notify = lambda text, *args, **kwargs: told.append(text) or True
keys, touched = key_health.load(), set()
listed = pstate.other_keys(ENTRY, BASKET, keys, touched, {KEY, KEY2}, T + 30)
check("provider-state lists each key held, the refused one marked; the provider is not held invalid for it",
      [(k["slot"], k["name"], k["invalid"]) for k in listed] == [(1, KEY, False), (2, KEY2, True)] and BASKET not in keys, listed)
check("the owner is told once, by the key's name, and the row remembers it",
      len(told) == 1 and KEY2 in told[0] and os.environ[KEY2] not in told[0] and keys["%s|%s" % (BASKET, KEY2)].get("noticed"))
pstate.other_keys(ENTRY, BASKET, keys, touched, {KEY, KEY2}, T + 31)
check("...and not again", len(told) == 1)
check("a provider with one key carries no `keys` list", pstate.other_keys(ENTRY, BASKET, keys, set(), {KEY}, T + 32) == [])
check("the second key taken away: its row goes", "%s|%s" % (BASKET, KEY2) not in keys)

# 6 -------------------------------------------------------------------------------------------------------------------------------------
print("6. the panel's door")
apply_tool = tool("provider-apply", "provider_apply_several_keys")
door = os.path.join(SCRATCH, "door")
os.makedirs(door)
apply_tool.ENV_FILE = os.path.join(door, ".env")
apply_tool.CONFIG = os.path.join(door, "config.yaml")
apply_tool.decrypt = lambda blob: (blob, "oaep-sha256")      # the ciphertext of the fixture is the value itself
write_env(apply_tool.ENV_FILE, [KEY])
item = dict(ENTRY)
values, _padding, refused = apply_tool.incoming_values({"add_key": "fixture-another-key-value"}, item)
check("a new key lands in the first free slot", not refused and list(values) == [KEY2], (values and list(values), refused))
_values, _padding, refused = apply_tool.incoming_values({"add_key": os.environ[KEY]}, item)
check("the key the provider already holds is refused", "already held" in refused, refused)
_values, _padding, refused = apply_tool.incoming_values({"secrets": {"UNRELATED_KEY": "fixture-unrelated-value"}}, item)
check("a name that is no slot of this provider is still refused", "not a secret setting" in refused, refused)
apply_tool.env_set_many({KEY2: "fixture-another-key-value", KEY3: "fixture-third-key-value"})
check("the slots held are listed by name", apply_tool.key_slots_held(item) == [(1, KEY), (2, KEY2), (3, KEY3)])
changes, refused = apply_tool.remove_key(item, 1)
check("taking out the first key moves the later ones down; the first is set while any is",
      not refused and changes == {KEY: "fixture-another-key-value", KEY2: "fixture-third-key-value", KEY3: None}, changes)
changes, refused = apply_tool.remove_key(item, 2)
check("taking out a middle key moves only what is behind it", changes == {KEY2: "fixture-third-key-value", KEY3: None}, changes)
check("no key in that slot, or the only key: refused (the provider's removal is `remove`)",
      apply_tool.remove_key(item, 7)[1] and apply_tool.remove_key(dict(item, env=["NOT_SET_ANYWHERE"]), 1)[1])
names = apply_tool.env_names_of(item)
check("the provider's removal forgets every slot of its key", all(name in names for name in key_slots.key_slots(KEY)))
reloads = []
gateway_store.reload_gateway = lambda why, **kwargs: reloads.append(why)
with open(apply_tool.CONFIG, "w", encoding="utf-8") as handle:
    yaml.safe_dump(two, handle, sort_keys=False)
apply_tool.unroute_provider(item, BASKET)
left = gateway_store.load_config(apply_tool.CONFIG)
check("...and unroutes the rows of every key", not any(gateway_store._key_var(r) in (KEY, KEY2) for r in left["model_list"]),
      [gateway_store._key_var(r) for r in left["model_list"]])
reloads.clear()
with open(apply_tool.CONFIG, "w", encoding="utf-8") as handle:
    yaml.safe_dump(CFG, handle, sort_keys=False)
line = apply_tool.refresh_key_rows("test")
check("a key added from the panel gets its rows at once, and the gateway restarts for its keys",
      [gateway_store._key_var(r) for r in gateway_store.load_config(apply_tool.CONFIG)["model_list"]].count(KEY3) == 2 and len(reloads) == 1, line)

# 7 -------------------------------------------------------------------------------------------------------------------------------------
print("7. the planner")
owned = list(lane_policy._owned_limits({"a": {"key": KEY2, "model": MODEL, "at": T}, "b": {"key": OTHER_KEY, "model": MODEL, "at": T}}, ENTRY, T))
check("the provider's learned rows include those its other keys learned", [r["key"] for r in owned] == [KEY2], owned)
from modelplan import settings as plan_settings              # noqa: E402
from modelplan import stores as plan_stores                  # noqa: E402
plan_settings.ENV_FILE = os.path.join(live, ".env")
plan_stores._ENV_NAMES = None
check("the planner's keys of a provider: every one `.env` holds, the first first", plan_stores.keys_held(BASKET) == (KEY, KEY2))
plan_stores._ENV_NAMES = None
plan_settings.ENV_FILE = os.path.join(plain, ".env")
check("...the first alone with one key", plan_stores.keys_held(BASKET) == (KEY,))
plan_stores._ENV_NAMES = None

shutil.rmtree(SCRATCH, ignore_errors=True)
print("%d failed" % len(failed) if failed else "all passed")
sys.exit(1 if failed else 0)
