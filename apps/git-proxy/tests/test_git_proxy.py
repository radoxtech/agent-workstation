import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest

from git_proxy.proxy import Client, GitHTTP, Settings, SSHRelay, classify_gitlab, load_settings, push_commands
from git_proxy.gitlab_api import GitLabAPI
from git_proxy.ssh_client import parse_args

PUSH_TOKEN, FETCH_TOKEN = "agent-token", "ops-token"


def h(t):
    return hashlib.sha256(t.encode()).hexdigest()


def settings(**kw):
    base = dict(
        clients={h(PUSH_TOKEN): Client("opencode", True), h(FETCH_TOKEN): Client("ops-bot", False)},
        gitlab_groups=["acme"], gitlab_token="glpat-real",
        github_repos=["example-org/search-mcp"], github_key="/keys/GITHUB_AGENT_SSH_KEY",
    )
    base.update(kw)
    return Settings(**base)


def basic(token):
    return "Basic " + base64.b64encode(f"git:{token}".encode()).decode()


class Recorder:
    def __init__(self):
        self.requests, self.bodies = [], []

    async def handler(self, request):
        self.requests.append(request)
        self.bodies.append(await request.aread())
        return httpx.Response(200, stream=httpx.ByteStream(b"PACK..."),
                              headers={"content-type": "application/x-git-upload-pack-result"})


async def call(app, method, path, query=b"", token=None, body=b""):
    sent = []
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    headers = [(b"git-protocol", b"version=2")]
    if token:
        headers.append((b"authorization", basic(token).encode()))
    await app({"type": "http", "method": method, "path": path, "query_string": query, "headers": headers}, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def run(c):
    return asyncio.run(c)


def app(rec, **kw):
    return GitHTTP(settings(**kw), client=httpx.AsyncClient(transport=httpx.MockTransport(rec.handler)))


# --- GitLab over HTTP ---------------------------------------------------------
def test_fetch_is_forwarded_with_the_real_token():
    rec = Recorder()
    status, _, body = run(call(app(rec), "GET", "/gitlab.com/acme/media-tools.git/info/refs",
                               b"service=git-upload-pack", FETCH_TOKEN))
    assert status == 200 and body == b"PACK..."
    req = rec.requests[0]
    assert str(req.url) == "https://gitlab.com/acme/media-tools.git/info/refs?service=git-upload-pack"
    assert base64.b64decode(req.headers["authorization"][6:]) == b"oauth2:glpat-real"
    assert req.headers["git-protocol"] == "version=2"


def test_without_client_token_git_gets_a_challenge():
    rec = Recorder()
    status, headers, _ = run(call(app(rec), "GET", "/gitlab.com/acme/x.git/info/refs", b"service=git-upload-pack"))
    assert status == 401 and headers[b"www-authenticate"].startswith(b"Basic")
    assert run(call(app(rec), "GET", "/gitlab.com/acme/x.git/info/refs",
                    b"service=git-upload-pack", "wrong"))[0] == 401
    assert rec.requests == []


def test_push_needs_push_right():
    rec = Recorder()
    q = b"service=git-receive-pack"
    assert run(call(app(rec), "GET", "/gitlab.com/acme/x.git/info/refs", q, FETCH_TOKEN))[0] == 403
    assert run(call(app(rec), "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", FETCH_TOKEN, b"x"))[0] == 403
    assert rec.requests == []
    assert run(call(app(rec), "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))[0] == 200
    assert rec.bodies[0] == b"0000PACK"


@pytest.mark.parametrize("path,query,method", [
    ("/gitlab.com/other-group/infra.git/info/refs", b"service=git-upload-pack", "GET"),   # other group
    ("/gitlab.com/acme/x.git/info/refs", b"service=git-upload-archive", "GET"),         # other service
    ("/gitlab.com/acme/x.git/info/refs", b"", "GET"),
    ("/gitlab.com/api/v4/projects", b"", "GET"),                                                 # API
    ("/gitlab.com/acme/../other-group/x.git/info/refs", b"service=git-upload-pack", "GET"),
    ("/github.com/example-org/x.git/info/refs", b"service=git-upload-pack", "GET"),                # other host
    ("/gitlab.com/acme/x.git/git-upload-pack", b"", "GET"),                             # wrong method
    ("/gitlab.com/acme/x.git/info/refs", b"service=git-upload-pack", "POST"),
])
def test_everything_else_is_refused(path, query, method):
    rec = Recorder()
    assert run(call(app(rec), method, path, query, PUSH_TOKEN))[0] == 404
    assert rec.requests == []


def test_subgroups_and_names_without_dot_git():
    assert classify_gitlab("/gitlab.com/acme/sub/repo/info/refs", "service=git-upload-pack",
                           ["acme"]) == ("/acme/sub/repo.git/info/refs", "git-upload-pack",
                                                  "acme/sub/repo")


def test_missing_gitlab_token():
    rec = Recorder()
    assert run(call(app(rec, gitlab_token=""), "GET", "/gitlab.com/acme/x.git/info/refs",
                    b"service=git-upload-pack", PUSH_TOKEN))[0] == 503


# --- GitHub SSH relay -----------------------------------------------------------
def test_relay_checks():
    relay = SSHRelay(settings())
    ok = relay.check({"token": PUSH_TOKEN, "service": "git-receive-pack",
                      "repo": "example-org/search-mcp.git", "protocol": "version=2"})
    assert ok[0] is None and ok[3] == "example-org/search-mcp" and ok[4] == "version=2"
    assert relay.check({"token": FETCH_TOKEN, "service": "git-receive-pack",
                        "repo": "example-org/search-mcp"})[0] == "ops-bot may only fetch"
    assert "not on the allowed list" in relay.check({"token": PUSH_TOKEN, "service": "git-upload-pack",
                                                      "repo": "example-org/private-stuff"})[0]
    assert relay.check({"token": "nope", "service": "git-upload-pack", "repo": "a/b"})[0] == "client token required"
    assert "not allowed" in relay.check({"token": PUSH_TOKEN, "service": "git-upload-archive", "repo": "a/b"})[0]
    assert relay.check({"token": PUSH_TOKEN, "service": "git-upload-pack", "repo": "../x/y"})[0]
    bad_proto = relay.check({"token": PUSH_TOKEN, "service": "git-upload-pack",
                             "repo": "example-org/search-mcp", "protocol": "version=2;x"})
    assert bad_proto[0] is None and bad_proto[4] == ""


def test_ssh_command_pins_key_and_host():
    argv = SSHRelay(settings()).ssh_argv("git-upload-pack", "example-org/x", "version=2")
    assert argv[:3] == ["ssh", "-i", "/keys/GITHUB_AGENT_SSH_KEY"]
    assert "StrictHostKeyChecking=yes" in argv and "BatchMode=yes" in argv and "SetEnv=GIT_PROTOCOL=version=2" in argv
    assert argv[-2:] == ["git@github.com", "git-upload-pack 'example-org/x.git'"]


def test_client_parses_what_git_passes():
    assert parse_args(["-o", "SendEnv=GIT_PROTOCOL", "git@github.com", "git-upload-pack 'example-org/x.git'"]) == \
        ("github.com", "git-upload-pack", "example-org/x.git")
    assert parse_args(["-p", "22", "git@github.com", "git-receive-pack '/example-org/x.git'"])[2] == "example-org/x.git"
    with pytest.raises(ValueError):
        parse_args(["git@github.com", "sh -c 'id'"])


@pytest.fixture
def short_dir():
    # A Unix socket path may have about 104 characters; pytest's tmp_path is longer on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="gp-") as d:
        yield Path(d)


def test_end_to_end_relay_with_real_client(tmp_path, short_dir):
    """git-proxy-ssh <-> relay <-> a fake ssh that echoes what it got."""
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import sys
        data = sys.stdin.buffer.read()
        sys.stdout.buffer.write(b"ARGS " + " ".join(sys.argv[1:]).encode() + b"\\n" + b"GOT " + data)
    """))
    fake_ssh.chmod(0o755)
    token_file = tmp_path / "token"
    token_file.write_text(PUSH_TOKEN)
    sock = str(short_dir / "s")

    async def scenario():
        relay = SSHRelay(settings())
        server = await asyncio.start_unix_server(relay.handle, sock)
        env = dict(os.environ, GIT_PROXY_SSH_ADDR=sock, GIT_PROXY_TOKEN_FILE=str(token_file), GIT_PROTOCOL="version=2",
                   PATH=f"{tmp_path}:{os.environ['PATH']}", PYTHONPATH=os.pathsep.join(sys.path))
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "git_proxy.ssh_client", "git@github.com",
            "git-receive-pack 'example-org/search-mcp.git'",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        out, err = await asyncio.wait_for(proc.communicate(b"PACK-DATA"), 20)
        server.close()
        return proc.returncode, out, err

    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{tmp_path}:{old_path}"  # the relay's spawn finds the fake ssh
    try:
        code, out, err = run(scenario())
    finally:
        os.environ["PATH"] = old_path
    assert code == 0, err
    assert b"git@github.com git-receive-pack 'example-org/search-mcp.git'" in out
    assert out.endswith(b"GOT PACK-DATA")


@pytest.mark.parametrize("service", ["git-upload-pack", "git-receive-pack"])
def test_a_failing_ssh_ends_the_session_with_its_reason(tmp_path, short_dir, service):
    """git keeps its side open while it waits, so the relay must not wait for git."""
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\necho 'git@github.com: Permission denied (publickey).' >&2\nexit 255\n")
    fake_ssh.chmod(0o755)
    (tmp_path / "token").write_text(PUSH_TOKEN)
    sock = str(short_dir / "s")

    async def scenario():
        server = await asyncio.start_unix_server(SSHRelay(settings()).handle, sock)
        env = dict(os.environ, GIT_PROXY_SSH_ADDR=sock, GIT_PROXY_TOKEN_FILE=str(tmp_path / "token"),
                   GIT_SSH_COMMAND=f"{sys.executable} -m git_proxy.ssh_client", GIT_SSH_VARIANT="ssh",
                   PYTHONPATH=os.pathsep.join(sys.path))
        command = (["git", "ls-remote", "git@github.com:example-org/search-mcp.git"] if service == "git-upload-pack" else
                   [sys.executable, "-m", "git_proxy.ssh_client", "git@github.com", f"{service} 'example-org/search-mcp.git'"])
        proc = await asyncio.create_subprocess_exec(*command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                    stderr=subprocess.PIPE, env=env)       # stdin stays open
        out, err = await asyncio.wait_for(asyncio.gather(proc.stdout.read(), proc.stderr.read()), 10)
        await proc.wait()
        server.close()
        return out + err

    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{tmp_path}:{old_path}"
    try:
        out = run(scenario())
    finally:
        os.environ["PATH"] = old_path
    assert b"git-proxy: GitHub: git@github.com: Permission denied (publickey)." in out
    assert b"Fatal Python error" not in out


def test_end_to_end_refusal_reaches_git(tmp_path, short_dir):
    token_file = tmp_path / "token"
    token_file.write_text(FETCH_TOKEN)
    sock = str(short_dir / "s")

    async def scenario():
        server = await asyncio.start_unix_server(SSHRelay(settings()).handle, sock)
        env = dict(os.environ, GIT_PROXY_SSH_ADDR=sock, GIT_PROXY_TOKEN_FILE=str(token_file),
                   PYTHONPATH=os.pathsep.join(sys.path))
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "git_proxy.ssh_client", "git@github.com",
            "git-receive-pack 'example-org/search-mcp.git'",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        out, err = await asyncio.wait_for(proc.communicate(b""), 20)
        server.close()
        return proc.returncode, err

    code, err = run(scenario())
    assert code == 1 and b"may only fetch" in err


def test_load_settings(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "GITLAB_AGENT_TOKEN").write_text("glpat-1\n")
    (keys / "GITHUB_AGENT_SSH_KEY").write_text("-----BEGIN OPENSSH " "PRIVATE KEY-----\n")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({
        "keys_dir": str(keys),
        "gitlab": {"groups": ["acme"], "token": "GITLAB_AGENT_TOKEN"},
        "github": {"repos": ["Example-Org/Search-MCP.git"], "key": "GITHUB_AGENT_SSH_KEY"},
        "clients": {h("t"): {"name": "x", "push": True}},
        "http": {"tcp": "127.0.0.1:8092"},
    }))
    s = load_settings(str(cfg))
    assert s.gitlab_token == "glpat-1" and s.github_key.endswith("GITHUB_AGENT_SSH_KEY")
    assert s.github_repos == ["example-org/search-mcp"]
    assert s.client("t").push and s.client("other") is None


# --- push events --------------------------------------------------------------
def events(d):
    return [json.loads(p.read_text()) for p in sorted(d.iterdir()) if p.suffix == ".json"]


def test_successful_push_records_an_event(tmp_path):
    rec = Recorder()
    a = app(rec, events_dir=str(tmp_path))
    run(call(a, "GET", "/gitlab.com/acme/media-tools.git/info/refs", b"service=git-receive-pack", PUSH_TOKEN))
    assert events(tmp_path) == []                                   # the ref advertisement is not a push
    run(call(a, "POST", "/gitlab.com/acme/media-tools.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))
    [ev] = events(tmp_path)
    assert ev["host"] == "gitlab.com" and ev["repo"] == "acme/media-tools" and ev["client"] == "opencode"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]   # no temp files left
    assert oct(next(tmp_path.iterdir()).stat().st_mode & 0o777) == "0o644"


def test_fetch_and_refused_push_record_nothing(tmp_path):
    rec = Recorder()
    a = app(rec, events_dir=str(tmp_path))
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-upload-pack", b"", FETCH_TOKEN, b"want"))
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", FETCH_TOKEN, b"0000PACK"))
    assert events(tmp_path) == []


def test_unwritable_events_dir_does_not_fail_the_push(tmp_path):
    rec = Recorder()
    status = run(call(app(rec, events_dir=str(tmp_path / "missing")), "POST",
                      "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))[0]
    assert status == 200


# --- clone events ---------------------------------------------------------------
OID = "a" * 40
CLONE = b"0011command=fetch0001" + f"0032want {OID}\n".encode() + b"0009done\n0000"
FETCH = CLONE.replace(b"0009done", f"0032have {'b' * 40}\n".encode() + b"0009done")
SHALLOW = CLONE.replace(b"0009done", b"000ddeepen 1\n0009done")
UPLOAD = "/gitlab.com/acme/evals.git/git-upload-pack"


def test_fresh_clone_by_a_push_client_records_a_clone_event(tmp_path):
    a = app(Recorder(), events_dir=str(tmp_path), clone_events=True)
    run(call(a, "POST", UPLOAD, b"", PUSH_TOKEN, CLONE))
    [ev] = events(tmp_path)
    assert ev["type"] == "clone" and ev["repo"] == "acme/evals" and ev["client"] == "opencode"


@pytest.mark.parametrize("token,body,on", [
    (PUSH_TOKEN, FETCH, True),              # an ordinary fetch offers "have"
    (PUSH_TOKEN, SHALLOW, True),            # shallow clones are throwaway copies
    (PUSH_TOKEN, b"0014command=ls-refs\n0000", True),
    (FETCH_TOKEN, CLONE, True),             # a fetch-only client's checkouts are not workspaces
    (PUSH_TOKEN, CLONE, False),             # off unless configured
])
def test_what_is_not_a_workspace_clone_records_nothing(tmp_path, token, body, on):
    a = app(Recorder(), events_dir=str(tmp_path), clone_events=on)
    run(call(a, "POST", UPLOAD, b"", token, body))
    assert events(tmp_path) == []


def test_sniffer_reads_gzip_bodies_and_gives_up_on_big_ones():
    import gzip
    from git_proxy.proxy import FetchSniffer
    s = FetchSniffer(gzip=True)
    packed = gzip.compress(CLONE)
    s.feed(packed[:10]); s.feed(packed[10:])
    assert s.fresh_clone
    big = FetchSniffer(limit=64)
    big.feed(CLONE + b"x" * 100)
    assert not big.fresh_clone


def test_push_events_carry_their_type(tmp_path):
    a = app(Recorder(), events_dir=str(tmp_path), clone_events=True)
    run(call(a, "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, b"0000PACK"))
    assert [e["type"] for e in events(tmp_path)] == ["push"]


# --- read-only GitLab API ------------------------------------------------------
from git_proxy.gitlab_api import clean_query, route, strip_host  # noqa: E402

API_TOKEN = "claude-token"


def api_settings(**kw):
    return settings(clients={h(PUSH_TOKEN): Client("opencode", True),
                             h(API_TOKEN): Client("claude", True, api=True)},
                    api_token="glpat-read", http_tcp="127.0.0.1:8092", **kw)


class Upstream:
    """gitlab.com and its artifact storage, as far as the tests need them."""

    def __init__(self):
        self.requests = []

    async def handler(self, request):
        self.requests.append(request)
        host, path = request.url.host, request.url.raw_path.decode().split("?")[0]

        def r(status, body=b"", **headers):
            return httpx.Response(status, stream=httpx.ByteStream(body), headers=headers)

        if host == "storage.googleapis.com":
            return r(200, b"ZIPDATA")
        if host != "gitlab.com":
            return r(200, b"ELSEWHERE")
        if path == "/api/v4/projects/4242":
            return httpx.Response(200, json={"id": 4242, "path_with_namespace": "acme/webapp"})
        if path == "/api/v4/projects/5151":
            return httpx.Response(200, json={"id": 5151, "path_with_namespace": "acme/sandbox/app"})
        if path == "/api/v4/projects/5152":
            return httpx.Response(200, json={"id": 5152, "path_with_namespace": "acme/sandbox-old/x"})
        if path == "/api/v4/projects/999":
            return httpx.Response(200, json={"id": 999, "path_with_namespace": "someone-else/repo"})
        if path.endswith("/jobs/7/artifacts"):
            return r(302, location="https://storage.googleapis.com/bucket/a.zip?X-Goog-Signature=s")
        if path.endswith("/jobs/8/artifacts"):
            return r(302, location="https://evil.example.com/steal")
        return r(200, b'[{"id": 1}]', link='<https://gitlab.com/api/v4/projects/acme%2Fwebapp/pipelines?page=2>; rel="next"')


async def api_call(app, method, raw_path, query=b"", headers=()):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        sent.append(m)

    path = raw_path.replace("%2F", "/").replace("%2f", "/")
    await app({"type": "http", "method": method, "path": path, "raw_path": raw_path.encode(),
               "query_string": query, "headers": [(k.encode(), v.encode()) for k, v in headers]}, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict((k.decode(), v.decode()) for k, v in start["headers"]), body


def api_app(**kw):
    up = Upstream()
    return GitHTTP(api_settings(**kw), httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


def test_api_reads_pipelines_with_the_real_token_and_strips_the_client_token():
    app, up = api_app()
    status, headers, body = asyncio.run(api_call(app, "GET", "/api/v4/projects/acme%2Fwebapp/pipelines",
                                                 b"per_page=1&private_token=leak",
                                                 [("private-token", API_TOKEN), ("authorization", "Bearer x")]))
    assert status == 200 and json.loads(body) == [{"id": 1}]
    req = up.requests[0]
    assert req.url.raw_path == b"/api/v4/projects/acme%2Fwebapp/pipelines?per_page=1"   # %2F kept, token gone
    assert req.headers["private-token"] == "glpat-read" and "authorization" not in req.headers
    assert headers["link"].startswith("<http://127.0.0.1:8092/api/v4/projects/")              # pagination comes back here


def test_api_asks_for_plain_bodies_unless_the_client_asks_for_compression():
    app, up = api_app()
    asyncio.run(api_call(app, "GET", "/api/v4/version", headers=[("private-token", API_TOKEN)]))
    asyncio.run(api_call(app, "GET", "/api/v4/version", headers=[("private-token", API_TOKEN),
                                                                ("accept-encoding", "gzip")]))
    assert [r.headers["accept-encoding"] for r in up.requests] == ["identity", "gzip"]


@pytest.mark.parametrize("auth", [("private-token", API_TOKEN), ("authorization", f"Bearer {API_TOKEN}"),
                                  ("authorization", basic(API_TOKEN))])
def test_api_accepts_the_client_token_in_any_usual_header(auth):
    app, _ = api_app()
    assert asyncio.run(api_call(app, "GET", "/api/v4/version", headers=[auth]))[0] == 200


def test_api_needs_a_client_with_the_api_right():
    app, up = api_app()
    assert asyncio.run(api_call(app, "GET", "/api/v4/version"))[0] == 401
    assert asyncio.run(api_call(app, "GET", "/api/v4/version", headers=[("private-token", PUSH_TOKEN)]))[0] == 403
    assert up.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_api_is_read_only(method):
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, method, "/api/v4/projects/acme%2Fwebapp/pipelines",
                                        headers=[("private-token", API_TOKEN)]))
    assert status == 403 and up.requests == []


@pytest.mark.parametrize("raw", [
    "/api/v4/projects/someone-else%2Frepo/pipelines",          # another group
    "/api/v4/projects/acme%2Fwebapp/variables",         # CI variables: secrets
    "/api/v4/projects/acme%2Fwebapp/pipelines/5/variables",
    "/api/v4/projects/acme%2Fwebapp/hooks",
    "/api/v4/projects/acme%2Fwebapp/members",
    "/api/v4/projects/acme%2Fwebapp/jobs/7/artifacts/..%2F..%2Fx",
    "/api/v4/projects/acme%2Fwebapp/jobs/7/artifacts/%2e%2e/x",
    "/api/v4/projects", "/api/v4/groups/acme", "/api/graphql", "/api/v4/users",
    "/api/v4/projects/999/pipelines",                          # numeric id of a project elsewhere
])
def test_api_refuses_everything_else(raw):
    app, _ = api_app()
    assert asyncio.run(api_call(app, "GET", raw, headers=[("private-token", API_TOKEN)]))[0] == 403


def test_api_numeric_project_id_is_checked_once_and_cached():
    app, up = api_app()
    for _ in range(2):
        status, _, _ = asyncio.run(api_call(app, "GET", "/api/v4/projects/4242/jobs/3/trace",
                                            headers=[("private-token", API_TOKEN)]))
        assert status == 200
    assert [r.url.raw_path for r in up.requests].count(b"/api/v4/projects/4242") == 1


def test_api_follows_artifact_redirects_to_storage_without_the_token():
    app, up = api_app()
    status, _, body = asyncio.run(api_call(app, "GET", "/api/v4/projects/acme%2Fwebapp/jobs/7/artifacts",
                                           headers=[("private-token", API_TOKEN)]))
    assert status == 200 and body == b"ZIPDATA"
    storage = up.requests[-1]
    assert storage.url.host == "storage.googleapis.com" and "private-token" not in storage.headers


def test_api_refuses_redirects_to_other_hosts():
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, "GET", "/api/v4/projects/acme%2Fwebapp/jobs/8/artifacts",
                                        headers=[("private-token", API_TOKEN)]))
    assert status == 502 and all(r.url.host != "evil.example.com" for r in up.requests)


def test_api_logs_method_path_status_without_tokens(caplog):
    app, _ = api_app()
    with caplog.at_level("INFO", logger="git_proxy.api"):
        asyncio.run(api_call(app, "GET", "/api/v4/projects/acme%2Fwebapp/pipelines", b"private_token=leak&ref=main",
                             headers=[("private-token", API_TOKEN)]))
    line = caplog.messages[-1]
    assert "api claude GET /api/v4/projects/acme%2Fwebapp/pipelines?ref=main -> 200" in line
    assert "leak" not in line and API_TOKEN not in line and "glpat" not in line


def test_api_route_and_query_helpers():
    assert route("/api/v4/projects/acme%2Fsub%2Frepo/repository/branches/feature%2Fx") == "acme%2Fsub%2Frepo"
    assert route("/api/v4/projects/acme%2Fwebapp/jobs/artifacts/main/raw/report%2Fjunit.xml") is not None
    assert route("/api/v4/projects/acme//webapp/pipelines") is None
    assert clean_query("a=1&PRIVATE_TOKEN=x&job_token=y") == "a=1"


def test_load_settings_reads_the_api_token_and_client_rights(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "GITLAB_READ_API_TOKEN").write_text("glpat-read\n")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"keys_dir": str(keys), "gitlab": {"groups": ["acme"],
                                                                "api_token": "GITLAB_READ_API_TOKEN"},
                               "clients": {h(API_TOKEN): {"name": "claude", "push": True, "api": True}}}))
    s = load_settings(str(cfg))
    assert s.api_token == "glpat-read" and s.client(API_TOKEN).api
    assert "storage.googleapis.com" in s.api_redirect_hosts


# --- merge-request writes ----------------------------------------------
from git_proxy.gitlab_api import MAX_WRITE_BODY, write_route  # noqa: E402
from git_proxy.proxy import ConfigError  # noqa: E402

WRITE_TOKEN = "webapp-token"
MR = "/api/v4/projects/acme%2Fwebapp/merge_requests"


def write_settings(**kw):
    base = dict(clients={h(PUSH_TOKEN): Client("opencode", True),
                         h(API_TOKEN): Client("claude", True, api=True),
                         h(WRITE_TOKEN): Client("webapp", True, api=True, api_write=True)},
                api_token="glpat-read", api_write_token="glpat-maintainer", http_tcp="127.0.0.1:8092")
    base.update(kw)
    return settings(**base)


def write_app(**kw):
    up = Upstream()
    return GitHTTP(write_settings(**kw), httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


async def write_call(app, method, raw_path, body=b"", token=WRITE_TOKEN, chunks=None):
    sent = []
    messages = ([{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]
                if chunks else [{"type": "http.request", "body": body, "more_body": False}])

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    headers = [(b"private-token", token.encode()), (b"content-type", b"application/json")]
    await app({"type": "http", "method": method, "path": raw_path.replace("%2F", "/"), "raw_path": raw_path.encode(),
               "query_string": b"", "headers": headers}, receive, send)
    return next(m for m in sent if m["type"] == "http.response.start")["status"]


def test_writer_creates_a_merge_request_with_the_write_token_and_its_body():
    app, up = write_app()
    body = b'{"source_branch": "webapp/task-1", "target_branch": "main", "title": "x"}'
    assert asyncio.run(write_call(app, "POST", MR, body)) == 200
    req = up.requests[-1]
    assert req.method == "POST" and req.url.raw_path == MR.encode()
    assert req.headers["private-token"] == "glpat-maintainer"
    assert req.headers["content-type"] == "application/json"
    assert req.content == body


@pytest.mark.parametrize("method,path", [
    ("PUT", MR + "/12"), ("POST", MR + "/12/notes"), ("POST", MR + "/12/discussions"),
    ("POST", MR + "/12/discussions/0a1b2c/notes"), ("PUT", MR + "/12/notes/77"),
    ("POST", MR + "/12/unapprove"),
])   # merge, rebase and approve: only in gitlab.merge_groups, tested below
def test_writer_may_write_merge_requests(method, path):
    app, up = write_app()
    assert asyncio.run(write_call(app, method, path, b"{}")) == 200
    assert up.requests[-1].headers["private-token"] == "glpat-maintainer"


@pytest.mark.parametrize("method,path", [
    ("DELETE", MR + "/12"),
    ("PATCH", MR + "/12"),
    ("POST", "/api/v4/projects/acme%2Fwebapp/pipeline"),
    ("POST", "/api/v4/projects/acme%2Fwebapp/repository/branches"),
    ("POST", "/api/v4/projects/acme%2Fwebapp/repository/files/a.txt"),
    ("PUT", "/api/v4/projects/acme%2Fwebapp/variables/X"),
    ("PUT", "/api/v4/projects/acme%2Fwebapp"),
    ("POST", MR + "/12/approve/../../../hooks"),
    ("POST", "/api/v4/projects/someone-else%2Frepo/merge_requests"),
    ("PUT", MR + "/12/merge_ref"),
    ("POST", MR + "/12"),
])
def test_writer_may_write_nothing_else(method, path):
    app, up = write_app()
    assert asyncio.run(write_call(app, method, path, b"{}")) == 403
    assert up.requests == []


def test_read_only_client_cannot_write():
    app, up = write_app()
    assert asyncio.run(write_call(app, "POST", MR, b"{}", token=API_TOKEN)) == 403
    assert asyncio.run(write_call(app, "POST", MR, b"{}", token=PUSH_TOKEN)) == 403
    assert up.requests == []


def test_writer_reads_with_the_read_token():
    app, up = write_app()
    status, _, _ = asyncio.run(api_call(app, "GET", MR + "/12/approvals", headers=[("private-token", WRITE_TOKEN)]))
    assert status == 200 and up.requests[-1].headers["private-token"] == "glpat-read"


def test_writes_without_a_write_token_answer_503():
    app, up = write_app(api_write_token="")
    assert asyncio.run(write_call(app, "POST", MR, b"{}")) == 503
    assert up.requests == []


def test_write_body_is_capped():
    app, up = write_app()
    chunk = b"x" * (MAX_WRITE_BODY // 2 + 1)
    assert asyncio.run(write_call(app, "POST", MR, chunks=[chunk, chunk])) == 413
    assert up.requests == []


def test_write_route_helper():
    assert write_route("POST", MR) == "acme%2Fwebapp"
    assert write_route("PUT", "/api/v4/projects/4242/merge_requests/3/merge") == "4242"
    assert write_route("GET", MR) is None
    assert write_route("POST", MR + "/3/approve%2e%2e") is None


def test_load_settings_reads_api_write(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "W").write_text("glpat-w\n")
    cfg = tmp_path / "c.json"
    data = {"keys_dir": str(keys), "gitlab": {"groups": ["acme"], "api_write_token": "W"},
            "clients": {h("t"): {"name": "webapp", "push": True, "api": True, "api_write": True}}}
    cfg.write_text(json.dumps(data))
    s = load_settings(str(cfg))
    assert s.api_write_token == "glpat-w" and s.client("t").api_write
    data["clients"] = {h("t"): {"name": "webapp", "push": True, "api_write": True}}
    cfg.write_text(json.dumps(data))
    with pytest.raises(ConfigError):
        load_settings(str(cfg))


# --- CI retries ----------------------------------------------------------
RETRY_GROUPS = ["acme/sandbox/"]
APP_PROJECT = "/api/v4/projects/acme%2Fsandbox%2Fapp"
WEBAPP_PROJECT = "/api/v4/projects/acme%2Fwebapp"
RETRIES = ["/pipelines/12/retry", "/jobs/34/retry"]


def retry_app(**kw):
    kw.setdefault("gitlab_retry_groups", RETRY_GROUPS)
    return write_app(**kw)


@pytest.mark.parametrize("project", [APP_PROJECT, "/api/v4/projects/5151"])
@pytest.mark.parametrize("tail", RETRIES)
def test_retry_in_a_retry_group_passes_with_the_write_token(project, tail):
    app, up = retry_app()
    assert asyncio.run(write_call(app, "POST", project + tail)) == 200
    req = up.requests[-1]
    assert req.method == "POST" and req.url.raw_path == (project + tail).encode()
    assert req.headers["private-token"] == "glpat-maintainer"


@pytest.mark.parametrize("project", [WEBAPP_PROJECT, "/api/v4/projects/4242"])
@pytest.mark.parametrize("tail", RETRIES)
def test_retry_outside_every_retry_group_is_refused(project, tail):
    app, up = retry_app()
    assert asyncio.run(write_call(app, "POST", project + tail)) == 403
    assert all(r.method == "GET" for r in up.requests)        # at most the id lookup, never the write


def test_retry_refusal_says_why():
    app, _ = retry_app()
    sent = []

    async def go():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        await app({"type": "http", "method": "POST", "path": WEBAPP_PROJECT + RETRIES[0],
                   "raw_path": (WEBAPP_PROJECT + RETRIES[0]).encode(), "query_string": b"",
                   "headers": [(b"private-token", WRITE_TOKEN.encode())]}, receive, send)
    asyncio.run(go())
    assert b"CI retries are allowed only in the retry groups" in b"".join(m.get("body", b"") for m in sent)


@pytest.mark.parametrize("token", [API_TOKEN, PUSH_TOKEN])
@pytest.mark.parametrize("tail", RETRIES)
def test_retry_needs_api_and_api_write(token, tail):
    app, up = retry_app()
    assert asyncio.run(write_call(app, "POST", APP_PROJECT + tail, token=token)) == 403
    assert up.requests == []


@pytest.mark.parametrize("groups", [[], None])
@pytest.mark.parametrize("project", [APP_PROJECT, "/api/v4/projects/5151"])
@pytest.mark.parametrize("tail", RETRIES)
def test_retry_without_retry_groups_is_refused(groups, project, tail):
    app, up = write_app() if groups is None else retry_app(gitlab_retry_groups=groups)
    assert asyncio.run(write_call(app, "POST", project + tail)) == 403
    assert all(r.method == "GET" for r in up.requests)


@pytest.mark.parametrize("project", [
    "/api/v4/projects/acme%2Fsandbox-old%2Fx", "/api/v4/projects/5152",
    "/api/v4/projects/acme%2Fsandbox",
])
def test_retry_group_matches_on_a_path_boundary(project):
    app, up = retry_app()
    assert asyncio.run(write_call(app, "POST", project + RETRIES[0])) == 403
    assert all(r.method == "GET" for r in up.requests)


@pytest.mark.parametrize("method,tail", [
    ("POST", "/pipeline"), ("POST", "/jobs/1/play"), ("POST", "/jobs/1/cancel"), ("POST", "/jobs/1/erase"),
    ("POST", "/pipelines/1/cancel"), ("POST", "/pipeline_schedules"), ("POST", "/trigger/pipeline"),
    ("POST", "/pipelines/1/retry/x"), ("POST", "/pipelines/x/retry"), ("PUT", "/pipelines/1/retry"),
    ("GET", "/pipelines/1/retry"), ("DELETE", "/pipelines/1"),
])
def test_other_pipeline_and_job_writes_stay_refused(method, tail):
    app, up = retry_app()
    assert asyncio.run(write_call(app, method, APP_PROJECT + tail)) == 403
    assert up.requests == []


@pytest.mark.parametrize("query", [b"variables[][key]=A&variables[][value]=B", b"ref=main", b"x=1"])
def test_retry_with_a_query_is_refused(query):
    app, up = retry_app()
    sent = []

    async def go():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        await app({"type": "http", "method": "POST", "path": APP_PROJECT + RETRIES[0],
                   "raw_path": (APP_PROJECT + RETRIES[0]).encode(), "query_string": query,
                   "headers": [(b"private-token", WRITE_TOKEN.encode())]}, receive, send)
    asyncio.run(go())
    assert next(m for m in sent if m["type"] == "http.response.start")["status"] == 403
    assert up.requests == []


def test_retry_route_helper():
    assert write_route("POST", APP_PROJECT + "/pipelines/1/retry") == "acme%2Fsandbox%2Fapp"
    assert write_route("POST", "/api/v4/projects/5/jobs/9/retry") == "5"
    assert write_route("POST", "/api/v4/projects/5/jobs/9/play") is None
    assert write_route("POST", "/api/v4/projects/5/pipeline") is None


@pytest.mark.parametrize("value", [
    "acme/sandbox", "/", "", "a//b/", "../", "a/../", "./", "a/./b/", "a b/", "a/b%2F/",
    "acme\\x/", 5, None, ["ok/", 5], {"a/": 1},
])
def test_load_settings_rejects_bad_retry_groups(tmp_path, value):
    keys = tmp_path / "keys"
    keys.mkdir()
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"keys_dir": str(keys), "gitlab": {"groups": ["acme"],
                                                                "retry_groups": [value] if isinstance(value, str) else value}}))
    with pytest.raises(ConfigError):
        load_settings(str(cfg))


def test_load_settings_reads_retry_groups(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    cfg = tmp_path / "c.json"
    data = {"keys_dir": str(keys), "gitlab": {"groups": ["acme"]}}
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).gitlab_retry_groups == []              # missing: fail closed
    data["gitlab"]["retry_groups"] = []
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).gitlab_retry_groups == []
    data["gitlab"]["retry_groups"] = ["acme/sandbox/", "acme/a.b_c-d/sub/"]
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).gitlab_retry_groups == data["gitlab"]["retry_groups"]


# --- host prefix in project paths (glab derives it from the proxy's git remote) ---

@pytest.mark.parametrize("prefix", ["gitlab.com%2F", "gitlab%2Ecom%2F", "gitlab%2ecom%2f", "GitLab.com%2F"])
def test_api_host_prefix_is_stripped_before_the_checks(prefix):
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, "GET", f"/api/v4/projects/{prefix}acme%2Fwebapp",
                                        headers=[("private-token", API_TOKEN)]))
    assert status == 200
    assert up.requests[0].url.raw_path == b"/api/v4/projects/acme%2Fwebapp"      # GitLab never sees the host


def test_api_host_prefix_works_for_sub_paths_and_the_unprefixed_form_is_unchanged():
    app, up = api_app()
    for raw in ("/api/v4/projects/gitlab%2Ecom%2Facme%2Fwebapp/merge_requests",
                "/api/v4/projects/acme%2Fwebapp/merge_requests"):
        status, _, _ = asyncio.run(api_call(app, "GET", raw, b"state=opened", [("private-token", API_TOKEN)]))
        assert status == 200
    assert {r.url.raw_path for r in up.requests} == {b"/api/v4/projects/acme%2Fwebapp/merge_requests?state=opened"}


@pytest.mark.parametrize("raw", [
    "/api/v4/projects/github.com%2Facme%2Fwebapp",                    # another host
    "/api/v4/projects/gitlab.example.com%2Facme%2Fwebapp",
    "/api/v4/projects/gitlab.com.evil.io%2Facme%2Fwebapp",
    "/api/v4/projects/gitlab.com%2Fsomeone-else%2Frepo",                      # host ok, group not allowed
    "/api/v4/projects/gitlab.com%2Fgitlab.com%2Facme%2Fwebapp",       # stripped once only
    "/api/v4/projects/gitlab.com%2Facme%2Fwebapp/variables",          # blocked paths stay blocked
    "/api/v4/projects/gitlab.com%2Facme%2Fwebapp/hooks",
    "/api/v4/projects/gitlab.com%2F",
    "/api/v4/projects/gitlab.com%2F%2Facme%2Fwebapp",
])
def test_api_host_prefix_does_not_widen_access(raw):
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, "GET", raw, headers=[("private-token", API_TOKEN)]))
    assert status == 403 and up.requests == []


def test_api_host_prefix_keeps_client_rights():
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, "POST", "/api/v4/projects/gitlab.com%2Facme%2Fwebapp/merge_requests",
                                        headers=[("private-token", API_TOKEN)]))
    assert status == 403 and up.requests == []                                # claude: api only, no api_write


def test_strip_host_helper():
    assert strip_host("/api/v4/projects/gitlab%2Ecom%2Fa%2Fb/pipelines", "gitlab.com") == "/api/v4/projects/a%2Fb/pipelines"
    assert strip_host("/api/v4/projects/a%2Fb", "gitlab.com") == "/api/v4/projects/a%2Fb"
    assert strip_host("/api/v4/projects/gitlab.com%2Fa", "") == "/api/v4/projects/gitlab.com%2Fa"
    assert strip_host("/api/v4/user", "gitlab.com") == "/api/v4/user"


# --- opening merge requests (api_create) and merge groups -------------------
from git_proxy.gitlab_api import MR_UPDATE_FIELDS, create_route, is_merge, update_fields  # noqa: E402

CREATE_TOKEN = "claude-create-token"
APP_MR = APP_PROJECT + "/merge_requests"
MERGE_GROUPS = ["acme/sandbox/"]


def create_app(**kw):
    """claude: api + api_create; webapp: api + api_write; merge_groups set."""
    kw.setdefault("gitlab_merge_groups", MERGE_GROUPS)
    kw.setdefault("api_create_token", "glpat-developer")
    clients = {h(PUSH_TOKEN): Client("opencode", True),
               h(API_TOKEN): Client("reader", True, api=True),
               h(CREATE_TOKEN): Client("claude", True, api=True, api_create=True),
               h(WRITE_TOKEN): Client("webapp", True, api=True, api_write=True)}
    return write_app(clients=clients, **kw)


async def mr_call(app, method, raw_path, body=b"", token=CREATE_TOKEN, ctype="application/json", query=b""):
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        sent.append(m)

    headers = [(b"private-token", token.encode())] + ([(b"content-type", ctype.encode())] if ctype else [])
    await app({"type": "http", "method": method, "path": raw_path.replace("%2F", "/"), "raw_path": raw_path.encode(),
               "query_string": query, "headers": headers}, receive, send)
    status = next(m for m in sent if m["type"] == "http.response.start")["status"]
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def writes(up):
    return [r for r in up.requests if r.method not in ("GET", "HEAD")]


@pytest.mark.parametrize("mr", [MR, APP_MR])
def test_creator_opens_a_merge_request_with_the_create_token(mr):
    app, up = create_app()
    body = b'{"source_branch": "claude/x", "target_branch": "main", "title": "x"}'
    status, _ = asyncio.run(mr_call(app, "POST", mr, body))
    assert status == 200
    req = writes(up)[-1]
    assert req.url.raw_path == mr.encode() and req.content == body
    assert req.headers["private-token"] == "glpat-developer"


@pytest.mark.parametrize("method,tail", [
    ("POST", "/12/notes"), ("POST", "/12/discussions"), ("POST", "/12/discussions/0a1b2c/notes"),
    ("PUT", "/12/notes/77"),
])
def test_creator_may_comment(method, tail):
    app, up = create_app()
    assert asyncio.run(mr_call(app, method, MR + tail, b'{"body": "LGTM?"}'))[0] == 200
    assert writes(up)[-1].headers["private-token"] == "glpat-developer"


@pytest.mark.parametrize("body,ctype,query", [
    (b'{"title": "t"}', "application/json", b""),
    (b'{"title": "t", "description": "d", "labels": ["a", "b"]}', "application/json; charset=utf-8", b""),
    (b'{"labels": "a,b"}', "application/json", b""),
    (b'{"add_labels": "x", "remove_labels": ["y"]}', "application/json", b""),
    (b"", "", b"remove_labels=x"),
    (b"title=t&description=d", "application/x-www-form-urlencoded", b""),
    (b"", "", b"title=t&labels=a"),
    (b"", "application/json", b""),
])
def test_creator_may_change_title_description_and_labels(body, ctype, query):
    app, up = create_app()
    assert asyncio.run(mr_call(app, "PUT", MR + "/12", body, ctype=ctype, query=query))[0] == 200
    req = writes(up)[-1]
    assert req.headers["private-token"] == "glpat-developer" and req.content == body


@pytest.mark.parametrize("body,ctype,query", [
    (b'{"state_event": "close"}', "application/json", b""),                    # closing
    (b'{"title": "t", "state_event": "close"}', "application/json", b""),
    (b'{"state_event": "reopen"}', "application/json", b""),
    (b"state_event=close", "application/x-www-form-urlencoded", b""),
    (b'{"title": "t"}', "application/json", b"state_event=close"),              # in the query
    (b"", "", b"state_event=close"),
    (b'{"target_branch": "main"}', "application/json", b""),                    # any other field
    (b'{"assignee_ids": [1]}', "application/json", b""),
    (b'{"squash": true}', "application/json", b""),
    (b'{"remove_source_branch": true}', "application/json", b""),
    (b'{"Title": "t"}', "application/json", b""),
])
def test_creator_may_change_nothing_else_on_a_merge_request(body, ctype, query):
    app, up = create_app()
    status, text = asyncio.run(mr_call(app, "PUT", MR + "/12", body, ctype=ctype, query=query))
    assert status == 403 and b"only title, description and labels" in text
    assert writes(up) == []


@pytest.mark.parametrize("method,tail", [("PUT", "/12"), ("POST", ""), ("POST", "/12/notes")])
@pytest.mark.parametrize("body,ctype", [
    (b'["title"]', "application/json"), (b'{"title": ', "application/json"),
    (b"title=t", "multipart/form-data; boundary=x"), (b"title=t", "text/plain"),
    (b'{"title": "t"}', ""), (b"title=t&&=x", "application/x-www-form-urlencoded"),
    (b"body=\xff", "application/x-www-form-urlencoded"),
])
def test_creator_writes_need_a_readable_body(method, tail, body, ctype):
    app, up = create_app()
    status, text = asyncio.run(mr_call(app, method, MR + tail, body, ctype=ctype))
    assert status == 403 and b"JSON object or form-encoded" in text
    assert writes(up) == []


@pytest.mark.parametrize("method,tail,field", [
    ("POST", "", "description"), ("POST", "", "title"), ("PUT", "/12", "description"), ("PUT", "/12", "title"),
    ("POST", "/12/notes", "body"), ("POST", "/12/discussions", "body"),
    ("POST", "/12/discussions/0a1b2c/notes", "body"), ("PUT", "/12/notes/77", "body"),
])
@pytest.mark.parametrize("text", [
    "/approve", "/merge", "/close", "/rebase", "LGTM\n/approve", "x\r\n/close", "  /approve", "\t/merge",
    "```\n/approve\n```", "/label ~x",
])
def test_creator_cannot_send_quick_actions(method, tail, field, text):
    app, up = create_app()
    for body, ctype in [(json.dumps({field: text}).encode(), "application/json"),
                        (urlencode_body({field: text}), "application/x-www-form-urlencoded")]:
        status, msg = asyncio.run(mr_call(app, method, MR + tail, body, ctype=ctype))
        assert status == 403 and b"quick actions are not allowed" in msg
    status, _ = asyncio.run(mr_call(app, method, MR + tail, b"", ctype="",
                                    query=urlencode_body({field: text})))
    assert status == 403
    assert writes(up) == []


@pytest.mark.parametrize("value", [["/approve"], {"a": 1}, 5])
def test_creator_text_fields_must_be_strings(value):
    app, up = create_app()
    status, _ = asyncio.run(mr_call(app, "POST", MR + "/12/notes", json.dumps({"body": value}).encode()))
    assert status == 403 and writes(up) == []


@pytest.mark.parametrize("text", [
    "fixes the /api/v4 path", "a/b", "see https://x/approve", "> quoted", "", "2/3 done\nnext: x / y",
])
def test_creator_may_write_slashes_inside_lines(text):
    app, up = create_app()
    status, _ = asyncio.run(mr_call(app, "POST", MR + "/12/notes", json.dumps({"body": text}).encode()))
    assert status == 200 and writes(up)[-1].headers["private-token"] == "glpat-developer"


@pytest.mark.parametrize("text", ["/approve", "/merge", "fine\n/merge"])
def test_writer_quick_actions_pass_only_in_the_merge_groups(text):
    body = json.dumps({"body": text}).encode()
    app, up = create_app(gitlab_merge_groups=["acme/"])
    assert asyncio.run(mr_call(app, "POST", APP_MR + "/12/notes", body, token=WRITE_TOKEN))[0] == 200
    app, up = create_app(gitlab_merge_groups=[])
    for method, tail in (("POST", "/12/notes"), ("POST", "/12/discussions"), ("PUT", "/12/notes/3")):
        assert asyncio.run(mr_call(app, method, APP_MR + tail, body, token=WRITE_TOKEN))[0] == 403
    assert asyncio.run(mr_call(app, "POST", APP_MR + "/12/notes", b'{"body": "ok"}', token=WRITE_TOKEN))[0] == 200
    assert len(writes(up)) == 1


@pytest.mark.parametrize("extra", ["state_event", "assignee_ids", "milestone_id", "merge_after"])
def test_creator_opens_with_known_fields_only(extra):
    app, up = create_app()
    body = {"source_branch": "x", "target_branch": "main", "title": "x"}
    assert asyncio.run(mr_call(app, "POST", APP_MR, json.dumps({**body, extra: 1}).encode()))[0] == 403
    assert writes(up) == []
    assert asyncio.run(mr_call(app, "POST", APP_MR, json.dumps({**body, "squash": True}).encode()))[0] == 200


@pytest.mark.parametrize("token", [CREATE_TOKEN, WRITE_TOKEN])
@pytest.mark.parametrize("target", ["other/project", True, "999x", [5], -1])
def test_merge_request_into_another_project_is_refused(token, target):
    app, up = create_app()
    body = {"source_branch": "x", "target_branch": "main", "title": "x", "target_project_id": target}
    assert asyncio.run(mr_call(app, "POST", APP_MR, json.dumps(body).encode(), token=token))[0] == 403
    assert writes(up) == []


def test_runner_registration_token_never_reaches_the_client():
    def answer(request):
        return httpx.Response(200, json={"id": 1, "runners_token": "GR-secret", "x": [{"runners_token": "GR-secret"}],
                                         "path_with_namespace": "acme/webapp"})
    settings = Settings(clients={h(API_TOKEN): Client("reader", False, api=True)}, gitlab_groups=["acme"],
                        api_token="glpat-read")
    app = GitLabAPI(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    status, body = asyncio.run(mr_call(app, "GET", "/api/v4/projects/acme%2Fwebapp", token=API_TOKEN))
    assert status == 200 and b"GR-secret" not in body and json.loads(body)["id"] == 1


def test_secret_answer_is_asked_for_and_accepted_only_uncompressed():
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b"compressed"),
                              headers={"content-type": "application/json", "content-encoding": "br"})
    settings = Settings(clients={h(API_TOKEN): Client("reader", False, api=True)}, gitlab_groups=["acme"],
                        api_token="glpat-read")
    app = GitLabAPI(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    status, body = asyncio.run(mr_call(app, "GET", "/api/v4/projects/acme%2Fwebapp", token=API_TOKEN))
    assert status == 502 and b"compressed" not in body and seen[0].headers["accept-encoding"] == "identity"
    # Artifacts and the like are passed on as they come.
    status, body = asyncio.run(mr_call(app, "GET", "/api/v4/projects/acme%2Fwebapp/jobs/1/artifacts/a.json", token=API_TOKEN))
    assert status == 200 and body == b"compressed"


def test_quick_action_into_a_target_outside_the_merge_groups_is_refused():
    app, up = create_app(gitlab_merge_groups=["acme/sandbox/"])

    async def project_allowed(pid):
        return True

    async def merge_allowed(pid):
        return pid != "5"
    api = getattr(app, "api", app)
    api._project_allowed, api._merge_allowed = project_allowed, merge_allowed
    body = {"source_branch": "x", "target_branch": "main", "title": "x", "description": "/approve"}
    for extra, status in (({"target_project_id": 5}, 403), ({"target_project_id": 6}, 200), ({}, 200)):
        got = asyncio.run(mr_call(app, "POST", APP_MR, json.dumps({**body, **extra}).encode(), token=WRITE_TOKEN))[0]
        assert got == status


@pytest.mark.parametrize("token", [CREATE_TOKEN, WRITE_TOKEN])
def test_unset_fields_may_be_null(token):
    app, up = create_app(gitlab_merge_groups=[])
    body = {"source_branch": "x", "target_branch": "main", "title": "x", "description": None, "target_project_id": None}
    assert asyncio.run(mr_call(app, "POST", APP_MR, json.dumps(body).encode(), token=token))[0] == 200


def pkt(line):
    return b"%04x" % (len(line) + 4) + line


REF = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/x"


@pytest.mark.parametrize("body,ok", [
    (pkt(REF + b"\0 report-status agent=git/2.51") + b"0000PACK", True),
    (b"0000", True),
    (pkt(REF + b"\0 report-status push-options agent=git/2.51") + b"0000" + pkt(b"merge_request.create") + b"0000", False),
    (pkt(REF + b"\0report-status") + pkt(REF + b"\0push-options") + b"0000", False),
    (pkt(REF + b"\0 push-options=1") + b"0000", False),
    (pkt(b"push-cert\0push-options") + b"0000", False),
    (pkt(REF + b"\0 report-status"), False),       # ends before the list is complete
    (b"PACK", False), (b"", False), (b"0002", False),
])
def test_push_options_are_refused(body, ok):
    rec = Recorder()
    status = run(call(app(rec), "POST", "/gitlab.com/acme/x.git/git-receive-pack", b"", PUSH_TOKEN, body))[0]
    assert status == (200 if ok else 403) and len(rec.requests) == int(ok)


def test_push_list_is_found_whatever_the_chunks():
    data = pkt(REF + b"\0 report-status push-options") + b"0000"
    assert not any(push_commands(data[:n])[1] for n in range(len(REF)))
    assert push_commands(data)[1]


def urlencode_body(d):
    from urllib.parse import urlencode
    return urlencode(d).encode()


@pytest.mark.parametrize("method,tail", [
    ("POST", "/12/approve"), ("POST", "/12/unapprove"), ("PUT", "/12/merge"), ("PUT", "/12/rebase"),
])
@pytest.mark.parametrize("mr", [MR, APP_MR])
def test_creator_cannot_approve_merge_or_rebase(method, tail, mr):
    app, up = create_app()
    assert asyncio.run(mr_call(app, method, mr + tail, b"{}"))[0] == 403
    assert writes(up) == []


@pytest.mark.parametrize("project", [APP_PROJECT, WEBAPP_PROJECT])
@pytest.mark.parametrize("tail", RETRIES)
def test_creator_cannot_retry_ci(project, tail):
    app, up = create_app(gitlab_retry_groups=RETRY_GROUPS)
    assert asyncio.run(mr_call(app, "POST", project + tail))[0] == 403
    assert writes(up) == []


@pytest.mark.parametrize("method,path", [
    ("DELETE", MR + "/12"), ("PATCH", MR + "/12"), ("POST", MR + "/12"),
    ("POST", "/api/v4/projects/acme%2Fwebapp/repository/branches"),
    ("POST", "/api/v4/projects/someone-else%2Frepo/merge_requests"),
    ("PUT", MR + "/12/merge_ref"), ("PUT", "/api/v4/projects/acme%2Fwebapp"),
])
def test_creator_writes_nothing_else(method, path):
    app, up = create_app()
    assert asyncio.run(mr_call(app, method, path, b"{}"))[0] == 403
    assert writes(up) == []


def test_creator_without_a_create_token_gets_503():
    app, up = create_app(api_create_token="")
    assert asyncio.run(mr_call(app, "POST", MR, b"{}"))[0] == 503
    assert writes(up) == []


def test_creator_reads_with_the_read_token():
    app, up = create_app()
    status, _, _ = asyncio.run(api_call(app, "GET", MR + "/12", headers=[("private-token", CREATE_TOKEN)]))
    assert status == 200 and up.requests[-1].headers["private-token"] == "glpat-read"


@pytest.mark.parametrize("token", [API_TOKEN, PUSH_TOKEN])
@pytest.mark.parametrize("method,path", [
    ("POST", MR), ("PUT", MR + "/12"), ("POST", MR + "/12/notes"), ("POST", APP_MR + "/12/approve"),
    ("PUT", APP_MR + "/12/merge"), ("POST", APP_PROJECT + "/pipelines/1/retry"),
])
def test_client_without_api_create_or_api_write_writes_nothing(token, method, path):
    app, up = create_app(gitlab_retry_groups=RETRY_GROUPS)
    assert asyncio.run(mr_call(app, method, path, b'{"title": "t"}', token=token))[0] == 403
    assert writes(up) == []


def test_client_without_api_create_or_api_write_still_reads():
    app, up = create_app()
    status, _, _ = asyncio.run(api_call(app, "GET", MR, headers=[("private-token", API_TOKEN)]))
    assert status == 200 and up.requests[-1].headers["private-token"] == "glpat-read"


def test_writer_opens_merge_requests_with_the_write_token():
    app, up = create_app()
    assert asyncio.run(mr_call(app, "POST", APP_MR, b'{"title": "t"}', token=WRITE_TOKEN))[0] == 200
    assert writes(up)[-1].headers["private-token"] == "glpat-maintainer"


def test_writer_may_still_close_a_merge_request():
    app, up = create_app()
    status, _ = asyncio.run(mr_call(app, "PUT", MR + "/12", b'{"state_event": "close"}', token=WRITE_TOKEN))
    assert status == 200 and writes(up)[-1].headers["private-token"] == "glpat-maintainer"


@pytest.mark.parametrize("project", [APP_PROJECT, "/api/v4/projects/5151"])
@pytest.mark.parametrize("method,tail", [
    ("PUT", "/merge_requests/12/merge"), ("PUT", "/merge_requests/12/rebase"), ("POST", "/merge_requests/12/approve"),
])
def test_writer_merges_in_a_merge_group(project, method, tail):
    app, up = create_app()
    assert asyncio.run(mr_call(app, method, project + tail, b"{}", token=WRITE_TOKEN))[0] == 200
    req = writes(up)[-1]
    assert req.url.raw_path == (project + tail).encode() and req.headers["private-token"] == "glpat-maintainer"


@pytest.mark.parametrize("project", [
    WEBAPP_PROJECT, "/api/v4/projects/4242",                                      # the framework itself
    "/api/v4/projects/acme%2Fsandbox-old%2Fx", "/api/v4/projects/5152",   # path boundary
    "/api/v4/projects/acme%2Fsandbox",
])
@pytest.mark.parametrize("method,tail", [
    ("PUT", "/merge_requests/12/merge"), ("PUT", "/merge_requests/12/rebase"), ("POST", "/merge_requests/12/approve"),
])
def test_writer_cannot_merge_outside_the_merge_groups(project, method, tail):
    app, up = create_app()
    status, text = asyncio.run(mr_call(app, method, project + tail, b"{}", token=WRITE_TOKEN))
    assert status == 403 and b"allowed only in the merge groups" in text
    assert writes(up) == []


@pytest.mark.parametrize("groups", [[], None])
@pytest.mark.parametrize("project", [APP_PROJECT, WEBAPP_PROJECT, "/api/v4/projects/5151"])
@pytest.mark.parametrize("method,tail", [
    ("PUT", "/merge_requests/12/merge"), ("PUT", "/merge_requests/12/rebase"), ("POST", "/merge_requests/12/approve"),
])
def test_without_merge_groups_nothing_merges(groups, project, method, tail):
    app, up = (write_app() if groups is None else create_app(gitlab_merge_groups=groups))
    assert asyncio.run(mr_call(app, method, project + tail, b"{}", token=WRITE_TOKEN))[0] == 403
    assert writes(up) == []


def test_unapprove_is_not_limited_to_the_merge_groups():
    app, _ = create_app()
    assert asyncio.run(mr_call(app, "POST", MR + "/12/unapprove", b"{}", token=WRITE_TOKEN))[0] == 200


def test_create_logs_carry_no_tokens(caplog):
    app, _ = create_app()
    with caplog.at_level("INFO", logger="git_proxy.api"):
        asyncio.run(mr_call(app, "POST", MR, b'{"title": "secret-title"}', query=b"private_token=leak"))
        asyncio.run(mr_call(app, "PUT", MR + "/12", b'{"state_event": "close"}'))
        asyncio.run(mr_call(app, "PUT", APP_MR + "/12/merge", b"{}", token=WRITE_TOKEN))
    text = "\n".join(caplog.messages)
    assert "api claude POST " + MR + " -> 200" in text and "api claude PUT " + MR + "/12 -> 403" in text
    for secret in (CREATE_TOKEN, WRITE_TOKEN, "glpat", "leak", "secret-title"):
        assert secret not in text


def test_create_helpers():
    assert create_route("POST", MR) == "acme%2Fwebapp"
    assert create_route("PUT", "/api/v4/projects/4242/merge_requests/3") == "4242"
    for method, tail in [("POST", "/3/approve"), ("POST", "/3/unapprove"), ("PUT", "/3/merge"),
                         ("PUT", "/3/rebase"), ("GET", ""), ("DELETE", "/3")]:
        assert create_route(method, MR + tail) is None
    assert create_route("POST", "/api/v4/projects/5/pipelines/1/retry") is None
    assert is_merge("PUT", MR + "/3/merge") and is_merge("PUT", MR + "/3/rebase") and is_merge("POST", MR + "/3/approve")
    assert not is_merge("POST", MR + "/3/unapprove") and not is_merge("PUT", MR + "/3") and not is_merge("POST", MR + "/3/merge")
    assert MR_UPDATE_FIELDS == {"title", "description", "labels", "add_labels", "remove_labels"}
    assert update_fields(b'{"title": "t"}', "application/json", "labels=a") == {"title", "labels"}
    assert update_fields(b"x", "text/plain", "") is None


def test_load_settings_reads_api_create_and_merge_groups(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "C").write_text("glpat-dev\n")
    cfg = tmp_path / "c.json"
    data = {"keys_dir": str(keys), "gitlab": {"groups": ["acme"], "api_create_token": "C",
                                              "merge_groups": ["acme/sandbox/"]},
            "clients": {h("t"): {"name": "claude", "push": True, "api": True, "api_create": True}}}
    cfg.write_text(json.dumps(data))
    s = load_settings(str(cfg))
    assert s.api_create_token == "glpat-dev" and s.gitlab_merge_groups == ["acme/sandbox/"]
    assert s.client("t").api_create and not s.client("t").api_write
    del data["gitlab"]["merge_groups"]
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).gitlab_merge_groups == []                    # missing: fail closed
    data["clients"] = {h("t"): {"name": "claude", "push": True, "api_create": True}}
    cfg.write_text(json.dumps(data))
    with pytest.raises(ConfigError):                                            # api_create needs api
        load_settings(str(cfg))


@pytest.mark.parametrize("value", ["acme/sandbox", "/", "a//b/", "../", "a/./b/", 5, None, ["ok/", 5]])
def test_load_settings_rejects_bad_merge_groups(tmp_path, value):
    keys = tmp_path / "keys"
    keys.mkdir()
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"keys_dir": str(keys), "gitlab": {"groups": ["acme"],
                                                                "merge_groups": [value] if isinstance(value, str) else value}}))
    with pytest.raises(ConfigError):
        load_settings(str(cfg))


# --- deployments: read only ----------------
SMOKE = "/api/v4/projects/acme%2Fsandbox%2Fwebapp-smoke"
DEPLOY_QUERY = b"environment=prod&order_by=id&sort=desc&per_page=100"


@pytest.mark.parametrize("tail,query", [("/deployments", DEPLOY_QUERY), ("/deployments/123", b"")])
def test_api_reads_deployments_with_the_read_token_and_passes_the_query(tail, query):
    app, up = api_app()
    status, _, _ = asyncio.run(api_call(app, "GET", SMOKE + tail, query, headers=[("private-token", API_TOKEN)]))
    assert status == 200
    req = up.requests[-1]
    assert req.url.raw_path == (SMOKE + tail).encode() + (b"?" + query if query else b"")
    assert req.headers["private-token"] == "glpat-read"


def test_api_deployments_head_passes_and_numeric_ids_are_checked():
    app, _ = api_app()
    assert asyncio.run(api_call(app, "HEAD", SMOKE + "/deployments", headers=[("private-token", API_TOKEN)]))[0] == 200
    assert asyncio.run(api_call(app, "GET", "/api/v4/projects/5151/deployments",
                                headers=[("private-token", API_TOKEN)]))[0] == 200
    assert asyncio.run(api_call(app, "GET", "/api/v4/projects/999/deployments",
                                headers=[("private-token", API_TOKEN)]))[0] == 403


def test_api_deployments_need_the_api_right():
    app, up = api_app()
    for tail in ("/deployments", "/deployments/1"):
        assert asyncio.run(api_call(app, "GET", SMOKE + tail))[0] == 401
        assert asyncio.run(api_call(app, "GET", SMOKE + tail, headers=[("private-token", PUSH_TOKEN)]))[0] == 403
    assert up.requests == []


@pytest.mark.parametrize("raw", [
    "/api/v4/projects/someone-else%2Frepo/deployments",          # project outside the allowed groups
    "/api/v4/projects/someone-else%2Frepo/deployments/1",
    SMOKE + "/deployments/abc", SMOKE + "/deployments/1/merge_requests", SMOKE + "/deployments/1/approval",
    SMOKE + "/environments", SMOKE + "/environments/1",
    SMOKE + "/deploy_keys", SMOKE + "/deploy_keys/1", SMOKE + "/deploy_tokens", SMOKE + "/deploy_tokens/1",
    "/api/v4/projects/acme%2Fwebapp/deploy_keys", "/api/v4/projects/acme%2Fwebapp/deploy_tokens",
])
def test_api_deployment_neighbours_and_deploy_credentials_stay_refused(raw):
    app, up = api_app()
    assert asyncio.run(api_call(app, "GET", raw, headers=[("private-token", API_TOKEN)]))[0] == 403
    assert up.requests == []


def test_deploy_prefix_block_catches_keys_and_tokens_but_not_deployments():
    assert route(SMOKE + "/deploy_keys") is None and route(SMOKE + "/deploy_tokens") is None
    assert route(SMOKE + "/deployments") == "acme%2Fsandbox%2Fwebapp-smoke"
    assert route(SMOKE + "/deployments/7") == "acme%2Fsandbox%2Fwebapp-smoke"
    assert clean_query(DEPLOY_QUERY.decode()) == DEPLOY_QUERY.decode()


@pytest.mark.parametrize("token", [API_TOKEN, CREATE_TOKEN, WRITE_TOKEN])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("tail", ["/deployments", "/deployments/1", "/environments", "/environments/1/stop"])
def test_deployments_and_environments_are_never_written(token, method, tail):
    app, up = create_app(gitlab_retry_groups=RETRY_GROUPS)
    path = APP_PROJECT + tail
    assert asyncio.run(mr_call(app, method, path, b'{"status": "success"}', token=token))[0] == 403
    assert writes(up) == []


# --- auto-merge in acme/webapp ------------------------------------
from git_proxy.gitlab_api import auto_merge_request, merge_call, sensitive_path  # noqa: E402

HEAD = "a" * 40
WEBAPP_MERGE = WEBAPP_PROJECT + "/merge_requests/12/merge"


class AutoMergeUpstream(Upstream):
    """gitlab.com with project webapp (id 4242) and merge request !12."""

    def __init__(self, paths=("src/webapp/agents/x.py",), project=None, **mr):
        super().__init__()
        self.project = {"id": 4242, "path_with_namespace": "acme/webapp",
                        "only_allow_merge_if_pipeline_succeeds": True, "ci_config_path": None}
        self.project.update(project or {})
        changes = [{"old_path": p, "new_path": p} for p in paths]
        self.mr = {"iid": 12, "state": "opened", "draft": False, "work_in_progress": False, "target_branch": "main",
                   "has_conflicts": False, "source_project_id": 4242, "target_project_id": 4242,
                   "overflow": False, "changes_count": str(len(changes)), "changes": changes,
                   "diff_refs": {"head_sha": HEAD}, "sha": HEAD}
        self.mr.update(mr)

    async def handler(self, request):
        path = request.url.raw_path.decode().split("?")[0]
        if request.method == "GET" and path in ("/api/v4/projects/acme%2Fwebapp", "/api/v4/projects/4242"):
            self.requests.append(request)
            return httpx.Response(200, json=self.project)
        if request.method == "GET" and path.endswith("/merge_requests/12/changes"):
            self.requests.append(request)
            return httpx.Response(200, json=self.mr)
        return await super().handler(request)


def auto_app(up=None, **kw):
    up = up or AutoMergeUpstream()
    kw.setdefault("gitlab_merge_groups", MERGE_GROUPS)
    kw.setdefault("gitlab_auto_merge_projects", ["acme/webapp"])
    kw.setdefault("auto_merge_token", "glpat-automerge")
    return GitHTTP(write_settings(**kw), httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


def automerge(app, body=b'{"merge_when_pipeline_succeeds": true}', path=WEBAPP_MERGE, **kw):
    return asyncio.run(mr_call(app, "PUT", path, body, token=kw.pop("token", WRITE_TOKEN), **kw))


@pytest.mark.parametrize("body,ctype", [
    (b'{"merge_when_pipeline_succeeds": true}', "application/json"),
    (b'{"auto_merge": true, "should_remove_source_branch": true, "squash": false}', "application/json"),
    (b"merge_when_pipeline_succeeds=true&squash=true", "application/x-www-form-urlencoded"),
    (('{"auto_merge": true, "sha": "%s"}' % HEAD).encode(), "application/json"),
])
@pytest.mark.parametrize("path", [WEBAPP_MERGE, "/api/v4/projects/4242/merge_requests/12/merge"])
def test_auto_merge_passes_with_the_auto_merge_token_and_the_checked_sha(body, ctype, path, caplog):
    app, up = auto_app()
    with caplog.at_level("INFO", logger="git_proxy.api"):
        status, _ = automerge(app, body, path, ctype=ctype)
    assert status == 200
    req = writes(up)[-1]
    assert req.method == "PUT" and req.url.raw_path == path.encode() and req.url.query == b""
    assert req.headers["private-token"] == "glpat-automerge"
    assert req.headers["content-type"] == "application/json"
    sent = json.loads(req.content)
    assert sent["sha"] == HEAD and (sent.get("merge_when_pipeline_succeeds") or sent.get("auto_merge")) is True
    assert set(sent) <= {"merge_when_pipeline_succeeds", "auto_merge", "should_remove_source_branch", "squash", "sha"}
    reads = [r for r in up.requests if r.method == "GET"]
    assert reads and all(r.headers["private-token"] == "glpat-read" for r in reads)
    assert any("auto-merge webapp acme/webapp !12 allowed paths=1" in m for m in caplog.messages)


@pytest.mark.parametrize("body,ctype", [
    (b"", "application/json"),                                        # immediate merge
    (b"{}", "application/json"),
    (b'{"merge_when_pipeline_succeeds": false}', "application/json"),
    (b'{"auto_merge": true, "merge_when_pipeline_succeeds": false}', "application/json"),
    (b'{"auto_merge": "yes"}', "application/json"),
    (b'{"auto_merge": true, "merge_commit_message": "x"}', "application/json"),
    (b'{"auto_merge": true, "squash_commit_message": "x"}', "application/json"),
    (b'{"auto_merge": true, "sha": "abc"}', "application/json"),
    (('{"auto_merge": true, "sha": "%s"}' % ("b" * 40)).encode(), "application/json"),   # not the head
    (b"[true]", "application/json"),
    (b"auto_merge=true", "text/plain"),
])
def test_auto_merge_refuses_other_bodies(body, ctype):
    app, up = auto_app()
    status, text = automerge(app, body, ctype=ctype)
    assert status == 403 and b"auto-merge refused" in text
    assert writes(up) == []


def test_auto_merge_refuses_a_query():
    app, up = auto_app()
    status, _ = automerge(app, query=b"merge_when_pipeline_succeeds=true")
    assert status == 403 and writes(up) == []


@pytest.mark.parametrize("path", [
    ".gitlab-ci.yml", "ci/build.sh", "scripts/secret-scan.sh", ".gitleaks.toml", ".betterleaks.yaml",
    "AGENTS.md", "CLAUDE.md", "src/webapp/CLAUDE.md", ".claude/settings.json", "docs/adr/0002-x.md",
    "compose.yaml", "compose.prod.yaml", "docker-compose.yml", "docker/Dockerfile", "Docker/entry.sh",
    "src/webapp/secrets.py", "tests/test_token.py",
    "src/webapp/credentials/x.py", "config/allowlist.txt", "config/profiles/dev.yaml", ".gitlab/ci/x.yml",
])
@pytest.mark.parametrize("side", ["old_path", "new_path"])
def test_auto_merge_refuses_sensitive_paths(path, side):
    up = AutoMergeUpstream(paths=("src/webapp/agents/x.py",))
    change = {"old_path": "src/webapp/agents/y.py", "new_path": "src/webapp/agents/y.py", side: path}
    up.mr["changes"].append(change)
    up.mr["changes_count"] = "2"
    app, _ = auto_app(up)
    status, text = automerge(app)
    assert status == 403 and b"path for the owner" in text
    assert writes(up) == []


@pytest.mark.parametrize("mr,why", [
    ({"draft": True}, b"draft"), ({"work_in_progress": True}, b"draft"),
    ({"target_branch": "release"}, b"main"), ({"has_conflicts": True}, b"conflicts"),
    ({"has_conflicts": None}, b"conflicts"), ({"state": "merged"}, b"not open"),
    ({"source_project_id": 999}, b"another project"),
    ({"overflow": True}, b"truncated"), ({"changes_count": "1000+"}, b"truncated"),
    ({"changes_count": "5"}, b"truncated"), ({"changes": [], "changes_count": "0"}, b"nothing"),
    ({"diff_refs": {}, "sha": None}, b"head"),
])
def test_auto_merge_refuses_merge_requests_that_are_not_ready(mr, why):
    app, up = auto_app(AutoMergeUpstream(**mr))
    status, text = automerge(app)
    assert status == 403 and why in text
    assert writes(up) == []


@pytest.mark.parametrize("project,why", [
    ({"only_allow_merge_if_pipeline_succeeds": False}, b"pipeline"),
    ({"only_allow_merge_if_pipeline_succeeds": None}, b"pipeline"),
    ({"ci_config_path": "other/ci.yml"}, b"CI config"),
])
def test_auto_merge_refuses_when_the_project_does_not_wait_for_ci(project, why):
    app, up = auto_app(AutoMergeUpstream(project=project))
    status, text = automerge(app)
    assert status == 403 and why in text
    assert writes(up) == []


def test_auto_merge_only_in_the_listed_projects_and_only_merge():
    app, up = auto_app(gitlab_auto_merge_projects=[])
    assert automerge(app)[0] == 403
    app, up = auto_app(gitlab_auto_merge_projects=["acme/webapp-other"])
    assert automerge(app)[0] == 403
    app, up = auto_app()
    for tail in ("/merge_requests/12/rebase",):
        assert asyncio.run(mr_call(app, "PUT", WEBAPP_PROJECT + tail, b"{}", token=WRITE_TOKEN))[0] == 403
    assert asyncio.run(mr_call(app, "POST", WEBAPP_PROJECT + "/merge_requests/12/approve", b"{}",
                               token=WRITE_TOKEN))[0] == 403
    assert writes(up) == []


@pytest.mark.parametrize("token", [CREATE_TOKEN, API_TOKEN, PUSH_TOKEN])
def test_auto_merge_needs_api_write(token):
    app, up = auto_app(api_create_token="glpat-developer")
    app.api.s.clients[h(CREATE_TOKEN)] = Client("claude", True, api=True, api_create=True)
    assert automerge(app, token=token)[0] in (401, 403)
    assert writes(up) == []


def test_auto_merge_without_its_token_answers_503():
    app, up = auto_app(auto_merge_token="")
    assert automerge(app)[0] == 503 and writes(up) == []


def test_auto_merge_refusal_is_logged_and_counted(caplog):
    app, up = auto_app(AutoMergeUpstream(paths=(".gitlab-ci.yml", "a.py")))
    with caplog.at_level("INFO", logger="git_proxy.api"):
        assert automerge(app)[0] == 403
    assert any("auto-merge webapp acme/webapp !12 refused paths=2 reason=changes a path for the owner" in m
               for m in caplog.messages)
    assert 'reason="auto_merge"' in app.api.s.metrics.render()


def test_merge_groups_keep_their_own_flow():
    app, up = auto_app(AutoMergeUpstream())
    assert asyncio.run(mr_call(app, "PUT", APP_MR + "/3/merge", b"{}", token=WRITE_TOKEN))[0] == 200
    assert writes(up)[-1].headers["private-token"] == "glpat-maintainer"


@pytest.mark.parametrize("side", ["old_path", "new_path"])
def test_auto_merge_refuses_the_configured_protected_paths(side):
    path = "src/webapp/Gateway/app.py"
    up = AutoMergeUpstream()
    up.mr["changes"] = [{"old_path": "README.md", "new_path": "README.md", side: path}]
    app, _ = auto_app(up, gitlab_auto_merge_protected_paths=["src/webapp/gateway/"])
    status, text = automerge(app)
    assert status == 403 and b"path for the owner (src/webapp/gateway/)" in text and writes(up) == []
    app, up = auto_app(AutoMergeUpstream(paths=(path,)))          # not configured: an ordinary path
    assert automerge(app)[0] == 200 and len(writes(up)) == 1


def test_load_settings_reads_protected_paths(tmp_path):
    cfg = tmp_path / "c.json"

    def loaded(gitlab):
        cfg.write_text(json.dumps({"gitlab": gitlab, "clients": {}}))
        return load_settings(str(cfg)).gitlab_auto_merge_protected_paths

    assert loaded({}) == []
    assert loaded({"auto_merge_protected_paths": ["src/gateway/", "Makefile"]}) == ["src/gateway/", "Makefile"]
    for bad in ("src/", ["/src/"], [""], ["a/../b"], ["./src/"], [5], None):
        with pytest.raises(ConfigError):
            loaded({"auto_merge_protected_paths": bad})


def test_auto_merge_helpers():
    assert merge_call("PUT", WEBAPP_MERGE) == ("acme%2Fwebapp", "12")
    assert merge_call("PUT", WEBAPP_PROJECT + "/merge_requests/12/rebase") is None
    assert merge_call("POST", WEBAPP_MERGE) is None
    assert sensitive_path("src/webapp/agents/x.py") is None and sensitive_path("README.md") is None
    assert sensitive_path("CI/x") == "ci/"
    assert auto_merge_request({"auto_merge": ["true"]}) == ({"auto_merge": True}, "")


def test_load_settings_reads_auto_merge(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "A").write_text("glpat-a\n")
    cfg = tmp_path / "c.json"
    data = {"keys_dir": str(keys), "gitlab": {"groups": ["acme"], "auto_merge_token": "A",
                                              "auto_merge_projects": ["acme/webapp"]}, "clients": {}}
    cfg.write_text(json.dumps(data))
    s = load_settings(str(cfg))
    assert s.auto_merge_token == "glpat-a" and s.gitlab_auto_merge_projects == ["acme/webapp"]
    for bad in (["acme/webapp/"], ["webapp"], "acme/webapp", ["a/../b"], ["a/./b"]):
        data["gitlab"]["auto_merge_projects"] = bad
        cfg.write_text(json.dumps(data))
        with pytest.raises(ConfigError):
            load_settings(str(cfg))
    del data["gitlab"]["auto_merge_projects"]
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).gitlab_auto_merge_projects == []


# --- api_auto_merge: a client that may only auto-merge --------------------
AUTO_TOKEN = "claude-dev-token"


def auto_only_app(up=None, **kw):
    up = up or AutoMergeUpstream()
    kw.setdefault("gitlab_merge_groups", MERGE_GROUPS)
    kw.setdefault("gitlab_auto_merge_projects", ["acme/webapp"])
    kw.setdefault("auto_merge_token", "glpat-automerge")
    kw.setdefault("api_create_token", "glpat-developer")
    clients = {h(PUSH_TOKEN): Client("opencode", True),
               h(CREATE_TOKEN): Client("creator", True, api=True, api_create=True),
               h(AUTO_TOKEN): Client("claude", True, api=True, api_create=True, api_auto_merge=True),
               h(WRITE_TOKEN): Client("webapp", True, api=True, api_write=True)}
    s = settings(clients=clients, api_token="glpat-read", api_write_token="glpat-maintainer",
                 http_tcp="127.0.0.1:8092", **kw)
    return GitHTTP(s, httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


@pytest.mark.parametrize("path", [WEBAPP_MERGE, "/api/v4/projects/4242/merge_requests/12/merge"])
def test_api_auto_merge_client_auto_merges_with_the_auto_merge_token(path, caplog):
    app, up = auto_only_app()
    with caplog.at_level("INFO", logger="git_proxy.api"):
        status, _ = automerge(app, b"merge_when_pipeline_succeeds=true&should_remove_source_branch=true", path,
                              token=AUTO_TOKEN, ctype="application/x-www-form-urlencoded")
    assert status == 200
    req = writes(up)[-1]
    assert req.headers["private-token"] == "glpat-automerge"
    assert json.loads(req.content) == {"merge_when_pipeline_succeeds": True, "should_remove_source_branch": True,
                                       "sha": HEAD}
    assert any("auto-merge claude acme/webapp !12 allowed" in m for m in caplog.messages)


@pytest.mark.parametrize("body", [b"{}", b'{"auto_merge": true, "merge_commit_message": "/approve"}'])
def test_api_auto_merge_client_follows_the_same_rules(body):
    app, up = auto_only_app()
    status, text = automerge(app, body, token=AUTO_TOKEN)
    assert status == 403 and b"auto-merge refused" in text and writes(up) == []
    app, up = auto_only_app(AutoMergeUpstream(paths=(".gitlab-ci.yml",)))
    status, text = automerge(app, token=AUTO_TOKEN)
    assert status == 403 and b"path for the owner (.gitlab-ci.yml)" in text and writes(up) == []


@pytest.mark.parametrize("method,path", [
    ("PUT", APP_MR + "/3/merge"),                         # merge groups: not for this client
    ("PUT", WEBAPP_PROJECT + "/merge_requests/12/rebase"),
    ("POST", WEBAPP_PROJECT + "/merge_requests/12/approve"),
    ("POST", APP_MR + "/3/approve"),
    ("POST", APP_PROJECT + "/pipelines/12/retry"),
    ("PUT", MR + "/12"),                                  # only api_create fields, below
])
def test_api_auto_merge_client_gets_nothing_else(method, path):
    app, up = auto_only_app()
    body = b'{"state_event": "close"}' if path == MR + "/12" else b'{"auto_merge": true}'
    status, _ = asyncio.run(mr_call(app, method, path, body, token=AUTO_TOKEN))
    assert status == 403 and writes(up) == []


def test_api_auto_merge_client_outside_the_auto_merge_projects_says_why():
    app, up = auto_only_app()
    status, text = asyncio.run(mr_call(app, "PUT", APP_MR + "/3/merge", b'{"auto_merge": true}', token=AUTO_TOKEN))
    assert status == 403 and b"only in the auto-merge projects" in text


def test_client_without_api_auto_merge_is_told_what_it_needs():
    app, up = auto_only_app()
    status, text = automerge(app, token=CREATE_TOKEN)
    assert status == 403 and b"auto-merge needs api_auto_merge" in text and writes(up) == []
    assert 'reason="auto_merge"' in app.api.s.metrics.render()


def test_api_auto_merge_without_its_token_answers_503():
    app, up = auto_only_app(auto_merge_token="")
    status, text = automerge(app, token=AUTO_TOKEN)
    assert status == 503 and b"auto-merge token" in text and writes(up) == []


def test_load_settings_reads_api_auto_merge(tmp_path):
    cfg = tmp_path / "c.json"
    data = {"keys_dir": str(tmp_path), "gitlab": {"groups": ["acme"]},
            "clients": {h("t"): {"name": "claude", "push": True, "api": True, "api_auto_merge": True}}}
    cfg.write_text(json.dumps(data))
    assert load_settings(str(cfg)).client("t").api_auto_merge
    data["clients"][h("t")]["api"] = False
    cfg.write_text(json.dumps(data))
    with pytest.raises(ConfigError):
        load_settings(str(cfg))


# --- project creation and group reads ---------------------------------------
PROJECTS_TOKEN = "sandbox-token"
WEBAPP_GROUP = {"id": 1234567, "path": "acme/sandbox"}
NEW_PROJECT = {"name": "newapp", "namespace_id": 1234567, "visibility": "private"}


def projects_app(**kw):
    up = Upstream()
    s = write_settings(**kw)
    s.clients[h(PROJECTS_TOKEN)] = Client("webapp", True, api=True, api_write=True, api_projects=True)
    s.gitlab_project_groups = [dict(WEBAPP_GROUP)]
    return GitHTTP(s, httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), up


async def projects_call(app, method, raw_path, fields=None, token=PROJECTS_TOKEN, query=b"", body=None, ctype="application/json"):
    sent = []
    raw = body if body is not None else (json.dumps(fields).encode() if fields is not None else b"")
    messages = [{"type": "http.request", "body": raw, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    await app({"type": "http", "method": method, "path": raw_path.replace("%2F", "/"), "raw_path": raw_path.encode(),
               "query_string": query, "headers": [(b"private-token", token.encode()), (b"content-type", ctype.encode())]},
              receive, send)
    return next(m for m in sent if m["type"] == "http.response.start")["status"]


def test_project_is_created_private_in_the_group_with_the_write_token():
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", NEW_PROJECT)) == 200
    req = up.requests[-1]
    assert req.method == "POST" and req.url.raw_path == b"/api/v4/projects"
    assert req.headers["private-token"] == "glpat-maintainer"
    assert json.loads(req.content) == NEW_PROJECT


def test_project_creation_accepts_form_encoding_and_a_numeric_string_namespace():
    app, up = projects_app()
    body = b"name=newapp&namespace_id=1234567&visibility=private"
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", body=body,
                                     ctype="application/x-www-form-urlencoded")) == 200


@pytest.mark.parametrize("fields", [
    {**NEW_PROJECT, "namespace_id": 1},                        # another namespace
    {**NEW_PROJECT, "namespace_id": 1234568},
    {**NEW_PROJECT, "namespace_id": True},
    {k: v for k, v in NEW_PROJECT.items() if k != "namespace_id"},   # personal namespace
    {**NEW_PROJECT, "visibility": "internal"},
    {**NEW_PROJECT, "visibility": "public"},
    {k: v for k, v in NEW_PROJECT.items() if k != "visibility"},     # GitLab would default to the group's
    {**NEW_PROJECT, "import_url": "https://evil.example/x.git"},
    {**NEW_PROJECT, "template_name": "rails"},
    {**NEW_PROJECT, "shared_runners_enabled": True},
    {**NEW_PROJECT, "name": "../x"},
    {"namespace_id": 1234567, "visibility": "private"},            # no name or path
])
def test_project_creation_elsewhere_or_otherwise_is_refused(fields):
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", fields)) == 403
    assert not up.requests


def test_project_creation_refuses_a_query_string_and_a_broken_body():
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", NEW_PROJECT, query=b"visibility=public")) == 403
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", body=b"[1]")) == 403
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", body=b"x", ctype="text/plain")) == 403
    assert not up.requests


@pytest.mark.parametrize("token", [WRITE_TOKEN, API_TOKEN, PUSH_TOKEN])
def test_only_a_client_with_api_projects_creates_projects(token):
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", NEW_PROJECT, token=token)) in (401, 403)
    assert not up.requests


def test_project_creation_is_off_without_project_groups_and_without_a_token():
    app, up = projects_app()
    app.s.gitlab_project_groups = []
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", NEW_PROJECT)) == 403
    app, up = projects_app(api_write_token="")
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", NEW_PROJECT)) == 503


@pytest.mark.parametrize("method,path", [
    ("DELETE", "/api/v4/projects/5151"),
    ("DELETE", "/api/v4/projects/acme%2Fsandbox%2Fnewapp"),
    ("PUT", "/api/v4/projects/5151"),                                  # visibility, archive, settings
    ("POST", "/api/v4/projects/5151/archive"),
    ("POST", "/api/v4/projects/5151/transfer"),
    ("PUT", "/api/v4/projects/5151/transfer"),
    ("POST", "/api/v4/projects/5151/members"),
    ("POST", "/api/v4/projects/5151/access_tokens"),
    ("POST", "/api/v4/projects/5151/deploy_keys"),
    ("DELETE", "/api/v4/projects/5151/protected_branches/main"),
    ("PUT", "/api/v4/groups/1234567"),
    ("DELETE", "/api/v4/groups/1234567"),
    ("POST", "/api/v4/groups/1234567/members"),
    ("POST", "/api/v4/groups"),
    ("POST", "/api/v4/projects/5151/fork"),
])
def test_destructive_and_administrative_calls_stay_refused_even_for_the_creator(method, path):
    app, up = projects_app()
    assert asyncio.run(projects_call(app, method, path, {"visibility": "public"})) == 403
    assert not up.requests


@pytest.mark.parametrize("path", [
    "/api/v4/groups/acme%2Fsandbox", "/api/v4/groups/1234567",
    "/api/v4/groups/1234567/projects", "/api/v4/groups/acme%2Fsandbox/projects",
])
def test_the_projects_group_may_be_read_with_the_read_token(path):
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "GET", path, token=API_TOKEN)) == 200
    assert up.requests[-1].headers["private-token"] == "glpat-read"


@pytest.mark.parametrize("path", [
    "/api/v4/groups/acme", "/api/v4/groups/acme%2Fwebapp", "/api/v4/groups/1",
    "/api/v4/groups/1234567/members", "/api/v4/groups/1234567/access_tokens",
    "/api/v4/groups/1234567/projects/x", "/api/v4/groups", "/api/v4/groups/1234567/subgroups",
    "/api/v4/groups/acme%2Fsandbox%2F%2E%2E",
])
def test_no_other_group_is_readable(path):
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "GET", path, token=API_TOKEN)) == 403
    assert not up.requests


def test_every_project_under_the_group_already_gets_git_and_api_access():
    assert classify_gitlab("/gitlab.com/acme/sandbox/newapp.git/info/refs", "service=git-upload-pack",
                           ["acme"]) is not None
    app, up = projects_app()
    assert asyncio.run(projects_call(app, "GET", "/api/v4/projects/5151/pipelines", token=API_TOKEN)) == 200


def test_load_settings_reads_project_groups_and_api_projects(tmp_path):
    cfg = {"clients": {h("t"): {"name": "webapp", "api": True, "api_projects": True}},
           "gitlab": {"groups": ["acme"], "project_groups": [WEBAPP_GROUP]}}
    p = tmp_path / "c.json"
    p.write_text(json.dumps(cfg))
    s = load_settings(str(p))
    assert s.gitlab_project_groups == [WEBAPP_GROUP] and s.clients[h("t")].api_projects
    for bad in ([{"id": "1", "path": "a/b"}], [{"id": 1, "path": "a"}], [{"id": 1, "path": "a/../b"}], "x",
                [{"id": 1, "path": "a/b", "x": 1}]):
        cfg["gitlab"]["project_groups"] = bad
        p.write_text(json.dumps(cfg))
        with pytest.raises(Exception):
            load_settings(str(p))
    cfg["gitlab"]["project_groups"] = []
    cfg["clients"][h("t")] = {"name": "webapp", "api_projects": True}
    p.write_text(json.dumps(cfg))
    with pytest.raises(Exception):
        load_settings(str(p))


# --- text and forms that GitLab could read differently ---------------------------
FORM = "application/x-www-form-urlencoded"


@pytest.mark.parametrize("text", ["/\rmerge", "ok\n/\rmerge", "/m\rerge", "/\u200bmerge", "\r/\r\rclose"])
def test_creator_cannot_split_a_quick_action(text):
    app, up = create_app()
    for tail, method, field in [("/12/notes", "POST", "body"), ("/12", "PUT", "description")]:
        for body, ctype, query in [(json.dumps({field: text}).encode(), "application/json", b""),
                                   (urlencode_body({field: text}), FORM, b""), (b"", "", urlencode_body({field: text}))]:
            assert asyncio.run(mr_call(app, method, MR + tail, body, ctype=ctype, query=query))[0] == 403
    assert writes(up) == []


@pytest.mark.parametrize("name", ["[body]", " body", "body[]", "body[x]", "[body", "bo\0dy", ""])
def test_creator_field_names_must_be_unambiguous(name):
    app, up = create_app()
    for body, ctype, query in [(json.dumps({name: "/merge"}).encode(), "application/json", b""),
                               (urlencode_body({name: "/merge"}), FORM, b""), (b"", "", urlencode_body({name: "/merge"}))]:
        for method, tail in [("POST", "/12/notes"), ("PUT", "/12/notes/77")]:
            assert asyncio.run(mr_call(app, method, MR + tail, body, ctype=ctype, query=query))[0] == 403
    assert writes(up) == []


def test_creator_forms_reach_gitlab_as_they_were_checked():
    app, up = create_app()
    for method, tail, body, sent in [
            ("POST", "/12/notes", b"body=ok;body=/merge", b"body=ok%3Bbody%3D%2Fmerge"),
            ("PUT", "/12", b"title=x;state_event=close", b"title=x%3Bstate_event%3Dclose"),
            ("POST", "/12/discussions", "body=zażółć\n&position[new_line]=3".encode(),
             b"body=za%C5%BC%C3%B3%C5%82%C4%87%0A&position%5Bnew_line%5D=3")]:
        assert asyncio.run(mr_call(app, method, MR + tail, body, ctype=FORM))[0] == 200
        assert writes(up)[-1].content == sent
    n = len(writes(up))
    assert asyncio.run(mr_call(app, "POST", MR + "/12/notes", b"body=ok& body=/merge", ctype=FORM))[0] == 403
    assert len(writes(up)) == n


def test_a_project_stays_private_whatever_its_description():
    app, up = projects_app()
    body = b"name=x&namespace_id=1234567&visibility=private&description=a;visibility=public"
    assert asyncio.run(projects_call(app, "POST", "/api/v4/projects", body=body, ctype=FORM)) == 200
    assert up.requests[-1].content.endswith(b"&description=a%3Bvisibility%3Dpublic")
