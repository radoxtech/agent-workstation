"""The example config stays valid."""
from pathlib import Path

from llm_proxy.app import load_clients, load_config

EXAMPLE = str(Path(__file__).parent.parent / "examples" / "config.json")


def test_example_config_loads():
    _, upstreams = load_config(EXAMPLE)
    assert [u.name for u in upstreams] == ["openrouter", "local"]
    assert load_clients(EXAMPLE, [u.name for u in upstreams])["my-agent"].upstreams == ["openrouter", "local"]
