# -*- coding: utf-8 -*-
"""The planner keeps the proxy's own job scheduler out of the repeated hour at the end of summer time.

LiteLLM shifts each scheduled job by an offset it adds to a zone-aware fire time in wall-clock arithmetic
(`scheduled_job_stagger`). In the repeated hour that addition lands an hour early, so every next fire time is in the past and
the scheduler's catch-up loop never ends: it holds the event loop and grows a list until the kernel kills the proxy. Measured
2026-10-25 on a live gateway: the running proxy went from about 1 GB to its 4.5 GB limit within two minutes of 01:00
UTC, the start of the repeated hour, and every restart in that hour did the same - 3 OOM kills, readiness unanswered for
minutes - until the hour ended. Plain assertions, offline: `python3 tests/proxy-stagger-off.py`.

  1. the planner writes `general_settings.scheduled_job_stagger.enabled: false` once, and keeps an operator's own value
  2. why: wall-clock arithmetic on a zone-aware time in the repeated hour goes back an hour
"""
import atexit
import datetime
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="proxy-stagger-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


# ------------------------------------------------------------------------------------------------ 1
print("1. the planner keeps the proxy's scheduler out of the repeated hour")
from modelplan import rows as _rows                                                    # noqa: E402

cfg = {"general_settings": {"master_key": "os.environ/MASTER"}}
first = _rows.proxy_general_settings(cfg)
check("absent: written as enabled false, and said once", cfg["general_settings"].get("scheduled_job_stagger") == {"enabled": False}
      and len(first) == len(_rows.PROXY_GENERAL_SETTINGS) and any("scheduled_job_stagger" in line for line in first))
check("the spend log is kept 30 days", cfg["general_settings"]["maximum_spend_logs_retention_period"] == "30d")
check("the next run says nothing and changes nothing", _rows.proxy_general_settings(cfg) == []
      and cfg["general_settings"]["scheduled_job_stagger"] == {"enabled": False})
own = {"general_settings": {"scheduled_job_stagger": {"enabled": True, "window_seconds": 30}, "maximum_spend_logs_retention_period": "90d"}}
check("an operator's own value stays", _rows.proxy_general_settings(own) == []
      and own["general_settings"]["scheduled_job_stagger"] == {"enabled": True, "window_seconds": 30}
      and own["general_settings"]["maximum_spend_logs_retention_period"] == "90d")
bare = {}
_rows.proxy_general_settings(bare)
check("a config with no general_settings gets one", bare == {"general_settings": _rows.PROXY_GENERAL_SETTINGS})

# ------------------------------------------------------------------------------------------------ 2
print("2. why: an offset added in wall-clock time in the repeated hour lands an hour early")
try:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo("Europe/Berlin")                # any zone with summer time; its 2026 end is 01:00 UTC on 25 October
except Exception:                                   # noqa: BLE001 - no zone data on this host: the claim cannot be shown here
    zone = None
if zone is None:
    print("  skip  no time zone data")
else:
    fire = datetime.datetime.fromtimestamp(datetime.datetime(2026, 10, 25, 1, 0, 20, tzinfo=datetime.timezone.utc).timestamp(), tz=zone)
    shifted = fire + datetime.timedelta(seconds=10)
    check("the next fire time plus a 10 s offset is before the fire time itself (the loop's condition never fails)",
          shifted.astimezone(datetime.timezone.utc) < fire.astimezone(datetime.timezone.utc),
          "%s -> %s" % (fire.isoformat(), shifted.isoformat()))


if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
