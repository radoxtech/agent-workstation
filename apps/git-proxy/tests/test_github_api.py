"""GitHub's REST API against a fake GitHub: nothing here talks to the real one."""
import asyncio
import hashlib
import json

import httpx
import pytest

from git_proxy.github_api import find_write, readable, split_repo
from git_proxy.proxy import Client, ConfigError, GitHTTP, Settings, load_settings

READ, CREATE, WRITE, NOAPI = "t-read", "t-create", "t-write", "t-noapi"
REPO = "/api/v3/repos/example-org/webapp"
LOGS = "https://productionresultssa7.blob.core.windows.net/logs?sig=s"


def h(t):
    return hashlib.sha256(t.encode()).hexdigest()


class GitHub:
    def __init__(self):
        self.requests = []

    async def handler(self, request):
        self.requests.append(request)
        path = request.url.path
        if request.url.host != "api.github.com":
            return httpx.Response(200, stream=httpx.ByteStream(b"LOGS"))
        where = {"/actions/jobs/7/logs": LOGS, "/actions/jobs/8/logs": "https://evil.example.com/x",
                 "/actions/jobs/9/logs": "http://productionresultssa7.blob.core.windows.net/x",
                 "/actions/jobs/10/logs": "https://productionresultssa7.blob.core.windows.net.evil.example.com/x",
                 "/labels": "https://api.github.com/repositories/42/labels"}
        for tail, location in where.items():
            if path.endswith(tail):
                return httpx.Response(302, headers={"location": location})
        link = '<https://api.github.com/repositories/42/pulls?page=2>; rel="next"'
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":1}'), headers={"link": link})


def make(**kw):
    up = GitHub()
    base = dict(
        clients={h(READ): Client("reader", True, api=True), h(NOAPI): Client("noapi", True),
                 h(CREATE): Client("agent", True, api=True, api_create=True),
                 h(WRITE): Client("lead", True, api=True, api_write=True)},
        github_repos=["example-org/webapp", "example-org/sandbox"], github_api_token="gh-read",
        github_api_create_token="gh-create", github_api_write_token="gh-write",
        github_merge_repos=["example-org/sandbox"], github_retry_repos=["example-org/sandbox"],
        http_tcp="127.0.0.1:8092")
    base.update(kw)
    return GitHTTP(Settings(**base), httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


def call(app, method, path, body=b"", token=READ, query=b"", auth=None, headers=()):
    sent = []
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        sent.append(m)

    hs = [(b"authorization", (auth or f"Bearer {token}").encode())] + [(k.encode(), v.encode()) for k, v in headers]
    asyncio.run(app({"type": "http", "method": method, "path": path.replace("%2F", "/"), "raw_path": path.encode(),
                     "query_string": query, "headers": hs}, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return (start["status"], {k.decode(): v.decode() for k, v in start["headers"]},
            b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))


# --- reading ----------------------------------------------------------------------
@pytest.mark.parametrize("auth", [f"Bearer {READ}", f"token {READ}"])
def test_reads_with_the_real_token(auth):
    app, up = make()
    status, headers, body = call(app, "GET", REPO + "/pulls", auth=auth, query=b"state=open&access_token=leak",
                                 headers=[("cookie", "x=1")])
    assert status == 200 and json.loads(body) == {"ok": 1}
    (req,) = up.requests
    assert str(req.url) == "https://api.github.com/repos/example-org/webapp/pulls?state=open"
    assert req.headers["authorization"] == "Bearer gh-read" and "cookie" not in req.headers
    # Pagination names the repository by id; it must come back here, by name.
    assert headers["link"] == f'<http://127.0.0.1:8092{REPO}/pulls?page=2>; rel="next"'


@pytest.mark.parametrize("tail", [
    "", "/pulls/3", "/pulls/3/files", "/issues/3/comments", "/commits/abcdef1/check-runs", "/branches/feat%2Fx",
    "/branches/fix-secrets", "/branches/fix%2Fsecrets", "/branches/keys", "/actions/runs", "/actions/runs/5/jobs", "/actions/artifacts/5", "/check-runs/5/annotations"])
def test_readable_paths(tail):
    app, up = make()
    assert call(app, "GET", REPO + tail)[0] == 200 and len(up.requests) == 1


@pytest.mark.parametrize("path", [
    REPO + "/actions/secrets", REPO + "/actions/variables", REPO + "/hooks", REPO + "/keys", REPO + "/collaborators",
    REPO + "/environments", REPO + "/branches/main/protection", REPO + "/branches/main%2Fprotection",
    REPO + "/contents/README.md", REPO + "/../private", REPO + "/%2e%2e/private", REPO + "//pulls", REPO + "/pulls/",
    "/api/v3/repos/example-org/private/pulls", "/api/v3/repos/other/webapp", "/api/v3/repos/example-org/webapp%2Fx",
    "/api/v3/repositories/42/pulls", "/api/v3/graphql", "/api/v3/orgs/example-org", "/api/v3/user/repos",
    "/api/v3/", "/api/v3/search/code"])
def test_other_paths_are_refused(path):
    app, up = make()
    assert call(app, "GET", path, token=WRITE)[0] == 403 and up.requests == []


def test_repository_names_ignore_case():
    app, _ = make()
    assert call(app, "GET", "/api/v3/repos/Example-Org/WebApp/pulls")[0] == 200


@pytest.mark.parametrize("token,status", [("wrong", 401), ("", 401), (NOAPI, 403)])
def test_client_checks(token, status):
    app, up = make()
    code, _, body = call(app, "GET", REPO, token=token)
    assert code == status and "message" in json.loads(body) and up.requests == []


def test_missing_tokens_answer_503():
    app, up = make(github_api_token="", github_api_create_token="")
    assert call(app, "GET", REPO)[0] == 503
    assert call(app, "POST", REPO + "/issues/1/comments", {"body": "x"}, CREATE)[0] == 503 and up.requests == []


# --- downloads ----------------------------------------------------------------------
def test_logs_are_followed_without_the_token():
    app, up = make()
    status, _, body = call(app, "GET", REPO + "/actions/jobs/7/logs")
    assert status == 200 and body == b"LOGS"
    assert str(up.requests[1].url) == LOGS and "authorization" not in up.requests[1].headers


@pytest.mark.parametrize("job", [8, 9, 10])
def test_other_redirects_are_refused(job):
    app, up = make()
    assert call(app, "GET", REPO + f"/actions/jobs/{job}/logs")[0] == 502 and len(up.requests) == 1


def test_a_renamed_repository_is_not_followed():
    app, up = make()
    status, _, body = call(app, "GET", REPO + "/labels")
    assert status == 502 and b"renamed" in body and len(up.requests) == 1


# --- writing ------------------------------------------------------------------------
PR = {"title": "T", "head": "feat/x", "base": "main", "body": "Text"}


def test_opens_a_pull_request():
    app, up = make()
    assert call(app, "POST", REPO + "/pulls", PR, CREATE)[0] == 200
    (req,) = up.requests
    assert req.headers["authorization"] == "Bearer gh-create" and json.loads(req.content) == PR


@pytest.mark.parametrize("method,tail,body", [
    ("PATCH", "/pulls/3", {"title": "N", "body": "B"}), ("POST", "/issues/3/comments", {"body": "Hi"}),
    ("POST", "/pulls/3/comments", {"body": "Hi", "commit_id": "a", "path": "x", "line": 1}),
    ("POST", "/pulls/3/comments/9/replies", {"body": "Hi"}), ("POST", "/pulls", {**PR, "head": "example-org:feat/x"})])
def test_create_clients_may(method, tail, body):
    app, up = make()
    assert call(app, method, REPO + tail, body, CREATE)[0] == 200 and len(up.requests) == 1


@pytest.mark.parametrize("method,tail,body", [
    ("PATCH", "/pulls/3", {"state": "closed"}), ("PATCH", "/pulls/3", {"base": "release"}),
    ("POST", "/pulls", {**PR, "head": "someone:feat"}), ("POST", "/pulls", {**PR, "head": 5}), ("POST", "/pulls", {**PR, "head": "example-org:other:feat"}),
    ("PATCH", "/pulls/3", b'{"title":' + b"[" * 200_000),
    ("POST", "/pulls", {**PR, "head_repo": "someone/webapp"}), ("POST", "/pulls", {**PR, "maintainer_can_modify": True}),
    ("POST", "/issues/3/comments", {"body": "ok\n /merge"}), ("PATCH", "/pulls/3", {"body": "/deploy"}),
    ("POST", "/pulls/3/reviews", {"event": "APPROVE"}), ("PUT", "/pulls/3/merge", {}),
    ("POST", "/issues/3/labels", {"labels": ["x"]}), ("PATCH", "/issues/comments/3", {"body": "x"}),
    ("POST", "/actions/runs/3/rerun", b""), ("POST", "/issues/3/comments", b"[1]"),
    ("POST", "/issues/3/comments", b"body=x"), ("PUT", "/contents/x", {"message": "m"})])
@pytest.mark.parametrize("repo", ["webapp", "sandbox"])
def test_create_clients_may_not(method, tail, body, repo):
    app, up = make()
    assert call(app, method, f"/api/v3/repos/example-org/{repo}{tail}", body, CREATE)[0] == 403 and up.requests == []


def test_readers_write_nothing_and_a_query_is_refused():
    app, up = make()
    assert call(app, "POST", REPO + "/pulls", PR, READ)[0] == 403
    assert call(app, "POST", REPO + "/pulls", PR, CREATE, query=b"base=x")[0] == 403
    assert call(app, "DELETE", REPO, token=WRITE)[0] == 403 and up.requests == []


def test_a_large_body_is_refused():
    app, up = make()
    assert call(app, "POST", REPO + "/issues/3/comments", {"body": "x" * 1024 * 1024}, CREATE)[0] == 413
    assert up.requests == []


@pytest.mark.parametrize("method,tail,body", [
    ("PUT", "/pulls/3/merge", {"sha": "a" * 40}), ("PUT", "/pulls/3/update-branch", {}),
    ("POST", "/pulls/3/reviews", {"event": "APPROVE"}),
    ("POST", "/actions/runs/3/rerun", b""), ("POST", "/actions/runs/3/rerun-failed-jobs", b""),
    ("POST", "/actions/jobs/3/rerun", b"")])
def test_merges_and_reruns_only_in_their_repositories(method, tail, body):
    app, up = make()
    assert call(app, method, REPO + tail, body, WRITE)[0] == 403 and up.requests == []
    assert call(app, method, "/api/v3/repos/example-org/sandbox" + tail, body, WRITE)[0] == 200
    assert up.requests[0].headers["authorization"] == "Bearer gh-write"
    app, up = make(github_merge_repos=[], github_retry_repos=[])            # fail closed
    assert call(app, method, "/api/v3/repos/example-org/sandbox" + tail, body, WRITE)[0] == 403 and up.requests == []


def test_write_clients_close_and_review_anywhere():
    app, up = make()
    assert call(app, "PATCH", REPO + "/pulls/3", {"state": "closed"}, WRITE)[0] == 200
    assert call(app, "POST", REPO + "/pulls/3/reviews", {"event": "COMMENT", "body": "x"}, WRITE)[0] == 200
    assert call(app, "POST", REPO + "/pulls/3/reviews", {"body": "x"}, WRITE)[0] == 403
    assert len(up.requests) == 2


def test_no_debug_logging_on_a_rerun():
    app, up = make()
    assert call(app, "POST", "/api/v3/repos/example-org/sandbox/actions/runs/3/rerun",
                {"enable_debug_logging": True}, WRITE)[0] == 403 and up.requests == []


def test_helpers():
    assert split_repo("/repos/A/b/pulls") == ("a/b", "/pulls") and split_repo("/repos/a/../b") is None
    assert readable("/pulls") and not readable("/actions/secrets")
    assert find_write("POST", "/pulls") and find_write("POST", "/git/refs") is None


# --- config -------------------------------------------------------------------------
def test_load_settings(tmp_path):
    (tmp_path / "R").write_text("gh-r\n")
    cfg = tmp_path / "c.json"

    def load(**github):
        cfg.write_text(json.dumps({"keys_dir": str(tmp_path), "github": {"repos": ["Acme/App"], **github}}))
        return load_settings(str(cfg))

    s = load(api_token="R", merge_repos=["acme/app"])
    assert s.github_api_token == "gh-r" and s.github_merge_repos == ["acme/app"] and s.github_retry_repos == []
    assert s.github_api_base == "https://api.github.com"
    assert load(host="git.example.com").github_api_base == "https://git.example.com/api/v3"
    for bad in ({"merge_repos": ["acme/other"]}, {"retry_repos": "acme/app"}, {"api_base": "http://x"}):
        with pytest.raises(ConfigError):
            load(**bad)


# --- regressions from the security review -------------------------------------------
@pytest.mark.parametrize("prefix", ["\u00a0", "\u2028", "\u3000", "\ufeff", "\x0b", "\x0c", "\u200b", "ok\r", "ok\u2028 ", "ok\r\n\t"])
def test_slash_commands_behind_odd_whitespace(prefix):
    app, up = make()
    assert call(app, "POST", REPO + "/issues/3/comments", {"body": prefix + "/deploy"}, CREATE)[0] == 403
    assert up.requests == []


def test_ordinary_text_with_slashes_passes():
    app, up = make()
    assert call(app, "POST", REPO + "/issues/3/comments", {"body": "see src/app.py\nand/or this"}, CREATE)[0] == 200


@pytest.mark.parametrize("path,token", [("/api/v3/repos/example-org/sandbox/pulls/3/merge", "authorization"),
                                        ("/api/v4/projects/acme%2Fapp/merge_requests/3/merge", "private-token")])
def test_a_request_cut_short_is_never_sent(path, token):
    app, up = make(gitlab_groups=["acme"], gitlab_merge_groups=["acme/"], api_token="x", api_write_token="x")
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    value = WRITE if token == "private-token" else f"Bearer {WRITE}"
    asyncio.run(app({"type": "http", "method": "PUT", "path": path.replace("%2F", "/"), "raw_path": path.encode(),
                     "query_string": b"", "headers": [(token.encode(), value.encode())]}, receive, send))
    assert up.requests == [] and sent == []


def answering(status=200, headers=None, content=b"", **kw):
    async def handler(request):
        return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(content))
    base = dict(clients={h(READ): Client("reader", True, api=True)}, github_repos=["example-org/webapp"],
                github_api_token="gh-read", http_tcp="127.0.0.1:8092")
    return GitHTTP(Settings(**{**base, **kw}), httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_clone_credentials_are_removed():
    body = json.dumps({"name": "webapp", "temp_clone_token": "S3", "head": [{"repo": {"id": 1, "temp_clone_token": "S3"}}]})
    app = answering(headers={"content-type": "application/json", "content-length": str(len(body))}, content=body.encode())
    status, headers, out = call(app, "GET", REPO)
    assert status == 200 and json.loads(out) == {"name": "webapp", "head": [{"repo": {"id": 1}}]}
    assert headers["content-length"] == str(len(out))


def test_not_modified_and_headers_that_are_not_ascii():
    app = answering(304, {"content-type": "application/json", "etag": "x"})
    status, headers, out = call(app, "GET", REPO, headers=[("user-agent", "caf\xe9")])
    assert (status, out, headers["etag"]) == (304, b"", "x") and "content-length" not in headers


def test_enterprise_downloads_from_the_same_host():
    seen = []

    async def handler(request):
        seen.append(request)
        if request.url.path.startswith("/api/v3/"):
            return httpx.Response(302, headers={"location": "https://git.example.com/_services/log?sig=1"})
        return httpx.Response(200, stream=httpx.ByteStream(b"LOGS"))
    for hosts, status in ((["git.example.com"], 200), ([], 502)):
        app = GitHTTP(Settings(clients={h(READ): Client("reader", True, api=True)}, github_repos=["example-org/webapp"],
                               github_api_token="gh-read", github_api_base="https://git.example.com/api/v3",
                               github_redirect_hosts=hosts), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        assert call(app, "GET", REPO + "/actions/jobs/7/logs")[0] == status
    assert "authorization" not in seen[1].headers and len(seen) == 3
