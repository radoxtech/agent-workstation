# Isolation

An agent can be talked into attacking the network it runs in. These layers limit what it can reach and who can
reach the workstation. Everything that could lock you out is **off by default**. Turn it on one step at a time, in
the order below.

## What each layer protects

| Layer | Setting | Protects | Does not protect |
|---|---|---|---|
| Accounts | always on | Agents have no sudo and a private home. Each proxy has its own account, so agents cannot read its keys. | Against a kernel or sudo vulnerability. |
| Tailscale | `tailscale_enabled` | You reach the workstation from anywhere without an open port on the router. | Nothing by itself: a new tailnet allows every device to reach every other one. |
| Tailnet policy | `playbook-tailscale-acl.yml` | Your devices reach only the listed ports of the workstation. The workstation reaches none of your devices. Tailscale enforces this outside the workstation, so it holds even if the workstation is taken over. | Traffic outside the tailnet. |
| SSH | `ssh_hardening_enabled` | Only keys, one admin account, only from known addresses. | Against a stolen key. |
| Firewall | `firewall_enabled` and `firewall_apply` | From outside your tailnet, nothing on the workstation is reachable except SSH from the addresses you list. Agents cannot open connections to your home or office network. | Connections from your tailnet, which only the tailnet policy limits. Egress to the internet, see [Known limits](#known-limits). |

## Before you start

- Have a way in that does not need the network: a screen and keyboard, or the console of your provider.
  Log in there once, with a password that works.
- Log in over SSH with a key: `ssh-copy-id me@192.0.2.10`, then `ssh me@192.0.2.10`.
- Keep one SSH session open in a second terminal while you change anything. Established connections survive both changes.
- Put your settings in `ansible/group_vars/workstation/settings.local.yml`.
- Run every step with `--check --diff` first. Check mode changes nothing.

All commands below run in `ansible/` on your computer. Add `-K` if sudo asks for a password.

## Turning it on

Without Tailscale, skip to step 3 and list your computer's address in `ssh_allowed_sources`.

### 1. Tailnet policy

The policy must define the tag before the workstation can use it.

```yaml
tailscale_tag: "tag:workstation"
tailscale_acl_owner: me@example.com        # your Tailscale login
tailscale_acl_protected: [100.64.0.10]     # your own devices, for the policy's tests
```

```bash
ansible-playbook playbook-tailscale-acl.yml
```

This only writes `.build/tailscale-policy.hujson` at the top of the repository (readable by you only). With an API access token in the environment
it also lets Tailscale check the policy and run its tests, downloads the policy in force and shows the difference:

```bash
read -rs TAILSCALE_API_KEY && export TAILSCALE_API_KEY    # paste the token; it is not shown
ansible-playbook playbook-tailscale-acl.yml
```

> [!WARNING]
> Applying replaces the **whole** policy of your tailnet, for all devices. Rules for other people, servers, exit nodes,
> subnet routes or Tailscale SSH are lost. Read every line that starts with `-` in the difference. If you need any of
> them, merge the two policies by hand in the Tailscale admin console instead.

```bash
ansible-playbook playbook-tailscale-acl.yml -e tailscale_acl_apply=true
unset TAILSCALE_API_KEY
```

The previous policy is saved as `.build/tailscale-policy.backup-<time>.hujson`. If somebody changes the policy between
the comparison and the upload, the upload is refused.

| Setting | Default | Meaning |
|---|---|---|
| `tailscale_acl_workstation_ports` | `[22]` | ports of the workstation that your devices may reach |
| `tailscale_acl_workstation_allow` | `[]` | what the workstation may reach, such as `100.64.0.10:8080` |
| `tailscale_acl_owner` | `""` | your login; empty lets every member of the tailnet reach the workstation's ports |
| `tailscale_acl_protected` | `[]` | your devices that the tests prove unreachable from the workstation, on the ports below |
| `tailscale_acl_protected_ports` | `[22, 80, 443, 445, 5900]` | the ports those tests try; the policy itself blocks all of them |

### 2. Tailscale

Create an auth key in the admin console: one-time, short-lived, with the tag `tag:workstation`. Set
`tailscale_enabled: true`, then:

```bash
read -rs TAILSCALE_AUTHKEY && export TAILSCALE_AUTHKEY
ansible-playbook playbook.yml
unset TAILSCALE_AUTHKEY
```

The run stops if the workstation is not connected **with its tag**. An untagged machine counts as one of your own
devices and could reach all of them.

Now set `ansible_host` in your inventory to the Tailscale address of the workstation and check that `ssh` to it works.
Skip this only if you list your computer's local address in `ssh_allowed_sources`.

### 3. SSH

```yaml
ssh_hardening_enabled: true
ssh_allowed_sources: [192.0.2.20]    # empty is fine with Tailscale
```

After this, only the account that Ansible logs in with can log in, only with a key, only from `ssh_allowed_sources`
and Tailscale. With `ansible_connection=local`, name the account in `ssh_admin_user`. Use a fixed address or a DHCP reservation, or a range such as `192.0.2.0/24`.

### 4. Firewall

Set `firewall_enabled: true`, and `firewall_ssh_port` if sshd does not listen on port 22. A normal run then only shows the rules, in order, and whether the loaded ones differ:

```bash
ansible-playbook playbook.yml
```

Check three things: your address is in an `allow in` rule, every DNS server you use on the local network is in an
`allow out` rule (`firewall_dns_servers`, by default the router), and nothing you still need is missing. Applying
**removes every other UFW rule** on the machine. Then:

```bash
ansible-playbook playbook.yml -e firewall_apply=true
```

Do not put `firewall_apply: true` in your settings file. Then a changed rule is always shown before it is loaded.

## Turning it off

Setting a layer to `false` only makes later runs skip it. What it did stays, so that a run never opens the
workstation by surprise. Set it to `false`, then run on the workstation:

| Layer | Command |
|---|---|
| Firewall | `sudo ufw disable` |
| SSH | `sudo rm /etc/ssh/sshd_config.d/00-agent-workstation.conf && sudo systemctl restart ssh` |
| Tailscale | `sudo tailscale logout`; the SSH and firewall settings must allow another way in first |
| Docker of an agent (`docker: false`); with the [agent in containers](agent.md) first run the playbook with `agent_stack_enabled: false` | `sudo systemctl --user -M agent@ disable --now docker` |

## What keeps you from locking yourself out

1. **A check before the change.** Both roles read the address your SSH connection comes from, as the workstation sees
   it, and stop if it would no longer be allowed. They also stop when nobody would be allowed. With
   `ansible_connection=local` there is no SSH connection, so the check of your address and the proof (3) are skipped.
2. **A rollback on the workstation.** Before the change, a systemd timer is set to 3 minutes. It switches UFW off, or
   restores the previous SSH settings. It needs no connection to your computer.
3. **A proof.** The run closes its connection and opens a new one. Only if that works is the timer cancelled.

If a run fails after the timer was set, wait 3 minutes. Until then a new run is refused, because the timer would undo
its changes too. After a rollback of the firewall it is **off**, also when it was on before, so apply it again soon.

A reboot within those 3 minutes cancels the timer and keeps the new settings.

## The order of the firewall rules

UFW uses the first rule that matches. The role therefore rebuilds all rules from one ordered list:

1. SSH from `ssh_allowed_sources`, and its answers; Tailscale, if enabled.
2. The exceptions for outgoing traffic: DNS servers, DHCP, Tailscale's own packets.
3. The blocked ranges, `firewall_egress_deny_cidrs`.

Everything else follows the default policy: incoming denied, outgoing allowed, forwarding denied. A rule added by hand
with `ufw allow out` lands below the blocked ranges and has no effect. The next run shows it as a difference.

Answers on established connections pass before all these rules. That is why you can connect from a blocked range, while
the workstation cannot connect to it. During a rebuild the firewall is off for a few seconds.

With Tailscale, connections from the workstation to other tailnet devices are blocked here as well, in case the tailnet
policy is missing or too wide. To use `tailscale_acl_workstation_allow`, also set `firewall_tailscale_egress: true`.

## Locked out

First wait 3 minutes, then try again, also from another allowed address. If it still fails, log in on the console:

| Problem | On the console |
|---|---|
| Firewall | `sudo ufw disable`. It stays off until you apply it again with `-e firewall_apply=true` |
| SSH refuses the login | `sudo rm /etc/ssh/sshd_config.d/00-agent-workstation.conf`, then `sudo systemctl restart ssh` |
| Tailscale is not connected | `sudo tailscale status`, then `sudo tailscale up --force-reauth --advertise-tags=tag:workstation` |
| Your computer's address changed | the firewall and SSH steps above, then correct `ssh_allowed_sources` and run the playbook again with `-e firewall_apply=true` |

If the tailnet policy is the problem, you do not need the workstation: paste the backup from `.build/` at the top of the repository into
[the policy editor](https://login.tailscale.com/admin/acls/file).

Useful to find the cause: `sudo ufw status verbose`, `sudo sshd -T | grep -i allowusers`, `sudo journalctl -u ssh -n 50`.

## Known limits

- **Egress to the internet stays open.** An agent can send anything it can read to any server. The proxies make sure
  that it cannot read your credentials; they do not keep other data in.
- **Global IPv6 addresses on your local network are not blocked.** The default list covers private IPv4, link-local and
  unique local IPv6 addresses. Many networks also give every device a global IPv6 address. Add your prefix, such as
  `2001:db8:1::/56`, to `firewall_egress_deny_cidrs`, or turn IPv6 off on that interface. The prefix can change.
- **The router's public address** can also lead back to your network or to the router's admin page.
- **DNS works as a channel out,** and DNS servers in `firewall_dns_servers` are reachable on port 53.
- **Tailscale accepts incoming traffic before UFW sees it.** For connections from the tailnet the tailnet policy is the
  only filter. `ssh_allowed_sources` does not limit them.
- **Packets from UDP port 41641 may go to the local network** when Tailscale is on. Tailscale uses this port itself,
  but while it is stopped another program could.
- **A rootful Docker daemon bypasses UFW** for published ports, and access to it equals root. Use the rootless Docker
  of this project.
- **Services on the workstation itself** stay reachable for its own agents over loopback. The firewall does not
  separate local accounts from each other.
- **Root on the workstation can switch off** the SSH settings and the firewall. Only the tailnet policy still holds.
- **Other devices** in your network are not protected from each other. For the strongest separation put the workstation
  into its own VLAN or guest network.
