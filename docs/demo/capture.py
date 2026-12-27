"""Run the three real proxies against a fake provider and record what the agent sees.

    python3 docs/demo/capture.py > docs/demo/session.json

Nothing here talks to the internet and every credential is made up.
"""
import hashlib
import http.client
import http.server
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REAL_KEY = "demo-real-provider-key"
TOKENS = {"llm": "local-7f3a", "git": "local-91bc", "tg": "1:local-c20d"}
seen = []


class Provider(http.server.BaseHTTPRequestHandler):
    """Stands in for OpenRouter: remembers which key it was given."""

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        seen.append(self.headers["authorization"])
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "Hello!"}}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def address_string(self):
        return "proxy"

    def log_message(self, *args):
        pass


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self.path)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def call(sock, method, path, token, body=None):
    conn = UnixConnection(sock)
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    r = conn.getresponse()
    return r.status, r.read().decode().strip()


def main():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="aw-") as tmp:
        t = Path(tmp)
        (t / "keys").mkdir()
        for name, value in {"OPENROUTER_API_KEY": REAL_KEY, "GH": "demo-github-token", "BOT": "123:demo-bot-token"}.items():
            (t / "keys" / name).write_text(value)
        provider = UnixServer(str(t / "provider.sock"), Provider)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        (t / "tg").mkdir()
        configs = {
            "llm-proxy": {
                "socket": f"{t}/llm.sock", "keys_dir": f"{t}/keys",
                "upstreams": [{"name": "openrouter", "prefix": "/openrouter/api/v1", "base_url": f"unix:{t}/provider.sock",
                               "key": "OPENROUTER_API_KEY", "models": ["z-ai/glm-5.3-flash"], "routes": ["chat/completions"]}],
                "clients": {"my-agent": {"token_sha256": sha(TOKENS["llm"]), "upstreams": ["openrouter"]}}},
            "git-proxy": {
                "http": {"unix": f"{t}/git.sock"}, "keys_dir": f"{t}/keys",
                "github": {"repos": ["acme/webapp"], "api_token": "GH", "api_create_token": "GH"},
                "clients": {sha(TOKENS["git"]): {"name": "my-agent", "push": True, "api": True, "api_create": True}}},
            "telegram-proxy": {
                "bots_dir": f"{t}/keys", "bots": {"alerts": "BOT"},
                "clients": {"my-agent": {"token_sha256": sha(TOKENS["tg"]), "socket": f"{t}/tg/bot.sock",
                                         "bots": {"alerts": {"methods": ["sendMessage"], "chats": [100]}}}}},
        }
        procs = []
        try:
            for app, config in configs.items():
                path = t / f"{app}.json"
                path.write_text(json.dumps(config))
                env = {**os.environ, app.upper().replace("-", "_") + "_CONFIG": str(path)}
                procs.append(subprocess.Popen(["uv", "run", "-q", "--locked", "--project", str(ROOT / "apps" / app), app],
                                              env=env, stdout=sys.stderr, stderr=sys.stderr))
            sockets = [t / "llm.sock", t / "git.sock", t / "tg" / "bot.sock"]
            for _ in range(300):
                if all(s.exists() for s in sockets):
                    break
                time.sleep(0.1)
            time.sleep(0.5)
            llm, git, tg = map(str, sockets)
            chat = "/openrouter/api/v1/chat/completions"
            message = [{"role": "user", "content": "Hi"}]
            pulls = "/api/v3/repos/acme/webapp/pulls/7/merge"
            steps = {
                "llm_ok": call(llm, "POST", chat, TOKENS["llm"], {"model": "z-ai/glm-5.3-flash", "messages": message}),
                "llm_model": call(llm, "POST", chat, TOKENS["llm"], {"model": "anthropic/claude-opus-5.6", "messages": message}),
                "llm_token": call(llm, "POST", chat, "stolen", {"model": "z-ai/glm-5.3-flash", "messages": message}),
                "git_merge": call(git, "PUT", pulls, TOKENS["git"], {}),
                "git_repo": call(git, "GET", "/api/v3/repos/acme/payroll/pulls", TOKENS["git"]),
                "git_secrets": call(git, "GET", "/api/v3/repos/acme/webapp/actions/secrets", TOKENS["git"]),
                "tg_chat": call(tg, "POST", f"/alerts/bot{TOKENS['tg']}/sendMessage", None, {"chat_id": 999, "text": "Hi"}),
                "tg_method": call(tg, "POST", f"/alerts/bot{TOKENS['tg']}/setWebhook", None, {"url": "https://example.com"}),
            }
        finally:
            for p in procs:
                p.terminate()
            for p in procs:
                p.wait(10)
        assert seen == [f"Bearer {REAL_KEY}"], seen
        json.dump({"provider_saw": seen, "steps": steps}, sys.stdout, indent=2)
        print()


if __name__ == "__main__":
    main()
