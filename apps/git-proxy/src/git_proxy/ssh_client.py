"""git-proxy-ssh: what git runs instead of `ssh` for GitHub (core.sshCommand).

git calls it like ssh:
    git-proxy-ssh [-o Option=value ...] [-p port] git@github.com "git-upload-pack 'owner/repo.git'"
It holds no key. It sends the request (client token, service, repository and
git's protocol version) to git-proxy, which checks it against the allowlist and
runs the real ssh with the key only git-proxy can read. After "OK" the git
stream is relayed unchanged in both directions.

Where to connect and which token to use come from the environment:
    GIT_PROXY_SSH_ADDR     127.0.0.1:8093, or a Unix socket path
    GIT_PROXY_TOKEN_FILE   file with this client's token (default ~/.config/git-proxy/token)
"""
from __future__ import annotations

import json
import os
import shlex
import socket
import sys
import threading
from pathlib import Path

_SERVICES = ("git-upload-pack", "git-receive-pack")


def parse_args(argv: list) -> tuple[str, str, str]:
    """Returns (host, service, repo) from ssh-style arguments."""
    if len(argv) < 2:
        raise ValueError("expected: [options] host command")
    command, target = argv[-1], argv[-2]
    host = target.rsplit("@", 1)[-1]
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    if len(words) != 2 or words[0] not in _SERVICES:
        raise ValueError(f"not a git fetch/push command: {command!r}")
    return host, words[0], words[1].lstrip("/")


def connect(addr: str) -> socket.socket:
    if addr.startswith("/"):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(addr)
        return sock
    host, port = addr.rsplit(":", 1)
    return socket.create_connection((host, int(port)), timeout=30)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        host, service, repo = parse_args(argv)
    except ValueError as exc:
        print(f"git-proxy-ssh: {exc}", file=sys.stderr)
        return 2
    if host != "github.com":
        print(f"git-proxy-ssh: only github.com goes through this relay, not {host}", file=sys.stderr)
        return 2
    token_file = os.environ.get("GIT_PROXY_TOKEN_FILE", str(Path.home() / ".config/git-proxy/token"))
    try:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError:
        print(f"git-proxy-ssh: no client token at {token_file}", file=sys.stderr)
        return 2
    try:
        sock = connect(os.environ.get("GIT_PROXY_SSH_ADDR", "127.0.0.1:8093"))
    except OSError as exc:
        print(f"git-proxy-ssh: git-proxy not reachable: {exc}", file=sys.stderr)
        return 2
    sock.settimeout(None)
    header = {"token": token, "service": service, "repo": repo, "protocol": os.environ.get("GIT_PROTOCOL", "")}
    sock.sendall(json.dumps(header).encode() + b"\n")
    answer = b""
    while not answer.endswith(b"\n") and len(answer) < 1024:
        chunk = sock.recv(1)
        if not chunk:
            break
        answer += chunk
    if not answer.startswith(b"OK"):
        print(f"git-proxy-ssh: {answer.decode(errors='replace').strip() or 'connection closed'}", file=sys.stderr)
        return 1

    def upstream() -> None:
        # os.read, not sys.stdin: Python aborts at exit while a thread is reading a buffered file.
        try:
            while True:
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                sock.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    threading.Thread(target=upstream, daemon=True).start()
    out = sys.stdout.buffer
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        out.write(chunk)
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
