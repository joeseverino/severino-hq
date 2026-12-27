"""Every container that is running, and whether what it runs is okay.

One row per running container, joined from readings HQ already holds: the
sweep's containers, Portainer's images, the ``registry.*`` readings of each
image and its upstream, and for HQ's own image the GitHub App's word on how it
was built. Nothing here reads anything, so the answers are only as fresh as
those readings, and a page says when they were taken.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from types import SimpleNamespace as Row
from typing import Any, override

from hq.domains.control_plane.observations.portainer import (
    CONTAINER_KIND,
    RUNTIME_KIND,
    ContainerRecord,
    ImageRecord,
    RuntimeMount,
    RuntimeRecord,
    StackRecord,
    VolumeRecord,
)
from hq.domains.control_plane.observations.public_registry import (
    IMAGE_KIND,
    AdvisoryRecord,
    DigestRecord,
    ProvenanceRecord,
    PublishedImageRecord,
    ReleaseRecord,
    UpstreamReleasesRecord,
    VulnerabilitiesRecord,
)

from .. import attestations
from ..checks import Check, Examples
from ..github_public import github_repository, repository_key
from ..images import ImageRef, affected, compare, newer, version
from ..labels import say
from ..moments import Age, when
from ..projection import projected, projection_scope
from ..tone import Phrase, Tone
from ..ui import counted
from .image_findings import Aim, ranked
from .standard import STANDARD, posture_of, runtime_path
from .state import ContainerState, uptime_of
from .words import UP_TO_DATE, ImageStandingWords
lazy from .. import domains, machines
lazy from ..app_updates import builds, update_aim
lazy from ..attestations import github_source, module_repository
lazy from ..entity_links import EntityLink, container_link, entity_link
lazy from ..facts import loaded, records_of, snapshots_of, speaks_now, stands
lazy from ..freshness import Freshness, freshness, last_read
lazy from ..github_estate import repository_for
lazy from ..infrastructure import enabled_resources
lazy from ..inventory import record_token
lazy from ..machines import Serving, machine as machine_named, served_by
lazy from ..osv import grouped
lazy from ..supply_chain import supply_chain_of
lazy from ..web_addresses import web_url
lazy from .hardening import hardening_of, help_for
lazy from .usage import NO_SAMPLE, usage_of

VULNERABLE = "vulnerable"
BEHIND = "behind"
CURRENT = "current"
UNKNOWN = "unknown"
# How HQ knows what an image is built from, most trusted first: the operator's
# word, the image's label, the provenance its publisher attached, the module
# its SBOM says its binaries were built as, the registry it lives in.
DECLARED = "declared"
LABEL = "label"
PROVENANCE = "provenance"
SBOM = "sbom"
REGISTRY = "registry"
# The packages that put a shell in an image, by the name a package URL gives them.
SHELLS = frozenset({"ash", "bash", "busybox", "busybox-binsh", "dash", "mksh", "toybox", "zsh"})
# What an image built on the machine that runs it reads as, wherever its standing is said.
BUILT_HERE = "Built on its host"
_KNOWN_BY = {
    DECLARED: "as set in HQ",
    LABEL: "by its label",
    PROVENANCE: "by its provenance",
    SBOM: "by its package list",
    REGISTRY: "by its registry",
}


def up_for(status: str, started: datetime | None, *, running: bool) -> str:
    """How long a container has been up, as HQ writes a length of time, when
    Docker's inspect gave its start time; Docker's own phrase otherwise.

    The one way any page says it. Docker's phrase is fixed at the moment it
    was read and rounds its own way, so beside an age HQ counts from the start
    time it would say the same fact twice, differently.
    """

    if started is None or not running:
        return uptime_of(status)
    return Age("up", started)


class Running(ContainerRecord):
    """A container as its machine's listing last held it, with what HQ
    declares of it.

    Every member was true at ``observed_at`` and may not be now. The page says
    when, because a container list with no timestamp invites being read as live.
    """

    state: ContainerState = ContainerState.UNKNOWN
    observed_at: datetime | None = None
    # The declaration already watching this, when one is. A field rather than a
    # lookup, because a page renders a table of these and a property would be a
    # query per row, and every row asks the same question of the same table.
    watcher: str = ""
    # Folded away on the machine's page. Still watched, still controllable,
    # this is about where it sits, not about whether HQ can act on it.
    hidden: bool = False
    # It as last read, where it is not read now (``as_last_read``).
    was: Running | None = None

    @classmethod
    def of(
        cls, record: ContainerRecord, observed_at: datetime | None, watchers: Mapping[tuple[str, str], tuple[str, bool]]
    ) -> Running:
        watcher, hidden = watchers.get((record.host, record.name), ("", False))
        return cls.model_construct(
            **{
                **vars(record),
                "state": ContainerState.read(record.state),
                "observed_at": observed_at,
                "watcher": watcher,
                "hidden": hidden,
            }
        )

    def as_last_read(self) -> Running:
        """It once its connection stops answering for it: the state it was
        read in and when, or the moment alone where HQ holds no state."""

        known = self.state is not ContainerState.UNKNOWN
        read = (
            say(t"{Phrase(self.state.label)} when last read, {when(self.observed_at)}")
            if known
            else last_read(self.observed_at)
        )
        return self.model_copy(update={"state": ContainerState.NOT_READ, "was": self, "status": read})

    @property
    def seen(self) -> Running:
        """It as last read, now or before."""

        return self.was or self

    @property
    def token(self) -> str:
        """The handle adoption looks this record up by."""

        return record_token(CONTAINER_KIND, (self.host, self.name))

    @property
    def verbs(self) -> tuple[str, ...]:
        """What it makes sense to ask of a container in this state.

        Offering all three always means offering Start to something already
        running, whose only outcome is Docker answering "already started" a
        minute later in a job result. The state is right here; the buttons
        should read it: the last one read, where it is not read now.
        """

        return ("stop", "restart") if self.seen.state.running else ("start",)


def container_watchers() -> dict[tuple[str, str], tuple[str, bool]]:
    """Which declaration watches which container, and whether it is folded away.

    Keyed on the identity the provider uses, so a container declared in HQ and
    the same container found by a sweep are recognized as one thing. Both facts
    come back together because a page rendering a table of containers asks both
    of every row, and asking twice is two queries for one join.
    """

    return {
        (resource.spec.get("host", ""), resource.spec.get("name", "")): (
            resource.key,
            bool(resource.spec.get("hidden")),
        )
        for resource in enabled_resources()
        if resource.kind == CONTAINER_KIND
    }


class ImageStanding(ImageStandingWords):
    """What is known about one image at one version, wherever it runs."""

    @property
    @override
    def aim(self) -> Aim | None:
        return update_aim(self.address) if self.address else self.aimed

    @property
    def upstream(self) -> str:
        """``owner/repository`` of the source, or ""."""

        return self.source.removeprefix("https://github.com/")

    @property
    def source_known_by(self) -> str:
        return _KNOWN_BY.get(self.source_from, "")

    @property
    def provenance(self) -> ProvenanceRecord | None:
        return self.attested.provenance if self.attested else None

    @property
    def built_at(self) -> datetime | None:
        return self.provenance.finished_at if self.provenance else None

    @property
    def checked_at(self) -> datetime | None:
        return self.checked.read_at if self.checked else None

    @property
    def attestations_read(self) -> bool:
        """Whether HQ read what its publisher attached, so an absent package
        list or provenance is a fact rather than a gap in what HQ knows."""

        return self.attested is not None and not self.attested.unread

    @property
    def built_on(self) -> tuple[str, ...]:
        return attestations.built_on(self.provenance.materials if self.provenance else ())

    @property
    def shell_free(self) -> bool:
        """Whether its image holds no shell, so nothing can run a command
        inside it: its provenance names a distroless base, or its package list
        was read and names no shell."""

        if any("distroless" in base for base in self.built_on):
            return True
        packages = self.attested.packages if self.attested else ()
        named = {purl.partition("?")[0].partition("@")[0].rpartition("/")[2] for purl in packages}
        return bool(packages) and not named & SHELLS

    @property
    def state(self) -> str:
        if self.actionable:
            return VULNERABLE
        if self.aim is not None:
            return BEHIND
        if self.built_here:
            return CURRENT
        if self.repository is not None:
            return CURRENT if self.repository.running else UNKNOWN
        if self.unread or not version(self.tag) or self.read_at is None:
            return UNKNOWN
        return CURRENT

    @property
    def reading(self) -> Freshness | None:
        """Its registry reading's age, judged by how often an image is read;
        None for an image built on its host, which no registry publishes."""

        return None if self.built_here else freshness(IMAGE_KIND, self.read_at)

    @property
    def update_said(self) -> Phrase:
        """The release its update names, in its row's and its band's words:
        in attention exactly where it is one worth moving to
        (``update_state``), good once it is known to be up to date. An image
        a repository HQ reads deploys says its update's words
        (``app_updates.update_said``)."""

        if self.latest:
            return Phrase(self.latest, Tone.ATTENTION if self.recommended else "")
        return Phrase("Up to date", Tone.GOOD) if self.update_state == UP_TO_DATE else Phrase("Unknown")

    @property
    def label(self) -> str:
        return f"{self.image.short}:{self.tag}" if self.tag else self.image.short

    @property
    def summary(self) -> str:
        """The standing in a few words, as every page and the API say it."""

        state = self.state
        if state == VULNERABLE and self.advisories:
            return counted(len(self.known_vulnerabilities), "known vulnerability", "known vulnerabilities")
        if state == VULNERABLE:
            return counted(len(self.known_vulnerabilities), "serious vulnerability", "serious vulnerabilities")
        if state == BEHIND:
            return f"{self.latest} available"
        if state == CURRENT and self.repository is not None:
            return self.repository.verification_said or "Deployed"
        if state == CURRENT and self.built_here:
            return BUILT_HERE
        if state == CURRENT:
            return "Up to date"
        return "Update status unknown"


@dataclass(frozen=True, slots=True)
class Container:
    running: Any
    machine: Any
    standing: ImageStanding
    # How it is run, from Docker's inspect; None where that was not read.
    runtime: RuntimeRecord | None = None
    # The names it serves where its maker states them (``example``); None
    # reads them from where every name runs, only when asked.
    named: tuple[str, ...] | None = None
    # The connections HQ calls that answer for it, where its maker states
    # them (``example``); None reads them, only when asked.
    called: tuple[str, ...] | None = None

    @property
    def serves(self) -> tuple[str, ...]:
        if self.named is not None:
            return self.named
        return served_by().get((self.machine.name, self.running.name), Serving()).names

    @property
    def calls(self) -> tuple[str, ...]:
        """The connections HQ calls whose answer says whether it works: one
        whose address is it, and for an image with no shell, which Docker
        cannot check from inside, one into any container of its compose
        project, whose answer stands for the project's."""

        if self.called is not None:
            return self.called
        machine, inside = self.machine.name, machines.connections_inside()
        project = self.running.stack if self.standing.shell_free else ""
        keys = [key for key, stack in stacks().items() if key[0] == machine and stack == project] if project else []
        return tuple(
            dict.fromkeys(
                row.connection_ref for key in (*keys, (machine, self.running.name)) for row in inside.get(key, ())
            )
        )

    @property
    def uptime(self) -> str:
        return up_for(
            self.running.status, self.runtime.started_at if self.runtime else None, running=self.running.state.running
        )

    @property
    def commit(self) -> str:
        """The commit it runs: the release ``Repository.commit_of`` names for a
        repository HQ reads, else the one its image's label or provenance names."""

        standing = self.standing
        built = self.running.revision or (standing.provenance.revision if standing.provenance else "")
        repository = standing.repository
        return repository.commit_of(standing.digest, built) if repository is not None else built

    @property
    def commit_url(self) -> str:
        """That commit on its source, when both are known."""

        standing = self.standing
        source = (
            standing.source
            or self.running.source.rstrip("/")
            or (standing.repository.url if standing.repository else "")
        )
        commit = self.commit
        return web_url(f"{source}/commit/{commit}") if source and re.fullmatch(r"[0-9a-f]{7,40}", commit) else ""

    @property
    def address(self) -> str:
        """``machine:container``: how an API caller names this one. A colon,
        because neither a machine's name nor a container's can hold one."""

        return f"{self.machine.name}:{self.running.name}"

    @property
    def link(self):
        """Its page: its own where a record watches it, else its row on its machine's."""

        return container_link(self.machine.name, self.running.name, self.running.watcher)

    @property
    def usage(self):
        return usage_of(self.runtime)

    @property
    def posture(self):
        return posture_of(self, helps=partial(help_for, self))

    @property
    def hardening(self):
        return hardening_of(self)

    @property
    def supply_chain(self):
        return supply_chain_of(self)

    @property
    def service(self) -> str:
        """The Compose service it runs, "" where its runtime names none."""

        return self.runtime.service if self.runtime else ""

    @property
    def mounts(self) -> tuple[RuntimeMount, ...] | None:
        """What it mounts: from Docker's inspect when read, otherwise from the
        data-mount reading, which records the same mounts from the other side.
        None when neither was read, so "no mounts" is never a guess."""

        if self.runtime is not None:
            return self.runtime.mounts
        return _mounts_from_volumes().get((self.machine.name, self.running.name))

    @property
    def shared_mounts(self) -> dict[str, tuple[EntityLink, ...]]:
        """The other containers on its machine that mount each of its sources."""

        mounts = self.mounts or ()
        wanted = {mount.source for mount in mounts}
        users = {
            source: names for source, names in _mount_users().get(self.machine.name, {}).items() if source in wanted
        }
        if not any(name != self.running.name for names in users.values() for name in names):
            return {}
        others = {item.running.name: item for item in containers() if item.machine.name == self.machine.name}
        return {
            source: tuple(others[name].link for name in sorted(names) if name != self.running.name and name in others)
            for source, names in users.items()
        }

    @property
    def compose_files(self) -> tuple[str, ...]:
        """The compose files that define it, as its project's reading names them."""

        return tuple(_compose_files().get((self.machine.name, self.running.stack), ()))

    @property
    def project(self) -> Any:
        """The project that tracks the repository its image is built from."""

        return domains.by_repository().get(repository_key(self.standing.source))

    @property
    def url(self) -> str:
        """Its own page when a declaration watches it, else its machine's."""

        if self.running.watcher:
            return entity_link("resource", self.running.watcher).url
        return self.machine.url


@projected
def containers() -> list[Container]:
    """Every container the sweep found on every machine, worst standing first.

    Its own projection scope, so every container's standing shares one read of
    each reading however many run; a caller already in one shares that.
    """

    order = (VULNERABLE, BEHIND, UNKNOWN, CURRENT)
    return sorted(
        running_containers(),
        key=lambda item: (
            order.index(item.standing.state),
            not item.standing.serious,
            item.machine.name,
            item.running.name,
        ),
    )


@projected
def running_containers() -> list[Container]:
    """Every container the sweep found, in the catalog's order: what deriving
    an update reads, since the order of ``containers`` is judged by each one's update."""

    return [container_on(machine, running) for machine in machines.machine_catalog() for running in machine.containers]


def container_on(machine: Any, running: Any) -> Container:
    """One running container of a catalog machine, derived alone: what a
    caller wanting one pays, never every container's standing."""

    with projection_scope():
        return Container(
            running=running,
            machine=machine,
            standing=replace(
                _standing(running.image, machine.name, running.name), address=f"{machine.name}:{running.name}"
            ),
            runtime=_runtimes().get((machine.name, running.name)),
        )


def standings_on(machine: str) -> dict[str, ImageStanding]:
    """Each container on one machine's standing, by container name."""

    return {item.running.name: item.standing for item in containers() if item.machine.name == machine}


def standing_of(reference: str, host: str = "", container: str = "") -> ImageStanding:
    """What is known about the image ``reference`` names."""

    with projection_scope():
        return _standing(reference, host, container)


def _standing(reference: str, host: str, container: str) -> ImageStanding:
    image = ImageRef.parse(reference)
    pulled = _pulled().get((host, container))
    copy: dict[str, Any] = {"image_id": pulled.id, "built": pulled.created_at} if pulled else {}
    if _built_here(host, container, pulled):
        return ImageStanding(
            image=ImageRef("", image.short, image.tag) if image else ImageRef("", str(reference)[:19]),
            tag=image.tag if image else "",
            pinned=False,
            **copy,
            built_here=True,
        )
    if image is None:
        # A container left running an image whose name was removed reports
        # only its id. Still listed, and saying why nothing can be looked up.
        return ImageStanding(
            image=ImageRef("", str(reference or "")[:19]),
            tag="",
            pinned=False,
            unread="It runs an image by id only, so there is no name to look it up by.",
        )
    tag = image.tag or _pulled_as(image, pulled.tags if pulled else (), "tag")
    published = _published().get(image.name)
    digest = image.digest or _pulled_as(image, pulled.digests if pulled else (), "digest")
    attested = _digests().get(f"{image.name}@{digest}") if digest else None
    base = _bases().get((host, container)) if attested and not attested.packages else None
    listed = f"{base.name}@{base.digest}" if base else f"{image.name}@{digest}"
    upstream_name, source_from = source_of(image, published, attested, _declared_sources().get((host, container), ""))
    upstream = _upstreams().get(upstream_name) if upstream_name else None
    matched, unmatched = _advisories(tag, upstream)

    return ImageStanding(
        image=image,
        tag=tag,
        pinned=bool(image.digest),
        digest=digest,
        **copy,
        newer=tuple(newer(tag, published.tags)) if published else (),
        moved_to=_moved_to(tag, digest, published),
        advisories=matched,
        unmatched=unmatched,
        source=f"https://github.com/{upstream_name}" if upstream_name else "",
        source_from=source_from,
        attested=attested,
        checked=_checked().get(listed),
        base=base,
        base_attested=_digests().get(listed) if base else None,
        unread=published.unread if published else "",
        read_at=published.read_at if published else None,
        upstream_read_at=upstream.read_at if upstream else None,
        repository=repository_for(image.github),
    )


def _built_here(host: str, container: str, pulled: ImageRecord | None) -> bool:
    """Whether ``container`` runs an image built on its machine: a service its
    Compose files build. A repository digest on the copy proves no pull, since
    Docker's containerd image store gives a local build one of its own."""

    if pulled is None:
        return False
    services = (each.service for each in pulled.containers if each.container == container)
    stack = stacks().get((host, container), "")
    return builds(_compose_files().get((host, stack), ()), next(services, ""))


@projected
def stacks() -> dict[tuple[str, str], str]:
    """The Compose project each container belongs to, by ``(machine, container)``."""

    return {
        (_machine_name(record.host), record.name): record.stack for record in records_of(ContainerRecord) if record.name
    }


@projected
def _bases() -> dict[tuple[str, str], ImageRef]:
    """The image each container's image says it was built on, by ``(machine, container)``."""

    return {
        (_machine_name(record.host), record.name): base
        for record in records_of(ContainerRecord)
        if record.name and (base := ImageRef.parse(record.base)) is not None and base.digest
    }


def published_digest(image: ImageRef) -> str:
    """The digest ``image`` pins, else the one its registry says its tag names, else ""."""

    published = _published().get(image.name)
    return image.digest or (published.digests.get(image.tag, "") if published else "")


def _pulled_as(image: ImageRef, names: tuple[str, ...], part: str) -> str:
    """The tag or registry digest (``part``) the machine's copy names for
    ``image``: what a reference without one was pulled as."""

    for named in names:
        found = ImageRef.parse(named)
        if found is not None and found.name == image.name and getattr(found, part):
            return str(getattr(found, part))
    return ""


def _moved_to(tag: str, running: str, published: PublishedImageRecord | None) -> str:
    now = published.digests.get(tag, "") if published else ""
    return now if now and running and now != running else ""


def source_of(
    image: ImageRef,
    published: PublishedImageRecord | None,
    attested: DigestRecord | None,
    declared: str = "",
) -> tuple[str, str]:
    """``(owner/repository, how it is known)`` for what an image is built from."""

    labeled = github_repository(published.source) if published else None
    for named, how in (
        (declared, DECLARED),
        ("/".join(labeled) if labeled else "", LABEL),
        (github_source(attested.provenance.source) if attested and attested.provenance else "", PROVENANCE),
        (module_repository(attested.main) if attested else "", SBOM),
        (image.github, REGISTRY),
    ):
        if named:
            return named, how
    return "", ""


def _advisories(tag: str, upstream: UpstreamReleasesRecord | None) -> tuple[tuple[AdvisoryRecord, ...], int]:
    matched = []
    unmatched = 0
    for item in upstream.advisories if upstream else ():
        verdict = affected(tag, item.vulnerabilities)
        if verdict is True:
            matched.append(item)
        elif verdict is None:
            unmatched += 1
    return ranked(matched), unmatched


def aim_of(standing: ImageStanding, reference: str) -> Aim | None:
    """What is known of the release ``reference`` names, judged as a move
    from what ``standing`` runs: against its source's advisories and release.
    None where it names no tag or the one that runs."""

    image = ImageRef.parse(reference)
    if image is None or not image.tag or image.tag == standing.tag:
        return None
    digest = published_digest(image)
    upstream = _upstreams().get(standing.upstream) if standing.upstream else None
    return Aim(
        image.tag,
        digest,
        _release(image.tag, upstream),
        _advisories(image.tag, upstream)[0],
        _checked().get(f"{image.name}@{digest}") if digest else None,
        _digests().get(f"{image.name}@{digest}") if digest else None,
    )


def _release(tag: str, upstream: UpstreamReleasesRecord | None) -> ReleaseRecord | None:
    wanted = version(tag)
    held = (item for item in upstream.releases if compare(version(item.tag), wanted) == 0) if upstream else iter(())
    return next(held, None)


@projected
def _pulled() -> dict[tuple[str, str], ImageRecord]:
    """The machine's copy of the image each container runs, by ``(machine, container)``."""

    return {
        (_machine_name(record.host), user.container): record
        for record in records_of(ImageRecord)
        for user in record.containers
    }


@projected
def _runtimes() -> dict[tuple[str, str], RuntimeRecord]:
    """How each container is run, by ``(machine, container)``: what it uses
    only while that is read now, since a sample is of its moment."""

    return {
        (_machine_name(record.host), record.container): record
        if speaks_now(snapshot, record.through, record.part)
        else record.model_copy(update=NO_SAMPLE)
        for snapshot in snapshots_of(RUNTIME_KIND)
        if stands(snapshot)
        for record in loaded(snapshot, RuntimeRecord)
    }


@projected
def _mounts_from_volumes() -> dict[tuple[str, str], tuple[RuntimeMount, ...]]:
    """Each container's mounts as the data-mount reading records them, keyed
    ``(machine, container)``: every volume and bind, and who uses it how."""

    found: dict[tuple[str, str], list[RuntimeMount]] = {}
    for record in records_of(VolumeRecord):
        for user in record.used_by:
            found.setdefault((_machine_name(record.host), user.container), []).append(
                RuntimeMount(
                    type=record.type,
                    source=record.mounted,
                    destination=user.destination,
                    read_only=user.read_only,
                )
            )
    return {key: tuple(value) for key, value in found.items()}


@projected
def _mount_users() -> dict[str, dict[str, set[str]]]:
    """``{machine: {source: container names}}`` from the data-mount reading."""

    found: dict[str, dict[str, set[str]]] = {}
    for record in records_of(VolumeRecord):
        users = found.setdefault(_machine_name(record.host), {}).setdefault(record.mounted, set())
        users.update(user.container for user in record.used_by)
    return found


@projected
def _compose_files() -> dict[tuple[str, str], tuple[str, ...]]:
    return {
        # A compose file under a runtime directory was a copy made to start
        # it (a deploy works from one), gone once it has: not where it is
        # defined, and not a path anyone can open.
        (_machine_name(record.host), record.name): tuple(
            path for path in record.config_files or () if not runtime_path(path)
        )
        for record in records_of(StackRecord)
    }


def _machine_name(host: str) -> str:
    """The machine a reading's ``host`` is, named as HQ names it."""

    named = machine_named(host)
    return named.name if named else host


@projected
def _published() -> dict[str, PublishedImageRecord]:
    return {record.image: record for record in records_of(PublishedImageRecord)}


@projected
def _upstreams() -> dict[str, UpstreamReleasesRecord]:
    return {record.repository: record for record in records_of(UpstreamReleasesRecord)}


@projected
def _digests() -> dict[str, DigestRecord]:
    return {record.digest: record for record in records_of(DigestRecord)}


@projected
def _checked() -> dict[str, VulnerabilitiesRecord]:
    return {
        record.digest: record.model_copy(update={"findings": grouped(record.findings)})
        for record in records_of(VulnerabilitiesRecord)
    }


@projected
def _declared_sources() -> dict[tuple[str, str], str]:
    """``owner/repository`` a container's declaration names as its source, by
    ``(machine, container)``: the operator's word, for an image that names none."""

    found = {}
    for resource in enabled_resources():
        named = (
            github_repository(str(resource.spec.get("source", "") or "")) if resource.kind == CONTAINER_KIND else None
        )
        if named:
            on = _machine_name(str(resource.spec.get("host", "")))
            found[(on, str(resource.spec.get("name", "")))] = "/".join(named)
    return found


_ON_EXAMPLE_BOX = {"connection_ref": "portainer", "host": "example-box", "container": "web"}


def example(runtime: Mapping[str, Any] | None = None, **standing: Any) -> Any:
    """A container on example-box run as ``runtime`` says (``serves`` the
    names HQ requests of it), nothing read of how when it is empty, and its
    image as ``standing`` says."""

    record = dict(runtime or {})
    serves = tuple(record.pop("serves", ()))
    calls = tuple(record.pop("calls", ()))
    return Container(
        running=Row(
            name="web", stack="", check=None, watcher="", network_mode=record.get("network_mode", ""), ports=()
        ),
        machine=Row(name="example-box", roles=()),
        standing=ImageStanding(
            **{"image": ImageRef("ghcr.io", "example/web", "1.0"), "tag": "1.0", "pinned": True, **standing}
        ),
        runtime=RuntimeRecord.model_validate({**_ON_EXAMPLE_BOX, **record}) if record else None,
        named=serves,
        called=calls,
    )


def _fixed(container: Any, check: Check) -> bool:
    hardening = hardening_of(container)
    return hardening.covers(check.id) or any(gap.check == check.id and gap.reason for gap in hardening.unwritten)


# How a well-run container reads: a user, no-new-privileges, a limit, a check.
EXAMPLES = Examples(
    checks=STANDARD,
    subject=example,
    kept={
        "user": "1000",
        "security_opt": ["no-new-privileges:true"],
        "memory_limit": 268435456,
        "healthcheck": True,
        "network_mode": "bridge",
        "port_bindings": [{"container_port": "80/tcp", "host_ip": "127.0.0.1", "host_port": "8080"}],
    },
    fixed=_fixed,
)
