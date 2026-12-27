"""Prometheus metrics for git-proxy, written to a file (no port, no socket).

The proxy keeps a few aggregated counters in memory and, when ``metrics_file`` is
configured, a daemon thread rewrites that file every ``metrics_interval`` seconds
(and once at shutdown) in the Prometheus text format 0.0.4, for node_exporter's
textfile collector. The write is atomic (temp file in the same directory, fsync,
rename). A failed write is logged (rate-limited) and never affects the proxy.

Only aggregated numbers are exported. Label values come from bounded sets: client
names from the config (anything else is "other"; no/bad token is "unknown"),
fixed kinds, HTTP status codes and fixed refusal reason codes. Never tokens, token
hashes, repository names, URLs, paths, headers, bodies or commit messages.

Request kinds: git_fetch, git_push, git_clone (a fresh clone seen by the clone
sniffer, i.e. only with ``clone_events``), ssh_fetch, ssh_push, api_read,
api_write, api_create, api_retry, other. ``status`` is the HTTP status code for the
HTTP front door and "ok" / "refused" / "error" for the SSH relay (ok: ssh exited 0;
refused: the relay refused the request; error: anything else).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("git_proxy.metrics")

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)
_BUCKET_LABELS = ["0.05", "0.1", "0.25", "0.5", "1", "2.5", "5", "10", "30", "60", "120"]
KINDS = ("git_fetch", "git_push", "git_clone", "ssh_fetch", "ssh_push",
         "api_read", "api_write", "api_create", "api_retry", "other")
REASONS = ("bad_token", "fetch_only", "group_not_allowed", "method_not_allowed", "api_not_allowed",
           "path_not_allowed", "merge_group", "retry_group", "body_invalid", "field_not_allowed",
           "quick_action", "auto_merge", "other")
SSH_STATUSES = ("ok", "refused", "error")
DEFAULT_INTERVAL = 30.0
MIN_INTERVAL = 5.0


def escape(value: str) -> str:
    """A label value as the exposition format wants it (\\, " and newline escaped)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(**labels: str) -> str:
    return "{" + ",".join(f'{k}="{escape(v)}"' for k, v in labels.items()) + "}"


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


class Metrics:
    """Thread-safe in-memory counters. Resets on restart (Prometheus copes with that)."""

    def __init__(self, clients: Iterable[str] = (), version: str = ""):
        self.version = version
        self.clients = frozenset(clients)
        self.started = time.time()
        self._lock = threading.Lock()
        self._requests: Dict[Tuple[str, str, str], int] = {}
        self._hist: Dict[str, List[float]] = {}          # kind -> [bucket counts..., +Inf count, sum]
        self._upstream: Dict[str, int] = {}
        self._refused: Dict[Tuple[str, str], int] = {}
        self._pushes: Dict[str, int] = {}

    # -- label hygiene: every value ends up in a bounded set ------------------
    def client(self, name: Optional[str]) -> str:
        if not name or name == "?":
            return "unknown"
        return name if name in self.clients else "other"

    @staticmethod
    def _kind(kind: str) -> str:
        return kind if kind in KINDS else "other"

    @staticmethod
    def _status(status) -> str:
        text = str(status)
        if text in SSH_STATUSES:
            return text
        return text if text.isdigit() and len(text) == 3 and 100 <= int(text) <= 599 else "other"

    # -- recording -------------------------------------------------------------
    def observe(self, client: Optional[str], kind: str, status, seconds: float) -> None:
        kind = self._kind(kind)
        key = (self.client(client), kind, self._status(status))
        seconds = max(0.0, float(seconds))
        with self._lock:
            self._requests[key] = self._requests.get(key, 0) + 1
            row = self._hist.setdefault(kind, [0.0] * (len(BUCKETS) + 2))
            for i, bound in enumerate(BUCKETS):
                if seconds <= bound:
                    row[i] += 1
            row[len(BUCKETS)] += 1                       # +Inf bucket == count
            row[len(BUCKETS) + 1] += seconds

    def upstream_error(self, kind: str) -> None:
        kind = self._kind(kind)
        with self._lock:
            self._upstream[kind] = self._upstream.get(kind, 0) + 1

    def refused(self, client: Optional[str], reason: str) -> None:
        key = (self.client(client), reason if reason in REASONS else "other")
        with self._lock:
            self._refused[key] = self._refused.get(key, 0) + 1

    def push_event(self, client: Optional[str]) -> None:
        name = self.client(client)
        with self._lock:
            self._pushes[name] = self._pushes.get(name, 0) + 1

    # -- exposition ------------------------------------------------------------
    def render(self, now: Optional[float] = None) -> str:
        now = time.time() if now is None else now
        with self._lock:
            requests = dict(self._requests)
            hist = {k: list(v) for k, v in self._hist.items()}
            upstream = dict(self._upstream)
            refused = dict(self._refused)
            pushes = dict(self._pushes)
        out: List[str] = []

        def family(name: str, kind: str, help_text: str) -> None:
            out.append(f"# HELP {name} {help_text}")
            out.append(f"# TYPE {name} {kind}")

        family("git_proxy_build_info", "gauge", "Build information; the value is always 1.")
        out.append(f"git_proxy_build_info{_labels(version=self.version)} 1")
        family("git_proxy_start_time_seconds", "gauge", "Start time of the process, unix time.")
        out.append(f"git_proxy_start_time_seconds {_num(self.started)}")
        family("git_proxy_metrics_written_timestamp_seconds", "gauge", "Unix time of this metrics write.")
        out.append(f"git_proxy_metrics_written_timestamp_seconds {_num(now)}")
        family("git_proxy_requests_total", "counter",
               "Requests by client, kind and status (HTTP code; ok/refused/error for the SSH relay).")
        for (client, kind, status), n in sorted(requests.items()):
            out.append(f"git_proxy_requests_total{_labels(client=client, kind=kind, status=status)} {n}")
        family("git_proxy_request_duration_seconds", "histogram", "Request duration in seconds, by kind.")
        for kind in sorted(hist):
            row = hist[kind]
            for i, label in enumerate(_BUCKET_LABELS):
                out.append(f"git_proxy_request_duration_seconds_bucket{_labels(kind=kind, le=label)} {_num(row[i])}")
            out.append(f"git_proxy_request_duration_seconds_bucket{_labels(kind=kind, le='+Inf')} {_num(row[len(BUCKETS)])}")
            out.append(f"git_proxy_request_duration_seconds_sum{_labels(kind=kind)} {_num(row[len(BUCKETS) + 1])}")
            out.append(f"git_proxy_request_duration_seconds_count{_labels(kind=kind)} {_num(row[len(BUCKETS)])}")
        family("git_proxy_upstream_errors_total", "counter",
               "Failures talking to the upstream (connection errors, timeouts, 5xx), by kind.")
        for kind, n in sorted(upstream.items()):
            out.append(f"git_proxy_upstream_errors_total{_labels(kind=kind)} {n}")
        family("git_proxy_refused_total", "counter", "Refused requests (401/403 and SSH refusals) by client and reason code.")
        for (client, reason), n in sorted(refused.items()):
            out.append(f"git_proxy_refused_total{_labels(client=client, reason=reason)} {n}")
        family("git_proxy_push_events_total", "counter", "Successful pushes that wrote a push event, by client.")
        for client, n in sorted(pushes.items()):
            out.append(f"git_proxy_push_events_total{_labels(client=client)} {n}")
        return "\n".join(out) + "\n"


def write_atomic(path: str, text: str) -> None:
    """Temp file in the same directory (.<basename>.<pid>.tmp), 0644, fsync, os.replace."""
    directory, base = os.path.split(os.path.abspath(path))
    tmp = os.path.join(directory, f".{base}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class MetricsWriter:
    """Daemon thread that rewrites the metrics file every interval and once on stop()."""

    WARN_EVERY = 600.0

    def __init__(self, metrics: Metrics, path: str, interval: float = DEFAULT_INTERVAL):
        self.metrics, self.path = metrics, path
        self.interval = max(MIN_INTERVAL, float(interval))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_warning = 0.0

    def write_once(self) -> bool:
        try:
            write_atomic(self.path, self.metrics.render())
        except Exception as exc:                          # metrics must never break the proxy
            now = time.monotonic()
            if self._last_warning == 0.0 or now - self._last_warning >= self.WARN_EVERY:
                self._last_warning = now
                logger.warning("metrics file not written: %s", type(exc).__name__)
            return False
        self._last_warning = 0.0
        return True

    def _loop(self) -> None:
        self.write_once()
        while not self._stop.wait(self.interval):
            self.write_once()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="git-proxy-metrics", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.write_once()
