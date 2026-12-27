"""telegram-proxy: the Telegram Bot API for agents without handing them the bot tokens.

Runs as its own system user. Every client has its own Unix socket (access is
decided by the socket's directory) and one local token. A client uses the proxy
as its Bot API server, with the bot's name as the server's path:

    base URL   http://localhost/<bot>          (over the client's socket)
    request    POST /<bot>/bot<local token>/<method>
    upstream   POST https://api.telegram.org/bot<real token>/<method>

The local token must be the one of the client the socket belongs to (else 401),
the bot one of that client's bots (else 403), the method one its grant allows
(else 403; some never pass, see config.NEVER_ALLOWED), every chat the request
names one of the grant's chats (else 403). Bot API method names are
case-insensitive, so every check compares lower case. Requests are passed on
byte for byte and answers come back unchanged.

Tokens never appear in logs or error messages: nothing logs a path or a URL,
the access log is off, httpx's own logging is off and a log filter removes
anything shaped like a bot token from every record (also from tracebacks).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Awaitable, Callable, Iterable, List, Optional

import httpx

from . import params as P
from .config import Client, Grant, Settings, load, never_allowed
from .metrics import Metrics

logger = logging.getLogger("telegram_proxy")

UPSTREAM = "https://api.telegram.org"
# Largest answer read from Telegram (getUpdates with 100 updates is far below).
MAX_ANSWER = 16 * 1024 * 1024

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]

_API = re.compile(r"^/([a-z0-9][a-z0-9_-]{0,40})/bot([^/]{1,256})/([A-Za-z]{1,64})/?$")
_FILE = re.compile(r"^/([a-z0-9][a-z0-9_-]{0,40})/file/bot([^/]{1,256})/(.{1,512})$")
_FILE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")
# A bot token: <bot id>:<secret>. Local tokens have the same shape (aiogram insists).
TOKEN_SHAPE = re.compile(r"\d{1,20}:[A-Za-z0-9_-]{20,}")
_BOT_PATH = re.compile(r"/bot[^/\s\"']+")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "<token>")
    text = TOKEN_SHAPE.sub("<token>", text)
    return _BOT_PATH.sub("/bot<token>", text)


class RedactFilter(logging.Filter):
    """Removes tokens from every record that reaches a handler (messages and tracebacks)."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            message = str(record.msg)
        record.msg = redact(message, self.secrets)
        record.args = None
        if record.exc_info:
            text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = redact(text, self.secrets)
        elif record.exc_text:
            record.exc_text = redact(record.exc_text, self.secrets)
        return True


def _error(status: int, description: str) -> tuple[int, bytes]:
    # The Bot API's own error shape, so client libraries show the description.
    return status, json.dumps({"ok": False, "error_code": status, "description": description}).encode()


async def _send(send: Send, status: int, body: bytes, ctype: str = "application/json") -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", ctype.encode("latin-1")),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive: Receive, limit: int) -> Optional[bytes]:
    chunks: List[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise ValueError("too large")
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


class TelegramProxy:
    """The ASGI app behind ONE client's socket."""

    def __init__(self, settings: Settings, client_name: str, http: Optional[httpx.AsyncClient] = None,
                 metrics: Optional[Metrics] = None):
        self.settings = settings
        self.metrics = metrics or Metrics(settings)
        self.client: Client = settings.clients[client_name]
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.upstream_timeout, connect=10.0),
            follow_redirects=False, verify=True, trust_env=False)
        self._secrets = settings.secrets()

    def _authenticated(self, token: str) -> bool:
        digest = hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()
        return hmac.compare_digest(digest, self.client.token_sha256)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await self.http.aclose()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        started = time.monotonic()
        log = {"bot": "-", "method": "-", "chat": "-"}
        status = 500
        try:
            status = await self._handle(scope, receive, send, log)
        except Exception as exc:  # noqa: BLE001
            # Never the exception's text: it may hold a URL with a token.
            logger.error("client=%s internal error: %s", self.client.name, type(exc).__name__)
            try:
                await _send(send, *_error(500, "Internal Server Error: telegram-proxy"))
            except Exception:  # noqa: BLE001 - the response had already started
                pass
        finally:
            elapsed = time.monotonic() - started
            try:
                self.metrics.request(self.client.name, log["bot"], log["method"], status, elapsed)
            except Exception:  # noqa: BLE001 - metrics never break a request
                pass
            logger.info("client=%s bot=%s method=%s chat=%s status=%s ms=%d", self.client.name, log["bot"],
                        log["method"], log["chat"], status, int((time.monotonic() - started) * 1000))

    async def _refuse(self, send: Send, status: int, description: str, reason: Optional[str] = None) -> int:
        """Answer with the Bot API's error shape; a reason code counts it as a refusal in the metrics."""
        if reason:
            self.metrics.refused(self.client.name, reason)
        await _send(send, *_error(status, description))
        return status

    async def _handle(self, scope: Scope, receive: Receive, send: Send, log: dict) -> int:
        path = scope.get("path", "")
        http_method = scope.get("method", "")
        api = _API.fullmatch(path)
        file = None if api else _FILE.fullmatch(path)
        if not api and not file:
            return await self._refuse(send, 404, "Not Found: use http://<proxy>/<bot>/bot<token>/<method>", "other")
        bot, token = (api or file).group(1), (api or file).group(2)
        method = api.group(3) if api else "file"
        log["method"] = method
        if not self._authenticated(token):
            other = any(hmac.compare_digest(hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest(),
                                            c.token_sha256) for c in self.settings.clients.values())
            return await self._refuse(send, 401, "Unauthorized: not this socket's telegram-proxy client token",
                                      "wrong_socket" if other else "bad_token")
        log["bot"] = bot
        grant: Optional[Grant] = self.client.grants.get(bot)
        if grant is None:
            logger.warning("client=%s refused bot=%s (not its bot)", self.client.name, bot)
            return await self._refuse(send, 403, f"Forbidden: client {self.client.name} may not use bot {bot}",
                                      "bot_not_allowed")
        if http_method not in ("GET", "POST"):
            return await self._refuse(send, 405, "Method Not Allowed: GET or POST", "other")
        real = self.settings.bots.get(bot, "")
        if file:
            return await self._file(send, grant, real, file.group(3), http_method)

        lower = method.lower()
        if not grant.allows_method(lower):
            return await self._refuse(send, 403, f"Forbidden: method {method} is not allowed for client "
                                                 f"{self.client.name} on bot {bot}",
                                      "method_forbidden" if never_allowed(lower) else "method_not_allowed")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        try:
            declared = int(headers.get("content-length", "0") or 0)
        except ValueError:
            return await self._refuse(send, 400, "Bad Request: bad Content-Length", "other")
        if declared > self.settings.max_body:
            return await self._refuse(send, 413, "Request Entity Too Large", "body_too_large")
        try:
            body = await _read_body(receive, self.settings.max_body)
        except ValueError:
            return await self._refuse(send, 413, "Request Entity Too Large", "body_too_large")
        if body is None:
            return 499
        query = scope.get("query_string", b"")
        ctype = headers.get("content-type", "")
        try:
            found = P.read(query, ctype, body)
            chats = P.chat_ids(found)
            timeout = P.poll_timeout(found) if lower == "getupdates" else None
        except P.BadParams as exc:
            return await self._refuse(send, 400, f"Bad Request: {exc}",
                                      "duplicate_param" if "more than once" in str(exc) else "other")
        if chats:
            log["chat"] = ",".join(chats)
        for chat in chats:
            if not grant.allows_chat(chat):
                logger.warning("client=%s bot=%s refused chat=%s", self.client.name, bot, chat)
                return await self._refuse(send, 403, f"Forbidden: chat {chat} is not allowed for client "
                                                     f"{self.client.name} on bot {bot}",
                                      "chat_not_allowed")
        if "inline_message_id" in found and grant.chats is not None:
            # An inline message's chat is unknown here, so it cannot be checked.
            return await self._refuse(send, 403, "Forbidden: inline messages need chats \"*\"", "chat_not_allowed")
        if timeout is not None and timeout > self.settings.poll_timeout_max:
            return await self._refuse(send, 400, f"Bad Request: timeout above "
                                                 f"{self.settings.poll_timeout_max} s", "poll_timeout")
        if not real:
            return await self._refuse(send, 503, f"Service Unavailable: bot {bot} has no token on this machine", "other")

        url = f"{UPSTREAM}/bot{real}/{method}"
        if query:
            url += "?" + query.decode("latin-1")
        out = {"accept-encoding": "identity"}
        if ctype:
            out["content-type"] = ctype
        try:
            response = await self.http.request(http_method, url, content=body, headers=out)
        except httpx.TimeoutException:
            self.metrics.upstream_error(bot)
            return await self._refuse(send, 504, "Gateway Timeout: Telegram did not answer in time")
        except httpx.HTTPError as exc:
            self.metrics.upstream_error(bot)
            logger.error("client=%s bot=%s upstream error: %s", self.client.name, bot, type(exc).__name__)
            return await self._refuse(send, 502, "Bad Gateway: Telegram unreachable")
        answer = response.content
        if len(answer) > MAX_ANSWER:
            return await self._refuse(send, 502, "Bad Gateway: answer too large")
        if response.status_code != 200 and len(answer) <= 65536:
            # Peek only (what is relayed stays untouched): Telegram's own ok:false answers.
            try:
                parsed = json.loads(answer)
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    self.metrics.telegram_error(bot, parsed.get("error_code"))
            except ValueError:
                pass
        if real.encode() in answer:
            # Never seen in practice; the client must not learn the real token either way.
            answer = answer.replace(real.encode(), b"<token>")
        await _send(send, response.status_code, answer, response.headers.get("content-type", "application/json"))
        return response.status_code

    async def _file(self, send: Send, grant: Grant, real: str, file_path: str, http_method: str) -> int:
        if not grant.files:
            return await self._refuse(send, 403, f"Forbidden: file downloads are not allowed for client "
                                                 f"{self.client.name} on bot {grant.bot}", "method_not_allowed")
        if http_method != "GET":
            return await self._refuse(send, 405, "Method Not Allowed: GET", "other")
        if any(not _FILE_SEGMENT.fullmatch(s) or s in (".", "..") for s in file_path.split("/")):
            return await self._refuse(send, 400, "Bad Request: bad file path", "other")
        if not real:
            return await self._refuse(send, 503, f"Service Unavailable: bot {grant.bot} has no token on this machine", "other")
        try:
            request = self.http.build_request("GET", f"{UPSTREAM}/file/bot{real}/{file_path}",
                                              headers={"accept-encoding": "identity"})
            response = await self.http.send(request, stream=True)
        except httpx.TimeoutException:
            self.metrics.upstream_error(grant.bot)
            return await self._refuse(send, 504, "Gateway Timeout: Telegram did not answer in time")
        except httpx.HTTPError as exc:
            self.metrics.upstream_error(grant.bot)
            logger.error("client=%s bot=%s upstream error: %s", self.client.name, grant.bot, type(exc).__name__)
            return await self._refuse(send, 502, "Bad Gateway: Telegram unreachable")
        try:
            headers = [(b"content-type", response.headers.get("content-type", "application/octet-stream").encode())]
            if "content-length" in response.headers:
                headers.append((b"content-length", response.headers["content-length"].encode()))
            await send({"type": "http.response.start", "status": response.status_code, "headers": headers})
            async for chunk in response.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        except httpx.HTTPError as exc:
            logger.error("client=%s bot=%s download broke: %s", self.client.name, grant.bot, type(exc).__name__)
            await send({"type": "http.response.body", "body": b""})
        finally:
            await response.aclose()
        return response.status_code


def setup_logging(secrets: Iterable[str]) -> None:
    logging.basicConfig(level=os.environ.get("TELEGRAM_PROXY_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO, and the URL holds the real token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    flt = RedactFilter(secrets)
    for handler in logging.getLogger().handlers:
        handler.addFilter(flt)


async def serve(settings: Settings) -> None:
    import uvicorn

    metrics = Metrics(settings)
    servers = []
    for client in settings.clients.values():
        sock = Path(client.socket)
        if sock.is_socket():
            sock.unlink()  # left over from a previous run
        app = TelegramProxy(settings, client.name, metrics=metrics)
        servers.append(uvicorn.Server(uvicorn.Config(
            app, uds=str(sock), log_level="warning", access_log=False, proxy_headers=False,
            server_header=False, date_header=False, log_config=None)))
    # The socket's own mode does not matter (uvicorn makes it 0666): access is
    # decided by its directory, 0750 telegram-proxy:telegram-proxy plus an ACL for the client's account.
    writer = asyncio.create_task(metrics.run())  # no-op without metrics_file; writes once more when cancelled
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


def main() -> None:
    setup_logging(())  # before loading: a missing token file is logged already
    settings = load(os.environ.get("TELEGRAM_PROXY_CONFIG", "/etc/telegram-proxy/config.json"))
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactFilter(settings.secrets()))
    for name, token in settings.bots.items():
        if token and not TOKEN_SHAPE.fullmatch(token):
            logger.warning("bot %s: token file does not look like a bot token", name)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
