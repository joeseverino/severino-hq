"""How HQ reaches each connection: over which network, to which machine, by which path.

Joined from readings HQ already holds: the connection's endpoint, the addresses
HQ's DNS readings see its name answering at, the machine catalog, and the
tailnet peering the machine page shows (``peer_path``). Nothing is
probed and nothing is resolved live.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hq.config.networks import is_loopback
from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.host import CONTAINER_CHANGED, PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
lazy from hq.domains.control_plane.providers import provider_reads
lazy from hq.platform.core.network import host_of

from ..entity_links import EntityLink, entity_link
from ..reach import NETWORKS, network_of
lazy from ..infrastructure import enabled_resources
lazy from ..locate import observed_answers
lazy from ..machines import Machine, machine_index
lazy from .rows import offered_rows

if TYPE_CHECKING:
    from .answers import ReachPart

# RFC 6761 and RFC 8375 names no public resolver answers.
_SPECIAL_USE = (".local", ".home.arpa", ".internal", ".localhost")


@dataclass(frozen=True, slots=True)
class ConnectionReach:
    """The network a connection is reached over, its machine, and the peering."""

    network: str
    host: str
    address: str = ""
    machine: EntityLink | None = None
    # The machine's tailnet presence, as its own page shows it.
    presence: Any = None

    @property
    def label(self) -> str:
        """The network's one name; "" where none is known."""

        return NETWORKS.get(self.network, "")

    @property
    def peer_path(self) -> str:
        """``direct``, ``relayed`` or ``negotiating`` over the tailnet; else ""."""

        if self.network != "tailnet" or self.presence is None:
            return ""
        return self.presence.peer_path

    @property
    def peering(self) -> str:
        path = self.peer_path
        if path == "relayed" and self.presence.relay:
            return f"relayed via {self.presence.relay}"
        return path

    @property
    def machine_word(self) -> str:
        """The word between the network and its machine: "on" where HQ runs, else "at"."""

        return "on" if self.network == "loopback" else "at"

    @property
    def relay(self) -> str:
        """How the tailnet leg is carried, said only when it is not direct."""

        return "" if self.peer_path == "direct" else self.peering

    @property
    def summary(self) -> str:
        """One line: network, machine, and the relay when there is one."""

        if not self.label:
            return ""
        line = f"{self.label} {self.machine_word} {self.machine.label}" if self.machine else self.label
        return f"{line}, {self.relay}" if self.relay else line

    def as_dict(self) -> ReachPart:
        presence = self.presence if self.peer_path else None
        return {
            "network": self.network or None,
            "label": self.label or None,
            "summary": self.summary or None,
            "host": self.host,
            "address": self.address or None,
            "machine": ({"name": self.machine.label, "url": self.machine.url} if self.machine else None),
            "peer_path": self.peer_path or None,
            "direct_endpoint": presence.direct_endpoint or None if presence else None,
            "relay": presence.relay or None if presence else None,
            "handshake": presence.last_handshake or None if presence else None,
            "rx_bytes": presence.rx_bytes if presence else None,
            "tx_bytes": presence.tx_bytes if presence else None,
        }


def _named_network(host: str) -> str:
    """The network a name no HQ reading resolves is on, by the name alone."""

    if "." not in host or host.endswith(_SPECIAL_USE):
        return "network"
    return "public"


def connection_reach(connections: Iterable[Any]) -> dict[str, ConnectionReach]:
    """``connection_ref -> ConnectionReach`` for each connection whose endpoint has a host."""

    answers = observed_answers()
    index = machine_index()
    found: dict[str, ConnectionReach] = {}
    for connection in connections:
        if connection.connection_ref and (host := host_of(connection.endpoint)):
            address = _address_of(host, answers)
            # Loopback is the machine of the controller that reads through it.
            if is_loopback(host):
                machine = index.named(connection.controller_id)
            else:
                machine = index.at(address) if address else index.named(host)
            found[connection.connection_ref] = _reach(host, address, machine)
    return found


def read_through(hosts: Iterable[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What HQ reads through the machines ``hosts`` names: each connection
    that opens one or whose endpoint is on one, the kinds HQ's controller
    reads on its own host and that host's containers, where that is one of
    them, and its certificates, where one is placed through such a connection:
    each is placed again as it is read (``rechecked``)."""

    index, rows = machine_index(), offered_rows()
    machines = [machine for host in hosts if (machine := index.of(host))]
    links = [machine.link for machine in machines]
    refs = {ref for machine in machines for ref in machine.opened_by}
    refs |= {ref for ref, reach in connection_reach(rows).items() if reach.machine in links}
    here = any(machine.runs_hq for machine in machines)
    offered = dict.fromkeys(row.connection_ref for row in rows)
    placed = any(
        each.kind == CERTIFICATE_KIND and refs.intersection(each.spec.get("install_on") or ())
        for each in enabled_resources()
    )
    # Its containers by name: a connection on another machine may be what reads them.
    own = (*(read.kind for read in provider_reads()[HOST]), *CONTAINER_CHANGED) if here else ()
    kinds = (*own, *((CERTIFICATE_KIND,) if placed else ()))
    return tuple(ref for ref in offered if ref in refs), kinds


def _address_of(host: str, answers: dict[str, tuple[str, ...]]) -> str:
    """The address ``host`` is: itself when it is one, else the first HQ's
    DNS readings saw its name answer at, or "" when none did."""

    if network_of(host):
        return host
    return next(iter(answers.get(normalized_hostname(host), ())), "")


def _reach(host: str, address: str, machine: Machine | None) -> ConnectionReach:
    """The network ``host`` is reached over, loopback on the machine HQ runs on."""

    if machine is not None and machine.runs_hq:
        network = "loopback"
    else:
        network = network_of(address) if address else _named_network(host)
    return ConnectionReach(
        network=network,
        host=host,
        address=address,
        machine=entity_link("machine", machine.name) if machine else None,
        presence=machine.presence if machine else None,
    )
