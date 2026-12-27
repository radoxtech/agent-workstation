"""Model aliases on OpenRouter; the 'models' fallback field is refused."""
import hashlib
import json

import httpx

from llm_proxy.app import Client, LLMProxy, Upstream
from test_llm_proxy import Recorder, call, run

JSON = {"Content-Type": "application/json"}
ALIASES = {
    "google/gemini-4-neon@google": {"model": "google/gemini-4-neon",
                                    "body": {"provider": {"order": ["google-ai-studio"], "allow_fallbacks": False}}},
    "openai/gpt-6.3-astra@openai": {"model": "openai/gpt-6.3-astra",
                                    "body": {"provider": {"order": ["openai"], "allow_fallbacks": False}}},
}
ANSWER = json.dumps({"choices": [{"message": {"content": "ok"}}],
                     "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}}).encode()


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def proxy(rec):
    up = Upstream(name="openrouter", prefix="/openrouter/api/v1", base_url="https://or.example/api/v1", key="sk-or",
                  routes=["chat/completions", "models"], aliases=ALIASES, pin_models=["z-ai/glm-5.3-flash"])
    clients = {"orchestrator": Client("orchestrator", sha("tok-orchestrator"), ["openrouter"])}
    return LLMProxy([up], client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)), clients=clients)


def chat(**body):
    return json.dumps({"messages": [], **body}).encode()


def post(app, body):
    return run(call(app, "POST", "/openrouter/api/v1/chat/completions", body,
                    headers={**JSON, "Authorization": "Bearer tok-orchestrator"}))


def test_gemini_judge_goes_to_openrouter_pinned_without_fallback():
    rec = Recorder(body=ANSWER)
    status, _, _ = post(proxy(rec), chat(model="google/gemini-4-neon@google",
                                          provider={"order": ["evil"], "allow_fallbacks": True}))
    sent = json.loads(rec.bodies[0])
    assert status == 200
    assert sent["model"] == "google/gemini-4-neon"
    assert sent["provider"] == {"order": ["google-ai-studio"], "allow_fallbacks": False}
    assert rec.requests[0].headers["authorization"] == "Bearer sk-or"


def test_reasoning_effort_and_reasoning_pass_unchanged():
    rec = Recorder(body=ANSWER)
    post(proxy(rec), chat(model="openai/gpt-6.3-astra@openai", reasoning_effort="high",
                          reasoning={"effort": "high"}, usage={"include": True}))
    sent = json.loads(rec.bodies[0])
    assert sent["model"] == "openai/gpt-6.3-astra"
    assert sent["reasoning_effort"] == "high" and sent["reasoning"] == {"effort": "high"}
    assert sent["usage"] == {"include": True}


def test_usage_cost_reaches_the_client():
    status, _, payload = post(proxy(Recorder(body=ANSWER)), chat(model="google/gemini-4-neon@google"))
    assert status == 200 and json.loads(payload)["usage"]["cost"] == 0.0001


def test_models_outside_the_list_are_still_403():
    rec = Recorder(body=ANSWER)
    for model in ("google/gemini-4-neon", "openai/gpt-6.3-astra", "google/gemini-4-neon@vertex",
                  "anthropic/claude-x@anthropic"):
        assert post(proxy(rec), chat(model=model))[0] == 403
    assert rec.requests == []


def test_models_fallback_field_is_refused_even_with_an_allowed_model():
    rec = Recorder(body=ANSWER)
    for extra in (["anthropic/claude-x"], [], None):
        status, _, payload = post(proxy(rec), chat(model="google/gemini-4-neon@google", models=extra))
        assert status == 403 and b"models" in payload
    assert rec.requests == []
