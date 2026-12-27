import base64
import copy
import hashlib
import json

import pytest
import workstation as w
from git_proxy.proxy import load_settings
from llm_proxy.app import load_clients, load_config
from telegram_proxy.config import NEVER_ALLOWED, NEVER_ALLOWED_PREFIXES, UNCHECKED_RECIPIENT
from telegram_proxy.config import load as load_telegram

PROXIES = ["llm-proxy", "git-proxy", "telegram-proxy"]
AGENTS = {
    "my-agent": {
        "account": "agent",
        "llm": {"upstreams": ["openrouter"], "service_tiers": ["default", "flex"]},
        "git": {"push": True, "api": True, "api_create": True},
        "telegram": {"bots": {"alerts": {"methods": ["getMe", "sendMessage"], "chats": [-1001234567890]}}},
    },
    "reader": {"account": "agent2", "git": {}},
}
ACCOUNTS = [{"name": "agent", "docker": True}, {"name": "agent2"}]
UPSTREAMS = [{"name": "openrouter", "prefix": "/openrouter/api/v1", "base_url": "https://openrouter.ai/api/v1",
              "key": "OPENROUTER_API_KEY", "pin_models": ["example/model"], "routes": ["chat/completions"]}]
GITLAB = {"base_url": "https://gitlab.com", "groups": ["acme"], "token": "GITLAB_AGENT_TOKEN"}
GITHUB = {"host": "github.com", "repos": ["example-org/webapp"], "key": "GITHUB_AGENT_SSH_KEY"}
BOTS = {"alerts": "TELEGRAM_BOT_ALERTS"}
SECRETS = {"llm-proxy": ["OPENROUTER_API_KEY"], "git-proxy": ["GITLAB_AGENT_TOKEN", "GITHUB_AGENT_SSH_KEY"],
           "telegram-proxy": ["TELEGRAM_BOT_ALERTS"]}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def token(agent, proxy):
    return f"{w.client_token_prefix(proxy)}{agent}-{proxy}"


def hashes(agents=AGENTS):
    return w.client_hashes([{"item": t, "stat": {"exists": True, "checksum": sha(token(t["agent"], t["proxy"]))}}
                            for t in w.client_tokens(agents, PROXIES)])


@pytest.fixture
def write(tmp_path):
    """Writes a config the way the role does and returns its path."""
    def _write(config):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(config))
        return str(path)
    return _write


def llm(agents=AGENTS, h=None, keys="/nonexistent"):
    return w.llm_proxy_config(UPSTREAMS, agents, hashes(agents) if h is None else h, "/s/llm.sock", str(keys))


def git(agents=AGENTS, h=None, keys="/nonexistent"):
    return w.git_proxy_config(GITLAB, GITHUB, agents, hashes(agents) if h is None else h, 8092, 8093, "/s/git", str(keys))


def telegram(agents=AGENTS, h=None, keys="/nonexistent"):
    return w.telegram_proxy_config(BOTS, agents, hashes(agents) if h is None else h, "/s/telegram", str(keys))


def problems(**changes):
    args = dict(agents=AGENTS, agent_accounts=ACCOUNTS, proxies=PROXIES, vault_secrets=SECRETS,
                github_ssh_key="GITHUB_AGENT_SSH_KEY", llm_upstreams=UPSTREAMS, gitlab=GITLAB, github=GITHUB,
                telegram_bots=BOTS)
    return w.settings_problems(**{**args, **changes})


# --- Configs, loaded by the real apps ---------------------------------------------------


def test_llm_proxy_loads_the_config(write, tmp_path):
    (tmp_path / "OPENROUTER_API_KEY").write_text("fake\n")
    path = write(llm(keys=tmp_path))
    socket, upstreams = load_config(path)
    clients = load_clients(path, [u.name for u in upstreams])
    assert socket == "/s/llm.sock" and upstreams[0].key == "fake"
    assert list(clients) == ["my-agent"]
    assert clients["my-agent"].token_sha256 == sha(token("my-agent", "llm-proxy"))
    assert clients["my-agent"].upstreams == ["openrouter"]
    assert clients["my-agent"].service_tiers == ["default", "flex"]


def test_git_proxy_loads_the_config(write, tmp_path):
    (tmp_path / "GITLAB_AGENT_TOKEN").write_text("fake")
    settings = load_settings(write(git(keys=tmp_path)))
    agent = settings.client(token("my-agent", "git-proxy"))
    assert (agent.name, agent.push, agent.api, agent.api_create, agent.api_write) == ("my-agent", True, True, True, False)
    reader = settings.client(token("reader", "git-proxy"))
    assert (reader.name, reader.push, reader.api) == ("reader", False, False)
    assert settings.client("something else") is None
    assert settings.gitlab_token == "fake" and settings.gitlab_groups == ["acme"]
    assert settings.http_tcp == "127.0.0.1:8092" and settings.ssh_unix == "/s/git/ssh.sock"


def test_telegram_proxy_loads_the_config(write, tmp_path):
    (tmp_path / "TELEGRAM_BOT_ALERTS").write_text("fake")
    settings = load_telegram(write(telegram(keys=tmp_path)))
    client = settings.clients["my-agent"]
    assert client.token_sha256 == sha(token("my-agent", "telegram-proxy"))
    assert client.socket == "/s/telegram/my-agent/bot-api.sock"
    assert client.grants["alerts"].allows_chat("-1001234567890") and not client.grants["alerts"].allows_chat("5")
    assert settings.bots == {"alerts": "fake"}


def test_the_example_settings_are_valid():
    yaml = pytest.importorskip("yaml")  # comes with Ansible, not with the apps
    root = w.__file__.rsplit("/", 2)[0]
    with open(f"{root}/group_vars/workstation/defaults.yml") as f:
        settings = yaml.safe_load(f)
    with open(f"{root}/settings.example.yml") as f:
        settings.update(yaml.safe_load(f))
    assert w.settings_problems(settings["agents"], settings["agent_accounts"], settings["proxies"],
                               settings["vault_secrets"], settings["vault_github_ssh_key"],
                               settings["llm_proxy_upstreams"], settings["git_proxy_gitlab"],
                               settings["git_proxy_github"], settings["telegram_proxy_bots"]) == []


# --- Removed agents -------------------------------------------------------------------------


def test_a_removed_agent_is_gone_everywhere(write):
    old, left = hashes(), {"reader": AGENTS["reader"]}
    settings = load_settings(write(git(left, old)))
    assert [c.name for c in settings.clients.values()] == ["reader"]
    assert settings.client(token("my-agent", "git-proxy")) is None
    assert {t["agent"] for t in w.client_tokens(left, PROXIES)} == {"reader"}
    paths = w.vault_grant_paths(w.vault_grant_list(left, SECRETS, PROXIES), "/g")
    assert "/g/reader/GIT_PROXY_TOKEN" in paths and not [p for p in paths if "my-agent" in p]


def test_without_agents_llm_proxy_still_asks_for_a_token(write):
    config = llm({})
    assert config["clients"] == {}
    assert load_clients(write(config), ["openrouter"]) == {}  # None would mean: no tokens needed


def test_without_telegram_agents_the_message_says_what_to_do():
    with pytest.raises(w.SettingsError, match="remove telegram-proxy from proxies"):
        telegram({"reader": AGENTS["reader"]})


# --- Tokens, grants, hashes --------------------------------------------------------------------


def test_client_tokens():
    assert w.client_tokens(AGENTS, ["git-proxy"]) == [
        {"agent": "my-agent", "proxy": "git-proxy", "account": "agent",
         "src": "client-my-agent.git-proxy.agent", "dest": "GIT_PROXY_TOKEN"},
        {"agent": "reader", "proxy": "git-proxy", "account": "agent2",
         "src": "client-reader.git-proxy.agent2", "dest": "GIT_PROXY_TOKEN"},
    ]
    assert w.client_token_prefix("telegram-proxy") == "1:"


def test_another_account_means_a_new_token():
    moved = {**AGENTS, "my-agent": {**AGENTS["my-agent"], "account": "agent2"}}
    before, after = ({t["src"] for t in w.client_tokens(a, PROXIES) if t["agent"] == "my-agent"} for a in (AGENTS, moved))
    assert len(before) == len(after) == 3 and not before & after


@pytest.mark.parametrize("first, second, fine", [
    ({}, {}, False), ({}, {"methods": ["GetUpdates"]}, False), ({}, {"methods": ["sendMessage"]}, True)])
def test_one_agent_receives_the_updates_of_a_bot(write, first, second, fine):
    agents = {n: {"account": "agent", "telegram": {"bots": {"alerts": {"chats": [1], **grant}}}}
              for n, grant in (("a1", first), ("b1", second))}
    found = problems(agents=agents)
    assert found == [] if fine else any("both receive the updates of bot alerts" in p for p in found)
    if fine:
        load_telegram(write(telegram(agents)))


def test_two_names_for_one_bot_are_one_bot():
    agents = {n: {"account": "agent", "telegram": {"bots": {b: {"chats": []}}}} for n, b in (("a1", "one"), ("b1", "two"))}
    changes = dict(agents=agents, telegram_bots={"one": "TELEGRAM_BOT_ALERTS", "two": "TELEGRAM_BOT_ALERTS"})
    assert any("both receive the updates" in p for p in problems(**changes))


def test_never_allowed_methods_are_those_of_the_app():
    assert (w.NEVER_ALLOWED, w.NEVER_ALLOWED_PREFIXES) == (NEVER_ALLOWED, NEVER_ALLOWED_PREFIXES)
    assert w.UNCHECKED_RECIPIENT == UNCHECKED_RECIPIENT


@pytest.mark.parametrize("extra", [{"routes": []}, {"models": []}, {"pin_models": []}, {"server_tools": "false"}])
def test_upstream_the_app_would_refuse_is_found_before_the_run(extra):
    with pytest.raises(w.SettingsError):
        w.llm_proxy_config([{"name": "a", **extra}], {}, {}, "", "")


def test_method_a_chat_list_cannot_limit_is_found_before_the_run():
    agents = {"x": {"account": "agent", "telegram": {"bots": {"b": {"methods": ["sendGift"], "chats": [1]}}}}}
    with pytest.raises(w.SettingsError, match="cannot limit"):
        w.telegram_proxy_config({"b": "B"}, agents, {"x": {"telegram-proxy": "0" * 64}}, "", "")


def test_grants_go_to_the_right_owner_only():
    grants = w.vault_grant_list(AGENTS, SECRETS, PROXIES)
    assert {"service": "llm-proxy", "owner": "llm-proxy", "src": "OPENROUTER_API_KEY",
            "dest": "OPENROUTER_API_KEY"} in grants
    # An agent gets its own local tokens and never a real secret.
    for g in grants:
        if g["service"] not in PROXIES:
            assert g["src"].startswith(f"client-{g['service']}.") and g["owner"] == AGENTS[g["service"]]["account"]
    assert {"service": "reader", "owner": "agent2"} in w.vault_grant_dirs(grants)


@pytest.mark.parametrize("build", [llm, git, telegram])
@pytest.mark.parametrize("bad", [{}, {"my-agent": {}}, {"my-agent": {p: "" for p in PROXIES}}])
def test_a_missing_hash_is_an_error(build, bad):
    with pytest.raises(w.SettingsError, match="no token hash"):
        build(AGENTS, bad)


def test_missing_token_files_fail_except_in_check_mode(write):
    stats = [{"item": t, "stat": {"exists": False}} for t in w.client_tokens(AGENTS, PROXIES)]
    with pytest.raises(w.SettingsError, match="not in the store"):
        w.client_hashes(stats)
    placeholders = w.client_hashes(stats, True)
    assert len({h for per_agent in placeholders.values() for h in per_agent.values()}) == len(stats)
    load_telegram(write(telegram(h=placeholders)))


# --- Mistakes in the settings ------------------------------------------------------------------


def test_good_settings_have_no_problems():
    assert problems() == []


@pytest.mark.parametrize("name", ["../x", "a/b", "Agent", "", "-a", "a b", "a\n", "x" * 42, "git-proxy"])
def test_unsafe_agent_names(name):
    agents = {name: {"account": "agent", "git": {}}}
    for call in (lambda: w.client_tokens(agents, PROXIES), lambda: w.vault_grant_list(agents, {}, PROXIES),
                 lambda: git(agents, {})):
        with pytest.raises(w.SettingsError, match="agent"):
            call()
    assert problems(agents=agents)


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", "", "A B", "A\n", "x" * 65, "client-my-agent-git-proxy", 7])
def test_unsafe_secret_names(name):
    with pytest.raises(w.SettingsError):
        w.vault_grant_list({}, {"llm-proxy": [name]}, PROXIES)
    assert problems(vault_secrets={**SECRETS, "llm-proxy": [name]})


@pytest.mark.parametrize("changes, message", [
    ({"agent_accounts": [{"name": "agent"}]}, "account 'agent2' is not in agent_accounts"),
    ({"proxies": ["llm-proxy", "git-proxy"]}, "vault_secrets: 'telegram-proxy' is not in proxies"),
    ({"proxies": [*PROXIES, "mail-proxy"]}, "unknown 'mail-proxy'"),
    ({"github_ssh_key": "../key"}, "secret name"),
    ({"llm_upstreams": []}, "llm_proxy_upstreams is empty"),
    ({"gitlab": {}, "github": {}}, "both empty"),
    ({"telegram_bots": {}}, "telegram_proxy_bots is empty"),
    ({"vault_secrets": {**SECRETS, "llm-proxy": []}}, "llm-proxy uses OPENROUTER_API_KEY"),
])
def test_settings_problems(changes, message):
    assert any(message in p for p in problems(**changes)), problems(**changes)


def test_an_agent_may_not_run_as_a_proxy():
    agents = {"x": {"account": "git-proxy", "git": {}}}
    assert any("belongs to a proxy" in p for p in problems(agents=agents, agent_accounts=[{"name": "git-proxy"}]))


@pytest.mark.parametrize("path, value, message", [
    (("account",), None, "account is missing"),
    (("account",), "../agent", "not a Linux account name"),
    (("telegramm",), {}, "unknown setting telegramm"),
    (("git",), None, "must be a mapping"),
    (("git", "psuh"), True, "unknown setting psuh"),
    (("git", "push"), "false", "must be true or false"),
    (("git", "api"), False, "needs api: true"),
    (("llm", "upstreams"), ["other"], "other not in llm_proxy_upstreams"),
    (("llm", "upstreams"), "openrouter", "must be a list"),
    (("telegram", "bots"), {}, "at least one bot"),
    (("telegram", "bots"), {"other": {"chats": []}}, "other not in telegram_proxy_bots"),
    (("telegram", "bots"), {"alerts": {}}, "chats is required"),
    (("telegram", "bots"), {"alerts": {"methods": "getUpdates", "chats": []}}, "must be a list"),
    (("telegram", "bots"), {"alerts": {"methods": ["banChatMember"], "chats": []}}, "never allows banchatmember"),
])
def test_mistakes_in_an_agent(path, value, message):
    agents = copy.deepcopy(AGENTS)
    target = agents["my-agent"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    found = problems(agents=agents)
    assert any(message in p for p in found), found


# --- Output of vault_export_command ----------------------------------------------------------------


def b64(text):
    return base64.b64encode(text.encode()).decode()


def test_export_is_split_and_filtered():
    text = f"OPENROUTER_API_KEY\t{b64('v1')}\nUNUSED\t{b64('v2')}\n"
    assert w.export_problem(text) == ""
    assert w.export_names(text) == ["OPENROUTER_API_KEY", "UNUSED"]
    assert w.export_entries(text, SECRETS) == [{"name": "OPENROUTER_API_KEY", "value": b64("v1")}]


@pytest.mark.parametrize("line", [
    "s3cr3t", "s3cr3t/x\tQQ==", "A\ts3cr3t!", "A\t", "client-a-git-proxy\tQQ==", "A\tQQ==\nA\tQQ==", "", "KEY\tQQ==",
])
def test_a_bad_export_is_refused_without_printing_it(line):
    problem = w.export_problem(line, "KEY")
    assert problem and "s3cr3t" not in problem


# --- The agent stack ---------------------------------------------------------------------------

STACK = dict(agent="my-agent", agents={"my-agent": {"account": "agent", "llm": {"upstreams": ["openrouter"]}}},
             agent_accounts=[{"name": "agent", "docker": True}], proxies=["llm-proxy"],
             upstreams=[{"name": "openrouter", "prefix": "/openrouter/api/v1", "routes": ["chat/completions", "models"]}], upstream="openrouter",
             models=["maker/model@host"])


def test_opencode_uses_only_llm_proxy():
    config = w.opencode_config(["maker/a@host", "maker/b"], STACK["upstreams"], "openrouter", True)
    assert config["model"] == "workstation/maker/a@host"
    settings = config["providers"]["workstation"]["settings"]
    assert settings == {"baseURL": "http://127.0.0.1:8090/openrouter/api/v1", "apiKey": "{file:/run/secrets/LLM_PROXY_TOKEN}"}
    # The last match wins in OpenCode, so the order matters.
    assert [(p["resource"], p["effect"]) for p in config["policies"]] == [("*", "deny"), ("workstation", "allow")]
    assert list(config["mcp"]["servers"]) == ["fetch"]
    assert "mcp" not in w.opencode_config(["a"], STACK["upstreams"], "openrouter", False)


@pytest.mark.parametrize("routes, base", [
    (["chat/completions"], "/local"), (["v1/chat/completions", "health"], "/local/v1"), (["*"], "/local")])
def test_the_base_url_follows_the_routes(routes, base):
    upstreams = [{"name": "local", "prefix": "/local", "routes": routes}]
    config = w.opencode_config(["m"], upstreams, "local", False)
    assert config["providers"]["workstation"]["settings"]["baseURL"] == "http://127.0.0.1:8090" + base


@pytest.mark.parametrize("change, message", [
    ({"upstreams": [{"name": "openrouter", "prefix": "/o", "routes": ["models"]}]}, "ends with chat/completions"),
    ({"agent": "nobody"}, "is not in agents"),
    ({"agent_accounts": [{"name": "agent"}]}, "docker: true"),
    ({"upstream": "other"}, "may not use 'other'"),
    ({"proxies": []}, "may not use"),
    ({"models": []}, "at least one model"),
    ({"models": "maker/model"}, "at least one model"),
])
def test_agent_stack_problems(change, message):
    assert w.agent_stack_problems(**STACK) == []
    assert message in " ".join(w.agent_stack_problems(**{**STACK, **change}))


def test_antigravity_needs_its_own_account():
    accounts = [{"name": "agent"}, {"name": "app"}]
    good = dict(agents={"a": {"account": "agent"}, "b": {"account": "app"}}, agent_accounts=accounts,
                stack_account="agent", url="https://example.com/a.tar.gz", sha256="0" * 64)
    assert w.antigravity_problems("app", **good) == []
    assert "another agent" in " ".join(w.antigravity_problems("agent", **good))
    assert "not in agent_accounts" in " ".join(w.antigravity_problems("x", **good))
    assert len(w.antigravity_problems("app", **{**good, "url": "http://example.com/a", "sha256": ""})) == 2
