# -*- coding: utf-8 -*-
"""The door's callback row: `hook_callbacks` lists `task_analysis.handler` in the config when the
module is installed (it must, or the alias degrades to a bare completion), says one sentence about
it, and leaves the list untouched when the module is absent (the degrade is silent, not an error,
and the planner keeps the callbacks the host already lists).

Offline: no model is called, the module path is pointed at a temporary fixture, and no file of the
checkout or of /etc/litellm is touched. `write` reads the module path from `settings` at call time,
so patching the setting is the whole swap; `rows.ensure_callback` is the only gate and it checks
`os.path.exists` on that one path.

Run:  python3 tests/task-analysis-callback-row.py
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "litellm"))
sys.path.insert(0, os.path.join(HERE, "..", "litellm", "modelplan"))

import modelplan.settings as settings
from modelplan.write import callback_rows, hook_callbacks

CB = settings.TASK_ANALYSIS_CALLBACK


def check(cond, words):
    if not cond:
        raise AssertionError("FAILED: " + words)


def main():
    # the door's row exists in the table, and it is not a gate (no `first`, no `replace`)
    rows = {(module, handler): options for module, handler, options, _ in callback_rows()}
    check((settings.TASK_ANALYSIS_MODULE, CB) in rows, "the door's row is missing from callback_rows")
    check(not rows[(settings.TASK_ANALYSIS_MODULE, CB)],
          "the door's row must be a plain append: it answers one alias, it does not gate or replace")

    with tempfile.TemporaryDirectory() as tmp:
        present = os.path.join(tmp, "task_analysis.py")
        with open(present, "w", encoding="utf-8") as fh:
            fh.write("# a fixture module standing in for the installed door\n")
        absent = os.path.join(tmp, "not-installed.py")

        saved = settings.TASK_ANALYSIS_MODULE
        try:
            # 1 the module is installed: the callback is listed exactly once, one sentence
            settings.TASK_ANALYSIS_MODULE = present
            cfg = {"litellm_settings": {"callbacks": ["strip_thinking.handler", "lane_wait.handler"]}}
            said = []
            hook_callbacks(cfg, say=said.append)
            check(cfg["litellm_settings"]["callbacks"].count(CB) == 1,
                  "the module is installed: the callback must be listed exactly once")
            check(bool([s for s in said if CB in s]), "the module is installed: a sentence must be said")
            print("ok    the module installed: the door's callback is listed and said once")

            # 2 idempotent: a second run adds nothing and says nothing new
            said = []
            hook_callbacks(cfg, say=said.append)
            check(cfg["litellm_settings"]["callbacks"].count(CB) == 1, "a second run must not list it twice")
            check(not [s for s in said if CB in s], "a second run must not repeat the sentence")
            print("ok    the second run is silent (the list and the sentence do not grow)")

            # 3 the module is absent (an older core, a partial install): the list is untouched,
            #    the host's own callbacks are kept, and nothing is said - the degrade is silent
            settings.TASK_ANALYSIS_MODULE = absent
            cfg = {"litellm_settings": {"callbacks": ["strip_thinking.handler", "lane_wait.handler"]}}
            said = []
            hook_callbacks(cfg, say=said.append)
            check(cfg["litellm_settings"]["callbacks"] == ["strip_thinking.handler", "lane_wait.handler"],
                  "the module absent: the host's callbacks must be kept and nothing added")
            check(not [s for s in said if CB in s], "the module absent: no sentence about the callback")
            print("ok    the module absent: the door degrades silently, the host's callbacks are kept")
        finally:
            settings.TASK_ANALYSIS_MODULE = saved

    print("\nall passed")


if __name__ == "__main__":
    main()
