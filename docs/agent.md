# An agent in containers

The playbook can run a complete agent: [OpenCode](https://opencode.ai) in a container, and next to it an
[MCP server](https://github.com/modelcontextprotocol/servers/tree/main/src/fetch) that reads web pages. The agent
works without a single real credential. It is **off by default**.

```text
you ── ssh ──▶ workstation
                └─ account "agent", rootless Docker
                     ├─ opencode   ── sockets ──▶ llm-proxy, git-proxy, telegram-proxy
                     │     └─ internal network ──▶ mcp-fetch ──▶ internet
                     └─ /home/agent/workspace
```

| Container | Can reach | Cannot reach |
|---|---|---|
| `opencode` | its workspace, its local tokens, the proxies' sockets, the MCP server, the internet unless you cut it off | real keys, Docker, the rest of the workstation's files |
| `mcp-fetch` | public web pages | the workspace, any token, addresses that are not public |

`root` in a container is the account `agent` on the workstation, not the workstation's root. No port is published.

## Turn it on

Your agent needs `llm` in its settings, and its account needs `docker: true`. Then, in `settings.local.yml`:

```yaml
agent_stack_enabled: true
agent_stack_agent: my-agent
agent_stack_upstream: openrouter
agent_stack_models: [z-ai/glm-5.3-flash@<host>]   # as the upstream calls them; the first is the default
```

Run the playbook. The first run builds two images and takes a few minutes.

## Use it

As an administrator on the workstation, or from your computer with `ssh -t`:

```bash
agent-run                          # the terminal interface
agent-run --continue               # go on with the last session
agent-run run "Fix the failing test in webapp"
agent-run --shell                  # a shell in the container
```

The agent works in `/workspace`, which is `/home/agent/workspace` on the workstation. git is set up for the
repositories that git-proxy allows: `git clone https://github.com/example-org/webapp.git` works as usual.

OpenCode asks before it does something that its permissions do not cover. `agent-run run --auto` does not ask. The
container limits what can go wrong, but not what the agent does to your repositories: protect their main branches.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `agent_stack_fetch_mcp` | `true` | run the MCP server for web pages |
| `agent_stack_internet` | `true` | `false`: the agent reaches the proxies and the MCP server, nothing else |
| `agent_stack_workspace` | `/home/<account>/workspace` | the directory the agent works in, inside the home of its account |
| `agent_stack_memory`, `agent_stack_pids` | `8g`, `2000` | limits of the agent's container |

With `agent_stack_internet: false` the agent cannot install packages. Add what your projects need to
`stack/opencode/Dockerfile`. **This is not a seal against leaks:** the agent can still put data into the address of a
page that it asks the MCP server to read, into a prompt or into a push. Also set `agent_stack_fetch_mcp: false` to
close the first way.

With internet access the agent's own commands can reach your home network too, unless you turn on the
[firewall](isolation.md). Only the MCP server refuses private addresses by itself.

OpenCode may use only the provider `workstation`, which is llm-proxy. The settings in `/etc/opencode` enforce this:
without them OpenCode silently falls back to free models in its own cloud.

## Change it

Versions are pinned in the files under `stack/`. Change them there, commit, and run the playbook: it rebuilds what
changed and removes the old images.

**Another MCP server.** Copy `stack/mcp-fetch`, add a service to `stack/compose.yml.j2` on the network `tools` (and
`internet` if it needs one), in the role's defaults (`ansible/roles/agent_stack/defaults/main.yml`) add a list of its files and a tag like
`agent_stack_fetch_tag`, use that list where `agent_stack_fetch_files` is used, and add the server's address to
`opencode_config` in `ansible/filter_plugins/workstation.py`. **Keys for MCP servers are not supported yet:** the vault
gives secrets only to proxies. Do not put a key into `opencode.json` or the agent's directory, where the agent can read
it. Put a proxy like `apps/telegram-proxy` in front of the service instead.

**Another agent.** Replace the installation in `stack/opencode/Dockerfile`, the settings file and the command in
`stack/agent-run.j2`. In the container, llm-proxy is at `http://127.0.0.1:8090`, git-proxy at `http://127.0.0.1:8092`,
telegram-proxy at `http://127.0.0.1:8094`, and the local tokens are in `/run/secrets`. The agent must accept an address and a key of your choice for its API.

**More tools in the image.** Add packages to `stack/opencode/Dockerfile`. What an agent installs itself lasts until
its container is replaced.

**Security updates of the image** need a rebuild. Raise the image digests in the Dockerfiles from time to time.

## Turn it off

Set `agent_stack_enabled: false` and run the playbook. The containers and `agent-run` go; the
workspace and OpenCode's sessions stay. To delete the sessions, as the agent's account:

```bash
docker volume rm agent-stack_opencode-config agent-stack_opencode-share agent-stack_opencode-state
```
