"""Model aliases: an extra id that names a provider pin (OpenRouter provider routing)."""
import json

import pytest
from test_llm_proxy import Recorder, app_with, call, run

from llm_proxy.app import ConfigError, load_config

ALIASES = {"z-ai/glm-5.3-flash@relace": {"model": "z-ai/glm-5.3-flash",
                                         "body": {"provider": {"order": ["relace"], "allow_fallbacks": False}}}}


def test_alias_is_rewritten_and_pinned():
    rec = Recorder()
    app = app_with(rec, deepinfra={"aliases": ALIASES})
    body = json.dumps({"model": "z-ai/glm-5.3-flash@relace", "messages": [], "provider": {"order": ["x"]}})
    status, _, _ = run(call(app, "POST", "/deepinfra/v1/openai/chat/completions", body.encode()))
    assert status == 200
    sent = json.loads(rec.bodies[0])
    assert sent["model"] == "z-ai/glm-5.3-flash"
    assert sent["provider"] == {"order": ["relace"], "allow_fallbacks": False}   # the alias wins
    assert sent["messages"] == []
    assert int(rec.requests[0].headers["content-length"]) == len(rec.bodies[0])


def test_alias_listed_and_real_id_still_needs_its_own_entry():
    rec = Recorder()
    app = app_with(rec, deepinfra={"aliases": ALIASES})
    status, _, payload = run(call(app, "GET", "/deepinfra/v1/openai/models"))
    assert "z-ai/glm-5.3-flash@relace" in [m["id"] for m in json.loads(payload)["data"]]
    real = json.dumps({"model": "z-ai/glm-5.3-flash", "messages": []}).encode()
    assert run(call(app, "POST", "/deepinfra/v1/openai/chat/completions", real))[0] == 403


def test_upstream_with_only_aliases_checks_models():
    rec = Recorder()
    app = app_with(rec, deepinfra={"models": [], "aliases": ALIASES})
    other = json.dumps({"model": "expensive/x", "messages": []}).encode()
    assert run(call(app, "POST", "/deepinfra/v1/openai/chat/completions", other))[0] == 403


@pytest.mark.parametrize("aliases", [
    {"a": {"body": {}}},
    {"a": {"model": "m", "body": {"model": "other"}}},
    {"a": {"model": "m", "body": []}},
    ["a"],
])
def test_bad_aliases(tmp_path, aliases):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"keys_dir": str(tmp_path), "upstreams": [
        {"name": "or", "prefix": "/or", "base_url": "https://or.example", "aliases": aliases}]}))
    with pytest.raises(ConfigError):
        load_config(str(cfg))
