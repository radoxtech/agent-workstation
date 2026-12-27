"""git-proxy: git access for agents without handing them a credential.

Two front doors, both bound to the workstation only (127.0.0.1 and Unix sockets
for containers):

  HTTP  (GitLab, token)   git over smart HTTP:
        http://127.0.0.1:8092/gitlab.com/<group>/<repo>.git
        Only the git endpoints (info/refs, git-upload-pack, git-receive-pack)
        of repositories in the allowed groups pass. The proxy adds the GitLab
        token; the client authenticates with its own local client token.

  SSH relay (GitHub, SSH key)   a tiny client (git-proxy-ssh, set as git's
        ssh command) sends one header line - client token, service, repo -
        and then the raw git stream. The proxy checks the repo against the
        allowlist and runs `ssh git@github.com <service> '<repo>'` with the
        key only it can read, splicing the two streams.

Client tokens are local to the workstation (they open nothing anywhere else).
Each one has a name and a right: fetch, or fetch + push. The proxy keeps only
their SHA-256 hashes.

Configuration: JSON file (GIT_PROXY_CONFIG, default /etc/git-proxy/config.json)
    {
      "http": {"tcp": "127.0.0.1:8092", "unix": "/run/git-proxy/http.sock"},
      "ssh":  {"tcp": "127.0.0.1:8093", "unix": "/run/git-proxy/ssh.sock"},
      "keys_dir": "/var/lib/agent-vault/grants/git-proxy",
      "gitlab": {"base_url": "https://gitlab.com", "groups": ["acme"],
                 "token": "GITLAB_AGENT_TOKEN",
                 "api_token": "GITLAB_READ_API_TOKEN",       # read-only REST API (gitlab_api.py)
                 "api_create_token": "GITLAB_MR_CREATE_TOKEN",  # opening MRs (Developer, cannot merge)
                 "api_write_token": "GITLAB_MAINTAINER_TOKEN",    # merge-request writes
                 "retry_groups": ["acme/sandbox/"],     # CI retries only here; missing = none
                 "merge_groups": ["acme/sandbox/"],     # merge, rebase, approve only here; missing = none
                 "auto_merge_projects": ["acme/webapp"],        # auto-merge only; missing = none
                 "auto_merge_protected_paths": ["src/gateway/"],       # extra path prefixes auto-merge refuses
                 "auto_merge_token": "GITLAB_AUTOMERGE_TOKEN"},   # sends those auto-merges
      "github": {"host": "github.com", "repos": ["example-org/search-mcp"],
                 "key": "GITHUB_AGENT_SSH_KEY", "known_hosts": "/etc/ssh/ssh_known_hosts",
                 "api_token": "GITHUB_READ_API_TOKEN",         # REST API (github_api.py)
                 "api_create_token": "GITHUB_PR_CREATE_TOKEN", # opening pull requests
                 "api_write_token": "GITHUB_WRITE_TOKEN",      # all pull-request writes
                 "merge_repos": [], "retry_repos": []},        # where merges and CI re-runs pass; missing = none
      "clients": {"<sha256 of token>": {"name": "opencode", "push": true, "api": false, "api_create": false,
                                        "api_write": false}},
      "events_dir": "/var/lib/git-proxy/events",
      "clone_events": true
    }

Push events: after every successful push the proxy writes one small JSON file
into events_dir ({"host", "repo", "client", "ts"}), so something on the
workstation (a systemd path unit) can bring the other agents' clones up to
date at once. The proxy itself never touches their clones.

Clone events (``clone_events``, off by default): a successful fresh clone - a
fetch that asks for objects ("want") and offers none ("have"), not a shallow
one - by a client that may push writes the same kind of file with
``"type": "clone"``, so a repository cloned by one agent can be cloned for the
others. Ordinary fetches (they offer "have") and fetch-only clients
write nothing, which is also what keeps the others' clones from echoing.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlsplit

import httpx

from . import __version__
from .metrics import DEFAULT_INTERVAL, MIN_INTERVAL, Metrics, MetricsWriter

logger = logging.getLogger("git_proxy")

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]

_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_RETRY_GROUP = re.compile(r"(?:[A-Za-z0-9_.-]+/)+")
_SERVICES = {"git-upload-pack", "git-receive-pack"}
_PASS_REQUEST = {"content-type", "accept", "content-encoding", "git-protocol", "user-agent", "accept-encoding"}
_HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "server", "date", "set-cookie"}
_GITHUB_REPO = re.compile(rf"^({_NAME})/({_NAME}?)(?:\.git)?$")
_PROTOCOL = re.compile(r"^version=[0-9]$")


# Where gitlab.com sends artifact downloads (signed URLs: no token needed or sent).
DEFAULT_REDIRECT_HOSTS = ("storage.googleapis.com", "cdn.artifacts.gitlab-static.net")


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Client:
    name: str
    push: bool
    api: bool = False          # may read the GitLab and GitHub REST APIs (gitlab_api.py, github_api.py)
    api_write: bool = False    # may also write merge and pull requests (needs api)
    api_create: bool = False   # may open, edit and comment on them, nothing more (needs api)
    api_auto_merge: bool = False  # may set checked auto-merges in gitlab.auto_merge_projects only (needs api)
    api_projects: bool = False    # may create private projects in gitlab.project_groups (needs api)


@dataclass
class Settings:
    clients: Dict[str, Client]                          # sha256 hex -> client
    gitlab_base: str = "https://gitlab.com"
    gitlab_groups: List[str] = field(default_factory=list)
    gitlab_token: str = ""
    api_token: str = ""                                 # read-only GitLab API token; "" = API off
    api_write_token: str = ""                           # token for merge-request writes; "" = writes off
    api_create_token: str = ""                          # Developer token for api_create clients; "" = off
    gitlab_retry_groups: List[str] = field(default_factory=list)   # project path prefixes ("a/b/") where CI retries pass
    gitlab_merge_groups: List[str] = field(default_factory=list)   # prefixes where merge, rebase and approve pass
    gitlab_auto_merge_projects: List[str] = field(default_factory=list)  # exact paths where auto-merge passes
    # Extra path prefixes auto-merge refuses, on top of the built-in ones (sensitive_path).
    gitlab_auto_merge_protected_paths: List[str] = field(default_factory=list)
    auto_merge_token: str = ""                          # token for those auto-merges; "" = off
    gitlab_project_groups: List[dict] = field(default_factory=list)  # [{"id": 1, "path": "g/sub"}]: where projects may be created
    api_redirect_hosts: List[str] = field(default_factory=lambda: list(DEFAULT_REDIRECT_HOSTS))
    github_host: str = "github.com"
    github_repos: List[str] = field(default_factory=list)   # "owner/repo", lower case
    github_key: str = ""                                # path to the private key file
    github_api_base: str = "https://api.github.com"     # GitHub REST API (github_api.py)
    github_api_token: str = ""                          # reads; "" = off
    github_api_create_token: str = ""                   # opening pull requests (api_create); "" = off
    github_api_write_token: str = ""                    # all pull-request writes (api_write); "" = off
    github_merge_repos: List[str] = field(default_factory=list)   # where merge and approve pass, lower case
    github_retry_repos: List[str] = field(default_factory=list)   # where CI re-runs pass, lower case
    github_redirect_hosts: List[str] = field(default_factory=list)  # extra download hosts (GitHub's own are known)
    known_hosts: str = "/etc/ssh/ssh_known_hosts"
    http_tcp: str = ""
    http_unix: str = ""
    ssh_tcp: str = ""
    ssh_unix: str = ""
    events_dir: str = ""                                # push events for the workstation; "" = off
    clone_events: bool = False                          # also record fresh clones by push clients
    metrics_file: str = ""                              # Prometheus textfile for node_exporter; "" = metrics off
    metrics_interval: float = DEFAULT_INTERVAL          # seconds between writes (minimum 5)
    metrics: Metrics = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.metrics = Metrics((c.name for c in self.clients.values()), __version__)

    def client(self, token: str) -> Optional[Client]:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        for known, client in self.clients.items():
            if hmac.compare_digest(known, digest):
                return client
        return None


def load_settings(path: str) -> Settings:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    keys_dir = Path(data.get("keys_dir", "/var/lib/agent-vault/grants/git-proxy"))
    clients = {}
    for digest, spec in (data.get("clients") or {}).items():
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"client {spec!r}: key must be a sha256 hex digest")
        client = Client(str(spec["name"]), bool(spec.get("push", False)), bool(spec.get("api", False)),
                        bool(spec.get("api_write", False)), bool(spec.get("api_create", False)),
                        bool(spec.get("api_auto_merge", False)), bool(spec.get("api_projects", False)))
        if client.api_write and not client.api:
            raise ConfigError(f"client {client.name!r}: api_write needs api")
        if client.api_create and not client.api:
            raise ConfigError(f"client {client.name!r}: api_create needs api")
        if client.api_auto_merge and not client.api:
            raise ConfigError(f"client {client.name!r}: api_auto_merge needs api")
        if client.api_projects and not client.api:
            raise ConfigError(f"client {client.name!r}: api_projects needs api")
        clients[digest] = client
    gl = data.get("gitlab") or {}
    gh = data.get("github") or {}

    def secret(name: str) -> str:
        if not name:
            return ""
        try:
            return (keys_dir / name).read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("%s not available; that side answers with an error", name)
            return ""

    base = str(gl.get("base_url", "https://gitlab.com")).rstrip("/")
    if not base.startswith("https://"):
        raise ConfigError("gitlab.base_url must be https://")
    for group in gl.get("groups") or []:
        if not re.fullmatch(_NAME, group):
            raise ConfigError(f"bad GitLab group {group!r}")
    def prefixes(key: str) -> List[str]:
        """gitlab.<key>: project path prefixes ending in "/"; missing means none (fail closed)."""
        value = gl.get(key, [])
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ConfigError(f"gitlab.{key} must be a list of strings")
        for prefix in value:
            if not _RETRY_GROUP.fullmatch(prefix) or any(set(seg) == {"."} for seg in prefix.split("/")[:-1]):
                raise ConfigError(f"bad gitlab.{key} entry {prefix!r} (path segments ending with '/')")
        return list(value)

    retry_groups = prefixes("retry_groups")
    merge_groups = prefixes("merge_groups")
    auto_projects = gl.get("auto_merge_projects", [])
    if not isinstance(auto_projects, list) or not all(isinstance(x, str) for x in auto_projects):
        raise ConfigError("gitlab.auto_merge_projects must be a list of strings")
    for project in auto_projects:
        segs = project.split("/")
        if len(segs) < 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) and set(x) != {"."} for x in segs):
            raise ConfigError(f"bad gitlab.auto_merge_projects entry {project!r} (group/project, no trailing '/')")
    protected = gl.get("auto_merge_protected_paths", [])
    if not isinstance(protected, list) or not all(isinstance(x, str) for x in protected):
        raise ConfigError("gitlab.auto_merge_protected_paths must be a list of strings")
    for prefix in protected:
        # A prefix that can never match would silently protect nothing.
        if not prefix.strip() or prefix.startswith("/") or {".", ".."} & set(prefix.split("/")):
            raise ConfigError(f"bad gitlab.auto_merge_protected_paths entry {prefix!r} (relative path prefix)")
    project_groups = gl.get("project_groups", [])
    if not isinstance(project_groups, list):
        raise ConfigError("gitlab.project_groups must be a list of {id, path}")
    for entry in project_groups:
        ok = isinstance(entry, dict) and set(entry) == {"id", "path"} and isinstance(entry["id"], int) \
            and not isinstance(entry["id"], bool) and entry["id"] > 0 and isinstance(entry["path"], str)
        segs = entry["path"].split("/") if ok else []
        if not ok or len(segs) < 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) and set(x) != {"."} for x in segs):
            raise ConfigError(f"bad gitlab.project_groups entry {entry!r} ({{id: <number>, path: group/subgroup}})")
    repos = []
    for repo in gh.get("repos") or []:
        if not _GITHUB_REPO.fullmatch(repo):
            raise ConfigError(f"bad GitHub repo {repo!r} (owner/name)")
        repos.append(repo.lower().removesuffix(".git"))

    def some_repos(key: str) -> List[str]:
        """github.<key>: repositories out of github.repos; missing means none (fail closed)."""
        value = gh.get(key, [])
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ConfigError(f"github.{key} must be a list of strings")
        for repo in value:
            if repo.lower() not in repos:
                raise ConfigError(f"github.{key}: {repo!r} is not in github.repos")
        return [repo.lower() for repo in value]

    github_host = str(gh.get("host", "github.com"))
    default_api = "https://api.github.com" if github_host == "github.com" else f"https://{github_host}/api/v3"
    github_api = str(gh.get("api_base", default_api)).rstrip("/")
    if not github_api.startswith("https://"):
        raise ConfigError("github.api_base must be https://")
    key_path = keys_dir / gh["key"] if gh.get("key") else None
    metrics_file = data.get("metrics_file")
    if metrics_file is not None and not isinstance(metrics_file, str):
        raise ConfigError("metrics_file must be a path string")
    interval = data.get("metrics_interval", DEFAULT_INTERVAL)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ConfigError("metrics_interval must be a number of seconds")
    return Settings(
        clients=clients,
        gitlab_base=base,
        gitlab_groups=list(gl.get("groups") or []),
        gitlab_token=secret(gl.get("token", "")),
        api_token=secret(gl.get("api_token", "")),
        api_write_token=secret(gl.get("api_write_token", "")),
        api_create_token=secret(gl.get("api_create_token", "")),
        gitlab_retry_groups=retry_groups,
        gitlab_merge_groups=merge_groups,
        gitlab_auto_merge_projects=list(auto_projects),
        gitlab_auto_merge_protected_paths=list(protected),
        auto_merge_token=secret(gl.get("auto_merge_token", "")),
        gitlab_project_groups=[dict(e) for e in project_groups],
        api_redirect_hosts=[str(x) for x in gl.get("api_redirect_hosts", DEFAULT_REDIRECT_HOSTS)],
        github_host=github_host,
        github_api_base=github_api,
        github_api_token=secret(gh.get("api_token", "")),
        github_api_create_token=secret(gh.get("api_create_token", "")),
        github_api_write_token=secret(gh.get("api_write_token", "")),
        github_merge_repos=some_repos("merge_repos"),
        github_retry_repos=some_repos("retry_repos"),
        github_redirect_hosts=[str(x) for x in gh.get("api_redirect_hosts", [])],
        github_repos=repos,
        github_key=str(key_path) if key_path and key_path.is_file() else "",
        known_hosts=str(gh.get("known_hosts", "/etc/ssh/ssh_known_hosts")),
        http_tcp=str((data.get("http") or {}).get("tcp", "")),
        http_unix=str((data.get("http") or {}).get("unix", "")),
        ssh_tcp=str((data.get("ssh") or {}).get("tcp", "")),
        ssh_unix=str((data.get("ssh") or {}).get("unix", "")),
        events_dir=str(data.get("events_dir", "")),
        clone_events=bool(data.get("clone_events", False)),
        metrics_file=metrics_file or "",
        metrics_interval=max(MIN_INTERVAL, float(interval)),
    )


_WANT = re.compile(rb"[0-9a-f]{4}want [0-9a-f]{40}")
_HAVE = re.compile(rb"[0-9a-f]{4}have [0-9a-f]{40}")
_DEEPEN = re.compile(rb"[0-9a-f]{4}deepen")


class FetchSniffer:
    """Looks at the start of what a git client sends during a fetch to tell a
    fresh clone from an ordinary fetch. Only reads; the stream itself is
    relayed unchanged. Beyond `limit` bytes it gives up and says "not fresh"."""

    def __init__(self, gzip: bool = False, limit: int = 256 * 1024):
        self.buf = bytearray()
        self.limit = limit
        self.overflow = False
        self._z = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzip else None

    def feed(self, chunk: bytes) -> None:
        if self.overflow or not chunk:
            return
        if self._z is not None:
            try:
                chunk = self._z.decompress(chunk, self.limit + 1)
            except zlib.error:
                self.overflow = True
                return
        self.buf += chunk
        if len(self.buf) > self.limit:
            self.overflow = True

    @property
    def fresh_clone(self) -> bool:
        data = bytes(self.buf)
        return (not self.overflow and bool(_WANT.search(data))
                and not _HAVE.search(data) and not _DEEPEN.search(data))


def record_event(settings: Settings, kind: str, host: str, repo: str, client: str) -> None:
    """One file per event in events_dir (written atomically: a reader never
    sees half a file). Failing to record never fails the git operation."""
    if not settings.events_dir:
        return
    event = {"type": kind, "host": host, "repo": repo, "client": client, "ts": int(time.time())}
    name = f"{time.time_ns()}-{secrets.token_hex(4)}.json"
    try:
        tmp = os.path.join(settings.events_dir, f".{name}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(event, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(settings.events_dir, name))
    except OSError as exc:
        logger.warning("%s event not recorded: %s", kind, exc)
        return
    if kind == "push":
        settings.metrics.push_event(client)


def record_push(settings: Settings, host: str, repo: str, client: str) -> None:
    record_event(settings, "push", host, repo, client)


# =============================================================================
# HTTP side (GitLab)
# =============================================================================
def classify_gitlab(path: str, query: str, groups: Sequence[str]) -> Optional[Tuple[str, str, str]]:
    """'/gitlab.com/<group>/.../<repo>.git/<endpoint>' -> (upstream path, service, repo) or None.

    Only the three smart-HTTP endpoints of repositories in an allowed group.
    """
    m = re.fullmatch(rf"/gitlab\.com/((?:{_NAME}/)+{_NAME}?)(?:\.git)?/(info/refs|git-upload-pack|git-receive-pack)", path)
    if not m:
        return None
    repo, endpoint = m.group(1), m.group(2)
    if any(seg in (".", "..") or seg.endswith(".") for seg in repo.split("/")):
        return None
    if repo.split("/", 1)[0] not in groups:
        return None
    if endpoint == "info/refs":
        service = (parse_qs(query).get("service") or [""])[0]
        if service not in _SERVICES:
            return None
    else:
        service = endpoint
    return f"/{repo}.git/{endpoint}", service, repo


class Trace:
    """What one request tells the metrics (filled in as the request goes along)."""

    def __init__(self, kind: str = "other"):
        self.kind = kind
        self.client: Optional[str] = None       # None: no valid token (-> "unknown")
        self.status: object = None              # HTTP code, or "ok"/"refused"/"error" for SSH
        self.upstream_error = False
        self.started = time.monotonic()

    def finish(self, metrics: Metrics) -> None:
        """Record it; metrics must never break a request."""
        try:
            if self.status is not None:
                metrics.observe(self.client, self.kind, self.status, time.monotonic() - self.started)
            if self.upstream_error:
                metrics.upstream_error(self.kind)
        except Exception:
            logger.debug("metrics not recorded", exc_info=True)


def note_refusal(metrics: Metrics, client: Optional[str], reason: str) -> None:
    try:
        metrics.refused(client, reason)
    except Exception:
        logger.debug("metrics not recorded", exc_info=True)


def _basic_password(headers: Dict[str, str]) -> str:
    value = headers.get("authorization", "")
    if not value.lower().startswith("basic "):
        return ""
    try:
        decoded = base64.b64decode(value[6:].strip()).decode()
    except ValueError:
        return ""
    return decoded.split(":", 1)[1] if ":" in decoded else ""


async def _plain(send: Send, status: int, text: str, extra: Optional[List[Tuple[bytes, bytes]]] = None) -> None:
    body = (text + "\n").encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())] + (extra or [])})
    await send({"type": "http.response.body", "body": body})


class GitHTTP:
    def __init__(self, settings: Settings, client: Optional[httpx.AsyncClient] = None):
        from .github_api import GitHubAPI
        from .gitlab_api import GitLabAPI

        self.s = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=15.0), follow_redirects=False)
        self.api = GitLabAPI(settings, client)
        self.github_api = GitHubAPI(settings, client)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        if scope.get("path", "").startswith("/api/v3/"):          # GitHub; GitLab's is /api/v4
            await self.github_api(scope, receive, send)
            return
        if scope.get("path", "").startswith("/api/"):
            await self.api(scope, receive, send)
            return
        trace = Trace()

        async def tracked_send(message: dict) -> None:
            if message["type"] == "http.response.start" and trace.status is None:
                trace.status = message["status"]
            await send(message)

        try:
            await self._git(scope, receive, tracked_send, trace)
        finally:
            trace.finish(self.s.metrics)

    async def _git(self, scope: Scope, receive: Receive, send: Send, trace: Trace) -> None:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers") or []}
        query = scope.get("query_string", b"").decode()
        route = classify_gitlab(scope.get("path", ""), query, self.s.gitlab_groups)
        method = scope.get("method", "")
        if route is None or (method, route[0].endswith("info/refs")) not in (("GET", True), ("POST", False)):
            await _plain(send, 404, "git-proxy: not an allowed git endpoint")
            return
        upstream_path, service, repo = route
        trace.kind = "git_push" if service == "git-receive-pack" else "git_fetch"
        client = self.s.client(_basic_password(headers))
        if client is not None:
            trace.client = client.name
        if client is None:
            note_refusal(self.s.metrics, None, "bad_token")
            # git retries with the credentials from its URL after this challenge.
            await _plain(send, 401, "git-proxy: client token required",
                         [(b"www-authenticate", b'Basic realm="git-proxy"')])
            return
        if service == "git-receive-pack" and not client.push:
            logger.warning("refused push by %s to %s", client.name, repo)
            note_refusal(self.s.metrics, client.name, "fetch_only")
            await _plain(send, 403, f"git-proxy: {client.name} may only fetch")
            return
        if not self.s.gitlab_token:
            await _plain(send, 503, "git-proxy: GitLab token not configured on the workstation")
            return

        out = {k: v for k, v in headers.items() if k in _PASS_REQUEST}
        out["authorization"] = "Basic " + base64.b64encode(f"oauth2:{self.s.gitlab_token}".encode()).decode()
        url = self.s.gitlab_base + upstream_path + (f"?{query}" if query else "")

        sniff = None
        if (self.s.clone_events and client.push and method == "POST" and service == "git-upload-pack"):
            sniff = FetchSniffer(gzip="gzip" in headers.get("content-encoding", "").lower())

        head = b""                                       # the start of a push, read before anything is sent
        ended = False
        if service == "git-receive-pack" and method == "POST":
            head, ended, why = await read_push_commands(receive)
            if "content-encoding" in headers:
                why = "compressed pushes are not supported"
            if why:
                logger.warning("refused push by %s to %s: %s", client.name, repo, why)
                note_refusal(self.s.metrics, client.name, "other")
                await _plain(send, 403, f"git-proxy: {why}")
                return

        async def body():
            if head:
                yield head
            if ended:
                return
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message.get("body"):
                    if sniff is not None:
                        sniff.feed(message["body"])
                    yield message["body"]
                if not message.get("more_body"):
                    return

        try:
            request = self.client.build_request(method, url, headers=out,
                                                content=body() if method == "POST" else None)
            response = await self.client.send(request, stream=True)
        except httpx.HTTPError as exc:
            logger.error("GitLab unreachable: %s", type(exc).__name__)
            trace.upstream_error = True
            await _plain(send, 502, "git-proxy: GitLab unreachable")
            return
        try:
            await send({"type": "http.response.start", "status": response.status_code,
                        "headers": [(k.encode(), v.encode()) for k, v in response.headers.items()
                                    if k.lower() not in _HOP_BY_HOP]})
            async for chunk in response.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            await response.aclose()
        logger.info("gitlab %s %s %s -> %s", client.name, service, repo, response.status_code)
        trace.upstream_error = response.status_code >= 500
        if service == "git-receive-pack" and method == "POST" and response.status_code == 200:
            record_push(self.s, "gitlab.com", repo, client.name)
        if sniff is not None and response.status_code == 200 and sniff.fresh_clone:
            trace.kind = "git_clone"
            record_event(self.s, "clone", "gitlab.com", repo, client.name)


# =============================================================================
# SSH relay (GitHub)
# =============================================================================
async def _pipe(reader: asyncio.StreamReader, writer, close_with: Optional[Callable[[], None]] = None,
                sniff: Optional["FetchSniffer"] = None) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            if sniff is not None:
                sniff.feed(chunk)
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        if close_with:
            close_with()


MAX_PUSH_COMMANDS = 4 * 1024 * 1024


def push_commands(data: bytes | bytearray, pos: int = 0) -> tuple[bool, str, int]:
    """(whether the list of refs at the start of a push is complete, why the push is refused or "",
    where to go on when more has arrived).

    WHY push options are refused: GitLab opens, changes and merges merge requests on
    "git push -o merge_request...", in the name of the token's account and without the API's checks.
    """
    while len(data) >= pos + 4:
        size = bytes(data[pos:pos + 4])
        if not re.fullmatch(rb"[0-9a-fA-F]{4}", size):
            return True, "not a git push", pos
        length = int(size, 16)
        if length == 0:
            return True, "", pos
        if length < 4:
            return True, "not a git push", pos
        if len(data) < pos + length:
            break
        _, _, capabilities = bytes(data[pos + 4:pos + length]).partition(b"\0")
        if any(c.split(b"=")[0] == b"push-options" for c in re.split(rb"[\s\0]+", capabilities)):
            return True, "push options (git push -o) are not allowed", pos
        pos += length
    return False, "", pos


async def read_push_commands(receive: Receive) -> tuple[bytes, bool, str]:
    """(what was read, whether the request ended, why the push is refused or "")."""
    data = bytearray()
    pos = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return bytes(data), True, "the push ended early"
        data += message.get("body", b"")
        ended = not message.get("more_body")
        done, why, pos = push_commands(data, pos)
        if done or ended:
            return bytes(data), ended, why if done else "not a git push"
        if len(data) > MAX_PUSH_COMMANDS:
            return bytes(data), False, "too many refs in one push"


class SSHRelay:
    def __init__(self, settings: Settings, spawn=None):
        self.s = settings
        self.spawn = spawn or asyncio.create_subprocess_exec

    def check(self, header: dict) -> Tuple[Optional[str], Optional[Client], str, str, str]:
        """Returns (error, client, service, repo, protocol)."""
        return self._check(header)[:5]

    def _check(self, header: dict) -> Tuple[Optional[str], Optional[Client], str, str, str, str]:
        """Like check, plus a short fixed reason code (for the metrics) as the last item."""
        client = self.s.client(str(header.get("token", "")))
        if client is None:
            return "client token required", None, "", "", "", "bad_token"
        service = str(header.get("service", ""))
        if service not in _SERVICES:
            return f"service {service!r} not allowed", client, "", "", "", "method_not_allowed"
        m = _GITHUB_REPO.fullmatch(str(header.get("repo", "")).strip("/"))
        if not m or ".." in m.group(0):
            return "bad repository name", client, service, "", "", "group_not_allowed"
        repo = f"{m.group(1)}/{m.group(2)}".lower()
        if repo not in self.s.github_repos:
            return f"{repo} is not on the allowed list", client, service, repo, "", "group_not_allowed"
        if service == "git-receive-pack" and not client.push:
            return f"{client.name} may only fetch", client, service, repo, "", "fetch_only"
        if not self.s.github_key:
            return "GitHub key not configured on the workstation", client, service, repo, "", "other"
        protocol = str(header.get("protocol", ""))
        return None, client, service, repo, protocol if _PROTOCOL.fullmatch(protocol) else "", ""

    def ssh_argv(self, service: str, repo: str, protocol: str) -> List[str]:
        argv = ["ssh", "-i", self.s.github_key,
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self.s.known_hosts}",
                "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "ConnectTimeout=20"]
        if protocol:
            argv += ["-o", f"SetEnv=GIT_PROTOCOL={protocol}"]
        return argv + [f"git@{self.s.github_host}", f"{service} '{repo}.git'"]

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        trace = Trace()
        try:
            await self._handle(reader, writer, trace)
        except BaseException:
            if trace.status is None:
                trace.status = "error"
            raise
        finally:
            trace.finish(self.s.metrics)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, trace: Trace) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 15)
            header = json.loads(line) if line.endswith(b"\n") and len(line) < 4096 else {}
        except (asyncio.TimeoutError, ValueError, asyncio.LimitOverrunError):
            header = {}
        error, client, service, repo, protocol, reason = self._check(header if isinstance(header, dict) else {})
        trace.kind = {"git-upload-pack": "ssh_fetch", "git-receive-pack": "ssh_push"}.get(service, "other")
        trace.client = client.name if client else None
        if error:
            trace.status = "refused"
            note_refusal(self.s.metrics, trace.client, reason)
            logger.warning("github refused (%s): %s", client.name if client else "?", error)
            writer.write(f"ERR {error}\n".encode())
            await writer.drain()
            writer.close()
            return
        proc = await self.spawn(*self.ssh_argv(service, repo, protocol),
                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE)
        writer.write(b"OK\n")
        await writer.drain()

        def close_stdin() -> None:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()

        sniff = FetchSniffer() if (self.s.clone_events and client.push and service == "git-upload-pack") else None
        answered = False

        async def answers() -> None:
            nonlocal answered
            while chunk := await proc.stdout.read(65536):
                answered = True
                writer.write(chunk)
                await writer.drain()

        # ssh decides when it is over. Waiting for the client's side too would hang when ssh
        # fails: git keeps its side open until it gets an answer.
        upstream = asyncio.create_task(_pipe(reader, proc.stdin, close_stdin, sniff))
        errors = asyncio.create_task(proc.stderr.read())
        try:
            await answers()
        except ConnectionError:
            pass                                     # the client is gone
        finally:
            upstream.cancel()
            await asyncio.gather(upstream, return_exceptions=True)
            try:
                code = await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
                code = await proc.wait()
        stderr = (await errors).decode("utf-8", "replace").strip()
        if code != 0 and not answered:
            # A git "ERR" packet, which git shows as "remote error: ...".
            text = f"ERR git-proxy: GitHub: {(stderr.splitlines() or ['no answer'])[-1][:200]}".encode()
            try:
                writer.write(b"%04x" % (len(text) + 4) + text)
                await writer.drain()
            except ConnectionError:
                pass
        writer.close()
        trace.status = "ok" if code == 0 else "error"
        trace.upstream_error = code == 255          # ssh itself could not talk to GitHub
        logger.info("github %s %s %s -> exit %s %s", client.name, service, repo, code, stderr[-200:])
        if service == "git-receive-pack" and code == 0:
            record_push(self.s, "github.com", repo, client.name)
        if sniff is not None and code == 0 and sniff.fresh_clone:
            record_event(self.s, "clone", "github.com", repo, client.name)


# =============================================================================
async def serve(settings: Settings) -> None:
    import uvicorn

    servers = []
    app = GitHTTP(settings)
    if settings.http_tcp:
        host, port = settings.http_tcp.rsplit(":", 1)
        if host not in ("127.0.0.1", "::1"):
            raise ConfigError("the HTTP front door must stay on loopback")
        servers.append(uvicorn.Server(uvicorn.Config(app, host=host, port=int(port), log_level="warning",
                                                      proxy_headers=False, server_header=False)))
    if settings.http_unix:
        servers.append(uvicorn.Server(uvicorn.Config(app, uds=settings.http_unix, log_level="warning",
                                                      proxy_headers=False, server_header=False)))
    relay = SSHRelay(settings)
    tasks = [s.serve() for s in servers]
    if settings.ssh_tcp:
        host, port = settings.ssh_tcp.rsplit(":", 1)
        if host not in ("127.0.0.1", "::1"):
            raise ConfigError("the SSH relay must stay on loopback")
        tasks.append((await asyncio.start_server(relay.handle, host, int(port))).serve_forever())
    if settings.ssh_unix:
        if os.path.exists(settings.ssh_unix):
            os.unlink(settings.ssh_unix)
        server = await asyncio.start_unix_server(relay.handle, settings.ssh_unix)
        os.chmod(settings.ssh_unix, 0o666)  # access is decided by the directory
        tasks.append(server.serve_forever())
    writer = MetricsWriter(settings.metrics, settings.metrics_file, settings.metrics_interval) if settings.metrics_file else None
    if writer:
        writer.start()
    try:
        await asyncio.gather(*tasks)
    finally:
        if writer:
            writer.stop()


def main() -> None:
    logging.basicConfig(level=os.environ.get("GIT_PROXY_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(serve(load_settings(os.environ.get("GIT_PROXY_CONFIG", "/etc/git-proxy/config.json"))))


if __name__ == "__main__":
    main()
