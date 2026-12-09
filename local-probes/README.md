# local-probes

Print-only probes for the gateway host, not tests. Nothing here asserts, and nothing here is run by
CI (`tests/*.py` is the suite): these are measurements a person reads on the host that serves the
traffic, so a probe's exit code says nothing and its table is the result.

Each one needs something this repository cannot build by itself: a live gateway at
127.0.0.1:4000, and the `task_analysis` checkout it imports (`TA_TEST_DIR`). Run them by hand, by
name, on the gateway host:

    python3 local-probes/task-analysis-bench-lanes.py                        # the lane names, for the candidate set
    python3 local-probes/task-analysis-bench.py                             # the classifier benchmark
    TA_TEST_DIR=/path/to/ta-test python3 local-probes/local-task-analysis-real.py

`task-analysis-bench-lanes.py` reads this host's `/etc/litellm/.env` for `LITELLM_MASTER_KEY`. A
test must not touch `/etc/litellm` (AGENTS.md rule 7); a probe of a live gateway cannot work
without the gateway's key, which is why it is here and not under `tests/`.