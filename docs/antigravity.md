# Google Antigravity

An option for people who use [Antigravity](https://antigravity.google): the desktop app runs on the workstation all the
time, on a virtual display, and you open its window from your computer. It is **off by default**.

> [!IMPORTANT]
> This is weaker than [the agent in containers](agent.md). The app signs in to your **Google account** and keeps that
> session in its home, where the agent that runs in it can read it. It talks to Google directly, not through llm-proxy.
> It runs on the workstation itself, not in a container. Consider a Google account just for this.

What still holds: an account of its own without sudo, so it cannot read other agents' tokens, the vault or the
proxies' keys. With the [firewall](isolation.md) it cannot reach your home network either.

## Turn it on

1. Get the address of the Linux archive (`Antigravity.tar.gz`, x64 or ARM) from the
   [download page](https://antigravity.google/download).
2. Google publishes no checksum, so make your own. It pins the file that you have now:

   ```bash
   curl -fsSL "<address>" | shasum -a 256
   ```

3. In `settings.local.yml`:

   ```yaml
   agent_accounts:
     - {name: agent, docker: true}
     - {name: antigravity}
   antigravity_enabled: true
   antigravity_url: "<address>"
   antigravity_sha256: "<checksum>"
   ```

4. Run the playbook.

For git without a real credential, add an entry to `agents` with `account: antigravity` and `git`, and set up
`~/.gitconfig` as in [the Ansible README](../ansible/README.md#point-the-agent-at-the-proxies).

## Open its window and sign in

```bash
ssh -t -L 5900:/run/antigravity-view/vnc.sock me@workstation antigravity-view
```

Then open `vnc://127.0.0.1:5900` on your computer (on a Mac: Finder, *Go*, *Connect to Server*). The window needs no
password, but only your account on the workstation can open its socket, and no port is opened there. While the command
runs, programs on your own computer can also use port 5900. The view waits 2 minutes for you and ends when you disconnect, at the latest
after 30 minutes (`antigravity_view_timeout`, `antigravity_view_limit`). The app keeps running; run the command again
to come back.

Sign in once with Google in the browser that the app opens.

## Update and remove

Change the address and the checksum, and run the playbook. To remove it, set `antigravity_enabled: false` and run it
again. The account and its home stay, with the Google session in it. End the session in your Google account's security
settings. To delete the account too, remove it from `agent_accounts` and `agents`, run the playbook, and then on the
workstation:

```bash
sudo loginctl disable-linger antigravity
sudo loginctl terminate-user antigravity
sudo deluser --remove-home antigravity
```
