# -*- coding: utf-8 -*-
"""A lane's head that gives no first token in time hands the call to the next link while the room still listens, the failure is in the spend log, and
health and the planner charge the route that hung - not the link that was open when the room hung up.

Measured 2026-10-26 on one gateway (LiteLLM 1.99): the head of `review` (a lane that waits for its answer, with a 300 s head timeout and a 450 s budget)
gave its first token at p50 197 s and p90 253 s. A slower call ran out the head's 300 s, the router opened the next link at ~300 s, and the room's client
(300 s per attempt) had just hung up: LiteLLM logged that link with status `success`, 0 completion tokens and error class `ClientDisconnected` - 363 such
rows in a day, each with the link open for about a second. The head appeared in no row (the log keeps one row per request). So `model-health` noted the
link for "short answers to long questions" and the planner kept the head; every reviewer and task room on the lane stalled. Plain assertions, no pytest,
no litellm, no network, nothing under /etc/litellm: `python3 tests/hung-head-first-token.py`.

  1. the clock (`lane_roles`): a lane that waits and that a room runs steps on cuts its head at the room's first-token budget (150 s) with a 300 s budget;
     a lane that waits for a patient caller keeps 300 s / 450 s; a person's lane keeps 25 s / 50 s; a room's patience is data (`patience`)
  2. the gateway (`stream_deadline`): a streamed head of a lane with a clock of its own that has given no answer by its row's timeout is cut into the
     fallback walk; one that has started answering is not; the head of a lane without one is not (LINKS_ONLY); a link is cut as before
  3. the record (`chain_deadline`): the attempt that failed before the next one opened is stamped on the request (`fl_failed_links`: model, group, seconds,
     the inner error of a cut stream), the attempt that ends the request is not, and a budget-capped one says so
  4. health (`model-health`): a stamped hang is `broken` for the head; a client gone while an earlier link held the call charges nobody; a call the route
     held until the client hung up is `hung`; an empty answer to a long question is `empty`; a transcription route has no empty answers; a 429 stamp is no
     health fact; the head is rested and the link is not
  5. the planner's mark (`latency_plan`): the stamped timeouts mark the head failing on its lane; an empty answer is a failure of the mark and no timeout
"""
import asyncio
import atexit
import importlib
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="hung-head-")
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
os.environ["LITELLM_CONFIG"] = os.path.join(WORK, "config.yaml")
os.environ["FREE_LLM_ETC"] = WORK
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  " + str(detail) if detail else ""))


HEAD, LINK = "nvidia_nim/vendor/slow-head", "openrouter/vendor/answering-link"

# ---- 1. the clock ---------------------------------------------------------------------------------------------------------------------------
print("1. the clock")
lane_roles = importlib.import_module("lane_roles")
role = lane_roles.role_of
clock = {lane: (lane_roles.head_timeout(role(lane)), lane_roles.chain_budget(role(lane))) for lane in ("review", "plan", "review-static", "arbiter",
                                                                                                      "interactive", "code", "strong")}
check("`review` and `plan` (a room runs steps on them, they wait for the answer): the head is cut at 300 - 30 - 120 = 150 s, the budget is 300 s",
      clock["review"] == clock["plan"] == (150.0, 300.0), clock)
check("a lane that waits for a caller that is no room (`review-static`, `arbiter`) keeps its 300 s head and 450 s budget",
      clock["review-static"] == clock["arbiter"] == (300.0, 450.0), clock)
check("a person's lane keeps 25 s and 50 s; `code` has no clock of its own; `strong` cuts its head at its own 120 s bound with a 270 s budget",
      clock["interactive"] == (25.0, 50.0) and clock["code"] == (None, None) and clock["strong"] == (120.0, 270.0), clock)
check("the first-token budget leaves the next link its 120 s and the 30 s margin inside the room's 300 s",
      lane_roles.first_token_budget(role("review")) + lane_roles.LINK_SECONDS + lane_roles.CHAIN_MARGIN == lane_roles.ROOM_PATIENCE
      and lane_roles.first_token_budget(role("review-static")) is None and lane_roles.first_token_budget(role("interactive")) is None)
patient = role("review", {"roles": {"review": {"patience": 600}}})
check("a host whose room client waits 600 s says so (`patience`): the head keeps its 300 s bound and 450 s budget",
      (lane_roles.head_timeout(patient), lane_roles.chain_budget(patient)) == (300.0, 450.0),
      (lane_roles.head_timeout(patient), lane_roles.chain_budget(patient)))

# ---- 2. the gateway cuts a silent head of a lane with a clock of its own ------------------------------------------------------------------------
print("2. stream_deadline")
import yaml                                                                          # noqa: E402

CONFIG = os.path.join(WORK, "config.yaml")
rows = [{"model_name": "review", "litellm_params": {"model": HEAD, "timeout": 150}, "model_info": {"id": "d-head", "chain_budget": 300}},
        {"model_name": "review-fb1", "litellm_params": {"model": LINK, "timeout": 120}, "model_info": {"id": "d-link", "chain_budget": 300}},
        {"model_name": "code", "litellm_params": {"model": HEAD, "timeout": 120}, "model_info": {"id": "d-code"}}]
with open(CONFIG, "w", encoding="utf-8") as fh:
    yaml.safe_dump({"model_list": rows}, fh)
live_timeout = importlib.import_module("live_timeout")
live_timeout.CONFIG, live_timeout._stamp, live_timeout._checked = CONFIG, None, 0.0


class _Timeout(Exception):
    def __init__(self, message="", model="", llm_provider="", **_kw):
        super().__init__(message)
        self.message = message


class _MidStream(Exception):
    def __init__(self, message="", model="", llm_provider="", original_exception=None, generated_content="", is_pre_first_chunk=False):
        super().__init__(message)
        self.message, self.original_exception, self.is_pre_first_chunk = message, original_exception, is_pre_first_chunk


_MidStream.__name__ = "MidStreamFallbackError"


class _Wrapper(object):
    """A CustomStreamWrapper as far as stream_deadline reads one."""

    def __init__(self, model_id, age, chunks=()):
        self.logging_obj = types.SimpleNamespace(model_call_details={"litellm_params": {"model_info": {"id": model_id}}})
        self._stream_created_time = time.time() - age
        self.chunks = list(chunks)
        self.model, self.custom_llm_provider = "m", "p"

    async def __anext__(self):
        return "chunk"


class _Router(object):
    def get_deployment(self, model_id=None):
        for row in rows:
            if row["model_info"]["id"] == model_id:
                return types.SimpleNamespace(model_name=row["model_name"], litellm_params=types.SimpleNamespace(**row["litellm_params"]))
        return None


def stub_litellm(router_class=None):
    """`litellm` and the submodules the callbacks import, as stubs."""
    stub = types.ModuleType("litellm")
    stub.Timeout = _Timeout
    stub.__path__ = []
    subs = {"litellm.exceptions": {"MidStreamFallbackError": _MidStream},
            "litellm.integrations": {}, "litellm.integrations.custom_logger": {"CustomLogger": object},
            "litellm.litellm_core_utils": {}, "litellm.litellm_core_utils.streaming_handler": {"CustomStreamWrapper": _Wrapper},
            "litellm.proxy": {}, "litellm.proxy.proxy_server": {"llm_router": _Router()},
            "litellm.router": {"Router": router_class or object}}
    for name, attrs in subs.items():
        sub = types.ModuleType(name)
        sub.__path__ = []
        for key, value in attrs.items():
            setattr(sub, key, value)
        sys.modules[name] = sub
    sys.modules["litellm"] = stub
    return list(subs) + ["litellm"]


def unstub(names):
    for name in names + ["stream_deadline", "chain_deadline"]:
        sys.modules.pop(name, None)


stubs = stub_litellm()
stream_deadline = importlib.import_module("stream_deadline")


def cut(wrapper):
    """The MidStreamFallbackError `_bounded` raised for `wrapper`, or None when it let the chunk through."""
    try:
        asyncio.run(stream_deadline._bounded(wrapper))
        return None
    except _MidStream as error:
        return error


silent = cut(_Wrapper("d-head", 160))
check("a head of `review` (a lane with a clock of its own) silent for 160 s against its 150 s row is cut before its first chunk, as a timeout",
      silent is not None and silent.is_pre_first_chunk and isinstance(silent.original_exception, _Timeout), repr(silent))
check("the same head at 100 s is left alone", cut(_Wrapper("d-head", 100)) is None)
answering = _Wrapper("d-head", 160, chunks=[types.SimpleNamespace(choices=[types.SimpleNamespace(delta={"content": "the review"})])])
check("a head that has started answering is never cut", cut(answering) is None)
check("the head of a lane without a clock of its own (`code`) is not cut at its row's timeout (LINKS_ONLY)", cut(_Wrapper("d-code", 500)) is None)
check("a link is cut at its row's timeout as before", cut(_Wrapper("d-link", 130)) is not None)
check("which groups it bounds: a link, the head of a lane with a budget, never the head of one without",
      stream_deadline._governed("review-fb1") and stream_deadline._governed("review") and not stream_deadline._governed("code"))
unstub(stubs)

# ---- 3. the record of a failed attempt -----------------------------------------------------------------------------------------------------
print("3. chain_deadline stamps the attempt that failed")


class _ChainRouter(object):
    async def make_call(self, original_function, *args, **kwargs):
        return "answered"

    def _get_timeout(self, kwargs, data):
        return (data or {}).get("timeout")

    def _time_to_sleep_before_retry(self, e, *args, **kwargs):
        return 0

    async def async_function_with_fallbacks_common_utils(self, e, *args, **kwargs):
        return None

    @staticmethod
    def generate_model_id(model_group, litellm_params):
        return model_group


stubs = stub_litellm(_ChainRouter)
deadline = importlib.import_module("chain_deadline")
router = _ChainRouter()
meta = {"deployment_model_name": "review", "deployment": HEAD}
kwargs = {"model": "review", "metadata": meta}
asyncio.run(deadline._make_call(router, None, **kwargs))
deadline._get_timeout(router, kwargs, {"timeout": 150, "model": HEAD})
clock_state = meta[deadline.KEY]
clock_state["link_start"] -= 150.0                                     # the head ran out its 150 s
inner = _Timeout("Request timed out")
inner.status_code = 408
asyncio.run(deadline._common_utils(router, _MidStream("no answer", original_exception=inner, is_pre_first_chunk=True), kwargs=kwargs))
meta.update(deployment_model_name="review-fb1", deployment=LINK)
asyncio.run(deadline._make_call(router, None, **kwargs))
deadline._get_timeout(router, kwargs, {"timeout": 120, "model": LINK, "api_base": "https://link.example/v1"})
stamps = (meta.get("spend_logs_metadata") or {}).get(deadline.FAILED_LINKS) or []
check("when the next link opens, the head that failed is stamped on the request: its model, group, ~150 s and the stream's inner error",
      len(stamps) == 1 and stamps[0]["model"] == HEAD and stamps[0]["group"] == "review" and 149.0 <= stamps[0]["seconds"] <= 152.0
      and stamps[0]["error"] == "_Timeout" and stamps[0]["code"] == "408" and not stamps[0].get("capped"), stamps)
check("the link that is open now, the one that will end the request, is not stamped (it is the row itself)", len(stamps) == 1, stamps)
clock_state["deadline"] = time.time() + 60.0                           # 60 s left: the next attempt's 120 s timeout is capped by the budget
asyncio.run(deadline._common_utils(router, _Timeout("link timed out"), kwargs=kwargs))
meta.update(deployment_model_name="review-fb2", deployment="mistral/vendor/third")
asyncio.run(deadline._make_call(router, None, **kwargs))
deadline._get_timeout(router, kwargs, {"timeout": 120, "model": "mistral/vendor/third"})
clock_state["deadline"] = time.time() + 60.0
asyncio.run(deadline._common_utils(router, _Timeout("third timed out"), kwargs=kwargs))
meta.update(deployment_model_name="review-fb3", deployment="groq/vendor/fourth")
asyncio.run(deadline._make_call(router, None, **kwargs))
check("every failed attempt is stamped, and one whose timeout the chain's budget shortened says `capped` (the planner does not charge it)",
      [s["model"] for s in stamps] == [HEAD, LINK, "mistral/vendor/third"] and not stamps[1].get("capped") and stamps[2].get("capped")
      and stamps[1]["api_base"] == "https://link.example/v1", stamps)
unstub(stubs)

# ---- 4. health -------------------------------------------------------------------------------------------------------------------------------
print("4. model-health")
path = os.path.join(ROOT, "litellm", "model-health")
loader = importlib.machinery.SourceFileLoader("model_health_hung", path)
health = importlib.util.module_from_spec(importlib.util.spec_from_loader("model_health_hung", loader))
loader.exec_module(health)


def row(model, status="success", cls="", code="", count=0, tiny=0, chat=0, nothing=0, held=0, stamped=False, base="https://x.example/v1"):
    out = {"base": base, "provider": "", "model": model, "group": "review", "status": status, "class": cls, "code": code, "count": count,
           "min_prompt": 0, "mean_completion": 200.0, "tiny": tiny, "chat": chat, "size_fault": False, "nothing": nothing, "held": held}
    if stamped:
        out["stamped"] = True
    return out


EMPTY, HUNG, WHISPER = "gemini/vendor-empty", "mistral/vendor-hangs", "groq/whisper-x"
FIXTURE = [
    row(HEAD, count=54, chat=54),                                                              # the head's few answers
    row(HEAD, "failure", "Timeout", "408", count=363, stamped=True, base=""),                 # its 300 s runs, stamped on the link's rows
    row(HEAD, "failure", "RateLimitError", "429", count=50, stamped=True, base=""),           # a 429 before the next link: no health fact
    row(LINK, count=100, chat=100),
    row(LINK, cls="ClientDisconnected", code="499", count=391, chat=391, tiny=391, nothing=391, held=0),   # opened a second before the room hung up
    row(EMPTY, count=200, chat=200, tiny=40),                                                  # 40 empty answers to long questions
    row(HUNG, count=30, chat=30),
    row(HUNG, cls="ClientDisconnected", code="499", count=10, chat=10, tiny=10, nothing=10, held=8),
    row(WHISPER, count=50, chat=50, tiny=50),                                                  # a transcription returns no completion tokens
]
written = []
health.rows_from_log = lambda minutes: (list(FIXTURE), "")
health.purposes_from_log = lambda hours=None: ({}, "")
health.load_previous = lambda: {}
health.say = lambda text: None
health.say_purposes = lambda purposes: None
health.notify_purposes = lambda purposes: None
health.plan_still_has_heads = lambda: (True, "")
health.write_atomic = lambda payload: written.append(payload)
old_argv = sys.argv
sys.argv = ["model-health"]
try:
    code = health.main()
finally:
    sys.argv = old_argv
routes = (written[-1] if written else {}).get("routes") or {}
head = routes.get("nim|slow-head") or {}
link = routes.get("openrouter|answering-link") or {}
empty = routes.get("google|vendor-empty") or {}
hung = routes.get("mistral|vendor-hangs") or {}
whisper = routes.get("groq|whisper-x") or {}
check("main() wrote health.json with every route", code == 0 and all((head, link, empty, hung, whisper)), sorted(routes))
check("the head's stamped 300 s runs are `broken`: 363 of 417 attempts, yield 0.129; the 429 stamps are not counted",
      head.get("kinds_24h") == {"broken": 363} and head.get("attempts_24h") == 417 and head.get("yield") == 0.129, head)
check("the head is rested (its blame's lower bound is far over the floor)", bool(head.get("rest_until")) and head.get("blame_lower", 0) > health.BROKEN_FLOOR, head)
check("the link opened as the room hung up is charged nothing: no failure, yield 1.0, its 391 shown as `client_gone_24h`, no rest",
      link.get("kinds_24h") == {} and link.get("yield") == 1.0 and link.get("client_gone_24h") == 391 and not link.get("rest_until")
      and link.get("attempts_24h") == 100, link)
check("an answer of 3 tokens or fewer to a long question is `empty`: 40 of 200, yield 0.8, blame 0.2, and no note any more",
      empty.get("kinds_24h") == {"empty": 40} and empty.get("yield") == 0.8 and empty.get("blame") == 0.2 and "answer_note" not in empty
      and empty.get("tiny_answers") == 40, empty)
check("a call the route held until the client hung up is `hung` (8); the 2 it did not hold charge nobody",
      hung.get("kinds_24h") == {"hung": 8} and hung.get("ok_24h") == 30 and hung.get("client_gone_24h") == 2, hung)
check("a transcription route's 0-token answers are no failure", whisper.get("kinds_24h") == {} and whisper.get("yield") == 1.0, whisper)

# ---- 5. the planner's failing mark ---------------------------------------------------------------------------------------------------------
print("5. latency_plan")
lp = importlib.import_module("latency_plan")
NOW = 1_800_000_000.0
cfg = {"model_list": [{"model_name": "review", "litellm_params": {"model": HEAD, "timeout": 150}, "model_info": {}},
                      {"model_name": "review-fb1", "litellm_params": {"model": LINK, "timeout": 120}, "model_info": {}}]}
# the shipped numbers of `modelplan.answering.head_failing_rules` (tests/head-failing.py holds them to the planner's settings)
rules = {"answered_min": 0.5, "restore_margin": 0.15, "min_calls": 5, "window": 3600.0, "dwell": 7200.0, "max_age": 6 * 3600.0, "streak": 2}
spend = ([[HEAD, NOW - 600 - i, None, "review", "timeout"] for i in range(12)]          # the stamped runs of the head
         + [[HEAD, NOW - 900 - i, 200.0, "review", "ok"] for i in range(2)]
         + [[LINK, NOW - 600 - i, 20.0, "review", "ok"] for i in range(12)])
report = lp.adapt_cfg(cfg, lp.build_stats(spend, {}), NOW, fail_rules=rules)
check("12 stamped timeouts of 14 calls mark the head failing on `review` (the gateway then holds it out of the lane), and not the link",
      lp.failing(cfg) == {("review", HEAD): True}, lp.failing(cfg))
stats = lp.build_stats([[EMPTY, NOW - 10, None, "review", "empty"], [EMPTY, NOW - 20, 3.0, "review", "ok"]], {})
check("an empty answer is a failure of the lane's mark and never a timeout (no growth, no slow flag)",
      stats[EMPTY]["timeouts"] == [] and stats[EMPTY]["lanes"]["review"]["fail"] == [NOW - 10], stats[EMPTY])
US0 = 1000000


def spend_call(age, status="success", completion=50, prompt=100, seconds=10.0, info=None, meta=None):
    start = int(round((NOW - age) * US0))
    return {"start_us": start, "end_us": start + int(seconds * US0), "model": HEAD, "model_id": "id", "model_group": "review", "status": status,
            "prompt_tokens": prompt, "completion_tokens": completion, "error_information": info, "spend_logs_metadata": meta}


seen_rows = lp.stats_rows([
    spend_call(60, meta={"fl_failed_links": [{"model": LINK, "group": "review", "error": "Timeout"}]}),                          # a stamped link that ran out its time
    spend_call(120, seconds=120.0, completion=1, info={"error_class": "ClientDisconnected"}, meta={"fl_link_start": str(NOW - 120 + 100)}),   # a client gone, held by an earlier link
    spend_call(180, prompt=3000, completion=1)], NOW)[0]
check("the planner reads the stamped links, leaves out a client gone while another link held the call, and names an empty answer",
      sorted((entry[0], entry[4]) for entry in seen_rows) == sorted([(HEAD, "ok"), (LINK, "timeout"), (HEAD, "empty")]), seen_rows)

if failed:
    print("FAILED: %d claim(s)" % len(failed))
    sys.exit(1)
print("all claims hold")
