"""client tokens, the local upstream over a Unix socket, include_usage, client telemetry."""
import hashlib
import json
import sqlite3

import httpx
import pytest

from llm_proxy.app import Client, ConfigError, LLMProxy, Upstream, load_clients, load_config
from llm_proxy.telemetry import Telemetry

from test_llm_proxy import Recorder, call, run, upstreams


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


CLIENTS = {
    "opencode": Client("opencode", sha("tok-opencode"), ["deepinfra", "gpu", "local"]),
    "ci": Client("ci", sha("tok-ci"), ["local"]),
}


def local_up(**kw):
    return Upstream(name="local", prefix="/local", base_url="http://local", uds="/tmp/llama-swap.sock",
                    keyless=True, routes=["v1/chat/completions", "v1/models", "v1/audio/transcriptions", "health"],
                    stream_body=True, include_usage=True, **kw)


def app(rec, telemetry=None, clients=CLIENTS):
    return LLMProxy(upstreams() + [local_up()], client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)),
                    telemetry=telemetry, clients=clients)


CHAT = json.dumps({"model": "deepseek-ai/DeepSeek-V4-Flash", "messages": []}).encode()
JSON = {"Content-Type": "application/json"}


def test_no_token_is_refused():
    rec = Recorder()
    assert run(call(app(rec), "POST", "/deepinfra/v1/openai/chat/completions", CHAT, headers=JSON))[0] == 401
    assert run(call(app(rec), "GET", "/local/v1/models"))[0] == 401
    assert rec.requests == []


def test_wrong_token_is_refused():
    rec = Recorder()
    status, _, body = run(call(app(rec), "GET", "/local/v1/models", headers={"Authorization": "Bearer nope"}))
    assert status == 401 and b"client token" in body and rec.requests == []


def test_upstream_outside_the_clients_list_is_403():
    rec = Recorder()
    status, _, body = run(call(app(rec), "POST", "/deepinfra/v1/openai/chat/completions", CHAT,
                               headers={**JSON, "Authorization": "Bearer tok-ci"}))
    assert status == 403 and b"may not use deepinfra" in body and rec.requests == []


def test_valid_token_goes_through_and_is_replaced_by_the_key():
    rec = Recorder()
    status, _, _ = run(call(app(rec), "POST", "/deepinfra/v1/openai/chat/completions", CHAT,
                            headers={**JSON, "Authorization": "Bearer tok-opencode"}))
    assert status == 200 and rec.requests[0].headers["authorization"] == "Bearer sk-di"


def test_local_upstream_sends_no_authorization_and_reaches_the_socket_url():
    rec = Recorder()
    status, _, _ = run(call(app(rec), "GET", "/local/health", headers={"Authorization": "Bearer tok-ci"}))
    assert status == 200
    req = rec.requests[0]
    assert str(req.url) == "http://local/health" and "authorization" not in req.headers


def test_local_audio_is_streamed_not_parsed():
    rec = Recorder(body=b'{"text": "hi", "duration": 3.0}')
    chunks = [b"--b\r\n" + b"a" * 100_000 for _ in range(20)]
    status, _, _ = run(call(app(rec), "POST", "/local/v1/audio/transcriptions", chunks=chunks,
                            headers={"Content-Type": "multipart/form-data; boundary=b",
                                     "Authorization": "Bearer tok-ci"}))
    assert status == 200 and len(rec.bodies[0]) == sum(len(c) for c in chunks)


def test_include_usage_is_added_to_streamed_local_chat():
    rec = Recorder(body=b"data: [DONE]\n\n", ctype="text/event-stream")
    body = json.dumps({"model": "qwen-small", "stream": True, "messages": []}).encode()
    run(call(app(rec), "POST", "/local/v1/chat/completions", body,
             headers={**JSON, "Authorization": "Bearer tok-ci"}))
    sent = json.loads(rec.bodies[0])
    assert sent["stream_options"] == {"include_usage": True} and sent["model"] == "qwen-small"


def test_include_usage_leaves_unstreamed_requests_alone():
    rec = Recorder()
    body = json.dumps({"model": "qwen-small", "messages": []}).encode()
    run(call(app(rec), "POST", "/local/v1/chat/completions", body, headers={**JSON, "Authorization": "Bearer tok-ci"}))
    assert rec.bodies[0] == body


def test_without_clients_everything_works_as_before():
    rec = Recorder()
    assert run(call(app(rec, clients=None), "POST", "/deepinfra/v1/openai/chat/completions", CHAT,
                    headers=JSON))[0] == 200


def test_telemetry_records_the_client_and_reports_per_client(tmp_path):
    tel = Telemetry(db=str(tmp_path / "t.db"), local_upstreams=["gpu", "local"])
    usage = b'{"model": "m", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}'
    rec = Recorder(body=usage)
    for token in ("tok-opencode", "tok-ci"):
        run(call(app(rec, telemetry=tel), "POST", "/local/v1/chat/completions",
                 json.dumps({"model": "m", "messages": []}).encode(),
                 headers={**JSON, "Authorization": f"Bearer {token}"}))
    with sqlite3.connect(tmp_path / "t.db") as con:
        rows = con.execute("SELECT client, upstream, input_tokens, cost_usd FROM requests ORDER BY id").fetchall()
    assert rows == [("opencode", "local", 10, 0.0), ("ci", "local", 10, 0.0)]
    summary = tel.summary("2000-01-01", "2100-01-01")
    assert {(c["client"], c["upstream"], c["output_tokens"]) for c in summary["clients"]} == {
        ("opencode", "local", 5), ("ci", "local", 5)}


def test_old_database_gets_the_client_column(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, upstream TEXT NOT NULL, "
                    "route TEXT NOT NULL, model TEXT, status INTEGER, stream INTEGER NOT NULL DEFAULT 0, "
                    "input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER, ttft_ms INTEGER, "
                    "duration_ms INTEGER, tok_s REAL, cost_usd REAL, ref_cost_usd REAL, results INTEGER, "
                    "resp_bytes INTEGER, audio_seconds REAL)")
    Telemetry(db=str(db))
    with sqlite3.connect(db) as con:
        assert "client" in {r[1] for r in con.execute("PRAGMA table_info(requests)")}


def test_config_with_a_unix_upstream_and_clients(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({
        "socket": "/tmp/s.sock", "keys_dir": str(tmp_path),
        "upstreams": [{"name": "local", "prefix": "/local",
                       "base_url": "unix:/var/lib/agent-workstation/sockets/llama-swap/llama-swap.sock",
                       "routes": ["health"], "stream_body": True, "include_usage": True}],
        "clients": {"ci": {"token_sha256": sha("x"), "upstreams": ["local"]}}}))
    _, ups = load_config(str(cfg))
    up = ups[0]
    assert (up.uds, up.base_url, up.keyless, up.include_usage) == (
        "/var/lib/agent-workstation/sockets/llama-swap/llama-swap.sock", "http://local", True, True)
    assert load_clients(str(cfg), ["local"])["ci"].upstreams == ["local"]


@pytest.mark.parametrize("clients,error", [
    ({"a": {"token_sha256": "short", "upstreams": []}}, "64 hex"),
    ({"a": {"token_sha256": sha("x"), "upstreams": ["nope"]}}, "unknown upstreams"),
])
def test_bad_clients_are_refused(tmp_path, clients, error):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"clients": clients}))
    with pytest.raises(ConfigError, match=error):
        load_clients(str(cfg), ["local"])


def test_relative_unix_path_is_refused(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "l", "prefix": "/l", "base_url": "unix:rel.sock"}]}))
    with pytest.raises(ConfigError, match="absolute"):
        load_config(str(cfg))


def test_real_unix_transport_is_used(tmp_path):
    proxy = LLMProxy([local_up()])
    assert proxy._client_for(proxy.upstreams[0]) is not proxy.client


def test_end_to_end_over_a_real_unix_socket(tmp_path):
    import asyncio

    import tempfile

    sock = tempfile.mktemp(prefix="lp-", suffix=".sock", dir="/tmp")    # AF_UNIX paths are short
    seen = []

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head.split(b"\r\n")[0])
        body = b'{"status": "ok"}'
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: "
                     + str(len(body)).encode() + b"\r\nconnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    async def scenario():
        server = await asyncio.start_unix_server(handle, path=sock)
        proxy = LLMProxy([Upstream(name="local", prefix="/local", base_url="http://local", uds=sock, keyless=True,
                                   routes=["health"])], clients=CLIENTS)
        async with server:
            result = await call(proxy, "GET", "/local/health", headers={"Authorization": "Bearer tok-ci"})
        for c in proxy._uds_clients.values():
            await c.aclose()
        return result

    status, _, body = asyncio.run(scenario())
    assert status == 200 and json.loads(body) == {"status": "ok"} and seen == [b"GET /health HTTP/1.1"]
