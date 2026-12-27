<p align="center">
  <img src="docs/media/banner.jpg" alt="agent-workstation: AI agents without your credentials" width="100%">
</p>

<p align="center">
  A server that <b>keeps AI agents off your personal computer</b>.<br>
  Set it up on a spare machine or a rented VM, build your own harness on it,<br>
  and never give the agents your credentials.<br>
  Everything is code, set up with <b>Ansible</b>: repeatable, auditable, secure by default.
</p>

<p align="center">
  <a href="#where-to-run-it">Where to run it</a> ·
  <a href="#everything-is-code">Everything is code</a> ·
  <a href="#your-private-network">Private network</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#make-it-yours">Make it yours</a> ·
  <a href="#the-proxies">Proxies</a> ·
  <a href="#a-whole-workstation">Workstation</a> ·
  <a href="#what-it-does-not-protect-against">Limits</a> ·
  <a href="SECURITY.md">Security</a>
</p>

---

An agent on your personal computer can reach what you can: your files, your browser sessions,
your keys. Here the agents get a separate server instead. It holds none of your private files
and keeps working when you close your laptop. You manage it from your own computer over SSH,
and you decide which agents, models and tools run on it.

## Where to run it

Any spare machine that runs Ubuntu 24.04 or newer. **Not your main computer**: the agents should
not share a machine with your private files, and the playbook changes accounts, Docker and, if
you turn it on, the network.

| Machine | Good to know |
|---|---|
| **A spare PC** | reinstall it first, so that nothing private is left on it |
| **An old laptop** | one you no longer use every day. Reinstall it too, and set it to stay awake with the lid closed; the playbook does not do that for you |
| **A mini PC** | small and quiet enough to leave on all the time |
| **A VM from a provider** | nothing to buy, and nothing in your home network. Its SSH may be open to the internet, so read [Network isolation](docs/isolation.md) first and keep the provider's console at hand |

The models can run at a provider such as OpenRouter, so the machine does not need a strong
graphics card. Only [the proxies](#the-proxies) also run on their own, on Linux or macOS.

## Everything is code

You do not set the server up by hand. [Ansible](ansible/README.md) does it from your computer, and
what it does is in this repository.

- **Repeatable.** Run the playbook again at any time: it changes only what differs from your
  settings. If the machine breaks or you move to another one, run it there.
- **Auditable.** You and your coding agent can read every step before it runs, `--check --diff`
  shows what would change, and git keeps the history of the code.
- **Secure by default.** Agents get no sudo and only the access you list. The proxies' Python packages
  are pinned and verified by hash. Your real keys stay in your encrypted [wallet](wallet/README.md),
  never in the code, and each proxy gets only its own.

## Your private network

Your computer, your phone and the workstation can share a private network, wherever they are.
It uses [Tailscale](https://tailscale.com), which connects them with end-to-end encryption
(WireGuard). It is optional and off until you turn it on.

```mermaid
flowchart LR
  computer["Your computer"] -->|SSH| workstation["Workstation<br/>with the agents"]
  phone["Your phone"] -->|SSH| workstation
  workstation -.-x|blocked| computer
  workstation -.-x|blocked| phone
```

- **Reach it from anywhere,** also from your phone with an SSH app, without opening a port on your
  router.
- **One direction only.** Your devices reach just the ports you list, by default only SSH. The
  workstation cannot open connections to your computer or phone. Tailscale's policy enforces this
  outside the workstation, so it holds even if an agent takes the machine over.
- **Closed to everybody else.** With the SSH and firewall settings turned on too, only your
  devices and the addresses you list can reach the workstation.

Tailscale alone does not limit anything: a new network lets every device reach every other one.
The one-way rule comes from the policy in this repository, so set up both. The steps are in
[Network isolation](docs/isolation.md). This part has [not been tested yet](#status) in this version.

## Why agents get no credentials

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

**Or set up the whole workstation** on [a machine of your choice](#where-to-run-it) with
[Ansible](ansible/README.md).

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

The design comes from a private setup that runs on a real x86_64 mini PC. This repository is a
rewritten, general version of it, and still early. The proxies have automated tests.

This version has been tested on clean virtual machines with Ubuntu 24.04 on arm64:
installation, changes, removal, SSH, firewall and both rollbacks. The agent in containers has
been tested there too, with a scripted stand-in for the model. **Not tested yet in this
version:** x86_64, a physical computer, a VM at a provider, newer Ubuntu releases, the
Tailscale roles, and Antigravity beyond its display and viewer: the real app was never
installed. Try it first on a machine you can reinstall.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The tests use
fake upstreams and never call a real service:

```bash
cd apps/llm-proxy
uv run pytest
```

## License

[MIT](LICENSE)
