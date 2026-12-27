"""DeepInfra service tiers per client, booked by the tier the answer reports."""
import hashlib
import json
import logging
import sqlite3
from datetime import datetime

import httpx
import pytest
from test_llm_proxy import MODELS, Recorder, call, run, upstreams

from llm_proxy.app import Client, ConfigError, LLMProxy, load_clients
from llm_proxy.telemetry import Telemetry, TelemetryConfigError

V41 = MODELS[0]
URL = "/deepinfra/v1/openai/chat/completions"
PRICES = [
    {"upstream": "deepinfra", "model": V41, "from": "2026-12-12", "input": 0.098, "cached": 0.003, "output": 0.294},
    {"upstream": "deepinfra", "model": V41, "tier": "flex", "from": "2026-12-12",
     "input": 0.0784, "cached": 0.0024, "output": 0.2352},
]
USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 500_000, "prompt_tokens_details": {"cached_tokens": 400_000}}
DEFAULT_COST = 0.6 * 0.098 + 0.4 * 0.003 + 0.5 * 0.294
FLEX_COST = 0.6 * 0.0784 + 0.4 * 0.0024 + 0.5 * 0.2352


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


CLIENTS = {
    "orchestrator": Client("orchestrator", sha("tok-orchestrator"), ["deepinfra"], service_tiers=["default", "flex"]),
    "opencode": Client("opencode", sha("tok-oc"), ["deepinfra"]),                    # default only
    "boss": Client("boss", sha("tok-boss"), ["deepinfra"], service_tiers=["default", "flex", "priority"]),
}


def hdr(token):
    return {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}


def make(tmp_path, rec, prices=PRICES, clients=CLIENTS):
    tel = Telemetry.from_config({"db": str(tmp_path / "t.db"), "prices": prices})
    tel.clock = lambda: datetime.fromisoformat("2026-12-12T12:00:00+00:00")
    proxy = LLMProxy(upstreams(deepinfra={"max_body": 100_000}),
                     client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)),
                     telemetry=tel, clients=clients)
    return proxy, tel


def rows(tel):
    con = sqlite3.connect(tel.db)
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("SELECT * FROM requests ORDER BY id")]


def chat(**extra):
    return json.dumps({"model": V41, "messages": [], **extra}).encode()


def answer(tier=None, **extra):
    body = {"model": V41, "choices": [], "usage": USAGE, **extra}
    if tier is not None:
        body["service_tier"] = tier
    return json.dumps(body).encode()


def sse(*events):
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"


def test_flex_from_a_client_with_flex_is_sent_without_the_default_header_and_booked_as_flex(tmp_path):
    rec = Recorder(body=answer("flex"))
    proxy, tel = make(tmp_path, rec)
    status, _, payload = run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))
    assert status == 200 and payload == rec.body                       # the answer reaches the client unchanged
    req = rec.requests[0]
    assert json.loads(rec.bodies[0])["service_tier"] == "flex"
    assert "x-deepinfra-service-tier" not in req.headers               # nothing that could override the body
    assert req.headers["authorization"] == "Bearer sk-di"
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"], r["client"]) == ("flex", "flex", "orchestrator")
    assert r["cost_usd"] == pytest.approx(FLEX_COST)


def test_answer_in_default_for_a_flex_request_is_booked_as_default_and_warned(tmp_path, caplog):
    rec = Recorder(body=answer("default"))                              # e.g. a model without flex
    proxy, tel = make(tmp_path, rec)
    with caplog.at_level(logging.WARNING, logger="llm_proxy"):
        status, _, payload = run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))
    assert status == 200 and json.loads(payload)["service_tier"] == "default"
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"]) == ("flex", "default")
    assert r["cost_usd"] == pytest.approx(DEFAULT_COST)
    assert any("asked for service_tier 'flex'" in m and "'default'" in m for m in caplog.messages)


def test_answer_without_a_tier_is_booked_as_default_and_a_flex_request_is_warned(tmp_path, caplog):
    rec = Recorder(body=answer())
    proxy, tel = make(tmp_path, rec)
    with caplog.at_level(logging.WARNING, logger="llm_proxy"):
        run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"]) == ("flex", None)
    assert r["cost_usd"] == pytest.approx(DEFAULT_COST)
    assert any("asked for service_tier" in m for m in caplog.messages)


def test_matching_tiers_do_not_warn(tmp_path, caplog):
    proxy, _ = make(tmp_path, Recorder(body=answer("flex")))
    with caplog.at_level(logging.WARNING, logger="llm_proxy"):
        run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))
    assert not [m for m in caplog.messages if "asked for service_tier" in m]


@pytest.mark.parametrize("token,tier", [
    ("tok-oc", "priority"), ("tok-oc", "flex"), ("tok-orchestrator", "priority"), ("tok-boss", "auto"),
    ("tok-orchestrator", "FLEX"), ("tok-orchestrator", 5), ("tok-orchestrator", ["flex"]),
])
def test_a_tier_outside_the_clients_list_is_403_and_never_sent(tmp_path, token, tier):
    rec = Recorder(body=answer())
    proxy, tel = make(tmp_path, rec)
    status, _, payload = run(call(proxy, "POST", URL, chat(service_tier=tier), headers=hdr(token)))
    assert status == 403 and b"service_tier" in payload and b"allowed:" in payload
    assert rec.requests == [] and rows(tel) == []


def test_priority_only_for_a_client_that_lists_it(tmp_path, caplog):
    rec = Recorder(body=answer("priority"))
    proxy, tel = make(tmp_path, rec)
    status, _, _ = run(call(proxy, "POST", URL, chat(service_tier="priority"), headers=hdr("tok-boss")))
    assert status == 200 and json.loads(rec.bodies[0])["service_tier"] == "priority"
    assert "x-deepinfra-service-tier" not in rec.requests[0].headers
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"]) == ("priority", "priority")
    assert r["cost_usd"] is None                                        # no priority price: unknown, never guessed


def test_priority_is_priced_when_the_config_has_its_price(tmp_path):
    prices = PRICES + [{"upstream": "deepinfra", "model": V41, "tier": "priority", "from": "2026-12-12",
                        "input": 0.147, "cached": 0.0045, "output": 0.441}]
    proxy, tel = make(tmp_path, Recorder(body=answer("priority")), prices)
    run(call(proxy, "POST", URL, chat(service_tier="priority"), headers=hdr("tok-boss")))
    assert rows(tel)[0]["cost_usd"] == pytest.approx(0.6 * 0.147 + 0.4 * 0.0045 + 0.5 * 0.441)


def test_without_client_tokens_only_the_default_tier_passes(tmp_path):
    rec = Recorder(body=answer())
    proxy, _ = make(tmp_path, rec, clients=None)
    assert run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=JSON_ONLY))[0] == 403
    assert run(call(proxy, "POST", URL, chat(service_tier="priority"), headers=JSON_ONLY))[0] == 403
    assert rec.requests == []
    assert run(call(proxy, "POST", URL, chat(service_tier="default"), headers=JSON_ONLY))[0] == 200


JSON_ONLY = {"Content-Type": "application/json"}


@pytest.mark.parametrize("extra", [{}, {"service_tier": None}])
def test_a_request_without_a_tier_behaves_as_before(tmp_path, extra):
    rec = Recorder(body=answer())
    proxy, tel = make(tmp_path, rec)
    status, _, _ = run(call(proxy, "POST", URL, chat(**extra), headers=hdr("tok-oc")))
    assert status == 200
    assert rec.requests[0].headers["x-deepinfra-service-tier"] == "default"   # the configured header, as today
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"]) == (None, None)
    assert r["cost_usd"] == pytest.approx(DEFAULT_COST)


def test_default_in_the_body_is_allowed_and_passed_unchanged(tmp_path):
    rec = Recorder(body=answer("default"))
    proxy, tel = make(tmp_path, rec)
    assert run(call(proxy, "POST", URL, chat(service_tier="default"), headers=hdr("tok-oc")))[0] == 200
    assert json.loads(rec.bodies[0])["service_tier"] == "default"
    assert rows(tel)[0]["cost_usd"] == pytest.approx(DEFAULT_COST)


def test_streamed_flex_is_booked_from_the_last_events(tmp_path):
    body = sse({"model": V41, "service_tier": "flex", "choices": [{"delta": {"role": "assistant"}}]},
               {"choices": [{"delta": {"content": "hi"}}]},
               {"choices": [], "usage": USAGE, "service_tier": "flex"})
    rec = Recorder(body=body, ctype="text/event-stream")
    proxy, tel = make(tmp_path, rec)
    status, _, payload = run(call(proxy, "POST", URL, chat(service_tier="flex", stream=True), headers=hdr("tok-orchestrator")))
    assert status == 200 and payload == body                            # relayed byte for byte
    [r] = rows(tel)
    assert (r["stream"], r["tier_requested"], r["tier"]) == (1, "flex", "flex")
    assert r["cost_usd"] == pytest.approx(FLEX_COST)


def test_streamed_answer_in_default_for_a_flex_request(tmp_path, caplog):
    body = sse({"model": V41, "choices": [{"delta": {"content": "hi"}}]},
               {"choices": [], "usage": USAGE, "service_tier": "default"})
    proxy, tel = make(tmp_path, Recorder(body=body, ctype="text/event-stream"))
    with caplog.at_level(logging.WARNING, logger="llm_proxy"):
        run(call(proxy, "POST", URL, chat(service_tier="flex", stream=True), headers=hdr("tok-orchestrator")))
    [r] = rows(tel)
    assert (r["tier_requested"], r["tier"]) == ("flex", "default")
    assert r["cost_usd"] == pytest.approx(DEFAULT_COST)
    assert any("asked for service_tier" in m for m in caplog.messages)


def test_an_error_answer_to_a_flex_request_does_not_warn(tmp_path, caplog):
    rec = Recorder(status=429, body=b'{"error": {"message": "no capacity"}}')
    proxy, tel = make(tmp_path, rec)
    with caplog.at_level(logging.WARNING, logger="llm_proxy"):
        assert run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))[0] == 429
    assert not [m for m in caplog.messages if "asked for service_tier" in m]
    assert rows(tel)[0]["status"] == 429


def test_the_tier_check_follows_the_clients_token_not_the_body(tmp_path):
    rec = Recorder(body=answer("flex"))
    proxy, _ = make(tmp_path, rec)
    assert run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))[0] == 200
    assert run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-oc")))[0] == 403
    assert len(rec.requests) == 1


# --- configuration ---------------------------------------------------------------

def write_cfg(tmp_path, clients):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [], "clients": clients}))
    return str(cfg)


def test_clients_default_to_the_default_tier_only(tmp_path):
    cfg = write_cfg(tmp_path, {"a": {"token_sha256": sha("a"), "upstreams": ["deepinfra"]},
                               "b": {"token_sha256": sha("b"), "upstreams": ["deepinfra"],
                                     "service_tiers": ["default", "flex", "flex"]}})
    clients = load_clients(cfg, ["deepinfra"])
    assert clients["a"].service_tiers == ["default"]
    assert clients["b"].service_tiers == ["default", "flex"]


@pytest.mark.parametrize("tiers", [[], "flex", None, ["Flex"], [5], ["flex "], [""], {"flex": 1}])
def test_bad_service_tiers_fail_at_load(tmp_path, tiers):
    cfg = write_cfg(tmp_path, {"a": {"token_sha256": sha("a"), "upstreams": ["deepinfra"], "service_tiers": tiers}})
    with pytest.raises(ConfigError):
        load_clients(cfg, ["deepinfra"])


@pytest.mark.parametrize("tier", ["Flex", "", 5, "fl ex"])
def test_bad_price_tier_fails_at_load(tmp_path, tier):
    price = {"upstream": "deepinfra", "model": V41, "from": "2026-12-12", "input": 1, "output": 1, "tier": tier}
    with pytest.raises(TelemetryConfigError):
        Telemetry.from_config({"db": str(tmp_path / "t.db"), "prices": [price]})


def test_a_database_from_before_0_5_0_gets_the_tier_columns(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, upstream TEXT NOT NULL, "
                "route TEXT NOT NULL, model TEXT, status INTEGER, stream INTEGER NOT NULL DEFAULT 0, "
                "input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER, ttft_ms INTEGER, "
                "duration_ms INTEGER, tok_s REAL, cost_usd REAL, ref_cost_usd REAL, results INTEGER, "
                "resp_bytes INTEGER, audio_seconds REAL, client TEXT)")
    con.commit()
    con.close()
    tel = Telemetry.from_config({"db": str(db), "prices": PRICES})
    proxy = LLMProxy(upstreams(), client=httpx.AsyncClient(transport=httpx.MockTransport(Recorder(body=answer("flex")).handler)),
                     telemetry=tel, clients=CLIENTS)
    run(call(proxy, "POST", URL, chat(service_tier="flex"), headers=hdr("tok-orchestrator")))
    assert rows(tel)[0]["tier"] == "flex"
