"""The Docker readings joined into the relation graph, and what they imply.

A container no compose project declares, a container running an image its
own tag no longer names locally, an image with no tag at all and the images
nothing runs or keeps are each read from the records as the findings are
gathered, about the machine they are on. Nothing here calls a registry:
"behind" means behind the image already pulled onto the machine.
"""

import shlex
from collections.abc import Iterable, Iterator
from typing import Any

from django.conf import settings

from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, ImageRecord, image_title, short_id

from .display_words import Code
from .entity_links import container_link, entity_link
from .facts import records_of
from .findings.model import (
    CONTAINERS_CARD,
    Finding,
    FindingEstate,
    FindingRule,
    Level,
    distinct,
)
from .findings.steps import ByHand, Do, Why, Yours
from .images import ImageRef
from .labels import human_bytes
from .projection import projected
from .tone import Tone
from .ui import counted, ended
lazy from .adoption import unmanaged
lazy from .containers.hardening import adopts
lazy from .containers.running import containers
lazy from .hq_self import own_container
lazy from .inventory import record_token
lazy from .topology_estate import machine_nodes

IMAGE_BEHIND = "image-behind"
IMAGE_UNTAGGED = "image-untagged"
IMAGES_UNUSED = "container-images-unused"
# The images the running release pins, each a file of one reference in its
# tree: the ones hq-host runs only from the copy the host holds.
PINNED = ("automation", "renovate")


def reference_tag(reference: str) -> str:
    """A container's image reference as Docker tags it: ``:latest`` when none is named."""

    text = str(reference or "")
    if not text or text.startswith("sha256:") or "@" in text:
        return ""
    return text if ":" in text.rsplit("/", 1)[-1] else f"{text}:latest"


def image_verdicts(records: Iterable[ImageRecord]) -> list[tuple[str, str, str, str, str, str]]:
    """``(fact, container, reference, running id, tagged id, service)`` for each container
    on an image the machine's tag no longer names, or on an untagged image.

    ``records`` are one environment's image records.
    """

    records = list(records)
    tagged = {tag: record.id for record in records for tag in record.tags}
    found = []
    for record in records:
        image = record.id
        for user in record.containers:
            container = user.container
            reference = user.reference
            service = user.service
            # A pull moves the tag and leaves the old image untagged, so the
            # tag is asked first: that container is behind, not untagged.
            current = tagged.get(reference_tag(reference), "")
            if current and current != image:
                found.append((IMAGE_BEHIND, container, reference, image, current, service))
            elif not record.tags:
                found.append((IMAGE_UNTAGGED, container, reference, image, "", service))
    return found


def image_names(record: ImageRecord) -> frozenset[str]:
    """Every image name an image record is held under, by its tags and its digests."""

    return frozenset(
        parsed.name
        for reference in (*(record.tags), *(record.digests))
        if (parsed := ImageRef.parse(str(reference))) is not None
    )


@projected
def kept_names() -> frozenset[str]:
    """The images HQ keeps on its machine with nothing running them: its own,
    whose earlier releases a deploy prunes itself, and each image its release
    pins (``PINNED``), which the worker and the dependency run start only from
    the copy the host holds."""

    own = own_container()
    references = (*((own.running.image,) if own is not None else ()), *release_pins())
    return frozenset(parsed.name for reference in references if (parsed := ImageRef.parse(reference)) is not None)


def release_pins() -> tuple[str, ...]:
    """The image references the running release pins (``PINNED``)."""

    pins = (settings.BASE_DIR / "deploy" / part / "image" for part in PINNED)
    return tuple(pin.read_text().strip() for pin in pins if pin.is_file())


def reclaimable(records: Iterable[ImageRecord]) -> tuple[ImageRecord, ...]:
    """The image records no container runs and HQ does not keep (``kept_names``)."""

    kept = kept_names()
    return tuple(record for record in records if not record.containers and not kept & image_names(record))


def _removed_by(record: ImageRecord) -> tuple[str, ...]:
    """What ``docker image rm`` removes this image and nothing else by: its
    tags, else the digests it was pulled by, else its id."""

    return tuple(record.tags or record.digests or (short_id(record.id),))


# ----- Findings ------------------------------------------------------------------


def unrecognized_containers(estate: FindingEstate) -> tuple[Finding, ...]:
    """A container a sweep found that no compose project declares.

    Every container that belongs on a machine is created by a compose project,
    and HQ takes those on by itself. Anything else was started by hand or by
    something HQ does not know, so it is reported rather than adopted: a
    container nobody declared must never look like one somebody did.
    """

    nodes = {node.id: node for node in estate.nodes()}
    machine = machine_nodes()
    found: list[Finding] = []
    seen: set[tuple[str, str, str]] = set()
    for item in unmanaged():
        if item.adoptable or item.kind != CONTAINER_KIND:
            continue
        name, host = str(item.spec.get("name", "")), str(item.spec.get("host", ""))
        # The sweep did not adopt it, so it has no node of its own; its machine stands for it.
        if (node := nodes.get(machine(host))) is not None and (node.id, name, host) not in seen:
            seen.add((node.id, name, host))
            found.append(
                Finding(
                    subject=node.id,
                    claim=f"Unrecognized container {name}",
                    steps=(
                        adopts(record_token(CONTAINER_KIND, (host, name)), "Adopt container"),
                        *ByHand.on(
                            host or node.label,
                            "Remove container",
                            f"docker rm -f {shlex.quote(name)}",
                            Why.NO_COMMAND,
                        ),
                    ),
                    part=name,
                    evidence=(
                        ("Container", container_link(node.label, name)),
                        ("Machine", entity_link("machine", node.label)),
                    ),
                )
            )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _environments(estate: FindingEstate) -> Iterator[tuple[Any, str, list[ImageRecord]]]:
    """``(node, host, records)``: each Docker environment's image records, on a
    machine of the estate."""

    nodes = {node.id: node for node in estate.nodes()}
    machine = machine_nodes()
    by_environment: dict[tuple[str, int | None], list[ImageRecord]] = {}
    for record in records_of(ImageRecord):
        if record.id:
            by_environment.setdefault((record.connection_ref, record.environment_id), []).append(record)
    for records in by_environment.values():
        first = records[0]
        if (node := nodes.get(machine(first.host) or machine(first.host_address))) is not None:
            yield node, str(first.host or node.label), records


def _stated(estate: FindingEstate, key: str) -> Iterator[tuple[Any, ...]]:
    """``(node, container, host, reference, running, tagged, service)`` for each
    container on a machine of the estate whose image is judged ``key``."""

    for node, host, records in _environments(estate):
        for fact, container, reference, running, tagged, service in image_verdicts(records):
            if fact == key:
                yield node, container, host, Code(reference), Code(short_id(running)), Code(short_id(tagged)), service


def images_unused(estate: FindingEstate) -> tuple[Finding, ...]:
    """The images on a machine nothing runs and HQ does not keep, and the one
    command that removes those and nothing else."""

    found = []
    for node, host, records in _environments(estate):
        if spare := sorted(reclaimable(records), key=image_title):
            size = human_bytes(sum(record.size or 0 for record in spare))
            found.append(
                Finding(
                    subject=node.id,
                    claim=counted(len(spare), "unused image", "unused images"),
                    gist=size,
                    evidence=tuple(("Image", Code(image_title(record))) for record in spare),
                    steps=ByHand.on(
                        host,
                        "Remove images",
                        "docker image rm "
                        + " ".join(shlex.quote(ref) for record in spare for ref in _removed_by(record)),
                        Why.NO_COMMAND,
                    ),
                )
            )
    return distinct(found)


def images_behind(estate: FindingEstate) -> tuple[Finding, ...]:
    """A container still running the image its tag named before the last pull."""

    return distinct(
        Finding(
            subject=node.id,
            claim=f"Runs an older {reference}",
            part_label=container,
            part=container,
            evidence=(
                ("Container", container_link(node.label, container)),
                ("Image reference", reference),
                ("Running", running),
                ("Tagged now", tagged),
            ),
            steps=_recreate(container, service, host or node.label),
        )
        for node, container, host, reference, running, tagged, service in _stated(estate, IMAGE_BEHIND)
    )


def images_untagged(estate: FindingEstate) -> tuple[Finding, ...]:
    """A container running an image no tag names, so nothing says what it is."""

    return distinct(
        Finding(
            subject=node.id,
            part_label=container,
            part=container,
            evidence=(
                ("Container", container_link(node.label, container)),
                ("Image", running),
                *((("Started from", reference),) if reference else ()),
            ),
            steps=(
                Do("Pin a tag in its compose file.", label="Pin tag"),
                *_recreate(container, service, host or node.label),
            ),
        )
        for node, container, host, reference, running, _tagged, service in _stated(estate, IMAGE_UNTAGGED)
    )


def _recreate(container: str, service: str, host: str) -> tuple[ByHand | Do, ...]:
    """Recreate the compose service on its machine from the files that define
    it, or in words where HQ read no file or service to name."""

    named = (each for each in containers() if (each.running.host, each.running.name) == (host, container))
    files = item.compose_files if (item := next(named, None)) else ()
    if service and files:
        project = " ".join(f"-f {shlex.quote(path)}" for path in files)
        line = f"docker compose {project} up -d --force-recreate {shlex.quote(service)}"
        if by_hand := ByHand.on(host, "Recreate container", line, Why.NO_COMMAND):
            return by_hand
    return (Do(ended(f"Recreate {container} from its compose project on {host}"), label="Recreate container"),)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "unrecognized-container",
        "Container started outside compose",
        (Level(Tone.SERIOUS, "a container runs that no compose project started"),),
        unrecognized_containers,
        gathered=True,
        remedy=Yours(
            Do("Adopt it, or remove it on its machine.", label="Adopt or remove"),
            "HQ cannot remove a container it did not start.",
        ),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    FindingRule(
        "container-image-behind",
        "Container runs an older image than its tag",
        (Level(Tone.ATTENTION, "a container runs an older image than its tag names now"),),
        images_behind,
        gathered=True,
        remedy=Yours(
            Do("Recreate it from its compose project.", label="Recreate container"),
            "HQ's Portainer connection restarts a container and does not recreate one.",
        ),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    FindingRule(
        "container-image-untagged",
        "Container runs an untagged image",
        (Level(Tone.ATTENTION, "a container runs an image with no tag"),),
        images_untagged,
        gathered=True,
        claim="Runs an untagged image",
        remedy=Yours(
            Do("Pin a tag in its compose file, then recreate it.", label="Pin tag"),
            "Which tag it runs is yours to choose.",
        ),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    FindingRule(
        IMAGES_UNUSED,
        "Unused images",
        (Level(Tone.NEUTRAL, "a machine has images no container runs and HQ does not keep"),),
        images_unused,
        gathered=True,
        remedy=Yours(
            Do("Remove the images nothing runs from the machine.", label="Remove unused images"),
            "HQ's Portainer connection does not remove images.",
        ),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
)
