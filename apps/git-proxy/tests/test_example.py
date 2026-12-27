"""The example config stays valid."""
from pathlib import Path

from git_proxy.proxy import load_settings


def test_example_config_loads():
    s = load_settings(str(Path(__file__).parent.parent / "examples" / "config.json"))
    (client,) = s.clients.values()
    assert client.name == "my-agent" and client.push and client.api_create and not client.api_write
    assert s.gitlab_merge_groups == [] and s.github_merge_repos == [] and s.github_repos == ["example-org/webapp"]
