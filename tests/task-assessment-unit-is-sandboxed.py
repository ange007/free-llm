#!/usr/bin/env python3
"""NEW-16: the Task Assessment door unit is sandboxed and still does its job."""
import pathlib
import re

root = pathlib.Path(__file__).resolve().parent.parent
unit = (root / "litellm" / "task-assessment-http.service").read_text(encoding="utf-8")
keys = {}
for line in unit.splitlines():
    line = line.strip()
    if line and not line.startswith(("#", "[")) and "=" in line:
        k, v = line.split("=", 1)
        keys.setdefault(k, []).append(v)

required = {
    "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
    "PrivateDevices": "yes", "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes",
    "ProtectControlGroups": "yes", "RestrictSUIDSGID": "yes", "LockPersonality": "yes",
    "MemoryDenyWriteExecute": "yes", "SystemCallArchitectures": "native", "CapabilityBoundingSet": "",
}
for name, value in required.items():
    assert keys.get(name) == [value], f"{name} must be {value!r}, got {keys.get(name)}"
assert keys.get("RestrictAddressFamilies") == ["AF_INET AF_INET6 AF_UNIX"]

# bind and port are settings (hooks.env), not ExecStart arguments; the tool's own defaults are loopback 4100
assert keys["ExecStart"][0].endswith("task-assessment-http"), keys["ExecStart"]
assert "--host" not in keys["ExecStart"][0] and "--port" not in keys["ExecStart"][0]
assert keys["EnvironmentFile"] == ["-/etc/litellm/hooks.env"]
assert keys["ExecStartPre"][0].endswith("task-assessment-http --provision-token")

# the token directory the code writes to is writable; derived from the code's default
code = (root / "litellm" / "task_assessment_http.py").read_text(encoding="utf-8")
default_etc = re.search(r'FREE_LLM_ETC"\) or "([^"]+)"', code).group(1)
writable = [p.lstrip("-") for v in keys["ReadWritePaths"] for p in v.split()]
assert default_etc in writable, f"{default_etc} (token dir) must be in ReadWritePaths {writable}"
assert "assessment-token" in code
print("task assessment unit sandbox checks passed")
