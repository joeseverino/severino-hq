"""Readings from the Portainer credential: each Docker environment and what it holds.

Every record names its machine twice, ``host`` as the sweep files containers
and ``host_address`` as every other source knows it, so it reaches the machine
page whichever the catalog holds. Environment variables, labels other than
compose's own, and registry credentials are never named, so the schema drops
them.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.display_words import Code
from hq.platform.application.labels import dotted
lazy from hq.platform.application.containers.state import HealthCheck, uptime_of
lazy from hq.platform.application.moments import moment

from ..permissions import Portainer
from .contract import ObservationRecord, ObservationSpec, Stamp
from .join_keys import Address, ContainerName, MachineName, ThisContainer, container_key

PROVIDER = "portainer"

CONTAINER_KIND = "portainer.container"
ENVIRONMENT_KIND = "portainer.environment"
NETWORK_KIND = "portainer.network"
VOLUME_KIND = "portainer.volume"
IMAGE_KIND = "portainer.image"
STACK_KIND = "portainer.compose_project"
RUNTIME_KIND = "portainer.runtime"

# Networks every Docker host has; sharing one says nothing about intent.
DEFAULT_NETWORKS = frozenset({"bridge", "host", "none"})


class _OnMachine(ObservationRecord):
    """A record read on one environment. An environment that could not be read
    is the whole reading refused on that machine, never a record."""

    connection_ref: str
    environment_id: int | None = None
    host: MachineName = ""
    host_address: Address = ""


class EnvironmentRecord(ObservationRecord):
    connection_ref: str
    id: int
    name: str = ""
    host: MachineName = ""
    address: Address = ""
    local: bool = False
    # "docker", "agent", "edge agent", "kubernetes", or the number Portainer reported.
    type: str = ""
    # "up" or "down".
    status: str = ""
    agent_version: str = ""
    docker_version: str = ""
    snapshot_at: Stamp = None


class NetworkRecord(_OnMachine):
    id: str = ""
    name: str = ""
    driver: str = ""
    scope: str = ""
    internal: bool = False
    subnets: tuple[str, ...] = ()
    # Names of the containers attached, from the container list.
    containers: tuple[str, ...] = ()

    @property
    def joined(self) -> tuple[ContainerName, ...]:
        """The containers on a network an operator made. One on a default
        network says so in how it runs (its ports, the own-network check), so
        only a chosen network is a relation."""

        return () if self.name in DEFAULT_NETWORKS else self.containers


class ContainerRecord(ObservationRecord):
    """One container, as Docker lists it."""

    connection_ref: str
    host: MachineName
    host_address: Address = ""
    name: ThisContainer
    id: str = ""
    # Its compose project, and whether Portainer deployed that.
    stack: str = ""
    portainer_managed: bool = False
    working_dir: str = ""
    image: str = ""
    # The repository and commit its image's labels name.
    source: str = ""
    revision: str = ""
    # The image its image's labels say it was built on, pinned to its digest;
    # "" where they name none, or no digest.
    base: str = ""
    network_mode: str = ""
    # Docker's word for its state, and its sentence about it.
    state: str = ""
    status: str = ""
    # Every port it publishes, the one that is unambiguous, and whether
    # another machine can reach them.
    ports: tuple[int, ...] = ()
    port: int | None = None
    reachable: bool = False
    # The systemd unit its label names, which starts it and would undo a stop.
    unit: str | None = None

    @property
    def uptime(self) -> str:
        return uptime_of(self.status)

    @property
    def check(self) -> HealthCheck | None:
        return HealthCheck.of(self.status)

    @property
    def published(self) -> str:
        """The ports this publishes, or why that cannot be answered.

        A host-network container binds the machine's ports directly and Docker
        reports none for it, so an empty list means "not knowable from here"
        rather than "publishes nothing".
        """

        if self.ports:
            return ", ".join(str(port) for port in self.ports)
        if self.network_mode == "host":
            return "on the host network"
        return ""

    @property
    def image_label(self) -> str:
        """The image, short enough to read in a card.

        A digest-pinned image is a seventy-character line whose last twelve
        characters are the only part that distinguishes two of them, and printed
        whole it pushed every other fact on the card out of view. The repository
        and the head of the digest is what an operator compares.
        """

        repository, marker, digest = self.image.partition("@")
        if not marker:
            return self.image
        _, _, hexadecimal = digest.partition(":")
        return f"{repository}@{hexadecimal[:12]}"


# The name Docker makes up for a volume created without one, 32 random bytes
# in hexadecimal (moby's ``VolumesService.Create``). Docker 24 also labels it
# ``com.docker.volume.anonymous``; the name marks one on any release, and
# nobody names a volume so.
_MADE_UP = re.compile(r"[0-9a-f]{64}")
UNNAMED_VOLUME = "Unnamed volume"


def mount_called(type: str, source: str) -> str:
    """What a page calls what a container mounts: a volume's name or a host
    path, as it is, or that nobody named the volume. The name Docker made up
    is read only to find it (a join, a command run on it)."""

    return UNNAMED_VOLUME if type == "volume" and _MADE_UP.fullmatch(source) else Code(source)


class MountUser(ObservationRecord):
    container: ContainerName
    destination: str = ""
    read_only: bool = False


class VolumeRecord(_OnMachine):
    # "volume" for a named volume, "bind" for a host path.
    type: str = "volume"
    name: str = ""
    # A named volume's driver and where Docker keeps it; a bind mount's host path.
    driver: str = ""
    source: str = ""
    # The compose project that created a named volume.
    stack: str = ""
    created_at: Stamp = None
    used_by: tuple[MountUser, ...] = ()

    @property
    def mounted(self) -> str:
        """What a mount of it names: the volume, or the path a bind mounts."""

        return self.name if self.type == "volume" else self.source

    @property
    def called(self) -> str:
        return mount_called(self.type, self.mounted)


class ImageUser(ObservationRecord):
    container: ContainerName
    # The reference the container was started from: a tag, or an id.
    reference: str = ""
    # Its compose service, where compose started it.
    service: str = ""


class ImageRecord(_OnMachine):
    id: str = ""
    tags: tuple[str, ...] = ()
    digests: tuple[str, ...] = ()
    created_at: Stamp = None
    size: int | None = None
    containers: tuple[ImageUser, ...] = ()


class StackRecord(_OnMachine):
    name: str = ""
    # "portainer" for a stack Portainer deployed, "compose" for a project
    # found only through its containers' labels.
    source: str = "compose"
    # "active" or "inactive" for a Portainer stack, which alone has one.
    status: str | None = None
    working_dir: str = ""
    # A compose project's, from its labels, and a Portainer stack's own file.
    config_files: tuple[str, ...] | None = None
    entry_point: str | None = None
    containers: tuple[ContainerName, ...] = ()


class RuntimeMount(ObservationRecord):
    type: str = ""
    # A host path for a bind, a volume's name for a volume.
    source: str = ""
    destination: str = ""
    read_only: bool = False

    @property
    def called(self) -> str:
        return mount_called(self.type, self.source)


class PortBinding(ObservationRecord):
    container_port: str = ""
    host_ip: str = ""
    host_port: str = ""


class RuntimeRecord(_OnMachine):
    """How one container is run, from Docker's inspect of it.

    Only what decides what the container can reach or do on its machine. The
    inspect document also carries the environment, the command line and every
    label, where secrets live, and none of those is named here, so none can be
    stored.
    """

    container: ThisContainer
    stack: str = ""
    service: str = ""
    image_id: str = ""
    # As the image or compose sets it: blank or "0"/"root" is root.
    user: str = ""
    privileged: bool = False
    read_only_rootfs: bool = False
    network_mode: str = ""
    pid_mode: str = ""
    ipc_mode: str = ""
    cap_add: tuple[str, ...] = ()
    cap_drop: tuple[str, ...] = ()
    # "no-new-privileges:true", "seccomp=unconfined": the option, never a profile body.
    security_opt: tuple[str, ...] = ()
    # Host device paths passed through.
    devices: tuple[str, ...] = ()
    mounts: tuple[RuntimeMount, ...] = ()
    port_bindings: tuple[PortBinding, ...] = ()
    # The ports the image says it listens on ("80/tcp" read as 80).
    exposed_ports: tuple[int, ...] = ()
    # Bytes and CPUs; zero is no limit.
    memory_limit: int = 0
    cpu_limit: float = 0.0
    pids_limit: int = 0
    restart_policy: str = ""
    # Whether the image or compose declares a health check, and its verdict.
    healthcheck: bool = False
    health: str = ""
    restart_count: int = 0
    started_at: Stamp = None
    # What a running container used when its sweep sampled it. Memory is in
    # bytes, counted as memory_usage_basis says (MEMORY_BASES); 0 is not
    # sampled.
    memory_usage: int = 0
    memory_usage_basis: str = ""
    # Nanoseconds of CPU since it started, and when that was sampled.
    cpu_time: int = 0
    usage_read_at: Stamp = None
    # Its CPU as a share of one core (100 is one core busy) between the last
    # sweep's sample and this one: HQ's, set as it stores the reading
    # (with_cpu_share), so no controller sends it.
    cpu_percent: SkipJsonSchema[float | None] = None


# How a runtime record's memory_usage was counted, as the controller names it,
# and what it is called where it is shown. Anonymous memory is the cgroup's
# anon, production's own reading of a container; where Docker reports none,
# usage less the file cache the kernel can drop.
MEMORY_BASES = {
    "anon": "anonymous memory",
    "usage less inactive file": "in use, less file cache",
}


def cpu_share(earlier: Mapping[str, Any] | None, later: Mapping[str, Any]) -> float | None:
    """A container's CPU between two samples as a share of one core, to a
    tenth. None when the two do not bound a window: there is no earlier one,
    either was taken at no known time, they are out of order, or the counter
    went back. One sample alone is all the CPU since the container started,
    never its current use."""

    if earlier is None:
        return None
    start, end = moment(earlier.get("usage_read_at")), moment(later.get("usage_read_at"))
    before, used = int(earlier.get("cpu_time") or 0), int(later.get("cpu_time") or 0)
    if start is None or end is None or end <= start or used < before:
        return None
    return round((used - before) / ((end - start).total_seconds() * 1e9) * 100, 1)


def _run(record: Mapping[str, Any]) -> tuple[str, str] | None:
    """One run of a container: a restart starts its CPU counter again."""

    started = str(record.get("started_at") or "")
    key = container_key(record.get("host"), record.get("container"))
    return (key, started) if key and started else None


def with_cpu_share(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each runtime record's CPU share since the same run's sample in the
    reading last stored, set on every record so none keeps one it was sent."""

    earlier = {run: record for record in last if (run := _run(record)) is not None}
    for record in records:
        run = _run(record)
        record["cpu_percent"] = cpu_share(earlier.get(run), record) if run is not None else None
    return records


def _network(docker_network: NetworkRecord) -> str:
    parts = [docker_network.driver, *(str(subnet) for subnet in docker_network.subnets)]
    if docker_network.internal:
        parts.append("internal, no route out")
    return str(dotted(*parts))


def image_title(record: ImageRecord) -> str:
    tags = record.tags
    return str(tags[0]) if tags else short_id(record.id)


def short_id(value: str) -> str:
    """A Docker id as Docker prints it: twelve characters, no algorithm."""

    return value.split(":", 1)[-1][:12]


OBSERVATIONS = (
    ObservationSpec(
        ENVIRONMENT_KIND,
        PROVIDER,
        "Docker environment",
        EnvironmentRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=lambda record: record.name,
        relation="Docker",
    ),
    ObservationSpec(
        NETWORK_KIND,
        PROVIDER,
        "Docker network",
        NetworkRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=lambda record: record.name,
        relation="Networks",
        describe=_network,
        relations=frozendict({"containers": "On network"}),
        connects=True,
    ),
    ObservationSpec(
        VOLUME_KIND,
        PROVIDER,
        "Volumes and mounts",
        VolumeRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=lambda record: record.called,
        relation="Stores data in",
    ),
    ObservationSpec(
        IMAGE_KIND,
        PROVIDER,
        "Docker image",
        ImageRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=image_title,
        relation="Images",
        relations=frozendict({"containers": "Runs image"}),
    ),
    ObservationSpec(
        RUNTIME_KIND,
        PROVIDER,
        "Container settings",
        RuntimeRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=lambda record: record.container,
        relation="Runs",
        from_last=with_cpu_share,
    ),
    ObservationSpec(
        STACK_KIND,
        PROVIDER,
        "Compose project",
        StackRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        title=lambda record: record.name,
        relation="Started by compose project",
        relations=frozendict({"containers": "Started by"}),
    ),
)
