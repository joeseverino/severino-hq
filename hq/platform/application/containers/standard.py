"""The standard a running container is held to: how much of its machine it can reach.

Read from Docker's inspect of each container (``portainer.runtime``), never
from inside it; what the image itself is held to is ``application.supply_chain``.
Nothing here is a verdict on intent: a socket proxy exists to hold the Docker
socket, and the page says so as plainly as for anything else.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Final

from django.utils.text import get_text_list

lazy from hq.domains.control_plane.observations.portainer import (
    CONTAINER_KIND,
    EnvironmentRecord,
    RuntimeMount,
    RuntimeRecord,
)
lazy from hq.domains.control_plane.providers import PROVIDERS

from ..checks import Check, Reading
from ..findings.steps import Do
from ..projection import projected
from ..standards import Measurement, measure
lazy from ..facts import last_held, records_of
lazy from ..hq_self import is_own
lazy from ..infrastructure import enabled_resources
lazy from ..machines import connections_inside
lazy from ..ui import agreed, ended
lazy from ..whereabouts import FRONT_DOOR_PORTS, front_door, holder, holders, ports_held

# Host paths whose write access is the machine's, not the container's: the
# path and everything under it.
SYSTEM_PATHS = ("/boot", "/dev", "/etc", "/proc", "/root", "/sys", "/usr", "/var/lib/docker")
# The machine's own only as themselves: a directory under /run is the runtime
# state of whatever made it, an application's own.
SYSTEM_ROOTS = ("/", "/run", "/var/run")
DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# Where a container looks for the socket: its path, or the directory it is in.
SOCKET_PLACES = frozenset({*DOCKER_SOCKETS, *(socket.rpartition("/")[0] for socket in DOCKER_SOCKETS)})
# How Portainer names an environment its agent answers for, and the port that agent listens on.
AGENT_TYPES = frozenset({"agent", "edge agent"})
_AGENT_PORT = 9001
# Capabilities that are the machine's in all but name.
POWERFUL_CAPABILITIES = frozenset(
    {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "NET_ADMIN", "BPF"}
)
# The rule that raises each serious check in Notifications, one finding per container.
HARDENING = "container-hardening"
# The check a container whose job is Docker fails on purpose.
SOCKET_CHECK = "no-docker-socket"
ROOT_USERS = frozenset({"", "0", "root", "0:0", "root:root"})
_ANY_ADDRESS = frozenset({"", "0.0.0.0", "::"})  # noqa: S104 - addresses a binding is held against, never bound


def _runtime(container: Any) -> RuntimeRecord | None:
    return container.runtime


RUNTIME_UNREAD: Final = "Its runtime has not been read"
MOUNTS_UNREAD: Final = "Its mounts have not been read"


def _on(test):
    """A check of the runtime reading, unavailable when it was not read."""

    def check(container: Any) -> Reading:
        runtime = _runtime(container)
        return Reading.unavailable(RUNTIME_UNREAD) if runtime is None else Reading.judged(test(runtime))

    return check


# Emptied by every boot: state for this run of something, never kept.
RUNTIME_ROOTS = ("/run", "/var/run", "/tmp", "/dev/shm")  # noqa: S108 - paths a mount is classified by, never opened


def runtime_path(source: str) -> bool:
    path = source.rstrip("/") or "/"
    return any(path == root or path.startswith(f"{root}/") for root in RUNTIME_ROOTS)


def system_path(source: str) -> bool:
    path = source.rstrip("/") or "/"
    return path in SYSTEM_ROOTS or any(path == root or path.startswith(f"{root}/") for root in SYSTEM_PATHS)


def _socket_held(container: Any) -> Reading:
    """No Docker socket. A socket proxy or a management agent cannot do its
    job without one, which its declaration says as it says any check it fails
    by design (``by_design``)."""

    mounts = container.mounts
    return Reading.unavailable(MOUNTS_UNREAD) if mounts is None else Reading.judged(not _mounts_socket(mounts))


def writable_system_binds(mounts: Iterable[RuntimeMount], *, docker_held: bool = False) -> tuple[RuntimeMount, ...]:
    """The bind mounts that let it write a system path."""

    return tuple(
        mount
        for mount in mounts
        if mount.type == "bind"
        and (source := mount.source) not in DOCKER_SOCKETS
        and system_path(source)
        and not mount.read_only
        # Docker's own data is no more than its socket already reaches, for a
        # container declared to hold the socket (a management agent reads
        # volumes there). Any other system path still counts.
        and not (docker_held and (source == "/var/lib/docker" or source.startswith("/var/lib/docker/")))
    )


def _mounts_socket(mounts: Iterable[RuntimeMount]) -> bool:
    return any(mount.type == "bind" and mount.source in DOCKER_SOCKETS for mount in mounts)


def finds_a_socket(mounts: Iterable[RuntimeMount]) -> bool:
    """Whether a bind puts something where a container looks for the socket:
    the socket, or the directory it is in, which a machine may keep it in
    under another name so that a restarted Docker's new socket is seen."""

    return _mounts_socket(mounts) or any(
        mount.type == "bind" and mount.destination in SOCKET_PLACES for mount in mounts
    )


@projected
def socket_holders() -> frozenset[tuple[str, str]]:
    """Each container, by machine and name, whose declaration says holding the
    Docker socket is its job. One read to mount nothing that could be it holds
    none, whatever that says."""

    read = {(record.host, record.container): record.mounts for _at, record in last_held(RuntimeRecord)}
    noted = (at for at, checks in by_design().items() if SOCKET_CHECK in checks)
    return frozenset(at for at in noted if at not in read or finds_a_socket(read[at]))


@projected
def docker_carriers() -> dict[tuple[str, str], tuple[str, ...]]:
    """``{(machine, container): machines}``: each container HQ's calls to
    Docker pass, and the machines whose Docker HQ reaches through it: the one
    its connection leads to, the agent beside a remote Docker, and what stands
    between either and the socket."""

    providers = PROVIDERS[CONTAINER_KIND].connection_providers
    doors = {
        (at, row.connection_ref): row.reaches or ()
        for at, rows in connections_inside().items()
        for row in rows
        if row.provider in providers
    }
    found: dict[tuple[str, str], dict[str, None]] = {}
    for (at, _ref), reaches in doors.items():
        found.setdefault(at, {}).update(dict.fromkeys(map(str, reaches)))
    for environment in records_of(EnvironmentRecord):
        machine = environment.host
        if environment.type in AGENT_TYPES:
            readers = [name for name in (holder(machine, _AGENT_PORT),) if name]
        else:
            readers = [at[1] for at, ref in doors if at[0] == machine and ref == environment.connection_ref]
        for name in (*readers, *_before_the_socket(machine, readers)):
            found.setdefault((machine, name), {})[machine] = None
    return {at: tuple(machines) for at, machines in found.items()}


def _before_the_socket(machine: str, readers: Iterable[str]) -> Iterable[str]:
    """What hands ``readers`` Docker on ``machine``: each container sharing the
    volume one looks for the socket in, and each whose job is holding it,
    where no reader holds it itself."""

    mounts = _mounts_read()
    held = {name: mounts.get((machine, name), ()) for name in readers}
    if any(map(finds_a_socket, held.values())):
        return ()
    volumes = {
        mount.source
        for each in held.values()
        for mount in each
        if mount.type == "volume" and mount.destination in SOCKET_PLACES
    }
    sharing = {
        name for (at, name), each in mounts.items() if at == machine and any(mount.source in volumes for mount in each)
    }
    return sorted((sharing | {name for at, name in socket_holders() if at == machine}) - held.keys())


def _mounts_read() -> dict[tuple[str, str], tuple[RuntimeMount, ...]]:
    return {(record.host, record.container): record.mounts for _at, record in last_held(RuntimeRecord)}


def hands_out_docker(machine: str, container: str) -> bool:
    """Whether whoever reaches ``container`` may reach Docker on ``machine`` through it."""

    at = machine, container
    return at in socket_holders() or at in docker_carriers() or finds_a_socket(_mounts_read().get(at, ()))


def holds_socket(container: Any) -> bool:
    """Whether holding the Docker socket is its job (``socket_holders``)."""

    return (container.machine.name, container.running.name) in socket_holders()


def _system_path_kept(container: Any) -> Reading:
    mounts = container.mounts
    if mounts is None:
        return Reading.unavailable(MOUNTS_UNREAD)
    return Reading.judged(not writable_system_binds(mounts, docker_held=holds_socket(container)))


def _confined(runtime: RuntimeRecord) -> bool:
    return not any(option.endswith(("=unconfined", ":unconfined")) for option in runtime.security_opt)


def _no_powerful_capability(runtime: RuntimeRecord) -> bool:
    return POWERFUL_CAPABILITIES.isdisjoint(runtime.cap_add)


def _health_checked(container: Any) -> Reading:
    """Its own health check, a name it serves that HQ requests, or a
    connection HQ calls that answers for it: each says whether it works. An
    image with no shell cannot run the first."""

    runtime = _runtime(container)
    if runtime is None:
        return Reading.unavailable(RUNTIME_UNREAD)
    checked = runtime.healthcheck or container.running.check
    return Reading.judged(bool(checked or container.serves or container.calls))


def _bound_to_an_address(runtime: RuntimeRecord) -> bool:
    return not _open_ports(runtime)


def _open_ports(runtime: RuntimeRecord) -> frozenset[str]:
    """The ports of its machine it publishes on every interface."""

    return frozenset(each.host_port for each in runtime.port_bindings if each.host_ip in _ANY_ADDRESS)


def door_ports(container: Any) -> frozenset[str]:
    """The ports every site of its machine is reached on, for its reverse proxy; none for any other."""

    door = front_door(container.machine.name) == container.running.name
    return frozenset(map(str, FRONT_DOOR_PORTS)) if door else frozenset()


def _bind(source: str, *, read_only: bool = False) -> dict[str, Any]:
    return {"type": "bind", "source": source, "destination": source, "read_only": read_only}


# A serious check is reach over the machine; the rest is hardening that limits
# what a compromised container could do, or what an upgrade could be verified
# by.
STANDARD: tuple[Check, ...] = (
    Check(
        "not-privileged",
        "Not privileged",
        _on(lambda runtime: not runtime.privileged),
        "A privileged container is root on its machine: every device and every kernel capability.",
        Do("Remove privileged mode and add only the capability it needs.", label="Remove privileged mode"),
        serious=True,
        raised_by=HARDENING,
        unmet="Runs privileged",
        breaks=({"privileged": True},),
    ),
    Check(
        SOCKET_CHECK,
        "No Docker socket",
        _socket_held,
        "The Docker socket can start a root container with any mount, even mounted read-only.",
        Do(
            "Put a socket proxy that allows only the calls it needs between it and the socket.",
            label="Add socket proxy",
        ),
        serious=True,
        raised_by=HARDENING,
        unmet="Mounts the Docker socket",
        breaks=({"mounts": [_bind(DOCKER_SOCKETS[0], read_only=True)]},),
    ),
    Check(
        "own-process-namespace",
        "Does not share the host's process list",
        _on(lambda runtime: runtime.pid_mode != "host"),
        "Sharing the host's process namespace lets it see and signal every process on the machine.",
        Do("Remove the host PID mode.", label="Remove host PID"),
        serious=True,
        raised_by=HARDENING,
        unmet="Shares the host's process list",
        breaks=({"pid_mode": "host"},),
    ),
    Check(
        "confined",
        "Confined by seccomp and AppArmor",
        _on(_confined),
        "An unconfined container can make any system call the kernel offers.",
        Do("Remove the unconfined security option.", label="Remove unconfined option"),
        serious=True,
        raised_by=HARDENING,
        unmet="Not confined by seccomp and AppArmor",
        breaks=({"security_opt": ["seccomp=unconfined", "no-new-privileges:true"]},),
    ),
    Check(
        "no-system-path-writable",
        "No system path writable",
        _system_path_kept,
        "A writable mount of a system path is a way to change the machine from inside the container.",
        Do("Mount it read-only, or mount only the one file it needs.", label="Mount read-only"),
        serious=True,
        raised_by=HARDENING,
        unmet="Can write a system path",
        breaks=(
            {"mounts": [_bind("/etc")]},
            {"mounts": [_bind("/var/lib/docker/volumes")]},
            {"mounts": [_bind("/run")]},
        ),
        keeps=(
            {"mounts": [_bind("/etc/localtime", read_only=True), _bind("/opt/apps/web/data")]},
            {"mounts": [_bind("/run/web")]},
        ),
    ),
    Check(
        "no-powerful-capability",
        "No extra kernel capabilities",
        _on(_no_powerful_capability),
        "Some capabilities (SYS_ADMIN, NET_ADMIN, SYS_PTRACE and the like) give it nearly everything root on the machine has.",
        Do("Drop the capability, or narrow it to the one operation it needs.", label="Drop capability"),
        serious=True,
        raised_by=HARDENING,
        unmet="Has an extra kernel capability",
        breaks=({"cap_add": ["SYS_ADMIN"]},),
    ),
    Check(
        "not-root",
        "Runs as a user other than root",
        _on(lambda runtime: runtime.user not in ROOT_USERS),
        "A process running as root inside a container becomes root on the machine if it escapes.",
        Do("Set a non-root user in the compose file, or use an image that runs as one.", label="Set non-root user"),
        unmet="Runs as root",
        breaks=({"user": "root"}, {"user": ""}),
    ),
    Check(
        "no-new-privileges",
        "Cannot gain privileges",
        _on(
            lambda runtime: any(
                option.startswith("no-new-privileges") and not option.endswith("false")
                for option in runtime.security_opt
            )
        ),
        "Without it, a setuid program inside the container can gain more privileges.",
        Do("Add no-new-privileges:true to its security options.", label="Add no-new-privileges"),
        unmet="Can gain privileges",
        breaks=({"security_opt": []}, {"security_opt": ["no-new-privileges:false"]}),
    ),
    Check(
        "no-devices",
        "No host devices",
        _on(lambda runtime: not runtime.devices),
        "A passed-through device is direct access to that hardware.",
        Do("Remove the device unless the service cannot work without it.", label="Remove device"),
        unmet="Has a host device",
        breaks=({"devices": ["/dev/ttyUSB0"]},),
    ),
    Check(
        "own-network",
        "Not on the host network",
        _on(lambda runtime: runtime.network_mode != "host"),
        "On the host network, every port it opens is the machine's, on every interface.",
        Do("Give it a bridge network and publish only the ports it serves.", label="Use bridge network"),
        unmet="On the host network",
        breaks=({"network_mode": "host"},),
    ),
    Check(
        "ports-bound",
        "Ports bound to an address",
        _on(_bound_to_an_address),
        "A port published on every interface is reachable from every network the machine is on.",
        Do(
            "Publish it on the address it is meant to be reached at, 127.0.0.1 behind a proxy.",
            label="Bind ports",
        ),
        unmet="Publishes a port on every interface",
        breaks=({"port_bindings": [{"container_port": "80/tcp", "host_ip": "", "host_port": "8080"}]},),
    ),
    Check(
        "memory-limited",
        "Memory limited",
        _on(lambda runtime: bool(runtime.memory_limit)),
        "Without a limit, one runaway container can take the machine's memory from every other.",
        Do("Set a memory limit in the compose file.", label="Set memory limit"),
        unmet="No memory limit",
        breaks=({"memory_limit": 0},),
    ),
    Check(
        "health-checked",
        "Has a health check",
        _health_checked,
        "Without a check, HQ can only see that it is running, and cannot tell whether an upgrade worked.",
        Do("Add a health check to the compose file, or serve it under a name HQ checks.", label="Add health check"),
        unmet="No health check",
        breaks=({"healthcheck": False},),
        # An image with no shell cannot run a check; a name HQ requests, or a
        # connection HQ calls, still says.
        keeps=({"healthcheck": False, "serves": ["admin.example.com"]}, {"healthcheck": False, "calls": ["example"]}),
    ),
)


def hardening_of(container: Any, *, helps: Callable[[Check], Any]) -> Measurement:
    declared = by_design().get((container.machine.name, container.running.name)) or {}
    return measure(
        container,
        STANDARD,
        {**_required(container, declared), **declared},
        helps=helps,
        reads=CONTAINER_KIND,
    )


def _required(container: Any, declared: Mapping[str, str]) -> dict[str, str]:
    """The checks its job requires it to fail, each with why.

    The host network, for HQ's own, and for a port a role of its machine is
    reached on, since there it answers at the machine's own address and sees
    each client's.
    That or every interface, for the ports of the machine's reverse proxy.
    And root, for a port under 1024 it binds there under no-new-privileges,
    held with no capability but the one that binds it (``ROOT_HARDENING``).
    """

    required = {}
    on_host = container.running.network_mode == "host"
    if on_host and is_own(container.machine.name, container.running.name):
        required["own-network"] = (
            "HQ reaches its identity provider as the host does, and knows its machine by the host's addresses."
        )
    answered = host_ports(container)
    for role in container.machine.roles:
        if owned := [str(port) for port in role.ports if port in answered]:
            required["own-network"] = ended(
                f"{role.detail.removesuffix('.')} on {agreed(len(owned), 'port')} {get_text_list(owned, 'and')}"
            )
            break
    runtime = _runtime(container)
    if doors := door_ports(container):
        on = get_text_list(sorted(doors, key=int), "and")
        why = ended(f"Every site of the machine is reached through it, on {agreed(len(doors), 'port')} {on}")
        if on_host:
            required["own-network"] = why
        if runtime and _open_ports(runtime) <= doors:
            required["ports-bound"] = why
    if (
        (ports := root_ports(container, waived="no-new-privileges" in declared))
        and runtime
        and holds_root_hardening(runtime)
    ):
        required["not-root"] = ended(
            f"It binds {get_text_list(ports, 'and')} on the host's network under no-new-privileges, which only "
            "root does, and holds no capability but NET_BIND_SERVICE"
        )
    return required


# The strongest hardening a service that must run as root still works under:
# every capability dropped but the one that binds a port under 1024.
ROOT_HARDENING = 'cap_drop:\n  - "ALL"\ncap_add:\n  - "NET_BIND_SERVICE"'


def privileged_ports(container: Any) -> list[str]:
    """The ports under 1024 it binds on the host's own network, which take
    NET_BIND_SERVICE. In a network of its own Docker lets any user bind them
    (moby's daemon/oci_linux.go sets net.ipv4.ip_unprivileged_port_start to 0
    for a private network only)."""

    return [str(port) for port in sorted(host_ports(container)) if port < 1024]


def host_ports(container: Any) -> frozenset[int]:
    """The ports one on its machine's own network needs there: those it holds,
    and of those its image exposes that no other container holds, the ones a
    role of the machine is reached on, else all of them."""

    if container.running.network_mode != "host":
        return frozenset()
    machine, runtime = container.machine, _runtime(container)
    free = {port for port in (runtime.exposed_ports if runtime else ()) if not holders(machine.name, port)}
    reached = free.intersection(port for role in machine.roles for port in role.ports)
    return frozenset({*ports_held(machine.name, container.running.name), *(reached or free)})


def root_ports(container: Any, *, waived: bool) -> list[str]:
    """The privileged ports that make root its only working user: unless
    no-new-privileges is ``waived`` by design, the standard holds it to that,
    which ignores a file capability on its program, and Docker gives a user
    other than root no ambient capability (moby#8460, the fix reverted in
    moby#26979; moby#45491 for no-new-privileges)."""

    return [] if waived else privileged_ports(container)


def holds_root_hardening(runtime: RuntimeRecord) -> bool:
    return "ALL" in runtime.cap_drop and set(runtime.cap_add) <= {"NET_BIND_SERVICE"}


CHECK_IDS = frozenset(check.id for check in STANDARD)


@projected
def by_design() -> dict[tuple[str, str], dict[str, str]]:
    """``(machine, container)`` to the checks its declaration says its job
    requires it to fail, each with why."""

    return {
        (str(resource.spec.get("host", "")), str(resource.spec.get("name", ""))): dict(resource.spec["by_design"])
        for resource in enabled_resources()
        if resource.kind == CONTAINER_KIND and resource.spec.get("by_design")
    }
