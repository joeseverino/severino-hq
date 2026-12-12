"""What a machine does for the rest of the estate, derived from its readings.

A role is a rule over what HQ already read: the tailnet device reading and the
tailnet DNS reading. Each rule is declared once, below; the machine list, the
machine page and search all read ``roles_of``.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

lazy from hq.domains.control_plane.observations import OBSERVATIONS

from .locate import host_of
lazy from .facts import snapshots_of

# The reading that names the resolvers tailnet devices use.
DNS_KIND = "tailscale.dns"

# Named for annotations alone: a class's annotations can be read as it is made
# (a dataclass's are), which would load a lazy import at once.
if TYPE_CHECKING:
    from .machines import Machine


@dataclass(frozen=True, slots=True)
class RoleContext:
    """Tailnet-wide facts a rule compares a machine against."""

    nameservers: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class MachineRole:
    id: str
    label: str
    detail: str
    applies: Callable[[Machine, RoleContext], bool]
    # The ports the role is reached on at the machine's own address: the one
    # a container doing the job must answer there.
    ports: tuple[int, ...] = ()


def _exit_node(machine: Machine, _context: RoleContext) -> bool:
    return machine.presence is not None and machine.presence.exit_node_approved


def _tailnet_dns(machine: Machine, context: RoleContext) -> bool:
    addresses = {host_of(address) for address in machine.addresses}
    return bool(addresses & context.nameservers)


ROLES: tuple[MachineRole, ...] = (
    MachineRole(
        "exit-node",
        "Exit node",
        "Other tailnet devices can send their internet traffic through it.",
        _exit_node,
    ),
    MachineRole(
        "tailnet-dns",
        "Tailnet DNS",
        "Tailnet devices use it for DNS.",
        _tailnet_dns,
        ports=(53,),
    ),
)


def role_context() -> RoleContext:
    """The tailnet-wide facts, from the stored DNS reading: every resolver
    tailnet devices use, the global ones and each a split domain names."""

    resolvers = OBSERVATIONS[DNS_KIND].addresses
    return RoleContext(
        nameservers=frozenset(
            host_of(server)
            for snapshot in snapshots_of(DNS_KIND)
            for record in snapshot.records
            for server in resolvers(record)
            if server
        )
    )


def roles_of(machine: Machine, context: RoleContext) -> tuple[MachineRole, ...]:
    return tuple(role for role in ROLES if role.applies(machine, context))
