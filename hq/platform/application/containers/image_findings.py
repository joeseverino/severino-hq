"""What OSV knows against an image's packages, judged by what its update's release fixes.

The readings are ``ImageFacts``, and ``ImageStandingWords`` says these in words.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..display_words import Code
from ..images import ImageRef, affected, version

# Worst first; a level not named sorts after these.
SEVERITIES = ("critical", "high", "medium", "moderate", "low")
SERIOUS: tuple[str, ...] = ("critical", "high")


@dataclass(frozen=True, slots=True)
class Aim:
    """The release an update moves an image to, and what is known of it: its
    digest, its source's release, its source's advisories against it, and its
    packages as its publisher lists them and OSV checked them (None where not read)."""

    tag: str
    digest: str = ""
    release: Mapping[str, Any] | None = None
    advisories: tuple[Mapping[str, Any], ...] = ()
    checked: Mapping[str, Any] | None = None
    attested: Mapping[str, Any] | None = None


def ranked(findings) -> tuple[Mapping[str, Any], ...]:
    """Worst first; unrated last."""

    rank = {level: index for index, level in enumerate(SEVERITIES)}
    return tuple(sorted(findings, key=lambda item: rank.get(str(item.get("severity", "")), len(SEVERITIES))))


def fixed(standing: Any, target: str, checked: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], ...]:
    """Which of what is known against the running version (``standing``) the
    version ``target`` is clear of: an advisory its range leaves the target out
    of, a serious package finding the target's checked packages (``checked``,
    None where not scanned) no longer hold. The one judge of what a move fixes."""

    pairs = {str(item.get("id", "")): item.get("vulnerabilities") for item in standing.advisories}
    serious = {str(item.get("id", "")) for item in standing.serious_findings}
    after = None if checked is None else {str(item.get("id", "")) for item in (checked.get("findings") or ())}

    def clear(item: Mapping[str, Any]) -> bool:
        key = str(item.get("id", ""))
        if key in pairs and affected(target, [tuple(pair) for pair in pairs[key] or ()]) is False:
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
    advisories: tuple[Mapping[str, Any], ...] = ()
    # Advisories whose ranges could not be read against this version.
    unmatched: int = 0
    # The GitHub repository it is built from, as a URL, and how that is known.
    source: str = ""
    source_from: str = ""
    # What its publisher attached to the digest that runs (``registry.digest``)
    # and its packages checked against OSV (``registry.vulnerabilities``).
    # None where not read.
    attested: Mapping[str, Any] | None = None
    checked: Mapping[str, Any] | None = None
    # Why the registry could not be read, when it could not.
    unread: str = ""
    read_at: datetime | None = None
    upstream_read_at: datetime | None = None
    # HQ's own image: the repository, and whether this digest is signed.
    build: Mapping[str, Any] | None = None
    # A repository HQ's GitHub App reads that builds this image: its own
    # word on the last production deploy stands in for the registry's.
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
    def packages(self) -> int:
        return len((self.attested or {}).get("packages") or ())

    @property
    def compared(self) -> bool:
        """Its registry was read and its tag is a version, so with no update
        naming a release it is known to be up to date, whatever else is known about it."""

        return not self.unread and bool(version(self.tag)) and self.read_at is not None


class ImageFindings(ImageFacts):
    """The judgment of a standing's package findings."""

    @property
    def findings(self) -> tuple[Mapping[str, Any], ...]:
        """What OSV knows against its packages, worst first."""

        return ranked((self.checked or {}).get("findings") or ())

    @property
    def serious_findings(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(item for item in self.findings if item.get("severity") in SERIOUS)

    @property
    def latest(self) -> str:
        """That release's tag, as every row names it, "" where there is none."""

        return Code(aim.tag) if (aim := self.aim) is not None else ""

    @property
    def release(self) -> Mapping[str, Any] | None:
        """Its source's release of that tag, None where none is read."""

        return aim.release if (aim := self.aim) is not None else None

    @property
    def fixable(self) -> tuple[Mapping[str, Any], ...]:
        """What is known against it that its update's release is clear of,
        whether its project's advisories or OSV told HQ of it: what to act on.
        The rest is shown, never raised, since nothing can be done about it yet."""

        return fixed(self, aim.tag, aim.checked) if (aim := self.aim) is not None else ()

    @property
    def urgent(self) -> tuple[Mapping[str, Any], ...]:
        """Its critical or high package findings its update's release fixes."""

        ids = {str(item.get("id", "")) for item in self.fixable}
        return tuple(item for item in self.serious_findings if str(item.get("id", "")) in ids)

    @property
    def fix_unread(self) -> bool:
        """Whether its update's release's packages are not checked, so what
        it would fix is not known yet."""

        return (aim := self.aim) is not None and aim.checked is None

    @property
    def unfixed(self) -> tuple[Mapping[str, Any], ...]:
        """Critical or high, each once by its id, that no release is known to fix."""

        urgent = {str(item.get("id", "")) for item in self.urgent}
        found: dict[str, Mapping[str, Any]] = {}
        for item in self.serious_findings:
            if str(item.get("id", "")) not in urgent:
                found.setdefault(str(item.get("id", "")), item)
        return tuple(found.values())

    @property
    def packaged_fix(self) -> tuple[Mapping[str, Any], ...]:
        """Of ``unfixed``, those whose package names a version that fixes it:
        fixed where the package is made, in no release of the image yet."""

        return tuple(item for item in self.unfixed if item.get("fixed"))

    @property
    def actionable(self) -> bool:
        """Whether its update's release clears something known against it: what
        decides its state, its tone, its words, its count and its finding."""

        return bool(self.fixable)

    @property
    def known_vulnerabilities(self) -> tuple[Mapping[str, Any], ...]:
        """Everything serious known against it, each once by its id: its
        advisories, then every critical or high package finding, whether or
        not a release fixes it. Every count of its vulnerabilities (a row, a
        title, a band's tally, what an upgrade fixes of them) is this one's,
        so no two can disagree. Worst first."""

        found: dict[str, Mapping[str, Any]] = {}
        for item in (*self.advisories, *self.serious_findings):
            found.setdefault(str(item.get("id", "")), item)
        return ranked(found.values())
