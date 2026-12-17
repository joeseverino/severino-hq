"""What OSV knows against an image's packages, judged by what its update's release fixes.

``containers.ImageStanding`` carries the readings and takes these from here,
as it takes its words from ``container_words``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..display_words import Code
from ..images import affected

if TYPE_CHECKING:
    from .running import ImageStanding

# Worst first; a level not named sorts after these.
SEVERITIES = ("critical", "high", "medium", "moderate", "low")
SERIOUS = ("critical", "high")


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


class ImageFindings:
    """The judgment of a standing's package findings; mixed into ``containers.ImageStanding``."""

    @property
    def findings(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """What OSV knows against its packages, worst first."""

        return ranked((self.checked or {}).get("findings") or ())

    @property
    def serious_findings(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        return tuple(item for item in self.findings if item.get("severity") in SERIOUS)

    @property
    def latest(self: ImageStanding) -> str:
        """That release's tag, as every row names it, "" where there is none."""

        return Code(aim.tag) if (aim := self.aim) is not None else ""

    @property
    def release(self: ImageStanding) -> Mapping[str, Any] | None:
        """Its source's release of that tag, None where none is read."""

        return aim.release if (aim := self.aim) is not None else None

    @property
    def fixable(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """What is known against it that its update's release is clear of,
        whether its project's advisories or OSV told HQ of it: what to act on.
        The rest is shown, never raised, since nothing can be done about it yet."""

        return fixed(self, aim.tag, aim.checked) if (aim := self.aim) is not None else ()

    @property
    def urgent(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """Its critical or high package findings its update's release fixes."""

        ids = {str(item.get("id", "")) for item in self.fixable}
        return tuple(item for item in self.serious_findings if str(item.get("id", "")) in ids)

    @property
    def fix_unread(self: ImageStanding) -> bool:
        """Whether its update's release's packages are not checked, so what
        it would fix is not known yet."""

        return (aim := self.aim) is not None and aim.checked is None

    @property
    def unfixed(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """Critical or high, each once by its id, that no release is known to fix."""

        urgent = {str(item.get("id", "")) for item in self.urgent}
        found: dict[str, Mapping[str, Any]] = {}
        for item in self.serious_findings:
            if str(item.get("id", "")) not in urgent:
                found.setdefault(str(item.get("id", "")), item)
        return tuple(found.values())

    @property
    def packaged_fix(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """Of ``unfixed``, those whose package names a version that fixes it:
        fixed where the package is made, in no release of the image yet."""

        return tuple(item for item in self.unfixed if item.get("fixed"))

    @property
    def actionable(self: ImageStanding) -> bool:
        """Whether its update's release clears something known against it: what
        decides its state, its tone, its words, its count and its finding."""

        return bool(self.fixable)

    @property
    def known_vulnerabilities(self: ImageStanding) -> tuple[Mapping[str, Any], ...]:
        """Everything serious known against it, each once by its id: its
        advisories, then every critical or high package finding, whether or
        not a release fixes it. Every count of its vulnerabilities (a row, a
        title, a band's tally, what an upgrade fixes of them) is this one's,
        so no two can disagree. Worst first."""

        found: dict[str, Mapping[str, Any]] = {}
        for item in (*self.advisories, *self.serious_findings):
            found.setdefault(str(item.get("id", "")), item)
        return ranked(found.values())
