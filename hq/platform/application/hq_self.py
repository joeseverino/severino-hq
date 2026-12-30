"""HQ as a service of its own.

Derived, never configured: the name is its address's, and the machine is the
one answering at an address HQ is reached at (``hq_machine``). Read-only: HQ's
own service is not a declaration and nothing reconciles it.
"""

import os
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any, Final

from django.conf import settings

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.core.network import host_of, is_address, parse_ip
lazy from hq.config.serve import HANDOFF

from .locate import Machines
from .projection import projected
lazy from . import machines
lazy from .containers.running import container_on
lazy from .entity_links import entity_link
lazy from .reach import TAILNET
lazy from .request import path as request_path
lazy from .service_list import served_where


def site_label() -> str:
    """What HQ calls itself: the configured site name."""

    return settings.SEVERINO_SITE_NAME


def __getattr__(name: str) -> str:
    # ``LABEL`` reads the setting when it is imported, for callers that import it.
    if name == "LABEL":
        return site_label()
    raise AttributeError(name)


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


def sign_in_hostname() -> str:
    """The name HQ signs people in at, "" where it signs them in itself."""

    return normalized_hostname(host_of(settings.OIDC_ISSUER))


def hq_hostnames() -> tuple[str, ...]:
    """The name others reach HQ at; () for an HQ with no address, or one of its own machine's."""

    name = normalized_hostname(settings.SEVERINO_SITE_HOST)
    return (name,) if "." in name and not is_address(name) else ()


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


def listens_at() -> tuple[tuple[str, ...], int | None]:
    """Where this process serves HQ: the address its server listens on, when it
    can name a machine, and the port; () and None in a process serving nothing.

    A fact of the process, which each server sets in ``UVICORN_HOST`` and
    ``UVICORN_PORT`` before it serves (``hq.config.serve``, ``tools/dev/serve.py``),
    so every request and every answer derived ahead of one reads the same.
    """

    host = host_of(os.environ.get("UVICORN_HOST", ""))
    port = os.environ.get("UVICORN_PORT", "")
    return ((host,) if _matchable(host) else ()), (int(port) if port.isdigit() else None)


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


def hq_service() -> SelfService | None:
    """HQ's own service, or None when it answers at no name worth listing.

    The machine is the machine catalog's answer, so every page agrees.
    """

    hostnames = hq_hostnames()
    if not hostnames:
        return None
    own = own_machine()
    return SelfService(hostnames=hostnames, machine=own.name if own else "")


def own_machine() -> Any | None:
    """The catalog's machine HQ runs on, or None where no address names one."""

    return machines.machine_index().own


@projected
def own_container() -> Any | None:
    """HQ's own running container (``containers.Container``), or None.

    The strongest evidence first: the container Docker started this process
    in, by its ID. Then, on HQ's machine, the one container serving HQ's
    names, and last the one built from the repository this build says it came
    from (``SEVERINO_HQ_SOURCE``). Each answers only when it names exactly
    one, so two candidates are "not known", never the first of them.
    """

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


def is_own(machine: str, container: str) -> bool:
    """Whether that container is HQ's own."""

    own = own_container()
    return own is not None and (own.machine.name, own.running.name) == (machine, container)


# The units ``hq-host`` runs HQ by: its socket, which starts it for a request, then HQ itself.
WEB_UNITS: Final = ("severino-hq-web.socket", "severino-hq-web.service")


def kept_by_systemd() -> bool:
    """Whether those units run this HQ, and so start it again when it stops:
    their supervisor handed this process its port (``hq.config.serve``)."""

    return bool(os.environ.get(HANDOFF))


def runs_in(container: Any) -> bool:
    """Whether ``container`` as read is the one this process started in: False
    of the one it replaced, which a reading older than this process still
    holds. True where either's ID is not known."""

    here, read = request_path.own_container_id(), container.running.id
    return not (here and read) or read[:12] == here[:12]


def _matchable(text: str) -> bool:
    """Whether an address can name a machine: an address, neither loopback nor link-local."""

    address = parse_ip(text)
    return address is not None and not (address.is_loopback or address.is_link_local or address.is_unspecified)
