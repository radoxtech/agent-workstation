# git-proxy

git for AI agents without giving them a credential. Agents run plain `git`; the proxy checks
the repository and the client's rights, then adds the real token or SSH key.

| | GitLab | GitHub |
|---|---|---|
| fetch and push | over HTTP, for the listed groups | over an SSH relay, for the listed repositories |
| read CI, merge or pull requests, commits | for clients with `api` | for clients with `api` |
| open merge or pull requests | for clients with `api_create` | for clients with `api_create` |
| merge, approve, retry CI | for clients with `api_write`, only where you list it | the same |

## Quick start

1. Create a local token for your agent. The proxy stores only the hash:

   ```bash
   TOKEN=$(openssl rand -hex 32)
   printf %s "$TOKEN" | openssl dgst -sha256
   ```

2. Copy [`examples/config.json`](examples/config.json) and use the hash as the key of your
   client. Remove the `gitlab` or `github` part if you do not need it. Tokens and the SSH key
   are files in `keys_dir`, readable only by the proxy's account. For GitHub, `known_hosts`
   must contain [GitHub's host key](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints).

3. Start it:

   ```bash
   GIT_PROXY_CONFIG=./config.json uv run git-proxy
   ```

4. Point the agent's git at it, in the agent's `~/.gitconfig`:

   ```ini
   [url "http://my-agent:<token>@127.0.0.1:8092/gitlab.com/"]
       insteadOf = https://gitlab.com/
       insteadOf = git@gitlab.com:
   [url "git@github.com:"]
       pushInsteadOf = https://github.com/
   [core]
       sshCommand = git-proxy-ssh
   ```

   `git-proxy-ssh` comes with this package and must be on the agent's `PATH`. It reads the
   token from `GIT_PROXY_TOKEN_FILE` (default `~/.config/git-proxy/token`) and the address
   from `GIT_PROXY_SSH_ADDR` (default `127.0.0.1:8093`).

**Bind it only to loopback or to Unix sockets.** The local token travels over plain HTTP.

## Configuration

JSON at `$GIT_PROXY_CONFIG` (default `/etc/git-proxy/config.json`):

```json
{
  "http": {"tcp": "127.0.0.1:8092", "unix": "/run/git-proxy/http.sock"},
  "ssh": {"tcp": "127.0.0.1:8093", "unix": "/run/git-proxy/ssh.sock"},
  "keys_dir": "/var/lib/agent-vault/grants/git-proxy",
  "gitlab": {
    "base_url": "https://gitlab.com",
    "groups": ["acme"],
    "token": "GITLAB_AGENT_TOKEN",
    "api_token": "GITLAB_READ_API_TOKEN",
    "api_create_token": "GITLAB_MR_CREATE_TOKEN"
  },
  "github": {
    "host": "github.com",
    "repos": ["example-org/webapp"],
    "key": "GITHUB_AGENT_SSH_KEY",
    "known_hosts": "/etc/ssh/ssh_known_hosts",
    "api_token": "GITHUB_READ_API_TOKEN",
    "api_create_token": "GITHUB_PR_CREATE_TOKEN"
  },
  "clients": {
    "0000000000000000000000000000000000000000000000000000000000000000": {
      "name": "my-agent",
      "push": true,
      "api": true,
      "api_create": true
    }
  }
}
```

### Client rights

| Right | Allows | Token used (key under `gitlab` and `github`) |
|---|---|---|
| `push` | push; without it, fetch only | `token` |
| `api` | read the API (required by all rights below) | `api_token` |
| `api_create` | open merge or pull requests, edit title and description, comment | `api_create_token` |
| `api_auto_merge` | GitLab only: set a checked auto-merge in `auto_merge_projects` | `auto_merge_token` |
| `api_write` | all merge-request or pull-request writes, CI retries and (GitLab) the checked auto-merge, within the lists below | `api_write_token`; auto-merge: `auto_merge_token` |
| `api_projects` | GitLab only: create private projects in `project_groups` | `api_write_token` |

Use a separate token for each, with the smallest scope and role that works. Without its
token, a request answers 503.

- **GitLab:** `api_token` needs only `read_api`, and `api_create_token` can belong to an
  account that is not allowed to merge.
- **GitHub:** use fine-grained personal access tokens limited to the listed repositories.
  `api_token` needs read access to Actions, Commit statuses, Contents, Deployments, Issues
  and Pull requests. `api_create_token` needs only Pull requests (write). `api_write_token`
  also needs Contents (write) to merge and Actions (write) to re-run CI. Check runs do not
  accept these tokens in private repositories; read Actions runs and jobs instead.

### Where writes are allowed

**Missing or empty means nowhere.** Under `gitlab`:

| Key | Entries | Controls |
|---|---|---|
| `merge_groups` | path prefixes ending in `/`, e.g. `"acme/sandbox/"` | merge, rebase, approve |
| `retry_groups` | path prefixes ending in `/` | retrying a CI job or pipeline |
| `auto_merge_projects` | exact paths, e.g. `"acme/webapp"` | checked auto-merge |
| `project_groups` | `{"id": 1234567, "path": "acme/sandbox"}` | creating projects |

Under `github`, with entries taken from `repos`:

| Key | Controls |
|---|---|
| `merge_repos` | merging, approving, updating the branch |
| `retry_repos` | re-running a CI run or job |

## What passes on the GitLab API

**Reading** (`api`): GET and HEAD for the project, pipelines, jobs, traces, artifacts, merge
requests, commits, branches, labels and deployments, plus `/version` and `/user` for `glab`.
Never variables, settings, members, hooks, deploy keys or access tokens. No GraphQL. Artifact
downloads are followed without the token, only to `api_redirect_hosts`.

**Opening merge requests** (`api_create`): any other field, such as `state_event`, is refused.
So is text with a line that starts with `/`: GitLab could run it as a quick action
(`/approve`, `/merge`) in the name of the token's account.

**All merge-request writes** (`api_write`): create, update, comment, unapprove; merge, rebase
and approve only in `merge_groups`. No writes to branches, files or settings.

**CI retries** (`api_write`): only in `retry_groups`. A retry runs the same commit again. New
pipelines, `play`, `cancel`, schedules and triggers are refused.

**Creating projects** (`api_projects`): private ones only, in `project_groups`, with a name,
path and description. Deleting, transferring and changing settings are refused.

### Checked auto-merge

The client asks GitLab to merge when the pipeline succeeds. The proxy first reads the merge
request itself and refuses it unless all of these hold:

- the project requires a successful pipeline and uses the default CI config path;
- the merge request is open, not a draft, has no conflicts, targets `main` and comes from the
  same project;
- its change list is complete and touches no protected path.

It then sends the commit it checked (`sha`), so GitLab drops the merge if someone pushes
afterwards.

Protected paths are those that could weaken the checks: CI config (`.gitlab-ci.yml`, `ci/`,
`.gitlab/`), secret-scan config, `AGENTS.md`, `CLAUDE.md`, `.claude/`, `CODEOWNERS`,
`docs/adr/`, `docker/`, compose files, and any path containing `secret`, `token`,
`credential`, `allowlist` or `profiles`. Add your own prefixes:

```json
"auto_merge_protected_paths": ["src/gateway/", "deploy/"]
```

## What passes on the GitHub API

The proxy serves it under `/api/v3`:

```bash
curl -H "Authorization: Bearer $TOKEN" \
     http://127.0.0.1:8092/api/v3/repos/example-org/webapp/actions/runs

curl -H "Authorization: Bearer $TOKEN" \
     http://127.0.0.1:8092/api/v3/repos/example-org/webapp/pulls \
     -d '{"title": "Fix login", "head": "fix/login", "base": "main", "body": "Closes a bug."}'
```

**The `gh` command does not work through the proxy:** much of it, including `gh pr create`,
uses GraphQL, which is refused because one endpoint would open everything the token can do.

**Reading** (`api`): GET and HEAD for the repository, pull requests, comments, commits,
branches, labels, deployments, checks and Actions (runs, jobs, logs, artifacts). Never
secrets, variables, settings, hooks, keys, environments or collaborators. Logs and artifacts
are followed without the token, only to GitHub's own storage. Add hosts with
`api_redirect_hosts`, for example for GitHub Enterprise Server.

**Opening pull requests** (`api_create`): from a branch of the same repository; change the
title and body, and comment. GitHub treats pull requests as issues, so comments on plain
issues pass too. Text with a line that starts with `/` is refused, because bots and workflows
may act on such commands.

**All pull-request writes** (`api_write`): also close, reopen, change the base branch and
review; merge and approve only in `merge_repos`; re-run CI only in `retry_repos`. No writes to
branches, files or settings, and no workflow dispatch.

A write must be a JSON object with known fields only. For GitHub Enterprise Server set
`host`; the API address follows from it, or set `api_base`.

## Push events (optional)

With `events_dir`, each successful push writes a small JSON file (host, repository, client,
time), so that another service can update other clones. With `clone_events: true`, a fresh
clone by a client that may push does the same. The proxy never touches the clones.

## Metrics

Off by default. With `metrics_file` set (a path, e.g.
`/var/lib/prometheus/node-exporter/git-proxy.prom`) a daemon thread writes a Prometheus
text file (format 0.0.4) for node_exporter's textfile collector every `metrics_interval`
seconds (default 30, minimum 5) and once at shutdown: temp file `.<name>.<pid>.tmp` in the
same directory, mode 0644, fsync, `os.replace`. No port, no socket. A failed write logs one
rate-limited warning and never affects the proxy. Counters live in memory and reset on restart.

* `git_proxy_build_info{version}`, `git_proxy_start_time_seconds`,
  `git_proxy_metrics_written_timestamp_seconds`
* `git_proxy_requests_total{client,kind,status}`: kind is `git_fetch`, `git_push`,
  `git_clone` (only with `clone_events`: a fresh clone seen by the sniffer), `ssh_fetch`,
  `ssh_push`, `api_read`, `api_write`, `api_create`, `api_retry` or `other`. `status` is the
  HTTP code; for the SSH relay it is `ok` (ssh exited 0), `refused` (the relay said no) or
  `error`. No valid token: `client="unknown"`; a name not in the config: `other`.
* `git_proxy_request_duration_seconds{kind}` histogram (buckets 0.05 ... 120, +Inf)
* `git_proxy_upstream_errors_total{kind}`: GitLab/GitHub unreachable, timeouts, 5xx (SSH: exit 255)
* `git_proxy_refused_total{client,reason}`: 401/403 and SSH refusals; reason is one of
  `bad_token`, `fetch_only`, `group_not_allowed`, `method_not_allowed`, `api_not_allowed`,
  `path_not_allowed`, `merge_group`, `retry_group`, `body_invalid`, `field_not_allowed`,
  `quick_action`, `auto_merge`, `other`
* `git_proxy_push_events_total{client}`: successful pushes that wrote an event (`events_dir`)

Only aggregated numbers are exported: never tokens or their hashes, repository names or
paths, URLs, headers, bodies or commit messages. Label values come from bounded sets.

## Development

```bash
uv sync
uv run pytest
```
