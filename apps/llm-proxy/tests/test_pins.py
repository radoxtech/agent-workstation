"""any OpenRouter host for an allowed model ("<model>@<host tag>")."""
import json

import pytest

from test_llm_proxy import Recorder, app_with, call, run

OR = {"openrouter": {}}
JSON = {"Content-Type": "application/json"}


def openrouter_app(rec, **kw):
    from llm_proxy.app import Upstream, LLMProxy
    import httpx
    from test_llm_proxy import upstreams
    up = Upstream(name="openrouter", prefix="/openrouter/api/v1", base_url="https://or.example/api/v1", key="sk-or",
                  routes=["chat/completions", "models"],
                  aliases={"z-ai/glm-5.3@wafer": {"model": "z-ai/glm-5.3", "body": {"provider": {"order": ["wafer/us"],
                                                                                              "allow_fallbacks": False}}}},
                  pin_models=["z-ai/glm-5.3-flash", "qwen/qwen3.8-flash"], **kw)
    return LLMProxy(upstreams() + [up], client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)))


def chat(model):
    return json.dumps({"model": model, "messages": [], "provider": {"order": ["evil"], "allow_fallbacks": True}}).encode()


@pytest.mark.parametrize("tag", ["wafer/nvfp4", "alibaba", "alibaba/us-east-1", "deepinfra/fp8"])
def test_any_host_of_an_allowed_model_is_pinned_without_fallback(tag):
    rec = Recorder()
    status, _, _ = run(call(openrouter_app(rec), "POST", "/openrouter/api/v1/chat/completions",
                            chat(f"z-ai/glm-5.3-flash@{tag}"), JSON))
    assert status == 200
    body = json.loads(rec.bodies[0])
    assert body["model"] == "z-ai/glm-5.3-flash"
    assert body["provider"] == {"order": [tag], "allow_fallbacks": False}       # the client's routing never wins


@pytest.mark.parametrize("model", ["z-ai/glm-5.3-flash", "openai/gpt-6-sol@openai", "z-ai/glm-5.3-flash@Bad Tag",
                                   "z-ai/glm-5.3-flash@a/b/c", "z-ai/glm-5.3-flash@", "x@y@wafer"])
def test_other_models_and_bad_tags_are_refused(model):
    rec = Recorder()
    status, _, _ = run(call(openrouter_app(rec), "POST", "/openrouter/api/v1/chat/completions", chat(model), JSON))
    assert status == 403 and rec.requests == []


def test_a_configured_alias_keeps_its_own_host():
    rec = Recorder()
    run(call(openrouter_app(rec), "POST", "/openrouter/api/v1/chat/completions", chat("z-ai/glm-5.3@wafer"), JSON))
    assert json.loads(rec.bodies[0])["provider"]["order"] == ["wafer/us"]


def test_load_config_reads_pin_models(tmp_path):
    from llm_proxy.app import load_config
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "openrouter", "prefix": "/openrouter/api/v1",
                                              "base_url": "https://openrouter.ai/api/v1", "routes": ["chat/completions"],
                                              "pin_models": ["qwen/qwen3.8-flash"]}]}))
    _, ups = load_config(str(cfg))
    assert ups[0].pin_models == ["qwen/qwen3.8-flash"] and ups[0].pinned("qwen/qwen3.8-flash@alibaba")
