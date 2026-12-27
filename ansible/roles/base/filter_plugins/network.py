"""Address checks for the roles that restrict remote access.

The ipaddr filters of ansible.utils need the netaddr package on the controller;
Python's own ipaddress module is enough here.
"""

import ipaddress


def _address(value):
    # sshd may add a zone to link-local addresses (fe80::1%eth0).
    address = ipaddress.ip_address(str(value).split("%")[0])
    return getattr(address, "ipv4_mapped", None) or address


def invalid_networks(values):
    """Return the entries that are not an address or a CIDR range.

    Strict on purpose: sshd refuses a range with host bits set (192.0.2.7/24),
    and then refuses the login too.
    """
    invalid = []
    for value in values:
        try:
            ipaddress.ip_network(str(value), strict=True)
        except ValueError:
            invalid.append(str(value))
    return invalid


def address_allowed(address, networks):
    """Return whether the address is in one of the networks."""
    try:
        parsed = _address(address)
    except ValueError:
        return False
    return any(parsed in ipaddress.ip_network(str(network)) for network in networks)


def blocked_addresses(addresses, networks, exceptions=()):
    """Return the addresses that are in one of the networks, but in none of the exceptions."""
    return [a for a in addresses if address_allowed(a, networks) and not address_allowed(a, exceptions)]


class FilterModule:
    def filters(self):
        return {"invalid_networks": invalid_networks, "address_allowed": address_allowed,
                "blocked_addresses": blocked_addresses}
