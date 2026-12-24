"""Where an address is served: the machine it belongs to and, when certain, the container answering on it."""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field, computed_field

from hq.config.networks import is_loopback
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, ContainerRecord
from hq.platform.application.labels import dotted
from hq.platform.core.network import host_of, parse_ip, split_endpoint

from .describe import Describe
from .entity_links import EntityLink, entity_link
from .infrastructure import declared_machines
from .locate import machines_index
from .projection import projected
lazy from .facts import last_held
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
        return not self.known and found is not None and (found.is_unspecified or is_documentation(str(found)))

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


def machine_link(address: str) -> MachineLink | None:
    """The machine an address belongs to, resolved the way a service resolves it.

    One resolution, so a page naming where something runs and a page naming what
    runs there cannot disagree about which machine that is.
    """

    return machine_for(locate(address))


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


def locate(address: str, near: str = "", loopback_on: str = "") -> Origin:
    """Match a forwarding address to a machine, and if certain, a container.

    ``near`` is the forwarding proxy's machine, and ``loopback_on`` the machine
    a loopback address was read on.
    """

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
            claimed = _listening(loopback_on, port)
            return Origin(address=address, host=loopback_on, container=claimed[0] if len(claimed) == 1 else "")
        found = [
            (machine, claimed)
            for machine in declared_machines()
            if (claimed := _listening(str(machine.get("name", "")), port))
        ]
        if len(found) == 1:
            machine, claimed = found[0]
            return Origin(
                address=address,
                host=str(machine.get("name", "")),
                container=claimed[0] if len(claimed) == 1 else "",
            )
        return Origin(address=address)
    name = machines_index().resolve(host_address)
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
        hosts = _containers_by_name().get(host_address, [])
        if near and near in hosts:
            return Origin(address=address, host=near, container=host_address)
        if len(hosts) == 1:
            return Origin(address=address, host=hosts[0], container=host_address)
        # Nothing HQ holds says what is there. The address stays on the page,
        # which is the true answer and the one an operator can act on.
        return Origin(address=address)
    claimed = _listening(name, port)
    return Origin(
        address=address,
        host=name,
        container=claimed[0] if len(claimed) == 1 else "",
    )


def _listening(host: str, port: str) -> list[str]:
    """Containers answering on one port of one machine, seen or declared.

    A container sharing the machine's network publishes nothing for Docker to
    report, so a sweep cannot find it by port and the declaration is the only
    thing that can say. Both are read, because a machine can be running one of
    each and the answer must not depend on which.
    """

    if not host or not port.isdigit():
        return []
    return _answering().get((host, int(port)), [])


def reads_containers_on(host: str) -> bool:
    """Whether the last container reading lists ``host``: only then is a port
    no container publishes there something HQ can say."""

    records, _declared = _container_reads()
    return bool(host) and any(record.host == host for record in records)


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


@projected
def _answering() -> dict[tuple[str, Any], list[str]]:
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

    records, declared = _container_reads()
    for record in records:
        note(record.host, record.name, record.ports)
    for spec in declared:
        note(spec.get("host"), spec.get("name"), spec.get("serves_ports"))
    return {key: sorted(names) for key, names in found.items()}
