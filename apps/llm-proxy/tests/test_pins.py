"""any OpenRouter host for an allowed model ("<model>@<host tag>")."""
import json

import pytest

from llm_proxy.app import ConfigError, load_clients, load_config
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


def post(rec, body):
    return run(call(openrouter_app(rec), "POST", "/openrouter/api/v1/chat/completions", body, JSON))


def test_client_keeps_its_privacy_settings_on_a_pinned_model():
    rec = Recorder()
    body = json.loads(chat("z-ai/glm-5.3-flash@wafer"))
    body["provider"] = {"data_collection": "deny", "zdr": True, "only": ["evil"], "sort": "price"}
    assert post(rec, json.dumps(body).encode())[0] == 200
    assert json.loads(rec.bodies[0])["provider"] == {"data_collection": "deny", "zdr": True, "order": ["wafer"],
                                                     "allow_fallbacks": False}


@pytest.mark.parametrize("extra", [
    {"preset": "x"}, {"plugins": [{"id": "web"}]}, {"web_search_options": {}},
    {"tools": [{"type": "openrouter:image_generation", "parameters": {"model": "other/model"}}]},
    {"tools": {"type": "function"}}, {"tools": [{"type": None}]}, {"tools": [{"type": "web_search_20250305"}]},
    {"tools": [{"type": "code_execution_20250825"}]}, {"tools": [{"type": "mcp_toolset", "mcp_server_name": "x"}]},
    {"tools": [{"type": "x_bash_20250124"}]}, {"mcp_servers": [{"type": "url", "url": "https://mcp.example"}]},
])
def test_what_the_provider_runs_itself_is_refused(extra):
    rec = Recorder()
    body = {**json.loads(chat("z-ai/glm-5.3-flash@wafer")), **extra}
    assert post(rec, json.dumps(body).encode())[0] == 403
    assert rec.requests == []


@pytest.mark.parametrize("tool", [
    {"type": "function", "function": {"name": "f"}}, {"name": "f", "input_schema": {}}, {"type": "custom", "name": "f"},
    {"type": "bash_20250124", "name": "bash"}, {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
])
def test_tools_the_client_runs_pass(tool):
    rec = Recorder()
    body = {**json.loads(chat("z-ai/glm-5.3-flash@wafer")), "tools": [tool], "mcp_servers": []}
    assert post(rec, json.dumps(body).encode())[0] == 200


def test_a_key_given_twice_is_refused():
    rec = Recorder()
    raw = b'{"model": "openai/expensive", "model": "z-ai/glm-5.3-flash@wafer", "messages": []}'
    assert post(rec, raw)[0] == 400 and rec.requests == []


def test_refusal_names_the_pinned_form():
    answer = post(Recorder(), chat("z-ai/glm-5.3-flash"))
    assert answer[0] == 403 and "z-ai/glm-5.3-flash@<host>" in str(answer)


@pytest.mark.parametrize("key", ["routes", "models", "pin_models"])
def test_an_empty_list_is_a_config_error(tmp_path, key):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "a", "prefix": "/a", "base_url": "https://a.example", key: []}]}))
    with pytest.raises(ConfigError, match="is empty"):
        load_config(str(cfg))


def test_clients_null_does_not_open_the_proxy(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"clients": None}))
    with pytest.raises(ConfigError):
        load_clients(str(cfg), [])


def test_server_tools_must_be_a_boolean(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [{"name": "a", "prefix": "/a", "base_url": "https://a.example",
                                              "server_tools": "false"}]}))
    with pytest.raises(ConfigError, match="true or false"):
        load_config(str(cfg))
