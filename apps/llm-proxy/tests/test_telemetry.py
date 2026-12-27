"""Telemetry tests: mocked upstreams (httpx.MockTransport), a DB in tmp_path.
No network, no paid model calls, nothing written outside pytest's tmp dir."""
import json
import sqlite3
from datetime import datetime

import httpx
import pytest
from test_llm_proxy import MODELS, Recorder, call, run, upstreams

from llm_proxy.app import LLMProxy, load_telemetry
from llm_proxy.telemetry import (
    Record,
    Telemetry,
    TelemetryConfigError,
    UsageWatcher,
    stats_main,
)

V4 = MODELS[1]
PRICES = [
    {"upstream": "deepinfra", "model": V4, "from": "2026-01-01", "input": 0.10, "cached": 0.02, "output": 0.20},
    {"upstream": "deepinfra", "model": V4, "from": "2026-12-01", "input": 0.09, "cached": 0.01, "output": 0.18},
    {"upstream": "deepseek", "route": "v1/tools/search", "from": "2026-11-01", "per_request": 0.00075},
    {"upstream": "deepseek", "model": "deepseek-flash", "from": "2026-01-01", "input": 1.0, "cached": 0.1,
     "output": 2.0},
]


def clock_at(day):
    return lambda: datetime.fromisoformat(f"{day}T12:00:00+00:00")


def make_tel(tmp_path, day="2026-11-28"):
    tel = Telemetry.from_config({"db": str(tmp_path / "t.db"), "prices": PRICES, "local_upstreams": ["gpu"],
                                 "reference": {"upstream": "deepinfra", "model": V4}})
    tel.clock = clock_at(day)
    return tel


def ups():
    u = upstreams()
    for up in u:
        if up.name == "deepseek":
            up.routes = ["v1/tools/search", "v1/tools/fetch", "chat/completions"]
        if up.name == "gpu":
            up.prefix = "/gpu"          # as deployed: routes arrive as v1/...
    return u


def proxy(rec, tel):
    return LLMProxy(ups(), client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)), telemetry=tel)


def rows(tel):
    con = sqlite3.connect(tel.db)
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("SELECT * FROM requests ORDER BY id")]


def chat(model=V4, **extra):
    return json.dumps({"model": model, "messages": [], **extra}).encode()


USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 500_000,
         "prompt_tokens_details": {"cached_tokens": 400_000}}


def test_json_answer_tokens_and_cost(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(body=json.dumps({"model": V4, "choices": [], "usage": USAGE}).encode())
    status, _, _ = run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat()))
    assert status == 200
    [r] = rows(tel)
    assert (r["upstream"], r["route"], r["model"], r["status"], r["stream"]) == \
        ("deepinfra", "chat/completions", V4, 200, 0)
    assert (r["input_tokens"], r["cached_tokens"], r["output_tokens"]) == (1_000_000, 400_000, 500_000)
    # 600k uncached * 0.10 + 400k cached * 0.02 + 500k out * 0.20, per million
    assert r["cost_usd"] == pytest.approx(0.06 + 0.008 + 0.10)
    assert r["ts"].startswith("2026-11-28") and r["duration_ms"] >= 0 and r["tok_s"] > 0


def test_old_rows_keep_the_old_price(tmp_path):
    tel = make_tel(tmp_path, "2026-11-30")
    rec = Recorder(body=json.dumps({"choices": [], "usage": USAGE}).encode())
    run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat()))
    tel.clock = clock_at("2026-12-01")
    run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat()))
    old, new = rows(tel)
    assert old["cost_usd"] == pytest.approx(0.168)
    assert new["cost_usd"] == pytest.approx(0.6 * 0.09 + 0.4 * 0.01 + 0.5 * 0.18)


def test_deepseek_cache_hit_field(tmp_path):
    tel = make_tel(tmp_path)
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 60}
    rec = Recorder(body=json.dumps({"choices": [], "usage": usage}).encode())
    run(call(proxy(rec, tel), "POST", "/deepseek/chat/completions", chat("deepseek-flash")))
    [r] = rows(tel)
    assert r["model"] == "deepseek-flash"   # read from the request although this upstream has no allowlist
    assert r["cached_tokens"] == 60
    assert r["cost_usd"] == pytest.approx((40 * 1.0 + 60 * 0.1 + 10 * 2.0) / 1e6)


def test_unpriced_model_costs_unknown_not_zero(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(body=json.dumps({"choices": [], "usage": USAGE}).encode())
    run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat(MODELS[0])))
    assert rows(tel)[0]["cost_usd"] is None


def test_not_json_body_still_proxied(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder()
    assert run(call(proxy(rec, tel), "POST", "/deepseek/chat/completions", b"not json"))[0] == 200
    assert rows(tel)[0]["model"] is None


def sse(*events):
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"


def test_streamed_answer_usage_ttft_speed(tmp_path):
    tel = make_tel(tmp_path)
    body = sse({"model": V4, "choices": [{"delta": {"role": "assistant"}}]},
               {"choices": [{"delta": {"reasoning_content": "hm"}}]},
               {"choices": [{"delta": {"content": "hi"}}]},
               {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
    rec = Recorder(body=body, ctype="text/event-stream")
    status, _, payload = run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions",
                                  chat(stream=True)))
    assert status == 200 and payload == body       # relayed byte for byte
    [r] = rows(tel)
    assert r["stream"] == 1 and (r["input_tokens"], r["output_tokens"]) == (10, 2)
    assert r["ttft_ms"] is not None and r["tok_s"] is not None


def test_watcher_events_split_across_chunks_with_fake_clock():
    t = iter([1.0, 4.0])                            # first token at 1 s, end at 4 s
    w = UsageWatcher(stream=True, started=0.0, clock=lambda: next(t))
    raw = sse({"choices": [{"delta": {"content": "a"}}]},
              {"model": "m", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 30}})
    for i in range(0, len(raw), 7):
        w.feed(raw[i:i + 7])
    rec = Record(upstream="x", route="chat/completions")
    w.finish(rec)
    assert (rec.ttft_ms, rec.duration_ms, rec.output_tokens, rec.tok_s, rec.model) == (1000, 4000, 30, 10.0, "m")


def test_stream_without_usage_records_no_tokens(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(body=sse({"choices": [{"delta": {"content": "x"}}]}), ctype="text/event-stream")
    run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat(stream=True)))
    [r] = rows(tel)
    assert r["input_tokens"] is None and r["cost_usd"] is None and r["tok_s"] is None


def test_local_upstream_is_free_and_counts_savings(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(body=json.dumps({"model": "qwen3.6-35b-a3b", "choices": [], "usage": USAGE}).encode())
    run(call(proxy(rec, tel), "POST", "/gpu/v1/chat/completions", chat("qwen3.6-35b-a3b")))
    [r] = rows(tel)
    assert r["upstream"] == "gpu" and r["route"] == "v1/chat/completions"
    assert r["model"] == "qwen3.6-35b-a3b"   # model read from the answer
    assert r["cost_usd"] == 0.0 and r["ref_cost_usd"] == pytest.approx(0.168)


@pytest.mark.parametrize("day,answer,cost,results", [
    ("2026-11-28", {"results": [{"u": 1}, {"u": 2}, {"u": 3}]}, 0.00075, 3),   # DeepSeek's own shape
    ("2026-11-28", {"ok": False, "error": "x"}, 0.0, None),          # failed call: not billed
    ("2026-10-31", {"results": []}, None, 0),                        # before billing started: no price
])
def test_deepseek_search_calls(tmp_path, day, answer, cost, results):
    tel = make_tel(tmp_path, day)
    rec = Recorder(body=json.dumps(answer).encode())
    run(call(proxy(rec, tel), "POST", "/deepseek/v1/tools/search", b'{"query": "q"}'))
    [r] = rows(tel)
    assert r["route"] == "v1/tools/search" and r["results"] == results and r["resp_bytes"] > 0
    assert r["cost_usd"] == (pytest.approx(cost) if cost is not None else None)


def test_search_http_error_not_billed(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(status=429, body=b'{"error": "rate"}')
    run(call(proxy(rec, tel), "POST", "/deepseek/v1/tools/search", b"{}"))
    assert rows(tel)[0]["cost_usd"] == 0.0


def test_audio_length_and_report(tmp_path):
    tel = make_tel(tmp_path)
    for body in (b'{"text": "a", "duration": 90.5}', b'{"text": "b", "duration": 29.5}', b'{"text": "c"}'):
        run(call(proxy(Recorder(body=body), tel), "POST", "/gpu/v1/audio/transcriptions",
                 chunks=[b"--b\r\n", b"x"], headers={"Content-Type": "multipart/form-data; boundary=b"}))
    s = tel.summary("2026-11-28T00:00:00", "2026-11-29T00:00:00")
    [g] = s["groups"]
    assert g["audio_files"] == 3 and g["audio_seconds"] == pytest.approx(120.0)


def test_unreachable_upstream_is_recorded(tmp_path):
    tel = make_tel(tmp_path)

    def boom(request):
        raise httpx.ConnectError("down")

    app = LLMProxy(ups(), client=httpx.AsyncClient(transport=httpx.MockTransport(boom)), telemetry=tel)
    assert run(call(app, "POST", "/deepinfra/v1/openai/chat/completions", chat()))[0] == 502
    assert rows(tel)[0]["status"] == 502


def test_refused_and_local_answers_are_not_recorded(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder()
    run(call(proxy(rec, tel), "GET", "/deepinfra/v1/openai/models"))
    run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat("expensive/Model-405B")))
    assert rows(tel) == []


def test_a_broken_telemetry_never_breaks_the_answer(tmp_path, monkeypatch):
    tel = make_tel(tmp_path)

    def fail(rec):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(tel, "write", fail)
    rec = Recorder(body=b'{"usage": "not a dict"}')
    status, _, payload = run(call(proxy(rec, tel), "POST", "/deepinfra/v1/openai/chat/completions", chat()))
    assert status == 200 and payload == b'{"usage": "not a dict"}'


def test_telemetry_off_writes_nothing(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": []}))
    assert load_telemetry(str(cfg)) is None
    rec = Recorder()
    app = LLMProxy(ups(), client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)))
    assert run(call(app, "POST", "/deepinfra/v1/openai/chat/completions", chat()))[0] == 200
    assert list(tmp_path.iterdir()) == [cfg]


@pytest.mark.parametrize("raw", [
    {"db": "x", "prices": [{"upstream": "a", "model": "m", "from": "28.11.2026"}]},
    {"db": "x", "prices": [{"upstream": "a", "from": "2026-11-28"}]},
    {"db": "x", "prices": [{"model": "m", "from": "2026-11-28"}]},
    {"db": "x", "reference": {"upstream": "a"}},
])
def test_bad_telemetry_config(tmp_path, raw):
    raw["db"] = str(tmp_path / "t.db")
    with pytest.raises(TelemetryConfigError):
        Telemetry.from_config(raw)


def test_summary_and_stats_command(tmp_path, capsys):
    tel = make_tel(tmp_path)
    for model, usage in (("qwen", USAGE), ("qwen", USAGE)):
        body = json.dumps({"model": model, "choices": [], "usage": usage}).encode()
        run(call(proxy(Recorder(body=body), tel), "POST", "/gpu/v1/chat/completions", chat(model)))
    run(call(proxy(Recorder(body=json.dumps({"choices": [], "usage": USAGE}).encode()), tel),
             "POST", "/deepinfra/v1/openai/chat/completions", chat()))
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [], "telemetry": {"db": tel.db}}))
    assert stats_main(["--config", str(cfg), "--since", "2026-11-28T00:00:00",
                       "--until", "2026-11-29T00:00:00"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["requests"] == 3
    assert out["cost_usd"] == pytest.approx(0.168)
    assert out["local_savings_usd"] == pytest.approx(0.336)
    qwen = next(g for g in out["groups"] if g["model"] == "qwen")
    assert qwen["requests"] == 2 and qwen["output_tokens"] == 1_000_000 and qwen["avg_tok_s"] > 0


def test_stats_without_db(tmp_path, capsys):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"upstreams": [], "telemetry": {"db": str(tmp_path / "none.db")}}))
    assert stats_main(["--config", str(cfg)]) == 1
    assert not (tmp_path / "none.db").exists()


DS_PEAK = {"upstream": "deepseek", "model": "deepseek-flash", "from": "2026-11-01", "input": 0.15, "cached": 0.003,
           "output": 0.6, "peak": {"hours_utc": ["01:00-04:00", "06:00-10:00"], "weekdays": [1, 2, 3, 4, 5],
                                   "input": 0.3, "cached": 0.006, "output": 1.2}}


@pytest.mark.parametrize("ts,peak", [
    ("2026-11-30T02:30:00+00:00", True),     # Monday, in peak hours
    ("2026-11-30T04:00:00+00:00", False),    # Monday, peak ended at 04:00
    ("2026-11-30T09:59:00+00:00", True),
    ("2026-11-28T02:30:00+00:00", False),    # Saturday
    ("2026-11-30T03:30:00+02:00", True),     # = 01:30 UTC: time zones are converted
])
def test_peak_hours(tmp_path, ts, peak):
    tel = Telemetry.from_config({"db": str(tmp_path / "t.db"), "prices": [DS_PEAK]})
    tel.clock = lambda: datetime.fromisoformat(ts)
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000, "prompt_cache_hit_tokens": 0}
    run(call(proxy(Recorder(body=json.dumps({"choices": [], "usage": usage}).encode()), tel),
             "POST", "/deepseek/chat/completions", chat("deepseek-flash")))
    assert rows(tel)[0]["cost_usd"] == pytest.approx(1.5 if peak else 0.75)


def test_openrouter_reported_cost_wins(tmp_path):
    tel = make_tel(tmp_path)
    tel.prices.append(Telemetry.from_config({"db": tel.db, "prices": [
        {"upstream": "deepinfra", "model": V4, "from": "2026-01-01", "input": 99, "output": 99}]}).prices[0])
    body = sse({"choices": [{"delta": {"content": "x"}}]},
               {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.000075}})
    run(call(proxy(Recorder(body=body, ctype="text/event-stream"), tel),
             "POST", "/deepinfra/v1/openai/chat/completions", chat(stream=True)))
    assert rows(tel)[0]["cost_usd"] == pytest.approx(0.000075)


def test_bad_peak_config(tmp_path):
    bad = dict(DS_PEAK, peak={"hours_utc": ["1-4"], "input": 1, "output": 1})
    with pytest.raises(TelemetryConfigError):
        Telemetry.from_config({"db": str(tmp_path / "t.db"), "prices": [bad]})


def test_db_is_group_readable_for_the_report(tmp_path):
    import os
    import stat
    tel = make_tel(tmp_path)
    assert stat.S_IMODE(os.stat(tel.db).st_mode) == 0o640


def test_health_and_model_lists_are_not_recorded(tmp_path):
    tel = make_tel(tmp_path)
    rec = Recorder(body=b'{"status": "ok"}')
    run(call(proxy(rec, tel), "GET", "/gpu/health"))
    run(call(proxy(rec, tel), "GET", "/gpu/v1/models"))
    assert len(rec.requests) == 2 and rows(tel) == []      # proxied, just not recorded


def test_record_routes_can_be_configured(tmp_path):
    tel = Telemetry.from_config({"db": str(tmp_path / "t.db"), "record_routes": ["health"]})
    assert tel.records("health") and not tel.records("v1/chat/completions")
    assert make_tel(tmp_path).records("v1/audio/transcriptions")
