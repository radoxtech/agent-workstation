"""GitHub REST API for clients that hold no GitHub token.

    GET http://127.0.0.1:8092/api/v3/repos/<owner>/<repo>/actions/runs ...

Clients with ``"api": true`` may read; they authenticate with their LOCAL client
token (Bearer, "token" or Basic), which the proxy removes before it adds the real
one. Only repositories in ``github.repos`` pass, given by name (never by id).

  * ``api``         GET and HEAD of the repository, pull requests, issue comments,
                    commits, branches, labels, deployments, checks and Actions
                    (runs, jobs, logs, artifacts), plus /user and /rate_limit;
                    sent with ``github.api_token``.
  * ``api_create``  open a pull request from a branch of the same repository, change
                    its title and body, comment; sent with ``github.api_create_token``.
  * ``api_write``   the same, plus closing, reopening and changing the base of a pull
                    request and reviews without approval; merging, approving and
                    updating the branch only in ``github.merge_repos``; re-running CI
                    only in ``github.retry_repos``; sent with ``github.api_write_token``.

Missing or empty lists mean "nowhere"; a missing token answers 503. There is no
GraphQL, so ``gh pr create`` and GitHub's own auto-merge do not work through here.
Secrets, variables, settings, keys, hooks, collaborators, environments and workflow
dispatches never pass.

A write's body must be a JSON object with known fields only. The proxy sends its own
encoding of what it checked, so GitHub cannot read the body differently. Logs and
artifacts, which GitHub redirects to its storage, are followed here without the
token, to allowed hosts only. One log line per request, without headers or bodies.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Dict, FrozenSet, NamedTuple, Optional
from urllib.parse import urlsplit

import httpx

from .gitlab_api import MAX_WRITE_BODY, ClientGone, clean_query, has_quick_action, read_body

logger = logging.getLogger("git_proxy.github")

PREFIX = "/api/v3"
_GLOBAL = {"/user", "/rate_limit"}
_REPO = re.compile(r"/repos/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<name>[A-Za-z0-9_.-]+)(?P<rest>(?:/.*)?)")
_REF = r"[A-Za-z0-9_.\-%+]+"            # a branch, "/" in it encoded as %2F
_SHA = r"[0-9a-fA-F]{7,64}"
_READ = re.compile("|".join([
    r"",
    r"/pulls", r"/pulls/\d+", r"/pulls/\d+/(?:commits|files|reviews|comments)",
    r"/issues/\d+/comments", r"/labels",
    r"/commits", rf"/commits/{_SHA}", rf"/commits/{_SHA}/(?:status|statuses|check-runs|check-suites|pulls)",
    r"/branches", rf"/branches/{_REF}",
    r"/deployments", r"/deployments/\d+", r"/deployments/\d+/statuses",
    r"/check-runs/\d+", r"/check-runs/\d+/annotations",
    r"/actions/workflows", r"/actions/runs", r"/actions/runs/\d+", r"/actions/runs/\d+/(?:jobs|artifacts|logs)",
    r"/actions/jobs/\d+", r"/actions/jobs/\d+/logs",
    r"/actions/artifacts", r"/actions/artifacts/\d+", r"/actions/artifacts/\d+/zip",
]))
# ".." and "%2E" would leave the repository; an encoded "/" is fine only inside a branch name.
_BAD = re.compile(r"\.\.|%2[eE]|%00|%5[cC]|//|\\")
_BLOCKED = re.compile(r"/(?:secrets|variables|hooks|keys|collaborators|environments|dispatches)(?:/|$)"
                      r"|(?:/|%2f)protection(?:/|%2f|$)", re.I)
_BRANCH = re.compile(r"/branches/[^/]+")

# Where GitHub sends log and artifact downloads (signed URLs: no token needed or sent);
# the hosts are listed under domains.actions at https://api.github.com/meta.
_STORAGE = re.compile(r"(?:productionresultssa\d{1,3}\.blob\.core\.windows\.net"
                      r"|[a-z0-9-]+\.actions\.githubusercontent\.com)")
_PASS_REQUEST = {"accept", "user-agent", "if-none-match", "if-modified-since", "range",
                 "x-github-api-version"}
_PASS_STORAGE = {"accept", "user-agent", "accept-encoding", "range"}
# A short-lived clone credential GitHub may put into repository objects.
_SECRET_FIELD = "temp_clone_token"
_HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "server", "date", "set-cookie"}
_REDIRECTS = (301, 302, 303, 307, 308)


class Write(NamedTuple):
    """One allowed kind of write."""
    method: str
    path: "re.Pattern[str]"
    create: Optional[FrozenSet[str]]       # fields an api_create client may send; None: not for it
    write: FrozenSet[str]                  # fields an api_write client may send
    needs: str = ""                        # "merge" or "retry": only in that list of repositories


def _w(method: str, path: str, create: Optional[str], write: str, needs: str = "") -> Write:
    return Write(method, re.compile(path), None if create is None else frozenset(create.split()),
                 frozenset(write.split()), needs)


_COMMENT = "body commit_id path line side start_line start_side subject_type in_reply_to"
WRITES = (
    _w("POST", r"/pulls", "title head base body draft", "title head base body draft maintainer_can_modify"),
    _w("PATCH", r"/pulls/\d+", "title body", "title body state base maintainer_can_modify"),
    # Pull requests are issues to GitHub: this also comments on plain issues.
    _w("POST", r"/issues/\d+/comments", "body", "body"),
    _w("POST", r"/pulls/\d+/comments", _COMMENT, _COMMENT),
    _w("POST", r"/pulls/\d+/comments/\d+/replies", "body", "body"),
    _w("POST", r"/pulls/\d+/reviews", None, "body event commit_id"),
    _w("PUT", r"/pulls/\d+/merge", None, "commit_title commit_message sha merge_method", "merge"),
    _w("PUT", r"/pulls/\d+/update-branch", None, "expected_head_sha", "merge"),
    # No fields: enable_debug_logging would put more into the logs than usual.
    _w("POST", r"/actions/runs/\d+/(?:rerun|rerun-failed-jobs)", None, "", "retry"),
    _w("POST", r"/actions/jobs/\d+/rerun", None, "", "retry"),
)
_WRITE_METHODS = {w.method for w in WRITES}


def split_repo(path: str) -> Optional[tuple]:
    """'/repos/<owner>/<repo><rest>' -> ("owner/repo" in lower case, rest), or None."""
    if _BAD.search(path):
        return None
    m = _REPO.fullmatch(path)
    if not m or m.group("name") == ".":
        return None
    return f"{m.group('owner')}/{m.group('name')}".lower(), m.group("rest")


def readable(rest: str) -> bool:
    if _READ.fullmatch(rest) is None:
        return False
    if _BRANCH.fullmatch(rest):                           # a branch may be called "keys"
        return not re.search(r"%2fprotection(?:%2f|$)", rest, re.I)
    return not _BLOCKED.search(rest)


def find_write(method: str, rest: str) -> Optional[Write]:
    return next((w for w in WRITES if w.method == method and w.path.fullmatch(rest)), None)


def client_token(headers: Dict[str, str]) -> str:
    """The local client token: "Bearer x", "token x" (gh) or the Basic password."""
    kind, _, value = headers.get("authorization", "").partition(" ")
    value = value.strip()
    if kind.lower() in ("bearer", "token"):
        return value
    if kind.lower() == "basic":
        try:
            decoded = base64.b64decode(value).decode()
        except ValueError:
            return ""
        return decoded.split(":", 1)[1] if ":" in decoded else ""
    return ""


def _object(body: bytes) -> Optional[dict]:
    """The JSON object in a body ({} when empty), or None."""
    if not body.strip():
        return {}
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):                  # RecursionError: absurdly deep nesting
        return None
    return data if isinstance(data, dict) else None


def without_secret(body: bytes) -> bytes:
    """A JSON answer without GitHub's clone credentials, at any depth."""
    if _SECRET_FIELD.encode() not in body:
        return body

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k != _SECRET_FIELD}
        return [clean(v) for v in value] if isinstance(value, list) else value

    return json.dumps(clean(json.loads(body))).encode()


class GitHubAPI:
    def __init__(self, settings, client: Optional[httpx.AsyncClient] = None):
        self.s = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=False)

    def _storage_allowed(self, host: str) -> bool:
        return bool(_STORAGE.fullmatch(host)) or host in self.s.github_redirect_hosts

    def _response_headers(self, response: httpx.Response, repo: str):
        local = f"http://{self.s.http_tcp}{PREFIX}" if self.s.http_tcp else ""
        base = re.escape(self.s.github_api_base)
        out = []
        for k, v in response.headers.items():
            if k.lower() in _HOP_BY_HOP:
                continue
            if k.lower() == "link" and local:
                # Pagination names the repository by id; send it back here, by name.
                v = re.sub(rf"{base}/repositories/\d+", lambda _: f"{local}/repos/{repo}", v)
                v = v.replace(self.s.github_api_base, local)
            out.append((k.encode(), v.encode()))
        return out

    async def _follow(self, response: httpx.Response, method: str, headers: Dict[str, str]):
        """(response, "") after following a download to GitHub's storage, or (None, why)."""
        for _ in range(3):
            if response.status_code not in _REDIRECTS:
                return response, ""
            location = response.headers.get("location", "")
            await response.aclose()
            target = urlsplit(location)
            host = target.hostname or ""
            api = urlsplit(self.s.github_api_base)
            if host == api.hostname and target.path.startswith(api.path + "/"):
                return None, "the repository was renamed or moved; update github.repos"
            if target.scheme != "https" or not self._storage_allowed(host):
                logger.warning("redirect to %s refused (not in github.api_redirect_hosts)", host or "?")
                return None, f"redirect to {host or '?'} is not allowed"
            request = self.client.build_request(method, location,
                                                headers={k: v for k, v in headers.items() if k in _PASS_STORAGE})
            response = await self.client.send(request, stream=True)
        await response.aclose()
        return None, "too many redirects"

    async def __call__(self, scope, receive, send) -> None:
        from .proxy import Trace

        method = scope.get("method", "")
        trace = Trace("api_read" if method in ("GET", "HEAD") else "api_write" if method in _WRITE_METHODS else "other")

        async def tracked_send(message) -> None:
            if message["type"] == "http.response.start" and trace.status is None:
                trace.status = message["status"]
            await send(message)

        try:
            await self._handle(scope, receive, tracked_send, trace)
        except ClientGone:
            logger.info("client disconnected before its request was complete; nothing sent")
        finally:
            trace.finish(self.s.metrics)

    async def _handle(self, scope, receive, send, trace) -> None:
        from .proxy import note_refusal

        started = time.monotonic()
        method = scope.get("method", "")
        raw = (scope.get("raw_path") or scope.get("path", "").encode()).decode("latin-1").split("?", 1)[0]
        query = clean_query(scope.get("query_string", b"").decode("latin-1"))
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        client = self.s.client(client_token(headers))
        name = client.name if client else "?"
        trace.client = client.name if client else None

        def log(status: int) -> None:
            logger.info("api %s %s %s -> %s %dms", name, method, raw + (f"?{query}" if query else ""), status,
                        (time.monotonic() - started) * 1000)

        async def refuse(status: int, text: str, reason: str = "other") -> None:
            if status in (401, 403):
                note_refusal(self.s.metrics, trace.client, reason)
            payload = json.dumps({"message": f"git-proxy: {text}"}).encode()     # the shape of GitHub's errors
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(payload)).encode())]})
            await send({"type": "http.response.body", "body": payload})
            log(status)

        if client is None:
            await refuse(401, "client token required", "bad_token")
            return
        if not client.api:
            await refuse(403, f"{client.name} may not use the GitHub API", "api_not_allowed")
            return
        path = raw[len(PREFIX):]
        repo, rest = split_repo(path) or ("", "")
        if path not in _GLOBAL and repo not in self.s.github_repos:
            await refuse(403, "not an allowed GitHub API path or repository", "path_not_allowed")
            return

        body: Optional[bytes] = None
        if method in ("GET", "HEAD"):
            if repo and not readable(rest):
                await refuse(403, "not an allowed GitHub API path", "path_not_allowed")
                return
            token = self.s.github_api_token
        elif method in _WRITE_METHODS:
            if not client.api_write and not client.api_create:
                await refuse(403, "the GitHub API is read-only here (GET, HEAD)", "method_not_allowed")
                return
            write = find_write(method, rest) if repo else None
            fields_allowed = write and (write.write if client.api_write else write.create)
            if write is None or fields_allowed is None:
                await refuse(403, "this write is not allowed here", "path_not_allowed")
                return
            if write.needs == "retry":
                trace.kind = "api_retry"
                if repo not in self.s.github_retry_repos:
                    await refuse(403, "CI re-runs are allowed only in github.retry_repos", "retry_group")
                    return
            if write.needs == "merge" and repo not in self.s.github_merge_repos:
                await refuse(403, "merges and branch updates are allowed only in github.merge_repos", "merge_group")
                return
            if not client.api_write:
                trace.kind = "api_create"
            token = self.s.github_api_write_token if client.api_write else self.s.github_api_create_token
            if query:                                    # one place for parameters, so one place is checked
                await refuse(403, "a write takes its parameters in the body", "field_not_allowed")
                return
            data = await read_body(receive, MAX_WRITE_BODY)
            if data is None:
                await refuse(413, "request body too large")
                return
            fields = _object(data)
            if fields is None:
                await refuse(403, "the body must be a JSON object", "body_invalid")
                return
            extra = sorted(set(fields) - fields_allowed)
            if extra:
                await refuse(403, f"field not allowed here: {extra[0]}", "field_not_allowed")
                return
            head = fields.get("head")
            if head is not None and (not isinstance(head, str) or head.count(":") > 1
                                     or ":" in head and head.split(":", 1)[0].lower() != repo.split("/")[0]):
                await refuse(403, "head must be a branch of the same repository", "field_not_allowed")
                return
            if rest.endswith("/reviews"):
                # Without an event GitHub keeps a pending review; approving counts towards merging.
                event = fields.get("event")
                if event not in ("COMMENT", "REQUEST_CHANGES", "APPROVE"):
                    await refuse(403, "event must be COMMENT, REQUEST_CHANGES or APPROVE", "field_not_allowed")
                    return
                if event == "APPROVE" and repo not in self.s.github_merge_repos:
                    await refuse(403, "approvals are allowed only in github.merge_repos", "merge_group")
                    return
            if not client.api_write and has_quick_action({k: [v] for k, v in fields.items() if v is not None}):
                # Bots and workflows that listen for "/merge" or "/deploy" would act on the token's rights.
                await refuse(403, "slash commands are not allowed here (a line may not start with '/')", "quick_action")
                return
            body = json.dumps(fields).encode() if fields else b""
        else:
            await refuse(403, "method not allowed on the GitHub API here", "method_not_allowed")
            return
        if not token:
            await refuse(503, "GitHub API token not configured on this machine")
            return

        out = {k: v for k, v in headers.items() if k in _PASS_REQUEST and v.isascii()}
        out.setdefault("accept", "application/vnd.github+json")
        out.setdefault("user-agent", "git-proxy")        # GitHub refuses requests without one
        out["accept-encoding"] = "identity"              # answers are checked below, so not compressed
        if body:
            out["content-type"] = "application/json"
        out["authorization"] = f"Bearer {token}"
        url = self.s.github_api_base + path + (f"?{query}" if query else "")
        try:
            response = await self.client.send(self.client.build_request(method, url, headers=out, content=body),
                                              stream=True)
            response, why = await self._follow(response, method, out)
        except httpx.HTTPError as exc:
            logger.error("GitHub API unreachable: %s", type(exc).__name__)
            trace.upstream_error = True
            await refuse(502, "GitHub unreachable")
            return
        if response is None:
            await refuse(502, why)
            return
        try:
            answer = self._response_headers(response, repo)
            if method != "HEAD" and "json" in response.headers.get("content-type", "").lower():
                try:
                    data = without_secret(await response.aread())
                except (ValueError, RecursionError, httpx.HTTPError) as exc:
                    logger.error("unreadable answer from GitHub: %s", type(exc).__name__)
                    trace.upstream_error = True
                    await refuse(502, "unreadable answer from GitHub")
                    return
                answer = [(k, v) for k, v in answer if k.lower() not in (b"content-length", b"content-encoding")]
                if response.status_code not in (204, 304):
                    answer.append((b"content-length", str(len(data)).encode()))
                await send({"type": "http.response.start", "status": response.status_code, "headers": answer})
                await send({"type": "http.response.body", "body": data})
                trace.upstream_error = response.status_code >= 500
                log(response.status_code)
                return
            await send({"type": "http.response.start", "status": response.status_code, "headers": answer})
            async for chunk in response.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            await response.aclose()
        trace.upstream_error = response.status_code >= 500
        log(response.status_code)
