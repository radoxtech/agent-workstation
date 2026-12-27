"""Telemetry: one SQLite row per proxied request.

What is measured, per request: tokens in / cached / out (from the upstream's
own ``usage``), time to first token, duration, output tokens per second, the
cost at the price in force at that moment, and for local upstreams what
the same tokens would have cost at the reference model. DeepSeek search/fetch
calls are counted with their result count and response size; audio
transcriptions with their length when the answer reports it.

WHY the cost is stored per row: prices change; a row keeps the price that was
in force when the request was made, so old history stays at old prices. Prices
carry a ``from`` date (UTC) and the latest one not after the request applies.

Config (the ``telemetry`` key of the proxy config; no ``db`` = telemetry off):

    {"db": "/var/lib/llm-proxy/telemetry.db",
     "local_upstreams": ["gpu"],
     "reference": {"upstream": "deepinfra", "model": "deepseek-ai/DeepSeek-V4-Flash"},
     "prices": [
       {"upstream": "deepinfra", "model": "deepseek-ai/DeepSeek-V4-Flash", "from": "2026-01-01",
        "input": 0.09, "cached": 0.045, "output": 0.18},
       {"upstream": "deepseek", "route": "v1/tools/search", "from": "2026-11-01", "per_request": 0.00075}
     ]}

Token prices are USD per million tokens; ``per_request`` is USD per successful call.
A price may carry a ``tier`` (DeepInfra's service tier: "default" when absent, "flex",
"priority"): a row is priced with the tier the upstream's ANSWER reports (``service_tier``,
for a stream in its last events), not the one the client asked for; an answer without
the field counts as "default". Both are stored (``tier_requested``, ``tier``). A tier
with no price entry leaves the cost unknown (NULL) and is logged, never guessed:
``{"upstream": "deepinfra", "model": "...", "tier": "flex", "from": "2026-12-12",
"input": 0.0784, "cached": 0.0024, "output": 0.2352}``.
A price may have a ``peak`` block with other rates in some UTC hours, e.g. DeepSeek:
``{"hours_utc": ["01:00-04:00", "06:00-10:00"], "weekdays": [1,2,3,4,5], "input": 0.3,
"cached": 0.006, "output": 1.2}`` (Chinese public holidays are not known: on those
weekdays the peak rate is used, a slight overestimate). When the upstream reports
what it charged (OpenRouter's ``usage.cost``), that is stored instead of the table.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger("llm_proxy.telemetry")

# A non-streamed answer is parsed for usage only up to this size; bigger
# answers are relayed untouched and recorded without tokens.
JSON_PARSE_LIMIT = 4 * 1024 * 1024
_SSE_LINE_LIMIT = 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,              -- UTC, ISO 8601
    upstream TEXT NOT NULL,
    route TEXT NOT NULL,
    model TEXT,
    status INTEGER,
    stream INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER,          -- prompt tokens, cached ones included
    cached_tokens INTEGER,
    output_tokens INTEGER,         -- reasoning tokens included
    ttft_ms INTEGER,               -- streamed answers only
    duration_ms INTEGER,
    tok_s REAL,                    -- output tokens / generation time
    cost_usd REAL,                 -- at the price in force at ts; NULL = no price known
    ref_cost_usd REAL,             -- local upstreams: same tokens at the reference model
    results INTEGER,               -- search: number of results
    resp_bytes INTEGER,
    audio_seconds REAL,
    client TEXT,                   -- the llm-proxy client (token) that made the request
    tier_requested TEXT,           -- service_tier the client asked for (request body); NULL = none
    tier TEXT                      -- service_tier the upstream's answer says it used; NULL = not reported
);
CREATE INDEX IF NOT EXISTS requests_ts ON requests (ts);
"""

# Only requests that cost or produce something are recorded; health checks and
# model lists are not. A route matches when it is equal to an entry or ends
# with "/" + entry (local servers often get v1/chat/completions,
# DeepInfra chat/completions).
DEFAULT_RECORD_ROUTES = ("chat/completions", "completions", "embeddings", "audio/transcriptions",
                         "audio/translations", "tools/search", "tools/fetch")

_COLUMNS = ("ts", "upstream", "route", "model", "status", "stream", "input_tokens", "cached_tokens",
            "output_tokens", "ttft_ms", "duration_ms", "tok_s", "cost_usd", "ref_cost_usd", "results",
            "resp_bytes", "audio_seconds", "client", "tier_requested", "tier")


DEFAULT_TIER = "default"
_TIER = re.compile(r"[a-z][a-z_-]*")


class TelemetryConfigError(ValueError):
    pass


@dataclass
class Price:
    upstream: str
    since: str                    # YYYY-MM-DD, UTC
    model: Optional[str] = None
    route: Optional[str] = None
    tier: str = DEFAULT_TIER          # service tier this price is for
    input: float = 0.0
    cached: Optional[float] = None    # None = cached tokens cost the input price
    output: float = 0.0
    per_request: float = 0.0
    peak: Optional["Peak"] = None


@dataclass
class Peak:
    """Higher token prices in given UTC hours on given weekdays (DeepSeek's own API)."""
    hours: List[tuple]            # [(start_minute, end_minute)], UTC
    weekdays: List[int]           # ISO: 1 = Monday ... 7 = Sunday
    input: float
    output: float
    cached: Optional[float] = None

    def covers(self, ts: str) -> bool:
        t = datetime.fromisoformat(ts)
        if t.tzinfo is not None:
            t = t.astimezone(timezone.utc)
        minute = t.hour * 60 + t.minute
        return t.isoweekday() in self.weekdays and any(a <= minute < b for a, b in self.hours)


def _parse_peak(raw: dict) -> Peak:
    hours = []
    for span in raw["hours_utc"]:
        a, b = str(span).split("-")
        to_min = lambda hm: int(hm.split(":")[0]) * 60 + int(hm.split(":")[1])  # noqa: E731
        hours.append((to_min(a), to_min(b)))
    return Peak(hours=hours, weekdays=[int(d) for d in raw.get("weekdays", [1, 2, 3, 4, 5])],
                input=float(raw["input"]), output=float(raw["output"]),
                cached=(float(raw["cached"]) if raw.get("cached") is not None else None))


@dataclass
class Record:
    upstream: str
    route: str
    model: Optional[str] = None
    status: Optional[int] = None
    stream: bool = False
    input_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    ttft_ms: Optional[int] = None
    duration_ms: Optional[int] = None
    tok_s: Optional[float] = None
    cost_usd: Optional[float] = None
    ref_cost_usd: Optional[float] = None
    results: Optional[int] = None
    resp_bytes: int = 0
    audio_seconds: Optional[float] = None
    client: Optional[str] = None
    tier_requested: Optional[str] = None    # service_tier in the request body
    tier: Optional[str] = None              # service_tier in the upstream's answer
    ts: str = ""
    reported_cost: Optional[float] = None   # not stored separately; the upstream's own cost (OpenRouter)
    billable: bool = True         # not stored; False = the upstream reported a failed call


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Telemetry:
    db: str
    prices: List[Price] = field(default_factory=list)
    local_upstreams: List[str] = field(default_factory=list)
    reference: Optional[Dict[str, str]] = None
    clock: object = _utc_now
    record_routes: List[str] = field(default_factory=lambda: list(DEFAULT_RECORD_ROUTES))
    create: bool = True           # False: read only (the report), never touches the schema

    def __post_init__(self) -> None:
        if not self.create:
            return
        Path(self.db).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(SCHEMA)
            # Databases created before the client column existed.
            have = {r[1] for r in con.execute("PRAGMA table_info(requests)")}
            if "client" not in have:
                con.execute("ALTER TABLE requests ADD COLUMN client TEXT")
            # Databases created before the service tier columns existed.
            for column in ("tier_requested", "tier"):
                if column not in have:
                    con.execute(f"ALTER TABLE requests ADD COLUMN {column} TEXT")
        # WHY 0640: the daily report reads it as another account in the
        # file's group (the service's umask would make it 0600).
        os.chmod(self.db, 0o640)

    @classmethod
    def from_config(cls, raw: Optional[dict]) -> Optional["Telemetry"]:
        if not raw or not raw.get("db"):
            return None
        prices = []
        for p in raw.get("prices") or []:
            try:
                since = str(p["from"])
                datetime.strptime(since, "%Y-%m-%d")
                tier = str(p.get("tier", DEFAULT_TIER))
                if not _TIER.fullmatch(tier):
                    raise ValueError(f"bad tier {tier!r}")
                prices.append(Price(
                    upstream=str(p["upstream"]), since=since, tier=tier,
                    model=p.get("model"), route=(str(p["route"]).strip("/") if p.get("route") else None),
                    input=float(p.get("input", 0)), output=float(p.get("output", 0)),
                    cached=(float(p["cached"]) if p.get("cached") is not None else None),
                    per_request=float(p.get("per_request", 0)),
                    peak=(_parse_peak(p["peak"]) if p.get("peak") else None),
                ))
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                raise TelemetryConfigError(f"telemetry price {p!r}: {exc}") from exc
            if not prices[-1].model and not prices[-1].route:
                raise TelemetryConfigError(f"telemetry price {p!r}: needs model or route")
        ref = raw.get("reference")
        if ref is not None and not (isinstance(ref, dict) and ref.get("upstream") and ref.get("model")):
            raise TelemetryConfigError("telemetry reference needs upstream and model")
        routes = raw.get("record_routes")
        return cls(db=str(raw["db"]), prices=prices,
                   local_upstreams=[str(u) for u in raw.get("local_upstreams") or []], reference=ref,
                   record_routes=([str(r).strip("/") for r in routes] if routes is not None
                                  else list(DEFAULT_RECORD_ROUTES)))

    def records(self, route: str) -> bool:
        return any(route == r or route.endswith("/" + r) for r in self.record_routes)

    def _connect(self) -> sqlite3.Connection:
        if not self.create:
            return sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)
        return sqlite3.connect(self.db, timeout=5)

    # --- prices -----------------------------------------------------------

    def price_for(self, upstream: str, day: str, model: Optional[str] = None,
                  route: Optional[str] = None, tier: str = DEFAULT_TIER) -> Optional[Price]:
        best = None
        for p in self.prices:
            if p.upstream != upstream or p.since > day or p.tier != tier:
                continue
            if (model is not None and p.model == model) or (route is not None and p.route == route):
                if best is None or p.since > best.since:
                    best = p
        return best

    @staticmethod
    def _token_cost(p: Price, rec: Record) -> Optional[float]:
        if rec.input_tokens is None and rec.output_tokens is None:
            return None
        rates = p.peak if p.peak is not None and rec.ts and p.peak.covers(rec.ts) else p
        inp = rec.input_tokens or 0
        cached = min(rec.cached_tokens or 0, inp)
        cached_price = rates.input if rates.cached is None else rates.cached
        return ((inp - cached) * rates.input + cached * cached_price + (rec.output_tokens or 0) * rates.output) / 1e6

    def price(self, rec: Record) -> None:
        day = rec.ts[:10]
        ok = rec.status is not None and 200 <= rec.status < 300
        route_price = self.price_for(rec.upstream, day, route=rec.route)
        if route_price is not None and route_price.per_request:
            # Search/fetch: billed per successful request only.
            rec.cost_usd = route_price.per_request if ok and rec.billable else 0.0
            return
        if rec.upstream in self.local_upstreams:
            rec.cost_usd = 0.0 if rec.output_tokens is not None or rec.input_tokens is not None else None
            if self.reference:
                ref = self.price_for(self.reference["upstream"], day, model=self.reference["model"])
                if ref is not None:
                    rec.ref_cost_usd = self._token_cost(ref, rec)
            return
        if rec.reported_cost is not None:
            # What the upstream says it charged (OpenRouter) beats the table.
            rec.cost_usd = rec.reported_cost
            return
        if rec.model:
            # The tier the ANSWER reports is what was billed; no field = the standard tier.
            tier = rec.tier or DEFAULT_TIER
            p = self.price_for(rec.upstream, day, model=rec.model, tier=tier)
            if p is not None:
                rec.cost_usd = self._token_cost(p, rec)
            elif tier != DEFAULT_TIER:
                logger.warning("no %s price for %s %s: cost unknown", tier, rec.upstream, rec.model)

    # --- writing ----------------------------------------------------------

    def write(self, rec: Record) -> None:
        if not rec.ts:
            rec.ts = self.clock().isoformat(timespec="seconds")
        self.price(rec)
        with self._connect() as con:
            con.execute(f"INSERT INTO requests ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                        [int(getattr(rec, c)) if c == "stream" else getattr(rec, c) for c in _COLUMNS])

    # --- reading (daily report) ---------------------------------------------

    @staticmethod
    def _has_client(con: sqlite3.Connection) -> bool:
        return "client" in {r[1] for r in con.execute("PRAGMA table_info(requests)")}

    def summary(self, since: str, until: str) -> dict:
        """Totals for ts in [since, until), grouped by upstream and model."""
        with self._connect() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute("""
                SELECT upstream, COALESCE(model, route) AS model, COUNT(*) AS requests,
                       SUM(status BETWEEN 200 AND 299) AS ok,
                       SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(cost_usd) AS cost_usd, SUM(ref_cost_usd) AS ref_cost_usd,
                       AVG(tok_s) AS avg_tok_s, AVG(ttft_ms) AS avg_ttft_ms,
                       SUM(results) AS results, SUM(resp_bytes) AS resp_bytes,
                       SUM(audio_seconds) AS audio_seconds,
                       SUM(route LIKE '%audio/%' AND status BETWEEN 200 AND 299) AS audio_files
                FROM requests WHERE ts >= ? AND ts < ?
                GROUP BY upstream, COALESCE(model, route) ORDER BY upstream, model
            """, (since, until)).fetchall()
            by_client = con.execute("""
                SELECT COALESCE(client, '-') AS client, upstream, COUNT(*) AS requests,
                       SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens,
                       SUM(output_tokens) AS output_tokens, SUM(cost_usd) AS cost_usd,
                       SUM(ref_cost_usd) AS ref_cost_usd, SUM(audio_seconds) AS audio_seconds,
                       SUM(route LIKE '%audio/%' AND status BETWEEN 200 AND 299) AS audio_files
                FROM requests WHERE ts >= ? AND ts < ?
                GROUP BY COALESCE(client, '-'), upstream ORDER BY client, upstream
            """, (since, until)).fetchall() if self._has_client(con) else []
        groups = [dict(r) for r in rows]
        return {
            "since": since, "until": until, "groups": groups,
            # Per client and upstream: tokens for paid and local models alike, audio minutes.
            "clients": [dict(r) for r in by_client],
            "requests": sum(g["requests"] for g in groups),
            "cost_usd": round(sum(g["cost_usd"] or 0 for g in groups), 6),
            "local_savings_usd": round(sum(g["ref_cost_usd"] or 0 for g in groups), 6),
        }


class UsageWatcher:
    """Reads usage from an answer while it is relayed, chunk by chunk.

    Streamed answers (SSE) are parsed event by event, so nothing is buffered
    beyond one line; a plain JSON answer is kept up to JSON_PARSE_LIMIT.
    """

    def __init__(self, stream: bool, started: float, clock=time.monotonic):
        self.stream = stream
        self.started = started
        self.clock = clock
        self.first_token: Optional[float] = None
        self.usage: Optional[dict] = None
        self.model: Optional[str] = None
        self.service_tier: Optional[str] = None
        self.payload: Optional[dict] = None
        self.size = 0
        self._buf = bytearray()
        self._too_big = False

    def feed(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self._too_big:
            return
        self._buf += chunk
        if not self.stream:
            if len(self._buf) > JSON_PARSE_LIMIT:
                self._too_big = True
                self._buf.clear()
            return
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > _SSE_LINE_LIMIT:
                    self._too_big = True
                    self._buf.clear()
                return
            line = bytes(self._buf[:nl]).strip()
            del self._buf[:nl + 1]
            if line.startswith(b"data:"):
                self._event(line[5:].strip())

    def _event(self, data: bytes) -> None:
        if not data or data == b"[DONE]":
            return
        try:
            event = json.loads(data)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        self.model = self.model or event.get("model")
        if isinstance(event.get("service_tier"), str):
            self.service_tier = event["service_tier"]      # the last event that names one wins
        if event.get("usage"):
            self.usage = event["usage"]
        if self.first_token is None:
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                if any(delta.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls")):
                    self.first_token = self.clock()
                    break

    def finish(self, rec: Record) -> None:
        end = self.clock()
        rec.stream = self.stream
        rec.resp_bytes = self.size
        rec.duration_ms = int((end - self.started) * 1000)
        if not self.stream and not self._too_big and self._buf:
            try:
                body = json.loads(bytes(self._buf))
            except ValueError:
                body = None
            if isinstance(body, dict):
                self.payload = body
                self.usage = body.get("usage") or None
                self.model = body.get("model")
                if isinstance(body.get("service_tier"), str):
                    self.service_tier = body["service_tier"]
        rec.model = rec.model or (self.model if isinstance(self.model, str) else None)
        rec.tier = self.service_tier
        if self.payload is not None:
            _payload_metrics(self.payload, rec)
        if self.usage:
            _usage_metrics(self.usage, rec)
        if self.first_token is not None:
            rec.ttft_ms = int((self.first_token - self.started) * 1000)
        if rec.output_tokens:
            gen_start = self.first_token if self.first_token is not None else self.started
            gen_time = end - gen_start
            if gen_time > 0:
                rec.tok_s = round(rec.output_tokens / gen_time, 2)


def _int(v) -> Optional[int]:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _usage_metrics(usage: dict, rec: Record) -> None:
    rec.input_tokens = _int(usage.get("prompt_tokens", usage.get("input_tokens")))
    rec.output_tokens = _int(usage.get("completion_tokens", usage.get("output_tokens")))
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = _int(usage.get("prompt_cache_hit_tokens"))          # DeepSeek
    if cached is None and isinstance(details, dict):
        cached = _int(details.get("cached_tokens"))              # OpenAI shape
    rec.cached_tokens = cached
    cost = usage.get("cost")                                     # OpenRouter: USD actually charged
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        rec.reported_cost = float(cost)


def _payload_metrics(body: dict, rec: Record) -> None:
    # DeepSeek search answers {"results": [...]} (the MCP server wraps it in
    # {"ok", "data"} itself; that wrapper never passes through the proxy).
    if "tools/search" in rec.route:
        results = body.get("results")
        if isinstance(results, list):
            rec.results = len(results)
    if body.get("ok") is False or body.get("success") is False:
        rec.billable = False            # the upstream reports a failed call: not billed
    # Whisper verbose_json reports the audio length.
    if "audio/" in rec.route and isinstance(body.get("duration"), (int, float)):
        rec.audio_seconds = float(body["duration"])


def stats_main(argv: Optional[List[str]] = None) -> int:
    """``llm-proxy-stats``: totals as JSON for a time range (default: the last 24 h)."""
    import argparse
    from datetime import timedelta

    ap = argparse.ArgumentParser(prog="llm-proxy-stats")
    ap.add_argument("--config", default=os.environ.get("LLM_PROXY_CONFIG", "/etc/llm-proxy/config.json"))
    ap.add_argument("--since", help="UTC ISO time (default: --until minus 24 h)")
    ap.add_argument("--until", help="UTC ISO time (default: now)")
    args = ap.parse_args(argv)
    raw = json.loads(Path(args.config).read_text(encoding="utf-8")).get("telemetry")
    if not raw or not raw.get("db") or not Path(raw["db"]).exists():
        print(json.dumps({"error": "telemetry is off or has no data yet"}))
        return 1
    until = args.until or _utc_now().isoformat(timespec="seconds")
    since = args.since or (datetime.fromisoformat(until) - timedelta(hours=24)).isoformat(timespec="seconds")
    tel = Telemetry(db=raw["db"], create=False)
    print(json.dumps(tel.summary(since, until), indent=2))
    return 0
