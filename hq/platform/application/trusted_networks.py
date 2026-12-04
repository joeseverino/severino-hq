"""Trusted networks that admit a whole Tailscale range the tailnet only uses part of.

Informational: trust is configuration, and HQ never narrows it itself. Raised
only while the tailnet policy leaves HQ's machine open to anyone.
"""

from ipaddress import ip_network
from typing import Any

from django.conf import settings

from hq.platform.core.network import parse_ip

from .entity_links import EntityLink, entity_link
from .findings.model import Finding, FindingEstate
from .findings.steps import Do
from .reach import TAILNET
from .tailnet import HQ_ADMITS_ONLY_NAMED
from .tone import Tone
from .ui import counted
lazy from .policy_links import PolicyNames


def wider_than_tailnet(estate: FindingEstate) -> tuple[Finding, ...]:
    """Trusted networks admit a whole Tailscale range; the tailnet uses less.

    Only when that width can matter. The tailnet policy decides who reaches
    HQ's machine before a packet reaches HQ, so if every port there admits only
    named devices, users or tags, a wider trusted range exposes nothing, and
    saying otherwise is a finding nobody can act on.
    """

    wide = _wide_trust()
    if not wide:
        return ()
    found: list[Finding] = []
    owners = PolicyNames(hosts={})
    for node in estate.nodes():
        if node.kind != "connection" or any(key == HQ_ADMITS_ONLY_NAMED for key, _ in node.facts):
            continue
        addresses = tuple(address for key, address in node.facts if key == "tailnet-address" and _within(address, wide))
        routes = tuple(v for k, v in node.facts if k == "tailnet-route" and v)
        if not addresses:
            continue
        uses = counted(len(addresses), "device address", "device addresses")
        if routes:
            uses += f" and {counted(len(routes), 'subnet route', 'subnet routes')}"
        found.append(
            Finding(
                rule="trusted-wider-than-tailnet",
                subject=node.id,
                claim=f"HQ trusts all of {', '.join(map(str, wide))}, and the tailnet uses {uses}",
                severity=Tone.NEUTRAL,
                explanation=(
                    "HQ accepts requests from every address in the range. "
                    "You can narrow the trusted networks in HQ's settings to "
                    "the addresses the tailnet uses."
                ),
                evidence=(
                    *(("Trusted", str(network)) for network in wide),
                    *(("Device address", _device(owners, address)) for address in addresses),
                    *(("Subnet route", route) for route in routes),
                ),
                fixes=(
                    Do(
                        "Set this where HQ is deployed, then restart HQ",
                        value=f"SEVERINO_TRUSTED_NETWORKS={narrowed(wide, addresses, routes)}",
                        notes=("A device that joins later is refused until it is added.",),
                        label="Narrow the trusted networks",
                    ),
                ),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _network(cidr: Any):
    """A trusted network entry as a network, or None when it is not one."""

    try:
        return ip_network(str(cidr).strip(), strict=False)
    except ValueError:
        return None


def _device(owners: PolicyNames, address: str) -> str | EntityLink:
    """A device address, linked to the machine the catalog says answers there."""

    owner = owners.machine_at(address)
    return entity_link("machine", owner, label=address) if owner else address


def _wide_trust() -> tuple:
    """Trusted networks that hold a whole Tailscale range, either family."""

    return tuple(
        network
        for cidr in settings.SEVERINO_TRUSTED_NETWORKS
        if (network := _network(cidr)) is not None
        and any(network.version == tailnet.version and network.supernet_of(tailnet) for tailnet in TAILNET)
    )


def _within(address: str, networks) -> bool:
    found = parse_ip(address)
    return found is not None and any(_within_any((found,), network) for network in networks)


def _within_any(hosts, network) -> bool:
    return any(host.version == network.version and host in network for host in hosts)


def narrowed(wide, addresses, routes) -> str:
    """The trusted networks with each wide range replaced by the device addresses
    in it, one host each (/32 or /128), then the subnet routes. A wide range no
    device address falls in is kept: nothing read says what narrows it."""

    hosts = sorted(
        (parse_ip(address) for address in addresses),
        key=lambda found: (found.version, found),
    )
    kept = [
        str(cidr).strip()
        for cidr in settings.SEVERINO_TRUSTED_NETWORKS
        if (network := _network(cidr)) is not None and (network not in wide or not _within_any(hosts, network))
    ]
    used = [str(ip_network(host)) for host in hosts] + sorted(routes)
    return ",".join(dict.fromkeys([*kept, *used]))
