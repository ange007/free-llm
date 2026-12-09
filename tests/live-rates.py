# -*- coding: utf-8 -*-
"""A row's rpm/tpm reach the running router in place when config.yaml changes - no restart, the deployment ids untouched.

Measured 2026-10-26 on a live gateway, 552 snapshots of config.yaml over 7 days: every one of the 166 changes moved a
per-deployment rpm/tpm share (`model-plan` re-derives them from the day's traffic on every write), and `litellm-reload` restarted the
proxy for that drift every 6 h. LiteLLM reads those numbers from its deployments' `litellm_params` on every pick (`simple-shuffle`
weights, the pre-call rpm check), so `live_timeout.apply_rates` puts the file's numbers there, once per change of the file, from the
attempt hook `chain_deadline` already wraps. Plain assertions, offline, against a fake router: `python3 tests/live-rates.py`.

  1. a changed file moves the numbers of every deployment whose (model_name, model) the file has - not a row the proxy keeps in its
     database (a live copy put in through `/model/new`): its 30 s reconcile would take that out and add it back from the database
  2. an unchanged file moves nothing; a row the file lacks keeps its numbers; a number the row dropped leaves the deployment
  3. the deployment id the router hashes is the same before and after (rpm/tpm are left out of it: `keep_ids_stable`)
  4. a broken file moves nothing and raises nothing
  5. `chain_deadline` calls it from the attempt hook, ahead of the timeout lookup
  6. each Router takes a change for itself (a proxy holds more than one: a request's `user_config` router, a rebuilt `llm_router`)
  7. a moved deployment loses its cached concurrency semaphore (`<id>_max_parallel_requests_client`), built again from the new rpm
  8. a whole float (`15.0`) goes on as an int - LiteLLM's pre-call rpm check applies to an int only; a fraction is no rpm
"""
import io
import os
import shutil
import sys
import tempfile
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="live-rates-")
os.environ["LIVE_TIMEOUT_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["LIVE_TIMEOUT_READ_EVERY"] = "0"
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
import live_timeout                                                 # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


def row(name, model, **params):
    return {"model_name": name, "litellm_params": dict({"model": model, "timeout": 60}, **params)}


def write(rows, pad=""):
    with io.open(live_timeout.CONFIG, "w", encoding="utf-8") as handle:
        handle.write(yaml.safe_dump({"model_list": rows}) + pad)


class Router:
    """What `apply_rates` touches of LiteLLM's Router: `model_list`, a list of deployment dicts, and the id it hashes."""

    def __init__(self, rows):
        self.model_list = [dict(r, litellm_params=dict(r["litellm_params"]), model_info={"id": "id-%d" % i}) for i, r in enumerate(rows)]

    @staticmethod
    def generate_model_id(model_group, litellm_params):
        return "%s|%s" % (model_group, sorted(litellm_params.items()))


def params(router, index):
    return router.model_list[index]["litellm_params"]


try:
    print("1. a changed file moves the numbers in place")
    write([row("code", "prov/a", rpm=10, tpm=1000), row("code-fb1", "prov/b", rpm=5), row("bulk", "prov/c")])
    router = Router([row("code", "prov/a", rpm=10, tpm=1000), row("code-fb1", "prov/b", rpm=5), row("bulk", "prov/c", rpm=7),
                     row("code", "prov/a", rpm=10, tpm=1000), row("gone", "prov/z", rpm=3)])
    router.model_list[3]["model_info"] = {"id": "free-llm-live-0123", "db_model": True}   # a live copy of the head, put in through /model/new
    live_timeout.keep_ids_stable(Router)
    before = [Router.generate_model_id(d["model_name"], d["litellm_params"]) for d in router.model_list]
    first = live_timeout.apply_rates(router, now=time.time())
    check("the first look aligns the router with the file (bulk's stray rpm goes)", first == 1 and "rpm" not in params(router, 2), first)
    time.sleep(0.01)
    write([row("code", "prov/a", rpm=25, tpm=2500), row("code-fb1", "prov/b", rpm=5), row("bulk", "prov/c", tpm=900)], pad="\n")
    moved = live_timeout.apply_rates(router, now=time.time() + 1)
    check("code and bulk moved: 2 deployments", moved == 2, moved)
    check("the head took rpm 25 / tpm 2500", params(router, 0)["rpm"] == 25 and params(router, 0)["tpm"] == 2500, params(router, 0))
    check("the live copy of the head (a database row) keeps its numbers: the proxy's reconcile would re-add it from the database",
          params(router, 3)["rpm"] == 10, params(router, 3))
    check("bulk took its new tpm", params(router, 2).get("tpm") == 900, params(router, 2))

    print("2. what does not move")
    check("an unchanged file moves nothing", live_timeout.apply_rates(router, now=time.time() + 2) == 0)
    check("a deployment the file does not have keeps its numbers", params(router, 4)["rpm"] == 3)
    check("the link whose numbers did not change is untouched", params(router, 1) == {"model": "prov/b", "timeout": 60, "rpm": 5})
    time.sleep(0.01)
    write([row("code", "prov/a", rpm=25), row("code-fb1", "prov/b", rpm=5), row("bulk", "prov/c", tpm=900)])
    live_timeout.apply_rates(router, now=time.time() + 3)
    check("a tpm the row no longer carries is taken off the deployment", "tpm" not in params(router, 0), params(router, 0))

    print("3. the ids")
    after = [Router.generate_model_id(d["model_name"], d["litellm_params"]) for d in router.model_list]
    check("every deployment id is what it was (rpm/tpm are not part of it)", before == after)

    print("4. a broken file")
    time.sleep(0.01)
    with io.open(live_timeout.CONFIG, "w", encoding="utf-8") as handle:
        handle.write("model_list: [unclosed\n")
    check("moves nothing and raises nothing", live_timeout.apply_rates(router, now=time.time() + 4) == 0 and params(router, 0)["rpm"] == 25)

    print("6. two routers")
    first, second = Router([row("code", "prov/a", rpm=10)]), Router([row("code", "prov/a", rpm=10)])
    time.sleep(0.01)
    write([row("code", "prov/a", rpm=30)])
    check("the first router takes the change", live_timeout.apply_rates(first, now=time.time() + 5) == 1 and params(first, 0)["rpm"] == 30)
    check("... and so does the second: the change is not marked taken for it", live_timeout.apply_rates(second, now=time.time() + 6) == 1
          and params(second, 0)["rpm"] == 30)
    check("each one takes it once", live_timeout.apply_rates(first, now=time.time() + 7) == 0
          and live_timeout.apply_rates(second, now=time.time() + 8) == 0)

    print("7. the concurrency semaphore")

    class Cache:
        def __init__(self):
            self.deleted = []

        def delete_cache(self, key):
            self.deleted.append(key)

    router = Router([row("code", "prov/a", rpm=30), row("bulk", "prov/c", rpm=5)])
    router.cache = Cache()
    time.sleep(0.01)
    write([row("code", "prov/a", rpm=12), row("bulk", "prov/c", rpm=5)], pad="\n\n")
    live_timeout.apply_rates(router, now=time.time() + 9)
    check("the moved deployment's cached semaphore is dropped, the unmoved one's kept", router.cache.deleted == ["id-0_max_parallel_requests_client"],
          router.cache.deleted)

    print("8. floats")
    router = Router([row("code", "prov/a", rpm=30), row("bulk", "prov/c", rpm=5)])
    time.sleep(0.01)
    write([row("code", "prov/a", rpm=15.0, tpm=1000.0), row("bulk", "prov/c", rpm=2.5)], pad="\n\n\n")
    live_timeout.apply_rates(router, now=time.time() + 10)
    check("rpm 15.0 / tpm 1000.0 go on as the ints 15 / 1000", params(router, 0)["rpm"] == 15 and type(params(router, 0)["rpm"]) is int
          and type(params(router, 0)["tpm"]) is int, params(router, 0))
    check("rpm 2.5 is no rpm (LiteLLM would never apply it)", "rpm" not in params(router, 1), params(router, 1))
    check("whole_rates is the one reading: bools and text are no number", live_timeout.whole_rates({"rpm": True, "tpm": "9"}) == {})

    print("5. the hook")
    with io.open(os.path.join(ROOT, "litellm", "chain_deadline.py"), encoding="utf-8") as handle:
        source = handle.read()
    hook = source[source.index("def _get_timeout(self, kwargs, data):"):]
    check("chain_deadline's attempt hook calls apply_rates on the router before it looks up the row's timeout",
          "live_timeout.apply_rates(self)" in hook and hook.index("apply_rates(self)") < hook.index("row_timeout("))
finally:
    shutil.rmtree(WORK, ignore_errors=True)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
