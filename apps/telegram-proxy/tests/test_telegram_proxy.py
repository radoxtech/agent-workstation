"""telegram-proxy against a fake Telegram (httpx.MockTransport): nothing here talks to the real one."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path

import httpx
import pytest

from telegram_proxy.app import RedactFilter, TelegramProxy, redact
from telegram_proxy.config import ConfigError, load, parse

REAL_ALERTS = "7000000001:fake-alerts-token-012345"
REAL_LOGS = "7000000002:fake-logs-token-01234567"
REAL_OTHER = "7000000003:fake-other-token-0123456"
TOKEN_APP = "1:" + "a" * 64
TOKEN_OTHER = "1:" + "b" * 64
CHAT = -1001234567890


def sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def config(**over):
    data = {
        "bots": {"alerts": "TELEGRAM_BOT_ALERTS", "logs": "TELEGRAM_BOT_LOGS",
                 "other-bot": "TELEGRAM_BOT_OTHER"},
        "clients": {
            "app": {"token_sha256": sha(TOKEN_APP), "socket": "/tmp/tp-app.sock",
                     "bots": {"alerts": {"chats": [CHAT]},
                              "logs": {"methods": ["sendMessage"], "chats": [CHAT, "@app_logs"]}}},
            "other": {"token_sha256": sha(TOKEN_OTHER), "socket": "/tmp/tp-other.sock",
                      "bots": {"other-bot": {"chats": "*"}}},
        },
    }
    data.update(over)
    return data


def settings(data=None):
    s = parse(data or config())
    s.bots.update({"alerts": REAL_ALERTS, "logs": REAL_LOGS, "other-bot": REAL_OTHER})
    return s


class FakeTelegram:
    def __init__(self, status=200, body=None, error=None):
        self.requests, self.bodies = [], []
        self.status = status
        self.body = body if body is not None else b'{"ok":true,"result":[]}'
        self.error = error

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        if self.error is not None:
            raise self.error(f"failed for {request.url}", request=request)
        return httpx.Response(self.status, stream=httpx.ByteStream(self.body),
                              headers={"content-type": "application/json"})


def app(fake, client="app", s=None):
    return TelegramProxy(s or settings(), client, http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))


async def call(a, method, path, body=b"", headers=None, query=b""):
    sent = []
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    await a({"type": "http", "method": method, "path": path, "headers": hdrs, "query_string": query}, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def run(coro):
    return asyncio.run(coro)


def post(a, method, payload=None, bot="alerts", token=TOKEN_APP, **kw):
    body = json.dumps(payload).encode() if payload is not None else b""
    hdrs = {"content-type": "application/json"} if payload is not None else {}
    return run(call(a, "POST", f"/{bot}/bot{token}/{method}", body, headers=hdrs, **kw))


JSON = {"content-type": "application/json"}


# --- tokens ---------------------------------------------------------------------

def test_local_token_is_replaced_by_the_real_token_of_its_bot():
    fake = FakeTelegram()
    status, body = post(app(fake), "sendMessage", {"chat_id": CHAT, "text": "merge?"})
    assert status == 200 and body == b'{"ok":true,"result":[]}'
    req = fake.requests[0]
    assert str(req.url) == f"https://api.telegram.org/bot{REAL_ALERTS}/sendMessage"
    assert json.loads(fake.bodies[0]) == {"chat_id": CHAT, "text": "merge?"}
    assert TOKEN_APP.encode() not in fake.bodies[0] and TOKEN_APP not in str(req.url)


def test_second_bot_of_the_same_client_gets_its_own_token():
    fake = FakeTelegram()
    status, _ = post(app(fake), "sendMessage", {"chat_id": "@app_logs", "text": "x"}, bot="logs")
    assert status == 200 and str(fake.requests[0].url).startswith(f"https://api.telegram.org/bot{REAL_LOGS}/")


def test_bot_of_another_client_is_403():
    fake = FakeTelegram()
    status, body = post(app(fake), "getMe", bot="other-bot")
    assert status == 403 and b"may not use bot other-bot" in body and fake.requests == []


def test_unknown_or_other_clients_token_is_401():
    fake = FakeTelegram()
    assert post(app(fake), "getMe", token="1:" + "c" * 64)[0] == 401
    # The other client's valid token, on app's socket: still not app.
    assert post(app(fake), "getMe", token=TOKEN_OTHER, bot="other-bot")[0] == 401
    assert fake.requests == []


def test_path_without_a_bot_name_is_404():
    fake = FakeTelegram()
    status, _ = run(call(app(fake), "POST", f"/bot{TOKEN_APP}/getMe"))
    assert status == 404 and fake.requests == []


def test_missing_bot_token_is_503():
    s = settings()
    s.bots["alerts"] = ""
    fake = FakeTelegram()
    assert post(app(fake, s=s), "getMe")[0] == 503 and fake.requests == []


def test_query_string_is_passed_on():
    fake = FakeTelegram()
    status, _ = post(app(fake), "getUpdates", query=b"timeout=30&offset=5")
    assert status == 200 and fake.requests[0].url.query == b"timeout=30&offset=5"


# --- updates ownership ------------------------------------------------------------

def test_get_updates_on_another_clients_bot_is_403():
    fake = FakeTelegram()
    # logs belongs to app, but only for sendMessage: no getUpdates there.
    assert post(app(fake), "getUpdates", bot="logs")[0] == 403
    assert post(app(fake), "getUpdates", bot="other-bot")[0] == 403
    assert fake.requests == []


def test_config_with_two_update_consumers_of_one_bot_is_refused():
    data = config()
    data["clients"]["other"]["bots"]["alerts"] = {"methods": ["getUpdates"], "chats": []}
    with pytest.raises(ConfigError, match="both receive its updates"):
        parse(data)


def test_a_second_name_for_the_same_bot_is_no_way_around_it():
    data = config()
    data["bots"]["alias"] = data["bots"]["alerts"]
    data["clients"]["other"]["bots"]["alias"] = {"methods": ["getUpdates"], "chats": []}
    with pytest.raises(ConfigError, match="both receive its updates"):
        parse(data)


def test_webhook_counts_as_an_update_consumer():
    data = config()
    data["clients"]["other"]["bots"]["alerts"] = {"methods": ["setWebhook"], "chats": []}
    with pytest.raises(ConfigError, match="both receive its updates"):
        parse(data)


def test_second_client_may_share_a_bot_without_updates():
    data = config()
    data["clients"]["other"]["bots"]["alerts"] = {"methods": ["sendMessage"], "chats": [CHAT]}
    parse(data)


# --- methods ----------------------------------------------------------------------

@pytest.mark.parametrize("method", ["sendPhoto", "getFile", "setWebhook", "deleteWebhook", "exportChatInviteLink",
                                    "forwardMessage"])
def test_method_outside_the_list_is_403(method):
    fake = FakeTelegram()
    status, body = post(app(fake), method, {"chat_id": CHAT})
    assert status == 403 and b"is not allowed" in body and fake.requests == []


@pytest.mark.parametrize("method", ["logOut", "close", "setMyCommands", "setMyName", "deleteMyCommands",
                                    "banChatMember", "promoteChatMember", "restrictChatMember"])
def test_never_allowed_methods_are_refused_in_config_and_at_run_time(method):
    data = config()
    data["clients"]["other"]["bots"]["other-bot"]["methods"] = ["getMe", method]
    with pytest.raises(ConfigError, match="never allowed"):
        parse(data)
    fake = FakeTelegram()
    assert post(app(fake, client="other"), method, {"chat_id": CHAT}, bot="other-bot", token=TOKEN_OTHER)[0] == 403
    assert fake.requests == []


@pytest.mark.parametrize("method", ["SETWEBHOOK", "LogOut", "setmycommands", "SendPhoto"])
def test_method_names_are_compared_case_insensitively(method):
    fake = FakeTelegram()
    assert post(app(fake), method, {"chat_id": CHAT})[0] == 403 and fake.requests == []


def test_allowed_method_in_another_case_passes_unchanged():
    fake = FakeTelegram()
    assert post(app(fake), "SENDMESSAGE", {"chat_id": CHAT, "text": "x"})[0] == 200
    assert str(fake.requests[0].url).endswith("/SENDMESSAGE")


def test_file_download_is_refused_by_default():
    fake = FakeTelegram()
    status, _ = run(call(app(fake), "GET", f"/alerts/file/bot{TOKEN_APP}/documents/file_1.pdf"))
    assert status == 403 and fake.requests == []


def test_file_download_with_get_file_allowed():
    data = config()
    data["clients"]["app"]["bots"]["alerts"]["methods"] = ["getMe", "getFile"]
    fake = FakeTelegram(body=b"%PDF")
    status, body = run(call(app(fake, s=settings(data)), "GET",
                            f"/alerts/file/bot{TOKEN_APP}/documents/file_1.pdf"))
    assert status == 200 and body == b"%PDF"
    assert str(fake.requests[0].url) == f"https://api.telegram.org/file/bot{REAL_ALERTS}/documents/file_1.pdf"
    assert run(call(app(fake, s=settings(data)), "GET",
                    f"/alerts/file/bot{TOKEN_APP}/../secret"))[0] == 400


# --- chats ------------------------------------------------------------------------

def test_chat_outside_the_list_is_403():
    fake = FakeTelegram()
    status, body = post(app(fake), "sendMessage", {"chat_id": 42, "text": "x"})
    assert status == 403 and b"chat 42 is not allowed" in body and fake.requests == []


def test_chat_check_reads_query_form_and_multipart():
    fake = FakeTelegram()
    a = app(fake)
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", query=b"chat_id=42&text=x"))[0] == 403
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", b"chat_id=42&text=x",
                    headers=form))[0] == 403
    multipart = (b"--b\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n42\r\n"
                 b"--b\r\nContent-Disposition: form-data; name=\"text\"\r\n\r\nx\r\n--b--\r\n")
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", multipart,
                    headers={"content-type": "multipart/form-data; boundary=b"}))[0] == 403
    assert fake.requests == []
    ok = f"chat_id={CHAT}&text=x".encode()
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", ok, headers=form))[0] == 200


def test_chat_given_twice_is_refused():
    fake = FakeTelegram()
    a = app(fake)
    # Allowed chat in the body, another in the query: which one would Telegram use?
    status, _ = run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage",
                         json.dumps({"chat_id": CHAT, "text": "x"}).encode(), headers=JSON, query=b"chat_id=42"))
    assert status == 400
    dup = ('{"chat_id": %d, "chat_id": 42, "text": "x"}' % CHAT).encode()
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", dup, headers=JSON))[0] == 400
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert run(call(a, "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", f"chat_id={CHAT}&chat_id=42".encode(),
                    headers=form))[0] == 400
    assert fake.requests == []


def test_reply_to_a_message_in_another_chat_is_403():
    fake = FakeTelegram()
    status, _ = post(app(fake), "sendMessage", {"chat_id": CHAT, "text": "x",
                                                "reply_parameters": {"message_id": 1, "chat_id": 42}})
    assert status == 403 and fake.requests == []


def test_inline_message_needs_all_chats():
    fake = FakeTelegram()
    assert post(app(fake), "editMessageText", {"inline_message_id": "abc", "text": "x"})[0] == 403


def test_empty_chat_list_means_no_chat():
    data = config()
    data["clients"]["app"]["bots"]["alerts"]["chats"] = []
    fake = FakeTelegram()
    a = app(fake, s=settings(data))
    assert post(a, "sendMessage", {"chat_id": CHAT, "text": "x"})[0] == 403
    assert post(a, "getUpdates", {"timeout": 30})[0] == 200  # no chat named: still allowed


def test_missing_chats_field_is_a_config_error():
    data = config()
    del data["clients"]["app"]["bots"]["alerts"]["chats"]
    with pytest.raises(ConfigError, match="chats is required"):
        parse(data)


def test_star_allows_any_chat():
    fake = FakeTelegram()
    assert post(app(fake, client="other"), "sendMessage", {"chat_id": 42, "text": "x"}, bot="other-bot",
                token=TOKEN_OTHER)[0] == 200


def test_callback_answers_need_no_chat():
    fake = FakeTelegram()
    assert post(app(fake), "answerCallbackQuery", {"callback_query_id": "123", "text": "merged"})[0] == 200


# --- limits -----------------------------------------------------------------------

def test_long_poll_timeout_above_the_limit_is_400():
    fake = FakeTelegram()
    assert post(app(fake), "getUpdates", {"timeout": 55})[0] == 400
    assert post(app(fake), "getUpdates", {"timeout": 50})[0] == 200


def test_body_over_the_limit_is_413():
    fake = FakeTelegram()
    status, _ = post(app(fake), "sendMessage", {"chat_id": CHAT, "text": "x" * (1024 * 1024)})
    assert status == 413 and fake.requests == []


def test_upstream_timeout_covers_the_long_poll():
    s = settings()
    a = TelegramProxy(s, "app")
    assert a.http.timeout.read == 60 and s.poll_timeout_max == 50
    with pytest.raises(ConfigError):
        parse(config(poll_timeout_max=50, upstream_timeout=52))


def test_only_https_to_api_telegram_org_with_verification():
    a = TelegramProxy(settings(), "app")
    assert a.http.follow_redirects is False
    from telegram_proxy import app as mod
    assert mod.UPSTREAM == "https://api.telegram.org"


# --- no tokens in logs or errors ---------------------------------------------------

ALL_TOKENS = [REAL_ALERTS, REAL_LOGS, REAL_OTHER, TOKEN_APP, TOKEN_OTHER]


def _no_tokens(text):
    for t in ALL_TOKENS:
        assert t not in text
        assert t.split(":")[1] not in text


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    flt = RedactFilter([REAL_ALERTS, REAL_LOGS, REAL_OTHER])
    caplog.handler.addFilter(flt)
    yield caplog
    caplog.handler.removeFilter(flt)


def test_no_token_in_logs_or_error_bodies(logs):
    fake = FakeTelegram()
    a = app(fake)
    bodies = [
        post(a, "sendMessage", {"chat_id": CHAT, "text": "secret plan"})[1],
        post(a, "sendMessage", {"chat_id": 42, "text": "secret plan"})[1],
        post(a, "setWebhook", {"url": "https://x"})[1],
        post(a, "getMe", bot="other-bot")[1],
        post(a, "getMe", token="1:" + "c" * 64)[1],
        post(a, "getUpdates", {"timeout": 99})[1],
    ]
    text = logs.text + "".join(b.decode() for b in bodies[1:])
    _no_tokens(text)
    assert "secret plan" not in logs.text
    # One line per request, with client, bot, method, chat, status, time.
    lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("client=")
             and " ms=" in r.getMessage()]
    assert len(lines) == 6
    assert lines[0].startswith(f"client=app bot=alerts method=sendMessage chat={CHAT} status=200 ms=")


@pytest.mark.parametrize("error,status", [(httpx.ConnectError, 502), (httpx.ReadTimeout, 504)])
def test_upstream_errors_carry_no_token(logs, error, status):
    fake = FakeTelegram(error=error)
    code, body = post(app(fake), "getMe")
    assert code == status
    _no_tokens(body.decode() + logs.text)


def test_real_token_echoed_by_upstream_is_masked():
    fake = FakeTelegram(body=json.dumps({"ok": False, "description": f"see /bot{REAL_ALERTS}/x"}).encode())
    _, body = post(app(fake), "getMe")
    assert REAL_ALERTS not in body.decode() and b"<token>" in body


def test_redact_filter_cleans_messages_args_and_tracebacks(logs):
    log = logging.getLogger("httpx")
    log.warning("GET https://api.telegram.org/bot%s/getMe", REAL_ALERTS)
    try:
        raise RuntimeError(f"boom https://api.telegram.org/bot{REAL_LOGS}/x and {TOKEN_APP}")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    _no_tokens(logs.text + "".join(r.exc_text or "" for r in logs.records))
    assert redact(f"/bot{TOKEN_APP}/getMe") == "/bot<token>/getMe"


# --- config file and a real socket -------------------------------------------------

def test_load_reads_bot_tokens_from_files(tmp_path):
    (tmp_path / "TELEGRAM_BOT_ALERTS").write_text(REAL_ALERTS + "\n")
    data = config(bots_dir=str(tmp_path))
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    s = load(str(path))
    assert s.bots["alerts"] == REAL_ALERTS and s.bots["logs"] == ""


def test_config_holds_no_tokens():
    data = config()
    data["bots"]["alerts"] = REAL_ALERTS
    with pytest.raises(ConfigError, match="file name"):
        parse(data)


def test_example_config_is_valid():
    parse(json.loads((Path(__file__).parent.parent / "examples" / "config.json").read_text()))


def test_over_a_real_unix_socket():
    import tempfile

    import uvicorn

    # Short path: a socket path is limited to ~104 bytes (macOS), pytest's tmp_path is longer.
    sock = str(Path(tempfile.mkdtemp(prefix="tp-", dir="/tmp")) / "bot-api.sock")
    data = config()
    data["clients"]["app"]["socket"] = sock
    fake = FakeTelegram(body=b'{"ok":true,"result":{"id":7000000001,"is_bot":true}}')
    a = app(fake, s=settings(data))

    async def scenario():
        server = uvicorn.Server(uvicorn.Config(a, uds=sock, log_level="warning", access_log=False, lifespan="off"))
        task = asyncio.create_task(server.serve())
        for _ in range(500):
            if server.started or task.done():
                break
            await asyncio.sleep(0.01)
        assert server.started, "uvicorn did not start"
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=sock),
                                     base_url="http://localhost/alerts") as c:
            r = await c.post(f"/bot{TOKEN_APP}/getMe")
        server.should_exit = True
        await task
        return r

    r = asyncio.run(scenario())
    assert r.status_code == 200 and r.json()["result"]["id"] == 7000000001


# --- metrics -------------------------------------------------------------------------------

import os
import stat

from telegram_proxy.metrics import Metrics, escape


def sample(text, name, **labels):
    """Value of one sample line, e.g. sample(t, "x_total", bot="a"); None if absent."""
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name + "{") and not line.startswith(name + " "):
            continue
        head, _, value = line.rpartition(" ")
        if all(f'{k}="{v}"' in head for k, v in labels.items()):
            return float(value)
    return None


def test_metrics_are_off_by_default_and_config_is_validated():
    s = parse(config())
    assert s.metrics_file is None and s.metrics_interval == 30
    Metrics(s).write()  # no path: nothing happens
    s = parse(config(metrics_file="/var/lib/x/t.prom", metrics_interval=5))
    assert s.metrics_file == "/var/lib/x/t.prom" and s.metrics_interval == 5
    assert parse(config(metrics_file=None)).metrics_file is None
    for bad in ({"metrics_file": "relative.prom"}, {"metrics_file": 5}, {"metrics_file": "/dir/"},
                {"metrics_interval": 4}):
        with pytest.raises(ConfigError):
            parse(config(**bad))


def test_exposition_format_help_type_escaping_and_cumulative_buckets():
    m = Metrics(settings())
    m.request("app", "alerts", "sendMessage", 200, 0.07)
    m.request("app", "alerts", "sendMessage", 200, 0.3)
    m.request("app", "alerts", "sendMessage", 200, 100)
    text = m.render()
    assert text.endswith("\n")
    for fam in ("build_info", "start_time_seconds", "metrics_written_timestamp_seconds", "requests_total",
                "request_duration_seconds", "refused_total", "upstream_errors_total", "telegram_errors_total",
                "bot_token_present"):
        assert f"# HELP telegram_proxy_{fam} " in text and f"# TYPE telegram_proxy_{fam} " in text
    assert 'telegram_proxy_build_info{version="0.1.0"} 1' in text
    b = lambda le: sample(text, "telegram_proxy_request_duration_seconds_bucket", method="sendmessage", le=le)
    assert [b("0.05"), b("0.1"), b("0.25"), b("0.5"), b("60"), b("+Inf")] == [0, 1, 1, 2, 2, 3]
    assert sample(text, "telegram_proxy_request_duration_seconds_count", method="sendmessage") == 3
    assert sample(text, "telegram_proxy_request_duration_seconds_sum", method="sendmessage") == pytest.approx(100.37)
    assert escape('a\\b"c\nd') == 'a\\\\b\\"c\\nd'


def test_counters_after_allowed_refused_and_failed_requests():
    metrics = Metrics(settings())
    fake = FakeTelegram()
    a = TelegramProxy(settings(), "app", http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
                      metrics=metrics)
    assert post(a, "sendMessage", {"chat_id": CHAT, "text": "secret words"})[0] == 200
    assert post(a, "sendMessage", {"chat_id": 42, "text": "x"})[0] == 403                    # chat
    assert post(a, "sendMessage", {"chat_id": CHAT}, token=TOKEN_OTHER)[0] == 401            # other socket's token
    assert post(a, "sendMessage", {"chat_id": CHAT}, token="1:" + "c" * 64)[0] == 401        # unknown token
    assert post(a, "sendMessage", {"chat_id": CHAT}, bot="other-bot")[0] == 403              # bot
    assert post(a, "setMyName", {"name": "x"})[0] == 403                                     # never allowed
    assert post(a, "deleteChat", {"chat_id": CHAT})[0] == 403                                # not in the grant
    assert post(a, "sendMessage", {"chat_id": CHAT}, query=b"chat_id=42")[0] == 400          # duplicate
    text = metrics.render()
    assert sample(text, "telegram_proxy_requests_total", client="app", bot="alerts",
                  method="sendmessage", status="200") == 1
    assert sample(text, "telegram_proxy_requests_total", method="forbidden", status="403") == 1
    assert sample(text, "telegram_proxy_requests_total", method="other", status="403") == 1
    assert sample(text, "telegram_proxy_requests_total", bot="other-bot", status="403") == 1
    for reason in ("chat_not_allowed", "wrong_socket", "bad_token", "bot_not_allowed", "method_forbidden",
                   "method_not_allowed", "duplicate_param"):
        assert sample(text, "telegram_proxy_refused_total", client="app", reason=reason) == 1, reason
    assert sample(text, "telegram_proxy_bot_token_present", bot="alerts") == 1


def test_upstream_errors_and_telegram_errors_are_counted():
    metrics = Metrics(settings())
    down = FakeTelegram(error=httpx.ConnectError)
    a = TelegramProxy(settings(), "app", http=httpx.AsyncClient(transport=httpx.MockTransport(down.handler)),
                      metrics=metrics)
    assert post(a, "getMe")[0] == 502
    slow = FakeTelegram(error=httpx.ReadTimeout)
    a = TelegramProxy(settings(), "app", http=httpx.AsyncClient(transport=httpx.MockTransport(slow.handler)),
                      metrics=metrics)
    assert post(a, "getMe")[0] == 504
    flood = FakeTelegram(status=429, body=b'{"ok":false,"error_code":429,"description":"Too Many Requests"}')
    a = TelegramProxy(settings(), "app", http=httpx.AsyncClient(transport=httpx.MockTransport(flood.handler)),
                      metrics=metrics)
    status, body = post(a, "getMe")
    assert status == 429 and b"Too Many Requests" in body   # relayed unchanged
    text = metrics.render()
    assert sample(text, "telegram_proxy_upstream_errors_total", bot="alerts") == 2
    assert sample(text, "telegram_proxy_telegram_errors_total", bot="alerts", error_code="429") == 1
    assert "telegram_proxy_refused_total{" not in text   # upstream failures are not refusals


def test_no_token_chat_id_or_text_in_the_rendered_output():
    metrics = Metrics(settings())
    fake = FakeTelegram(status=400, body=b'{"ok":false,"error_code":400,"description":"chat -1001234567890"}')
    a = TelegramProxy(settings(), "app", http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
                      metrics=metrics)
    post(a, "sendMessage", {"chat_id": CHAT, "text": "hello-private-text"})
    post(a, "sendMessage", {"chat_id": -100555, "text": "hello-private-text"})
    post(a, "sendMessage", {"chat_id": CHAT}, token=TOKEN_OTHER)
    post(a, "SeNdMeSsAgE", {"chat_id": CHAT})
    post(a, "weirdMethod%0A")
    text = metrics.render()
    for forbidden in (REAL_ALERTS, REAL_LOGS, REAL_OTHER, TOKEN_APP, TOKEN_OTHER, sha(TOKEN_APP),
                      sha(TOKEN_OTHER), str(CHAT), "1001234567890", "100555", "hello-private-text", "/tmp/tp-",
                      "weirdmethod", "weirdMethod"):
        assert forbidden not in text, forbidden
    assert 'method="sendmessage"' in text   # the case of the client's spelling is normalised


def test_write_is_atomic_0644_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "telegram-proxy.prom"
    target.write_text("old\n")
    m = Metrics(settings(config(metrics_file=str(target))))
    m.request("app", "alerts", "getMe", 200, 0.01)
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append((os.path.basename(src), stat.S_IMODE(os.stat(src).st_mode), target.read_text()))
        real_replace(src, dst)

    os.replace = spy
    try:
        m.write()
    finally:
        os.replace = real_replace
    assert seen == [(f".telegram-proxy.prom.{os.getpid()}.tmp", 0o644, "old\n")]  # old file intact until the swap
    assert "telegram_proxy_requests_total" in target.read_text()
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert os.listdir(tmp_path) == ["telegram-proxy.prom"]


def test_write_failure_does_not_raise_and_warns_once(tmp_path, caplog):
    m = Metrics(settings(config(metrics_file=str(tmp_path / "missing-dir" / "t.prom"))))
    with caplog.at_level(logging.WARNING, logger="telegram_proxy"):
        m.write()
        m.write()
    warnings = [r for r in caplog.records if "metrics file not written" in r.getMessage()]
    assert len(warnings) == 1 and "missing-dir" not in warnings[0].getMessage()


def test_background_task_writes_and_writes_again_on_shutdown(tmp_path):
    target = tmp_path / "t.prom"
    m = Metrics(settings(config(metrics_file=str(target))))

    async def scenario():
        task = asyncio.create_task(m.run())
        for _ in range(200):
            if target.exists():
                break
            await asyncio.sleep(0.01)
        assert target.exists()
        m.request("app", "alerts", "getMe", 200, 0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert sample(target.read_text(), "telegram_proxy_requests_total", method="getme") == 1


CD = b"Content-Disposition: form-data; "


@pytest.mark.parametrize("part", [
    CD + b'name="x"; name="chat_id"',
    CD + b'name="x"\r\n' + CD + b'name="chat_id"',
    CD + b"name=\"x\"; name*=utf-8\'\'chat_id",
    CD + b'\r\n name="chat_id"',
    CD + b'name="chat_id"\r\nContent-Transfer-Encoding: base64',
    CD + b'name="x"\n' + CD + b'name="chat_id"',
])
def test_unclear_multipart_is_refused(part):
    fake = FakeTelegram()
    body = b"--b\r\n" + part + b"\r\n\r\n42\r\n--b--\r\n"
    assert run(call(app(fake), "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", body,
                    headers={"content-type": "multipart/form-data; boundary=b"}))[0] == 400
    assert fake.requests == []


@pytest.mark.parametrize("before,after", [(b"text\r\n", b""), (b"", b"text")])
def test_text_around_the_parts_is_refused(before, after):
    body = before + b"--b\r\n" + CD + b'name="text"\r\n\r\nx\r\n--b--\r\n' + after
    assert run(call(app(FakeTelegram()), "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", body,
                    headers={"content-type": "multipart/form-data; boundary=b"}))[0] == 400


def test_multipart_of_a_real_client_passes():
    request = httpx.Request("POST", "http://x", data={"chat_id": str(CHAT), "text": "zażółć"},
                            files={"note": ("a b.txt", b"--b\r\n\r\n", "text/plain")})
    fake = FakeTelegram()
    assert run(call(app(fake), "POST", f"/alerts/bot{TOKEN_APP}/sendMessage", request.read(),
                    headers={"content-type": request.headers["content-type"]}))[0] == 200


@pytest.mark.parametrize("method", ["sendGift", "answerInlineQuery", "answerWebAppQuery"])
def test_methods_that_a_chat_list_cannot_limit_need_every_chat(method):
    def grant(chats):
        return {"bots": {"b": "B"}, "clients": {"c": {"token_sha256": "0" * 64, "socket": "/run/x/bot-api.sock",
                                                      "bots": {"b": {"methods": [method], "chats": chats}}}}}
    with pytest.raises(ConfigError, match="cannot limit"):
        parse(grant([1]))
    parse(grant("*"))
