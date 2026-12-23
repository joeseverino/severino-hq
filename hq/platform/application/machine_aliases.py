"""Which records name the same machine.

Connections, located origins and tailnet devices, folded onto the one declared
name they belong to.
"""

from collections import Counter

from hq.domains.control_plane.models import ProviderConnection

from .locate import Machines, points_at_host
from .tailnet import Device


def _connection_aliases(index: Machines, connections: tuple[ProviderConnection, ...]) -> dict[str, str]:
    aliases = {}
    for connection in connections:
        if not points_at_host(connection.endpoint):
            continue
        owner = index.at(connection.endpoint)
        if owner and owner != connection.connection_ref:
            aliases[connection.connection_ref] = owner
    return aliases


def _located_aliases(index: Machines, located: dict[str, str]) -> dict[str, str]:
    aliases = {}
    for host, address in located.items():
        owner = index.at(address)
        if owner and owner != host:
            aliases[host] = owner
    return aliases


def same_machine(
    index: Machines, located: dict[str, str], connections: tuple[ProviderConnection, ...]
) -> dict[str, str]:
    """Names that are one machine.

    A Portainer and a 1Password SSH item each name one machine their own way
    and neither is wrong; kept apart, it is several rows with a fraction of
    its facts each. The address they agree on is the identity, and the name
    kept is the index's (``index_of``), so this fold and the machine a proxy
    forwards to are one judgment.
    """

    # A machine whose address HQ has never recorded folds nowhere and stays its
    # own row: HQ declines to assert two things are one when nothing it holds
    # says so.
    aliases = _connection_aliases(index, connections)
    # A credential that opens a shell at an address something else already
    # claims is a second name for that machine, not a second machine. And what
    # a controller calls the host it found is not always that host's name:
    # Portainer's own environment is called "local", and a controller filling
    # that in has only its own hostname to offer.
    aliases.update(_located_aliases(index, located))
    return aliases


def device_machines(index: Machines, present: dict[str, Device], aliases: dict[str, str]) -> dict[str, str]:
    """The machine each tailnet device is, by the device's key: the one at an
    address the two share, else the one its label names, else the one its
    hostname does where no other device goes by it, else one of its own called
    by its label.

    A name decides only where no address does, for a machine declared without
    its tailnet address: the label first, the slug HQ names machines with,
    since a hostname is whatever its owner typed and several may report one.
    """

    # The first name of a spelling is the declared one.
    known = {_folded(name): name for name in reversed(index.names)}
    goes_by = Counter(name for each in present.values() for name in {_folded(each.label), _folded(each.name)})
    found = {}
    for key, device in present.items():
        label, hostname = device.label, _folded(device.name)
        at = (index.at(address) for address in device.addresses)
        owner = (
            next((name for name in at if name and name != label), "")
            or known.get(_folded(label))
            or (known.get(hostname) if goes_by[hostname] == 1 else None)
            or label
        )
        found[key] = aliases.get(owner, owner)
    return found


def _folded(name: str) -> str:
    """A name with the punctuation two sources spell differently taken out.

    A tailnet device, a Portainer environment and a machine entry are written
    by three different people at three different times. Hyphens, apostrophes,
    spaces and case are where they disagree; the letters are where they do not.
    """

    return "".join(char for char in str(name or "").lower() if char.isalnum())
