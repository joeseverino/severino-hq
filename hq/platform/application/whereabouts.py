"""Where an address is served: the machine it belongs to and, when certain, the container answering on it."""

from dataclasses import dataclass
from typing import Annotated, NamedTuple

from django.conf import settings
from pydantic import Field, computed_field

from hq.config.networks import is_loopback
from hq.config.serve import LISTENS_AT
from hq.domains.control_plane.observations.caddy import CaddyServerRecord
from hq.domains.control_plane.observations.github import ComposeImage
from hq.domains.control_plane.observations.portainer import ContainerRecord, RuntimeRecord
from hq.platform.application.labels import dotted
from hq.platform.core.network import host_of, join_endpoint, split_endpoint

from .connections.rows import connection_rows
from .containers.state import ContainerState
from .describe import Describe
from .entity_links import EntityLink, entity_link
from .images import ImageRef
from .infrastructure import declared_machines
from .locate import machines_index, points_at_host
from .projection import projected
lazy from .app_updates import composed
lazy from .containers.running import compose_files
lazy from .facts import last_held, sightings
lazy from .github_public import repository_key
lazy from .known_hosts import operator
lazy from .machines import running_on
lazy from .reach import answers_nothing, network_of
lazy from .request.path import own_container_id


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
        """Whether the name points at an address where nothing answers (``answers_nothing``)."""

        return not self.known and not self.serving and answers_nothing(host_of(self.address))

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

    ``on`` is the machine the address was read on, "" where nothing says: a
    loopback address is that machine's own, so without one it is nowhere HQ
    can name. Nor is a container's name, which Compose's own network resolves
    beside the proxy that forwards to it.
    """

    host_address, port = split_endpoint(address)
    if machine := _machine_at(host_address, on):
        return Origin(address, machine, holder(machine, port, at=host_address))
    named = _named().get((on, host_address), frozenset())
    return Origin(address, on, next(iter(named))) if len(named) == 1 else Origin(address)


# ----- Which container holds a port ------------------------------------------

# The ports a machine's reverse proxy answers on.
FRONT_DOOR_PORTS = frozenset({80, 443})


class _Ports(NamedTuple):
    """Which containers answer on each port of each machine."""

    held: dict[tuple[str, int], frozenset[str]]
    # Those that are not running would, once started.
    kept: dict[tuple[str, int], frozenset[str]]


@projected
def _runtimes() -> dict[tuple[str, str], RuntimeRecord]:
    return {(record.host, record.container): record for _at, record in last_held(RuntimeRecord)}


@projected
def _named() -> dict[tuple[str, str], frozenset[str]]:
    """The containers of each machine a name means there: its own, or its Compose service's."""

    found: dict[tuple[str, str], frozenset[str]] = {}
    for _at, record in last_held(ContainerRecord):
        runtime = _runtimes().get((record.host, record.name))
        for name in {record.name, runtime.service if runtime else ""} - {""}:
            found[record.host, name] = found.get((record.host, name), frozenset()) | {record.name}
    return found


@projected
def _composed() -> dict[tuple[str, str], ComposeImage]:
    """Each container's service as its app's Compose file in git declares it, by its machine and name."""

    return {
        (record.host, record.name): found
        for _at, record in last_held(ContainerRecord)
        if (runtime := _runtimes().get((record.host, record.name)))
        and (found := composed(compose_files().get((record.host, record.stack), ()), runtime.service))
    }


@projected
def _ports() -> _Ports:
    """Each port by the first of these that says who answers on it: what
    Docker binds, the address the app's Compose file asks its health at, the
    reverse proxy where the server says its Caddy runs, and HQ's own. Git may be
    ahead of what a machine runs, so what Docker says of it comes first."""

    doors = {opened_by(record.connection_ref) for _at, record in last_held(CaddyServerRecord) if record.running}
    said: tuple[dict[tuple[str, int], dict[int, set[str]]], ...] = ({}, {})
    for _at, record in last_held(ContainerRecord):
        runtime = _runtimes().get((record.host, record.name))
        bound = [int(each.host_port) for each in runtime.port_bindings if each.host_port.isdigit()] if runtime else []
        # Whatever else it answers on is the machine's own only on the machine's network.
        shares = on_host_network(record, runtime)
        sources = (
            (*record.ports, *bound),
            _asked_at(record) if shares else (),
            FRONT_DOOR_PORTS if shares and record.host in doors and _is_caddy(record.image) else (),
            LISTENS_AT[1:] if shares and _is_hq(record) else (),
        )
        into = said[not ContainerState.read(record.state).running]
        for rank, ports in enumerate(sources):
            for port in ports:
                into.setdefault((record.host, port), {}).setdefault(rank, set()).add(record.name)
    return _Ports(*({at: frozenset(ranks[min(ranks)]) for at, ranks in found.items()} for found in said))


def _asked_at(record: ContainerRecord) -> tuple[int, ...]:
    """The port of its machine its app's Compose file asks its health at."""

    found = _composed().get((record.host, record.name))
    host, port = split_endpoint(found.get("health", "") if found else "")
    return (int(port),) if port and _machine_at(host, record.host) == record.host else ()


def on_host_network(record: ContainerRecord, runtime: RuntimeRecord | None) -> bool:
    """Whether it shares its machine's network, where Docker reports no port of it."""

    return ((runtime and runtime.network_mode) or record.network_mode) == "host"


def _is_caddy(image: str) -> bool:
    ref = ImageRef.parse(image)
    return ref is not None and "caddy" in ref.name.rpartition("/")[2]


def _is_hq(record: ContainerRecord) -> bool:
    """Whether it is the container this process runs in, or runs the image this build is."""

    ref, own = ImageRef.parse(record.image), repository_key(settings.SEVERINO_HQ_SOURCE)
    return bool(own and ref and repository_key(ref.github) == own) or bool(
        record.id and record.id[:12] == own_container_id()
    )


def holders(machine: str, port: str | int, *, at: str = "") -> tuple[str, ...]:
    """The containers said to answer on a port of ``machine``, reached ``at``
    the address or name given ("" for any): the running ones, else those that
    would once started; several where nothing tells them apart."""

    if not str(port).isdigit():
        return ()
    there, ports = (machine, int(port)), _ports()
    names = ports.held.get(there) or ports.kept.get(there) or ()
    return tuple(sorted(name for name in names if not at or _bound_at(at, machine, name, port)))


def _bound_to(machine: str, container: str, port: str | int) -> list[str]:
    """The addresses Docker binds a port of ``machine`` at for a container; none where that was not read."""

    runtime = _runtimes().get((machine, container))
    return [each.host_ip for each in runtime.port_bindings if each.host_port == str(port)] if runtime else []


# What Docker says of a port bound at every address.
_EVERYWHERE = frozenset({"", "0.0.0.0", "::"})  # noqa: S104 - read, never bound


def _bound_at(at: str, machine: str, container: str, port: str | int) -> bool:
    """Whether what is asked for ``at`` reaches a container's port: a name's
    address is not known here, so only what loopback alone holds is ruled out for one."""

    bound = _bound_to(machine, container, port)
    if not bound or not _EVERYWHERE.isdisjoint(bound):
        return True
    if is_loopback(at):
        return any(map(is_loopback, bound))
    return at in bound if network_of(at) else not all(map(is_loopback, bound))


def on_loopback(machine: str, container: str, port: str | int) -> bool:
    """Whether a container publishes a port on its machine's loopback alone."""

    bound = _bound_to(machine, container, port)
    return bool(bound) and all(map(is_loopback, bound))


def holder(machine: str, port: str | int, *, at: str = "") -> str:
    """The one of ``holders``, "" where none is known, or several are."""

    names = holders(machine, port, at=at)
    return names[0] if len(names) == 1 else ""


def front_door(machine: str) -> str:
    """The container running as the reverse proxy of ``machine``: its proxy."""

    return holder(machine, 443) if (machine, 443) in _ports().held else ""


def ports_held(machine: str, container: str) -> tuple[int, ...]:
    """The ports of ``machine`` a running container holds; none for one that is not running."""

    return tuple(sorted(port for (at, port), names in _ports().held.items() if at == machine and container in names))


def held_ports(machine: str) -> frozenset[int]:
    """The ports of ``machine`` its running containers hold."""

    return frozenset(port for at, port in _ports().held if at == machine)


def hands_on(machine: str, container: str) -> str:
    """The one address a sign-in in front of another app sends whom it let in
    to, as its Compose file in git says it; "" for any other container."""

    found = _composed().get((machine, container))
    named = found.get("upstreams", []) if found else []
    return join_endpoint(*split_endpoint(named[0])) if len(named) == 1 else ""


def nothing_on(machine: str, address: str) -> bool:
    """Whether HQ can say nothing answers at ``address``'s port of
    ``machine``: its containers are read now, none is said to, and none runs
    on the machine's own network answering where nothing HQ reads says."""

    here = [held.record for held in sightings(ContainerRecord) if held.now and held.record.host == machine]
    return (
        bool(here)
        and not holders(machine, split_endpoint(address)[1])
        and not any(
            ContainerState.read(record.state).running
            and on_host_network(record, _runtimes().get((machine, record.name)))
            and not ports_held(machine, record.name)
            for record in here
        )
    )


def answering(machine: str, port: int) -> tuple[tuple[str, RuntimeRecord | None], ...]:
    """Each running container answering on a port of ``machine``, with how it
    is run: those that hold it, else the one on the machine's network whose
    image alone exposes it, a guess at what its settings opened."""

    here = {name: runtime for (at, name), runtime in _runtimes().items() if at == machine}
    if (machine, port) not in _ports().held:
        guessed = [
            name
            for name, runtime in here.items()
            if port in runtime.exposed_ports
            and runtime.network_mode == "host"
            and (found := running_on(machine, name))
            and found.seen.state.running
        ]
        return ((guessed[0], here[guessed[0]]),) if len(guessed) == 1 else ()
    return tuple((name, here.get(name)) for name in holders(machine, port))


def reads_runtimes(machine: str) -> bool:
    """Whether HQ read how the containers of ``machine`` are run."""

    return any(at == machine for at, _name in _runtimes())
