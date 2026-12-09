# -*- coding: utf-8 -*-
"""Who a spend-log row names, asked ONE way: `identity.spend_lane` / `identity.of_spend`, and the reports built on them.

Measured 2026-11-09 on a live gateway (7 days, 5845 failed calls): `model-reliability` filed 3604 of them under a provider "?" - requests that
exhausted a lane, logged under the lane's name with no deployment (RouterRateLimitError 1525, LaneHeldOut 718, Timeout 402, ...) - and filed failed
calls of three other providers' models under one provider, because a failed call's row carries the LAST link's `api_base`, provider field and `model_id`
beside the `model` of the link that failed (12% of the week's failed routes had an `api_base` other than the one their `model_id` answered at).

Plain assertions: `python3 tests/spend-row-identity.py`. Fixture rows are the shapes the log holds. It also holds the ratchets that keep "which
provider, which band" decided in ONE place (owner, 2026-11-10: every reader goes through `identity`, a provider's quirk is registry data):
  * no file but `lib/identity.py` names the provider column, so a new reader cannot decide a provider by itself;
  * no file takes the head of a route as its provider outside the identity layer and the few places listed with their reason (a URL's host is
    not a route); no generic-prefix constant anywhere: which words are generic is the registry's `endpoint.generic_prefixes`;
  * no id suffix or refusal wording of one provider's free band in code: the band is the registry's `free_tier` of a `free_only` meter
    (`provider_map.in_free_band`), its words that meter's `spent_words` (`provider_map.spent_words`).
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import identity                                              # noqa: E402
import spend_window                                          # noqa: E402

with open(os.path.join(ROOT, "litellm", "providers-registry.json"), encoding="utf-8") as handle:
    REG = identity.Registry(json.load(handle))
results = []


def check(what, condition, detail=""):
    results.append(bool(condition))
    print("%s %s%s" % ("ok:  " if condition else "FAIL:", what, "" if condition else "  -> " + str(detail)))


def new(name, *args, **kwargs):
    """A function of the new API, or a failure to call it (so a missing function is one red case, not a crash)."""
    function = getattr(identity, name, None)
    return function(*args, **kwargs) if function is not None else None


def account(who):
    return identity.account_of(who) if who is not None and who.entry is not None else None


NIM, HETZNER, OTHER = (REG.entry(i)["api_base"] for i in ("nim", "hetzner", "cohere"))
OTHER_LABEL = REG.entry("cohere").words[0] if REG.entry("cohere").words else "cohere"
NIM_PREFIX = identity._word(REG.entry("nim")["prefix"])
NIM_ROUTE = NIM_PREFIX + "/some/model"

# -- the rows
lane_empty = {"model": "strong", "model_group": "strong", "status": "failure", "api_base": "", "provider": "", "model_id": ""}
lane_step = {"model": "lead-fb3", "model_group": "", "status": "failure", "api_base": "", "provider": "", "model_id": ""}
lane_stale = {"model": "code", "model_group": "code", "status": "failure", "api_base": OTHER, "provider": OTHER_LABEL, "model_id": "dep-last"}
mislabel_prefixed = {"model": NIM_ROUTE, "model_group": "code", "status": "failure", "api_base": OTHER, "provider": OTHER_LABEL, "model_id": "dep-nim"}
mislabel_generic = {"model": "openai/Qwen3.8-27B", "model_group": "code", "status": "failure", "api_base": OTHER, "provider": OTHER_LABEL, "model_id": "dep-qwen"}
answered_qwen = {"model": "openai/Qwen3.8-27B", "model_group": "code", "status": "success", "api_base": HETZNER + "/chat/completions", "provider": "openai",
                 "model_id": "dep-qwen"}
normal = {"model": NIM_ROUTE, "model_group": "code", "status": "success", "api_base": NIM + "/chat/completions", "provider": NIM_PREFIX, "model_id": "dep-nim"}
bare_deployment = {"model": "some-model", "model_group": "code", "status": "failure", "api_base": NIM, "provider": "", "model_id": "dep-bare"}

print("-- a request that exhausted its lane")
check("a failed row under the lane's name with nothing else is the lane", new("spend_lane", lane_empty) == "strong", new("spend_lane", lane_empty))
check("... a `-fbN` step is its lane", new("spend_lane", lane_step) == "lead", new("spend_lane", lane_step))
check("... a lane row that carries the last link's endpoint is still the lane's", new("spend_lane", lane_stale) == "code")
check("... an answered row, a route, and a bare name that reached an endpoint under a name of its own are not",
      not (new("spend_lane", normal) or new("spend_lane", mislabel_prefixed) or new("spend_lane", bare_deployment)))
who = new("of_spend", REG, lane_empty)
check("`of_spend` says `lane, no provider`: `Who.lane`, no entry, not sure", who is not None and getattr(who, "lane", False) and who.entry is None and not who.sure, who)
check("... a row that reached an endpoint keeps the endpoint's answer (an attempt that was spent there)",
      account(new("of_spend", REG, lane_stale)) == REG.entry("cohere").allowance)

print("-- a failed row's endpoint is the last link's")
who = new("of_spend", REG, mislabel_prefixed)
check("a failed call of one provider's route with another's endpoint and label is the route's provider, sure",
      who is not None and account(who) == REG.entry("nim").allowance and who.sure, who)
known = new("known_endpoints", [answered_qwen, mislabel_generic, lane_stale])
check("`known_endpoints` holds only what answered rows prove", known == {"dep-qwen": HETZNER + "/chat/completions"}, known)
who = new("of_spend", REG, mislabel_generic, None, known)
check("a failed call of a generic route is where its `model_id` answered, not where the row says",
      who is not None and account(who) == "hetzner" and who.sure, who)
check("... with nothing known it stays the row's own (a caller with no map has no better answer)",
      account(new("of_spend", REG, mislabel_generic)) == REG.entry("cohere").allowance)
unknown_known = {"dep-qwen": "https://unknown.example/v1"}
who = new("of_spend", REG, mislabel_generic, None, unknown_known)
check("... where the deployment answered is final even when the registry does not know that endpoint: no provider, never the row's foreign one",
      who is not None and who.entry is None and not who.sure, who)
router = [{"model_info": {"id": "dep-qwen"}, "litellm_params": {"model": "openai/Qwen3.8-27B", "api_base": HETZNER}}]
check("... the router's deployments join it too", account(new("of_spend", REG, mislabel_generic, router)) == "hetzner")
check("an answered row is read as before", account(new("of_spend", REG, normal)) == REG.entry("nim").allowance)
check("a row with no status is read as answered",
      account(new("of_spend", REG, {"model": "openai/x", "api_base": HETZNER + "/chat/completions", "provider": "openai"})) == "hetzner")

print("-- the report")
rows = []
for row, klass, calls in ((lane_empty, "RouterRateLimitError", 30), (lane_empty, "LaneHeldOut", 12), (lane_step, "Timeout", 5), (lane_stale, "Timeout", 7),
                          (mislabel_prefixed, "403", 4), (mislabel_generic, "429", 6), (answered_qwen, "", 20), (normal, "", 50)):
    rows.append(dict(row, calls=calls, error_class=klass, start_us=1783000000 * 10 ** 6, end_us=1783000002 * 10 ** 6))
report = (spend_window.reliability_report(REG, rows) if hasattr(spend_window, "reliability_report")
          else {"providers": {}, "lanes": {}, "unattributed": {}, "daily": {}})
check("no provider is `?`, `unknown` or a lane", not [n for n in report["providers"] if n in ("?", "unknown", "strong", "code", "lead")], report["providers"])
check("lane failures are a section of their own, by lane and error class",
      report["lanes"] == {"strong": {"RouterRateLimitError": 30, "LaneHeldOut": 12}, "lead": {"Timeout": 5}, "code": {"Timeout": 7}}, report["lanes"])
nim = report["providers"].get(REG.entry("nim").allowance) or {}
check("the failed call of the provider's route is the provider's, with its own answered calls", (nim.get("calls"), nim.get("failed")) == (54, 4), nim)
check("a failed call of a generic route goes to where its deployment answered, not to the label it carried",
      report["providers"].get("hetzner", {}).get("calls") == 26, report["providers"])
check("no failed call is filed under the foreign label", REG.entry("cohere").allowance not in report["providers"], report["providers"])
check("the day buckets are by account and by route, only rows that name a deployment",
      sorted(report["daily"].get("providers", {})) == sorted(["hetzner", REG.entry("nim").allowance]), report["daily"].get("providers"))

print("-- carried label")
check("`carried_provider` reads a dict or an object, first non-empty, else ''",
      new("carried_provider", {}, {getattr(identity, "PROVIDER_FIELD", "?"): "x"}) == "x"
      and new("carried_provider", type("O", (), {getattr(identity, "PROVIDER_FIELD", "?"): "y"})()) == "y" and new("carried_provider", {}, None) == "")
check("the SQL fragment names every column a reader needs",
      all(w in (getattr(identity, "SPEND_SELECT", "") + getattr(identity, "SPEND_GROUP", "")) for w in ("api_base", "model_id", "model_group", "status")))

print("-- ratchet: only lib/identity.py names the provider column")
FIELD = "custom_llm" + "_provider"                       # spelled in two pieces: this test is not a reader
found = []
for base in ("litellm", "lib", "install", "systemd", "policy", "quickstart"):
    for directory, dirs, files in os.walk(os.path.join(ROOT, base)):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            path = os.path.join(directory, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    if FIELD in handle.read():
                        found.append(os.path.relpath(path, ROOT).replace(os.sep, "/"))
            except (UnicodeDecodeError, OSError):
                continue
check("no other file reads the provider column or LiteLLM's field (a reader goes through `identity`)", found == ["lib/identity.py"], found)

print("-- ratchet: a route's head is no provider, a free band is data")
import re                                                    # noqa: E402

HEAD = re.compile(r'\.split\("/"\)\[0\]|\.split\("/", ?1\)\[0\]|\.partition\("/"\)\[0\]')
# file -> (matches allowed, why). Only ever shrinks: a count that falls fails until it is lowered here.
HEAD_ALLOWED = {
    "lib/identity.py": (4, "the identity layer itself"),
    "litellm/provider_map.py": (4, "its wrappers of identity: a URL's host (`host_of`), a name's word (`entry_of`), `deployment_basket`, `is_generic`"),
    "litellm/identity-shadow": (2, "the comparison tool: it restates the OLD rules on purpose"),
    "litellm/local_window.py": (1, "LiteLLM's own cost-map key (`<its provider label>/<model>`), not a provider of ours"),
    "litellm/cooldown_bound.py": (1, "a URL's host, for a log line"),
    "litellm/provider-apply": (1, "a URL's host"),
    "litellm/chain-audit": (1, "a docstring that says it does NOT do this"),
    "litellm/model-plan": (1, "a comment that says why it does not"),
}
FREE_LITERALS = re.compile(r"""["']:free["']|free-models-per-day|openrouter_free_tier_daily""")
FREE_ALLOWED = {"litellm/providers-registry.json": "the registry: the data itself",
                "litellm/openrouter-tools-declared": "a tool about that one aggregator: its own variant tags"}
# A file that no longer holds the literal leaves the list (model-catalog, model-audit: their listings are the registry's since 2026-11-10; identity-shadow:
# the old free rules it restated are gone): the allowance only shrinks.


def code_files():
    for base in ("litellm", "lib", "install", "systemd", "policy", "quickstart"):
        for directory, dirs, files in os.walk(os.path.join(ROOT, base)):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if ".bak" in name:
                    continue
                path = os.path.join(directory, name)
                try:
                    with open(path, encoding="utf-8") as handle:
                        yield os.path.relpath(path, ROOT).replace(os.sep, "/"), handle.read()
                except (UnicodeDecodeError, OSError):
                    continue


heads, frees, generic = {}, [], []
for rel, text in code_files():
    count = len(HEAD.findall(text))
    if count:
        heads[rel] = count
    if FREE_LITERALS.search(text) and rel not in FREE_ALLOWED:
        frees.append(rel)
    if "GENERIC_" + "PREFIX" in text:
        generic.append(rel)
over = {rel: n for rel, n in heads.items() if n > HEAD_ALLOWED.get(rel, (0, ""))[0]}
check("no new reader takes a route's head as its provider (identity.of_route / of_params / upstream_id do)", not over, over)
stale = {rel: (heads.get(rel, 0), allowed) for rel, (allowed, _why) in HEAD_ALLOWED.items() if heads.get(rel, 0) < allowed}
check("... and the allowance shrinks with the code: lower HEAD_ALLOWED when a count falls", not stale, stale)
check("no generic-prefix constant: the generic words are the registry's `endpoint.generic_prefixes`", not generic, generic)
check("no free band's id suffix or 429 wording in code: `free_tier` and `spent_words` are registry data", not frees, frees)
check("... and the allowance shrinks with the code: a listed file that holds no literal any more leaves FREE_ALLOWED",
      not [rel for rel in FREE_ALLOWED if rel != "litellm/providers-registry.json" and not FREE_LITERALS.search(dict(code_files()).get(rel, ""))])

print("-- ratchet: \"is this row free\" is the price class's answer (owner, 2026-11-10)")
# The old rules are gone: a deployment's `model_info.free` read by the gate, the vendor marker asked apart, the free-route-or-zero-cost guess of the
# last-chance guard. Every reader asks `identity.price_class` (`provider_map.row_price_class` / `entry_price_class`, `modelplan.quota.row_class`).
GONE = re.compile(r"def (marker_free|price_free|free_marked)\b|\b(marker_free|price_free|free_marked)\(")
# A reader of a row's free flag (`.get("free")`, `["free"]`) decides something by it. file -> (reads allowed, why); only ever shrinks.
FLAG = re.compile(r"""\.get\(["']free["']\)|\[["']free["']\]""")
FLAG_ALLOWED = {
    "lib/identity.py": (5, "the price class: the flag is one of its facts (a subscription's row rated at nothing, a stated free)"),
    "litellm/identity-shadow": (6, "the comparison tool: it settles rows as the planner does"),
    "litellm/modelplan/preview.py": (7, "the pool's settle step writes the flag the planner's lanes read (cost to the lane), from the price class"),
    "litellm/modelplan/marked.py": (5, "the planner's working flag (cost to the lane) of a settled row"),
    "litellm/modelplan/candidates.py": (3, "the planner's working flag of a settled row"),
    "litellm/modelplan/eligibility.py": (2, "the planner's working flag of a settled row"),
    "litellm/modelplan/scoring.py": (2, "the planner's working flag of a settled row"),
    "litellm/modelplan/writer.py": (2, "writes the flag the price class reads back (`model_info.free`: a subscription's row rated at nothing)"),
    "litellm/modelplan/lane_rules.py": (1, "the planner's working flag of a settled row"),
    "litellm/modelplan/report.py": (1, "the planner's working flag, printed"),
    "litellm/modelplan/favour.py": (1, "the planner's working flag of a settled row"),
    "litellm/lane_policy.py": (6, "the panel's per-provider facts (`facts_of`) and the sweeps' `priced_blocked` (catalogue rows, no account facts)"),
    "litellm/measured_rating.py": (2, "the purse's own models (`included_of`) and a listing's price"),
    "litellm/model-catalog": (4, "the catalogue writes the flag (the provider's stated price)"),
    "litellm/provider-state": (3, "the registry's account-level `free` field (is the account free), not a row's"),
    "litellm/provider-apply": (3, "the registry's account-level `free` field"),
    "litellm/provider-audit": (2, "the registry's account-level `free` field"),
    "litellm/model-bootstrap": (1, "the registry's account-level `free` field"),
}
gone, flags = [], {}
for rel, text in code_files():
    if rel != "litellm/identity-shadow" and GONE.search(text):
        gone.append(rel)
    count = len(FLAG.findall(text))
    if count:
        flags[rel] = count
check("the deleted free rules stay deleted (`marker_free`, `price_free`, `free_marked`)", not gone, gone)
over = {rel: n for rel, n in flags.items() if n > FLAG_ALLOWED.get(rel, (0, ""))[0]}
check("no new reader decides by a row's free flag (it asks the price class)", not over, over)
stale = {rel: (flags.get(rel, 0), allowed) for rel, (allowed, _why) in FLAG_ALLOWED.items() if flags.get(rel, 0) < allowed}
check("... and the allowance shrinks with the code: lower FLAG_ALLOWED when a count falls", not stale, stale)

print()
print("%d cases, %d failed" % (len(results), results.count(False)))
sys.exit(1 if False in results else 0)
