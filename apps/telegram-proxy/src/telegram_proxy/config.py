"""Configuration of telegram-proxy (TELEGRAM_PROXY_CONFIG, default /etc/telegram-proxy/config.json).

    {
      "bots_dir": "/var/lib/agent-vault/grants/telegram-proxy",
      "bots": {"alerts": "TELEGRAM_BOT_ALERTS"},
      "clients": {
        "app": {
          "token_sha256": "<64 hex>",
          "socket": "/var/lib/agent-workstation/sockets/telegram-proxy/app/bot-api.sock",
          "bots": {
            "alerts": {"methods": ["getMe", "getUpdates", "sendMessage", ...],
                               "chats": [-1001234567890]}
          }
        }
      },
      "max_body": 1048576,        # optional, bytes
      "poll_timeout_max": 50,     # optional, largest getUpdates timeout a client may ask for
      "upstream_timeout": 60,     # optional, seconds to wait for Telegram's answer
      "metrics_file": "/var/lib/prometheus/node-exporter/telegram-proxy.prom",  # optional, absent/null = off
      "metrics_interval": 30      # optional, seconds between writes (default 30, minimum 5)
    }

``bots`` maps a bot name to the file in ``bots_dir`` that holds its real token
(only file names here, never tokens). Each client has one local token (only its
SHA-256 here), its own Unix socket and the bots it may use, each with:

* ``methods``: the Bot API methods allowed (default: DEFAULT_METHODS). Some are
  never allowed (NEVER_ALLOWED; listing one is a config error). getUpdates,
  setWebhook and deleteWebhook receive or redirect the bot's updates, so per bot
  at most one client may list any of them (Telegram has one updates consumer per bot).
* ``chats`` (required): the chats the client may name in ``chat_id`` /
  ``from_chat_id`` / ``reply_parameters.chat_id``: a list of ids (numbers or
  "@channel" names), ``[]`` for none, or ``"*"`` for every chat the bot is in.
  WHY required: a forgotten field must not mean "everywhere".
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional

logger = logging.getLogger("telegram_proxy")

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
METHOD = re.compile(r"^[A-Za-z]{1,64}$")

# What a client gets when its grant names no methods: enough for a bot that polls,
# posts cards with buttons and updates them.
DEFAULT_METHODS = ("getMe", "getUpdates", "sendMessage", "answerCallbackQuery", "editMessageText",
                   "editMessageReplyMarkup", "deleteMessage")

# Never through the proxy, whatever the config says (all lower case: Bot API
# method names are case-insensitive, so every check compares lower case).
NEVER_ALLOWED: FrozenSet[str] = frozenset({
    # the bot's session with the Bot API server
    "logout", "close",
    # chat membership and rights
    "banchatmember", "unbanchatmember", "kickchatmember", "restrictchatmember", "promotechatmember",
    "setchatadministratorcustomtitle", "banchatsenderchat", "unbanchatsenderchat", "setchatpermissions",
    "approvechatjoinrequest", "declinechatjoinrequest",
    # bot settings that are not setMy*/deleteMy* (those are matched by prefix below)
    "setchatmenubutton",
})
NEVER_ALLOWED_PREFIXES = ("setmy", "deletemy")

# Methods that reach somebody the request does not name as a chat, so a list of chats cannot limit them.
UNCHECKED_RECIPIENT: FrozenSet[str] = frozenset({
    "sendgift", "giftpremiumsubscription", "transfergift", "answerinlinequery", "answerwebappquery",
    "answerguestquery", "savepreparedinlinemessage", "poststory", "repoststory",
    "editstory", "deletestory", "deletebusinessmessages", "verifyuser", "removeuserverification",
    "refundstarpayment", "edituserstarsubscription", "setuseremojistatus",
})

# Methods that take or redirect the bot's updates: one client per bot.
UPDATE_METHODS: FrozenSet[str] = frozenset({"getupdates", "setwebhook", "deletewebhook"})


class ConfigError(RuntimeError):
    pass


def never_allowed(method_lower: str) -> bool:
    return method_lower in NEVER_ALLOWED or method_lower.startswith(NEVER_ALLOWED_PREFIXES)


@dataclass(frozen=True)
class Grant:
    """What one client may do with one bot."""
    bot: str
    methods: FrozenSet[str]                 # lower case
    chats: Optional[FrozenSet[str]]         # None = every chat ("*"); ids as strings

    def allows_method(self, method_lower: str) -> bool:
        return method_lower in self.methods and not never_allowed(method_lower)

    def allows_chat(self, chat: str) -> bool:
        return self.chats is None or chat in self.chats

    @property
    def files(self) -> bool:
        # Downloading files (/file/bot.../path) goes with getFile, which hands out the path.
        return self.allows_method("getfile")


@dataclass(frozen=True)
class Client:
    name: str
    token_sha256: str
    socket: str
    grants: Dict[str, Grant]


@dataclass
class Settings:
    bots: Dict[str, str]                    # name -> real token ("" = not available: 503)
    clients: Dict[str, Client]
    max_body: int = 1024 * 1024
    poll_timeout_max: int = 50
    upstream_timeout: float = 60.0
    bot_files: Dict[str, str] = field(default_factory=dict)
    metrics_file: Optional[str] = None      # Prometheus textfile; None = metrics off
    metrics_interval: float = 30.0

    def secrets(self) -> List[str]:
        return [t for t in self.bots.values() if t]


def _chats(where: str, raw: object) -> Optional[FrozenSet[str]]:
    if raw == "*":
        return None
    if not isinstance(raw, list):
        raise ConfigError(f"{where}: chats is required: a list of chat ids, [] for none, or \"*\" for all")
    out = set()
    for c in raw:
        if isinstance(c, bool) or not isinstance(c, (int, str)):
            raise ConfigError(f"{where}: chat {c!r} must be a number or an \"@name\"")
        if isinstance(c, str) and not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{4,64}", c):
            raise ConfigError(f"{where}: chat {c!r} must be a number or an \"@name\"")
        out.add(str(c))
    return frozenset(out)


def _methods(where: str, raw: object) -> FrozenSet[str]:
    if raw is None:
        raw = list(DEFAULT_METHODS)
    if not isinstance(raw, list) or not all(isinstance(m, str) and METHOD.fullmatch(m) for m in raw):
        raise ConfigError(f"{where}: methods must be a list of Bot API method names")
    lower = frozenset(m.lower() for m in raw)
    bad = sorted(m for m in lower if never_allowed(m))
    if bad:
        raise ConfigError(f"{where}: never allowed through the proxy: {', '.join(bad)}")
    return lower


def parse(data: dict, bots_dir: Optional[Path] = None) -> Settings:
    """Check a config mapping and load the bot tokens from bots_dir (None: tokens not read, all '')."""
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    raw_bots = data.get("bots")
    if not isinstance(raw_bots, dict) or not raw_bots:
        raise ConfigError("bots: name -> token file name, at least one")
    bots: Dict[str, str] = {}
    files: Dict[str, str] = {}
    for name, fname in raw_bots.items():
        if not NAME.fullmatch(str(name)):
            raise ConfigError(f"bot name {name!r}: lower-case letters, digits, '-' and '_' only")
        if not isinstance(fname, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", fname):
            raise ConfigError(f"bot {name}: the value is the token's file name in bots_dir (not the token)")
        files[name] = fname
        token = ""
        if bots_dir is not None:
            try:
                token = (bots_dir / fname).read_text(encoding="utf-8").strip()
            except OSError:
                logger.warning("bot %s: token file %s not available; this bot answers 503", name, fname)
        bots[name] = token

    raw_clients = data.get("clients")
    if not isinstance(raw_clients, dict) or not raw_clients:
        raise ConfigError("clients: at least one")
    clients: Dict[str, Client] = {}
    digests, sockets = set(), set()
    updates_owner: Dict[str, str] = {}
    for cname, spec in raw_clients.items():
        if not NAME.fullmatch(str(cname)) or not isinstance(spec, dict):
            raise ConfigError(f"client {cname!r}: bad name or not an object")
        digest = str(spec.get("token_sha256", "")).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"client {cname}: token_sha256 must be 64 hex characters")
        if digest in digests:
            raise ConfigError(f"client {cname}: the same token as another client")
        digests.add(digest)
        sock = spec.get("socket")
        if not isinstance(sock, str) or not sock.startswith("/") or sock in sockets:
            raise ConfigError(f"client {cname}: socket must be an absolute path of its own")
        sockets.add(sock)
        raw_grants = spec.get("bots")
        if not isinstance(raw_grants, dict) or not raw_grants:
            raise ConfigError(f"client {cname}: bots: bot name -> {{methods, chats}}, at least one")
        grants: Dict[str, Grant] = {}
        for bname, g in raw_grants.items():
            where = f"client {cname}, bot {bname}"
            if bname not in bots:
                raise ConfigError(f"{where}: no such bot in bots")
            if not isinstance(g, dict):
                raise ConfigError(f"{where}: must be an object with methods and chats")
            unknown = set(g) - {"methods", "chats"}
            if unknown:
                raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
            methods = _methods(where, g.get("methods"))
            if "chats" not in g:
                raise ConfigError(f"{where}: chats is required: a list of chat ids, [] for none, "
                                  f"or \"*\" for all")
            if methods & UPDATE_METHODS:
                other = updates_owner.get(files[bname])       # two names for one token are still one bot
                if other is not None:
                    raise ConfigError(f"bot {bname}: clients {other} and {cname} both receive its updates "
                                      f"(getUpdates/setWebhook/deleteWebhook); Telegram has one consumer per bot")
                updates_owner[files[bname]] = str(cname)
            chats = _chats(where, g["chats"])
            unlimited = sorted(methods & UNCHECKED_RECIPIENT)
            if unlimited and chats is not None:
                raise ConfigError(f"{where}: a list of chats cannot limit {', '.join(unlimited)}; "
                                  f"remove the method or set chats to \"*\"")
            grants[bname] = Grant(bot=bname, methods=methods, chats=chats)
        clients[cname] = Client(name=cname, token_sha256=digest, socket=sock, grants=grants)

    def num(key: str, default, lo, hi):
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
            raise ConfigError(f"{key} must be a number between {lo} and {hi}")
        return value

    max_body = int(num("max_body", 1024 * 1024, 1024, 50 * 1024 * 1024))
    poll = int(num("poll_timeout_max", 50, 0, 50))
    upstream = float(num("upstream_timeout", 60, 5, 120))
    if upstream < poll + 5:
        raise ConfigError("upstream_timeout must leave at least 5 s over poll_timeout_max")
    metrics_file = data.get("metrics_file")
    if metrics_file is not None and (not isinstance(metrics_file, str) or not metrics_file.startswith("/")
                                     or metrics_file.endswith("/")):
        raise ConfigError("metrics_file must be an absolute file path (or absent/null for no metrics)")
    interval = float(num("metrics_interval", 30, 5, 86400))
    return Settings(bots=bots, clients=clients, max_body=max_body, poll_timeout_max=poll,
                    upstream_timeout=upstream, bot_files=files, metrics_file=metrics_file,
                    metrics_interval=interval)


def load(path: str) -> Settings:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse(data, Path(str(data.get("bots_dir", "/var/lib/agent-vault/grants/telegram-proxy"))))

