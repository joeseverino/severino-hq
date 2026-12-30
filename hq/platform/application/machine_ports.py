"""Every port open or held on a machine, as one fact each: what holds it,
where it is bound, who the machine's own firewall lets in, who the tailnet
lets in, and where that leaves it.

Whether a port is open is derived here and nowhere else: each page, finding
and answer about one port reads this ``Port``, so no two of them disagree.

A machine's firewall is a list in the repository that holds its Caddy folder
(``firewall/<machine>/``), read with that folder. A machine with none has its
ports all the same, and nothing said of a firewall.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import chain
from typing import TYPE_CHECKING, NamedTuple

from hq.config.networks import is_loopback
from hq.domains.control_plane.observations.firewall import FirewallEnd, FirewallList, FirewallPath
lazy from hq.config.serve import LISTENS_AT
lazy from hq.domains.control_plane.connection_kinds import connection_kinds
lazy from hq.domains.control_plane.observations.caddy import CaddyRouteRecord
lazy from hq.domains.control_plane.observations.portainer import RuntimeRecord
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.network import host_of, split_endpoint

from .automation_manifest import selects
from .labels import Commit, Listed
from .projection import projected
from .tone import Tone, Toned
lazy from .answers.machine import FirewallPathPart, PathEndPart, PortPart
lazy from .automation_adoption import operation_registry, scan_result, scanned_files
lazy from .automation_heads import settled_at
lazy from .connections.rows import connection_rows
lazy from .entity_links import provider_label
lazy from .facts import sightings
lazy from .github_estate import repositories
lazy from .github_public import repository_key
lazy from .hq_self import site_label
lazy from .locate import machines_index, points_at_host
lazy from .machines import machine_index
lazy from .policy_links import PolicyNames
lazy from .tables import Cell
lazy from .tailnet import devices, policy
lazy from .web_addresses import commit_page
lazy from .whereabouts import answering, held_ports, holder, on_loopback, reads_runtimes

if TYPE_CHECKING:
    from .machines import Machine
    from .tables import Said

# Names for a port nothing HQ knows of on the machine serves.
WELL_KNOWN_PORTS = {
    22: "SSH",
    53: "DNS",
    80: "HTTP",
    443: "HTTPS",
    3389: "RDP",
    5432: "PostgreSQL",
}
# The port a proxy shows its certificate at, where the controller reads it.
HTTPS = 443
CADDY = "Caddy"
# A grant entry naming one port, with its protocol when it names one.
_ONE_PORT = re.compile(r"(?:(tcp|udp|sctp):)?([0-9]+)")


@dataclass(frozen=True, slots=True)
class Binding:
    """An address a port is bound at on its machine; "" for every address, and
    for every protocol."""

    address: str
    proto: str = ""


@dataclass(frozen=True, slots=True)
class Port:
    """One port on one machine: who the policy admits, where it is bound, what serves it."""

    machine: str
    number: int
    # Who the policy admits, a policy alias as the machine it names.
    open_to: tuple[str, ...] = ()
    bound: tuple[Binding, ...] = ()
    # What serves it, by its own name: HQ, SSH, a container, a connection's service.
    serves: tuple[str, ...] = ()
    # The containers said to answer on it.
    containers: tuple[str, ...] = ()
    # Whether the machine's containers were read, without which what HQ knows
    # binds it there may not be all that does.
    read: bool = False

    def loopback_only(self, proto: str = "") -> bool:
        """Whether everything known to bind it, over ``proto`` ("" for any), binds loopback alone."""

        found = [binding for binding in self.bound if not proto or not binding.proto or binding.proto == proto]
        return self.read and bool(found) and all(is_loopback(binding.address) for binding in found)

    @property
    def label(self) -> str:
        return self.serves[0] if self.serves else WELL_KNOWN_PORTS.get(self.number, "")

    @property
    def bound_at(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(binding.address or "every address" for binding in self.bound))


def single_port(entry) -> tuple[str, int] | None:
    """``(protocol, number)`` for a grant entry naming one port, "" for any protocol; None otherwise."""

    match = _ONE_PORT.fullmatch(str(entry))
    return (match.group(1) or "", int(match.group(2))) if match else None


@projected
def tailnet_ports() -> dict[tuple[str, int], Port]:
    """Every port the policy admits someone to, by machine name and number."""

    found = policy()
    index = machine_index()
    admitted: dict[tuple[str, int], list[str]] = {}
    # The sweep's answer is Tailscale's own; a grant's word stands only for a
    # port the sweep did not ask about.
    for device in devices().values():
        if (machine := index.by_device.get(device.key)) is not None:
            for reach in device.reach or ():
                admitted.setdefault((machine.name, reach.port), list(reach.who))
    swept = set(admitted)
    for grant in found.grants:
        for machine in grant_machines(grant.dst):
            for entry in grant.ip:
                if (one := single_port(entry)) and (key := (machine.name, one[1])) not in swept:
                    admitted.setdefault(key, []).extend(grant.src)
    names = PolicyNames(hosts=found.hosts)
    evidence = _evidence()
    return {
        (machine, number): Port(
            machine,
            number,
            open_to=tuple(dict.fromkeys(names.machine_for(name) or name for name in who)),
            **evidence.of(index.named(machine), number),
        )
        for (machine, number), who in admitted.items()
    }


def every_port(machine: str, also: Iterable[int]) -> tuple[Port, ...]:
    """Each port of one machine in number order, whether or not the policy
    admits anyone to it: those held there, the one HQ logs in at, and ``also``."""

    found, evidence, admitted = machine_index().named(machine), _evidence(), tailnet_ports()
    if found is None:
        return ()
    numbers = {number for name, number in admitted if name == found.name}
    return tuple(
        admitted.get((found.name, number)) or Port(found.name, number, **evidence.of(found, number))
        for number in sorted(
            {*numbers, *also, *held_ports(found.name), *evidence.logins(found), *evidence.sites(found)}
        )
    )


def port_on(device: str, number: int) -> Port | None:
    """The port on the machine whose tailnet device has this key, where the policy admits someone to it."""

    found = machine_index().by_device.get(device)
    return tailnet_ports().get((found.name, number)) if found else None


def grant_machines(names) -> tuple:
    """The catalog's machines a grant's destinations name, through their tailnet devices."""

    owners = machine_index().by_device
    found = {
        owner.name: owner
        for key, device in devices().items()
        if (owner := owners.get(key))
        and any(name == "*" or name in device.principals or name in device.addresses for name in names)
    }
    return tuple(found.values())


def port_order(entry) -> tuple[int, str]:
    """Numeric order for ``443``, ``tcp:443``; anything else after."""

    one = single_port(entry)
    return (one[1], str(entry)) if one else (1 << 16, str(entry))


class _Evidence:
    """What binds and serves a port on a machine, from one read of each source."""

    def __init__(self):
        rows = connection_rows()
        self.shells = [row for row in rows if points_at_host(row.endpoint)]
        self.proxies = {
            held.record.connection_ref
            for held in sightings(CaddyRouteRecord)
            if held.now and held.record.certificate is not None
        }
        self.services = [row for row in rows if row.provider in connection_kinds() and not points_at_host(row.endpoint)]

    def logins(self, machine) -> set[int]:
        """The ports HQ's connections open a shell on it at."""

        ports = (split_endpoint(row.endpoint)[1] for row in self.shells if row.connection_ref in machine.reached_by)
        return {int(port) for port in ports if port.isdigit()}

    def sites(self, machine) -> set[int]:
        """The port its Caddy was read showing a site's certificate at."""

        return {HTTPS} if self.proxies.intersection(machine.reached_by) else set()

    def of(self, machine, number: int) -> dict:
        bound: list[Binding] = []
        containers: list[str] = []
        serves: list[str] = []
        refs = {*machine.reached_by, *machine.opened_by}
        host, served = LISTENS_AT
        ours = machine.runs_hq and number == served
        if ours:
            bound.append(Binding(host, "tcp"))
            serves.append(site_label())
        for name, runtime in answering(machine.name, number):
            containers.append(name)
            if not ours:
                bound += _bindings(runtime, number)
                serves.append(name)
        for row in self.shells:
            address, port = split_endpoint(row.endpoint)
            if row.connection_ref in refs and port == str(number):
                bound.append(Binding(address))
                serves.append(provider_label("ssh"))
        if not serves and number in self.sites(machine):
            serves.append(CADDY)
        names = {str(name).lower() for name in (machine.name, *machine.aliases)}
        addresses = {host_of(address) for address in machine.addresses}
        for row in self.services:
            address, port = split_endpoint(row.endpoint)
            if port != str(number):
                continue
            # A connection over loopback names what serves it, and says nothing
            # of where else it is bound.
            local = is_loopback(address) and str(row.controller_id).lower() in names
            if local or row.connection_ref in refs or address in addresses:
                serves.append(provider_label(row.provider))
                if not local:
                    bound.append(Binding(address))
        return {
            "bound": tuple(dict.fromkeys(bound)),
            "serves": tuple(dict.fromkeys(serves)),
            "containers": tuple(containers),
            "read": reads_runtimes(machine.name),
        }


@projected
def _evidence() -> _Evidence:
    return _Evidence()


def _bindings(runtime: RuntimeRecord | None, number: int) -> list[Binding]:
    """Where a running container binds the port on its machine; every address
    where it shares the machine's network or its runtime was not read."""

    return [
        Binding(binding.host_ip, binding.container_port.partition("/")[2] or "tcp")
        for binding in (runtime.port_bindings if runtime else ())
        if binding.host_port == str(number)
    ] or [Binding("")]


# The name a list gives every app of its server.
EVERY_APP = "apps"


class PortState(Toned):
    """Where a port's binding, its machine's firewall and the tailnet together leave it."""

    OPEN = "open", Tone.NEUTRAL
    BLOCKED = "blocked", Tone.NEUTRAL
    # The tailnet lets a device in and the machine's firewall does not.
    FIREWALL_BLOCKS = "blocked by firewall", Tone.NEUTRAL
    HERE = "this machine only", Tone.NEUTRAL


class Ports(NamedTuple):
    """The ports of a machine in number order, and each path its firewall lets out."""

    ports: list[PortPart]
    ways_out: list[FirewallPathPart]


@projected
def _lists() -> dict[str, tuple[str, FirewallList]]:
    """Each machine's list, by its name, with the repository that holds it."""

    found: dict[str, tuple[str, FirewallList]] = {}
    for repository, held in sorted(repositories().items()):
        for each in held.record.firewalls or ():
            if machine := machines_index().named(each["server"]):
                found.setdefault(machine, (repository, each))
    return found


def firewall_of(machine: str) -> FirewallList | None:
    """A machine's list; None for a machine with none."""

    return _lists().get(machine, ("", None))[1]


def list_held(machine: str) -> tuple[str, FirewallList] | None:
    """A machine's list with the repository that holds it."""

    return _lists().get(machine)


def applied(machine: str) -> Said:
    """The commit ``machine`` last ran its list at, and whether git holds a
    newer one: what the playbook of the same repository that sets it up at
    each head last applied there, or found in place. None where none has."""

    repository, held = _lists().get(machine, ("", None))
    scan = scan_result() if held is not None else None
    if held is None or scan is None or repository_key(scan.repository) != repository_key(repository):
        return None
    for manifest in operation_registry().values():
        if not manifest.previews_head or not manifest.admits(MACHINE_KIND, machine):
            continue
        if not any(selects(manifest.paths, each["path"]) for each in held["files"]):
            continue
        if commit := settled_at(manifest, (machine,)):
            there = scanned_files(commit)
            newer = there is not None and any(there.get(each["path"]) != each["object"] for each in held["files"])
            at = Commit(commit, commit_page(repositories()[repository].url, commit))
            return Listed(
                Cell("Changes not applied", name=True) if newer else None,
                Listed("Applied at", at, join="spaced"),
            )
    return None


class _Names:
    """What the names of a machine's list are there: an app the container of
    its Compose folder, any other the one container that holds each port of it."""

    def __init__(self, machine: Machine, paths: list[FirewallPath]) -> None:
        self.machine = machine
        held: dict[str, set[str]] = {}
        for path in paths:
            if path["leads"] != "out" and not path["target"]["app"]:
                at = machine.name if path["leads"] == "in" else ""
                found = (holder(machine.name, port, at=at) for port in path["ports"])
                held.setdefault(path["target"]["name"], set()).update(found)
        self.held = {name: next(iter(found)) for name, found in held.items() if len(found) == 1}

    def _end(self, end: FirewallEnd) -> PathEndPart:
        name = end["name"]
        if end["app"]:
            here = [each.name for each in self.machine.containers if name in (each.stack, each.name)]
            container = name if name in here else here[0] if len(here) == 1 else ""
        else:
            container = self.held.get(name, "")
        return {"name": name, "said": end["said"], "container": container}

    def path(self, path: FirewallPath) -> FirewallPathPart:
        return {**path, "source": self._end(path["source"]), "target": self._end(path["target"])}


def _state(port: Port, paths: list[FirewallPathPart], *, listed: bool) -> PortState:
    if any(path["leads"] == "in" for path in paths):
        return PortState.OPEN
    if port.loopback_only() and not (listed and port.open_to):
        return PortState.HERE
    # The way in over SSH is the server setup's own, kept out of the list so no edit of that closes it.
    if not listed or port.label == provider_label("ssh"):
        return PortState.OPEN
    if port.open_to:
        return PortState.FIREWALL_BLOCKS
    # Only programs here open it, wherever it is bound.
    return PortState.HERE if paths else PortState.BLOCKED


def _listeners(port: Port, opened: list[FirewallPathPart]) -> list[tuple[Port, list[FirewallPathPart]]]:
    """A port with the paths to it, twice where a container holds it on
    loopback alone and another, or a path from elsewhere, is at its other addresses."""

    here = tuple(each for each in port.containers if on_loopback(port.machine, each, port.number))
    there = tuple(each for each in port.containers if each not in here)
    away = [
        path
        for path in opened
        if path["target"]["container"] in there or (path["leads"] == "in" and path["target"]["container"] not in here)
    ]
    if not here or not (there or away):
        return [(port, opened)]
    local = tuple(each for each in port.bound if is_loopback(each.address))
    elsewhere = tuple(each for each in port.bound if each not in local)
    return [
        (replace(port, serves=there, containers=there, bound=elsewhere), away),
        (
            replace(
                port,
                open_to=(),
                serves=tuple(each for each in port.serves if each not in there),
                containers=here,
                bound=local,
            ),
            [path for path in opened if path not in away],
        ),
    ]


def paths_of(machine: Machine) -> list[FirewallPathPart]:
    """Each path ``machine``'s firewall lets through, its ends as what they are there."""

    held = firewall_of(machine.name)
    said = held["paths"] if held is not None else []
    names = _Names(machine, said)
    return [names.path(path) for path in said]


def apps_of(machine: Machine, end: PathEndPart) -> tuple[str, ...]:
    """The containers of ``machine`` a path leads from: the one its end is, and each of its app or of every app."""

    return tuple(
        each.name
        for each in machine.containers
        if each.name == end["container"] or end["name"] in (each.stack, EVERY_APP)
    )


def ports_and_ways_out(machine: Machine) -> Ports:
    held, paths = firewall_of(machine.name), paths_of(machine)
    ways_in: dict[int, list[FirewallPathPart]] = {}
    for path in paths:
        if path["leads"] != "out":
            for number in path["ports"]:
                ways_in.setdefault(number, []).append(path)
    ports: list[PortPart] = []
    every = every_port(machine.name, ways_in)
    for port, opened in chain.from_iterable(_listeners(each, ways_in.get(each.number, [])) for each in every):
        ports.append(
            {
                "port": port.number,
                "protocols": sorted({each for path in opened for each in path["protocols"]}),
                "serves": port.label,
                "containers": list(port.containers)
                or list(dict.fromkeys(path["target"]["container"] for path in opened if path["target"]["container"])),
                "bound_at": list(port.bound_at),
                "paths": opened,
                "tailnet": list(port.open_to),
                "state": _state(port, opened, listed=held is not None and not held["fault"]),
            }
        )
    return Ports(ports, [path for path in paths if path["leads"] == "out"])


def listed_as(machine: Machine, container: str) -> str:
    """What the machine's list calls ``container``, a name a path may lead to; "" for none."""

    held = firewall_of(machine.name)
    stack = next((each.stack for each in machine.containers if each.name == container), "")
    apps = {
        each["name"] for each in (held.get("names", ()) if held is not None else ()) if each["app"] and each["opens"]
    }
    return next((each for each in (container, stack) if each in apps), "")


def of_container(machine: Machine, name: str) -> Ports:
    """The ports of ``machine`` its container ``name`` holds, and each path
    from it: to another place, or to another program there."""

    ports, ways_out = ports_and_ways_out(machine)
    between = {path["name"]: path for port in ports for path in port["paths"] if path["leads"] == "between"}
    from_it = [path for path in (*between.values(), *ways_out) if name in apps_of(machine, path["source"])]
    return Ports([port for port in ports if name in port["containers"]], from_it)
