"""The machines HQ knows about, and everything that ties to one.

A machine is named in a container's record, a proxy's forwarding address, what
a Portainer reaches and a certificate's install list; this is where those meet,
so "what is on this machine" is one page rather than four. Observation first: a
machine exists because something reported it, and a declaration is for the
printer and the offline CA, which nothing will ever sweep.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, TypedDict

from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations.glance import MachineReading
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, ContainerRecord
from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
from hq.domains.control_plane.providers import PROVIDERS, read_spec
from hq.platform.core.network import host_of, join_endpoint

from .automation_adoption import generation
from .containers.running import Running, container_watchers
from .containers.state import ContainerCount
from .derivations import derivation
from .derived_inputs import CATALOG_READS, estate_variant
from .hq_self import hq_hostnames, hq_machine, listens_at
from .integration_specs import DetailRead, ListRead, ResourceSpec, typed_keys
from .locate import machines_index, observed_answers, points_at_host
from .machine_aliases import device_machines, same_machine
from .projection import projected
from .security import Capability
from .tailnet import TAILNET_KIND, Device, devices
from .tone import Tone, Toned
lazy from . import derived_reads
lazy from .answers.machine import MachineRecord, MachineRow
lazy from .connections.lifecycle import WORKING, Lifecycle, connection_standing
lazy from .connections.rows import connection_rows
lazy from .entity_links import entity_link
lazy from .facts import Subject, emptied_through, kept_by, routes_read, sightings
lazy from .infrastructure import enabled_resources
lazy from .machine_roles import role_context, roles_of
lazy from .reach import network_of
lazy from .service_facets import connected_kinds
lazy from .service_list import served_from
lazy from .whereabouts import locate


class MachineState(Toned):
    """Whether a machine is there, as its one state pill says it."""

    ONLINE = "online", Tone.GOOD
    # A laptop or phone that is off is away, not down.
    AWAY = "away", Tone.NEUTRAL
    OFFLINE = "offline", Tone.SERIOUS
    # A connection reaches it and did not answer: the credential may be what broke.
    NOT_ANSWERING = "not answering", Tone.SERIOUS
    UNMONITORED = "not monitored", Tone.NEUTRAL
    # The tailnet knows it, and has not answered since it was read.
    NOT_READ = "not read", Tone.NEUTRAL


def in_states(states: Iterable[str]) -> str:
    """How many machines are in each state, in the order the states first
    appear ("2 online, 1 away"): what the dashboard and the machines page say."""

    states = list(states)
    return ", ".join(f"{states.count(state)} {state}" for state in dict.fromkeys(states))


@dataclass(frozen=True, slots=True)
class Machine:
    """One machine, and everything HQ can say about it without being told."""

    name: str
    role: str = ""
    # The declaration that says what this machine is, when HQ holds one. A page
    # that prints a role and then says nothing declares the machine is
    # describing the same record twice and disowning it once.
    declaration: str = ""
    # How HQ gets to it, as connection refs. More than one is normal: a machine
    # can be an SSH transport and a Portainer environment at once, and which is
    # in play depends on what is being asked of it. Includes the tailnet
    # connection that read the machine's device.
    reached_by: tuple[str, ...] = ()
    # The subset whose credential opens something on the machine: a shell or a
    # Docker environment. What telemetry can be read through.
    opened_by: tuple[str, ...] = ()
    # Other names this same machine is known by. Two credentials naming one
    # machine differently is normal, and keeping them apart splits its facts
    # across two rows.
    aliases: tuple[str, ...] = ()
    address: str = ""
    # Every address HQ knows reaches this machine. A machine on a tailnet has
    # at least two, and which one is right depends on where the client is,
    # so a page that prints one of them is answering a question it was not
    # asked.
    addresses: tuple[str, ...] = ()
    containers: tuple[Running, ...] = ()
    # Controller readings belong to the declaration for this machine. Keeping
    # them on the read model means the dashboard, machine page, and adapters all
    # project the same observation instead of each owning a cache.
    telemetry: MachineReading | None = None
    telemetry_observed_at: Any = None

    @property
    def on_show(self) -> tuple[Running, ...]:
        return tuple(item for item in self.containers if not item.hidden)

    @property
    def folded(self) -> tuple[Running, ...]:
        """Watched exactly like the rest, just not what you came to look at."""

        return tuple(item for item in self.containers if item.hidden)

    resources: tuple[str, ...] = field(default_factory=tuple)
    # Whether HQ itself runs here, and the names it answers at. Derived; see
    # ``application.hq_self``. Never a declaration.
    runs_hq: bool = False
    hq_hostnames: tuple[str, ...] = ()
    # What it does for the estate, derived; see ``application.machine_roles``.
    roles: tuple[Any, ...] = ()

    @property
    def public_addresses(self) -> tuple[str, ...]:
        """Public addresses the machine's tailnet client reports."""

        return self.presence.public_addresses if self.presence is not None else ()

    # What the tailnet says about it, where the tailnet knows it at all.
    presence: Device | None = None

    @property
    def subject(self) -> Subject:
        """What a reading about this machine names it by: its machine names,
        its addresses, and its tailnet device with the lock key it holds."""

        device = self.presence
        return Subject.of(
            machines=(self.name, *self.aliases),
            addresses=self.addresses,
            keys=(device.lock_key or "",) if device is not None else (),
            devices=(device.node_id,) if device is not None else (),
        )

    @property
    def is_server(self) -> bool:
        """Whether HQ runs here or manages it: HQ itself, a credential that
        opens a shell or a Docker environment on it, or a declaration that
        runs on it. A person's own device is none of these."""

        return self.runs_hq or bool(self.opened_by) or bool(self.resources)

    @property
    def url(self) -> str:
        return self.link.url

    @property
    def link(self):
        return entity_link("machine", self.name)

    @property
    def containers_visible(self) -> bool:
        """Whether any connected credential reads containers, so "none" is a reading."""

        return bool(self.containers) or CONTAINER_KIND in connected_kinds()

    @property
    def container_count(self) -> ContainerCount:
        return ContainerCount.of(container.state for container in self.containers)

    # Whether any credential that reaches this answered on the last sweep. A
    # machine nothing can reach is not necessarily down (the credential may be
    # what broke) so this says what HQ knows rather than what is true, and the
    # page it feeds says which of the two it means.
    #
    # Passed in rather than looked up, because a board of these would otherwise
    # ask the same table once per row.
    reachable: bool = False
    # Each of ``reached_by`` that is not working, to the word its state is said in.
    troubled: dict[str, str] = field(default_factory=dict)

    @property
    def state(self) -> MachineState:
        """The one state pill a machine shows.

        Presence decides while the tailnet reports the machine: a device that is
        offline reads as offline whatever a credential says. Without it, a
        connection that answered means the machine is up; one that did not is
        said as that, since the credential may be what broke, and a device the
        tailnet stopped answering for is not read. Which connection
        sees it is the "Reached through" column's to say.
        """

        presence = self.presence
        if presence is not None and presence.online is not None:
            if presence.online:
                return MachineState.ONLINE
            return MachineState.AWAY if presence.personal else MachineState.OFFLINE
        if self.reachable:
            return MachineState.ONLINE
        if presence is not None:
            return MachineState.NOT_READ
        return MachineState.NOT_ANSWERING if self.reached_by else MachineState.UNMONITORED


def _own(address: str) -> bool:
    """Whether an address says where a machine is. A loopback address is
    every machine's name for itself, so it places none of them."""

    host = host_of(address)
    return network_of(host) != "loopback" and host.lower() != "localhost"


# Asked where a run is let through, so never served while refreshed (``ahead``).
@derivation("estate.machines", reads=CATALOG_READS, vary=lambda: (*estate_variant(), generation()), ahead=0)
def machine_catalog() -> tuple[Machine, ...]:
    """Every machine anything has reported, with what ties to it."""

    connections = connection_rows()
    containers = containers_by_host()
    opened = _reached(connections)
    declared = _declarations()
    present = devices()
    # The same index every other surface places an address through.
    addresses = _host_addresses(containers)
    index = machines_index()
    resources = _resources_by_host()
    states = {connection.connection_ref: connection_standing(connection) for connection in connections}
    answered = {ref for ref, state in states.items() if state in WORKING}
    standing = defaultdict(lambda: Lifecycle.UNPROBED.label, {ref: state.label for ref, state in states.items()})
    aliases = same_machine(index, addresses, connections)
    placed = device_machines(index, present, aliases)
    # A machine answers to its device's label too, often not the name HQ uses.
    aliases.update({present[key].label: name for key, name in placed.items() if present[key].label != name})
    device_of = {name: present[key] for key, name in reversed(placed.items())}
    reached = _with_tailnet(opened, present, placed, connections)
    # A declared machine counts on its own; declaring one is a deliberate act.
    names = set(containers) | set(reached) | set(resources) | set(declared) | set(device_of)
    canonical = sorted(names - set(aliases))
    hq_names = hq_hostnames()
    hq_on = hq_machine(
        index,
        hq_names,
        observed_answers() if hq_names else {},
        served_at=listens_at()[0],
        devices=present.values(),
    )
    hq_on = aliases.get(hq_on, hq_on)
    return _with_roles(
        Machine(
            name=name,
            role=declared.get(name, Declared()).role,
            declaration=declared.get(name, Declared()).key,
            presence=device_of.get(name),
            telemetry=declared.get(name, Declared()).telemetry,
            telemetry_observed_at=declared.get(name, Declared()).telemetry_observed_at,
            reachable=any(ref in answered for ref in _refs(reached, name, aliases)),
            troubled={ref: standing[ref] for ref in _refs(reached, name, aliases) if ref not in answered},
            reached_by=_refs(reached, name, aliases),
            opened_by=_refs(opened, name, aliases),
            aliases=tuple(sorted(alias for alias, target in aliases.items() if target == name)),
            address=(
                next(filter(_own, (addresses.get(name, ""),)), "")
                or _address(name, connections)
                # Told, rather than found. A machine nothing sweeps still has
                # an address (it is how a proxy forwarding there was matched
                # to it in the first place) and printing nothing while the
                # declaration right below says otherwise is the page arguing
                # with itself.
                or next(iter(declared.get(name, Declared()).addresses), "")
            ),
            addresses=tuple(
                dict.fromkeys(
                    [
                        address
                        for address in (
                            addresses.get(name, ""),
                            _address(name, connections),
                        )
                        if address and _own(address)
                    ]
                    + list(declared.get(name, Declared()).addresses)
                    + list(device_of[name].addresses if name in device_of else ())
                )
            ),
            # Gathered across aliases like everything else here. A machine known
            # by two names runs one set of containers.
            containers=tuple(containers.get(name, ()))
            + tuple(item for alias, target in aliases.items() if target == name for item in containers.get(alias, ())),
            resources=tuple(sorted(resources.get(name, ()))),
            runs_hq=name == hq_on,
            hq_hostnames=hq_names if name == hq_on else (),
        )
        for name in canonical
    )


def _with_roles(machines) -> tuple[Machine, ...]:
    context = role_context()
    return tuple(replace(item, roles=roles_of(item, context)) for item in machines)


def _host_addresses(containers: dict[str, list[Running]]) -> dict[str, str]:
    """Where the sweep says each name it filed containers under actually is."""

    return {host: found[0].host_address for host, found in containers.items() if found and found[0].host_address}


@dataclass(frozen=True, slots=True)
class MachineIndex:
    """Which of the catalog's machines a name, an address or a tailnet device's key is.

    Read after the catalog, for whatever holds one of them; what the catalog
    itself is built from is placed by ``locate.machines_index``.
    """

    by_name: Mapping[str, Machine]
    by_address: Mapping[str, Machine]
    # The machine HQ runs on, where an address names one.
    own: Machine | None

    @property
    def by_device(self) -> Mapping[str, Machine]:
        """Each machine by its tailnet device's key, read only for what holds one."""

        return _by_device()

    def named(self, name: Any) -> Machine | None:
        """The machine called this in any letter case: by its name, else by an
        alias (a tailnet device's name) or the key it was declared under."""

        return self.by_name.get(str(name or "").strip().lower())

    def at(self, endpoint: Any) -> Machine | None:
        """The machine answering at this address, never one merely named like it."""

        return self.by_address.get(host_of(endpoint).lower())

    def of(self, value: Any) -> Machine | None:
        """The machine a name, a tailnet device's key or an address stands for."""

        return self.named(value) or self.by_device.get(str(value or "")) or self.named(host_of(value)) or self.at(value)


@projected
def machine_index() -> MachineIndex:
    """The machine catalog by everything that names one, read once per projection."""

    catalog = machine_catalog()
    # A machine's own name is never displaced by another's alias.
    by_name = {item.name.lower(): item for item in catalog}
    for item in catalog:
        for alias in filter(None, (*item.aliases, item.declaration)):
            by_name.setdefault(alias.lower(), item)
    # A declared machine owns an address it shares with one only found.
    by_address: dict[str, Machine] = {}
    for item in sorted(catalog, key=lambda item: not item.declaration):
        for address in item.addresses:
            by_address.setdefault(host_of(address).lower(), item)
    return MachineIndex(
        by_name,
        by_address,
        next((item for item in catalog if item.runs_hq), None),
    )


@projected
def _by_device() -> Mapping[str, Machine]:
    by_name = machine_index().by_name
    return {key: found for key, device in devices().items() if (found := by_name.get(device.label.lower()))}


def machine(name: str) -> Machine | None:
    """The machine of this name, as ``MachineIndex.named`` finds it."""

    return machine_index().named(name)


@projected
def containers_by_host() -> dict[str, list[Running]]:
    """Each machine's containers, by the name its listing files them under:
    as they are where their connection answers, and as last read
    (``Running.as_last_read``) where it has not since, or where the listing
    came back empty (``emptied``). Every reader of a container's state reads it here."""

    watchers = container_watchers()
    found: dict[str, list[Running]] = {}
    for held in sightings(ContainerRecord):
        if held.record.host:
            running = Running.of(held.record, held.read_at, watchers)
            found.setdefault(held.record.host, []).append(running if held.now else running.as_last_read())
    for part in emptied_through(CONTAINER_KIND, ""):
        found.setdefault(part.part, []).extend(
            Running.of(
                ContainerRecord.model_validate(resource.spec), resource.last_observed_at, watchers
            ).as_last_read()
            for resource in part.resources
        )
    return found


def _reached(connections: tuple[ProviderConnection, ...]) -> dict[str, set[str]]:
    """Which connections reach which machine.

    Two shapes, because there are two ways a credential names a machine. A
    Portainer reports the environments it holds, and each is a machine. An SSH
    transport *is* a machine: the connection's own name is what HQ calls the
    thing at the other end of it.
    """

    found: dict[str, set[str]] = {}
    for connection in connections:
        if _reaches_machines(connection.provider):
            for name in connection.reaches:
                found.setdefault(str(name), set()).add(connection.connection_ref)
        # A connection that opens a shell somewhere *is* that somewhere.
        # Recognized by pointing at a host and a port rather than at a URL,
        # which is what an ssh_transport projection produces and nothing else
        # does, so a machine HQ can log into is a machine whether or not
        # anything else ever mentions it.
        if points_at_host(connection.endpoint):
            found.setdefault(connection.connection_ref, set()).add(connection.connection_ref)
    return found


def _with_tailnet(
    opened: dict[str, set[str]],
    present: dict[str, Device],
    placed: dict[str, str],
    connections: tuple[ProviderConnection, ...],
) -> dict[str, set[str]]:
    """``opened``, plus the machine each tailnet device is, reached through the connection that read it.

    A tailnet credential's probe names no machines, but every device in its
    reading is on the tailnet it opens: the tailnet connections of the
    controller that took the reading.
    """

    providers = set(PROVIDERS[TAILNET_KIND].connection_providers)
    by_controller: dict[str, set[str]] = {}
    for connection in connections:
        if connection.provider in providers:
            by_controller.setdefault(connection.controller_id, set()).add(connection.connection_ref)
    found = {name: set(refs) for name, refs in opened.items()}
    for key, device in present.items():
        if refs := by_controller.get(device.controller_id, set()):
            found.setdefault(placed[key], set()).update(refs)
    return found


def _refs(reached: dict[str, set[str]], name: str, aliases: dict[str, str]) -> tuple[str, ...]:
    """The connections reaching a machine under its own name or any alias."""

    return tuple(
        sorted(
            set(reached.get(name, ()))
            | {ref for alias, target in aliases.items() if target == name for ref in reached.get(alias, ())}
        )
    )


def _reaches_machines(provider: str) -> bool:
    """Whether what this kind of connection reaches are machines.

    ``reaches`` is deliberately polymorphic (a Portainer reports the machines
    it holds and a Cloudflare token reports the zones it may edit) and read the same
    way, a zone would appear on this page as though it were a server.
    """

    if not provider:
        return False
    # Told apart by what the providers behind the connection declare: one with
    # a ``host`` field is one whose things live on machines.
    return any(provider in spec.connection_providers and declares_host(kind) for kind, spec in PROVIDERS.items())


def _address(name: str, connections: tuple[ProviderConnection, ...]) -> str:
    """Where the machine is, when a credential pointing at it says so."""

    for connection in connections:
        if connection.connection_ref != name:
            continue
        if points_at_host(connection.endpoint):
            return connection.endpoint
    return ""


@dataclass(frozen=True, slots=True)
class Declared:
    """What HQ was told about a machine, as opposed to what it found."""

    role: str = ""
    key: str = ""
    addresses: tuple[str, ...] = ()
    telemetry: MachineReading | None = None
    telemetry_observed_at: Any = None


def _declarations() -> dict[str, Declared]:
    """Everything HQ was told, by machine name."""

    declared = [
        (resource.key, resource.spec)
        for resource in enabled_resources()
        if resource.kind == MACHINE_KIND and resource.spec.get("name")
    ]
    telemetry = kept_by(MachineReading, "key")
    result = {}
    for key, spec in declared:
        reading = telemetry.get(key)
        result[str(spec["name"])] = Declared(
            role=str(spec.get("role", "")),
            key=key,
            addresses=tuple(spec.get("addresses") or ()),
            telemetry=reading,
            telemetry_observed_at=reading.read_at if reading else None,
        )
    return result


def declares_host(kind: str) -> bool:
    """Whether a declaration of this kind names the machine it lives on.

    Read from the provider's spec rather than by looking for a ``host`` key, so
    a provider that starts naming machines is counted by having the field.
    """

    provider = PROVIDERS.get(kind)
    return provider is not None and "host" in provider.spec_type.model_fields


def _resources_by_host() -> dict[str, set[str]]:
    """Declarations that name a machine (:func:`declares_host`)."""

    found: dict[str, set[str]] = {}
    for resource in enabled_resources():
        host = str(resource.spec.get("host", "")).strip() if declares_host(resource.kind) else ""
        if host:
            found.setdefault(host, set()).add(resource.key)
    return found


# What a request for a name passes through on its way, by the facet of the
# record that sends it there: each is one more name a restart interrupts.
PASSES_THROUGH: dict[str, str] = {"dns": "resolves", "proxy": "routes"}


@dataclass(frozen=True, slots=True)
class Serving:
    """What one container answers for: each name it is the origin of
    (``names``), and each name a connection inside it holds the record of, by
    what it does for it (``PASSES_THROUGH``: a DNS server resolves its
    rewrites, a proxy routes its hosts)."""

    names: tuple[str, ...] = ()
    through: tuple[tuple[str, tuple[str, ...]], ...] = ()


@projected
def served_by() -> dict[tuple[str, str], Serving]:
    """``{(machine, container): Serving}``: which names each container answers
    for (``service_list.served_from``) and which it resolves or routes. Once
    per projection, so a page listing every container asks it once.
    """

    names = {key: found for key, found in served_from().items() if key[1]}
    holders = {row.connection_ref: key for key, rows in connections_inside().items() for row in rows}
    proxies = _proxies_at_logins()
    through: dict[tuple[str, str], dict[str, set[str]]] = {}
    # The shared read of every enabled declaration, not a query of its own.
    declared = ((PROVIDERS.get(resource.kind), resource.spec) for resource in enabled_resources())
    for provider, spec in (*declared, *routes_read()):
        if provider is None or provider.hostnames is None or provider.facet not in PASSES_THROUGH:
            continue
        ref = _held_through(spec, provider)
        holder = holders.get(ref) or (proxies.get(ref) if provider.facet == "proxy" else None)
        if holder is None:
            continue
        if found := read_spec(provider.kind, spec, provider.hostnames):
            hostnames = {name for name in map(normalized_hostname, found) if name}
            through.setdefault(holder, {}).setdefault(PASSES_THROUGH[provider.facet], set()).update(hostnames)
    return {
        key: Serving(
            names.get(key, ()),
            tuple((does, tuple(sorted(held))) for does, held in sorted(through.get(key, {}).items())),
        )
        for key in names.keys() | through.keys()
    }


@projected
def connections_inside() -> dict[tuple[str, str], tuple[ProviderConnection, ...]]:
    """``{(machine, container): connections}``: each reported connection whose
    endpoint is a container, placed the way every address HQ holds is placed
    (``whereabouts.locate``); a loopback endpoint is the controller's own machine."""

    found: dict[tuple[str, str], dict[str, ProviderConnection]] = {}
    for row in connection_rows():
        origin = locate(row.endpoint, loopback_on=row.controller_id) if row.endpoint else None
        if origin is not None and origin.host and origin.container:
            found.setdefault((origin.host, origin.container), {}).setdefault(row.connection_ref, row)
    return {key: tuple(rows.values()) for key, rows in found.items()}


def _proxies_at_logins() -> dict[str, tuple[str, str]]:
    """By a login's ref, the container answering HTTPS on the machine it opens:
    the proxy, where HQ holds a proxy's routes through that login. None where
    a connection of its own opens that container, which would hold its routes."""

    found, inside = {}, connections_inside()
    for row in connection_rows():
        if points_at_host(row.endpoint):
            origin = locate(join_endpoint(host_of(row.endpoint), "443"), loopback_on=row.controller_id)
            if origin.host and origin.container and (origin.host, origin.container) not in inside:
                found[row.connection_ref] = (origin.host, origin.container)
    return found


def _held_through(spec: dict[str, Any], provider: Any) -> str:
    """The connection a declaration's record is held through: the one it
    names, else the one connection of its provider's kinds, else none."""

    named = str(spec.get("connection_ref", "")).strip()
    if named:
        return named
    refs = {row.connection_ref for row in connection_rows() if row.provider in provider.connection_providers}
    return next(iter(refs)) if len(refs) == 1 else ""


class ContainerContext(TypedDict):
    machine: Machine | None
    running: Running | None
    serves: tuple[str, ...]


def container_context(host: str, name: str) -> ContainerContext:
    """What else a declared container is tied to, and what it is doing.

    The services are the inverse of the runtime claim: a service page resolves
    its origin to a machine and a container, so the containers that answer for a
    name are exactly the ones some service resolved to. Asked the other way
    (by matching published ports) a container on the host network answers for
    nothing, because Docker reports no ports for one.
    """

    found = machine(host)
    running = next(
        (item for item in (found.containers if found else ()) if item.name == name),
        None,
    )
    serving = served_by().get((found.name if found else host, name), Serving())
    return {"machine": found, "running": running, "serves": serving.names}


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "machines",
            "Machines",
            "Every machine anything reported, its roles, addresses and what runs on it.",
            Capability.READ,
            listing=ListRead(derived_reads.list_machines, item=MachineRecord, fields=typed_keys(MachineRow)),
            detail=DetailRead(derived_reads.get_machine, example="docker-host-01"),
            identifier="name",
            web_route="control_plane:machines",
        ),
    )


@dataclass(frozen=True, slots=True)
class Supervision:
    """The systemd unit that runs a container, as its label was last read."""

    unit: str
    # Whether HQ reaches the unit: only on the machine HQ runs on.
    reachable: bool


def supervision(resource: ManagedResource) -> Supervision | None:
    """The unit that runs the container a declaration names, or None for a
    container no unit runs (or one not read yet)."""

    spec = resource.spec or {}
    context = container_context(str(spec.get("host", "")), str(spec.get("name", "")))
    running, machine = context.get("running"), context.get("machine")
    if running is None or not running.unit:
        return None
    return Supervision(unit=running.unit, reachable=machine is not None and machine.runs_hq)
