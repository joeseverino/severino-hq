"""Readings from the Portainer credential: each Docker environment and what it holds.

Every record names its machine twice, ``host`` as the sweep files containers
and ``host_address`` as every other source knows it, so it reaches the machine
page whichever the catalog holds. Environment variables, labels other than
compose's own, and registry credentials are never named, so the schema drops
them.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.labels import dotted
lazy from hq.platform.application.moments import moment

from ..permissions import Portainer
from .contract import ObservationRecord, ObservationSpec, Stamp, container_key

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
    host: str = ""
    host_address: str = ""


class EnvironmentRecord(ObservationRecord):
    connection_ref: str
    id: int
    name: str = ""
    host: str = ""
    address: str = ""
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


class ContainerRecord(ObservationRecord):
    """One container, as Docker lists it."""

    connection_ref: str
    host: str
    host_address: str = ""
    name: str
    id: str = ""
    # Its compose project, and whether Portainer deployed that.
    stack: str = ""
    portainer_managed: bool = False
    working_dir: str = ""
    image: str = ""
    # The repository and commit its image's labels name.
    source: str = ""
    revision: str = ""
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


class MountUser(ObservationRecord):
    container: str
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


class ImageUser(ObservationRecord):
    container: str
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
    containers: tuple[str, ...] = ()


class RuntimeMount(ObservationRecord):
    type: str = ""
    # A host path for a bind, a volume's name for a volume.
    source: str = ""
    destination: str = ""
    read_only: bool = False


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

    container: str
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


def _machine(record: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(value for value in (str(record.get("host_address", "") or ""),) if value)


def _host(record: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(value for value in (str(record.get("host", "") or ""),) if value)


def _users(field: str, of: Callable[[Any], Any] = lambda item: item) -> Callable[[Mapping[str, Any]], tuple[str, ...]]:
    """The containers a record names, each keyed on the record's machine."""

    def keys(record: Mapping[str, Any]) -> tuple[str, ...]:
        named = record.get(field)
        items = (named,) if isinstance(named, str) else (named or ())
        return tuple(key for key in (container_key(record.get("host"), of(item)) for item in items) if key)

    return keys


def _chosen(record: Mapping[str, Any]) -> bool:
    """Whether a network is one an operator made, never one every Docker host has."""

    return str(record.get("name", "")) not in DEFAULT_NETWORKS


def _network(record: Mapping[str, Any]) -> str:
    parts = [str(record.get("driver", "") or ""), *(str(subnet) for subnet in record.get("subnets") or ())]
    if record.get("internal"):
        parts.append("internal, no route out")
    return str(dotted(*parts))


def image_title(record: Mapping[str, Any]) -> str:
    tags = record.get("tags") or ()
    return str(tags[0]) if tags else short_id(str(record.get("id", "")))


def short_id(value: str) -> str:
    """A Docker id as Docker prints it: twelve characters, no algorithm."""

    return value.split(":", 1)[-1][:12]


def _volume_title(record: Mapping[str, Any]) -> str:
    return str(record.get("name") or record.get("source") or "")


OBSERVATIONS: tuple[ObservationSpec, ...] = (
    ObservationSpec(
        ENVIRONMENT_KIND,
        PROVIDER,
        "Docker environment",
        EnvironmentRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=lambda record: tuple(value for value in (str(record.get("address", "") or ""),) if value),
        title=lambda record: str(record.get("name", "")),
        relation="Docker",
    ),
    ObservationSpec(
        NETWORK_KIND,
        PROVIDER,
        "Docker network",
        NetworkRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=_machine,
        title=lambda record: str(record.get("name", "")),
        relation="Networks",
        describe=_network,
        # A container on a default network says so in how it runs (its ports,
        # the own-network check), so only a chosen network is a relation.
        containers=lambda record: _users("containers")(record) if _chosen(record) else (),
        container_relation="On network",
        connects=_chosen,
    ),
    ObservationSpec(
        VOLUME_KIND,
        PROVIDER,
        "Volumes and mounts",
        VolumeRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=_machine,
        title=_volume_title,
        relation="Stores data in",
        containers=_users("used_by", lambda user: user.get("container")),
    ),
    ObservationSpec(
        IMAGE_KIND,
        PROVIDER,
        "Docker image",
        ImageRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=_machine,
        title=image_title,
        relation="Images",
        containers=_users("containers", lambda user: user.get("container")),
        container_relation="Runs image",
    ),
    ObservationSpec(
        RUNTIME_KIND,
        PROVIDER,
        "Container settings",
        RuntimeRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=_machine,
        title=lambda record: str(record.get("container", "")),
        relation="Runs",
        containers=_users("container"),
        is_container=True,
        from_last=with_cpu_share,
    ),
    ObservationSpec(
        STACK_KIND,
        PROVIDER,
        "Compose project",
        StackRecord,
        requires=(Portainer.ENVIRONMENT_ACCESS,),
        machines=_host,
        addresses=_machine,
        title=lambda record: str(record.get("name", "")),
        relation="Started by compose project",
        containers=_users("containers"),
        container_relation="Started by",
    ),
)
