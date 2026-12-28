"""A container's standing in the words its row and its page show.

Split by column: what is known against the version that runs, and whether a
newer one is published, so each phrase has one owner.
"""

from dataclasses import replace

from django.utils.text import get_text_list

lazy from hq.domains.control_plane.observations.public_registry import Vulnerability

from ..absence import NotRead
from ..card_items import Answer
from ..entity_links import EntityLink, declared_link
from ..images import version
from ..labels import capfirst, dotted, prose
from ..tone import Phrase, Tone
from ..ui import counted, ended
from .image_findings import SERIOUS, ImageFindings
lazy from ..upgrades import weigh

# Whether a newer version is published, apart from what is known against it,
# and whether moving to it is worth doing (``ImageStandingWords.held_back``).
UPDATE_AVAILABLE = "available"
UPDATE_HELD = "held"
UP_TO_DATE = "current"
UPDATE_UNKNOWN = "unknown"
# What is known against a version that nothing published fixes.
NO_FIX = "no fix yet"
# What is known asks nothing of anyone: no serious one has a fix, published or packaged.
NONE_FIXABLE = "none fixable"


class ImageStandingWords(ImageFindings):
    """The reading of a standing's facts."""

    @property
    def checkable(self) -> bool:
        """Whether anything was checked for vulnerabilities: its source's
        advisories, or its packages against OSV. A source named but never
        read has checked nothing, nor has OSV where it knows none of the
        packages."""

        return self.upstream_read_at is not None or bool(self.checked and self.checked.checked)

    @property
    def unrated(self) -> int:
        """How many of what OSV matched may ask for a move and have no
        severity to say: one HQ has yet to read, or one with a fix that
        nobody rates."""

        if self.checked is None:
            return 0
        return len({*self.checked.unresolved, *(item.id for item in self.findings if item.fixed and not item.severity)})

    @property
    def awaiting_read(self) -> bool:
        """Whether its source is known and its advisories are only not read yet."""

        return bool(self.source) and not self.checkable and not self.upstream_unread

    @property
    def vulnerabilities(self) -> str:
        """What is known against the version that runs, in a few words."""

        if self.awaiting_read:
            return NotRead.HEAD
        if not self.checkable:
            return "cannot check"
        if not self.known_vulnerabilities:
            if self.unrated:
                return f"{self.unrated} not rated"
            if not self.findings:
                return "none known"
            return "none serious" if all(item.severity for item in self.findings) else NONE_FIXABLE
        settled = not (self.advisories or self.actionable or self.fix_unread)
        if settled and not self.packaged_fix:
            return NONE_FIXABLE
        count = len(self.packaged_fix) if settled else len(self.known_vulnerabilities)
        said = f"{count} {'known' if self.advisories else 'serious'}"
        return said if self.actionable or self.fix_unread else f"{said}, {self.unfixed_said}"

    @property
    def vulnerabilities_note(self) -> str:
        """The sentence behind ``vulnerabilities``, where it needs one."""

        if self.advisories:
            return "Its own project says this version is affected."
        if self.urgent:
            them = "them" if len(self.urgent) == len(self.known_vulnerabilities) else f"{len(self.urgent)} of them"
            return ended(f"Critical or high. {self.latest} fixes {them}")
        if self.awaiting_read:
            return self.unread or "Advisories not read yet."
        if not self.checkable and self.built_here:
            return "It has no package list to check."
        if not self.checkable and self.upstream_unread:
            return self.upstream_unread
        if not self.checkable and self.checked is not None:
            return "The vulnerability database covers none of its packages."
        if not self.checkable:
            return "The image does not say where its source is, and its publisher provides no package list."
        if self.unfixed and self.fix_unread:
            return f"The packages of {self.latest} are not checked yet."
        if self.packaged_fix:
            fixed = len(self.packaged_fix)
            some = "" if fixed == len(self.unfixed) else f"{fixed} of {len(self.unfixed)} "
            return capfirst(f"{some}fixed in their packages.")
        if self.unfixed:
            return f"{len(self.unfixed)} serious, with no fix published."
        return self.checked_against

    @property
    def unfixed_said(self) -> str:
        """Why nothing raises what no release fixes, as a reading says it:
        no release carries a fix its packages name, or no fix is published."""

        return "no release yet" if self.packaged_fix else NO_FIX

    @property
    def checked_against(self) -> str:
        """What was checked for what is known against it, as a reason says it."""

        parts = [
            *((self._packages_checked,) if self.checked else ()),
            *(("its project's advisories",) if self.upstream_read_at is not None else ()),
        ]
        return f"Checked {get_text_list(parts, 'and')}" if parts else ""

    @property
    def _packages_checked(self) -> str:
        """How many packages OSV was asked about, of the ones its publisher
        lists where it asked about fewer, so it agrees with that list."""

        checked = self.checked.checked if self.checked is not None else 0
        listed = self.packages
        said = f"{checked} of {counted(listed, 'package')}" if listed > checked else counted(checked, "package")
        return f"{said} of the image it is built on" if self.base is not None else said

    @property
    def worst(self) -> str:
        found = self.known_vulnerabilities
        return found[0].severity if found else ""

    @property
    def serious(self) -> bool:
        return self.worst in SERIOUS

    @property
    def vulnerability_tone(self) -> str:
        """What is known against it as a tone: good only once its packages were
        checked and what matched rated, since its project's advisories alone
        miss what its image adds, and neutral while what is known has no fix
        to move to."""

        if self.actionable:
            return Tone.SERIOUS if self.serious else Tone.ATTENTION
        if self.known_vulnerabilities:
            return Tone.NEUTRAL
        return Tone.GOOD if self.checked and self.checked.checked and not self.unrated else ""

    @property
    def vulnerabilities_said(self) -> Answer:
        """``vulnerabilities`` as a fact says it, over its sentence, listing
        what is known against it, in its tone."""

        minor = {item.id for item in self.findings if item.severity and item not in self.serious_findings}
        lower = (f"{len(minor)} of lower severity",) if minor and not self.urgent else ()
        return Answer(
            Phrase(capfirst(self.vulnerabilities), self.vulnerability_tone),
            (dotted(*lower, self.vulnerabilities_note),),
            each=named(self.known_vulnerabilities),
        )

    @property
    def recommended(self) -> bool:
        """Whether moving to its update's release is worth doing: it brings no
        known vulnerability of its own. Everything that offers the move reads this."""

        return self.aim is not None and not self.held_back

    @property
    def held_back(self) -> str:
        """Why its update's release is no move to make, "" where it is one or none is named."""

        if (aim := self.aim) is None:
            return ""
        _fixes, introduces = weigh(self, aim.tag, aim.advisories, aim.checked)
        return f"the update to {self.latest} has a known vulnerability" if introduces else ""

    @property
    def update_state(self) -> str:
        """Whether an update names a release and it is worth moving to, whatever
        is known against this one: for a pulled image, the one judgment its
        row, its count and its finding read (``app_updates.has_update``)."""

        if self.aim is not None:
            return UPDATE_HELD if self.held_back else UPDATE_AVAILABLE
        if self.built_here:
            # Its container's update decides it, never a registry
            # (``app_updates.update_said``), so its standing alone knows nothing.
            return UPDATE_UNKNOWN
        if self.repository is not None:
            # Built by a repository HQ reads: its registry may refuse an
            # anonymous read, and its release pipeline, not a tag, says what
            # is newer. Newer is the default branch moving past production.
            behind = self.repository.undeployed
            return UPDATE_UNKNOWN if behind is None else UPDATE_AVAILABLE if behind else UP_TO_DATE
        return UP_TO_DATE if self.compared else UPDATE_UNKNOWN

    @property
    def update_note(self) -> str:
        """Why the update state is unknown or its update's release held back,
        or "" when it is known."""

        if self.held_back:
            return ended(capfirst(self.held_back))
        if self.update_state != UPDATE_UNKNOWN or self.built_here:
            return ""
        if self.repository is not None:
            return "Its repository's head or its production deploy has not been read."
        if self.unread:
            return self.unread
        if not self.tag:
            return "Cannot compare. It runs an exact build with no version tag."
        if not version(self.tag):
            return f"Cannot compare. The tag {self.tag} is not a version number."
        return "Its registry has not been read yet."


def named(advisories: tuple[Vulnerability, ...]) -> tuple[EntityLink, ...]:
    """Each of ``advisories``, linked by its id with its severity and
    package beside it: what a fact's count lists."""

    return tuple(
        replace(
            declared_link(each.id, each.url, "dependency"),
            detail=prose(each.severity, f"in {each.package}" if each.package else "") or "advisory",
        )
        for each in advisories
    )
