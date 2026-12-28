"""What OSV knows against an image's packages, judged by what its update's release fixes.

The readings are ``ImageFacts``, and ``ImageStandingWords`` says these in words.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..display_words import Code
from ..images import ImageRef, affected, version

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.public_registry import (
        AdvisoryRecord,
        DigestRecord,
        ReleaseRecord,
        VulnerabilitiesRecord,
        Vulnerability,
        VulnerabilityFinding,
    )

# Worst first; a level not named sorts after these.
SEVERITIES = ("critical", "high", "medium", "moderate", "low", "unimportant", "none")
SERIOUS: tuple[str, ...] = ("critical", "high")


@dataclass(frozen=True, slots=True)
class Aim:
    """The release an update moves an image to, and what is known of it: its
    digest, its source's release, its source's advisories against it, and its
    packages as its publisher lists them and OSV checked them (None where not read)."""

    tag: str
    digest: str = ""
    release: ReleaseRecord | None = None
    advisories: tuple[AdvisoryRecord, ...] = ()
    checked: VulnerabilitiesRecord | None = None
    attested: DigestRecord | None = None


def ranked[V: Vulnerability](findings: Iterable[V]) -> tuple[V, ...]:
    """Worst first; unrated last."""

    rank = {level: index for index, level in enumerate(SEVERITIES)}
    return tuple(sorted(findings, key=lambda item: rank.get(item.severity, len(SEVERITIES))))


def fixed(standing: Any, target: str, checked: VulnerabilitiesRecord | None) -> tuple[Vulnerability, ...]:
    """Which of what is known against the running version (``standing``) the
    version ``target`` is clear of: an advisory its range leaves the target out
    of, a serious package finding the target's checked packages (``checked``,
    None where not scanned) no longer hold. The one judge of what a move fixes."""

    pairs = {item.id: item.vulnerabilities for item in standing.advisories}
    serious = {item.id for item in standing.serious_findings}
    after = None if checked is None else {item.id for item in checked.findings}

    def clear(item: Vulnerability) -> bool:
        key = item.id
        if key in pairs and affected(target, pairs[key]) is False:
            return True
        return after is not None and key in serious and key not in after

    return ranked(item for item in standing.known_vulnerabilities if clear(item))


@dataclass(frozen=True, slots=True)
class ImageFacts:
    """What was read of one image at one version, which every judgment of it is made from."""

    image: ImageRef
    tag: str
    pinned: bool
    # The registry's digest for what runs (``sha256:…``), which is what a scan,
    # a signature and an upgrade are about; and the machine's local image id.
    digest: str = ""
    image_id: str = ""
    # When the image running was built, as the machine's copy says.
    built: datetime | None = None
    # Published tags of the same shape and a higher version, newest first:
    # what a person updating by hand moves to, never what a repository's does.
    newer: tuple[str, ...] = ()
    # The digest the running tag names now, when it is not what runs: the tag
    # was rebuilt or moved since this was pulled.
    moved_to: str = ""
    # Advisories that apply to this version, worst first.
    advisories: tuple[AdvisoryRecord, ...] = ()
    # Advisories whose ranges could not be read against this version.
    unmatched: int = 0
    # The GitHub repository it is built from, as a URL, and how that is known.
    source: str = ""
    source_from: str = ""
    # What its publisher attached to the digest that runs (``registry.digest``)
    # and its packages checked against OSV (``registry.vulnerabilities``).
    # None where not read.
    attested: DigestRecord | None = None
    checked: VulnerabilitiesRecord | None = None
    # The image its labels say it was built on, by digest, where its own
    # package list is not to be had, and what that one's publisher attached:
    # ``checked`` is then of that list.
    base: ImageRef | None = None
    base_attested: DigestRecord | None = None
    # Why the registry could not be read, when it could not.
    unread: str = ""
    read_at: datetime | None = None
    upstream_read_at: datetime | None = None
    # Why its source's advisories could not be read, when they could not:
    # ``upstream_read_at`` is then None.
    upstream_unread: str = ""
    # A repository HQ's GitHub App reads that builds this image: its own
    # word on the release production runs stands in for the registry's.
    repository: Any = None
    # Built on the machine that runs it, from Compose files a repository HQ
    # reads: no registry holds it, so none is asked, and its update is that
    # repository's (``app_updates``).
    built_here: bool = False
    # The container it runs as (``Container.address``), whose update names
    # the release it moves to (``aim``); "" for an image no container runs.
    address: str = ""
    # That release as an example states it, where no container runs it.
    aimed: Aim | None = None

    @property
    def aim(self) -> Aim | None:
        """The release its update moves it to (``app_updates.update_target``):
        the one every judgment of what a move fixes or brings, and every
        version it names, is made against. None where no update names one, so
        nothing claims a fix."""

        return self.aimed

    @property
    def listed(self) -> DigestRecord | None:
        """The record whose package list its findings are of: its own, or its base's."""

        return self.base_attested if self.base is not None else self.attested

    @property
    def packages(self) -> int:
        return len(self.listed.packages) if self.listed is not None else 0

    @property
    def compared(self) -> bool:
        """Its registry was read and its tag is a version, so with no update
        naming a release it is known to be up to date, whatever else is known about it."""

        return not self.unread and bool(version(self.tag)) and self.read_at is not None


class ImageFindings(ImageFacts):
    """The judgment of a standing's package findings."""

    @property
    def findings(self) -> tuple[VulnerabilityFinding, ...]:
        """What OSV knows against its packages, worst first."""

        return ranked(self.checked.findings) if self.checked is not None else ()

    @property
    def serious_findings(self) -> tuple[VulnerabilityFinding, ...]:
        return tuple(item for item in self.findings if item.severity in SERIOUS)

    @property
    def latest(self) -> str:
        """That release's tag, as every row names it, "" where there is none."""

        return Code(aim.tag) if (aim := self.aim) is not None else ""

    @property
    def release(self) -> ReleaseRecord | None:
        """Its source's release of that tag, None where none is read."""

        return aim.release if (aim := self.aim) is not None else None

    @property
    def fixable(self) -> tuple[Vulnerability, ...]:
        """What is known against it that its update's release is clear of,
        whether its project's advisories or OSV told HQ of it: what to act on.
        The rest is shown, never raised, since nothing can be done about it yet."""

        return fixed(self, aim.tag, aim.checked) if (aim := self.aim) is not None else ()

    @property
    def urgent(self) -> tuple[VulnerabilityFinding, ...]:
        """Its critical or high package findings its update's release fixes."""

        ids = {item.id for item in self.fixable}
        return tuple(item for item in self.serious_findings if item.id in ids)

    @property
    def fix_unread(self) -> bool:
        """Whether its update's release's packages are not checked, so what
        it would fix is not known yet."""

        return (aim := self.aim) is not None and aim.checked is None

    @property
    def unfixed(self) -> tuple[VulnerabilityFinding, ...]:
        """Critical or high, each once by its id, that no release is known to fix."""

        urgent = {item.id for item in self.urgent}
        found: dict[str, VulnerabilityFinding] = {}
        for item in self.serious_findings:
            if item.id not in urgent:
                found.setdefault(item.id, item)
        return tuple(found.values())

    @property
    def packaged_fix(self) -> tuple[VulnerabilityFinding, ...]:
        """Of ``unfixed``, those whose package names a version that fixes it:
        fixed where the package is made, in no release of the image yet."""

        return tuple(item for item in self.unfixed if item.fixed)

    @property
    def actionable(self) -> bool:
        """Whether its update's release clears something known against it: what
        decides its state, its tone, its words, its count and its finding."""

        return bool(self.fixable)

    @property
    def known_vulnerabilities(self) -> tuple[Vulnerability, ...]:
        """Everything serious known against it, each once by its id: its
        advisories, then every critical or high package finding, whether or
        not a release fixes it. Every count of its vulnerabilities (a row, a
        title, a band's tally, what an upgrade fixes of them) is this one's,
        so no two can disagree. Worst first."""

        found: dict[str, Vulnerability] = {}
        both: tuple[Vulnerability, ...] = (*self.advisories, *self.serious_findings)
        for item in both:
            found.setdefault(item.id, item)
        return ranked(found.values())
