# agent-workstation

Let AI agents use LLM APIs, git and Telegram **without giving them the credentials**.

An agent that can read a web page can be talked into leaking whatever it can read. So the
agents here never hold a real API key, git token or bot token. Each one gets a local token
that is worthless outside the machine, and a small proxy adds the real credential, but only
for the models, repositories and chats that the agent is allowed to use.

```text
┌────────────┐  local token   ┌────────────────┐  real key    ┌──────────────────┐
│            ├───────────────►│ llm-proxy      ├─────────────►│ LLM providers    │
│  AI agent  ├───────────────►│ git-proxy      ├─────────────►│ GitLab, GitHub   │
│            ├───────────────►│ telegram-proxy ├─────────────►│ Telegram Bot API │
└────────────┘                └────────────────┘              └──────────────────┘
 holds no real credential      own system account,
                               checks every request
```

## The proxies

| App | What the agent can do | What it cannot do |
|---|---|---|
| [llm-proxy](apps/llm-proxy) | call the models you listed | see an API key, use another model or a dearer service tier |
| [git-proxy](apps/git-proxy) | fetch, push, and (GitLab) read CI and open merge requests | see a token or SSH key, reach other repositories, merge where you did not allow it |
| [telegram-proxy](apps/telegram-proxy) | write to the chats you listed, receive the bot's updates if you allow it | see the bot token, write to other chats, change the bot |

They work on their own: use one, two or all three. Each is a small Python service with two
runtime dependencies (`httpx`, `uvicorn`), a JSON config and optional Prometheus metrics.

## Patterns worth copying

- **One local token per client.** The config stores only its SHA-256, so reading the config
  gives nobody access, and every request can be attributed to one agent.
- **Fail closed.** A missing list means "none", never "all". A missing key makes one
  upstream answer 503; the rest keeps working.
- **Unix sockets instead of ports.** Which process may connect is decided by directory
  permissions. A container gets only the socket directory mounted into it.
- **Never change a request silently.** What is not allowed is refused with a reason the
  agent can read and act on.
- **Logs without secrets.** Client, route and status; no prompts, tokens or message texts.

## Status

Early. The three proxies are here and tested. Planned next: a secrets wallet and vault,
Ansible roles for an isolated Linux workstation (rootless Docker, firewall, Tailscale), and
a minimal agent container that uses the proxies.

The proxies expect Linux or macOS and Python 3.12 or newer.

## Development

Each app is an independent [uv](https://docs.astral.sh/uv/) project:

```bash
cd apps/llm-proxy
uv sync
uv run pytest
```

The tests use fake upstreams and never call a real service. See [CONTRIBUTING.md](CONTRIBUTING.md)
and, for vulnerabilities, [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
