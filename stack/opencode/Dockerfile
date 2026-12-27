# The agent. It holds no credentials: the APIs come through the proxies' sockets.
# Update: change the digest and the version here, then run the playbook.
FROM node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates curl git jq less procps python3 python3-venv ripgrep unzip \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g @opencode/cli@2.6.7 && npm cache clean --force

COPY --chmod=0755 uds-bridge.py /usr/local/bin/uds-bridge
COPY git-proxy-ssh.py /usr/local/lib/git-proxy-ssh.py

WORKDIR /workspace
# The container only keeps the bridges open. You start agents in it with agent-run.
CMD ["uds-bridge"]
