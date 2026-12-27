import asyncio
import json
import logging
import os
import re
import time

import httpx
import pytest

from git_proxy.metrics import Metrics, MetricsWriter, escape, write_atomic
from git_proxy.proxy import Client, GitHTTP, Settings, SSHRelay, load_settings
from test_git_proxy import FETCH_TOKEN, PUSH_TOKEN, Recorder, app, call, h, run, settings

API_TOKEN = "api-token"


def sample(text, name, **labels):
    """The value of one sample line, or None."""
    for line in text.splitlines():
        m = re.fullmatch(rf"{name}(?:\{{(.*)\}})? (\S+)", line)
        if not m:
            continue
        got = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(1) or ""))
        if got == labels:
            return float(m.group(2))
    return None


# --- rendering -----------------------------------------------------------------
def test_render_has_help_and_type_for_every_family():
    m = Metrics(["opencode"], "9.9.9")
    m.observe("opencode", "git_fetch", 200, 0.2)
    m.upstream_error("git_fetch")
    m.refused("opencode", "fetch_only")
    m.push_event("opencode")
    text = m.render(now=1234.5)
    families = set(re.findall(r"^# TYPE (\S+) ", text, re.M))
    assert families == {"git_proxy_build_info", "git_proxy_start_time_seconds",
                        "git_proxy_metrics_written_timestamp_seconds", "git_proxy_requests_total",
                        "git_proxy_request_duration_seconds", "git_proxy_upstream_errors_total",
                        "git_proxy_refused_total", "git_proxy_push_events_total"}
    for fam in families:
        assert re.search(rf"^# HELP {fam} ", text, re.M)
    assert sample(text, "git_proxy_build_info", version="9.9.9") == 1
    assert sample(text, "git_proxy_metrics_written_timestamp_seconds") == 1234.5
    assert text.endswith("\n")


def test_label_values_are_escaped():
    assert escape('a\\b"c\nd') == 'a\\\\b\\"c\\nd'
    text = Metrics([], 'v"1\n').render()
    assert 'git_proxy_build_info{version="v\\"1\\n"} 1' in text


def test_histogram_is_cumulative():
    m = Metrics(["c"])
    for seconds in (0.01, 0.2, 0.2, 7, 500):
        m.observe("c", "git_push", 200, seconds)
    text = m.render()
    name = "git_proxy_request_duration_seconds"
    expect = {"0.05": 1, "0.1": 1, "0.25": 3, "0.5": 3, "1": 3, "2.5": 3, "5": 3, "10": 4, "30": 4, "60": 4,
              "120": 4, "+Inf": 5}
    for le, n in expect.items():
        assert sample(text, f"{name}_bucket", kind="git_push", le=le) == n, le
    assert sample(text, f"{name}_count", kind="git_push") == 5
    assert sample(text, f"{name}_sum", kind="git_push") == pytest.approx(507.41)
    les = re.findall(r'_bucket\{kind="git_push",le="([^"]+)"\}', text)
    assert les == list(expect)


def test_labels_stay_in_bounded_sets():
    m = Metrics(["opencode"])
    m.observe("someone-else", "weird-kind", 999999, 0.1)
    m.observe(None, "git_fetch", 401, 0.1)
    m.refused("ghost", "made up reason")
    text = m.render()
    assert sample(text, "git_proxy_requests_total", client="other", kind="other", status="other") == 1
    assert sample(text, "git_proxy_requests_total", client="unknown", kind="git_fetch", status="401") == 1
    assert sample(text, "git_proxy_refused_total", client="other", reason="other") == 1


def test_counters_are_thread_safe():
    import threading

    m = Metrics(["c"])
    threads = [threading.Thread(target=lambda: [m.observe("c", "git_fetch", 200, 0.1) for _ in range(500)])
               for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sample(m.render(), "git_proxy_requests_total", client="c", kind="git_fetch", status="200") == 4000


# --- counters through the real front doors --------------------------------------
def test_http_requests_are_counted():
    rec = Recorder()
    a = app(rec)
    q = b"service=git-upload-pack"
    run(call(a, "GET", "/gitlab.com/acme/x.git/info/refs", q, FETCH_TOKEN))
    run(call(a, "GET", "/gitlab.com/acme/x.git/info/refs", q, "wrong"))
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", FETCH_TOKEN, b"x"))
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000"))
    run(call(a, "GET", "/nope", b"", PUSH_TOKEN))
    text = a.s.metrics.render()
    req = "git_proxy_requests_total"
    assert sample(text, req, client="ops-bot", kind="git_fetch", status="200") == 1
    assert sample(text, req, client="unknown", kind="git_fetch", status="401") == 1
    assert sample(text, req, client="ops-bot", kind="git_push", status="403") == 1
    assert sample(text, req, client="opencode", kind="git_push", status="200") == 1
    assert sample(text, req, client="unknown", kind="other", status="404") == 1
    assert sample(text, "git_proxy_refused_total", client="unknown", reason="bad_token") == 1
    assert sample(text, "git_proxy_refused_total", client="ops-bot", reason="fetch_only") == 1
    assert sample(text, "git_proxy_request_duration_seconds_count", kind="git_fetch") == 2
    assert "tokens" not in text and "acme" not in text and "glpat" not in text


def test_upstream_failures_are_counted():
    def boom(request):
        raise httpx.ConnectError("down")

    a = GitHTTP(settings(), client=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    assert run(call(a, "GET", "/gitlab.com/acme/x.git/info/refs", b"service=git-upload-pack", FETCH_TOKEN))[0] == 502
    text = a.s.metrics.render()
    assert sample(text, "git_proxy_upstream_errors_total", kind="git_fetch") == 1
    assert sample(text, "git_proxy_requests_total", client="ops-bot", kind="git_fetch", status="502") == 1

    a = GitHTTP(settings(), client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503, stream=httpx.ByteStream(b"x")))))
    run(call(a, "GET", "/gitlab.com/acme/x.git/info/refs", b"service=git-upload-pack", FETCH_TOKEN))
    assert sample(a.s.metrics.render(), "git_proxy_upstream_errors_total", kind="git_fetch") == 1


def test_push_events_are_counted_only_when_written(tmp_path):
    rec = Recorder()
    a = app(rec, events_dir=str(tmp_path))
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))
    assert sample(a.s.metrics.render(), "git_proxy_push_events_total", client="opencode") == 1
    b = app(rec)                                              # events off
    run(call(b, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))
    assert sample(b.s.metrics.render(), "git_proxy_push_events_total", client="opencode") is None


def api_call(a, method, path, token=API_TOKEN, body=b""):
    sent = []
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    headers = [(b"private-token", token.encode()), (b"content-type", b"application/json")]
    run(a({"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
           "headers": headers}, receive, send))
    return next(m for m in sent if m["type"] == "http.response.start")["status"]


def test_api_requests_and_refusals_are_counted():
    rec = Recorder()
    clients = {h(API_TOKEN): Client("reader", False, api=True), h("w"): Client("writer", True, True, True, False),
               h(FETCH_TOKEN): Client("ops-bot", False)}
    a = app(rec, clients=clients, api_token="ro", api_write_token="rw", gitlab_retry_groups=["acme/sandbox/"])
    p = "/api/v4/projects/acme%2Fx"
    assert api_call(a, "GET", p + "/pipelines") == 200
    assert api_call(a, "GET", p + "/pipelines", "nope") == 401
    assert api_call(a, "GET", p + "/pipelines", FETCH_TOKEN) == 403
    assert api_call(a, "POST", p + "/merge_requests") == 403
    assert api_call(a, "GET", "/api/v4/projects/other%2Fx/pipelines") == 403
    assert api_call(a, "POST", p + "/pipelines/3/retry", "w") == 403           # not in a retry group
    assert api_call(a, "PUT", p + "/merge_requests/3/merge", "w") == 403       # no merge groups
    assert api_call(a, "POST", p + "/merge_requests", "w", b"{}") == 200
    text = a.s.metrics.render()
    req = "git_proxy_requests_total"
    assert sample(text, req, client="reader", kind="api_read", status="200") == 1
    assert sample(text, req, client="unknown", kind="api_read", status="401") == 1
    assert sample(text, req, client="reader", kind="api_write", status="403") == 1
    assert sample(text, req, client="writer", kind="api_retry", status="403") == 1
    assert sample(text, req, client="writer", kind="api_write", status="200") == 1
    for who, reason in [("unknown", "bad_token"), ("ops-bot", "api_not_allowed"), ("reader", "method_not_allowed"),
                        ("reader", "path_not_allowed"), ("writer", "retry_group"), ("writer", "merge_group")]:
        assert sample(text, "git_proxy_refused_total", client=who, reason=reason) == 1, (who, reason)


class FakeWriter:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        pass


def relay_call(relay, header):
    async def go():
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(header).encode() + b"\n")
        reader.feed_eof()
        await relay.handle(reader, FakeWriter())

    run(go())


def test_ssh_relay_outcomes_are_counted():
    relay = SSHRelay(settings())
    repo = "example-org/search-mcp"
    relay_call(relay, {"token": "wrong", "service": "git-upload-pack", "repo": repo})
    relay_call(relay, {"token": FETCH_TOKEN, "service": "git-receive-pack", "repo": repo})
    relay_call(relay, {"token": PUSH_TOKEN, "service": "git-upload-pack", "repo": "x/y"})
    text = relay.s.metrics.render()
    req = "git_proxy_requests_total"
    assert sample(text, req, client="unknown", kind="other", status="refused") == 1
    assert sample(text, req, client="ops-bot", kind="ssh_push", status="refused") == 1
    assert sample(text, req, client="opencode", kind="ssh_fetch", status="refused") == 1
    assert sample(text, "git_proxy_refused_total", client="ops-bot", reason="fetch_only") == 1
    assert sample(text, "git_proxy_refused_total", client="opencode", reason="group_not_allowed") == 1
    assert "x/y" not in text


def test_ssh_relay_ok_and_error(tmp_path):
    class Proc:
        def __init__(self, code):
            self.code = code
            self.stdin = None
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_eof()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        async def wait(self):
            return self.code

    codes = iter([0, 255])

    async def spawn(*argv, **kw):
        return Proc(next(codes))

    relay = SSHRelay(settings(), spawn=spawn)
    for _ in range(2):
        relay_call(relay, {"token": FETCH_TOKEN, "service": "git-upload-pack",
                           "repo": "example-org/search-mcp"})
    text = relay.s.metrics.render()
    assert sample(text, "git_proxy_requests_total", client="ops-bot", kind="ssh_fetch", status="ok") == 1
    assert sample(text, "git_proxy_requests_total", client="ops-bot", kind="ssh_fetch", status="error") == 1
    assert sample(text, "git_proxy_upstream_errors_total", kind="ssh_fetch") == 1


# --- the file --------------------------------------------------------------------
def test_atomic_write_leaves_only_the_target(tmp_path):
    target = tmp_path / "git-proxy.prom"
    write_atomic(str(target), "a 1\n")
    write_atomic(str(target), "a 2\n")
    assert target.read_text() == "a 2\n"
    assert os.listdir(tmp_path) == ["git-proxy.prom"]
    assert oct(target.stat().st_mode & 0o777) == "0o644"


def test_writer_writes_at_start_and_on_stop(tmp_path):
    target = tmp_path / "git-proxy.prom"
    m = Metrics(["c"], "1")
    w = MetricsWriter(m, str(target), 1)
    assert w.interval == 5                                    # minimum
    w.start()
    deadline = time.time() + 5
    while not target.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert target.exists()
    m.observe("c", "git_fetch", 200, 0.1)
    w.stop()
    assert sample(target.read_text(), "git_proxy_requests_total", client="c", kind="git_fetch", status="200") == 1
    assert os.listdir(tmp_path) == ["git-proxy.prom"]


def test_write_failure_does_not_raise_and_warns_once(tmp_path, caplog):
    w = MetricsWriter(Metrics([], "1"), str(tmp_path / "missing-dir" / "x.prom"))
    with caplog.at_level(logging.WARNING, logger="git_proxy.metrics"):
        assert w.write_once() is False
        assert w.write_once() is False
    assert len([r for r in caplog.records if "not written" in r.message]) == 1


def test_metrics_config(tmp_path):
    def load(extra):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({"keys_dir": str(tmp_path), "clients": {h("t"): {"name": "x"}}, **extra}))
        return load_settings(str(cfg))

    assert load({}).metrics_file == "" and load({"metrics_file": None}).metrics_file == ""
    s = load({"metrics_file": "/var/lib/prometheus/node-exporter/git-proxy.prom"})
    assert s.metrics_file.endswith("git-proxy.prom") and s.metrics_interval == 30
    assert load({"metrics_file": "/x", "metrics_interval": 1}).metrics_interval == 5
    assert load({"metrics_file": "/x", "metrics_interval": 60}).metrics_interval == 60
    assert load({}).metrics.clients == {"x"}


def test_metrics_off_by_default():
    assert settings().metrics_file == ""
