# telegram-proxy

The Telegram Bot API for apps and agents without handing them the bot tokens.
One service, many clients, many bots. A client uses the proxy as its Bot API
server and sends its own local token; the proxy checks the bot, the method and
the chat and sends the request to `https://api.telegram.org` with the bot's real
token. Answers come back unchanged.

```
client:   POST http://localhost/<bot>/bot<local token>/<method>     (over the client's Unix socket)
proxy:    POST https://api.telegram.org/bot<real token>/<method>
```

## Quick start

You need [uv](https://docs.astral.sh/uv/) and a bot from [@BotFather](https://t.me/BotFather). Everything
these steps create is in `.local/`, which git ignores.

1. Create a local token for your agent, and a config that knows only its hash. Replace the chat id with
   yours: `getUpdates` shows it after you write to the bot.

   ```bash
   cd apps/telegram-proxy
   mkdir -p .local/bots .local/my-agent && chmod 700 .local
   printf '1:%s' "$(openssl rand -hex 32)" > .local/token
   HASH=$(openssl dgst -sha256 -r .local/token | cut -d' ' -f1)
   cat > .local/config.json <<EOF
   {
     "bots_dir": "$PWD/.local/bots",
     "bots": {"alerts": "TELEGRAM_BOT_ALERTS"},
     "clients": {
       "my-agent": {
         "token_sha256": "$HASH",
         "socket": "$PWD/.local/my-agent/bot-api.sock",
         "bots": {"alerts": {"methods": ["getMe", "getUpdates", "sendMessage"], "chats": [-1001234567890]}}
       }
     }
   }
   EOF
   ```

2. Save the bot's real token. Paste it and press Enter; it is not shown:

   ```bash
   read -rs KEY && printf %s "$KEY" > .local/bots/TELEGRAM_BOT_ALERTS; unset KEY
   ```

3. Start the proxy:

   ```bash
   TELEGRAM_PROXY_CONFIG=.local/config.json uv run telegram-proxy
   ```

4. Call it from a second terminal, also in `apps/telegram-proxy`:

   ```bash
   curl --unix-socket .local/my-agent/bot-api.sock \
        "http://localhost/alerts/bot$(cat .local/token)/getMe"
   ```

This shows how it works. It protects the token only when the agent runs as **another account** than the
proxy, as on [the workstation](../../ansible/README.md): here it could simply read `.local/`.

## Rules

* **One Unix socket per client**, in a directory of its own
  (`/var/lib/agent-workstation/sockets/telegram-proxy/<client>/bot-api.sock`, directory
  mode 0750, open to the proxy and the client's account). Mount only that
  directory into the client's containers, so a client cannot reach another
  client's socket. The local token must also be that socket's client (else 401).
* **One local token per client**; the config keeps only its SHA-256. The bot is the
  first path segment (the client's Bot API server is `http://localhost/<bot>`), so a
  client with two bots (alerts and a quiet log channel) keeps one token. A bot that
  is not one of the client's: 403.
* **Real bot tokens are files** readable only by the proxy (`bots_dir`, default
  `/var/lib/agent-vault/grants/telegram-proxy`); the config holds only file names. A
  missing file makes only that bot answer 503.
* **Methods per client and bot** (`methods`), default `getMe, getUpdates, sendMessage,
  answerCallbackQuery, editMessageText, editMessageReplyMarkup, deleteMessage`. Anything
  else: 403. Bot API method names are case-insensitive, so the checks are too
  (`SETWEBHOOK` is `setWebhook`).
* **Never allowed** (a config listing one is refused at start, and they answer 403 anyway):
  `logOut`, `close`, every `setMy*` / `deleteMy*`, `setChatMenuButton`, member
  management (`ban/unban/kick/restrict/promoteChatMember`, `setChatPermissions`,
  `setChatAdministratorCustomTitle`, `ban/unbanChatSenderChat`,
  `approve/declineChatJoinRequest`).
* **Only when listed**: `setWebhook`, `deleteWebhook`, `exportChatInviteLink`, `getFile`
  (which also opens file downloads, `/<bot>/file/bot<token>/<path>`, GET only).
* **One updates consumer per bot**: Telegram serves `getUpdates` to one reader per bot.
  Per bot, at most one client may have any of `getUpdates`, `setWebhook`,
  `deleteWebhook`; a config with two is refused at start. Other clients may still send
  with the same bot (e.g. only `sendMessage`).
* **Chats** (`chats`, required): the chats a request may name in `chat_id`,
  `from_chat_id` or `reply_parameters.chat_id` (query string, JSON, form or multipart).
  A list of ids (`-1001234567890`, `"@channel"`), `[]` for none, `"*"` for every chat
  the bot is in. It is required so that a forgotten field does not
  open every chat. A checked parameter given twice (query and body, or twice in the
  body) is refused with 400, since Telegram might read the other one. `inline_message_id`
  (chat unknown) needs `"*"`. Requests that name no chat (`getMe`, `getUpdates`,
  `answerCallbackQuery`) are not affected. `getUpdates` answers are not filtered: the
  updates owner sees every chat the bot is in.
* **Methods a chat list cannot limit** (`sendGift`, `answerInlineQuery`, `answerWebAppQuery`, `postStory`
  and a few more, see `UNCHECKED_RECIPIENT` in `config.py`) reach somebody who is not named as a chat. A
  config that lists one needs `"chats": "*"`.
* **Multipart** bodies are accepted only in the plain form that HTTP clients send. Anything that servers
  could read in two ways is refused with 400.
* **Limits**: request body 1 MiB (`max_body`, 413); `getUpdates` `timeout` at most 50 s
  (`poll_timeout_max`, 400 above); Telegram's answer waited for 60 s (`upstream_timeout`).
* **Upstream**: only `https://api.telegram.org`, certificate verified, no redirects, no
  proxy from the environment.
* **Logs**: one line per request, `client= bot= method= chat= status= ms=`. No tokens, no
  paths, no message text. httpx logging and the access log are off, and a filter removes
  anything shaped like a bot token (`<digits>:<secret>`, `/bot...`) from every log record,
  tracebacks included. Error answers name only the client, bot, method and chat. Errors
  are in the Bot API's shape (`{"ok": false, "error_code": 403, "description": ...}`).

## Config

`$TELEGRAM_PROXY_CONFIG` (default `/etc/telegram-proxy/config.json`). Full example:
[`examples/config.json`](examples/config.json). The socket directories must exist.

```json
{
  "bots_dir": "/var/lib/agent-vault/grants/telegram-proxy",
  "bots": {"alerts": "TELEGRAM_BOT_ALERTS"},
  "clients": {
    "app": {"token_sha256": "<64 hex>",
             "socket": "/var/lib/agent-workstation/sockets/telegram-proxy/app/bot-api.sock",
             "bots": {"alerts": {"methods": ["getMe", "getUpdates", "sendMessage"],
                                         "chats": [-1001234567890]}}}
  }
}
```

## Metrics

Off by default. With `metrics_file` set, the service writes a Prometheus text file
(exposition format 0.0.4) for node_exporter's textfile collector: no extra port or
socket. Config keys (both optional):

* `metrics_file`: absolute path, e.g. `/var/lib/prometheus/node-exporter/telegram-proxy.prom`;
  absent or `null` = metrics off, so old configs keep working.
* `metrics_interval`: seconds between writes (default 30, minimum 5). The file is also
  written once at shutdown.

The file is written to `.<name>.<pid>.tmp` in the same directory (0644, fsync) and moved
over the target with `os.replace`. A write error logs one warning (at most every 10
minutes) and the proxy keeps serving. Counters live in memory and reset on restart.

| Metric | Type | Labels |
|---|---|---|
| `telegram_proxy_build_info` | gauge | `version` |
| `telegram_proxy_start_time_seconds` | gauge | |
| `telegram_proxy_metrics_written_timestamp_seconds` | gauge | |
| `telegram_proxy_requests_total` | counter | `client`, `bot`, `method`, `status` (HTTP status returned) |
| `telegram_proxy_request_duration_seconds` | histogram | `bot`, `method` (getUpdates long-polls up to 50 s) |
| `telegram_proxy_refused_total` | counter | `client`, `reason` |
| `telegram_proxy_upstream_errors_total` | counter | `bot` (connection error or timeout towards api.telegram.org) |
| `telegram_proxy_telegram_errors_total` | counter | `bot`, `error_code` (Telegram answered `ok:false`) |
| `telegram_proxy_bot_token_present` | gauge | `bot` (1 = token file read, 0 = that bot answers 503) |

Buckets: 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60 s, +Inf. `reason` is one of
`bad_token`, `wrong_socket` (the token of another client), `bot_not_allowed`,
`method_not_allowed`, `method_forbidden` (never-allowed list), `chat_not_allowed`,
`duplicate_param`, `body_too_large`, `poll_timeout`, `other`.

**No secrets in metrics.** Only aggregated numbers. Never a token (real or local), token
hash, chat id, message text or path. Label values come from bounded sets: `client` and
`bot` are config names (`unknown` / `other` otherwise); `method` is the lower-case Bot API
method if some grant in the config allows it, `file` for file downloads, `forbidden` for
the never-allowed list, else `other`. Telegram's `error_code` is read from the answer only
to count it; what is relayed stays unchanged.

## Client side

The local token has the shape `1:<64 hex>` (aiogram refuses tokens that are not
`<digits>:<secret>`). The Bot API server is `http://localhost/<bot>` over the socket:

```python
# python-telegram-bot / anything with a base URL and a Unix-socket transport
httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds="/run/telegram-proxy/bot-api.sock"),
                  base_url="http://localhost/alerts")
# aiogram 3
TelegramAPIServer.from_base("http://localhost/alerts")   # plus a Unix-socket connector or a socat bridge
```

Check by hand on the host (as the client's account):

```
curl --unix-socket /var/lib/agent-workstation/sockets/telegram-proxy/app/bot-api.sock \
     "http://localhost/alerts/bot$TOKEN/getMe"
```

## Adding a client or a bot

1. **New bot**: create it with @BotFather, save its token as a file in `bots_dir` that only
   the proxy's account can read, and add `"<bot name>": "<file name>"` to `bots`.
2. **New client**: create a local token and its hash, then add the client with its own
   `socket` and `bots`:

   ```bash
   TOKEN="1:$(openssl rand -hex 32)"
   printf %s "$TOKEN" | openssl dgst -sha256
   ```

3. **A second bot for the same client** is one more entry under its `bots`. The token and the
   socket stay the same; the client uses `http://localhost/<new bot>`.
4. Only one client per bot may list `getUpdates` or the webhook methods.
5. Restart the proxy. Mount only that client's socket directory into its container.

## Development

```bash
uv sync
uv run pytest
```
