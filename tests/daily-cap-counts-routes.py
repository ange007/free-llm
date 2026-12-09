# -*- coding: utf-8 -*-
"""`model-daily-cap` counts a model's day only from rows that name a deployment route and reached a provider, and takes back a daily limit it
wrote on a lane's name.

Measured 2026-11-05 on one gateway: LiteLLM logs a call the router failed under the lane it was asked for (`model` = `model_group` = `strong`),
whatever deployment it had chosen, and a lane whose links were all held answers "No deployments available" itself, sent to nobody. The day's
612 such rows of `strong` (560 one account's 402, 52 the gateway's own) read as one model with no answers, and the refusal-storm rule wrote
`deny: strong: "daily limit (2026-11-05), spent 202 of 202"` into the policy. Plain assertions, offline, the spend log replaced by recorded
rows: `python3 tests/daily-cap-counts-routes.py`.

  1. the day's count: a lane-named row and a row sent to nobody count for no model; a route's own rows do
  2. the refusal storm parks the route that is refused, never the lane
  3. a daily limit already written on a lane's name is dropped on the next pass (not at the end of its day), and re-plans once
"""
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
WORK = tempfile.mkdtemp(prefix="daily-cap-routes-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["FREE_LLM_ETC"] = WORK

PATH = os.path.join(HERE, "..", "litellm", "model-daily-cap")
spec = importlib.util.spec_from_file_location("daily_cap_routes", PATH, loader=importlib.machinery.SourceFileLoader("daily_cap_routes", PATH))
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


LANES = {"strong", "strong-fb1", "strong-fb5", "lead"}
STORMED = "nvidia_nim/vendor/refused-model"
# api_base | provider | model | model_id | model_group | status | count - as psql prints `outcomes_today`'s query (`identity.SPEND_SELECT`, the count)
RECORDED = ["https://api.mistral.ai/v1/chat/completions|mistral|strong|dep-m|strong|failure|560",
            "||strong||strong|failure|52",
            "||lead|||failure|71",
            "||strong-fb1||strong-fb1|failure|2",
            "https://api.mistral.ai/v1|mistral|mistral/vendor-code-model|dep-m|strong-fb5|success|390",
            "https://integrate.api.nvidia.com/v1|nvidia_nim|" + STORMED + "|dep-n|strong|failure|250",
            "https://integrate.api.nvidia.com/v1|nvidia_nim|" + STORMED + "|dep-n|strong|success|10"]
env = os.path.join(WORK, ".env")
with open(env, "w", encoding="utf-8") as handle:
    handle.write("DATABASE_URL=postgresql://fixture:fixture@localhost:5432/fixture\n")
cap.ENV = env
cap._psql_lines = lambda query: list(RECORDED)
cap.lane_names = lambda: set(LANES)

# ---- 1. the day's count ---------------------------------------------------------------------------------------------------------------------------------
print("1. what counts as a model's day")
counted = cap.outcomes_today()
check("only the routes' own rows count: the account's route (390 answers) and the refused route (10 answers, 250 refusals)",
      counted == {"mistral/vendor-code-model": (390, 0), STORMED: (10, 250)}, counted)
check("the 612 rows logged under `strong` (its 402s and the gateway's own answers) and the 71 of `lead` count for no model",
      not any(name in counted for name in LANES), sorted(counted))
check("a row whose lane name is not in the live config is still known by its `model_group`",
      cap.outcomes_today(lanes=set()) == counted, cap.outcomes_today(lanes=set()))

# ---- 2. the refusal storm -------------------------------------------------------------------------------------------------------------------------------
print("2. the refusal storm parks routes")
POLICY = "enabled: [nim]\ntiers: {}\ndeny:\n"
text, notes = cap.refusal_storms(POLICY, "2026-11-05")
blocks = cap.current_blocks(text)
check("the route refused 250 times against 10 answers is parked for the day", "refused-model" in " ".join(blocks) and len(blocks) == 1, (blocks, notes))
check("the lane is not: no `strong` deny", "strong" not in blocks and "\n  strong:\n" not in text, text)

# ---- 3. a limit written on a lane before this fix -----------------------------------------------------------------------------------------------------
print("3. the deny the old count wrote")
WRONG = ("enabled: [nim]\ntiers: {}\ndeny:\n"
         "  strong:\n"
         "    # auto: daily limit\n"
         "    reason: \"daily limit (2026-11-05), spent 202 of 202\"\n"
         "    kind: temporal\n"
         "    exact: true\n"
         "    until: '2026-11-06'\n"
         "    tiers: [code, review, reasoning, plan, fast, bulk, plan-paid]\n")


def run_pass(policy_text):
    """main() on `policy_text` the same day the entry was written; returns (what it printed, what it saved, whether it re-planned)."""
    policy = os.path.join(WORK, "providers.yaml")
    with open(policy, "w", encoding="utf-8") as handle:
        handle.write(policy_text)
    cap.POLICY = policy
    planned, saved = [], []
    cap.block_day = lambda name, now=None: "2026-11-05"          # still the entry's own day: only the lane rule may drop it
    cap.check_pauses = lambda text, today, dry_run=False, now=None: (text, [])
    cap.check_relapse = lambda text, today, dry_run=False: (text, [])
    cap.probe_primaries = lambda text, today, dry_run=False: (text, [])
    cap.refusal_storms = lambda text, today, dry_run=False: (text, [])       # section 2 is the storm; here only the lane rule acts
    cap.owner_cap_pauses = lambda text, now, dry_run=False: (text, [])
    cap.tokens_today = lambda: {}
    cap.probe_tokens_today = lambda: {}
    cap.token_caps = lambda text: {}
    cap.route_for = lambda name: None
    cap.save = lambda text, original: saved.append(text) or True
    cap.rebuild = lambda: planned.append(1) or "Proxy restart: ok"
    cap.hook.notify = lambda *a, **k: None
    cap.subprocess.run = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    printed = []
    cap.print = lambda *a, **k: printed.append(" ".join(str(x) for x in a))     # the module's own name shadows the builtin
    sys.argv = ["model-daily-cap"]
    try:
        cap.main()
    finally:
        del cap.print
    return printed, saved, planned


printed, saved, planned = run_pass(WRONG)
check("the pass drops the lane's daily limit at once and says why", any("dropped the daily limit on strong" in p and "lane" in p for p in printed), printed)
check("...the policy it saves has no `strong` deny, the rest intact", saved and "\n  strong:\n" not in saved[-1] and "enabled: [nim]" in saved[-1], saved)
check("...and it re-plans once", planned == [1], planned)
printed, saved, planned = run_pass(saved[-1] if saved else WRONG)
check("the next pass finds nothing to do: no deny written back, no re-plan", not planned and not any("strong" in p for p in printed), printed)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
