"""Prometheus metrics for telegram-proxy, written as a text file (exposition format 0.0.4).

No port and no socket: the service writes ``metrics_file`` every ``metrics_interval``
seconds (and once at shutdown) for node_exporter's textfile collector. Only
aggregated numbers; label values come from bounded sets (client and bot names and
methods from the config, fixed reason codes), never tokens, chat ids, text or paths.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Dict, Iterable, Optional, Tuple

from . import __version__
from .config import Settings, never_allowed

logger = logging.getLogger("telegram_proxy")

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
REASONS = ("bad_token", "wrong_socket", "bot_not_allowed", "method_not_allowed", "method_forbidden",
           "chat_not_allowed", "duplicate_param", "body_too_large", "poll_timeout", "other")
WARN_EVERY = 600.0  # seconds between two "cannot write metrics" warnings


def escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(names: Iterable[str], values: Iterable[str]) -> str:
    return "{" + ",".join(f'{n}="{escape(v)}"' for n, v in zip(names, values)) + "}"


def _num(value: float) -> str:
    return repr(int(value)) if float(value).is_integer() else repr(float(value))


class Metrics:
    def __init__(self, settings: Settings, clock=time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self.settings = settings
        self.path: Optional[str] = settings.metrics_file
        self.interval = settings.metrics_interval
        self.started = clock()
        self._clients = frozenset(settings.clients)
        self._bots = frozenset(settings.bots)
        self._methods = frozenset(m for c in settings.clients.values() for g in c.grants.values()
                                  for m in g.methods)
        self._requests: Dict[Tuple[str, str, str, str], int] = {}
        self._refused: Dict[Tuple[str, str], int] = {}
        self._upstream: Dict[str, int] = {}
        self._telegram: Dict[Tuple[str, str], int] = {}
        self._hist: Dict[Tuple[str, str], list] = {}   # -> [bucket counts..., +Inf count, sum]
        self._last_warning = 0.0

    # --- label values from bounded sets -------------------------------------------------
    def client_label(self, name: str) -> str:
        return name if name in self._clients else "unknown"

    def bot_label(self, name: str) -> str:
        return name if name in self._bots else "other"

    def method_label(self, method: str) -> str:
        lower = method.lower()
        if lower == "file":
            return "file"
        if lower in self._methods:
            return lower
        return "forbidden" if never_allowed(lower) else "other"

    # --- recording ----------------------------------------------------------------------
    def request(self, client: str, bot: str, method: str, status: int, seconds: float) -> None:
        c, b, m = self.client_label(client), self.bot_label(bot), self.method_label(method)
        with self._lock:
            key = (c, b, m, str(int(status)))
            self._requests[key] = self._requests.get(key, 0) + 1
            h = self._hist.setdefault((b, m), [0] * (len(BUCKETS) + 1) + [0.0])
            for i, edge in enumerate(BUCKETS):
                if seconds <= edge:
                    h[i] += 1
            h[len(BUCKETS)] += 1
            h[-1] += seconds

    def refused(self, client: str, reason: str) -> None:
        reason = reason if reason in REASONS else "other"
        key = (self.client_label(client), reason)
        with self._lock:
            self._refused[key] = self._refused.get(key, 0) + 1

    def upstream_error(self, bot: str) -> None:
        b = self.bot_label(bot)
        with self._lock:
            self._upstream[b] = self._upstream.get(b, 0) + 1

    def telegram_error(self, bot: str, code: object) -> None:
        text = str(code) if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599 else "other"
        key = (self.bot_label(bot), text)
        with self._lock:
            self._telegram[key] = self._telegram.get(key, 0) + 1

    # --- exposition ---------------------------------------------------------------------
    def render(self) -> str:
        now = self._clock()
        with self._lock:
            requests, refused = dict(self._requests), dict(self._refused)
            upstream, telegram = dict(self._upstream), dict(self._telegram)
            hist = {k: list(v) for k, v in self._hist.items()}
        out = []

        def family(name: str, kind: str, help_: str) -> None:
            out.append(f"# HELP {name} {help_}")
            out.append(f"# TYPE {name} {kind}")

        family("telegram_proxy_build_info", "gauge", "telegram-proxy version (always 1).")
        out.append(f"telegram_proxy_build_info{_labels(['version'], [__version__])} 1")
        family("telegram_proxy_start_time_seconds", "gauge", "Start time of the process, Unix seconds.")
        out.append(f"telegram_proxy_start_time_seconds {_num(self.started)}")
        family("telegram_proxy_metrics_written_timestamp_seconds", "gauge",
               "Time this metrics file was rendered, Unix seconds.")
        out.append(f"telegram_proxy_metrics_written_timestamp_seconds {_num(now)}")

        family("telegram_proxy_requests_total", "counter",
               "Requests answered, by client, bot, method and the HTTP status returned.")
        for (c, b, m, s), n in sorted(requests.items()):
            out.append(f"telegram_proxy_requests_total{_labels(['client', 'bot', 'method', 'status'], [c, b, m, s])} {n}")
        family("telegram_proxy_request_duration_seconds", "histogram",
               "Time to answer a request in seconds (getUpdates long-polls up to 50 s).")
        for (b, m), h in sorted(hist.items()):
            base = [("bot", b), ("method", m)]
            for i, edge in enumerate(BUCKETS):
                out.append("telegram_proxy_request_duration_seconds_bucket"
                           + _labels([k for k, _ in base] + ["le"], [v for _, v in base] + [_num(edge)]) + f" {h[i]}")
            out.append("telegram_proxy_request_duration_seconds_bucket"
                       + _labels(["bot", "method", "le"], [b, m, "+Inf"]) + f" {h[len(BUCKETS)]}")
            out.append(f"telegram_proxy_request_duration_seconds_sum{_labels(['bot', 'method'], [b, m])} {_num(h[-1])}")
            out.append(f"telegram_proxy_request_duration_seconds_count{_labels(['bot', 'method'], [b, m])} {h[len(BUCKETS)]}")
        family("telegram_proxy_refused_total", "counter", "Requests refused by the proxy itself, by client and reason.")
        for (c, r), n in sorted(refused.items()):
            out.append(f"telegram_proxy_refused_total{_labels(['client', 'reason'], [c, r])} {n}")
        family("telegram_proxy_upstream_errors_total", "counter",
               "Connection errors or timeouts towards api.telegram.org, by bot.")
        for b, n in sorted(upstream.items()):
            out.append(f"telegram_proxy_upstream_errors_total{_labels(['bot'], [b])} {n}")
        family("telegram_proxy_telegram_errors_total", "counter",
               "Answers of Telegram with ok:false, by bot and error_code.")
        for (b, code), n in sorted(telegram.items()):
            out.append(f"telegram_proxy_telegram_errors_total{_labels(['bot', 'error_code'], [b, code])} {n}")
        family("telegram_proxy_bot_token_present", "gauge", "1 if the bot's token file was read, else 0.")
        for name in sorted(self.settings.bots):
            out.append(f"telegram_proxy_bot_token_present{_labels(['bot'], [name])} {1 if self.settings.bots[name] else 0}")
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
                await asyncio.to_thread(self.write)
                await asyncio.sleep(self.interval)
        finally:
            self.write()
