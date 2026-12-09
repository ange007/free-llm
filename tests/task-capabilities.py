"""Offline regression for transitive lane capabilities and the authenticated GET door."""
import datetime
import json
import os
import sys
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
from task_capabilities import build_snapshot, lane_names
import task_assessment_http as http


def row(name, price="free"):
    return {"model_name": name, "model_info": {"price_class": price}}


facts = {"toolCall": True, "contextTokens": 32000, "outputTokens": 4096, "capabilities": ["advanced_reasoning"]}
cfg = {"model_list": [row("work"), row("tail")], "router_settings": {
    "fallbacks": [{"work": ["tail"]}], "context_window_fallbacks": [{"tail": ["work"]}]}}
snapshot = build_snapshot(cfg, lambda r: facts)
assert snapshot["lanes"]["work"]["priceClass"] == "free"
assert snapshot["lanes"]["work"]["deploymentCount"] == 2
assert snapshot["lanes"]["work"]["toolCall"] is True
cfg["model_list"][1]["model_info"]["price_class"] = "priced"
assert build_snapshot(cfg, lambda r: facts)["lanes"]["work"]["priceClass"] == "mixed"
cfg["model_list"][1]["model_info"]["price_class"] = "free"
missing = build_snapshot(cfg, lambda r: facts if r["model_name"] == "work" else {})["lanes"]["work"]
assert missing["toolCall"] is False and missing["contextTokens"] == 0 and missing["outputTokens"] == 0
small = build_snapshot(cfg, lambda r: dict(facts, outputTokens=2048) if r["model_name"] == "tail" else facts)
assert small["lanes"]["work"]["outputTokens"] == 2048
cfg["router_settings"]["content_policy_fallbacks"] = [{"tail": ["missing"]}]
assert build_snapshot(cfg, lambda r: facts)["lanes"]["work"]["priceClass"] == "unknown"

alias_config = {"model_list": [row("work")], "router_settings": {
    "model_group_alias": {"alias": "work", "nested": {"model": "alias"}, "missing": "absent"},
    "fallbacks": [{"work": ["alias"]}],
}}
aliases = build_snapshot(alias_config, lambda r: facts)["lanes"]
assert aliases["alias"]["toolCall"] is True and aliases["nested"]["contextTokens"] == 32000
assert aliases["work"]["priceClass"] == "free" and aliases["missing"]["priceClass"] == "unknown"

# A fallback step is never shown as a lane, whether it is a group or a model_group_alias key (on a live gateway
# `code-fb6` arrives as an alias key, 2026-11-18); a public `<account>:<model>` name is not a lane either.
step_config = {"model_list": [row("code"), row("code-fb1"), row("acct:model")], "router_settings": {
    "model_group_alias": {"lane": "code", "code-fb6": "code-fb1", "acct:other": "code"}}}
shown = lane_names(step_config, lambda name: ":" in str(name))
assert shown == {"code", "lane"}, shown

# ---- lane cards: band, families, head context, limitsComplete, basis, vision, variantOf, publicModels ----
def lane_card(rows, edges, facts_by_name=None, name="lane", **kw):
    config = {"model_list": rows, "router_settings": {"fallbacks": [{key: value} for key, value in edges.items()]}}
    return build_snapshot(config, lambda r: (facts_by_name or {}).get(r["model_name"], facts), names=[name], **kw)["lanes"][name]


def chain(*classes):
    rows = [row("lane", classes[0])] + [row("lane-fb%d" % i, price) for i, price in enumerate(classes[1:], 1)]
    return rows, dict([("lane", ["lane-fb1"])] + [("lane-fb%d" % i, ["lane-fb%d" % (i + 1)]) for i in range(1, len(classes) - 1)]) if len(classes) > 1 else {}


for classes, band in [(("free", "free"), "free"), (("included",), "included"), (("included", "priced"), "priced"),
                      (("priced", "priced"), "priced"), (("free", "priced"), "mixed"), (("free", "included"), "mixed"),
                      (("free", "unknown"), "unknown"), (("included", "weird"), "unknown")]:
    assert lane_card(*chain(*classes))["band"] == band, (classes, band)
assert lane_card(*chain("free", "free"))["priceClass"] == "free" and lane_card(*chain("included", "priced"))["priceClass"] == "premium"
dangling = lane_card([row("lane")], {"lane": ["absent"]})
assert dangling["band"] == "unknown" and dangling["limitsComplete"] is False and dangling["basis"]["toolCall"] == "unknown"

fam = lambda name: {"family": name}
three = {"lane": dict(facts, family="alpha"), "lane-fb1": dict(facts, family="beta"), "lane-fb2": dict(facts, family="alpha")}
card = lane_card(*chain("free", "free", "free"), facts_by_name=three)
assert card["families"] == ["alpha", "beta"], card["families"]
two_providers = lane_card(*chain("free", "free"), facts_by_name={"lane": dict(facts, family="same"), "lane-fb1": dict(facts, family="same")})
assert two_providers["families"] == ["same"]

tail_small = {"lane": dict(facts, contextTokens=262144), "lane-fb1": dict(facts, contextTokens=8192)}
card = lane_card(*chain("free", "free"), facts_by_name=tail_small)
assert card["contextTokens"] == 8192 and card["headContextTokens"] == 262144 and card["limitsComplete"] is True
unknown_limit = lane_card(*chain("free", "free"), facts_by_name={"lane": facts, "lane-fb1": dict(facts, contextTokens=None)})
assert unknown_limit["contextTokens"] == 0 and unknown_limit["limitsComplete"] is False and unknown_limit["headContextTokens"] == 32000
assert lane_card(*chain("free", "free"), facts_by_name={"lane": facts, "lane-fb1": dict(facts, outputTokens=0)})["limitsComplete"] is False

source = lambda **kw: dict(facts, sources=dict({"toolCall": "measured", "contextTokens": "declared", "outputTokens": "declared",
                                                "advanced_reasoning": "declared", "vision": "unknown"}, **kw))
for value in ("unknown", "declared", "configured", "inherited", "measured_direct", "measured"):
    assert lane_card(*chain("free"), facts_by_name={"lane": source(toolCall=value, vision=value)})["basis"]["toolCall"] == value
    assert lane_card(*chain("free"), facts_by_name={"lane": source(contextTokens=value)})["basis"]["contextTokens"] == value
mixed = lane_card(*chain("free", "free", "free"), facts_by_name={"lane": source(toolCall="measured"), "lane-fb1": source(toolCall="inherited"),
                                                               "lane-fb2": source(toolCall="measured_direct")})
assert mixed["basis"]["toolCall"] == "inherited" and mixed["basis"]["contextTokens"] == "declared", mixed["basis"]
assert lane_card(*chain("free", "free"), facts_by_name={"lane": source(), "lane-fb1": facts})["basis"]["toolCall"] == "unknown", "no source named is unknown"
assert set(mixed["basis"]) == {"toolCall", "contextTokens", "outputTokens", "advanced_reasoning", "vision"}

sees = dict(facts, capabilities=["advanced_reasoning", "vision"])
assert "vision" in lane_card(*chain("free", "free"), facts_by_name={"lane": sees, "lane-fb1": sees})["capabilities"]
assert "vision" not in lane_card(*chain("free", "free"), facts_by_name={"lane": sees, "lane-fb1": facts})["capabilities"]

stamped = lane_card(*chain("free", "free"), facts_by_name={"lane": dict(facts, checkedAt="2026-11-18T09:00:00+00:00"),
                                                           "lane-fb1": dict(facts, checkedAt="2026-11-18T09:55:00+00:00")})
assert stamped["checkedAt"] == "2026-11-18T09:55:00+00:00"
assert lane_card(*chain("free"), checked_at="2026-01-01T00:00:00+00:00")["checkedAt"] == "2026-01-01T00:00:00+00:00"
assert lane_card(*chain("free"), now=datetime.datetime(2026, 5, 5, tzinfo=datetime.timezone.utc))["checkedAt"].startswith("2026-05-05")

variants = build_snapshot({"model_list": [row("code"), row("code-free"), row("code-paid", "priced"), row("solo-free")]},
                          lambda r: facts)["lanes"]
assert variants["code-free"]["variantOf"] == "code" and variants["code-paid"]["variantOf"] == "code"
assert "variantOf" not in variants["code"] and "variantOf" not in variants["solo-free"]

public_config = {"model_list": [row("code"), row("acct:model-a"), row("acct:model-b", "priced")], "router_settings": {}}
document = build_snapshot(public_config, lambda r: facts, names=lane_names(public_config, lambda n: ":" in n), is_public_name=lambda n: ":" in n)
assert set(document["lanes"]) == {"code"} and [m["id"] for m in document["publicModels"]] == ["acct:model-a", "acct:model-b"]
assert document["publicModels"][1]["band"] == "priced" and document["publicModels"][0]["toolCall"] is True
assert set(document["publicModels"][0]) == {"id", "band", "contextTokens", "outputTokens", "toolCall", "basis"}
assert build_snapshot(public_config, lambda r: facts)["publicModels"] == [], "no public-name rule given: nothing is called public"

big_rows, big_edges = [], []
for i in range(60):
    chain_rows = [row("lane%02d" % i)] + [row("lane%02d-fb%d" % (i, k)) for k in range(1, 7)]
    big_rows += chain_rows
    big_edges += [{chain_rows[k]["model_name"]: [chain_rows[k + 1]["model_name"]]} for k in range(6)]
big_rows += [row("acct%02d:model-%02d" % (i, i)) for i in range(40)]
big_config = {"model_list": big_rows, "router_settings": {"fallbacks": big_edges}}
rich = dict(facts, family="a-family-name", checkedAt="2026-11-18T09:55:00+00:00",
            sources={"toolCall": "measured", "contextTokens": "declared", "outputTokens": "declared", "advanced_reasoning": "declared", "vision": "unknown"})
big = build_snapshot(big_config, lambda r: dict(rich, family="family-" + r["model_name"][-3:]), names=lane_names(big_config, lambda n: ":" in n),
                     is_public_name=lambda n: ":" in n)
size = len(json.dumps(big, ensure_ascii=False).encode("utf-8"))
assert len(big["lanes"]) == 60 and len(big["publicModels"]) == 40 and size < 128 * 1024, size

calls = []
def snapshot_reader():
    calls.append(True)
    return snapshot

# a non-assessment bearer is a generation-key candidate (P2-11): with LiteLLM unreachable it is 503, never the document
import socket
_closed = socket.socket(); _closed.bind(("127.0.0.1", 0)); _closed_port = _closed.getsockname()[1]; _closed.close()
server = http.AssessmentServer("127.0.0.1", 0, token="fixture-token", litellm_base="http://127.0.0.1:%d" % _closed_port, analyzer=lambda **kw: (_ for _ in ()).throw(AssertionError("GET must not invoke analysis")))
server.start()
url = "http://127.0.0.1:%s/v1/task-capabilities" % server.httpd.server_port
try:
    with patch("task_capabilities.read_snapshot", snapshot_reader):
        for bearer, expected in [(None, 401), ("wrong", 503), ("fixture-token", 200)]:
            request = urllib.request.Request(url, headers={"Authorization": "Bearer " + bearer} if bearer else {})
            try:
                response = urllib.request.urlopen(request)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                assert response.status == expected
                if expected == 200:
                    assert json.load(response)["lanes"]["work"]["toolCall"] is True
        assert len(calls) == 1
finally:
    server.stop()
# the snapshot document is cached for a short TTL; failures are never cached
clock = [1000.0]
door = http.Door(token="fixture-token")
built = []
def counting():
    built.append(True)
    return snapshot
def failing():
    built.append(True)
    raise RuntimeError("store unavailable")
with patch.dict(os.environ, {"TASK_CAPABILITIES_CACHE_SEC": "30"}):
    first = door.capability_payload(counting, now=lambda: clock[0])
    clock[0] += 10
    assert door.capability_payload(counting, now=lambda: clock[0]) == first and len(built) == 1
    clock[0] += 25
    door.capability_payload(counting, now=lambda: clock[0])
    assert len(built) == 2, "rebuilt after the TTL"
    door2 = http.Door(token="fixture-token")
    for _ in range(2):
        try:
            door2.capability_payload(failing, now=lambda: clock[0])
            raise AssertionError("failure must propagate")
        except RuntimeError:
            pass
    assert len(built) == 4, "a build failure is not cached"
    door2.capability_payload(counting, now=lambda: clock[0])
    assert len(built) == 5
with patch.dict(os.environ, {"TASK_CAPABILITIES_CACHE_SEC": "0"}):
    door3 = http.Door(token="fixture-token")
    before = len(built)
    for _ in range(3):
        door3.capability_payload(counting, now=lambda: clock[0])
    assert len(built) == before + 3, "TTL 0 rebuilds every time"
print("transitive capabilities, incomplete evidence, mixed pricing and HTTP authentication passed")
