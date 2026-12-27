"""llm-proxy: LLM APIs for agents without handing them the keys.

Runs as its own system user and listens on a Unix socket only; who may connect
is decided by the socket directory (the container runner's group). Each
upstream has a path prefix, its own key and its own rules:

    /deepinfra/v1/openai/...   DeepInfra: only listed models, chat + model list
    /openrouter/api/v1/...     OpenRouter: listed aliases, and pin_models at any one
                               host ("<model>@<host tag>")
    /gpu/v1/...                a model server on another of your machines (Tailscale):
                               any path, bodies streamed (audio uploads of any size)
    /deepseek/...              DeepSeek API: only listed paths
    /local/...                 llama-swap on the same machine, over a Unix socket

Clients (optional ``clients`` in the config): every request must carry
``Authorization: Bearer <client token>``; the config holds only the SHA-256 of
each token and the upstreams that client may use. No token or an unknown one
answers 401, an upstream outside the client's list 403. Telemetry records the
client with every row. Without ``clients`` anyone who can open the socket may
use every upstream.

The client's Authorization header is always dropped and replaced by the
upstream's key, so a client never sees a key.

Service tiers (DeepInfra ``service_tier`` in the request body: "flex" is
cheaper, "priority" dearer): every client has ``service_tiers`` (default only
["default"]); on an upstream that checks models, a body naming a tier outside the
client's list answers 403 and is never sent. The proxy never changes the tier:
the client is billed (telemetry) for what its answer's ``service_tier`` says was
used, and the answer reaches the client unchanged. A configured
``x-deepinfra-service-tier`` header is not sent when the body names a tier (the
body wins at DeepInfra anyway; this keeps the two from ever disagreeing). A
different tier in the answer than the one asked for is logged as a warning.

Configuration: a JSON file (LLM_PROXY_CONFIG, default /etc/llm-proxy/config.json)

    {
      "socket": "/run/llm-proxy/llm-proxy.sock",
      "keys_dir": "/var/lib/agent-vault/grants/llm-proxy",
      "upstreams": [
        {"name": "deepinfra", "prefix": "/deepinfra/v1/openai",
         "base_url": "https://api.deepinfra.com/v1/openai", "key": "DEEPINFRA_API_KEY",
         "models": ["deepseek-ai/DeepSeek-V4-Flash"], "routes": ["chat/completions", "models"],
         "headers": {"x-deepinfra-service-tier": "default"}},
        {"name": "gpu", "prefix": "/gpu/v1", "base_url": "http://100.64.0.10:8180/v1",
         "key": "GPU_API_KEY", "routes": ["*"], "stream_body": true},
        {"name": "local", "prefix": "/local", "base_url": "unix:/var/lib/agent-workstation/sockets/llama-swap/llama-swap.sock",
         "routes": ["v1/chat/completions", "v1/models", "v1/audio/transcriptions", "health"],
         "stream_body": true, "include_usage": true}
      ],
      "clients": {"opencode": {"token_sha256": "<hex>", "upstreams": ["deepinfra", "gpu", "local"]},
                  "orchestrator": {"token_sha256": "<hex>", "upstreams": ["deepinfra"],
                           "service_tiers": ["default", "flex"]}},
      "telemetry": {"db": "/var/lib/llm-proxy/telemetry.db", ...},  # optional, see telemetry.py
      "metrics_file": "/var/lib/prometheus-node-exporter/llm-proxy.prom"  # optional, see metrics.py
    }
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from .metrics import Metrics, is_uncounted, load_metrics_config
from .telemetry import DEFAULT_TIER, Record, Telemetry, UsageWatcher

logger = logging.getLogger("llm_proxy")

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]

# Response headers that describe the upstream connection, not the payload.
_HOP_BY_HOP = {
    "connection", "keep-alive", "transfer-encoding", "content-length",
    "content-encoding", "server", "date", "set-cookie",
}
# Request headers passed on to the upstream; everything else (Authorization,
# cookies, forwarding headers) is dropped.
_PASS_REQUEST = {"content-type", "accept"}
# Where OpenRouter sends a request. A pinned model or an alias decides that, the client's other
# "provider" fields (data_collection, zdr, max_price, ...) stay.
_ROUTING = ("order", "only", "ignore", "sort", "allow_fallbacks")
# Tools that the client runs itself. A provider runs, and bills, every other type.
_CLIENT_TOOLS = ("function", "custom")
# Anthropic's own tool types that the client runs too; they end in a version, such as bash_20250124.
_CLIENT_TOOL = re.compile(r"(?:bash|text_editor|computer|memory|browser_toolset)_[a-z0-9_]+")
_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")
_TAILNET = ipaddress.ip_network("100.64.0.0/10")
# An OpenRouter host tag: "wafer", "wafer/nvfp4", "alibaba/us-east-1".
_TIER_HEADER = "x-deepinfra-service-tier"
_TIER = re.compile(r"^[a-z][a-z_-]*$")
_PIN_TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}(/[a-z0-9][a-z0-9._-]{0,40})?$")


class ConfigError(RuntimeError):
    pass


class DuplicateKey(ValueError):
    pass


def _no_duplicates(pairs) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise DuplicateKey
    return out


def _routed(body: dict, model: str, extra: dict) -> dict:
    """The body for a pinned model or an alias: its fields win, the client's privacy settings stay."""
    out = {**body, **extra, "model": model}
    mine, theirs = extra.get("provider"), body.get("provider")
    if isinstance(mine, dict) and isinstance(theirs, dict):
        out["provider"] = {**{k: v for k, v in theirs.items() if k not in _ROUTING}, **mine}
    return out


def _server_side(body: dict) -> str:
    """The field that makes the provider run something itself, or ""."""
    if body.get("web_search_options") is not None:      # {} also turns the search on
        return "web_search_options"
    for name in ("preset", "plugins", "mcp_servers"):   # Anthropic calls the mcp_servers itself
        if body.get(name):
            return name
    tools = body.get("tools") or []
    if not isinstance(tools, list) or not all(isinstance(t, dict) and _client_tool(t.get("type", "function"))
                                              for t in tools):
        return "tools"
    return ""


def _client_tool(kind: object) -> bool:
    return isinstance(kind, str) and (kind in _CLIENT_TOOLS or _CLIENT_TOOL.fullmatch(kind) is not None)


@dataclass
class Upstream:
    name: str
    prefix: str
    base_url: str
    key: str = ""                  # loaded from keys_dir/<key name>; "" = not configured
    key_name: str = ""
    models: List[str] = field(default_factory=list)   # empty = no model check
    routes: List[str] = field(default_factory=lambda: ["*"])
    headers: Dict[str, str] = field(default_factory=dict)
    max_body: int = 8 * 1024 * 1024
    stream_body: bool = False
    # Unix socket of a local upstream (base_url "unix:/path"); requests go to http://<name>/...
    uds: str = ""
    # Add stream_options.include_usage to streamed chat requests, so local
    # answers report their tokens to telemetry like the paid ones.
    include_usage: bool = False
    # A key-less upstream (llama-swap on the same machine): no Authorization sent.
    keyless: bool = False
    # Extra model ids clients may use: alias -> {"model": real id, "body": {extra top-level fields}}.
    # E.g. "z-ai/glm-5.3-flash@relace" pins OpenRouter's provider and names it in the id.
    aliases: Dict[str, dict] = field(default_factory=dict)
    # Models a client may pin to ANY one OpenRouter host: "<model>@<host tag>"
    # (e.g. "z-ai/glm-5.3-flash@wafer/nvfp4"). The model list stays the cost
    # guard; the client names the host and it never falls back.
    pin_models: List[str] = field(default_factory=list)

    def pinned(self, model: object) -> Optional[dict]:
        """'<pin model>@<tag>' -> {"model", "body"} like an alias; None otherwise."""
        if not isinstance(model, str) or "@" not in model:
            return None
        base, tag = model.rsplit("@", 1)
        if base not in self.pin_models or not _PIN_TAG.fullmatch(tag):
            return None
        return {"model": base, "body": {"provider": {"order": [tag], "allow_fallbacks": False}}}

    # Let requests use what the provider runs itself (OpenRouter's presets, plugins and server tools). They
    # can call, and bill, models that are not in the list.
    server_tools: bool = False

    def allows(self, sub_path: str) -> bool:
        return "*" in self.routes or sub_path in self.routes

    @property
    def model_ids(self) -> List[str]:
        return self.models + [a for a in self.aliases if a not in self.models]

    @property
    def checks_models(self) -> bool:
        return bool(self.model_ids or self.pin_models)


@dataclass
class Client:
    name: str
    token_sha256: str
    upstreams: List[str]
    # DeepInfra service tiers the client may ask for in the request body (priority only when listed).
    service_tiers: List[str] = field(default_factory=lambda: [DEFAULT_TIER])


def _check_base_url(name: str, url: str) -> str:
    if url.startswith("unix:"):
        if not url[5:].startswith("/"):
            raise ConfigError(f"{name}: unix: base_url needs an absolute socket path")
        return url
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url.rstrip("/")
    if parts.scheme == "http" and parts.hostname:
        # Plain HTTP only inside the tailnet (WireGuard encrypts it there).
        try:
            if ipaddress.ip_address(parts.hostname) in _TAILNET:
                return url.rstrip("/")
        except ValueError:
            pass
    raise ConfigError(f"{name}: base_url must be https://, or http:// to a 100.64.0.0/10 tailnet address")


def _aliases(name: str, raw: object) -> Dict[str, dict]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: aliases must be a mapping")
    out = {}
    for alias, spec in raw.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("model"), str) or not spec["model"]:
            raise ConfigError(f"{name}: alias {alias!r} needs a model")
        body = spec.get("body", {})
        if not isinstance(body, dict) or "model" in body:
            raise ConfigError(f"{name}: alias {alias!r}: body must be a mapping without 'model'")
        out[str(alias)] = {"model": spec["model"], "body": body}
    return out


def load_clients(path: str, upstream_names: List[str]) -> Optional[Dict[str, Client]]:
    """The ``clients`` key: name -> Client; None when absent (no client tokens)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "clients" not in data:
        return None
    raw = data["clients"]
    if not isinstance(raw, dict):
        raise ConfigError("clients must be a mapping; leave the key out to accept every caller without a token")
    clients = {}
    for name, spec in raw.items():
        digest = str((spec or {}).get("token_sha256", "")).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"client {name}: token_sha256 must be 64 hex characters")
        ups = [str(u) for u in spec.get("upstreams") or []]
        unknown = [u for u in ups if u not in upstream_names]
        if unknown:
            raise ConfigError(f"client {name}: unknown upstreams {unknown}")
        tiers = spec.get("service_tiers", [DEFAULT_TIER])
        if (not isinstance(tiers, list) or not tiers
                or not all(isinstance(t, str) and _TIER.fullmatch(t) for t in tiers)):
            raise ConfigError(f"client {name}: service_tiers must be a non-empty list of tier names "
                              f"(lower case, e.g. [\"default\", \"flex\"])")
        clients[str(name)] = Client(name=str(name), token_sha256=digest, upstreams=ups,
                                    service_tiers=list(dict.fromkeys(tiers)))
    return clients


def load_config(path: str) -> tuple[str, List[Upstream]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    keys_dir = Path(data.get("keys_dir", "/var/lib/agent-vault/grants/llm-proxy"))
    upstreams: List[Upstream] = []
    prefixes = set()
    for raw in data.get("upstreams") or []:
        name = str(raw["name"])
        prefix = "/" + str(raw["prefix"]).strip("/")
        if prefix in prefixes or not all(_SEGMENT.fullmatch(s) for s in prefix.strip("/").split("/")):
            raise ConfigError(f"{name}: bad or duplicate prefix {prefix!r}")
        prefixes.add(prefix)
        if not isinstance(raw.get("server_tools", False), bool):
            raise ConfigError(f"{name}: server_tools must be true or false")
        # An empty list reads like "nothing", but no list means "everything": never guess.
        for key in ("routes", "models", "aliases", "pin_models"):
            if key in raw and not raw[key]:
                raise ConfigError(f"{name}: {key} is empty; list what is allowed, or leave {key} out")
        headers = {str(k): str(v) for k, v in (raw.get("headers") or {}).items()}
        if any(k.lower() == "authorization" for k in headers):
            raise ConfigError(f"{name}: Authorization is set by the proxy itself")
        key_name = str(raw.get("key", ""))
        base_url = _check_base_url(name, str(raw["base_url"]))
        key = ""
        if key_name:
            try:
                key = (keys_dir / key_name).read_text(encoding="utf-8").strip()
            except OSError:
                logger.warning("%s: key %s not available; this upstream answers 503", name, key_name)
        uds = base_url[5:] if base_url.startswith("unix:") else ""
        upstreams.append(Upstream(
            name=name, prefix=prefix, base_url=(f"http://{name}" if uds else base_url), uds=uds,
            keyless=bool(uds) and not key_name, include_usage=bool(raw.get("include_usage", False)),
            key=key, key_name=key_name,
            models=[str(m) for m in raw.get("models") or []],
            routes=[str(r).strip("/") for r in raw.get("routes") or ["*"]],
            headers=headers,
            max_body=int(raw.get("max_body", 8 * 1024 * 1024)),
            stream_body=bool(raw.get("stream_body", False)),
            aliases=_aliases(name, raw.get("aliases") or {}),
            pin_models=[str(m) for m in raw.get("pin_models") or []],
            server_tools=raw.get("server_tools", False),
        ))
    if not upstreams:
        raise ConfigError("no upstreams configured")
    return str(data.get("socket", "/run/llm-proxy/llm-proxy.sock")), upstreams


def load_telemetry(path: str) -> Optional[Telemetry]:
    """The ``telemetry`` key of the config; None when absent (telemetry off)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return Telemetry.from_config(data.get("telemetry"))


async def _send_json(send: Send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def _error(message: str, kind: str = "invalid_request_error") -> dict:
    # Same shape as OpenAI errors, so clients show the message.
    return {"error": {"message": message, "type": kind}}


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


async def _stream_body(receive: Receive) -> AsyncIterator[bytes]:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        chunk = message.get("body", b"")
        if chunk:
            yield chunk
        if not message.get("more_body"):
            return


def _bearer(headers: Dict[str, str]) -> str:
    value = headers.get("authorization", "")
    return value[7:].strip() if value[:7].lower() == "bearer " else ""


def _with_usage(raw: bytes) -> bytes:
    """stream_options.include_usage on a streamed chat request (body otherwise unchanged)."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    if not isinstance(body, dict) or not body.get("stream"):
        return raw
    opts = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
    if opts.get("include_usage"):
        return raw
    return json.dumps({**body, "stream_options": {**opts, "include_usage": True}}).encode()


class LLMProxy:
    def __init__(self, upstreams: List[Upstream], client: Optional[httpx.AsyncClient] = None,
                 telemetry: Optional[Telemetry] = None, clients: Optional[Dict[str, Client]] = None,
                 metrics: Optional[Metrics] = None):
        # Longest prefix first, so /gpu/v1 never shadows a longer one.
        self.upstreams = sorted(upstreams, key=lambda u: len(u.prefix), reverse=True)
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=15.0))
        # Upstreams on a Unix socket get their own client (a transport per socket),
        # unless a test passed one client for everything.
        self._uds_clients: Dict[str, httpx.AsyncClient] = {}
        if client is None:
            for up in self.upstreams:
                if up.uds:
                    self._uds_clients[up.name] = httpx.AsyncClient(
                        transport=httpx.AsyncHTTPTransport(uds=up.uds),
                        timeout=httpx.Timeout(7200.0, connect=15.0))
        self.telemetry = telemetry
        self.clients = clients
        self.metrics = metrics or Metrics(self.upstreams, clients, telemetry)

    def _client_for(self, up: Upstream) -> httpx.AsyncClient:
        return self._uds_clients.get(up.name, self.client)

    def _authenticate(self, headers: Dict[str, str]) -> Optional[Client]:
        token = _bearer(headers)
        if not token or not self.clients:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        for c in self.clients.values():
            if hmac.compare_digest(c.token_sha256, digest):
                return c
        return None

    async def _record(self, rec: Record) -> None:
        # Telemetry never breaks proxying: a failed write is only logged.
        try:
            await asyncio.to_thread(self.telemetry.write, rec)
        except Exception as exc:  # noqa: BLE001
            logger.warning("telemetry write failed: %s", exc)
        finally:
            # Counted even when the DB write failed (the price is set before the insert).
            try:
                self.metrics.observe(rec)
            except Exception:  # noqa: BLE001 - metrics never break a request
                logger.warning("metrics not updated")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        method = scope.get("method", "")
        for up in self.upstreams:
            if path == up.prefix or path.startswith(up.prefix + "/"):
                await self._counted(up, path[len(up.prefix):].strip("/"), method, scope, receive, send)
                return
        await _send_json(send, 404, _error("not found", "not_found"))

    async def _counted(self, up: Upstream, sub: str, method: str, scope: Scope,
                       receive: Receive, send: Send) -> None:
        """_handle, plus one count in requests_total with the status that was returned."""
        ctx: dict = {}
        status = {"code": 500}

        async def counting_send(message: dict) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self._handle(up, sub, method, scope, receive, counting_send, ctx)
        finally:
            if not is_uncounted(method, sub):
                try:
                    rec = ctx.get("rec")
                    model = ctx.get("model") or (rec.model if rec is not None else None)
                    self.metrics.request(up.name, sub, model, ctx.get("client"), status["code"])
                except Exception:  # noqa: BLE001 - metrics never break a request
                    logger.warning("metrics not updated")

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        writer = None
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                # No-op without metrics_file; writes once more when cancelled.
                writer = asyncio.create_task(self.metrics.run())
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                if writer is not None:
                    writer.cancel()
                    await asyncio.gather(writer, return_exceptions=True)
                await self.client.aclose()
                for c in self._uds_clients.values():
                    await c.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _handle(self, up: Upstream, sub: str, method: str, scope: Scope,
                      receive: Receive, send: Send, ctx: Optional[dict] = None) -> None:
        ctx = {} if ctx is None else ctx
        segments = sub.split("/") if sub else []
        if any(not _SEGMENT.fullmatch(s) or s in (".", "..") for s in segments) or not up.allows(sub):
            await _send_json(send, 404, _error("not found", "not_found"))
            return
        if method not in ("GET", "POST"):
            await _send_json(send, 405, _error("method not allowed"))
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers") or []}
        client_name = None
        who: Optional[Client] = None
        if self.clients is not None:
            who = self._authenticate(headers)
            if who is None:
                await _send_json(send, 401, _error("a valid llm-proxy client token is required "
                                                   "(Authorization: Bearer <token>)", "authentication_error"))
                return
            if up.name not in who.upstreams:
                logger.warning("client %s refused upstream %s", who.name, up.name)
                await _send_json(send, 403, _error(f"client {who.name!r} may not use {up.name}; allowed: "
                                                   f"{', '.join(who.upstreams)}", "permission_error"))
                return
            client_name = who.name
            ctx["client"] = client_name
        if up.model_ids and sub == "models" and method == "GET":
            await _send_json(send, 200, {"object": "list", "data": [
                {"id": m, "object": "model", "owned_by": up.name} for m in up.model_ids]})
            return
        if not up.key and not up.keyless:
            await _send_json(send, 503, _error(f"{up.name}: key not configured on the workstation", "api_error"))
            return

        content = None
        model = None
        tier_requested: Optional[str] = None
        is_json = headers.get("content-type", "").split(";")[0].strip() == "application/json"
        if method == "POST":
            if up.stream_body and not up.checks_models and not is_json:
                # Audio uploads and anything else that is not JSON: streamed, any size.
                content = _stream_body(receive)
            else:
                try:
                    raw = await _read_body(receive, up.max_body)
                except ValueError:
                    await _send_json(send, 413, _error("request too large"))
                    return
                if raw is None:
                    return
                if up.checks_models:
                    try:
                        body = json.loads(raw, object_pairs_hook=_no_duplicates)
                    except DuplicateKey:
                        # The provider might read the other one, for example another model.
                        await _send_json(send, 400, _error("a JSON key is given twice"))
                        return
                    except (ValueError, RecursionError):
                        await _send_json(send, 400, _error("body is not JSON"))
                        return
                    model = body.get("model") if isinstance(body, dict) else None
                    ctx["model"] = model
                    asked = body.get("service_tier") if isinstance(body, dict) else None
                    if asked is not None:
                        # Never changed silently: refuse what this client may not ask for, so it is
                        # always billed for the tier it requested (and priority is never an accident).
                        allowed = who.service_tiers if who is not None else [DEFAULT_TIER]
                        if not isinstance(asked, str) or asked not in allowed:
                            logger.warning("%s: client %s refused service_tier %r", up.name, client_name, asked)
                            await _send_json(send, 403, _error(
                                f"service_tier {asked!r} is not allowed for client {client_name!r}; "
                                f"allowed: {', '.join(allowed)}", "permission_error"))
                            return
                    if isinstance(body, dict) and "models" in body:
                        # OpenRouter's own fallback list would route around the model list and the
                        # pinned host: never accepted, whatever "model" says.
                        logger.warning("%s: client %s refused the models field", up.name, client_name)
                        await _send_json(send, 403, _error(
                            "the 'models' field (OpenRouter fallbacks) is not allowed here; "
                            "send one allowed 'model'", "permission_error"))
                        return
                    server_side = _server_side(body) if isinstance(body, dict) and not up.server_tools else ""
                    if server_side:
                        logger.warning("%s: client %s refused %s", up.name, client_name, server_side)
                        await _send_json(send, 403, _error(
                            f"{server_side!r}: what the provider runs itself is not allowed here "
                            "(server_tools in the proxy's settings); function tools are", "permission_error"))
                        return
                    pin = up.pinned(model) if isinstance(model, str) and model not in up.aliases else None
                    if pin is not None:
                        # The pinned id stays in logs and telemetry (it names the host).
                        body = _routed(body, pin["model"], pin["body"])
                        raw = json.dumps(body).encode()
                    elif model not in up.model_ids:
                        logger.warning("%s: refused model %r", up.name, model)
                        await _send_json(send, 403, _error(
                            f"model {model!r} is not allowed here; allowed: "
                            + ", ".join(up.model_ids + [f"{m}@<host>" for m in up.pin_models]), "permission_error"))
                        return
                    alias = up.aliases.get(model)
                    if alias is not None:
                        # The alias id stays in logs and telemetry; the upstream gets the
                        # real id plus the alias's fields (they win over the client's).
                        body = _routed(body, alias["model"], alias["body"])
                        raw = json.dumps(body).encode()
                    if isinstance(body.get("service_tier"), str):
                        tier_requested = body["service_tier"]
                elif self.telemetry is not None:
                    # Telemetry only: the model name, for pricing. Never refuses.
                    try:
                        body = json.loads(raw) if raw else None
                    except (ValueError, RecursionError):
                        body = None
                    if isinstance(body, dict) and isinstance(body.get("model"), str):
                        model = body["model"]
                        ctx["model"] = model
                if up.include_usage and is_json:
                    raw = _with_usage(raw)
                content = raw

        out = {k: v for k, v in headers.items() if k in _PASS_REQUEST}
        # A tier in the body wins at DeepInfra; do not send a header that could say otherwise.
        out.update({k: v for k, v in up.headers.items() if not (tier_requested and k.lower() == _TIER_HEADER)})
        # WHY identity: the body is relayed byte for byte (aiter_raw) and the
        # upstream's content-encoding is not passed on, so a compressed answer
        # would reach the client as unreadable bytes. The socket is local; the
        # bandwidth saving is not worth it.
        out["accept-encoding"] = "identity"
        if up.key:
            out["Authorization"] = f"Bearer {up.key}"
        url = f"{up.base_url}/{sub}" if sub else up.base_url
        query = scope.get("query_string", b"").decode()
        if query:
            url += "?" + query
        rec = (Record(upstream=up.name, route=sub, model=model, client=client_name, tier_requested=tier_requested)
               if self.telemetry is not None and self.telemetry.records(sub) else None)
        ctx["rec"] = rec
        started = time.monotonic()
        http = self._client_for(up)
        try:
            request = http.build_request(method, url, content=content, headers=out)
            response = await http.send(request, stream=True)
        except httpx.HTTPError as exc:
            logger.error("%s: upstream unreachable: %s", up.name, type(exc).__name__)
            await _send_json(send, 502, _error(f"{up.name}: upstream unreachable", "api_error"))
            if rec is not None:
                rec.status = 502
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                await self._record(rec)
            return
        watcher = None
        if rec is not None:
            stream = response.headers.get("content-type", "").startswith("text/event-stream")
            watcher = UsageWatcher(stream=stream, started=started)
        try:
            await send({"type": "http.response.start", "status": response.status_code,
                        "headers": [(k.encode(), v.encode()) for k, v in response.headers.items()
                                    if k.lower() not in _HOP_BY_HOP]})
            async for chunk in response.aiter_raw():
                if watcher is not None:
                    watcher.feed(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        except httpx.HTTPError as exc:
            logger.error("%s: upstream stream broke: %s", up.name, type(exc).__name__)
            await send({"type": "http.response.body", "body": b""})
        finally:
            await response.aclose()
        logger.info("%s %s /%s model=%s client=%s status=%s", up.name, method, sub, model, client_name,
                    response.status_code)
        if rec is not None and watcher is not None:
            rec.status = response.status_code
            try:
                watcher.finish(rec)
            except Exception as exc:  # noqa: BLE001
                logger.warning("telemetry: usage not read: %s", exc)
            billed = rec.tier or DEFAULT_TIER
            if rec.tier_requested and 200 <= response.status_code < 300 and billed != rec.tier_requested:
                # E.g. a model without flex: DeepInfra serves it at the standard price. Booked as billed.
                logger.warning("%s: client %s asked for service_tier %r, the answer says %r (booked as %r)",
                               up.name, client_name, rec.tier_requested, rec.tier, billed)
            await self._record(rec)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=os.environ.get("LLM_PROXY_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config_path = os.environ.get("LLM_PROXY_CONFIG", "/etc/llm-proxy/config.json")
    socket_path, upstreams = load_config(config_path)
    telemetry = load_telemetry(config_path)
    clients = load_clients(config_path, [u.name for u in upstreams])
    cfg = load_metrics_config(config_path)
    metrics = Metrics(upstreams, clients, telemetry, path=cfg["path"], interval=cfg["interval"],
                      name=cfg["name"], db_gauges=cfg["db_gauges"])
    # The socket's own mode does not matter (uvicorn makes it 0666): access is
    # decided by its directory, 0750 llm-proxy:<runner group>.
    uvicorn.run(LLMProxy(upstreams, telemetry=telemetry, clients=clients, metrics=metrics), uds=socket_path, log_level="warning",
                proxy_headers=False, server_header=False, date_header=False)


if __name__ == "__main__":
    main()
