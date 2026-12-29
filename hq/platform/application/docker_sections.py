"""The machine page's Docker bands, read from the Portainer readings.

Each band asks the join engine for one reading kind about the machine, so a
record reaches the page by the same keys it reaches the relation graph.
A record that only says why a part was unreadable is left to the facts.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from hq.domains.control_plane.observations.contract import ObservationRecord
from hq.domains.control_plane.observations.portainer import (
    CONTAINER_KIND,
    DEFAULT_NETWORKS,
    ENVIRONMENT_KIND,
    IMAGE_KIND,
    NETWORK_KIND,
    STACK_KIND,
    UNNAMED_VOLUME,
    VOLUME_KIND,
    EnvironmentRecord,
    ImageRecord,
    NetworkRecord,
    StackRecord,
    VolumeRecord,
    image_title,
)

from .absence import UNREPORTED, Absent, DoesNotApply, NoneHeld
from .containers.running import container_watchers
from .docker_estate import IMAGE_BEHIND, image_names, image_verdicts, kept_names
from .entity_links import container_link, entity_link
from .facts import emptied_through, readings
from .freshness import freshness, last_read
from .labels import Listed, capfirst, human_bytes, lower_first
from .moments import when_day
from .page_body import Section, listed
from .tables import Below, Cell, Said
from .tone import Phrase, Tone
from .ui import counted
lazy from .connections.credential_sight import EMPTIED


def _records[R: ObservationRecord](machine, shape: type[R]) -> tuple[R, ...]:
    return readings().records(shape, machine.subject)


def _text(value: Any, absent: Absent = UNREPORTED) -> Cell:
    return Cell.saying(value or absent)


def _names(values: Iterable[str] | None, of: str) -> Cell:
    names = [str(value) for value in values or () if value]
    return Cell(", ".join(names) or NoneHeld(of))


def environment_state(record: EnvironmentRecord) -> Phrase | None:
    """How a Docker environment stands, from Portainer's word for it and what
    the last listing through it found: down, or listing none of the
    containers it listed there before (``emptied``); None while it answers."""

    if record.status not in ("", "up"):
        return Phrase(capfirst(record.status), Tone.SERIOUS)
    if any(found.part == record.host for found in emptied_through(CONTAINER_KIND, record.connection_ref)):
        return Phrase(EMPTIED.label, EMPTIED.tone)
    return None


def _version(record: EnvironmentRecord) -> str:
    """Docker's version as Portainer's last snapshot of the environment said
    it, with when that was once it is out of date."""

    version, taken = record.docker_version, record.snapshot_at
    if version and taken is not None and freshness(ENVIRONMENT_KIND, taken).stale:
        return f"{version} ({lower_first(last_read(taken))})"
    return version


def _environments(machine) -> Section | None:
    records = _records(machine, EnvironmentRecord)
    if not records:
        return None
    return Section(
        "Docker environment",
        listed(
            ("Environment", "Type", "Status", "Agent", "Docker", "Read through"),
            (
                (
                    Cell(record.name),
                    _text(record.type),
                    Cell.toned(str(state), state.tone) if (state := environment_state(record)) else Cell("Up"),
                    _text(record.agent_version),
                    _text(_version(record)),
                    Cell.of(entity_link("connection", record.connection_ref)),
                )
                for record in records
            ),
        ),
        renders=(ENVIRONMENT_KIND,),
    )


def docker_line(machine) -> Listed[Said] | None:
    """A machine's one Docker environment as a line: its version and the
    connection it is read through. None when it has none, or several, which
    the table lists. How many containers run is the container list's to say."""

    records = _records(machine, EnvironmentRecord)
    if len(records) != 1:
        return None
    record = records[0]
    through = Listed("read through", entity_link("connection", record.connection_ref), join="spaced")
    return Listed(f"Docker {_version(record)}".strip(), environment_state(record), through)


def _network(record: NetworkRecord, projects: set[str]) -> Cell:
    """A network by what it is: one of Docker's own in words, a Compose
    project's as its app, linked to the container that is the app. Docker's
    name for either is on its row's open line."""

    app = record.name.removesuffix("_default")
    if own := DEFAULT_NETWORKS.get(record.name):
        cell = Cell(own)
    elif app == record.name or app not in projects:
        return Cell(record.name)
    elif held := app if app in record.containers else record.containers[0] if len(record.containers) == 1 else "":
        page = container_link(record.host, held, container_watchers().get((record.host, held), ""))
        cell = Cell.of(replace(page, label=app))
    else:
        cell = Cell(app)
    return replace(cell, below=(Below("Docker's name", (Cell(record.name, readout=True),)),))


def _networks(machine) -> Section | None:
    projects = {record.name for record in _records(machine, StackRecord)}
    records = sorted(
        (each for each in _records(machine, NetworkRecord) if each.containers or each.name not in DEFAULT_NETWORKS),
        key=lambda record: record.name,
    )
    if not records:
        return None
    return Section(
        "Networks",
        listed(
            ("Network", "Driver", "Subnet", "Containers"),
            (
                (
                    _network(record, projects),
                    Cell() if record.name == "none" else _text(record.driver),
                    _names(record.subnets, "subnets"),
                    _names(record.containers, "containers"),
                )
                for record in records
            ),
        ),
        renders=(NETWORK_KIND,),
        folded=True,
    )


def _users(record: VolumeRecord) -> Cell:
    users = [
        f"{user.container} at {user.destination}" + (" (read only)" if user.read_only else "")
        for user in record.used_by
    ]
    if users:
        return Cell(", ".join(users))
    # Only a named volume can be removed: a host path nothing mounts is not listed.
    return Cell("unused, can be removed" if record.type == "volume" else "unused", muted=True)


def _data(machine) -> Section | None:
    records = sorted(
        _records(machine, VolumeRecord),
        key=lambda record: (record.type != "volume", record.mounted),
    )
    if not records:
        return None
    return Section(
        "Storage",
        listed(
            ("Mount", "Type", "On the machine", "Used by", "Project"),
            (
                (
                    Cell(record.called),
                    Cell("Volume" if record.type == "volume" else "Host path"),
                    # A host path is its own place on the machine, already in the
                    # first cell; an unnamed volume's is the name Docker made up.
                    Cell("" if record.type != "volume" or record.called == UNNAMED_VOLUME else record.source),
                    _users(record),
                    _text(record.stack, DoesNotApply()),
                )
                for record in records
            ),
        ),
        renders=(VOLUME_KIND,),
        folded=True,
    )


def _image_state(verdicts: Mapping[str, str], record: ImageRecord, kept: frozenset[str]) -> Cell | None:
    """What needs doing about an image, or None when nothing does, as for one
    HQ keeps (``kept_names``) that nothing runs."""

    if not record.containers:
        return None if kept & image_names(record) else Cell("Unused", muted=True)
    if verdicts.get(record.id) == IMAGE_BEHIND:
        # Pulled, and not yet what runs: recreating the container runs it.
        return Cell("Newer build pulled, recreate the container to run it")
    if not record.tags:
        return Cell("No tag")
    return None


def _images(machine) -> Section | None:
    """Only images that need something. One a container runs at its tag is the
    containers table's to show, with whether it is current."""

    records = sorted(_records(machine, ImageRecord), key=image_title)
    verdicts = {running: fact for fact, _c, _r, running, _t, _s in image_verdicts(records)}
    kept = kept_names()
    rows = [(record, state) for record in records if (state := _image_state(verdicts, record, kept)) is not None]
    if not rows:
        return None
    return Section(
        "Images",
        listed(
            ("Image", "Created", "Size", "Status"),
            (
                (
                    Cell(image_title(record)),
                    _text(when_day(record.created_at) if record.created_at else ""),
                    _text(human_bytes(record.size) if record.size is not None else ""),
                    state,
                )
                for record, state in rows
            ),
        ),
        # Every image, because the containers table shows those it runs.
        renders=(IMAGE_KIND,),
    )


def _projects(machine) -> Section | None:
    records = sorted(_records(machine, StackRecord), key=lambda record: record.name)
    if not records:
        return None
    # "Started by" is a column only when Portainer started one of them.
    mixed = any(record.source == "portainer" for record in records)
    return Section(
        "Compose projects",
        listed(
            ("Project", "Started by", "Directory", "Containers"),
            (
                (
                    Cell(record.name),
                    Cell(
                        ""
                        if not mixed
                        else "Portainer" + (f", {record.status}" if record.status else "")
                        if record.source == "portainer"
                        else "Compose on the machine"
                    ),
                    _text(record.working_dir),
                    Cell(counted(len(record.containers), "container"))
                    if record.containers
                    else Cell(NoneHeld("containers running")),
                )
                for record in records
            ),
        ),
        renders=(STACK_KIND,),
        folded=True,
    )


SECTIONS: tuple[Callable[[object], Section | None], ...] = (
    _environments,
    _projects,
    _networks,
    _data,
    _images,
)
