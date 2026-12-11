"""HQ as a service of its own.

Derived, never configured: the names are the site host and the concrete
allowed hosts, and the machine is the one answering at an address HQ is reached
at (``hq_machine``). Read-only: HQ's own service is not a declaration and
nothing reconciles it.
"""

import ipaddress
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from django.conf import settings

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.core.network import is_address

from .locate import Machines, host_of
lazy from . import machines
lazy from .containers.running import container_on
lazy from .entity_links import entity_link
lazy from .projection import read_once
lazy from .reach import TAILNET
lazy from .request import path as request_path
lazy from .service_list import served_where


def site_label() -> str:
    """What HQ calls itself: the configured site name."""

    return settings.SEVERINO_SITE_NAME


def site_host() -> str:
    """The name HQ is reached at, as the deployment declares it."""

    return settings.SEVERINO_SITE_HOST


def site_url(path: str) -> str:
    """The address of one of HQ's own pages, for a reader outside it, such as an agent's client.

    Built from the declared site host over HTTPS, never from the request:
    HQ is served behind a TLS proxy that it does not take forwarded headers
    from, so the scheme a request arrives with is the proxy's, not the reader's.
    With no site host declared it is the path alone, which still names the
    page, where an address with no host would name none.
    """

    host = site_host()
    return f"https://{host}{path}" if host else path


def __getattr__(name: str) -> str:
    # ``LABEL`` reads the setting when it is imported, for callers that import it.
    if name == "LABEL":
        return site_label()
    raise AttributeError(name)


# Names a deployment answers to that are not a place anyone reaches it by.
_NOT_A_SITE = frozenset({"localhost", "testserver"})

# The projection key holding the address a request reached HQ on.
_SERVED_AT = "hq.served_at"
_SERVED_PORT = "hq.served_port"


@dataclass(frozen=True, slots=True)
class SelfService:
    hostnames: tuple[str, ...]
    machine: str = ""
    label: str = field(default_factory=site_label)

    @property
    def hostname(self) -> str:
        return self.hostnames[0] if self.hostnames else ""

    @property
    def machine_url(self) -> str:
        return entity_link("machine", self.machine).url


def hq_hostnames() -> tuple[str, ...]:
    """The names HQ answers at: the site host first, then the allowed hosts."""

    found: list[str] = []
    for candidate in (
        settings.SEVERINO_SITE_HOST,
        *settings.ALLOWED_HOSTS,
    ):
        text = str(candidate or "").strip()
        # A wildcard or a leading dot is a pattern, not a name.
        if not text or "*" in text or text.startswith("."):
            continue
        name = normalized_hostname(text)
        if not name or name in _NOT_A_SITE or "." not in name or is_address(name):
            continue
        if name not in found:
            found.append(name)
    return tuple(found)


def served_at(request: Any) -> tuple[str, ...]:
    """The address ``request`` reached HQ on, from the ASGI scope; () without one."""

    scope = getattr(request, "scope", None)
    server = scope.get("server") if isinstance(scope, Mapping) else None
    if not isinstance(server, (tuple, list)) or not server:
        return ()
    host = host_of(str(server[0] or ""))
    return (host,) if _matchable(host) else ()


def served_port(request: Any) -> int | None:
    """The port ``request`` reached HQ on, from the ASGI scope; None without one."""

    scope = getattr(request, "scope", None)
    server = scope.get("server") if isinstance(scope, Mapping) else None
    if not isinstance(server, (tuple, list)) or len(server) < 2:
        return None
    try:
        return int(server[1])
    except TypeError, ValueError:
        return None


def serving(request: Any) -> dict[str, Any]:
    """A projection seed carrying the address and port ``request`` reached HQ on."""

    return {_SERVED_AT: served_at(request), _SERVED_PORT: served_port(request)}


def scoped_served_at() -> tuple[str, ...]:
    """The address the current projection was seeded with, or ()."""

    return read_once(_SERVED_AT, tuple)


def scoped_served_port() -> int | None:
    """The port the current projection was seeded with, or None."""

    return read_once(_SERVED_PORT, lambda: None)


@cache
def host_addresses() -> frozenset[str]:
    """The addresses the kernel routes from on this host, cached for the process.

    A connected UDP socket sends no packet and puts no DNS in the request path.
    HQ answers on its tailnet, so the host's tailnet address is asked for too:
    an address in the tailnet's range routes through the tailnet interface,
    where the default route leaves through the local network.
    """

    found = {"127.0.0.1", "::1"}
    for family, destination in (
        (socket.AF_INET, "192.0.2.1"),
        (socket.AF_INET6, "2001:db8::1"),
        *((socket.AF_INET if net.version == 4 else socket.AF_INET6, str(next(net.hosts()))) for net in TAILNET),
    ):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((destination, 9))
                found.add(str(probe.getsockname()[0]).split("%", 1)[0])
        except OSError:  # noqa: S112 - a host with no route in a family has no address in it
            continue
    return frozenset(found)


def own_addresses(served: Iterable[str] = ()) -> tuple[str, ...]:
    """The addresses on HQ's own host that can name a machine: where a request
    arrived, then where the host routes from. Loopback and link-local are left out."""

    found: list[str] = []
    for address in (*served, *sorted(host_addresses())):
        host = host_of(address)
        if _matchable(host) and host not in found:
            found.append(host)
    return tuple(found)


def hq_addresses(
    hostnames: tuple[str, ...],
    answers: Mapping[str, tuple[str, ...]],
    served: Iterable[str] = (),
) -> tuple[str, ...]:
    """Where HQ is reached: its own host's addresses, then what its names answer with."""

    found = list(own_addresses(served))
    for name in hostnames:
        for address in answers.get(name, ()):
            host = host_of(address)
            if host and host not in found and _matchable(host):
                found.append(host)
    return tuple(found)


def hq_machine(
    index: Machines,
    hostnames: tuple[str, ...],
    answers,
    *,
    served_at: Iterable[str] = (),
    devices: Iterable[Any] = (),
) -> str:
    """The machine HQ runs on, or "" when no address it holds is one HQ has.

    ``devices`` carry ``addresses`` and ``endpoints``, as tailnet devices do. A
    device reporting one of the host's own addresses as an endpoint names the
    machine its tailnet addresses belong to, when exactly one device does.
    """

    served = tuple(served_at)
    # Matched against the addresses machines carry, the same way the "this
    # device" pill matches the caller's address.
    for address in hq_addresses(hostnames, answers, served):
        if owner := index.at(address):
            return owner
    # A machine known only to the tailnet carries only tailnet addresses, so
    # the host's own addresses are also matched against device endpoints.
    mine = set(own_addresses(served))
    owners = {
        owner
        for device in devices
        if mine.intersection(host_of(endpoint) for endpoint in device.endpoints)
        for address in device.addresses
        if (owner := index.at(address))
    }
    return owners.pop() if len(owners) == 1 else ""


def hq_service(request: Any = None, *, catalog: Iterable[Any] | None = None) -> SelfService | None:
    """HQ's own service, or None when it answers at no name worth listing.

    The machine is the machine catalog's answer, so every page agrees.
    """

    hostnames = hq_hostnames()
    if not hostnames:
        return None
    if catalog is None:
        catalog = machines.machine_catalog(served_at=served_at(request) if request is not None else None)
    found = next((item for item in catalog if item.hq_hostnames), None)
    return SelfService(hostnames=hostnames, machine=found.name if found else "")


def own_machine() -> Any | None:
    """The catalog's machine HQ runs on, or None where no address names one."""

    return next((item for item in machines.machine_catalog() if item.runs_hq), None)


def own_container() -> Any | None:
    """HQ's own running container (``containers.Container``), or None.

    The strongest evidence first: the container Docker started this process
    in, by its ID. Then, on HQ's machine, the one container serving HQ's
    names, and last the one built from the repository this build says it came
    from (``SEVERINO_HQ_SOURCE``). Each answers only when it names exactly
    one, so two candidates are "not known", never the first of them.
    """

    return read_once("hq_self.own_container", _own_container)


def _own_container() -> Any | None:
    # Each candidate is derived alone, so finding HQ's container never costs
    # every container's standing or every name's path.
    here = request_path.own_container_id()
    # Docker's short ID: twelve characters, whichever length a reading stored.
    by_id = [
        (machine, running)
        for machine in machines.machine_catalog()
        for running in machine.containers
        if here and running.id and running.id[:12] == here[:12]
    ]
    if len(by_id) == 1:
        return container_on(*by_id[0])
    machine = own_machine()
    if machine is None:
        return None
    hosting = served_where(hq_hostnames())
    serving = [running for running in machine.containers if (machine.name, running.name) in hosting]
    if len(serving) == 1:
        return container_on(machine, serving[0])
    source = settings.SEVERINO_HQ_SOURCE.lower()
    if not source:
        return None
    candidates = (container_on(machine, running) for running in serving or machine.containers)
    built = [item for item in candidates if item.standing.source.lower() == source]
    return built[0] if len(built) == 1 else None


def _matchable(text: str) -> bool:
    """Whether an address can name a machine: an address, neither loopback nor link-local."""

    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return not (address.is_loopback or address.is_link_local or address.is_unspecified)
