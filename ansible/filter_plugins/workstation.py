"""Filters shared by the roles. Ansible loads this file by itself (ansible.cfg).

Standard library only, so the tests can import it without Ansible.
"""
import base64
import binascii
import hashlib
import re

# Agent setting -> (proxy, file with the agent's local token, prefix of that token).
# Telegram libraries insist on a token that looks like "<number>:<secret>".
ACCESS = {
    "llm": ("llm-proxy", "LLM_PROXY_TOKEN", ""),
    "git": ("git-proxy", "GIT_PROXY_TOKEN", ""),
    "telegram": ("telegram-proxy", "TELEGRAM_PROXY_TOKEN", "1:"),
}
PROXIES = [proxy for proxy, _, _ in ACCESS.values()]
GIT_RIGHTS = ("push", "api", "api_create", "api_write", "api_auto_merge", "api_projects")
GITLAB_SECRETS = ("token", "api_token", "api_create_token", "api_write_token", "auto_merge_token")
GITHUB_SECRETS = ("key", "api_token", "api_create_token", "api_write_token")
CLIENT_PREFIX = "client-"  # store files with the agents' local tokens
# telegram-proxy lets only one client per bot use these; without "methods" its defaults include getUpdates.
RECEIVE_UPDATES = {"getupdates", "setwebhook", "deletewebhook"}
# Refused by telegram-proxy in any case (its NEVER_ALLOWED; a test compares the two).
NEVER_ALLOWED = {
    "logout", "close", "banchatmember", "unbanchatmember", "kickchatmember", "restrictchatmember", "promotechatmember",
    "setchatadministratorcustomtitle", "banchatsenderchat", "unbanchatsenderchat", "setchatpermissions",
    "approvechatjoinrequest", "declinechatjoinrequest", "setchatmenubutton"}
NEVER_ALLOWED_PREFIXES = ("setmy", "deletemy")
# Only with chats "*" (its UNCHECKED_RECIPIENT; the same test compares them).
UNCHECKED_RECIPIENT = {
    "sendgift", "giftpremiumsubscription", "transfergift", "answerinlinequery", "answerwebappquery",
    "answerguestquery", "savepreparedinlinemessage", "poststory", "repoststory",
    "editstory", "deletestory", "deletebusinessmessages", "verifyuser", "removeuserverification",
    "refundstarpayment", "edituserstarsubscription", "setuseremojistatus"}

_AGENT = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
_SECRET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class SettingsError(ValueError):
    """A mistake in the settings. The message is for the person who runs the playbook."""


def _mapping(value, where):
    if not isinstance(value, dict):
        raise SettingsError(f"{where} must be a mapping ({{}} for an empty one)")
    return value


def _names(value, where):
    if not isinstance(value, (list, tuple)) or not all(isinstance(x, str) for x in value):
        raise SettingsError(f"{where} must be a list of names")
    return list(value)


def _known_keys(value, allowed, where):
    unknown = sorted(str(k) for k in value if k not in allowed)
    if unknown:
        raise SettingsError(f"{where}: unknown setting {', '.join(unknown)} (known: {', '.join(allowed)})")


def _agent(name, spec):
    if not isinstance(name, str) or not _AGENT.fullmatch(name):
        raise SettingsError(f"agent {name!r}: use lower-case letters, digits and '-', at most 41 characters")
    if name in PROXIES:
        # Both would use the same directory below grants/.
        raise SettingsError(f"agent {name!r}: this is the name of a proxy, choose another one")
    _mapping(spec, f"agent {name}")
    _known_keys(spec, ("account", *ACCESS), f"agent {name}")
    if not isinstance(spec.get("account"), str) or not spec["account"]:
        raise SettingsError(f"agent {name}: account is missing (the Linux account it runs as)")
    if not _ACCOUNT.fullmatch(spec["account"]):
        raise SettingsError(f"agent {name}: {spec['account']!r} is not a Linux account name")
    for kind in ACCESS:
        if kind in spec:
            _mapping(spec[kind], f"agent {name}: {kind}")
    return spec


def _agents_with(kind, agents, hashes):
    """(name, that part of the agent's settings, hash of its token) for every agent that has it."""
    proxy = ACCESS[kind][0]
    for name, spec in _mapping(agents, "agents").items():
        if kind not in _agent(name, spec):
            continue
        digest = ((hashes or {}).get(name) or {}).get(proxy)
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise SettingsError(f"agent {name}: no token hash for {proxy} (run the vault role first)")
        yield name, spec[kind], digest


def secret_name(name):
    """The name if it is safe as a file name in the store; an error otherwise."""
    if not isinstance(name, str) or not _SECRET.fullmatch(name):
        # Not repeated here: a value pasted by mistake must not end up in the output.
        raise SettingsError("a secret name has characters other than letters, digits, '_' and '-', "
                            "or more than 64 of them")
    if name.startswith(CLIENT_PREFIX):
        raise SettingsError(f"secret {name}: names starting with {CLIENT_PREFIX!r} are reserved for local tokens")
    return name


# --- Vault ---------------------------------------------------------------------------


def client_tokens(agents, proxies):
    """One entry per agent and proxy it may use: where its local token is kept and granted."""
    out = []
    for name, spec in _mapping(agents, "agents").items():
        _agent(name, spec)
        for kind, (proxy, dest, _) in ACCESS.items():
            if kind in spec and proxy in proxies:
                out.append({"agent": name, "proxy": proxy, "account": spec["account"],
                            # With the account: moving an agent to another one makes a new token,
                            # because the old account may have kept the old one.
                            "src": f"{CLIENT_PREFIX}{name}.{proxy}.{spec['account']}", "dest": dest})
    return out


def client_token_prefix(proxy):
    """What a local token for this proxy starts with."""
    return {p: prefix for p, _, prefix in ACCESS.values()}[proxy]


def vault_grant_list(agents, vault_secrets, proxies):
    """Every file below grants/: which secret (src) goes to whom (service, owner) under which name (dest)."""
    out = []
    for proxy, names in _mapping(vault_secrets, "vault_secrets").items():
        if proxy not in proxies:
            raise SettingsError(f"vault_secrets: {proxy!r} is not in proxies ({', '.join(proxies) or 'empty'})")
        for name in dict.fromkeys(_names(names, f"vault_secrets: {proxy}")):
            out.append({"service": proxy, "owner": proxy, "src": secret_name(name), "dest": name})
    for t in client_tokens(agents, proxies):
        out.append({"service": t["agent"], "owner": t["account"], "src": t["src"], "dest": t["dest"]})
    return out


def vault_grant_dirs(grants):
    """The directories below grants/, once each."""
    return [{"service": s, "owner": o} for s, o in {g["service"]: g["owner"] for g in grants}.items()]


def vault_grant_paths(grants, grants_dir):
    """Every path that may exist below grants/. Anything else is removed."""
    dirs = [f"{grants_dir}/{d['service']}" for d in vault_grant_dirs(grants)]
    return dirs + [f"{grants_dir}/{g['service']}/{g['dest']}" for g in grants]


def client_hashes(stats, check_mode=False):
    """Results of a stat loop over client_tokens -> {agent: {proxy: sha256 of its token}}."""
    out = {}
    for result in stats:
        agent, proxy = result["item"]["agent"], result["item"]["proxy"]
        digest = result["stat"].get("checksum")
        if not digest:
            if not check_mode:
                raise SettingsError(f"agent {agent}: its local token for {proxy} is not in the store")
            # A first --check has generated nothing yet. Never written to a real config.
            digest = hashlib.sha256(f"check mode {agent} {proxy}".encode()).hexdigest()
        out.setdefault(agent, {})[proxy] = digest
    return out


# --- Output of vault_export_command -----------------------------------------------------


def _entries(text, generated):
    seen = set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        # Messages name the line, not its content: the content is a secret.
        name, tab, encoded = line.partition("\t")
        if not tab:
            raise SettingsError(f"line {number} of the export is not NAME<TAB>base64")
        try:
            secret_name(name)
        except SettingsError as e:
            raise SettingsError(f"line {number} of the export: {e}") from None
        try:
            value = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise SettingsError(f"{name}: the exported value is not base64") from None
        if not value.strip():
            raise SettingsError(f"{name}: the exported value is empty")
        if name in seen:
            raise SettingsError(f"{name}: exported twice")
        if generated and name == generated:
            raise SettingsError(f"{name}: this key is generated on the workstation (vault_github_ssh_key); "
                                f"take it off the export list")
        seen.add(name)
        yield {"name": name, "value": encoded}
    if not seen:
        raise SettingsError("the export command printed no secrets")


def export_entries(text, vault_secrets):
    """The exported secrets that some proxy uses. Holds values: only for tasks with no_log."""
    declared = {n for names in (vault_secrets or {}).values() for n in names}
    return [e for e in _entries(text, "") if e["name"] in declared]


def export_names(text):
    """The names only."""
    return [e["name"] for e in _entries(text, "")]


def export_problem(text, generated=""):
    """What is wrong with the export ("" = nothing), without any value in the message."""
    try:
        list(_entries(text, generated))
    except SettingsError as e:
        return str(e)
    return ""


# --- Configs of the proxies ----------------------------------------------------------------


def llm_proxy_config(upstreams, agents, hashes, socket, keys_dir):
    if not upstreams:
        raise SettingsError("llm_proxy_upstreams is empty: add an upstream or remove llm-proxy from proxies")
    known = [u.get("name") for u in upstreams]
    for up in upstreams:
        empty = [k for k in ("routes", "models", "aliases", "pin_models") if k in up and not up[k]]
        if empty:
            raise SettingsError(f"llm_proxy_upstreams: {up.get('name')}: {empty[0]} is empty; list what is allowed, "
                                f"or leave {empty[0]} out")
        if not isinstance(up.get("server_tools", False), bool):
            raise SettingsError(f"llm_proxy_upstreams: {up.get('name')}: server_tools must be true or false")
    clients = {}
    for name, llm, digest in _agents_with("llm", agents, hashes):
        where = f"agent {name}: llm"
        _known_keys(llm, ("upstreams", "service_tiers"), where)
        wanted = _names(llm.get("upstreams", []), f"{where}.upstreams")
        unknown = [u for u in wanted if u not in known]
        if unknown:
            raise SettingsError(f"{where}: {', '.join(unknown)} not in llm_proxy_upstreams")
        clients[name] = {"token_sha256": digest, "upstreams": wanted}
        if "service_tiers" in llm:
            clients[name]["service_tiers"] = _names(llm["service_tiers"], f"{where}.service_tiers")
    # "clients" stays even when empty: without the key llm-proxy asks nobody for a token.
    return {"socket": socket, "keys_dir": keys_dir, "upstreams": list(upstreams), "clients": clients}


def git_proxy_config(gitlab, github, agents, hashes, http_port, ssh_port, socket_dir, keys_dir):
    clients = {}
    for name, git, digest in _agents_with("git", agents, hashes):
        where = f"agent {name}: git"
        _known_keys(git, GIT_RIGHTS, where)
        for right, value in git.items():
            if not isinstance(value, bool):
                # The text "false" would count as true in git-proxy.
                raise SettingsError(f"{where}.{right} must be true or false")
        needs_api = [r for r in GIT_RIGHTS if r.startswith("api_") and git.get(r)]
        if needs_api and not git.get("api"):
            raise SettingsError(f"{where}: {', '.join(needs_api)} needs api: true")
        if digest in clients:
            raise SettingsError(f"{where}: the same token as agent {clients[digest]['name']}")
        clients[digest] = {"name": name, **{r: git.get(r, False) for r in GIT_RIGHTS}}
    config = {
        "http": {"tcp": f"127.0.0.1:{int(http_port)}", "unix": f"{socket_dir}/http.sock"},
        "ssh": {"tcp": f"127.0.0.1:{int(ssh_port)}", "unix": f"{socket_dir}/ssh.sock"},
        "keys_dir": keys_dir,
        "clients": clients,
    }
    if gitlab:
        config["gitlab"] = dict(gitlab)
    if github:
        config["github"] = dict(github)
    return config


def telegram_proxy_config(bots, agents, hashes, socket_dir, keys_dir):
    if not bots:
        raise SettingsError("telegram_proxy_bots is empty: add a bot or remove telegram-proxy from proxies")
    clients, receives = {}, {}
    for name, telegram, digest in _agents_with("telegram", agents, hashes):
        where = f"agent {name}: telegram"
        _known_keys(telegram, ("bots",), where)
        grants = _mapping(telegram.get("bots", {}), f"{where}.bots")
        if not grants:
            raise SettingsError(f"{where}: name at least one bot, or remove telegram")
        for bot, grant in grants.items():
            if bot not in bots:
                raise SettingsError(f"{where}: {bot} not in telegram_proxy_bots")
            _known_keys(_mapping(grant, f"{where}: {bot}"), ("methods", "chats"), f"{where}: {bot}")
            if "chats" not in grant:
                raise SettingsError(f"{where}: {bot}: chats is required ([] for none, \"*\" for all)")
            methods = grant.get("methods")
            if methods is not None:
                methods = {m.lower() for m in _names(methods, f"{where}: {bot}: methods")}
                bad = sorted(m for m in methods if m in NEVER_ALLOWED or m.startswith(NEVER_ALLOWED_PREFIXES)
                             or not re.fullmatch("[a-z]{1,64}", m))
                if bad:
                    raise SettingsError(f"{where}: {bot}: telegram-proxy never allows {', '.join(bad)}")
                unlimited = sorted(methods & UNCHECKED_RECIPIENT)
                if unlimited and grant["chats"] != "*":
                    raise SettingsError(f"{where}: {bot}: a list of chats cannot limit {', '.join(unlimited)}; "
                                        f"remove the method or set chats to \"*\"")
            if methods is None or RECEIVE_UPDATES & methods:
                secret = bots[bot]           # two names for one token are still one bot
                if secret in receives:
                    raise SettingsError(f"agents {receives[secret]} and {name} both receive the updates of bot {bot}, but "
                                        f"Telegram gives them to one only: list the methods of one agent without getUpdates")
                receives[secret] = name
        clients[name] = {"token_sha256": digest, "socket": f"{socket_dir}/{name}/bot-api.sock",
                         "bots": {bot: dict(grant) for bot, grant in grants.items()}}
    if not clients:
        raise SettingsError("no agent has telegram: give it to one or remove telegram-proxy from proxies")
    return {"bots_dir": keys_dir, "bots": dict(bots), "clients": clients}


# --- Check of all settings, before anything is changed ----------------------------------------


def settings_problems(agents, agent_accounts, proxies, vault_secrets, github_ssh_key="", llm_upstreams=(),
                      gitlab=None, github=None, telegram_bots=None):
    """Everything wrong with the settings, as a list of messages. Empty = fine."""
    problems = []

    def attempt(build, *args):
        try:
            return build(*args)
        except SettingsError as e:
            if str(e) not in problems:
                problems.append(str(e))
            return None

    for proxy in proxies:
        if proxy not in PROXIES:
            problems.append(f"proxies: unknown {proxy!r} (known: {', '.join(PROXIES)})")
    if github_ssh_key:
        attempt(secret_name, github_ssh_key)
    attempt(vault_grant_list, {}, vault_secrets, proxies)
    tokens = attempt(client_tokens, agents, PROXIES)
    if tokens is None or problems:
        return problems  # the checks below need well-formed settings

    accounts = [a.get("name") for a in agent_accounts or []]
    for name, spec in agents.items():
        if spec["account"] not in accounts:
            problems.append(f"agent {name}: account {spec['account']!r} is not in agent_accounts")
        elif spec["account"] in PROXIES:
            problems.append(f"agent {name}: account {spec['account']!r} belongs to a proxy and can read its secrets")

    hashes = client_hashes([{"item": t, "stat": {}} for t in tokens], check_mode=True)
    used = {}
    if "llm-proxy" in proxies:
        attempt(llm_proxy_config, llm_upstreams, agents, hashes, "", "")
        used["llm-proxy"] = [u.get("key") for u in llm_upstreams or []]
    if "git-proxy" in proxies:
        if not gitlab and not github:
            problems.append("git_proxy_gitlab and git_proxy_github are both empty: fill in one or remove "
                            "git-proxy from proxies")
        attempt(git_proxy_config, gitlab, github, agents, hashes, 0, 0, "", "")
        used["git-proxy"] = ([(gitlab or {}).get(k) for k in GITLAB_SECRETS]
                             + [(github or {}).get(k) for k in GITHUB_SECRETS])
    if "telegram-proxy" in proxies:
        attempt(telegram_proxy_config, telegram_bots, agents, hashes, "", "")
        used["telegram-proxy"] = list((telegram_bots or {}).values())
    for proxy, names in used.items():
        for name in dict.fromkeys(n for n in names if n and n not in vault_secrets.get(proxy, [])):
            problems.append(f"{proxy} uses {name}, but vault_secrets does not list it for {proxy}")
    return problems


# --- The agent stack ------------------------------------------------------------------------


CHAT = "chat/completions"


def _chat_route(upstream):
    """The route for chat, such as v1/chat/completions; "" if every route is allowed, None if it is missing."""
    routes = upstream.get("routes") or []
    return next((r for r in routes if r == CHAT or r.endswith("/" + CHAT)), "" if "*" in routes else None)


def opencode_config(models, upstreams, upstream, fetch_mcp):
    """OpenCode's settings: the models of one llm-proxy upstream and the MCP server."""
    spec = next(u for u in upstreams if u["name"] == upstream)
    base = spec["prefix"] + "/" + (_chat_route(spec) or CHAT)[:-len(CHAT)]
    config = {
        "$schema": "https://opencode.ai/config.json",
        # Images are pinned; the playbook updates them.
        "update": "disable",
        "share": "disabled",
        "model": f"workstation/{models[0]}",
        "providers": {
            # A name of its own: one from OpenCode's catalog would add that provider's whole list.
            "workstation": {
                "name": f"{upstream} (llm-proxy)",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://127.0.0.1:8090{base.rstrip('/')}",
                             "apiKey": "{file:/run/secrets/LLM_PROXY_TOKEN}"},
                "models": {model: {} for model in models},
            }},
        # Nothing but llm-proxy: OpenCode also knows other providers, some of them free.
        "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                     {"action": "provider.use", "resource": "workstation", "effect": "allow"}],
    }
    if fetch_mcp:
        # Without "codemode" the model calls the tool directly instead of writing JavaScript for it.
        config["mcp"] = {"servers": {"fetch": {"type": "remote", "url": "http://mcp-fetch:8000/mcp",
                                               "oauth": False, "codemode": False}}}
        # One tool for reading pages, so the model does not have to choose.
        config["permissions"] = [{"action": "webfetch", "resource": "*", "effect": "deny"}]
        config["websearch"] = False
    return config


def file_sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def stack_file(name, source):
    return {"src": f"{source}/{name}", "dest": name}


def agent_stack_problems(agent, agents, agent_accounts, proxies, upstreams, upstream, models):
    """Everything wrong with the agent_stack_* settings. Run settings_problems first."""
    spec = (agents or {}).get(agent)
    if spec is None:
        return [f"agent_stack_agent: {agent!r} is not in agents"]
    problems = []
    if not any(a["name"] == spec["account"] and a.get("docker") for a in agent_accounts):
        problems.append(f"agent_stack_agent: the account {spec['account']!r} needs docker: true in agent_accounts")
    allowed = (spec.get("llm") or {}).get("upstreams") or []
    if "llm-proxy" not in proxies or upstream not in allowed or upstream not in [u["name"] for u in upstreams]:
        problems.append(f"agent_stack_upstream: {agent} may not use {upstream!r} (llm.upstreams: "
                        f"{', '.join(allowed) or 'none'})")
    elif next(_chat_route(u) for u in upstreams if u["name"] == upstream) is None:
        problems.append(f"agent_stack_upstream: OpenCode needs a route of {upstream} that ends with {CHAT}")
    if not isinstance(models, list) or not models or not all(isinstance(m, str) and m.strip() for m in models):
        problems.append("agent_stack_models: list at least one model, as the upstream calls it")
    return problems


def antigravity_problems(account, agents, agent_accounts, stack_account, url, sha256):
    """Everything wrong with the antigravity_* settings."""
    problems = []
    if account not in [a["name"] for a in agent_accounts]:
        problems.append(f"antigravity_account: {account!r} is not in agent_accounts")
    if account == stack_account or len([n for n, s in agents.items() if s["account"] == account]) > 1:
        problems.append(f"antigravity_account: {account!r} is used by another agent, which could read the Google session")
    if not re.fullmatch(r"https://\S+", str(url)):
        problems.append("antigravity_url: the https address of the Linux archive (tar.gz)")
    if not _SHA256.fullmatch(str(sha256)):
        problems.append("antigravity_sha256: the SHA-256 of that archive, 64 characters")
    return problems


class FilterModule:
    def filters(self):
        return {f.__name__: f for f in (
            client_tokens, client_token_prefix, vault_grant_list, vault_grant_dirs, vault_grant_paths, client_hashes,
            export_entries, export_names, export_problem,
            llm_proxy_config, git_proxy_config, telegram_proxy_config, settings_problems,
            opencode_config, file_sha256, stack_file, agent_stack_problems, antigravity_problems)}
