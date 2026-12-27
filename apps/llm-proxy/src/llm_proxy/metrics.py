"""Prometheus metrics for llm-proxy, written as a text file (exposition format 0.0.4).

No port and no socket: the service writes ``metrics_file`` every ``metrics_interval``
seconds (and once at shutdown) for node_exporter's textfile collector. Only
aggregated numbers; label values come from bounded sets (client and upstream names
from the config, models the config allows or at most MAX_MODELS others per upstream,
fixed route kinds, HTTP statuses), never tokens, keys, hashes, prompts or URLs.

Config keys (top level of the proxy config): ``metrics_file`` (absolute path; absent =
off), ``metrics_interval`` (seconds, default 30, minimum 5), ``metrics_name`` (default
"llm-proxy", the ``proxy`` label of every series: instances sharing one node_exporter
directory need different names), ``metrics_db_gauges`` (bool, default false: also
export totals read from the telemetry DB; only one instance should).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from . import __version__

logger = logging.getLogger("llm_proxy")

BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300)
MAX_MODELS = 50          # distinct models per upstream not fixed by the config; the rest is "other"
WARN_EVERY = 600.0       # seconds between two "cannot write metrics" warnings
DEFAULT_INTERVAL = 30.0
MIN_INTERVAL = 5.0
_PIN_TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}(/[a-z0-9][a-z0-9._-]{0,40})?$")
_TIER = re.compile(r"^[a-z][a-z_-]{0,30}$")


def escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(names: Iterable[str], values: Iterable[str]) -> str:
    return "{" + ",".join(f'{n}="{escape(v)}"' for n, v in zip(names, values)) + "}"


def _num(value: float) -> str:
    return repr(int(value)) if float(value).is_integer() else repr(float(value))


def route_kind(sub: str) -> str:
    """The request path below the upstream prefix -> a short, fixed kind."""
    s = sub.strip("/")
    if s.endswith("chat/completions"):
        return "chat"
    if s.endswith("completions"):
        return "completions"
    if s.endswith("embeddings"):
        return "embeddings"
    if "audio/" in s:
        return "audio"
    if s.endswith("tools/search") or s == "search":
        return "search"
    if s.endswith("tools/fetch") or s == "fetch":
        return "fetch"
    return "other"


def is_uncounted(method: str, sub: str) -> bool:
    """Health checks and model lists are not requests of the service."""
    s = sub.strip("/")
    return method == "GET" and (s == "health" or s.endswith("/health") or s == "models" or s.endswith("/models"))


def load_metrics_config(path: str) -> dict:
    """The ``metrics_*`` keys of the config, validated; {} fields mean defaults / off."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    file = data.get("metrics_file")
    if file is not None and (not isinstance(file, str) or not os.path.isabs(file)):
        raise ValueError("metrics_file must be an absolute path")
    interval = data.get("metrics_interval", DEFAULT_INTERVAL)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValueError("metrics_interval must be a number of seconds")
    name = data.get("metrics_name", "llm-proxy")
    if not isinstance(name, str) or not name:
        raise ValueError("metrics_name must be a non-empty string")
    return {"path": file or None, "interval": max(MIN_INTERVAL, float(interval)), "name": name,
            "db_gauges": bool(data.get("metrics_db_gauges", False))}


class Metrics:
    def __init__(self, upstreams: Iterable = (), clients: Optional[Iterable[str]] = None, telemetry=None,
                 *, path: Optional[str] = None, interval: float = DEFAULT_INTERVAL, name: str = "llm-proxy",
                 db_gauges: bool = False, clock=time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self.path = path
        self.interval = max(MIN_INTERVAL, float(interval))
        self.name = name
        self.db_gauges = db_gauges
        self.telemetry = telemetry
        self.started = clock()
        self._ups = {u.name: u for u in upstreams}
        self._clients = frozenset(clients or ())
        tiers = {"default"}
        for c in (clients if isinstance(clients, dict) else {}).values():
            tiers.update(getattr(c, "service_tiers", ()))
        for p in getattr(telemetry, "prices", ()) or ():
            tiers.add(p.tier)
        self._tiers = frozenset(tiers)
        self._models: Dict[str, set] = {}
        self._requests: Dict[tuple, int] = {}
        self._tokens: Dict[tuple, int] = {}
        self._cost: Dict[tuple, float] = {}
        self._ref_cost: Dict[tuple, float] = {}
        self._audio: Dict[str, float] = {}
        self._results: Dict[str, int] = {}
        self._gen: Dict[tuple, float] = {}
        self._dur: Dict[tuple, list] = {}      # -> [bucket counts..., +Inf count, sum]
        self._ttft: Dict[tuple, list] = {}
        self._tier: Dict[tuple, int] = {}
        self._db: Optional[dict] = None        # last successful DB read
        self._last_warning = 0.0

    # --- label values from bounded sets -------------------------------------------------
    def client_label(self, name: Optional[str]) -> str:
        return name if name in self._clients else "unknown"

    def upstream_label(self, name: Optional[str]) -> str:
        return name if name in self._ups else "other"

    def tier_label(self, tier: Optional[str]) -> str:
        if not tier:
            return "none"
        return tier if tier in self._tiers and _TIER.fullmatch(tier) else "other"

    def model_label(self, upstream: str, model: Optional[str]) -> str:
        """Allowed or reported models only; the open ones are capped at MAX_MODELS per upstream."""
        if not isinstance(model, str) or not model:
            return "none"
        up = self._ups.get(upstream)
        if up is None:
            return "other"
        if up.checks_models:
            if model in up.model_ids:
                return model
            base, _, tag = model.rpartition("@")
            if not (base and base in up.pin_models and _PIN_TAG.fullmatch(tag)):
                return "other"
        model = model[:120]
        with self._lock:
            seen = self._models.setdefault(upstream, set())
            if model in seen:
                return model
            if len(seen) >= MAX_MODELS:
                return "other"
            seen.add(model)
        return model

    # --- recording ----------------------------------------------------------------------
    def request(self, upstream: str, sub: str, model: Optional[str], client: Optional[str], status: int) -> None:
        u = self.upstream_label(upstream)
        key = (u, route_kind(sub), self.model_label(u, model), self.client_label(client), str(int(status)))
        with self._lock:
            self._requests[key] = self._requests.get(key, 0) + 1

    @staticmethod
    def _hist(store: Dict[tuple, list], key: tuple, seconds: float) -> None:
        h = store.setdefault(key, [0] * (len(BUCKETS) + 1) + [0.0])
        for i, edge in enumerate(BUCKETS):
            if seconds <= edge:
                h[i] += 1
        h[len(BUCKETS)] += 1
        h[-1] += seconds

    def observe(self, rec) -> None:
        """Count what a finished Record says (called where telemetry writes it)."""
        u = self.upstream_label(rec.upstream)
        m = self.model_label(u, rec.model)
        c = self.client_label(rec.client)
        with self._lock:
            for kind, n in (("input", rec.input_tokens), ("cached", rec.cached_tokens), ("output", rec.output_tokens)):
                if n:
                    k = (u, m, c, kind)
                    self._tokens[k] = self._tokens.get(k, 0) + int(n)
            if rec.cost_usd:
                k = (u, m, c)
                self._cost[k] = self._cost.get(k, 0.0) + float(rec.cost_usd)
            if rec.ref_cost_usd:
                k = (u, m)
                self._ref_cost[k] = self._ref_cost.get(k, 0.0) + float(rec.ref_cost_usd)
            if rec.audio_seconds:
                self._audio[u] = self._audio.get(u, 0.0) + float(rec.audio_seconds)
            if rec.results:
                self._results[u] = self._results.get(u, 0) + int(rec.results)
            if rec.output_tokens and rec.tok_s and rec.tok_s > 0:
                k = (u, m)
                self._gen[k] = self._gen.get(k, 0.0) + rec.output_tokens / rec.tok_s
            if rec.duration_ms is not None:
                self._hist(self._dur, (u, m), rec.duration_ms / 1000.0)
            if rec.ttft_ms is not None:
                self._hist(self._ttft, (u, m), rec.ttft_ms / 1000.0)
            k = (c, self.tier_label(rec.tier_requested), self.tier_label(rec.tier))
            self._tier[k] = self._tier.get(k, 0) + 1

    # --- the telemetry DB (gauges) ----------------------------------------------------
    def refresh_db(self, now: Optional[datetime] = None) -> None:
        """Read today's / this month's totals; quietly keeps the last values if the DB cannot be read."""
        if not self.db_gauges or self.telemetry is None:
            return
        local = (now or datetime.now()).astimezone()
        today = local.replace(hour=0, minute=0, second=0, microsecond=0)
        month = today.replace(day=1)
        utc = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")  # noqa: E731
        try:
            con = sqlite3.connect(f"file:{self.telemetry.db}?mode=ro", uri=True, timeout=1)
            try:
                rows = con.execute(
                    "SELECT upstream, SUM(ts >= ?), SUM(CASE WHEN ts >= ? THEN COALESCE(cost_usd, 0) ELSE 0 END),"
                    " SUM(CASE WHEN ts >= ? THEN COALESCE(ref_cost_usd, 0) ELSE 0 END), COUNT(*), SUM(COALESCE(cost_usd, 0)),"
                    " SUM(COALESCE(ref_cost_usd, 0)) FROM requests WHERE ts >= ? GROUP BY upstream",
                    (utc(today), utc(today), utc(today), utc(month))).fetchall()
            finally:
                con.close()
        except Exception:  # noqa: BLE001 - missing, locked or old DB: skip quietly
            return
        data: Dict[str, dict] = {}
        for up, n_today, c_today, r_today, n_month, c_month, r_month in rows:
            d = data.setdefault(self.upstream_label(up), {"cost": [0.0, 0.0], "ref": [0.0, 0.0], "n": [0, 0]})
            d["cost"][0] += c_today or 0; d["cost"][1] += c_month or 0   # noqa: E702
            d["ref"][0] += r_today or 0; d["ref"][1] += r_month or 0     # noqa: E702
            d["n"][0] += int(n_today or 0); d["n"][1] += int(n_month or 0)  # noqa: E702
        with self._lock:
            self._db = data

    # --- exposition ---------------------------------------------------------------------
    def render(self) -> str:
        now = self._clock()
        with self._lock:
            requests, tokens, cost = dict(self._requests), dict(self._tokens), dict(self._cost)
            ref_cost, audio, results = dict(self._ref_cost), dict(self._audio), dict(self._results)
            gen, tier = dict(self._gen), dict(self._tier)
            dur = {k: list(v) for k, v in self._dur.items()}
            ttft = {k: list(v) for k, v in self._ttft.items()}
            db = self._db
        p = self.name
        out: List[str] = []

        def family(name: str, kind: str, help_: str) -> None:
            out.append(f"# HELP {name} {help_}")
            out.append(f"# TYPE {name} {kind}")

        def sample(name: str, names: List[str], values: List[str], value) -> None:
            out.append(f"{name}{_labels(['proxy'] + names, [p] + values)} {_num(value)}")

        def histogram(name: str, help_: str, store: Dict[tuple, list]) -> None:
            family(name, "histogram", help_)
            for (u, m), h in sorted(store.items()):
                names, values = ["upstream", "model"], [u, m]
                for i, edge in enumerate(BUCKETS):
                    sample(f"{name}_bucket", names + ["le"], values + [_num(edge)], h[i])
                sample(f"{name}_bucket", names + ["le"], values + ["+Inf"], h[len(BUCKETS)])
                sample(f"{name}_sum", names, values, h[-1])
                sample(f"{name}_count", names, values, h[len(BUCKETS)])

        family("llm_proxy_build_info", "gauge", "llm-proxy version (always 1).")
        sample("llm_proxy_build_info", ["version"], [__version__], 1)
        family("llm_proxy_start_time_seconds", "gauge", "Start time of the process, Unix seconds.")
        sample("llm_proxy_start_time_seconds", [], [], self.started)
        family("llm_proxy_metrics_written_timestamp_seconds", "gauge",
               "Time this metrics file was rendered, Unix seconds.")
        sample("llm_proxy_metrics_written_timestamp_seconds", [], [], now)

        family("llm_proxy_requests_total", "counter",
               "Proxied requests, by upstream, route kind, model, client and the HTTP status returned.")
        for (u, r, m, c, s), n in sorted(requests.items()):
            sample("llm_proxy_requests_total", ["upstream", "route", "model", "client", "status"], [u, r, m, c, s], n)
        family("llm_proxy_tokens_total", "counter", "Tokens by kind (input, cached, output) as reported by the upstream.")
        for (u, m, c, k), n in sorted(tokens.items()):
            sample("llm_proxy_tokens_total", ["upstream", "model", "client", "kind"], [u, m, c, k], n)
        family("llm_proxy_cost_usd_total", "counter", "Cost in USD at the price in force (telemetry), when known.")
        for (u, m, c), v in sorted(cost.items()):
            sample("llm_proxy_cost_usd_total", ["upstream", "model", "client"], [u, m, c], v)
        family("llm_proxy_ref_cost_usd_total", "counter",
               "Local upstreams: what the same tokens would cost at the reference model, USD.")
        for (u, m), v in sorted(ref_cost.items()):
            sample("llm_proxy_ref_cost_usd_total", ["upstream", "model"], [u, m], v)
        family("llm_proxy_audio_seconds_total", "counter", "Seconds of audio transcribed, when the answer reports it.")
        for u, v in sorted(audio.items()):
            sample("llm_proxy_audio_seconds_total", ["upstream"], [u], v)
        family("llm_proxy_search_results_total", "counter", "Search results returned.")
        for u, v in sorted(results.items()):
            sample("llm_proxy_search_results_total", ["upstream"], [u], v)
        family("llm_proxy_generation_seconds_total", "counter",
               "Seconds spent generating output (output tokens / tok_s); tokens_total{kind=\"output\"} divided by this is tok/s.")
        for (u, m), v in sorted(gen.items()):
            sample("llm_proxy_generation_seconds_total", ["upstream", "model"], [u, m], v)
        histogram("llm_proxy_duration_seconds", "Time to relay the whole answer, in seconds.", dur)
        histogram("llm_proxy_ttft_seconds", "Time to first token of streamed answers, in seconds.", ttft)
        family("llm_proxy_tier_requests_total", "counter",
               "Recorded requests by client, service tier asked for and tier the answer reports (none = not given).")
        for (c, tr, t), n in sorted(tier.items()):
            sample("llm_proxy_tier_requests_total", ["client", "tier_requested", "tier"], [c, tr, t], n)

        if self.db_gauges:
            family("llm_proxy_db_cost_usd", "gauge",
                   "Cost in USD in the telemetry DB since local midnight (today) or the 1st of the month.")
            if db is not None:
                for u in sorted(db):
                    for i, period in enumerate(("today", "month")):
                        sample("llm_proxy_db_cost_usd", ["upstream", "period"], [u, period], db[u]["cost"][i])
            family("llm_proxy_db_ref_cost_usd", "gauge",
                   "Reference cost of local upstreams in the telemetry DB, same periods.")
            if db is not None:
                for i, period in enumerate(("today", "month")):
                    sample("llm_proxy_db_ref_cost_usd", ["period"], [period], sum(d["ref"][i] for d in db.values()))
            family("llm_proxy_db_requests", "gauge", "Requests in the telemetry DB, same periods.")
            if db is not None:
                for u in sorted(db):
                    for i, period in enumerate(("today", "month")):
                        sample("llm_proxy_db_requests", ["upstream", "period"], [u, period], db[u]["n"][i])
        return "\n".join(out) + "\n"

    # --- file ---------------------------------------------------------------------------
    def write(self) -> None:
        """Atomically replace the metrics file; never raises."""
        if not self.path:
            return
        tmp = os.path.join(os.path.dirname(self.path) or ".", f".{os.path.basename(self.path)}.{os.getpid()}.tmp")
        try:
            data = self.render().encode("utf-8")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o644)
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as exc:  # noqa: BLE001 - metrics must never break the proxy
            now = time.monotonic()
            if now - self._last_warning >= WARN_EVERY or not self._last_warning:
                self._last_warning = now
                # Only the error class and errno: never the path.
                logger.warning("metrics file not written: %s (errno %s)", type(exc).__name__,
                               getattr(exc, "errno", None))

    async def run(self) -> None:
        """Write every interval until cancelled, then once more."""
        if not self.path:
            return
        try:
            while True:
                await asyncio.to_thread(self.refresh_db)
                await asyncio.to_thread(self.write)
                await asyncio.sleep(self.interval)
        finally:
            self.write()
