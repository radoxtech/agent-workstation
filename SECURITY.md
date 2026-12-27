# Security

## Reporting a vulnerability

Please do not open a public issue. Use **Report a vulnerability** in this repository's
*Security* tab on GitHub.

## What the proxies protect

They keep real credentials away from agents and limit what an agent can do with them. This
holds only if:

- each proxy runs as its own account, and only that account can read its key files;
- agents cannot become that account or root, and have no access to a rootful Docker socket;
- each agent has its own client token and can reach only its own sockets.

The [Ansible playbook](ansible/README.md) sets this up. [docs/isolation.md](docs/isolation.md)
explains the optional network isolation and its limits.

## What they do not protect against

- **An agent misusing what it is allowed to do.** It can still spend money on an allowed
  model, push bad code to an allowed repository or post nonsense in an allowed chat.
- **Data leaving through an allowed channel,** such as a prompt or a push.
- **Someone with root on the machine.**

Set spending limits at the provider, protect your main branches and use tokens with the
smallest scope that works.
