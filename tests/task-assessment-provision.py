#!/usr/bin/env python3
"""Offline regression for first-run Assessment credential provisioning."""
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "litellm/task-assessment-http"

if os.name == "nt":
    print("assessment provisioning checks skipped: POSIX private-file modes are unavailable")
    raise SystemExit(0)

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    env = dict(os.environ, FREE_LLM_ETC=directory, PYTHONPATH=str(ROOT / "lib"))
    env.pop("FREE_LLM_ASSESSMENT_TOKEN", None)
    env.pop("FREE_LLM_ASSESSMENT_TOKEN_FILE", None)

    def command(*args, **options):
        return subprocess.run([sys.executable, str(TOOL), *args], env=env, capture_output=True, **options)

    assert command("--export-token").returncode == 1
    processes = [subprocess.Popen([sys.executable, str(TOOL), "--provision-token"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    for process in processes:
        stdout, stderr = process.communicate(timeout=10)
        assert (process.returncode, stdout, stderr) == (0, b"", b"")
    path = root / "assessment-token"
    token = path.read_bytes()
    assert re.fullmatch(rb"[0-9a-f]{64}\n", token)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert command("--export-token", check=True).stdout.strip() == token.strip()
    assert command("--provision-token", check=True).stdout == b""
    assert path.read_bytes() == token

    rotated = command("--rotate-token")
    assert (rotated.returncode, rotated.stdout) == (0, b"")
    assert b"restart task-assessment-http" in rotated.stderr
    rotated_token = path.read_bytes()
    assert re.fullmatch(rb"[0-9a-f]{64}\n", rotated_token)
    assert rotated_token != token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert command("--export-token", check=True).stdout.strip() == rotated_token.strip()
    assert command("--rotate-token", "--check").returncode == 2

    custom = root / "operator-managed"
    env["FREE_LLM_ASSESSMENT_TOKEN_FILE"] = str(custom)
    assert command("--provision-token").returncode == 1
    assert not custom.exists()
    assert command("--rotate-token").returncode == 1
    assert path.read_bytes() == rotated_token
    env["FREE_LLM_ASSESSMENT_TOKEN"] = "test-explicit-credential"
    assert command("--provision-token", check=True).stdout == b""
    assert command("--export-token", check=True).stdout.strip() == b"test-explicit-credential"
    assert command("--rotate-token").returncode == 1
    assert path.read_bytes() == rotated_token
    del env["FREE_LLM_ASSESSMENT_TOKEN"]
    del env["FREE_LLM_ASSESSMENT_TOKEN_FILE"]
    path.chmod(0o644)
    assert command("--provision-token").returncode == 1

print("assessment provisioning checks passed")

