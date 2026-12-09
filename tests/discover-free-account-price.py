#!/usr/bin/env python3
"""A listing's price does not empty the basket of a free account, and adding a provider merges its basket instead of replacing it.

Measured 2026-09-22 on a clean container with one free-tier key: the provider's model listing had started to carry `pricing` (the list
price of its paid tier), `provider-discover` read every price above zero with no `usage_based_only` marker as "needs paid requests" and
kept 3 of 11 models (two speech models and a 4k one), while three of the dropped ones answered 200 on that key in the same minute. With
`--write` that replaced the 11-row basket `model-catalog` had just built, and every lane was planned from the 3. The account is in the
policy's `free_providers` and the registry does not call it metered, which is what `identity.price_class` reads as free for a model
nothing priced; discovery now asks the same rule. A row the provider marks `usage_based_only: true` is still dropped, and a metered account
(listed as free or not) still drops what its listing prices. `provider-apply` and `install.sh` run discovery with `--merge`.

Plain assertions, offline: `python3 tests/discover-free-account-price.py`.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
scratch = tempfile.mkdtemp(prefix="discover-free-")
REGISTRY = os.path.join(scratch, "providers-registry.json")
POLICY = os.path.join(scratch, "providers.yaml")
with open(REGISTRY, "w", encoding="utf-8") as fh:
    json.dump({"version": 4, "providers": [
        {"id": "freeco", "prefix": "freeco/", "api_base": "https://free.example/v1", "env": ["FREECO_KEY"], "free": True,
         "class": "open", "access": "free_tier"},
        {"id": "meterco", "prefix": "meterco/", "api_base": "https://meter.example/v1", "env": ["METERCO_KEY"], "free": False,
         "class": "open", "access": "usage_based"},
        {"id": "plainco", "prefix": "plainco/", "api_base": "https://plain.example/v1", "env": ["PLAINCO_KEY"], "free": True,
         "class": "open", "access": "free_tier"}]}, fh)
with open(POLICY, "w", encoding="utf-8") as fh:
    fh.write("free_providers:\n- freeco\n- meterco\npaid: {}\n")
os.environ["PROVIDER_REGISTRY"] = REGISTRY
os.environ["PROVIDER_REGISTRY_LOCAL"] = os.path.join(scratch, "no-overlay.json")
os.environ["LITELLM_POLICY"] = POLICY
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
import gateway_store                                             # noqa: E402  (this checkout's, before the tool puts host paths first)
import identity                                                  # noqa: E402,F401
import lane_policy                                               # noqa: E402,F401
import provider_map                                              # noqa: E402,F401

TOOL = os.path.join(ROOT, "litellm", "provider-discover")
spec = importlib.util.spec_from_file_location("discover", TOOL, loader=importlib.machinery.SourceFileLoader("discover", TOOL))
discover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(discover)
gateway_store.POLICY = POLICY
discover.CATALOGUE = os.path.join(scratch, "model-catalog.json")
discover.carry_over = lambda catalogue: None                     # no matcher, no bench store: this test is about which rows are kept
discover.inherit_quality = lambda rows: rows

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + detail if detail else ""))


PRICED = ["chat-%d" % i for i in range(8)]
UNPRICED = ["speech-a", "speech-b", "small-4k"]


def listing():
    """The evidence's shape: 11 models, 8 with the paid tier's list price, 3 with none."""
    data = [{"id": mid, "context_window": 131072, "pricing": {"input": 0.15, "output": 0.6, "unit": "1M"}} for mid in PRICED]
    data += [{"id": mid, "context_window": 4096} for mid in UNPRICED]
    return {"data": data}


CLASSES = {"open": {"discoverable": True, "needs_key": False}}
FREE, METER, PLAIN = ({"id": name, "class": "open", "api_base": "https://%s.example/v1" % name} for name in ("freeco", "meterco", "plainco"))

try:
    pol = discover.host_policy()
    check("fixture: the policy is read", pol.get("free_providers") == ["freeco", "meterco"], str(pol))
    check("an account the owner lists as free and the registry does not call metered is a free account (the identity layer's rule)",
          discover.free_account(FREE) is True)
    check("an account the owner lists but the registry calls metered is not (a per-use account bills what nobody priced)", discover.free_account(METER) is False)
    check("an account the owner does not list is not", discover.free_account(PLAIN) is False)

    rows = discover.normalise(listing(), "freeco")
    kept, dropped, _note = discover.reachable_rows(rows, FREE, False, discover.free_account(FREE))
    check("a free account keeps all 11 rows: the listing's price is not a gate there", (len(kept), dropped) == (11, 0), "%d kept, %d dropped" % (len(kept), dropped))
    marked = [dict(row) for row in rows] + [{"id": "needs-balance", "usage_based_only": True, "price_claimed": {"input": 1}}]
    kept, dropped, _note = discover.reachable_rows(marked, FREE, False, True)
    check("...but a row the provider marks `usage_based_only: true` is still dropped on it", dropped == 1 and "needs-balance" not in [r["id"] for r in kept])
    kept, dropped, _note = discover.reachable_rows(discover.normalise(listing(), "meterco"), METER, False, discover.free_account(METER))
    check("a metered account drops the 8 priced rows, as before", (sorted(r["id"] for r in kept), dropped) == (sorted(UNPRICED), 8), "%s" % [r["id"] for r in kept])
    kept, dropped, _note = discover.reachable_rows(discover.normalise(listing(), "plainco"), PLAIN, False, discover.free_account(PLAIN))
    check("an account nobody calls free drops them too", dropped == 8)
    check("the third argument alone keeps the old answer (a caller that does not say the account is free)",
          discover.reachable_rows(discover.normalise(listing(), "freeco"), FREE, False)[1] == 8)

    # end to end: a basket of 11 rows with a measurement on one, then discovery of the priced listing
    discover.ask = lambda base, path, key: listing()
    seed = [{"id": mid, "provider": "freeco", "tools_ok": True} for mid in PRICED + UNPRICED]

    def seeded():
        with open(discover.CATALOGUE, "w", encoding="utf-8") as fh:
            json.dump({"models": {"freeco": [dict(row) for row in seed]}}, fh)

    def basket():
        with open(discover.CATALOGUE, encoding="utf-8") as fh:
            return (json.load(fh).get("models") or {}).get("freeco") or []

    seeded()
    rows, error = discover.discover(FREE, CLASSES, write=True)
    check("`--write` of a free account's priced listing keeps the 11 rows", error is None and len(basket()) == 11, "%s %d" % (error, len(basket())))
    seeded()
    rows, error = discover.discover(FREE, CLASSES, write=False, merge=True)
    check("`--merge` keeps the 11 rows and the measurement on them", error is None and len(basket()) == 11 and all(r.get("tools_ok") for r in basket()),
          "%s %d" % (error, len(basket())))

    with open(os.path.join(ROOT, "litellm", "provider-apply"), encoding="utf-8") as fh:
        apply_src = fh.read()
    check("`provider-apply` merges the basket of a provider added from a panel, it does not replace it",
          "provider-discover %s --merge" in apply_src and "provider-discover %s --write" not in apply_src)
    with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
        install_src = fh.read()
    check("`install.sh` merges what discovery finds into the baskets `model-catalog` just built",
          "provider-discover\" --all --merge" in install_src and "provider-discover\" --all --write" not in install_src)
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print("discover-free-account-price: %s" % ("all claims hold" if not failed else "%d FAILED" % len(failed)))
sys.exit(1 if failed else 0)
