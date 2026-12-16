"""What HQ runs: the commit it was built from, the image that carries it, and
where its repository stands against that."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.conf import settings

from .. import deploy_outcomes
from ..absence import Absent, NotRead, Unreadable
from ..card_items import Answer, Kpi
from ..labels import short_commit
from ..moments import moment
from ..projection import iso
from ..tone import Phrase, Tone
lazy from ..entity_links import web_url
lazy from ..github_estate import repository_for
lazy from ..plugins import installed_plugins
lazy from ..routes import reverse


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
        """What production's deploy found of its image's signature, in the words its
        container says it (``Repository.verification_said``)."""

        if self.repository is None or not self.repository.production:
            return Phrase("No deploy recorded")
        return self.repository.verification_said or Phrase("No verification recorded")

    @property
    def head(self) -> str:
        return str(((self.repository.head if self.repository is not None else None) or {}).get("sha", ""))

    @property
    def production(self) -> Mapping[str, Any]:
        return (self.repository.production if self.repository is not None else None) or {}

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
        by digest; None where the reading cannot tell: one read before this
        release started, or while a deploy of this image has not ended."""

        repository = self.repository
        running = (repository.running if repository is not None else None) or {}
        if not self.digest or not (deployed := deploy_outcomes.digest(running)):
            return None
        if self.digest == deployed:
            return True
        deploying = any(
            deploy_outcomes.digest(item) == self.digest and not deploy_outcomes.ended(item)
            for item in repository.releases
        )
        read = repository.observed_at
        if deploying or self.started is None or read is None or read < self.started:
            return None
        return False

    @property
    def standing(self) -> Phrase:
        """Where the release stands, in a few words and their tone; empty while HQ cannot tell."""

        if self.runs_deployed is False:
            return Phrase("Not the deployed release", Tone.SERIOUS)
        if self.behind:
            return Phrase(f"{self.repository.default_branch or 'Its branch'} is ahead", Tone.ATTENTION)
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
    standing = container.standing if container is not None else None
    read = _vulnerabilities_read(standing)
    return Release(
        revision=settings.SEVERINO_HQ_REVISION,
        source=_source(),
        image=container.running.image if container is not None else "",
        digest=standing.digest if standing is not None else "",
        built=standing.built if standing is not None else None,
        started=moment(str(((container.runtime if container is not None else None) or {}).get("started_at") or "")),
        vulnerabilities=standing.vulnerabilities if read else "",
        vulnerabilities_note=standing.vulnerabilities_note if read else "",
        vulnerabilities_unread=None if read else _unread(standing),
        repository=repository(container),
        extensions=tuple((plugin.name, plugin.version) for plugin in installed_plugins()),
    )


def release_tile(release: Release) -> Kpi:
    said = (
        Answer.of(f"Runs {short_commit(release.commit)}", release.standing)
        if release.commit
        else Answer("Not stamped", ("This build does not say which commit it is.",))
    )
    return Kpi(
        "Release",
        said,
        # The release itself where it is one production deployed, else them all.
        url=reverse("releases:detail", args=[release.commit])
        if release.commit and release.commit == release.deployed
        else reverse("releases:list"),
        icon="deploy",
    )


def release_json(release: Release) -> dict[str, Any]:
    repository = release.repository
    return {
        "revision": release.commit,
        "source": release.source,
        "standing": release.standing or None,
        "image": release.image,
        "digest": release.digest,
        "built": iso(release.built),
        "verification": release.verification,
        "vulnerabilities": release.vulnerabilities,
        "vulnerabilities_unread": str(release.vulnerabilities_unread or "") or None,
        "repository": repository.name if repository is not None else None,
        "default_branch": repository.default_branch if repository is not None else None,
        "head": release.head,
        "deployed": release.deployed,
        "behind": release.behind,
        "runs_deployed": release.runs_deployed,
        "extensions": [{"name": name, "version": version} for name, version in release.extensions],
    }
