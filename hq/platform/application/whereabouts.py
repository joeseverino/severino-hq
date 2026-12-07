"""Where an address is served: the machine it belongs to and, when certain, the container answering on it."""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field, computed_field

from hq.config.networks import is_loopback
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.platform.application.labels import dotted

from .describe import Describe
from .entity_links import EntityLink, entity_link
from .infrastructure import declared_machines
from .locate import Machines, host_of, machines_index, split_endpoint
from .projection import read_once
lazy from .facts import stored_snapshots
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
    def parked(self) -> Annotated[bool, Describe("Whether it is a documentation address, where nothing answers.")]:
        """Whether the name points at a documentation address, where nothing answers."""

        return not self.known and is_documentation(host_of(self.address))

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
    """A machine named on a card, and the page for it.

    Built from the origin and the machines the caller already holds. Looking the
    machine up instead would be a catalog read per service, which on a board
    is a catalog read per row.
    """

    name: str
    role: str = ""

    @property
    def url(self) -> str:
        return self.link.url

    @property
    def link(self) -> EntityLink:
        return entity_link("machine", self.name)


def machine_link(
    address: str,
    machines: tuple[dict[str, Any], ...] | None = None,
    at: Whereabouts | None = None,
) -> MachineLink | None:
    """The machine an address belongs to, resolved the way a service resolves it.

    One resolution, so a page naming where something runs and a page naming what
    runs there cannot disagree about which machine that is.

    A page asking this of every row passes the readings in, because taken here
    they are three queries per row for facts that are the same on all of them.
    """

    machines = declared_machines() if machines is None else machines
    origin = locate(address, machines, at)
    if not origin.host:
        return None
    return machine_for(origin, machines)


def machine_for(origin: Origin | None, machines: tuple[dict[str, Any], ...]):
    """The machine whatever supplies this facet runs on."""

    if origin is None or not origin.host:
        return None
    role = next(
        (str(machine.get("role", "")) for machine in machines if str(machine.get("name", "")) == origin.host),
        "",
    )
    return MachineLink(name=origin.host, role=role)


class Whereabouts:
    """What places an address: whose machine it is, and what answers there.

    The connections, the container sweep and the container declarations are
    estate-wide, so a pass reads each at most once, and only if asked: a page
    that resolves no address pays for none.
    """

    def __init__(self, machines: tuple[dict[str, Any], ...]):
        self._machines = machines
        self._index: Machines | None = None
        self._answering: dict[tuple[str, Any], list[str]] | None = None
        self._hosting: dict[str, list[str]] | None = None

    def machine_index(self) -> Machines:
        if self._index is None:
            self._index = machines_index(self._machines)
        return self._index

    def answering(self) -> dict[tuple[str, Any], list[str]]:
        if self._answering is None:
            self._answering = _answering()
        return self._answering

    def hosting(self) -> dict[str, list[str]]:
        if self._hosting is None:
            self._hosting = _containers_by_name()
        return self._hosting


def whereabouts(machines: tuple[dict[str, Any], ...] | None = None) -> Whereabouts:
    """The placements a page resolving more than one address should read once.

    Passed to ``locate`` and to ``machine_link``. Left out, each of them reads
    what it needs and throws it away, which is right for a single lookup and is
    a query budget that grows with the estate in a loop.
    """

    return Whereabouts(declared_machines() if machines is None else machines)


def locate(
    address: str,
    machines: tuple[dict[str, Any], ...] | None = None,
    at: Whereabouts | None = None,
    near: str = "",
    loopback_on: str = "",
) -> Origin:
    """Match a forwarding address to a machine, and if certain, a container.

    ``at`` carries the estate-wide readings across a loop of lookups, ``near``
    is the forwarding proxy's machine, and ``loopback_on`` the machine a
    loopback address was read on.
    """

    machines = declared_machines() if machines is None else machines
    at = at if at is not None else Whereabouts(machines)
    host_address, port = split_endpoint(address)
    # A proxy forwarding to loopback is forwarding to itself: the request never
    # leaves the machine the ingress runs on. No machine is declared at
    # 127.0.0.1 (every machine is) so matching by address cannot answer it.
    # When the caller knows which machine read it (``loopback_on``), that is the answer;
    # otherwise it is the machine with something listening on that port.
    # Silent when more than one qualifies, and a container is named only when
    # exactly one claims the port: a guess beside four facts reads as a fifth.
    if is_loopback(host_address):
        if loopback_on:
            claimed = _listening(loopback_on, port, at)
            return Origin(address=address, host=loopback_on, container=claimed[0] if len(claimed) == 1 else "")
        found = [
            (machine, claimed)
            for machine in machines
            if (claimed := _listening(str(machine.get("name", "")), port, at))
        ]
        if len(found) == 1:
            machine, claimed = found[0]
            return Origin(
                address=address,
                host=str(machine.get("name", "")),
                container=claimed[0] if len(claimed) == 1 else "",
            )
        return Origin(address=address)
    name = at.machine_index().resolve(host_address)
    if not name:
        # A container name on a docker network rather than an address,
        # which is how everything behind a proxy sharing that network is
        # addressed, and what a Caddy route hands off to. HQ sweeps containers,
        # so the name is not opaque: it names something HQ can already see, and
        # the machine running it is the answer to where this is served.
        #
        # Silent when more than one machine runs that name, for the reason every
        # other ambiguity here is silent: a guess printed beside four facts reads
        # as a fifth.
        hosts = _hosting(host_address, at)
        if near and near in hosts:
            return Origin(address=address, host=near, container=host_address)
        if len(hosts) == 1:
            return Origin(address=address, host=hosts[0], container=host_address)
        # Nothing HQ holds says what is there. The address stays on the page,
        # which is the true answer and the one an operator can act on.
        return Origin(address=address)
    claimed = _listening(name, port, at)
    return Origin(
        address=address,
        host=name,
        container=claimed[0] if len(claimed) == 1 else "",
    )


def _listening(host: str, port: str, at: Whereabouts | None = None) -> list[str]:
    """Containers answering on one port of one machine, seen or declared.

    A container sharing the machine's network publishes nothing for Docker to
    report, so a sweep cannot find it by port and the declaration is the only
    thing that can say. Both are read, because a machine can be running one of
    each and the answer must not depend on which.
    """

    if not host or not port.isdigit():
        return []
    found = at.answering() if at is not None else _answering()
    return found.get((host, int(port)), [])


def reads_containers_on(host: str) -> bool:
    """Whether the last container reading lists ``host``: only then is a port
    no container publishes there something HQ can say."""

    reads, _declared = _container_reads()
    return bool(host) and any(record.get("host") == host for snapshot in reads for record in snapshot.records or ())


def _hosting(container: str, at: Whereabouts | None = None) -> list[str]:
    """Machines running a container of this name, seen or declared."""

    if not container:
        return []
    found = at.hosting() if at is not None else _containers_by_name()
    return found.get(container, [])


def _container_reads() -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """What was read of containers, and what was declared of them, once.

    The two indexes below are two ways into the same two tables.
    """

    return read_once("whereabouts.container_reads", _load_container_reads)


def _load_container_reads() -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """The container reading, and each declaration that still places one.

    A declaration says what Docker cannot (the ports a host-network container
    answers on), never that a container runs: on a host the reading lists, one
    it holds in no state is gone, and what it answered moves with it.
    """

    reads = stored_snapshots().get(CONTAINER_KIND, ())
    listed = {
        (str(record.get("host", "")), str(record.get("name", ""))) for read in reads for record in read.records or ()
    }
    read_hosts = {host for host, _name in listed}
    declared = tuple(
        spec
        for spec in ManagedResource.objects.filter(kind=CONTAINER_KIND, enabled=True).values_list("spec", flat=True)
        if str(spec.get("host", "")) not in read_hosts
        or (str(spec.get("host", "")), str(spec.get("name", ""))) in listed
    )
    return reads, declared


def _containers_by_name() -> dict[str, list[str]]:
    # Built once for the page however many rows ask of it: the comment below
    # says why it is built whole, and this is what keeps it built once.
    return read_once("whereabouts.containers_by_name", _load_containers_by_name)


def _load_containers_by_name() -> dict[str, list[str]]:
    """Which machines run a container of each name.

    The inverse of the index below, and read from the same two tables, because
    a forwarding target is sometimes a port on a machine and sometimes the name
    of the thing itself.
    """

    found: dict[str, set[str]] = {}
    for snapshot in _container_reads()[0]:
        for record in snapshot.records:
            host = str(record.get("host", "") or "")
            name = str(record.get("name", "") or "")
            if host and name:
                found.setdefault(name, set()).add(host)
    for spec in _container_reads()[1]:
        host = str(spec.get("host", "") or "")
        name = str(spec.get("name", "") or "")
        if host and name:
            found.setdefault(name, set()).add(host)
    return {name: sorted(hosts) for name, hosts in found.items()}


def _answering() -> dict[tuple[str, Any], list[str]]:
    return read_once("whereabouts.answering", _load_answering)


def _load_answering() -> dict[tuple[str, Any], list[str]]:
    """Every container answering on a port of a machine, by that pair.

    Built whole rather than asked per address. The same two tables answer every
    such question in a pass, and read per question they would dominate what a
    service catalog spends.
    """

    found: dict[tuple[str, Any], set[str]] = {}

    def note(host: Any, name: Any, ports: Any) -> None:
        host = str(host or "")
        name = str(name or "")
        if not host or not name:
            return
        for port in ports or ():
            found.setdefault((host, port), set()).add(name)

    for snapshot in _container_reads()[0]:
        for record in snapshot.records:
            note(record.get("host"), record.get("name"), record.get("ports"))
    for spec in _container_reads()[1]:
        note(spec.get("host"), spec.get("name"), spec.get("serves_ports"))
    return {key: sorted(names) for key, names in found.items()}
