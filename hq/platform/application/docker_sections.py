"""The machine page's Docker bands, read from the Portainer readings.

Each band asks the join engine for one reading kind about the machine, so a
record reaches the page by the same keys it reaches the relation graph.
A record that only says why a part was unreadable is left to the facts.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from django.utils.text import capfirst

from hq.domains.control_plane.observations.portainer import (
    CONTAINER_KIND,
    ENVIRONMENT_KIND,
    IMAGE_KIND,
    NETWORK_KIND,
    STACK_KIND,
    VOLUME_KIND,
    image_title,
)

from .absence import UNREPORTED, Absent, DoesNotApply, NoneHeld
from .docker_estate import IMAGE_BEHIND, image_names, image_verdicts, kept_names
from .entity_links import entity_link
from .facts import emptied_through, readings
from .freshness import freshness, last_read
from .labels import human_bytes, lower_first
from .moments import moment, when_day
from .service_context import Cell, ServiceSection
from .tone import Phrase, Tone
from .ui import counted
lazy from .connections.credential_sight import EMPTIED


def _records(machine, kind: str) -> tuple[Mapping[str, Any], ...]:
    return tuple(joined.record for joined in readings().about(machine.subject, kinds=(kind,)))


def _text(value: Any, absent: Absent = UNREPORTED) -> Cell:
    text = str(value or "")
    return Cell(text or absent)


def _names(values: Iterable[str], of: str) -> Cell:
    names = [str(value) for value in values or () if value]
    return Cell(", ".join(names) or NoneHeld(of))


def environment_state(record: Mapping[str, Any]) -> Phrase | None:
    """How a Docker environment stands, from Portainer's word for it and what
    the last listing through it found: down, or listing none of the
    containers it listed there before (``emptied``); None while it answers."""

    status = str(record.get("status", "") or "")
    if status and status != "up":
        return Phrase(capfirst(status), Tone.SERIOUS)
    ref, host = str(record.get("connection_ref", "") or ""), str(record.get("host", "") or "")
    if any(found.part == host for found in emptied_through(CONTAINER_KIND, ref)):
        return Phrase(EMPTIED.label, EMPTIED.tone)
    return None


def _version(record: Mapping[str, Any]) -> str:
    """Docker's version as Portainer's last snapshot of the environment said
    it, with when that was once it is out of date."""

    version = str(record.get("docker_version", "") or "")
    taken = moment(record.get("snapshot_at"))
    if version and taken is not None and freshness(ENVIRONMENT_KIND, taken).stale:
        return f"{version} ({lower_first(last_read(taken))})"
    return version


def _environments(machine) -> ServiceSection | None:
    records = _records(machine, ENVIRONMENT_KIND)
    if not records:
        return None
    return ServiceSection(
        id="docker-environment",
        renders=(ENVIRONMENT_KIND,),
        label="Docker environment",
        columns=("Environment", "Type", "Status", "Agent", "Docker", "Read through"),
        records=tuple(
            (
                Cell(str(record.get("name", ""))),
                _text(record.get("type")),
                Cell.toned(str(state), state.tone) if (state := environment_state(record)) else Cell("Up"),
                _text(record.get("agent_version")),
                _text(_version(record)),
                Cell.of(entity_link("connection", str(record.get("connection_ref", ""))))
                if record.get("connection_ref")
                else Cell(UNREPORTED),
            )
            for record in records
        ),
    )


def docker_line(machine) -> dict[str, Any] | None:
    """A machine's one Docker environment as a line: its version and the
    connection it is read through. None when it has none, or several, which
    the table lists. How many containers run is the container list's to say."""

    records = _records(machine, ENVIRONMENT_KIND)
    if len(records) != 1:
        return None
    record = records[0]
    ref = str(record.get("connection_ref", "") or "")
    return {
        "version": _version(record),
        "state": environment_state(record),
        "connection": entity_link("connection", ref) if ref else None,
    }


def _networks(machine) -> ServiceSection | None:
    records = sorted(_records(machine, NETWORK_KIND), key=lambda record: str(record.get("name", "")))
    if not records:
        return None
    return ServiceSection(
        id="docker-networks",
        renders=(NETWORK_KIND,),
        folded=True,
        label="Networks",
        columns=("Network", "Driver", "Subnet", "Containers"),
        records=tuple(
            (
                Cell(str(record.get("name", ""))),
                _text(record.get("driver")),
                _names(record.get("subnets"), "subnets"),
                _names(record.get("containers"), "containers"),
            )
            for record in records
        ),
    )


def _users(record: Mapping[str, Any]) -> Cell:
    users = [
        f"{user.get('container', '')} at {user.get('destination', '')}"
        + (" (read only)" if user.get("read_only") else "")
        for user in record.get("used_by") or ()
    ]
    if users:
        return Cell(", ".join(users))
    # Only a named volume can be removed: a host path nothing mounts is not listed.
    return Cell("unused, can be removed" if record.get("type") == "volume" else "unused", muted=True)


def _data(machine) -> ServiceSection | None:
    records = sorted(
        _records(machine, VOLUME_KIND),
        key=lambda record: (record.get("type") != "volume", str(record.get("name") or record.get("source"))),
    )
    if not records:
        return None
    return ServiceSection(
        id="docker-data",
        renders=(VOLUME_KIND,),
        folded=True,
        label="Storage",
        columns=("Mount", "Type", "On the machine", "Used by", "Project"),
        records=tuple(
            (
                Cell(str(record.get("name") or record.get("source") or "")),
                Cell("Named volume" if record.get("type") == "volume" else "Host path"),
                # A host path is its own place on the machine, already in the first cell.
                Cell(str(record.get("source") or "")) if record.get("type") == "volume" else Cell(""),
                _users(record),
                _text(record.get("stack"), DoesNotApply()),
            )
            for record in records
        ),
    )


def _image_state(verdicts: Mapping[str, str], record: Mapping[str, Any], kept: frozenset[str]) -> Cell | None:
    """What needs doing about an image, or None when nothing does, as for one
    HQ keeps (``kept_names``) that nothing runs."""

    if not record.get("containers"):
        return None if kept & image_names(record) else Cell("Unused", muted=True)
    if verdicts.get(str(record.get("id", ""))) == IMAGE_BEHIND:
        # Pulled, and not yet what runs: recreating the container runs it.
        return Cell("Newer build pulled, recreate the container to run it")
    if not record.get("tags"):
        return Cell("No tag")
    return None


def _images(machine) -> ServiceSection | None:
    """Only images that need something. One a container runs at its tag is the
    containers table's to show, with whether it is current."""

    records = sorted(_records(machine, IMAGE_KIND), key=image_title)
    verdicts = {running: fact for fact, _c, _r, running, _t, _s in image_verdicts(records)}
    kept = kept_names()
    rows = [(record, state) for record in records if (state := _image_state(verdicts, record, kept)) is not None]
    if not rows:
        return None
    return ServiceSection(
        id="docker-images",
        # Every image, because the containers table shows those it runs.
        renders=(IMAGE_KIND,),
        label="Images",
        columns=("Image", "Created", "Size", "State"),
        records=tuple(
            (
                Cell(image_title(record)),
                _text(when_day(created) if (created := moment(record.get("created_at"))) else ""),
                _text(human_bytes(record["size"]) if isinstance(record.get("size"), int) else ""),
                state,
            )
            for record, state in rows
        ),
    )


def _projects(machine) -> ServiceSection | None:
    records = sorted(_records(machine, STACK_KIND), key=lambda record: str(record.get("name", "")))
    if not records:
        return None
    # "Started by" is a column only when Portainer started one of them.
    mixed = any(record.get("source") == "portainer" for record in records)
    return ServiceSection(
        id="docker-projects",
        renders=(STACK_KIND,),
        folded=True,
        label="Compose projects",
        columns=("Project", "Started by", "Directory", "Containers"),
        records=tuple(
            (
                Cell(str(record.get("name", ""))),
                Cell(
                    ""
                    if not mixed
                    else "Portainer" + (f", {record['status']}" if record.get("status") else "")
                    if record.get("source") == "portainer"
                    else "Compose on the machine"
                ),
                _text(record.get("working_dir")),
                Cell(counted(len(record.get("containers") or ()), "container"))
                if record.get("containers")
                else Cell(NoneHeld("containers running")),
            )
            for record in records
        ),
    )


SECTIONS: tuple[Callable[[object], ServiceSection | None], ...] = (
    _environments,
    _projects,
    _networks,
    _data,
    _images,
)
