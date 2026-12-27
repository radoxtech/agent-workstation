# Instructions for coding agents

This repository is a foundation: people take it and have their own coding agent adapt it.
You are probably that agent. Read this file first, then the README of the part you change.

## Before you change anything

Find out from the user, or from what they already told you:

1. Which services should their agents use: LLM providers, GitLab, GitHub, Telegram, others?
2. What may each agent do there? Start with the least that is useful.
3. Do they want one proxy on their own computer, or a separate Ubuntu machine for agents?
4. Where do they keep secrets: a Mac with Touch ID, `pass`, or something else?

Then propose the smallest change that does it. Most needs are settings, not code.

## Map

| Path | What it is |
|---|---|
| `apps/llm-proxy`, `apps/git-proxy`, `apps/telegram-proxy` | the proxies; independent Python projects, each usable alone |
| `ansible/settings.example.yml` | the settings most people change |
| `ansible/group_vars/workstation/defaults.yml` | every setting with its default and meaning |
| `ansible/roles/` | what gets installed on the workstation |
| `stack/`, `docs/agent.md` | an agent and its MCP server in containers |
| `docs/antigravity.md` | the optional Antigravity app |
| `wallet/` | keeping secrets on the user's own computer and handing them to the vault |
| `docs/isolation.md` | firewall, SSH and Tailscale; read it before touching those roles |

The user's own settings live in `*.local.*` files, which git ignores.

## Rules that must survive every change

These are the point of the project. If a request conflicts with one, say so and suggest
another way instead of quietly weakening it.

1. **An agent never holds a real credential.** It gets a local token; a proxy adds the real one.
2. **A proxy never reveals a credential:** not in an answer, a redirect, an error or a log.
3. **Missing means no.** What is not listed is refused, and new options are off by default. Known
   exceptions in llm-proxy: an upstream without `routes`, or without `models`, `aliases` and `pin_models`,
   is not limited there, and without the `clients` key nobody needs a token (the playbook always writes
   it). Always set them for a paid provider.
4. **Check, then send exactly what was checked.** Refuse unknown fields, methods and paths.
   Refuse with a reason instead of repairing a request, and document every change you do make.
5. **One account per proxy and per agent.** No sudo, no shared token.
6. **Listen only on loopback or Unix sockets.**
7. **Agents cannot change their own limits.** The proxies' settings, the vault and this
   repository's checkout on the controller stay out of the agents' reach.

## What you may not do on your own

- Read, print or ask for the value of a secret. Work with names; the user types values into
  their wallet.
- Run a playbook against a real machine, apply the firewall, replace the Tailscale policy or
  publish anything without a clear yes from the user for that step. Show `--check --diff` first.
- Commit a `*.local.*` file or a real host name, address, chat id or account name.

## Common adaptations

**Add an LLM provider.** Settings only: a new entry in `llm_proxy_upstreams`, its key name in
`vault_secrets.llm-proxy`, and its name in the agent's `llm.upstreams`.

**Add an agent.** Settings only: an entry in `agents`. Give it its own account in
`agent_accounts` if it must not read another agent's token.

**Let an agent merge or re-run CI.** Settings only: `api_write: true` for the agent, a write
token, and the repository in `merge_repos` or `retry_repos`. Point out to the user that the
agent can then merge its own work there.

**Add an MCP server, or use another agent than OpenCode.** Files in `stack/`; `docs/agent.md` says which.
An MCP server gets a container of its own. If it needs a key, put a proxy in front of the service.

**Drop a part.** Remove it from `proxies` and from `vault_secrets`, for git-proxy also empty
`vault_github_ssh_key`. Or use an app on its own without Ansible.

**Use another secret store.** Set `vault_export_command` to any command on the controller that
prints `NAME<TAB>base64(value)` lines. See `wallet/README.md`.

**Allow one more API endpoint.** Code: extend the allowlist in the proxy (for GitHub, `_READ` or
`WRITES` in `github_api.py`). Check what the endpoint returns, which fields it takes and
whether it redirects. Add a test for the allowed and for the refused case.

**Protect another service.** Code: write a new small proxy with the same shape as
`apps/telegram-proxy`, the smallest one: hashed client tokens, an allowlist per client, a key
file, one socket per client. Then add a thin role like `ansible/roles/telegram_proxy`.

**Support another Linux distribution.** The apps do not care. In `ansible/roles`, the package
names, the Docker repository, AppArmor and UFW are specific to Ubuntu.

## Check your work

```bash
(cd apps/llm-proxy && uv run pytest)
(cd apps/git-proxy && uv run pytest)
(cd apps/telegram-proxy && uv run pytest)
(cd ansible && uv run --project ../apps/llm-proxy pytest tests)
(cd ansible && ansible-playbook -i inventory.example.ini playbook.yml --syntax-check)
```

Run the tests of every part you changed, and say what you could not verify. The tests never
call a real service. After changing dependencies, update both lock files
([CONTRIBUTING.md](CONTRIBUTING.md)).
