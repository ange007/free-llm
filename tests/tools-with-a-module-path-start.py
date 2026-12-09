# -*- coding: utf-8 -*-
"""model-widen and openrouter-tools-declared start: each imports os for its module search path (4a-3 and 4a-4 left that import out and the tools died on their first line).

Plain assertions, offline: python3 tests/model-widen-imports.py.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for name in ("model-widen", "openrouter-tools-declared"):
    done = subprocess.run([sys.executable, os.path.join(HERE, "..", "litellm", name), "--help"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    assert done.returncode == 0, (name, done.returncode, done.stderr[-400:])
    assert "Traceback" not in done.stderr, (name, done.stderr[-400:])
print("ok")
