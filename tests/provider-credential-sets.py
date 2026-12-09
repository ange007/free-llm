# -*- coding: utf-8 -*-
"""A provider's second account is its whole credential set, not a second secret: every setting of it is the account's own.

Owner, 2026-11-05: some providers need more than a key - a login, an account id - and that must be separate per account too. Until then an
extra account was `<KEY>_<n>` alone, and every other setting (the account id in a base URL template) was the first account's: a second
account of a provider whose address carries its account id sent the second key to the first account's URL.

Plain assertions, no pytest, no litellm, no network: `python3 tests/provider-credential-sets.py`. No value is printed. The providers are the
registry's own, read as DATA: one whose address is a template over one of its settings (`env_derived`, `api_base: os.environ/...`, several
`env` names) and one with a single key, which must not change a byte.

  1. the names: an account is every `env` name and every derived name with `_n` after it; it counts only whole, and none while the first is
     not whole; a reference and a resolved value are read back in the first account's spelling,
  2. the config door: the second account's row reads its own key AND its own base; an account short of a setting gets no row; the copy is a
     copy (taken out and made again), the chain reads as with one account, and the provider and the model are the first account's,
  3. the gateway: two accounts of one route are one choice between the keys, though their resolved addresses differ,
  4. the panel's door: an account arrives whole or is refused, lands in the first free slot, derives its own base, is checked by a request as
     itself, and leaves whole (the later ones moving down whole); the provider's removal forgets every name of every account,
  5. the state the panel reads names each account's settings (never a value), and the planner counts only whole accounts,
  6. a provider with one key: every one of these reads and writes exactly as before.
"""
import copy
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
SCRATCH = tempfile.mkdtemp(prefix="credential-sets-")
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
    handle.write("enabled: []\n")

import identity                                              # noqa: E402
import key_slots                                             # noqa: E402
import provider_map                                          # noqa: E402

# The templated provider: its address is a variable it derives from its own settings, and it has more than one setting.
T = next(e for e in provider_map.load().entries if len(e.get("env") or []) > 1 and e.get("env_derived") and str(e.get("api_base") or "").startswith("os.environ/")
         and e.get("secret") is not False)
T_BASKET = str(T.get("allowance") or T["id"])
KEY, OTHERS = T["env"][0], [name for name in T["env"][1:]]
PLAIN = [name for name in T.get("env_plain") or []]
DERIVED = str(T["api_base"]).split("/", 1)[1]
TEMPLATE = T["env_derived"][DERIVED]
FIELD = PLAIN[0]                                             # the setting the address is built from
assert "{%s}" % FIELD in TEMPLATE and "KEY" in KEY.upper(), "the fixture needs a templated provider whose key name holds KEY"
KEY2, FIELD2, DERIVED2 = KEY + "_2", FIELD + "_2", DERIVED + "_2"
ACCOUNT1, ACCOUNT2 = "fixtureaccountone", "fixtureaccounttwo"
BASE1, BASE2 = TEMPLATE.replace("{%s}" % FIELD, ACCOUNT1), TEMPLATE.replace("{%s}" % FIELD, ACCOUNT2)
os.environ.update({KEY: "fixture-first-key-of-the-templated-provider", KEY2: "fixture-second-key-of-the-templated-provider",
                   FIELD: ACCOUNT1, FIELD2: ACCOUNT2, DERIVED: BASE1, DERIVED2: BASE2})
FIRST = {KEY, FIELD, DERIVED}
BOTH = FIRST | {KEY2, FIELD2, DERIVED2}
ROUTE = provider_map.route_prefix(T_BASKET) + "fixture/some-model"

# The single-key provider: one `env` name, a literal address.
S = next(e for e in provider_map.load().entries if e is not T and len(e.get("env") or []) == 1 and e.get("secret") is not False and e.get("api_base")
         and not str(e.get("api_base")).startswith("os.environ/") and not e.get("env_derived"))
S_KEY = S["env"][0]
S_ROUTE = provider_map.route_prefix(str(S.get("allowance") or S["id"])) + "some-model"
os.environ[S_KEY] = "fixture-key-of-the-single-key-provider"
os.environ[S_KEY + "_2"] = "fixture-second-key-of-the-single-key-provider"

import call_meter                                            # noqa: E402
import gateway_store                                         # noqa: E402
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
        handle.write("".join("%s=%s\n" % (name, os.environ[name]) for name in sorted(names)))


def row(name, route, key, base, weight=None):
    params = {"model": route, "timeout": 120, "api_key": "os.environ/" + key, "api_base": base, "input_cost_per_token": 0, "output_cost_per_token": 0}
    if weight is not None:
        params["weight"] = weight
    return {"model_name": name, "litellm_params": params, "model_info": {"price_class": "free", "client": False}}


# 1 -------------------------------------------------------------------------------------------------------------------------------------
print("1. the names")
check("an account's settings are the entry's `env` names, the key first; its names add what it derives",
      key_slots.required_names(T) == tuple(T["env"]) and key_slots.field_names(T) == tuple(T["env"]) + (DERIVED,))
check("account 2 is every one of them with _2", key_slots.credential_set(T, 2) == {name: name + "_2" for name in tuple(T["env"]) + (DERIVED,)}
      and key_slots.credential_set(T, 1) == {name: name for name in tuple(T["env"]) + (DERIVED,)} and key_slots.credential_set(T, 10) == {})
check("an account counts only whole: a second key without its account's settings is no account",
      key_slots.keys_held(T, FIRST | {KEY2}) == (KEY,) and key_slots.keys_held(T, FIRST | {KEY2, FIELD2}) == (KEY, KEY2))
check("...and none counts while the first is not whole", key_slots.keys_held(T, {KEY, KEY2, FIELD2}) == ())
check("a reference read in account 2, and back", key_slots.slot_ref("os.environ/" + DERIVED, 2) == "os.environ/" + DERIVED2
      and key_slots.first_ref("os.environ/" + DERIVED2, 2) == "os.environ/" + DERIVED and key_slots.slot_ref("https://x", 2) == "https://x"
      and key_slots.first_ref("os.environ/" + DERIVED2, 3) == "os.environ/" + DERIVED2 and key_slots.slot_ref("os.environ/" + DERIVED, 1) == "os.environ/" + DERIVED)
check("a resolved value of account 2 is read as the first account's", key_slots.first_value(BASE2, 2, os.environ) == BASE1
      and key_slots.first_value(BASE2, 3, os.environ) == BASE2 and key_slots.first_value(BASE1, 1, os.environ) == BASE1)

# 2 -------------------------------------------------------------------------------------------------------------------------------------
print("2. the config door")
CFG = {"model_list": [row("code", ROUTE, KEY, T["api_base"], 10), row("code", S_ROUTE, S_KEY, S["api_base"], 0), row("code-fb1", S_ROUTE, S_KEY, S["api_base"])],
       "router_settings": {"fallbacks": [{"code": ["code-fb1"]}]}}
two = copy.deepcopy(CFG)
check("a second whole account: the list changed", gateway_store.key_twins(two, BOTH | {S_KEY}) is True)
twin = two["model_list"][1]["litellm_params"]
check("its row reads its own key and its own base, right behind the first account's",
      twin["api_key"] == "os.environ/" + KEY2 and twin["api_base"] == "os.environ/" + DERIVED2 and two["model_list"][1]["model_name"] == "code")
check("...and is otherwise the first account's row", dict(twin, api_key=None, api_base=None) == dict(CFG["model_list"][0]["litellm_params"], api_key=None, api_base=None)
      and two["model_list"][1]["model_info"] == CFG["model_list"][0]["model_info"])
check("made again, it changes nothing (idempotent)", gateway_store.key_twins(two, BOTH | {S_KEY}) is False)
check("the copy is known as a copy, so a chain reads as with one account", gateway_store.twin_rows(two["model_list"]) == {id(two["model_list"][1])}
      and gateway_store.lane_chain(two, "code") == gateway_store.lane_chain(CFG, "code"))
short = copy.deepcopy(CFG)
check("an account whose base was not derived yet (its id missing) gets no row", gateway_store.key_twins(short, FIRST | {KEY2, FIELD2, S_KEY}) is False
      and short == CFG)
gone = copy.deepcopy(two)
gateway_store.key_twins(gone, FIRST | {S_KEY})
check("the second account taken out: its row goes", gone == CFG)
first_who, twin_who = identity.of_params(provider_map.load().registry, CFG["model_list"][0]), identity.of_params(provider_map.load().registry, twin)
check("the second account's row is the same provider, surely (its base is the first's base of another account)",
      twin_who.sure and first_who.sure and twin_who.entry is first_who.entry and twin_who.entry["id"] == T["id"])
check("...and the same model (`deployment_key` has no key or account in it)", identity.deployment_key(twin["model"]) == identity.deployment_key(ROUTE))
check("an `os.environ/` base no entry names is still nobody's, in any account",
      not identity.of_params(provider_map.load().registry, {"model": "openai/x", "api_base": "os.environ/NOBODYS_BASE_2"}).sure)

# 3 -------------------------------------------------------------------------------------------------------------------------------------
print("3. the gateway")


def deployment(key_name, base, ident):
    return {"model_name": "code", "litellm_params": {"model": ROUTE, "api_base": base, "api_key": os.environ[key_name]}, "model_info": {"id": ident}}


A, B = deployment(KEY, BASE1, "a"), deployment(KEY2, BASE2, "b")
pool_a, pool_b = quota_gate.deployment_pool(A), quota_gate.deployment_pool(B)
check("each account is its own pool, by its key's name; both are the provider's", pool_a[0][0] == KEY and pool_b[0][0] == KEY2 and pool_a[1] == pool_b[1] == T_BASKET,
      (pool_a[0][0] == KEY, pool_b[0][0] == KEY2, pool_a[1], pool_b[1]))
call_meter.reset()
entries = [(A, pool_a[0], {}, None), (B, pool_b[0], {}, None)]
check("two accounts of one route are one choice, though their resolved addresses differ", len(quota_gate.one_key_each(entries, 1793800000.0)) == 1)

# 4 -------------------------------------------------------------------------------------------------------------------------------------
print("4. the panel's door")
apply_tool = tool("provider-apply", "provider_apply_credential_sets")
door = os.path.join(SCRATCH, "door")
os.makedirs(door)
apply_tool.ENV_FILE = os.path.join(door, ".env")
apply_tool.CONFIG = os.path.join(door, "config.yaml")
apply_tool.decrypt = lambda blob: (blob, "oaep-sha256")      # the ciphertext of the fixture is the value itself
write_env(apply_tool.ENV_FILE, FIRST)
item = dict(T)
ask = {"add_account": {"secrets": {KEY: os.environ[KEY2]}, "plain": {FIELD: ACCOUNT2}}}
values, _padding, refused = apply_tool.incoming_values(ask, item)
check("an account arrives whole and lands in the first free slot, every setting under its own name",
      not refused and sorted(values) == sorted([KEY2, FIELD2]) and values[FIELD2] == ACCOUNT2 and values[KEY2] == os.environ[KEY2], refused)
_v, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {KEY: os.environ[KEY2]}}}, item)
check("an account short of a setting is refused, by the setting's name", FIELD in refused and "missing" in refused, refused)
_v, _p, refused = apply_tool.incoming_values({"add_key": os.environ[KEY2]}, item)
check("...so is an older panel's key alone, for a provider of several settings", "missing" in refused, refused)
_v, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {KEY: os.environ[KEY]}, "plain": {FIELD: ACCOUNT1}}}, item)
check("the account the provider already holds is refused", "already held" in refused, refused)
values_same_key, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {KEY: os.environ[KEY]}, "plain": {FIELD: ACCOUNT2}}}, item)
check("one key for another account (another id) is another account", not refused and values_same_key.get(FIELD2) == ACCOUNT2, refused)
_v, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {FIELD: "fixture-not-a-secret-value"}, "plain": {}}}, item)
check("a plain setting sent as a secret is refused", "not a secret setting" in refused, refused)
_v, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {KEY: os.environ[KEY2]}, "plain": {FIELD: ACCOUNT2, "PATH": "x"}}}, item)
check("a name that is no setting of the provider is refused", "not a plain setting" in refused, refused)
_v, _p, refused = apply_tool.incoming_values({"add_account": {"secrets": {KEY: os.environ[KEY2]}, "plain": {FIELD: "bad value;"}}}, item)
check("a plain value is checked as the first account's is", "may hold" in refused, refused)
apply_tool.env_set_many(values)
lines = apply_tool.derive_env(item)
check("the second account derives its own base from its own id; the first's is untouched",
      apply_tool.env_get(DERIVED2) == BASE2 and apply_tool.env_get(DERIVED) == BASE1 and any(DERIVED2 in line for line in lines), lines)
check("its slot is held whole", apply_tool.key_slots_held(item) == [(1, KEY), (2, KEY2)] and apply_tool.accounts_held(item) == [1, 2])
asked = []


class Answer(object):
    status = 200

    def read(self, *args):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_open(request, timeout=None):
    asked.append((request.full_url, request.get_header("Authorization")))
    return Answer()


apply_tool.urllib.request.urlopen = fake_open
answer = apply_tool.route_check(item, slot=2)
check("the live check of the second account asks at its own address with its own key",
      answer["state"] == "ok" and len(asked) == 1 and asked[0][0].startswith(BASE2 + "/") and asked[0][1] == "Bearer " + os.environ[KEY2], answer.get("state"))
asked.clear()
apply_tool.route_check(item)
check("...and of the first, at the first's", len(asked) == 1 and asked[0][0].startswith(BASE1 + "/") and asked[0][1] == "Bearer " + os.environ[KEY])
apply_tool.env_set_many({FIELD2: None})
answer = apply_tool.route_check(item, slot=2)
check("an account missing a setting is not asked; the answer names the setting", answer["state"] == "missing" and answer["missing"] == [FIELD2], answer)
check("...and it is no account the provider holds", apply_tool.accounts_held(item) == [1] and apply_tool.key_slots_held(item) == [(1, KEY), (2, KEY2)])
apply_tool.env_set_many({FIELD2: ACCOUNT2})
changes, refused = apply_tool.remove_key(item, 1)
check("taking out the first account moves the second down whole: key, id and base",
      not refused and changes == {KEY: os.environ[KEY2], FIELD: ACCOUNT2, DERIVED: BASE2, KEY2: None, FIELD2: None, DERIVED2: None},
      sorted(changes) if not refused else refused)
check("a slot that holds no account: refused", "no account" in (apply_tool.remove_key(item, 3)[1] or ""))
names = apply_tool.env_names_of(item)
check("the provider's removal forgets every name of every account", all(key_slots.slot_name(name, slot) in names
                                                                          for name in key_slots.field_names(T) for slot in range(1, 10)))
reloads = []
gateway_store.reload_gateway = lambda why, **kwargs: reloads.append(why)
with open(apply_tool.CONFIG, "w", encoding="utf-8") as handle:
    yaml.safe_dump(CFG, handle, sort_keys=False)
apply_tool.refresh_key_rows("test")
written = gateway_store.load_config(apply_tool.CONFIG)["model_list"]
check("an account added from the panel gets its row at once, reading its own base",
      [(gateway_store._key_var(r), r["litellm_params"]["api_base"]) for r in written if r["litellm_params"]["model"] == ROUTE]
      == [(KEY, "os.environ/" + DERIVED), (KEY2, "os.environ/" + DERIVED2)] and len(reloads) == 1)
apply_tool.unroute_provider(item, T_BASKET)
check("...and the provider's removal unroutes the rows of every account",
      not any(r["litellm_params"]["model"] == ROUTE for r in gateway_store.load_config(apply_tool.CONFIG)["model_list"]))

# 5 -------------------------------------------------------------------------------------------------------------------------------------
print("5. what the panel and the planner read")
import key_health                                            # noqa: E402
pstate = tool("provider-state", "provider_state_credential_sets")
pstate.ENV_FILE = apply_tool.ENV_FILE
pstate.hook.notify = lambda *args, **kwargs: True
listed = pstate.other_keys(item, T_BASKET, key_health.load(), set(), BOTH, 1793800000.0)
check("each account is listed with the names of its settings, never a value",
      [(k["slot"], k["name"], k.get("settings")) for k in listed] == [(1, KEY, list(T["env"])), (2, KEY2, [n + "_2" for n in T["env"]])]
      and ACCOUNT2 not in json.dumps(listed) and os.environ[KEY2] not in json.dumps(listed), listed)
check("an account short of a setting is not listed", pstate.other_keys(item, T_BASKET, key_health.load(), set(), FIRST | {KEY2}, 1793800000.0) == [])
from modelplan import settings as plan_settings              # noqa: E402
from modelplan import stores as plan_stores                  # noqa: E402
plan_settings.ENV_FILE = apply_tool.ENV_FILE
plan_stores._ENV_NAMES = None
check("the planner's keys of the provider: every whole account, the first first", plan_stores.keys_held(T_BASKET) == (KEY, KEY2))
apply_tool.env_set_many({FIELD2: None})
plan_stores._ENV_NAMES = None
check("...the first alone when the second lacks a setting", plan_stores.keys_held(T_BASKET) == (KEY,))
plan_stores._ENV_NAMES = None

# 6 -------------------------------------------------------------------------------------------------------------------------------------
print("6. a provider with one key")
single = {"model_list": [row("review", S_ROUTE, S_KEY, S["api_base"], 10), row("review-fb1", S_ROUTE, S_KEY, S["api_base"])]}
old = copy.deepcopy(single)                                  # the rule as it was: the same row under each other key `.env` sets
expected = []
for entry in old["model_list"]:
    expected.append(entry)
    extra = copy.deepcopy(entry)
    extra["litellm_params"]["api_key"] = "os.environ/" + S_KEY + "_2"
    expected.append(extra)
new = copy.deepcopy(single)
gateway_store.key_twins(new, {S_KEY, S_KEY + "_2"})
check("its second key's rows are the rows they were, byte for byte", yaml.safe_dump(new, sort_keys=False) == yaml.safe_dump({"model_list": expected}, sort_keys=False))
plain = os.path.join(SCRATCH, "plain")
os.makedirs(plain)
write_env(os.path.join(plain, ".env"), {S_KEY})
text = gateway_store.write_config(copy.deepcopy(single), "test", path=os.path.join(plain, "config.yaml"), before={})
check("with one key the file is the one written before this change", text == yaml.safe_dump(single, allow_unicode=True, sort_keys=False))
check("its names: one setting, nothing derived; an account is its key", key_slots.required_names(S) == (S_KEY,) and key_slots.field_names(S) == (S_KEY,)
      and key_slots.credential_set(S, 2) == {S_KEY: S_KEY + "_2"} and key_slots.keys_held(S, {S_KEY, S_KEY + "_2"}) == (S_KEY, S_KEY + "_2"))
write_env(apply_tool.ENV_FILE, {S_KEY})
values, _p, refused = apply_tool.incoming_values({"add_key": os.environ[S_KEY + "_2"]}, dict(S))
check("an older panel's key alone is still its whole account", not refused and list(values) == [S_KEY + "_2"], refused)
listed = pstate.other_keys(dict(S), "x", {}, set(), {S_KEY, S_KEY + "_2"}, 1793800000.0)
check("its state rows carry no `settings` (the file reads as before)", [sorted(k) for k in listed] == [sorted(["slot", "name", "invalid", "code", "error"])] * 2, listed)

shutil.rmtree(SCRATCH, ignore_errors=True)
print("%d failed" % len(failed) if failed else "all passed")
sys.exit(1 if failed else 0)
