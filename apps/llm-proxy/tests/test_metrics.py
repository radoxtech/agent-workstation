"""Metrics tests: mocked upstreams, files and DBs in tmp_path. Nothing outside pytest's tmp dir."""
import asyncio
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from test_llm_proxy import MODELS, Recorder, call, run, upstreams
from test_telemetry import PRICES, clock_at, make_tel, ups

from llm_proxy import __version__, metrics as metrics_mod
from llm_proxy.app import Client, LLMProxy
from llm_proxy.metrics import BUCKETS, MAX_MODELS, Metrics, escape, load_metrics_config, route_kind
from llm_proxy.telemetry import SCHEMA, Record, Telemetry

V4 = MODELS[1]
CHAT = "/deepinfra/v1/openai/chat/completions"
JSON_H = {"Content-Type": "application/json"}
SSE = (b'data: {"model": "m", "choices": [{"delta": {"content": "hi"}}]}\n\n'
       b'data: {"model": "m", "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}\n\n'
       b"data: [DONE]\n\n")


def proxy(rec, tel=None, clients=None, **kw):
    metrics = Metrics(ups(), clients, tel, **kw)
    app = LLMProxy(ups(), client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)),
                   telemetry=tel, clients=clients, metrics=metrics)
    return app, metrics


def sample(text, name, **labels):
    """The value of the one series `name` whose labels include `labels`; None if absent."""
    found = []
    for line in text.splitlines():
        m = re.fullmatch(rf"{name}(\{{.*\}})? (\S+)", line)
        if m and all(f'{k}="{v}"' in (m.group(1) or "") for k, v in labels.items()):
            found.append(float(m.group(2)))
    assert len(found) <= 1, (name, labels, found)
    return found[0] if found else None


def chat(app, model=V4, **extra):
    body = json.dumps({"model": model, "messages": [], **extra}).encode()
    return run(call(app, "POST", CHAT, body, headers=JSON_H))


# --- format ---------------------------------------------------------------------------------

def test_help_type_and_proxy_label_on_every_series(tmp_path):
    rec = Recorder(body=json.dumps({"model": V4, "usage": {"prompt_tokens": 10, "completion_tokens": 4}}).encode())
    app, m = proxy(rec, make_tel(tmp_path), name="llm-proxy-ci")
    chat(app)
    text = m.render()
    families = re.findall(r"^# TYPE (\S+) (\S+)$", text, re.M)
    assert {n for n, _ in families} >= {
        "llm_proxy_build_info", "llm_proxy_start_time_seconds", "llm_proxy_metrics_written_timestamp_seconds",
        "llm_proxy_requests_total", "llm_proxy_tokens_total", "llm_proxy_cost_usd_total",
        "llm_proxy_ref_cost_usd_total", "llm_proxy_audio_seconds_total", "llm_proxy_search_results_total",
        "llm_proxy_generation_seconds_total", "llm_proxy_duration_seconds", "llm_proxy_ttft_seconds",
        "llm_proxy_tier_requests_total"}
    for name, _ in families:
        assert f"# HELP {name} " in text
    series = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert series and all(re.match(r'\w+\{proxy="llm-proxy-ci"[,}]', ln) for ln in series)
    assert sample(text, "llm_proxy_build_info", version=__version__) == 1
    assert text.endswith("\n")


def test_escape():
    assert escape('a\\b"c\nd') == 'a\\\\b\\"c\\nd'
    m = Metrics(name='we"ird\\name\n')
    assert 'proxy="we\\"ird\\\\name\\n"' in m.render()


def test_histogram_buckets_cumulative(tmp_path):
    m = Metrics(ups())
    for ms in (50, 300, 300, 400000):
        m.observe(Record(upstream="deepinfra", route="chat/completions", model=V4, duration_ms=ms))
    text = m.render()
    assert BUCKETS == (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300)
    lab = {"upstream": "deepinfra", "model": V4}
    assert sample(text, "llm_proxy_duration_seconds_bucket", le="0.1", **lab) == 1
    assert sample(text, "llm_proxy_duration_seconds_bucket", le="0.25", **lab) == 1
    assert sample(text, "llm_proxy_duration_seconds_bucket", le="0.5", **lab) == 3
    assert sample(text, "llm_proxy_duration_seconds_bucket", le="300", **lab) == 3
    assert sample(text, "llm_proxy_duration_seconds_bucket", le="+Inf", **lab) == 4
    assert sample(text, "llm_proxy_duration_seconds_count", **lab) == 4
    assert abs(sample(text, "llm_proxy_duration_seconds_sum", **lab) - 400.65) < 1e-6


def test_route_kinds():
    assert [route_kind(s) for s in ("chat/completions", "v1/chat/completions", "v1/completions", "embeddings",
                                    "v1/audio/transcriptions", "v1/tools/search", "v1/tools/fetch", "user/balance")] == \
        ["chat", "chat", "completions", "embeddings", "audio", "search", "fetch", "other"]


# --- counters after fake requests -----------------------------------------------------------------

def test_non_stream_request_counts_everything(tmp_path):
    body = json.dumps({"model": V4, "usage": {"prompt_tokens": 1000, "completion_tokens": 200,
                                              "prompt_tokens_details": {"cached_tokens": 400}}}).encode()
    app, m = proxy(Recorder(body=body), make_tel(tmp_path, "2026-12-05"))
    assert chat(app)[0] == 200
    text = m.render()
    lab = {"upstream": "deepinfra", "model": V4, "client": "unknown"}
    assert sample(text, "llm_proxy_requests_total", route="chat", status="200", **lab) == 1
    assert sample(text, "llm_proxy_tokens_total", kind="input", **lab) == 1000
    assert sample(text, "llm_proxy_tokens_total", kind="cached", **lab) == 400
    assert sample(text, "llm_proxy_tokens_total", kind="output", **lab) == 200
    assert sample(text, "llm_proxy_cost_usd_total", **lab) > 0
    assert sample(text, "llm_proxy_duration_seconds_count", upstream="deepinfra", model=V4) == 1
    assert sample(text, "llm_proxy_tier_requests_total", client="unknown", tier_requested="none", tier="none") == 1


def test_stream_request_has_ttft_and_generation_seconds(tmp_path):
    app, m = proxy(Recorder(body=SSE, ctype="text/event-stream"), make_tel(tmp_path))
    clock = iter([0.0, 1.0, 3.0, 3.0, 3.0, 3.0])
    import llm_proxy.app as appmod
    orig = appmod.UsageWatcher
    appmod.UsageWatcher = lambda **kw: orig(clock=lambda: next(clock), **kw)
    try:
        assert chat(app, stream=True)[0] == 200
    finally:
        appmod.UsageWatcher = orig
    text = m.render()
    lab = {"upstream": "deepinfra", "model": V4}
    assert sample(text, "llm_proxy_ttft_seconds_count", **lab) == 1
    assert sample(text, "llm_proxy_tokens_total", kind="output", client="unknown", **lab) == 5
    assert sample(text, "llm_proxy_generation_seconds_total", **lab) > 0


def test_generation_seconds_matches_tok_s():
    m = Metrics(ups())
    m.observe(Record(upstream="gpu", route="v1/chat/completions", model="x", output_tokens=100, tok_s=50.0))
    assert sample(m.render(), "llm_proxy_generation_seconds_total", upstream="gpu", model="x") == 2


def test_refused_requests_count_without_a_record(tmp_path):
    tel = make_tel(tmp_path)
    app, m = proxy(Recorder(), tel)
    assert chat(app, model="expensive/Model-405B")[0] == 403
    assert run(call(app, "POST", "/deepinfra/v1/openai/nope", b"{}", headers=JSON_H))[0] == 404
    text = m.render()
    assert sample(text, "llm_proxy_requests_total", route="chat", model="other", status="403") == 1
    assert sample(text, "llm_proxy_requests_total", route="other", status="404") == 1
    assert "expensive" not in text


def test_unauthenticated_and_client_labels(tmp_path):
    import hashlib
    token = "tok-secret-value"
    clients = {"orchestrator": Client("orchestrator", hashlib.sha256(token.encode()).hexdigest(), ["deepinfra"])}
    app, m = proxy(Recorder(), make_tel(tmp_path), clients)
    assert chat(app)[0] == 401
    body = json.dumps({"model": V4}).encode()
    run(call(app, "POST", CHAT, body, headers={**JSON_H, "Authorization": f"Bearer {token}"}))
    text = m.render()
    assert sample(text, "llm_proxy_requests_total", status="401", client="unknown") == 1
    assert sample(text, "llm_proxy_requests_total", status="200", client="orchestrator") == 1
    assert token not in text and hashlib.sha256(token.encode()).hexdigest() not in text


def test_upstream_error_counts_502(tmp_path):
    def boom(request):
        raise httpx.ConnectError("no route to 100.1.2.3")
    m = Metrics(ups(), None, make_tel(tmp_path))
    app = LLMProxy(ups(), client=httpx.AsyncClient(transport=httpx.MockTransport(boom)),
                   telemetry=make_tel(tmp_path), metrics=m)
    assert chat(app)[0] == 502
    text = m.render()
    assert sample(text, "llm_proxy_requests_total", status="502", model=V4) == 1
    assert sample(text, "llm_proxy_duration_seconds_count", upstream="deepinfra", model=V4) == 1
    assert "100.1.2.3" not in text


def test_health_and_model_list_not_counted():
    app, m = proxy(Recorder())
    assert run(call(app, "GET", "/deepinfra/v1/openai/models"))[0] == 200
    assert run(call(app, "GET", "/gpu/v1/health"))[0] == 200
    assert "llm_proxy_requests_total{" not in m.render()


def test_tier_requests(tmp_path):
    body = json.dumps({"model": V4, "service_tier": "default", "usage": {}}).encode()
    app, m = proxy(Recorder(body=body), make_tel(tmp_path))
    chat(app, service_tier="default")
    chat(app, service_tier="priority")       # refused: not in the client's list
    text = m.render()
    assert sample(text, "llm_proxy_tier_requests_total", tier_requested="default", tier="default") == 1
    assert sample(text, "llm_proxy_requests_total", status="403") == 1


# --- cardinality and secrets --------------------------------------------------------------------------

def test_model_cardinality_cap_on_open_upstream():
    m = Metrics(ups())
    for i in range(MAX_MODELS + 20):
        m.request("gpu", "v1/chat/completions", f"model-{i}", None, 200)
    text = m.render()
    models = set(re.findall(r'model="([^"]*)"', text))
    assert len(models) == MAX_MODELS + 1 and "other" in models
    assert sample(text, "llm_proxy_requests_total", model="other") == 20
    assert m.model_label("gpu", "model-0") == "model-0"      # already admitted stays


def test_model_labels_on_allow_list_upstream():
    m = Metrics(ups())
    assert m.model_label("deepinfra", V4) == V4
    assert m.model_label("deepinfra", "evil/model") == "other"
    assert m.model_label("deepinfra", None) == "none"
    assert m.model_label("nope", V4) == "other"
    assert m.upstream_label("nope") == "other"


def test_no_secrets_in_output(tmp_path):
    rec = Recorder(body=json.dumps({"model": V4, "usage": {"prompt_tokens": 3, "completion_tokens": 3}}).encode())
    app, m = proxy(rec, make_tel(tmp_path))
    body = json.dumps({"model": V4, "messages": [{"role": "user", "content": "my secret prompt"}]}).encode()
    run(call(app, "POST", CHAT, body, headers={**JSON_H, "Authorization": "Bearer client-junk"}))
    text = m.render()
    for needle in ("sk-di", "gm-key", "sk-ds", "client-junk", "secret prompt", "di.example", "Bearer", str(tmp_path)):
        assert needle not in text


# --- file ---------------------------------------------------------------------------------------------

def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = Metrics(ups())
    m.write()
    assert run(m.run()) is None
    assert os.listdir(tmp_path) == []
    cfg = tmp_path / "c.json"
    cfg.write_text("{}")
    assert load_metrics_config(str(cfg)) == {"path": None, "interval": 30.0, "name": "llm-proxy", "db_gauges": False}


def test_config_validation(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"metrics_file": "/x/y.prom", "metrics_interval": 1, "metrics_name": "llm-proxy-ci",
                               "metrics_db_gauges": True}))
    assert load_metrics_config(str(cfg)) == {"path": "/x/y.prom", "interval": 5.0, "name": "llm-proxy-ci",
                                             "db_gauges": True}
    cfg.write_text(json.dumps({"metrics_file": "relative.prom"}))
    try:
        load_metrics_config(str(cfg))
        raise AssertionError("relative path accepted")
    except ValueError:
        pass


def test_atomic_write_mode_and_no_temp_left(tmp_path):
    path = tmp_path / "llm-proxy.prom"
    m = Metrics(ups(), path=str(path))
    m.request("gpu", "v1/chat/completions", "x", None, 200)
    replaced = []
    real = os.replace
    metrics_mod.os.replace = lambda a, b: (replaced.append((a, b)), real(a, b))[1]
    try:
        m.write()
    finally:
        metrics_mod.os.replace = real
    assert replaced == [(str(tmp_path / f".llm-proxy.prom.{os.getpid()}.tmp"), str(path))]
    assert os.listdir(tmp_path) == ["llm-proxy.prom"]
    assert oct(path.stat().st_mode & 0o777) == "0o644"
    assert "llm_proxy_requests_total" in path.read_text()


def test_write_failure_does_not_raise_and_warns_once(tmp_path, caplog):
    m = Metrics(ups(), path=str(tmp_path / "missing-dir" / "x.prom"))
    with caplog.at_level("WARNING", logger="llm_proxy"):
        m.write()
        m.write()
    assert len([r for r in caplog.records if "metrics file not written" in r.getMessage()]) == 1
    assert str(tmp_path) not in caplog.text


def test_run_writes_at_start_and_at_shutdown(tmp_path):
    path = tmp_path / "m.prom"
    app, m = proxy(Recorder(), path=str(path), interval=60)

    async def go():
        sent = []
        msgs = [{"type": "lifespan.startup"}]

        async def receive():
            if msgs:
                return msgs.pop(0)
            await asyncio.sleep(0.2)
            return {"type": "lifespan.shutdown"}

        async def send(msg):
            sent.append(msg["type"])

        await app({"type": "lifespan"}, receive, send)
        return sent

    assert run(go()) == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert path.exists() and "llm_proxy_build_info" in path.read_text()


# --- DB gauges ------------------------------------------------------------------------------------------

def db_with(tmp_path, rows):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    for ts, up, cost, ref in rows:
        con.execute("INSERT INTO requests (ts, upstream, route, cost_usd, ref_cost_usd) VALUES (?,?,?,?,?)",
                    (ts, up, "chat/completions", cost, ref))
    con.commit()
    con.close()
    return str(db)


def test_db_gauges_today_vs_month(tmp_path):
    local = datetime(2026, 12, 16, 15, 0).astimezone()           # machine's local time zone
    midnight = local.replace(hour=0, minute=0)
    utc = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")  # noqa: E731
    db = db_with(tmp_path, [
        (utc(midnight + timedelta(seconds=1)), "deepinfra", 1.0, None),       # today
        (utc(midnight - timedelta(seconds=1)), "deepinfra", 10.0, None),      # yesterday, this month
        (utc(midnight.replace(day=1) + timedelta(seconds=1)), "deepinfra", 100.0, None),   # 1st
        (utc(midnight.replace(day=1) - timedelta(seconds=1)), "deepinfra", 1000.0, None),  # last month
        (utc(midnight + timedelta(hours=1)), "gpu", 0.0, 0.5),
        (utc(midnight + timedelta(hours=2)), "gpu", None, 0.25),
    ])
    tel = Telemetry(db=db, create=False)
    m = Metrics(ups(), None, tel, db_gauges=True)
    m.refresh_db(now=local)
    text = m.render()
    assert sample(text, "llm_proxy_db_cost_usd", upstream="deepinfra", period="today") == 1.0
    assert sample(text, "llm_proxy_db_cost_usd", upstream="deepinfra", period="month") == 111.0
    assert sample(text, "llm_proxy_db_ref_cost_usd", period="today") == 0.75
    assert sample(text, "llm_proxy_db_ref_cost_usd", period="month") == 0.75
    assert sample(text, "llm_proxy_db_requests", upstream="deepinfra", period="today") == 1
    assert sample(text, "llm_proxy_db_requests", upstream="deepinfra", period="month") == 3
    assert sample(text, "llm_proxy_db_requests", upstream="gpu", period="month") == 2
    assert 'proxy="llm-proxy"' in text


def test_db_gauges_off_by_default_and_quiet_when_db_missing(tmp_path):
    m = Metrics(ups(), None, Telemetry(db=str(tmp_path / "none.db"), create=False))
    m.refresh_db()
    assert "llm_proxy_db_" not in m.render()
    m2 = Metrics(ups(), None, Telemetry(db=str(tmp_path / "none.db"), create=False), db_gauges=True)
    m2.refresh_db()
    text = m2.render()
    assert "# TYPE llm_proxy_db_cost_usd gauge" in text and "llm_proxy_db_cost_usd{" not in text
