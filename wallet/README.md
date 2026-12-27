# Wallet

Your real API keys and tokens live on your own computer, encrypted. Ansible copies the ones
you list to the workstation, where only root and the proxy that needs a secret can read it.
Agents never get them.

## Which one

| You have | Use |
|---|---|
| a Mac with Touch ID | `wallet.sh`: one encrypted file, every read needs your fingerprint |
| Linux, or a Mac without Touch ID | `pass-export.sh`: reads from the [pass](https://www.passwordstore.org) password manager |
| another password manager | [your own command](#your-own-command) |

## Set up: Mac

```bash
brew install age age-plugin-se
sudo install -d -o "$(id -un)" -m 700 /opt/agent-wallet
wallet/wallet.sh init
```

Add secrets. The value is asked for, so it does not end up in your shell history:

```bash
wallet/wallet.sh set OPENROUTER_API_KEY
wallet/wallet.sh list
```

`get NAME` prints a value and `delete NAME` removes it. The wallet can live in another
directory: set `AGENT_WALLET_DIR`.

**Keep a way to get your keys again.** The wallet cannot be restored on another Mac, and it
stops working when you add or remove a fingerprint. Then run `init` again and enter the
secrets anew.

## Set up: pass

Install and initialize `pass`, then add secrets below `agent-workstation/`:

```bash
pass insert agent-workstation/OPENROUTER_API_KEY
```

The first line of an entry is the secret; further lines are your notes. A key that starts with
`-----BEGIN` is taken whole. For another folder, set `AGENT_PASS_PREFIX`.

Select this variant in `ansible/group_vars/workstation/settings.local.yml`:

```yaml
vault_export_command: ["{{ playbook_dir }}/../wallet/pass-export.sh"]
```

Ansible has no terminal for a passphrase prompt. If yours is asked for in the terminal, unlock
the key first with `pass show agent-workstation/OPENROUTER_API_KEY > /dev/null`.

## Choose what may leave your computer

```bash
cp wallet/workstation-secrets.example.txt wallet/workstation-secrets.local.txt
```

Edit the copy: one name per line. Only these secrets are exported, and each must exist in your
wallet. Use the same names in `vault_secrets` in your Ansible settings; that decides which
proxy may read which secret.

The GitHub SSH key is not on the list. It is generated on the workstation, and the playbook
prints the public key for you to add to GitHub.

## Copy them to the workstation

```bash
cd ansible
ansible-playbook playbook.yml -e vault_sync=true
```

Add `--ask-become-pass` if your account needs a password for `sudo`. Without `vault_sync=true`
the playbook does not touch your wallet. Run the same command after you change a secret: the
proxies that use it restart by themselves.

To take a secret away from a proxy, remove its name from `vault_secrets` and run the playbook.
The master copy stays in `/var/lib/agent-vault/store`, readable only by root, until you delete
it there. If a secret may have leaked, revoke it at the provider first.

## Your own command

Any command works if it prints one line per secret, `NAME<TAB>base64(value)`, and nothing else
on stdout. It must exit with an error if something is missing. Never write a value to stderr:
Ansible shows stderr when the command fails.

```yaml
vault_export_command: [/path/to/my-export, --some-option]
```

## What this protects, and what not

It protects against:

- **a stolen copy of the wallet.** The key of `wallet.sh` never leaves the Mac's Secure
  Enclave; `pass` is as safe as your GPG key.
- **secrets in files, git or shell history.** Only names are in this repository's settings.
- **agents reading your keys on the workstation,** as long as they cannot become root.

It does not protect against:

- **malware on your own computer.** It can read a secret at the moment you unlock it.
- **root on the workstation.** The copies there are plain files; use disk encryption against
  theft of the machine.
- **a key that can do too much.** Create a separate key for the workstation, with the smallest
  scope and a spending limit.
