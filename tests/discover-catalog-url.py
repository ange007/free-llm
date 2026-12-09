#!/usr/bin/env python3
"""provider-discover asks a provider's own listing where the registry names it (`adapter.catalog.url`), else `<api_base>/models`.

Measured 2026-10-20: a subscription served under `/openai/v1` answered 404 at `<api_base>/models` and lists its models at
`/v1/models`; its catalogue came from a third-party table only. Exits 1 on any failed claim.
"""
import importlib.machinery
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
TOOL = os.path.join(ROOT, "litellm", "provider-discover")
spec = importlib.util.spec_from_file_location("discover", TOOL, loader=importlib.machinery.SourceFileLoader("discover", TOOL))
discover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(discover)

failed = []


def check(claim, got, want):
    if got != want:
        failed.append(claim)
        print("  FAIL  %s: got %r, wanted %r" % (claim, got, want))
    else:
        print("  ok    %s" % claim)


asked = []


def stub_ask(base, path, key):
    asked.append(base.rstrip("/") + path)
    raise RuntimeError("stop after the request")


discover.ask = stub_ask
CLASSES = {"open": {"discoverable": True, "needs_key": False}}

asked.clear()
discover.discover({"id": "p", "class": "open", "api_base": "https://h.example/inference/x/openai/v1",
                   "adapter": {"catalog": {"url": "https://h.example/inference/x/v1/models"}}}, CLASSES, write=False)
check("a registry catalogue url is the listing asked", asked, ["https://h.example/inference/x/v1/models"])

asked.clear()
discover.discover({"id": "q", "class": "open", "api_base": "https://h.example/v1"}, CLASSES, write=False)
check("without one, the listing beside the api_base is asked", asked, ["https://h.example/v1/models"])

print("discover-catalog-url: %s" % ("all claims hold" if not failed else "%d FAILED" % len(failed)))
sys.exit(1 if failed else 0)
