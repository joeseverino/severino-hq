"""What HQ runs: the commit it was built from, the image that carries it, and
where its repository stands against that."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, TypedDict

from django.conf import settings

from hq.domains.control_plane.observations.host import HostRehearsalRecord

from .. import deploy_outcomes
from ..absence import Absent, NotRead, Unreadable
from ..card_items import Answer
from ..describe import Describe
from ..display_words import Code
from ..labels import Commit, Listed, capfirst, dotted, say, short_commit
from ..linked import Linked
from ..quoted import Quoted
from ..tables import Cell, Fact
from ..tone import Phrase, Tone
lazy from .. import hq_self
lazy from ..facts import kept_by
lazy from ..github_estate import repository_for
lazy from ..plugins import installed_plugins
lazy from ..routes import reverse
lazy from ..web_addresses import web_url


@dataclass(frozen=True, slots=True)
class Release:
    """What HQ runs: the commit it was built from, the image that carries it,
    and where its repository is against that."""

    revision: str
    source: str
    image: str = ""
    digest: str = ""
    built: datetime | None = None
    # When its container started: the release's start, before which no
    # reading of production's deployments can know of it.
    started: datetime | None = None
    vulnerabilities: str = ""
    vulnerabilities_note: str = ""
    # Why nothing is known against the image, where nothing was read: "none
    # known" is said only of an image whose advisories or packages were read.
    vulnerabilities_unread: Absent | None = None
    repository: Any = None
    # ``(name, version)`` of each extension composed into this build, as the
    # running process admitted them.
    extensions: tuple[tuple[str, str], ...] = ()

    @property
    def commit(self) -> str:
        """The release's commit, as ``Repository.commit_of`` names it."""

        return self.repository.commit_of(self.digest, self.revision) if self.repository is not None else self.revision

    @property
    def verification(self) -> Phrase:
        """What the deploy of the release production runs found of its image's
        signature, in the words its container says it (``Repository.verification_said``)."""

        return (self.repository and self.repository.verification_said) or Phrase("No verification recorded")

    @property
    def head(self) -> str:
        return str(((self.repository.head if self.repository is not None else None) or {}).get("sha", ""))

    @property
    def deployed(self) -> str:
        return self.repository.deployed_sha if self.repository is not None else ""

    @property
    def behind(self) -> bool | None:
        """Whether the default branch has moved past production; None unread."""

        return self.repository.undeployed if self.repository is not None else None

    @property
    def runs_deployed(self) -> bool | None:
        """Whether this process runs the image of the release production runs,
        by digest, or, while its own container is not read, by the commit that
        image was rehearsed as; None where the readings cannot tell: one read
        before this release started, or while a deploy of this image has not ended."""

        repository = self.repository
        running = repository.running if repository is not None else None
        if running is None or not (deployed := deploy_outcomes.digest(running)):
            return None
        if not self.digest:
            rehearsal = kept_by(HostRehearsalRecord, "image").get(running.image)
            return True if rehearsal is not None and rehearsal.revision == self.revision else None
        if self.digest == deployed:
            return True
        deploying = any(deploy_outcomes.digest(item) == self.digest and not item.ended for item in repository.releases)
        read = repository.observed_at
        if deploying or self.started is None or read is None or read < self.started:
            return None
        return False

    def facts(self, container: Any) -> tuple[Fact, ...]:
        """Its repository's branch, its image and what is known of it, and what is composed into it."""

        repository, image = self.repository, None
        ahead = None if self.behind is None else "Ahead of production" if self.behind else "In production"
        if self.image:
            pinned = Cell("pinned by digest", muted=True, tip=Code(self.digest)) if self.digest else None
            named = (
                Cell(Code(container.standing.image.short), readout=True, title=Code(self.image)) if container else None
            )
            image = Listed(named, pinned, join="spaced")
        unread = self.vulnerabilities_unread
        known = Cell.reading(unread=unread, muted=True) if unread else capfirst(self.vulnerabilities)
        alerts = (
            Linked(repository.alerts_said, repository.alerts_url) if repository and web_url(repository.url) else None
        )
        branch = (
            Fact(
                capfirst(repository.default_branch or "Branch"),
                ahead or Cell("Not read", muted=True),
                dotted(
                    Commit(self.head) if self.behind else None,
                    Linked(repository.name, repository.url),
                    Cell.reading(reading=repository.reading),
                ),
            )
            for repository in ([repository] if repository else ())
        )
        return (
            *branch,
            Fact("Image", image, Listed("Built", self.built, join="spaced") if self.image and self.built else None),
            Fact("Verification", self.verification if self.image else None),
            Fact(
                "Vulnerabilities",
                Listed(known, alerts) if self.image else None,
                None if unread or not self.image else self.vulnerabilities_note,
            ),
            Fact(
                "Extensions",
                Listed(
                    *(
                        Listed(Quoted(name), Cell(version, muted=True), join="spaced")
                        for name, version in self.extensions
                    )
                )
                if self.extensions
                else Cell("None composed into this build", muted=True),
            ),
        )

    @property
    def standing(self) -> Phrase:
        """Where the release stands, in a few words and their tone; empty while HQ cannot tell."""

        if self.runs_deployed is False:
            return Phrase("Not the deployed release", Tone.SERIOUS)
        if self.behind:
            return Phrase(say(t"{Code(self.repository.default_branch or 'Its branch')} is ahead"), Tone.ATTENTION)
        if self.behind is False:
            return Phrase("Up to date", Tone.GOOD)
        return Phrase("")


def repository(container: Any) -> Any:
    """The repository HQ is built from, as the GitHub App reads it: the one its
    image names, else the one this build says it came from."""

    if container is not None and container.standing.repository is not None:
        return container.standing.repository
    return repository_for(_source())


def _source() -> str:
    return web_url(settings.SEVERINO_HQ_SOURCE)


def _unread(standing: Any) -> Absent:
    """Why HQ read nothing about the image that runs, in the reading's own words."""

    if standing is None:
        return Unreadable("HQ has read no container running it")
    return Unreadable(standing.unread) if standing.unread else NotRead("its registry")


def _vulnerabilities_read(standing: Any) -> bool:
    """Whether anything was read against the image: its source's advisories or its packages."""

    return standing is not None and (standing.checked is not None or standing.upstream_read_at is not None)


def release(container: Any) -> Release:
    """What HQ runs, its image as ``container``, HQ's as read, says it: nothing
    of the image where that is the container this process replaced."""

    held = repository(container)
    if container is not None and not hq_self.runs_in(container):
        container = None
    standing = container.standing if container is not None else None
    read = _vulnerabilities_read(standing)
    return Release(
        revision=settings.SEVERINO_HQ_REVISION,
        source=_source(),
        image=container.running.image if container is not None else "",
        digest=standing.digest if standing is not None else "",
        built=standing.built if standing is not None else None,
        started=container.runtime.started_at if container is not None and container.runtime else None,
        vulnerabilities=standing.vulnerabilities if standing is not None and read else "",
        vulnerabilities_note=standing.vulnerabilities_note if standing is not None and read else "",
        vulnerabilities_unread=None if read else _unread(standing),
        repository=held,
        extensions=tuple((plugin.name, plugin.version) for plugin in installed_plugins()),
    )


def release_tile(release: Release) -> Fact:
    said = (
        Answer.of(f"Runs {short_commit(release.commit)}", release.standing)
        if release.commit
        else Answer("Not stamped", ("This build does not say which commit it is.",))
    )
    return Fact(
        "Release",
        said,
        # The release itself where it is one production deployed, else them all.
        url=reverse("releases:detail", args=[release.commit])
        if release.commit and release.commit == release.deployed
        else reverse("releases:list"),
        icon="deploy",
    )


class ComposedExtension(TypedDict):
    name: Annotated[str, Describe("The extension's name.")]
    version: Annotated[str, Describe("The version of it that runs.")]


class RunningRelease(TypedDict):
    """The release HQ runs, against the one production runs; `releases` lists each."""

    revision: Annotated[str, Describe("The commit it is released as, in full; empty for a build that names none.")]
    source: Annotated[str, Describe("The address of the repository it is built from; empty when not known.")]
    verification: Annotated[
        str, Describe("What the deploy of the release production runs found of its image's signature, in a few words.")
    ]
    behind: Annotated[
        bool | None,
        Describe("Whether the repository's default branch holds a commit production does not; null when not read."),
    ]
    runs_deployed: Annotated[
        bool | None,
        Describe("Whether it is the release production runs; null while HQ cannot tell, such as during a deploy."),
    ]
    extensions: Annotated[list[ComposedExtension], Describe("Each extension built into it; empty for none.")]


def running_release(release: Release) -> RunningRelease:
    return {
        "revision": release.commit,
        "source": release.source,
        "verification": release.verification,
        "behind": release.behind,
        "runs_deployed": release.runs_deployed,
        "extensions": [{"name": name, "version": version} for name, version in release.extensions],
    }
