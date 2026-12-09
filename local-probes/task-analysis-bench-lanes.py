# -*- coding: utf-8 -*-
"""Lists the lane names (client-callable model groups) the gateway serves, for the benchmark's
candidate set."""
import json
import urllib.request

BASE = "http://127.0.0.1:4000"


def key():
    try:
        for line in open("/etc/litellm/.env"):
            line = line.strip()
            if line.startswith("LITELLM_MASTER_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def main():
    k = key()
    req = urllib.request.Request(BASE + "/v1/models", headers={"Authorization": "Bearer " + k})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    names = sorted(m["id"] for m in data["data"])
    lanes = [n for n in names if "/" not in n]
    print("total:", len(names))
    print("lanes:", lanes)
    for n in lanes:
        print("  -", n)


if __name__ == "__main__":
    main()
