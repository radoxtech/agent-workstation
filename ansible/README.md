# Set up the workstation with Ansible

This playbook turns an Ubuntu machine into a home for AI agents: accounts without sudo, a vault
for the real credentials, and the three proxies as hardened services. You run it from your own
computer, the **controller**. The machine it changes is the **workstation**.

- [Requirements](#requirements)
- [First run](#first-run)
- [Check that an agent can use the proxies](#check-that-an-agent-can-use-the-proxies)
- [Point the agent at the proxies](#point-the-agent-at-the-proxies)
- [Everyday changes](#everyday-changes)
- [When something fails](#when-something-fails)

## Requirements

**Controller** (macOS or Linux):

- this repository;
- [Ansible](https://docs.ansible.com/ansible/latest/installation_guide/) with the collections in
  `requirements.yml`. The full `ansible` package has them; after installing only `ansible-core`,
  run `ansible-galaxy collection install -r requirements.yml`;
- [uv](https://docs.astral.sh/uv/), which builds the proxies here, so that the workstation needs
  neither uv nor this repository;
- an SSH key that logs in to the workstation.

**Workstation:**

- Ubuntu 24.04 or newer on x86_64 or arm64, with internet access;
- an SSH server and an admin account of yours with sudo. Agents get accounts of their own;
- no rootful Docker in use, if an agent should get Docker. The playbook stops if it finds one.

Log in once with `ssh me@192.0.2.10` and compare the host key. Ansible refuses unknown hosts.

## First run

Run every command in this directory, because Ansible reads `ansible.cfg` from it.

**1. Copy the two example files.** Git ignores the copies.

```bash
cd ansible
cp inventory.example.ini inventory.local.ini
cp settings.example.yml group_vars/workstation/settings.local.yml
```

**2. Edit them.** Put the address and your admin account in `inventory.local.ini`. In
`settings.local.yml`, say which agents exist and what each may use. Remove what you do not need:
to run only llm-proxy, set `proxies: [llm-proxy]` and delete the git and Telegram parts, also
under `vault_secrets`, and `vault_github_ssh_key`. All settings are in
[`defaults.yml`](group_vars/workstation/defaults.yml), and the formats are in the
[README of each app](../apps). The playbook covers the upstreams, repositories, bots and the agents'
rights. Telemetry, metrics, push events and the size and time limits of the apps are for running them
without this playbook.

Only **names** of secrets go into these files, never values.

**3. Put the real credentials in a wallet** on your computer, under the names you used in
`vault_secrets`. On a Mac with Touch ID, use the one in this repository. It needs `age` and
`age-plugin-se` (`brew install age age-plugin-se`):

```bash
sudo install -d -o "$(id -un)" -m 700 /opt/agent-wallet
../wallet/wallet.sh init
../wallet/wallet.sh set OPENROUTER_API_KEY      # asks for the value; repeat for every name
cp ../wallet/workstation-secrets.example.txt ../wallet/workstation-secrets.local.txt
```

Then edit `workstation-secrets.local.txt`: it lists the names that may leave the wallet. Leave out
the key named in `vault_github_ssh_key`, because the workstation makes that one itself. More about the
wallet, also what happens when you change a fingerprint, is in [its README](../wallet/README.md).

On Linux, [`pass-export.sh`](../wallet/pass-export.sh) does the same for
[pass](https://www.passwordstore.org). For that, add this to your settings:

```yaml
vault_export_command: ["{{ playbook_dir }}/../wallet/pass-export.sh"]
```

Any other command works too, if it prints one `NAME<TAB>base64(value)` line per secret.

**4. Preview.** `-K` asks for your sudo password on the workstation.

```bash
ansible-playbook playbook.yml -K --check --diff
```

On a new machine this preview is incomplete. Accounts, packages and services that do not exist yet
cannot be compared, so some steps are skipped, and a step that builds on an earlier one may fail.
`No package matching ... is available` only means that apt has not loaded its package lists yet.
Wrong settings are still reported. From the second run on, the preview shows real differences. It
builds the proxies on your computer, in `.build/` at the top of this repository, and changes nothing on the workstation.

**5. Run it, with the secrets.**

```bash
ansible-playbook playbook.yml -K -e vault_sync=true
```

`-e vault_sync=true` copies the secrets from your wallet. Without it, the ones already on the
workstation stay as they are, so you need it only after changing a secret.

**6. Add the GitHub key.** If you set `vault_github_ssh_key`, the run prints a public key. Add it
to the GitHub account that your agents push as, or as a deploy key of one repository.

The firewall, SSH hardening and Tailscale are off at first, because a mistake there can lock you
out. Read [docs/isolation.md](../docs/isolation.md) before you turn them on.

## Check that an agent can use the proxies

Each agent has one local token per proxy, in a file that only its account can read. The agent
connects through Unix sockets:

| Proxy | Token file in `/var/lib/agent-vault/grants/my-agent/` | Socket in `/var/lib/agent-workstation/sockets/` |
|---|---|---|
| llm-proxy | `LLM_PROXY_TOKEN` | `llm-proxy/llm-proxy.sock` |
| git-proxy | `GIT_PROXY_TOKEN` | `git-proxy/http.sock`, `git-proxy/ssh.sock` |
| telegram-proxy | `TELEGRAM_PROXY_TOKEN` | `telegram-proxy/my-agent/bot-api.sock` |

git-proxy also listens on `127.0.0.1`, ports 8092 (HTTP) and 8093 (SSH relay).

On the workstation, become the agent's account with `sudo -iu agent`. Then, with the names from
the example settings:

```bash
S=/var/lib/agent-workstation/sockets
G=/var/lib/agent-vault/grants/my-agent
auth() { printf 'Authorization: Bearer %s' "$(cat "$G/$1")"; }

# llm-proxy: the provider's model list
curl --unix-socket $S/llm-proxy/llm-proxy.sock -H @<(auth LLM_PROXY_TOKEN) \
     http://localhost/openrouter/api/v1/models

# git-proxy: the CI runs of an allowed repository, on GitLab and on GitHub
curl --unix-socket $S/git-proxy/http.sock -H @<(auth GIT_PROXY_TOKEN) \
     http://localhost/api/v4/projects/acme%2Fwebapp/pipelines
curl --unix-socket $S/git-proxy/http.sock -H @<(auth GIT_PROXY_TOKEN) \
     http://localhost/api/v3/repos/example-org/webapp/actions/runs

# telegram-proxy: who the bot is
curl --unix-socket $S/telegram-proxy/my-agent/bot-api.sock \
     "http://localhost/alerts/bot$(cat $G/TELEGRAM_PROXY_TOKEN)/getMe"
```

| Answer | Meaning |
|---|---|
| 200 | works |
| 401 that names the proxy or a client token | wrong local token |
| any other 401 | the provider refused the real credential: correct it in the wallet, then run with `-e vault_sync=true` |
| 403 | the settings do not allow this, or the provider does not |
| 404 from llm-proxy | no upstream has this path, or it is not in the upstream's `routes` |
| 503 | the real credential is missing: check the wallet and its export list, then run with `-e vault_sync=true` |
| `curl: (7)` | no access to the socket, or the service is not running |

It is just as important that the real credentials stay out of reach. As the agent's account, this
must say `Permission denied`:

```bash
ls /var/lib/agent-vault/store /var/lib/agent-vault/grants/llm-proxy
```

## Point the agent at the proxies

**LLM.** Give the agent the base URL `http://localhost/openrouter/api/v1`, the socket, and the
content of `LLM_PROXY_TOKEN` as its API key.

**git.** In the agent's `~/.gitconfig`. The token is read from its file each time, so nothing here
changes when you replace it:

```ini
[url "http://127.0.0.1:8092/gitlab.com/"]
    insteadOf = https://gitlab.com/
    insteadOf = git@gitlab.com:
[credential "http://127.0.0.1:8092"]
    helper = "!f() { echo username=my-agent; echo password=$(cat /var/lib/agent-vault/grants/my-agent/GIT_PROXY_TOKEN); }; f"
[url "git@github.com:"]
    insteadOf = https://github.com/
[core]
    sshCommand = env GIT_PROXY_TOKEN_FILE=/var/lib/agent-vault/grants/my-agent/GIT_PROXY_TOKEN git-proxy-ssh
```

**Telegram.** The Bot API server is `http://localhost/alerts` over the agent's socket, and the bot
token is the content of `TELEGRAM_PROXY_TOKEN`.

**In a container** of the agent's rootless Docker, mount only what it needs: the socket
directories, not the socket files, and the agent's own grant directory.

```bash
docker run --rm -it \
  -v /var/lib/agent-workstation/sockets/llm-proxy:/run/llm-proxy \
  -v /var/lib/agent-vault/grants/my-agent:/run/secrets:ro \
  my-agent-image
```

The files belong to the agent's account, which is `root` inside such a container. A process that
runs as another user there cannot read them.

## Everyday changes

For every change: edit `settings.local.yml`, then run `ansible-playbook playbook.yml -K`. Services
restart only when their code, settings or secrets changed.

A run does not undo everything that you switch off: the firewall, SSH hardening, Tailscale and an
account's Docker keep running. [Turning it off](../docs/isolation.md#turning-it-off) says how to stop them.

### Add an agent

Add an entry under `agents`. Give it an account of its own in `agent_accounts`: agents that share
an account can read each other's tokens.

```yaml
agent_accounts:
  - {name: agent, docker: true}
  - {name: reviewer, docker: false}

agents:
  my-agent:
    # as before
  reviewer:
    account: reviewer
    llm: {upstreams: [openrouter]}
```

### Remove an agent

Delete its entry under `agents` and run the playbook. Its tokens stop working, and it loses the
sockets and its grant directory. The Linux account and its files stay. To delete them too, remove
the account from `agent_accounts` and then, on the workstation:

```bash
sudo loginctl disable-linger reviewer
sudo loginctl terminate-user reviewer
sudo deluser --remove-home reviewer
```

### Replace a local token

Delete it from the store on the workstation. Its name is `client-<agent>.<proxy>.<account>`. The next run makes a new one and restarts the proxy:

```bash
sudo rm /var/lib/agent-vault/store/client-my-agent.llm-proxy.agent
```

Restart the agent afterwards if it reads its token only at the start.

### Replace a real credential

Change it in the wallet, then run the playbook with `-e vault_sync=true`. Revoke the old one at the
provider afterwards.

### Update

```bash
git pull
ansible-playbook playbook.yml -K --check --diff
ansible-playbook playbook.yml -K
```

Look at the changes in `apps/` and `ansible/` first: the playbook installs exactly what is in your
checkout. Ubuntu installs its own security updates (`base_unattended_upgrades`).

### Uninstall one proxy

Remove it from `proxies` and from `vault_secrets`, and run the playbook. This stops the service and
removes its settings, sockets and granted credentials. The code, the account and the real token in
the store stay. Delete them on the workstation if you like, here for telegram-proxy:

```bash
sudo rm -r /opt/telegram-proxy
sudo deluser telegram-proxy
sudo rm /var/lib/agent-vault/store/TELEGRAM_BOT_ALERTS    # the real token
```

For git-proxy also set `vault_github_ssh_key: ""`, delete that key on GitHub, and remove
`/usr/local/bin/git-proxy-ssh` and `/var/lib/git-proxy`.

## When something fails

- **A run stops halfway:** fix the cause and run it again. Finished steps are not repeated, and a
  proxy that still runs old code or settings is restarted.
- **A proxy does not answer:** the run shows the end of its log. More of it:
  `sudo journalctl -u llm-proxy`. The logs contain no tokens or prompts.
- **`Missing sudo password`:** you forgot `-K`.
- **`uv` is not found:** install it, or give its path with `-e proxy_service_uv=/path/to/uv`.
