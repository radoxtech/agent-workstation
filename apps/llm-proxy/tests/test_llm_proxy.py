import asyncio
import json

import httpx
import pytest

from llm_proxy.app import ConfigError, LLMProxy, Upstream, load_config

MODELS = ["deepseek-ai/DeepSeek-V4.1-Flash-1017", "deepseek-ai/DeepSeek-V4-Flash"]


def upstreams(**over):
    ups = [
        Upstream(name="deepinfra", prefix="/deepinfra/v1/openai", base_url="https://di.example/v1/openai",
                 key="sk-di", models=MODELS, routes=["chat/completions", "models"],
                 headers={"x-deepinfra-service-tier": "default"}, max_body=1000),
        Upstream(name="gpu", prefix="/gpu/v1", base_url="http://100.64.0.10:8180/v1",
                 key="gm-key", routes=["*"], stream_body=True),
        Upstream(name="deepseek", prefix="/deepseek", base_url="https://api.ds.example",
                 key="sk-ds", routes=["chat/completions", "user/balance"]),
    ]
    for up in ups:
        for k, v in over.get(up.name, {}).items():
            setattr(up, k, v)
    return ups


class Recorder:
    def __init__(self, status=200, body=b'{"ok": true}', ctype="application/json"):
        self.requests, self.bodies = [], []
        self.status, self.body, self.ctype = status, body, ctype

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        return httpx.Response(self.status, stream=httpx.ByteStream(self.body), headers={"content-type": self.ctype})


def app_with(rec, **over):
    return LLMProxy(upstreams(**over), client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)))


async def call(app, method, path, body=b"", headers=None, chunks=None, query=b""):
    sent = []
    if chunks is None:
        messages = [{"type": "http.request", "body": body, "more_body": False}]
    else:
        messages = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    await app({"type": "http", "method": method, "path": path, "headers": hdrs, "query_string": query}, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def run(coro):
    return asyncio.run(coro)


def test_deepinfra_allowed_model_with_key_and_tier():
    rec = Recorder()
    body = json.dumps({"model": MODELS[0], "messages": []}).encode()
    status, _, payload = run(call(app_with(rec), "POST", "/deepinfra/v1/openai/chat/completions", body,
                                  headers={"Authorization": "Bearer client-junk", "Content-Type": "application/json"}))
    assert status == 200 and json.loads(payload) == {"ok": True}
    req = rec.requests[0]
    assert str(req.url) == "https://di.example/v1/openai/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-di"
    assert req.headers["x-deepinfra-service-tier"] == "default"


def test_deepinfra_refuses_other_models_and_routes():
    rec = Recorder()
    body = json.dumps({"model": "expensive/Model-405B"}).encode()
    assert run(call(app_with(rec), "POST", "/deepinfra/v1/openai/chat/completions", body))[0] == 403
    assert run(call(app_with(rec), "POST", "/deepinfra/v1/openai/embeddings", b"{}"))[0] == 404
    assert rec.requests == []


def test_deepinfra_model_list_is_local():
    rec = Recorder()
    status, _, payload = run(call(app_with(rec), "GET", "/deepinfra/v1/openai/models"))
    assert status == 200 and [m["id"] for m in json.loads(payload)["data"]] == MODELS
    assert rec.requests == []


def test_deepinfra_body_limit():
    rec = Recorder()
    body = json.dumps({"model": MODELS[0], "x": "y" * 2000}).encode()
    assert run(call(app_with(rec), "POST", "/deepinfra/v1/openai/chat/completions", body))[0] == 413


def test_gpu_streams_large_uploads_with_its_key():
    rec = Recorder(body=b'{"text": "hello"}')
    chunks = [b"--b\r\n" + b"a" * 1_000_000 for _ in range(30)]  # 30 MB, no limit on this route
    status, _, payload = run(call(app_with(rec), "POST", "/gpu/v1/audio/transcriptions",
                                  chunks=chunks, headers={"Content-Type": "multipart/form-data; boundary=b"}))
    assert status == 200 and b"hello" in payload
    req = rec.requests[0]
    assert str(req.url) == "http://100.64.0.10:8180/v1/audio/transcriptions"
    assert req.headers["authorization"] == "Bearer gm-key"
    assert req.headers["content-type"].startswith("multipart/form-data")
    assert len(rec.bodies[0]) == sum(len(c) for c in chunks)


def test_gpu_get_with_query():
    rec = Recorder()
    run(call(app_with(rec), "GET", "/gpu/v1/models", query=b"a=1"))
    assert str(rec.requests[0].url) == "http://100.64.0.10:8180/v1/models?a=1"


def test_deepseek_only_listed_paths():
    rec = Recorder()
    assert run(call(app_with(rec), "POST", "/deepseek/chat/completions", b"{}"))[0] == 200
    assert rec.requests[0].headers["authorization"] == "Bearer sk-ds"
    assert run(call(app_with(rec), "POST", "/deepseek/beta/files", b"{}"))[0] == 404
    assert len(rec.requests) == 1


def test_missing_key_answers_503():
    rec = Recorder()
    status, _, payload = run(call(app_with(rec, deepseek={"key": ""}), "POST", "/deepseek/chat/completions", b"{}"))
    assert status == 503 and b"not configured" in payload and rec.requests == []


@pytest.mark.parametrize("path", ["/", "/other/x", "/gpu/v1/../../etc", "/gpu/v1/a/%2e%2e", "/deepinfra"])
def test_unknown_and_traversal_paths(path):
    rec = Recorder()
    assert run(call(app_with(rec), "GET", path))[0] == 404
    assert rec.requests == []


def test_methods():
    rec = Recorder()
    assert run(call(app_with(rec), "DELETE", "/gpu/v1/models"))[0] == 405


def test_streaming_response_passthrough():
    sse = b'data: {"x":1}\n\ndata: [DONE]\n\n'
    rec = Recorder(body=sse, ctype="text/event-stream")
    body = json.dumps({"model": MODELS[1], "stream": True}).encode()
    status, headers, payload = run(call(app_with(rec), "POST", "/deepinfra/v1/openai/chat/completions", body,
                                        headers={"Accept": "text/event-stream"}))
    assert status == 200 and payload == sse and headers[b"content-type"] == b"text/event-stream"


def test_load_config(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "DEEPINFRA_API_KEY").write_text("sk-1\n")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"socket": "/run/x.sock", "keys_dir": str(keys), "upstreams": [
        {"name": "deepinfra", "prefix": "/deepinfra/v1/openai", "base_url": "https://api.deepinfra.com/v1/openai",
         "key": "DEEPINFRA_API_KEY", "models": ["a"], "routes": ["chat/completions", "models"]},
        {"name": "gpu", "prefix": "/gpu/v1", "base_url": "http://100.64.0.10:8180/v1", "key": "GPU_API_KEY",
         "stream_body": True},
    ]}))
    sock, ups = load_config(str(cfg))
    assert sock == "/run/x.sock"
    assert ups[0].key == "sk-1" and ups[1].key == ""  # missing key: upstream disabled, not a crash


@pytest.mark.parametrize("url", ["http://api.deepinfra.com", "http://192.168.0.5:8180", "ftp://x"])
def test_plain_http_only_inside_tailnet(tmp_path, url):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "x", "prefix": "/x", "base_url": url}]}))
    with pytest.raises(ConfigError):
        load_config(str(cfg))


def test_authorization_cannot_be_configured(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "x", "prefix": "/x", "base_url": "https://x.example",
                                              "headers": {"Authorization": "Bearer other"}}]}))
    with pytest.raises(ConfigError):
        load_config(str(cfg))


def test_upstream_is_asked_for_uncompressed_bodies():
    # The body is relayed as-is and content-encoding is not passed on, so a
    # gzip answer would reach the client as unreadable bytes.
    rec = Recorder()
    status, _, _ = run(call(app_with(rec), "GET", "/deepseek/user/balance",
                            headers={"Accept-Encoding": "gzip, br"}))
    assert status == 200
    assert rec.requests[0].headers["accept-encoding"] == "identity"
