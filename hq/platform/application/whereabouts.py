"""Where an address is served: the machine it belongs to and, when certain, the container answering on it."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Any, NamedTuple

from pydantic import Field, computed_field

from hq.config.networks import is_loopback
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.caddy import CaddyServerRecord
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, ContainerRecord, RuntimeRecord
from hq.platform.application.labels import dotted
from hq.platform.core.network import host_of, parse_ip, split_endpoint

from .connections.rows import connection_rows
from .containers.state import ContainerState
from .describe import Describe
from .entity_links import EntityLink, entity_link
from .images import ImageRef
from .infrastructure import declared_machines
from .locate import machines_index, points_at_host
from .projection import projected
lazy from .facts import last_held, sightings
lazy from .known_hosts import operator
lazy from .reach import is_documentation, network_of


@dataclass(frozen=True, slots=True)
class Origin:
    """Where a request for the name is finally served, and what serves it there."""

    address: Annotated[
        str,
        Describe("Where a request for the name is finally served: the address a proxy forwards to or a record names."),
    ]
    host: Annotated[str, Describe("The machine at that address; empty when it matches none.")] = ""
    container: Annotated[str, Describe("The container serving it there; empty when none is known.")] = ""
    # Whether an ingress declared this, or a record merely pointed here. Both
    # are origins and they are not the same sentence: an ingress *forwards* to
    # somewhere, while a record says the name simply answers there. Rendered
    # from one wording, a name with no ingress would be told that its ingress
    # forwards somewhere, beneath its own Ingress card reading "not declared".
    #
    # Defaults true: an origin comes from an ingress unless a record says
    # otherwise.
    routed: Annotated[bool, Describe("Whether a proxy forwards to it, over a record that names it.")] = True
    # What readings joined to the origin name as serving it: a Worker,
    # the holder of a public address.
    serving: Annotated[tuple[str, ...], Field(exclude=True)] = ()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def parked(self) -> Annotated[bool, Describe("Whether it is an address where nothing can answer.")]:
        """Whether the name points at an address where nothing answers: a documentation one, or 0.0.0.0."""

        found = parse_ip(host_of(self.address))
        return (
            not self.known
            and not self.serving
            and found is not None
            and (found.is_unspecified or is_documentation(str(found)))
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def external(self) -> Annotated[bool, Describe("Whether it is served somewhere HQ does not reach.")]:
        """Whether this is served somewhere HQ does not reach: a Pages site, a mail
        host, someone else's server. An unknown host inside the network is
        ``qualifier``'s to say.
        """

        # A proxy forwards to host:port and a DNS record names a target with no port,
        # so a portless address came from the record itself (the endpoint parser reads
        # the port, since a bare IPv6 answer is full of colons). A portless private,
        # tailnet or loopback answer, an internal rewrite, is still inside, as
        # network_of says; a name (a CNAME to a pages host) classifies as nothing and
        # stays external.
        if self.known or split_endpoint(self.address)[1]:
            return False
        return network_of(host_of(self.address)) not in (
            "network",
            "tailnet",
            "loopback",
        )

    @property
    def operator(self) -> str:
        """What a person calls whoever serves this, read off the name itself."""

        return operator(self.address) if self.external else ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def known(self) -> Annotated[bool, Describe("Whether the address belongs to a machine HQ knows.")]:
        """Whether the address belongs to a machine HQ knows.

        An ingress forwarding to an address no host claims may work, yet it is
        somewhere HQ cannot describe, reconcile or reach, which a page says in
        words rather than as a bare IP.
        """

        return bool(self.host)

    @property
    def label(self) -> str:
        if self.container:
            return str(dotted(self.host, self.container))
        return self.host or self.address

    @computed_field  # type: ignore[prop-decorator]
    @property
    def headline(self) -> Annotated[str, Describe("What serves it, in one phrase, such as `Parked`.")]:
        """What to call whatever serves this, in one phrase.

        Here rather than in a template, because there are two templates and one
        fact. Phrased in each, they drift, and the board and the page disagree
        about the same origin.
        """

        if self.parked:
            return "Parked"
        if self.external:
            named = str(dotted(*self.serving))
            # An address names no operator; only a reading can.
            operator = "" if self.operator == host_of(self.address) else self.operator
            if operator and named:
                return str(dotted(operator, named))
            return operator or named or self.address
        return self.label

    @property
    def qualifier(self) -> str:
        """The caveat, when the headline needs one."""

        return "" if self.parked or self.external or self.known else "unknown host"


@dataclass(frozen=True, slots=True)
class MachineLink:
    """A machine named on a card, and the page for it."""

    name: str
    role: str = ""

    @property
    def url(self) -> str:
        return self.link.url

    @property
    def link(self) -> EntityLink:
        return entity_link("machine", self.name)


def machine_link(address: str, *, on: str) -> MachineLink | None:
    """The machine an address belongs to, resolved the way a service resolves it (``locate``).

    One resolution, so a page naming where something runs and a page naming what
    runs there cannot disagree about which machine that is.
    """

    return machine_for(locate(address, on=on))


def machine_for(origin: Origin | None) -> MachineLink | None:
    """The machine whatever supplies this facet runs on."""

    if origin is None or not origin.host:
        return None
    role = next(
        (
            str(machine.get("role", ""))
            for machine in declared_machines()
            if str(machine.get("name", "")) == origin.host
        ),
        "",
    )
    return MachineLink(name=origin.host, role=role)


def opened_by(connection_ref: str) -> str:
    """The machine a login opens, where a proxy whose routes HQ reads through
    it runs; "" for any other connection."""

    return _logins().get(connection_ref) or machines_index().named(connection_ref)


@projected
def _logins() -> dict[str, str]:
    return {
        row.connection_ref: _machine_at(host_of(row.endpoint), row.controller_id)
        for row in connection_rows()
        if points_at_host(row.endpoint)
    }


def _machine_at(host: str, on: str) -> str:
    return on if is_loopback(host) else machines_index().resolve(host)


def locate(address: str, *, on: str) -> Origin:
    """Match an address to a machine, and if certain, a container.

    ``on`` is the machine the address was read on, "" where nothing says. A
    loopback address is that machine's own, so without one it is nowhere HQ
    can name; and a container's name is the one there.
    """

    host_address, port = split_endpoint(address)
    machine = _machine_at(host_address, on)
    if machine:
        return Origin(address, machine, holder(machine, port))
    if is_loopback(host_address):
        return Origin(address)
    # A container name on a docker network rather than an address, which is
    # how a proxy sharing that network addresses what is behind it. Silent
    # when more than one other machine runs that name: a guess beside four
    # facts reads as a fifth.
    hosts = _containers_by_name().get(host_address, [])
    found = on if on in hosts else hosts[0] if len(hosts) == 1 else ""
    return Origin(address, found, host_address if found else "")


# ----- Which container holds a port ------------------------------------------

# The ports a machine's front door answers on.
FRONT_DOOR_PORTS = frozenset({80, 443})


class _Ports(NamedTuple):
    """Which containers answer on each port of each machine."""

    held: dict[tuple[str, int], set[str]]
    # Those a container that is not running answers on once it is started.
    kept: dict[tuple[str, int], set[str]]


@projected
def _ports() -> _Ports:
    """What a running container publishes or is said to answer on; then the
    front door, where the server says its Caddy runs; then a port only one
    container's image exposes and nothing else holds, since an image's word is
    a guess at what its settings opened."""

    records, declared = _container_reads()
    stated = {
        (str(spec.get("host") or ""), str(spec.get("name") or "")): set(spec.get("serves_ports") or ())
        for spec in declared
    }
    runtimes = {(record.host, record.container): record for _at, record in last_held(RuntimeRecord)}
    doors = {opened_by(record.connection_ref) for _at, record in last_held(CaddyServerRecord) if record.running}
    found, guessed = _Ports({}, {}), dict[tuple[str, int], set[str]]()

    def note(into: dict[tuple[str, int], set[str]], at: tuple[str, str], ports: Iterable[int]) -> None:
        for port in ports:
            into.setdefault((at[0], port), set()).add(at[1])

    for record in records:
        at = record.host, record.name
        runtime = runtimes.get(at)
        ports = {*record.ports, *stated.pop(at, ())}
        if not ContainerState.read(record.state).running:
            bound = (item.host_port for item in runtime.port_bindings) if runtime else ()
            note(found.kept, at, {*ports, *(int(port) for port in bound if port.isdigit())})
            continue
        if on_host_network(record, runtime) and not ports:
            if record.host in doors and _is_caddy(record.image):
                ports = {*FRONT_DOOR_PORTS}
            elif runtime is not None:
                note(guessed, at, runtime.exposed_ports)
        note(found.held, at, ports)
    # One on a machine whose containers nothing reads is taken at its word.
    for at, ports in stated.items():
        note(found.held, at, ports)
    for port, names in guessed.items():
        if len(names) == 1:
            found.held.setdefault(port, names)
    return found


def on_host_network(record: ContainerRecord, runtime: RuntimeRecord | None) -> bool:
    """Whether it shares its machine's network, where Docker reports no port of it."""

    return ((runtime and runtime.network_mode) or record.network_mode) == "host"


def _is_caddy(image: str) -> bool:
    ref = ImageRef.parse(image)
    return ref is not None and "caddy" in ref.name.rpartition("/")[2]


def holder(machine: str, port: str | int) -> str:
    """The one container answering on a port of ``machine``: the running one
    that holds it, else the one that would once started; "" where none is
    known, or several are."""

    if not str(port).isdigit():
        return ""
    at, ports = (machine, int(port)), _ports()
    names = ports.held.get(at) or ports.kept.get(at) or ()
    return next(iter(names)) if len(names) == 1 else ""


def front_door(machine: str) -> str:
    """The container running as the front door of ``machine``: its proxy."""

    name = holder(machine, 443)
    return name if 443 in ports_held(machine, name) else ""


def ports_held(machine: str, container: str) -> tuple[int, ...]:
    """The ports of ``machine`` a running container holds; none for one that is not running."""

    return tuple(sorted(port for (at, port), names in _ports().held.items() if at == machine and container in names))


def reads_ports_on(host: str) -> bool:
    """Whether a port no container of ``host`` holds is one HQ can say nothing
    is on: its containers are read now, and none runs on the machine's own
    network answering where nothing HQ reads says."""

    here = [held.record for held in sightings(ContainerRecord) if held.now and held.record.host == host]
    return bool(here) and not any(
        ContainerState.read(record.state).running
        and record.network_mode == "host"
        and not ports_held(host, record.name)
        for record in here
    )


@projected
def _container_reads() -> tuple[tuple[ContainerRecord, ...], tuple[Any, ...]]:
    """The container reading, and each declaration that still places one.

    A declaration says what Docker cannot (the ports a host-network container
    answers on), never that a container runs: on a host the reading lists, one
    it holds in no state is gone, and what it answered moves with it.
    """

    records = tuple(record for _snapshot, record in last_held(ContainerRecord))
    listed = {(record.host, record.name) for record in records}
    read_hosts = {host for host, _name in listed}
    declared = tuple(
        spec
        for spec in ManagedResource.objects.filter(kind=CONTAINER_KIND, enabled=True).values_list("spec", flat=True)
        if str(spec.get("host", "")) not in read_hosts
        or (str(spec.get("host", "")), str(spec.get("name", ""))) in listed
    )
    return records, declared


@projected
def _containers_by_name() -> dict[str, list[str]]:
    """Which machines run a container of each name.

    The inverse of the index below, and read from the same two tables, because
    a forwarding target is sometimes a port on a machine and sometimes the name
    of the thing itself.
    """

    found: dict[str, set[str]] = {}
    records, declared = _container_reads()
    for record in records:
        if record.host and record.name:
            found.setdefault(record.name, set()).add(record.host)
    for spec in declared:
        host = str(spec.get("host", "") or "")
        name = str(spec.get("name", "") or "")
        if host and name:
            found.setdefault(name, set()).add(host)
    return {name: sorted(hosts) for name, hosts in found.items()}
