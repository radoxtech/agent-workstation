# llm-proxy

LLM APIs for AI agents without handing them the keys. It listens on a Unix socket, picks the
upstream by path prefix, replaces the client's `Authorization` header with the real key and
streams the answer back unchanged.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and an OpenRouter key. Everything these steps create is in
`.local/`, which git ignores.

1. Create a local token for your agent, and a config that knows only its hash:

   ```bash
   cd apps/llm-proxy
   mkdir -p .local/keys && chmod 700 .local
   openssl rand -hex 32 | tr -d '\n' > .local/token
   HASH=$(openssl dgst -sha256 -r .local/token | cut -d' ' -f1)
   cat > .local/config.json <<EOF
   {
     "socket": "$PWD/.local/llm-proxy.sock",
     "keys_dir": "$PWD/.local/keys",
     "upstreams": [{
       "name": "openrouter",
       "prefix": "/openrouter/api/v1",
       "base_url": "https://openrouter.ai/api/v1",
       "key": "OPENROUTER_API_KEY",
       "pin_models": ["z-ai/glm-5.3-flash"],
       "routes": ["chat/completions", "models"]
     }],
     "clients": {"my-agent": {"token_sha256": "$HASH", "upstreams": ["openrouter"]}}
   }
   EOF
   ```

2. Save the real key. Paste it and press Enter; it is not shown:

   ```bash
   read -rs KEY && printf %s "$KEY" > .local/keys/OPENROUTER_API_KEY; unset KEY
   ```

3. Start the proxy:

   ```bash
   LLM_PROXY_CONFIG=.local/config.json uv run llm-proxy
   ```

4. Call it from a second terminal, also in `apps/llm-proxy`. The model id names the host after `@`:

   ```bash
   curl --unix-socket .local/llm-proxy.sock \
        -H "Authorization: Bearer $(cat .local/token)" \
        http://localhost/openrouter/api/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d '{"model": "z-ai/glm-5.3-flash@wafer", "messages": [{"role": "user", "content": "Hi"}]}'
   ```

This shows how it works. It protects the key only when the agent runs as **another account** than the
proxy, as on [the workstation](../../ansible/README.md): here it could simply read `.local/`.

The socket itself accepts any local user, so **who may connect is decided by its
directory**: give that directory to the proxy's account and the agent's group, mode `0750`.

## Configuration

JSON at `$LLM_PROXY_CONFIG` (default `/etc/llm-proxy/config.json`):

```json
{
  "socket": "/run/llm-proxy/llm-proxy.sock",
  "keys_dir": "/var/lib/agent-vault/grants/llm-proxy",
  "upstreams": [
    {
      "name": "openrouter",
      "prefix": "/openrouter/api/v1",
      "base_url": "https://openrouter.ai/api/v1",
      "key": "OPENROUTER_API_KEY",
      "pin_models": ["z-ai/glm-5.3-flash"],
      "routes": ["chat/completions", "models"]
    },
    {
      "name": "local",
      "prefix": "/local",
      "base_url": "unix:/var/lib/agent-workstation/sockets/llama-swap/llama-swap.sock",
      "routes": ["v1/chat/completions", "v1/models", "health"],
      "stream_body": true,
      "include_usage": true
    }
  ],
  "clients": {
    "my-agent": {
      "token_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "upstreams": ["openrouter", "local"]
    }
  }
}
```

### Upstreams

| Key | Meaning |
|---|---|
| `name`, `prefix` | name used in client lists and logs; path prefix that selects it |
| `base_url` | `https://...`, `http://` to a Tailscale address (`100.64.0.0/10`), or `unix:/absolute/socket` for a server on the same machine. Plain HTTP anywhere else is refused. |
| `key` | file name in `keys_dir`. Missing file: this upstream answers 503. A Unix-socket upstream needs none. |
| `routes` | allowed paths below the prefix. **Without it, all paths.** |
| `models`, `aliases`, `pin_models` | allowed models, see below. **With none of the three, every model is allowed** and the other checks of the request body are off too. |
| `server_tools` | `true` also allows what the provider runs itself, see below (default `false`) |
| `headers` | extra headers sent upstream |
| `max_body` | largest request body in bytes (default 8 MiB) |
| `stream_body` | stream non-JSON bodies, such as audio uploads, at any size |
| `include_usage` | ask for token counts in streamed chat answers, for telemetry |

An empty list is an error, because it could be read as "nothing" or as "everything".

### Clients

With a `clients` key, every request needs `Authorization: Bearer <client token>`. No token or
an unknown one answers 401; an upstream outside the client's list answers 403. The client's
token is never sent upstream.

**Without `clients`, anyone who can open the socket may use every upstream.**

To give a group of clients fewer upstreams on a separate socket, for example CI jobs, run a
second instance with its own config.

### Model aliases

`aliases` adds model ids of your own, each mapped to a real id plus fields for the request
body. For OpenRouter this pins the host and shows it in the name:

```json
"aliases": {"z-ai/glm-5.3@wafer": {"model": "z-ai/glm-5.3",
            "body": {"provider": {"order": ["wafer/us"], "allow_fallbacks": false}}}}
```

The alias's fields win over the client's. Logs and telemetry keep the alias.

### OpenRouter: one host per request

`pin_models` lists models that a client may pin to any one host, named in the model id:
`z-ai/glm-5.3-flash@wafer/nvfp4`. The proxy sends the bare model with
`"provider": {"order": ["<host>"], "allow_fallbacks": false}`. The client's own routing (`order`,
`only`, `ignore`, `sort`, `allow_fallbacks`) is dropped. Its other `provider` fields stay, such as
`data_collection` and `zdr`. The bare id, without a host, is refused.

A request with OpenRouter's `models` field (its fallback list) answers 403 on every upstream
that checks models, because it would get around the list. So does what a provider runs itself:
`preset`, `plugins`, `web_search_options`, `mcp_servers` and server-side tools. They can call, and bill,
other models, or send data to other servers. Allow them with `"server_tools": true` on the upstream.

Tools that the client runs pass: type `function` or `custom`, no type, and Anthropic's `bash_*`,
`text_editor_*`, `computer_*`, `memory_*` and `browser_toolset_*`.

### Service tiers

DeepInfra bills by the `service_tier` in the request body. Each client has `service_tiers`
(default `["default"]`); any other tier answers 403:

```json
"clients": {"batch-jobs": {"token_sha256": "<64 hex>", "upstreams": ["deepinfra"],
                           "service_tiers": ["default", "flex"]}}
```

This is checked on upstreams that check models. The proxy never changes a tier.

## Telemetry (optional)

With a `telemetry` key, each request becomes one SQLite row: client, model, tokens (in,
cached, out), time to first token, speed and cost. Prompts and answers are not stored.

```json
"telemetry": {
  "db": "/var/lib/llm-proxy/telemetry.db",
  "local_upstreams": ["local"],
  "reference": {"upstream": "deepinfra", "model": "deepseek-ai/DeepSeek-V4-Flash"},
  "prices": [
    {"upstream": "deepinfra", "model": "deepseek-ai/DeepSeek-V4-Flash", "from": "2026-01-01",
     "input": 0.09, "cached": 0.018, "output": 0.18}
  ]
}
```

- Prices are examples in USD per million tokens. **Enter your provider's current ones.** For
  a new price add an entry with a later `from` date; old rows keep the old price.
- A cost that OpenRouter reports is stored as is and needs no price entry.
- A model or tier without a price has an unknown cost (`NULL`), never a guess.
- For `local_upstreams`, the row also says what the same tokens would have cost at `reference`.
- Tiers (`"tier": "flex"`) are booked by what the answer reports, not by what was asked for.
- Streamed answers carry token counts only if the client asks for them or the upstream has
  `include_usage`.

Peak-hour prices and the other options are described in
[`telemetry.py`](src/llm_proxy/telemetry.py).

```bash
llm-proxy-stats                                   # last 24 hours, as JSON
llm-proxy-stats --since 2026-11-01T00:00:00 --until 2026-12-01T00:00:00
```

## Metrics (optional)

Prometheus text file (format 0.0.4) for node_exporter's textfile collector; no port, no
socket. The service rewrites it atomically (`.<name>.<pid>.tmp`, 0644, fsync, rename) every
`metrics_interval` seconds and once at shutdown. A failed write logs one warning per 10 min
and never touches serving. Counters live in memory and start at zero after a restart.

| Config key (top level) | Default | Meaning |
|---|---|---|
| `metrics_file` | off | absolute path of the `.prom` file |
| `metrics_interval` | 30 | seconds, minimum 5 |
| `metrics_name` | `llm-proxy` | value of the `proxy` label on every series (give each instance its own: node_exporter rejects duplicate series across files) |
| `metrics_db_gauges` | false | also export the telemetry DB totals; set on ONE instance only (they share the DB) |

All series carry `proxy`. Families: `llm_proxy_build_info{version}`, `_start_time_seconds`,
`_metrics_written_timestamp_seconds`, `_requests_total{upstream,route,model,client,status}`
(every proxied request incl. refusals and errors; not health checks or model lists),
`_tokens_total{upstream,model,client,kind=input|cached|output}`, `_cost_usd_total{upstream,model,client}`,
`_ref_cost_usd_total{upstream,model}`, `_audio_seconds_total{upstream}`, `_search_results_total{upstream}`,
`_generation_seconds_total{upstream,model}` (output tokens / tok_s: tokens{output} / this = tok/s),
`_duration_seconds` and `_ttft_seconds` histograms `{upstream,model}`, `_tier_requests_total{client,tier_requested,tier}`
(token, cost, duration and tier series come from the telemetry Record, so they need `telemetry`).
With `metrics_db_gauges`: `_db_cost_usd{upstream,period}`, `_db_ref_cost_usd{period}`,
`_db_requests{upstream,period}`, period = `today` (since local midnight) or `month`.

No secrets: only aggregated numbers, never tokens, keys, hashes, prompts or URLs. Label values are
bounded: clients and upstreams from the config (else `unknown` / `other`), models only if the config
allows them (else `other`; upstreams without a model list: at most 50 distinct models, the rest `other`;
`none` when a request names no model), route as a kind (`chat`, `completions`, `embeddings`, `audio`,
`search`, `fetch`, `other`), tiers from the config (else `other`, `none` when absent).

## Development

```bash
uv sync
uv run pytest
```
