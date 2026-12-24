"""What the internet can reach, and how bad that is.

Derived from the service paths HQ already walks (``application.paths``), and
nothing is polled for it, so a problem can be ranked by who can reach what it
is about. The levels, a thing's exposure and the urgency each sets are
docs/Derived-Facts.md#exposure.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import ip_address

from hq.domains.control_plane.names import access_covers, normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.control_plane.observations.cloudflare import AccessAppRecord
lazy from hq.domains.control_plane.observations.host import HostPerimeterRecord

from .absence import NOT_CHECKED
from .facts import Subject, readings
from .path_model import Route
from .projection import projected, read_once
from .reach import LOCAL_NETWORK, PUBLIC, UNKNOWN as UNKNOWN_REACH, Reach, narrowed, network_of, reach_of
from .tone import Tone, TonedChoices
lazy from . import paths
lazy from .containers.running import containers
lazy from .paths import path_to, routed_names


class Level(TonedChoices):
    """How open a thing is, worst first: the order a page lists them and the
    index a ranking compares. Unknown ranks next to open, because for all HQ
    knows it is open.

    Internet-facing is drawn plainly, since a public site is meant to be; only
    what HQ could not read is a warning, and exposure raises urgency where it
    matters, on the finding. A private route says its ``Reach``, the one
    wording of who is inside, so a page's header and its path never disagree.
    """

    OPEN = "open", Tone.NEUTRAL, "Open to the internet"
    UNKNOWN = "unknown", Tone.ATTENTION, f"Reach {NOT_CHECKED.why}"
    GATED = "gated", Tone.NEUTRAL, "Open to the internet, behind a login"
    PRIVATE = "private", Tone.NEUTRAL, "Private"
    UNROUTED = "unrouted", Tone.NEUTRAL, "Not reachable"


OPEN, UNKNOWN, GATED, PRIVATE, UNROUTED = LEVELS = tuple(Level)
# A few words each, for a table column; the sentence says the rest.
SHORT = {
    OPEN: "Internet",
    GATED: "Internet, behind a login",
    UNKNOWN: NOT_CHECKED.head,
    UNROUTED: "Not reachable",
}
# What a serious problem becomes at each exposure. Unknown keeps it serious.
_SERIOUS_AT = {
    OPEN: Tone.SERIOUS,
    GATED: Tone.ATTENTION,
    PRIVATE: Tone.ATTENTION,
    UNKNOWN: Tone.SERIOUS,
    UNROUTED: Tone.NEUTRAL,
}
# The ports a machine's front door answers on: a request routed to the machine
# lands on whichever container publishes one of them.
FRONT_DOOR_PORTS = frozenset({80, 443})


@dataclass(frozen=True, slots=True)
class RouteExposure:
    """One route to one name, and who it lets in."""

    hostname: str
    level: Level
    line: str
    via: str
    # Who the route lets in: the internet for open and gated, the tailnet or
    # the home network for private.
    reach: Reach = UNKNOWN_REACH
    # The readings that gate the name: "Behind Access: Example app".
    gates: tuple[str, ...] = ()
    # Gates in front of some paths only, which leave the name as it was.
    path_gates: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return self.reach.label if self.level == PRIVATE else self.level.label

    @property
    def short(self) -> str:
        return self.reach.label if self.level == PRIVATE else SHORT[self.level]

    @property
    def rank(self) -> tuple[int, int, str]:
        """Worst first: the level, then within it the wider audience."""

        return LEVELS.index(self.level), self.reach.rank, self.hostname


@dataclass(frozen=True, slots=True)
class Exposure:
    """The routes reaching one thing, worst first."""

    routes: tuple[RouteExposure, ...] = ()
    # False when HQ has not read everything that could route to it, so an
    # empty ``routes`` means "not known" rather than "nothing".
    known: bool = True

    @property
    def level(self) -> Level:
        if self.routes:
            return self.routes[0].level
        return UNROUTED if self.known else UNKNOWN

    @property
    def label(self) -> str:
        worst = self.worst
        return worst.label if worst is not None else self.level.label

    @property
    def tone(self) -> str:
        return self.level.tone

    @property
    def short(self) -> str:
        worst = self.worst
        return worst.short if worst is not None else SHORT[self.level]

    @property
    def reach(self) -> Reach:
        """Who the worst route lets in; unknown when no route was walked."""

        worst = self.worst
        return worst.reach if worst is not None else UNKNOWN_REACH

    @property
    def worst(self) -> RouteExposure | None:
        return self.routes[0] if self.routes else None

    @property
    def sentence(self) -> str:
        """ "Open to the internet as shop.example.com", or why it is not."""

        worst = self.worst
        if worst is None:
            # Said of the thing itself, so it stands alone as a finding's reason.
            return "No route reaches it" if self.level == UNROUTED else self.label
        gate = f" ({'; '.join(worst.gates)})" if worst.gates else ""
        partial = f"; login only at {', '.join(worst.path_gates)}" if worst.path_gates else ""
        return f"{worst.label} as {worst.hostname}{gate}{partial}"


def worse(one: Level, other: Level) -> Level:
    return one if LEVELS.index(one) <= LEVELS.index(other) else other


def status_at(status: Tone, level: Level) -> Tone:
    """How urgent a problem of ``status`` is at exposure ``level``.

    Only exposure lowers it: a serious problem nothing routes to is
    information, never the other way round. An attention item stays attention
    wherever it is reachable, and is information where nothing reaches it.
    """

    if status == Tone.SERIOUS:
        return _SERIOUS_AT[level]
    if status == Tone.ATTENTION and level == UNROUTED:
        return Tone.NEUTRAL
    return status


def gates_of(hostname: str) -> tuple[str, ...]:
    """The readings that admit only whom they allow in front of all of ``hostname``."""

    return tuple(dict.fromkeys(label for label, paths in _gates(hostname) if not paths))


def path_gates_of(hostname: str) -> tuple[str, ...]:
    """The paths of ``hostname`` a gate stands in front of, when none covers
    all of it: the name stays as open as it was, and these are the parts that
    are not."""

    return tuple(dict.fromkeys(path for _label, paths in _gates(hostname) for path in paths))


def _gates(hostname: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    subject = Subject.of(hostnames=(hostname,))
    return tuple(
        # A gate that states no scope for the name (an access list on a proxy
        # host) covers the host it is attached to.
        (
            f"{joined.relation}: {joined.title}".rstrip(": "),
            (gated_paths(joined.record, hostname) if isinstance(joined.record, AccessAppRecord) else None) or (),
        )
        for joined in readings().about(subject)
        if joined.spec.restricts and joined.on.hostnames
    )


def gated_paths(application: AccessAppRecord, hostname: str) -> tuple[str, ...] | None:
    """The paths a gate's scopes cover on ``hostname``, () when one covers all
    of it, or None when none names it.

    A gate scoped as ``host/wp-admin*`` protects that path, not the name: the
    rest of the site answers anyone. Only a bare host, ``host/`` or ``host/*``
    stands in front of everything. A scope's host names ``hostname`` as
    Cloudflare Access matches it, wildcards included.
    """

    host, _, path = application.domain.partition("/")
    if not host or not access_covers(host, hostname):
        return None
    return () if path in ("", "*") else (f"/{path}",)


def public_name(route: Route) -> bool:
    """Whether the route starts at a record anyone on the internet can resolve:
    one of a public kind, or a reading's that is served as one (``fronted_as``)."""

    first = route.hops[0] if route.hops else None
    kind = first.source.kind if first is not None and first.source is not None else ""
    reading = OBSERVATIONS.get(kind)
    provider = PROVIDERS.get(reading.fronted_as if reading is not None else kind)
    return bool(provider is not None and provider.public_effect)


def route_reach(route: Route) -> Reach:
    """Who this route admits a request from: the internet, or the widest
    private network its answers are on, narrowed by any proxy on the way
    whose access list admits less. It never names a wider audience than the
    proxy admits."""

    found = _answer_reach(route)
    for hop in route.hops:
        found = narrowed(found, hop.admits)
    return found


def _answer_reach(route: Route) -> Reach:
    answers = tuple(str(hop.detail) for hop in route.hops if hop.step == "network")
    networks = {network_of(answer) for answer in answers}
    through_edge = any(hop.step == "edge" for hop in route.hops)
    if "public" in networks or (through_edge and public_name(route)):
        reachable = True
    elif networks:
        reachable = False
    else:
        # A public name whose answer HQ could not place: the internet can
        # resolve it, so it is not called private on a guess.
        reachable = public_name(route)
    if reachable:
        return PUBLIC
    # A name only a private resolver answers, at nothing HQ could place: the
    # widest private audience, since the narrower one would be a guess.
    found = reach_of(answers)
    return LOCAL_NETWORK if found is UNKNOWN_REACH else found


def route_level(hostname: str, route: Route) -> Level:
    """Open, gated or private: which networks this route admits a request from."""

    if route_reach(route) is not PUBLIC:
        return PRIVATE
    return GATED if gates_of(hostname) else OPEN


def exposure_of_name(hostname: str) -> Exposure:
    """Every route to ``hostname``, worst first."""

    name = normalized_hostname(hostname)
    return _exposure_of_name(name)


@projected
def _exposure_of_name(name: str) -> Exposure:
    found = []
    for route in path_to(name).routes:
        level = route_level(name, route)
        found.append(
            RouteExposure(
                hostname=name,
                level=level,
                line=route.line,
                via=route.via,
                reach=route_reach(route),
                gates=gates_of(name) if level == GATED else (),
                path_gates=path_gates_of(name) if level == OPEN else (),
            )
        )
    return Exposure(tuple(sorted(found, key=lambda item: item.rank)))


def exposure_of_names(hostnames: Iterable[str]) -> Exposure:
    """The worst-first routes over several names: what serves them all."""

    routes = [route for name in sorted(set(hostnames)) for route in exposure_of_name(name).routes]
    return Exposure(tuple(sorted(routes, key=lambda item: item.rank)))


def publicly_answering(addresses: Iterable[str]) -> frozenset[int]:
    """The ports a perimeter check saw answer from the internet on these addresses."""

    subject = Subject.of(addresses=tuple(address for address in addresses if address))
    return frozenset(
        port for record in readings().records(HostPerimeterRecord, subject) for port in record.answered_publicly
    )


def exposure_of_container(item) -> Exposure:
    """What reaches one running container: the names routed to it, and any
    port it publishes that the perimeter check saw answer from the internet."""

    return read_once(f"exposure.container:{item.address}", lambda: _exposure_of_container(item))


@projected
def routed_containers() -> dict[tuple[str, str], frozenset[str]]:
    """``{(machine, container): names}``: every container a walked route ends at.

    From the paths themselves, so a route HQ only reads (a proxy host nobody
    declared) counts as much as one it declares.
    """

    found: dict[tuple[str, str], set[str]] = {}
    for name in routed_names():
        for route in path_to(name).routes:
            machine = ""
            for hop in route.hops:
                if hop.step == "machine":
                    machine = hop.name
                elif hop.step == "container" and machine:
                    found.setdefault((machine, hop.name), set()).add(name)
                elif hop.step == "ingress" and machine:
                    # Through the machine's front door: "" stands for whichever
                    # container publishes it, which the route does not name.
                    found.setdefault((machine, ""), set()).add(name)
    return {place: frozenset(names) for place, names in found.items()}


def listening_ports(item) -> tuple[int, ...]:
    """The host ports a container answers on: what it publishes, or, on the
    host's own network, what its image exposes, since there it binds them
    directly. An exposed port is the image's guess, and a port Docker
    publishes on every address for another container on the machine is held
    by that one, so the guess yields to it."""

    if not _on_host_network(item):
        return item.running.ports
    taken = published_ports().get(item.machine.name, frozenset())
    return tuple(port for port in item.runtime.exposed_ports if port not in taken) if item.runtime else ()


def may_answer_names(item) -> bool:
    """Whether a container answers on a web port, or may: what one on its
    machine's network listens on is known only once its settings are read."""

    return bool(FRONT_DOOR_PORTS.intersection(listening_ports(item))) or (
        item.runtime is None and _on_host_network(item)
    )


def _on_host_network(item) -> bool:
    return ((item.runtime and item.runtime.network_mode) or item.running.network_mode) == "host"


def _binds_every_address(host_ip: str) -> bool:
    """Whether a binding's address is none, or the unspecified one, which binds every address."""

    if not host_ip:
        return True
    try:
        return ip_address(host_ip).is_unspecified
    except ValueError:
        return False


@projected
def published_ports() -> dict[str, frozenset[int]]:
    """``{machine: ports}``: what Docker publishes on every address of each
    machine for its containers; without a runtime read, every port it lists."""

    found: dict[str, set[int]] = {}
    for item in containers():
        if _on_host_network(item):
            continue
        runtime = item.runtime
        ports = (
            item.running.ports
            if runtime is None
            else (
                int(binding.host_port)
                for binding in runtime.port_bindings
                if _binds_every_address(binding.host_ip) and binding.host_port.isdigit()
            )
        )
        found.setdefault(item.machine.name, set()).update(ports)
    return {machine: frozenset(ports) for machine, ports in found.items()}


def front_door_names(item) -> frozenset[str]:
    """The names routed through this container's machine's ingress, when this
    container is the one publishing the front door: a proxy is as exposed as
    the worst route it takes in, though no route names it."""

    if not FRONT_DOOR_PORTS.intersection(listening_ports(item)):
        return frozenset()
    return routed_containers().get((item.machine.name, ""), frozenset())


def _exposure_of_container(item) -> Exposure:
    names = {
        *item.serves,
        *routed_containers().get((item.machine.name, item.running.name), ()),
        *front_door_names(item),
    }
    named = exposure_of_names(names)
    machine = item.machine
    answering = publicly_answering((*machine.addresses, machine.address))
    ports = sorted(port for port in item.running.ports if port in answering)
    direct = tuple(
        RouteExposure(
            hostname=f"{machine.name}:{port}",
            level=OPEN,
            line=f"Port {port} on {machine.name}",
            via="Published port",
            reach=PUBLIC,
        )
        for port in ports
    )
    # Nothing routes to it only when HQ read every routing kind and, for a
    # container publishing ports, checked which answer from the internet.
    checked = set(item.running.ports) <= _ports_tried(machine)
    return Exposure(
        tuple(sorted((*direct, *named.routes), key=lambda route: route.rank)),
        known=paths.reads_every_route() and checked,
    )


def _ports_tried(machine) -> frozenset[int]:
    """The ports a perimeter check tried on the machine's public addresses."""

    addresses = (*machine.addresses, machine.address)
    subject = Subject.of(addresses=tuple(address for address in addresses if address))
    records = readings().records(HostPerimeterRecord, subject)
    return frozenset(port for record in records if record.public_addresses for port in record.ports_checked)
