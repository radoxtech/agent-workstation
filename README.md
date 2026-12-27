<p align="center">
  <img src="docs/media/banner.jpg" alt="agent-workstation: AI agents without your credentials" width="100%">
</p>

<p align="center">
  A foundation for running AI agents <b>without giving them your credentials</b>.<br>
  Clone it, open it in your own coding agent and make it yours.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#make-it-yours">Make it yours</a> ·
  <a href="#the-proxies">Proxies</a> ·
  <a href="#a-whole-workstation">Workstation</a> ·
  <a href="#what-it-does-not-protect-against">Limits</a> ·
  <a href="SECURITY.md">Security</a>
</p>

---

An agent that reads a web page can be talked into leaking whatever it can read. So the agents
here never hold a real API key, git token or bot token. Each one gets a local token that is
worthless outside the machine. A small proxy checks every request and adds the real credential.

<p align="center">
  <img src="docs/media/how-it-works.svg" alt="The agent sends a local token, the proxy adds the real key. A request that is not allowed stops at the proxy with 403." width="100%">
</p>

## See it work

<p align="center">
  <img src="docs/media/demo.svg" alt="An agent calls an allowed model on OpenRouter and gets an answer. Claude Opus 5.6, merging its own pull request and writing to another chat are refused with 403." width="860">
</p>

The answers are recorded from the real proxies talking to a fake provider; the commands are
shortened. Record it yourself with [`docs/demo/capture.py`](docs/demo/capture.py).

## Make it yours

This is a starting point with good practices built in, not a finished product. Your setup is
different from everybody else's, so let your own agent adapt it:

```bash
git clone https://github.com/radoxtech/agent-workstation.git
cd agent-workstation
```

Open it in Claude Code, OpenCode, Codex or another coding agent and say what you need:

> Set this up for one coding agent. It may use OpenRouter and open pull requests in my
> webapp repository, but not merge them. I keep my secrets in `pass`.

> I don't use Telegram. Remove that part and add a proxy for the Linear API in the same style.

[`AGENTS.md`](AGENTS.md) tells your agent how the repository is built, how to make the common
changes and **which security rules it must not weaken**. Your own settings stay in local files
that git ignores, so you can still pull updates.

## The proxies

| | The agent can | The agent cannot |
|---|---|---|
| [**llm-proxy**](apps/llm-proxy) | call the models you listed | see an API key, use another model or a dearer service tier |
| [**git-proxy**](apps/git-proxy) | fetch and push; read CI and open merge or pull requests on GitLab and GitHub if you allow it | see a token or SSH key, reach other repositories, merge where you did not allow it |
| [**telegram-proxy**](apps/telegram-proxy) | write to the chats you listed; receive the bot's updates if you allow it | see the bot token, write to other chats, change the bot |

They work on their own: use one, two or all three. Each is a small Python service with two
runtime dependencies (`httpx`, `uvicorn`), a JSON config and optional Prometheus metrics.

<details>
<summary><b>Screenshots</b></summary>
<br>

**llm-proxy** keeps the agent on the models you chose:

<img src="docs/media/llm-proxy.png" alt="llm-proxy answers an allowed OpenRouter model, refuses Claude Opus 5.6 with 403 and an unknown token with 401" width="720">

**git-proxy** lets it open a pull request, but not merge it:

<img src="docs/media/git-proxy.png" alt="git-proxy refuses to merge, to read an unlisted repository and to list CI secrets" width="720">

**telegram-proxy** keeps the bot in its own chats:

<img src="docs/media/telegram-proxy.png" alt="telegram-proxy refuses an unlisted chat and changing the webhook" width="720">

</details>

## You decide what each agent may do

Everything you leave out is off:

```yaml
agents:
  my-agent:
    account: agent
    llm:
      upstreams: [openrouter]
    git:
      push: true          # push branches; without it, fetch only
      api: true           # read CI, merge requests and pull requests
      api_create: true    # open merge and pull requests, and comment on them
```

## Quick start

**Try one proxy on your own machine** (Linux or macOS, Python 3.12 or newer,
[uv](https://docs.astral.sh/uv/)). Start with its README:
[llm-proxy](apps/llm-proxy#quick-start) · [git-proxy](apps/git-proxy#quick-start) ·
[telegram-proxy](apps/telegram-proxy#quick-start)

**Or set up a separate machine for your agents** with [Ansible](ansible/README.md).

## A whole workstation

The proxies protect your credentials only if agents cannot read the proxies' files. The
[Ansible playbook](ansible/README.md) sets that up on Ubuntu 24.04 or newer:

| Part | What it does |
|---|---|
| [Wallet](wallet/README.md) | keeps your secrets encrypted on your own computer: Touch ID on a Mac, or `pass` |
| Vault | gives each proxy only the secrets you declared for it, and removes the rest |
| Accounts | runs every proxy and agent as its own Linux account, without sudo |
| Rootless Docker | gives agents containers without root on the machine |
| [An agent](docs/agent.md) | optional: OpenCode in a container, with an MCP server for web pages and no real key |
| [Antigravity](docs/antigravity.md) | optional: Google's desktop app under its own account, for those who use it |
| [Network isolation](docs/isolation.md) | optional: key-only SSH, a firewall that keeps agents off your home network, Tailscale |

Network changes can lock you out, so they are **off until you turn them on**, and the
firewall shows its rules before it applies them.

## Patterns worth copying

- **One local token per client.** The config stores only its SHA-256, so reading the config
  gives nobody access, and every request can be traced to one agent.
- **Fail closed.** What you did not list is refused. The exceptions are in llm-proxy: an upstream
  without `routes` or without a model list is not limited, and without `clients` nobody needs a token. A missing key makes one
  upstream answer 503; the rest keeps working.
- **Unix sockets first.** Directory permissions decide which account may connect. git-proxy also listens
  on loopback, because git speaks HTTP and SSH; there only the token decides.
- **Refuse, do not repair.** What is not allowed is refused with a reason the agent can read and act
  on. The few changes to an allowed request, such as pinning the host of a model, are documented.
- **Logs without secrets.** Client, route and status; no prompts, tokens or message texts.

## What it does not protect against

An agent can still misuse what you allow: spend money on an allowed model, push bad code to
an allowed repository, or send data out through a prompt. Set spending limits at the
provider, protect your main branches and use tokens with the smallest scope that works.
More in [SECURITY.md](SECURITY.md).

## Status

Early. The proxies have automated tests. The Ansible playbook has been tested on clean virtual
machines with Ubuntu 24.04 on arm64: installation, changes, removal, SSH, firewall and both
rollbacks. The agent in containers has been tested there too, with a scripted stand-in for the
model. **Not tested yet:** x86_64, newer Ubuntu releases, the Tailscale roles, and Antigravity
beyond its display and viewer: the real app was never installed. Try it first on a machine you
can reinstall.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The tests use
fake upstreams and never call a real service:

```bash
cd apps/llm-proxy
uv run pytest
```

## License

[MIT](LICENSE)
