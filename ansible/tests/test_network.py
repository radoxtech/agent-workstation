import importlib.util
from pathlib import Path

PLUGIN = Path(__file__).parents[1] / "roles" / "base" / "filter_plugins" / "network.py"
spec = importlib.util.spec_from_file_location("network", PLUGIN)
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)

PRIVATE = ["192.168.0.0/16", "fe80::/10"]


def test_blocked_addresses():
    assert network.blocked_addresses(["192.168.0.1", "9.9.9.9", "fe80::1%eth0", "x"], PRIVATE) == ["192.168.0.1", "fe80::1%eth0"]


def test_allowed_dns_servers_may_be_ranges():
    servers = ["192.168.1.1", "192.168.2.1", "fe80::1"]
    assert network.blocked_addresses(servers, PRIVATE, ["192.168.1.0/24", "fe80:0::1"]) == ["192.168.2.1"]


def test_address_allowed():
    assert network.address_allowed("::ffff:192.168.0.1", PRIVATE) and not network.address_allowed("10.0.0.1", PRIVATE)


def test_invalid_networks():
    assert network.invalid_networks(["192.0.2.0/24", "192.0.2.7/24", "me", "2001:db8::/32"]) == ["192.0.2.7/24", "me"]
