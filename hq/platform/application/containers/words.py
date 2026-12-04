"""A container's standing in the words its row and its page show.

Split by column: what is known against the version that runs, and whether a
newer one is published. ``containers.ImageStanding`` carries the facts and takes
these from here, so each phrase has one owner.
"""

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from django.utils.text import capfirst, get_text_list

from ..absence import NotRead
from ..card_items import Answer
from ..entity_links import EntityLink, declared_link
from ..images import version
from ..tone import Phrase
from ..ui import agreed, counted, ended
lazy from ..upgrades import weigh

if TYPE_CHECKING:
    from .running import ImageStanding

# Whether a newer version is published, apart from what is known against it,
# and whether moving to it is worth doing (``ImageStandingWords.held_back``).
UPDATE_AVAILABLE = "available"
UPDATE_HELD = "held"
UP_TO_DATE = "current"
UPDATE_UNKNOWN = "unknown"


class ImageStandingWords:
    """The reading of a standing's facts; mixed into ``containers.ImageStanding``."""

    @property
    def checkable(self: ImageStanding) -> bool:
        """Whether anything was checked for vulnerabilities: its source's
        advisories, or its packages against OSV. A source named but never
        read has checked nothing."""

        return self.upstream_read_at is not None or bool(self.checked)

    @property
    def awaiting_read(self: ImageStanding) -> bool:
        """Whether its source is known and its advisories are only not read yet."""

        return bool(self.source) and not self.checkable

    @property
    def vulnerabilities(self: ImageStanding) -> str:
        """What is known against the version that runs, in a few words."""

        if self.advisories:
            return f"{len(self.known_vulnerabilities)} known"
        if self.urgent:
            return f"{len(self.known_vulnerabilities)} serious"
        if self.awaiting_read:
            return NotRead.HEAD
        if not self.checkable:
            return "cannot check"
        if self.unfixed:
            return f"{len(self.known_vulnerabilities)} serious" + ("" if self.fix_unread else f", {self.unfixed_said}")
        return "none serious" if self.findings else "none known"

    @property
    def vulnerabilities_note(self: ImageStanding) -> str:
        """The sentence behind ``vulnerabilities``, where it needs one."""

        if self.advisories:
            return "Its own project says this version is affected."
        if self.urgent:
            them = "them" if len(self.urgent) == len(self.known_vulnerabilities) else f"{len(self.urgent)} of them"
            return ended(f"Critical or high. {self.latest} fixes {them}")
        if self.awaiting_read:
            return self.unread or "HQ has not read its source's advisories yet."
        if not self.checkable and self.built_here:
            return "Built on its host, with no package list to check."
        if not self.checkable:
            return "The image does not say where its source is, and its publisher provides no package list."
        if self.unfixed and self.fix_unread:
            return f"The packages of {self.latest} are not checked yet."
        if self.packaged_fix:
            fixed = len(self.packaged_fix)
            some = "" if fixed == len(self.unfixed) else f"{fixed} of {len(self.unfixed)} "
            return capfirst(f"{some}fixed in their packages.")
        if self.unfixed:
            return "No fix is published yet."
        return self.checked_against

    @property
    def unfixed_said(self: ImageStanding) -> str:
        """Why nothing raises what no release fixes, as a reading says it:
        no release carries a fix its packages name, or no fix is published."""

        return "no release yet" if self.packaged_fix else "no fix yet"

    @property
    def checked_against(self: ImageStanding) -> str:
        """What was checked for what is known against it, as a reason says it."""

        parts = [
            *((self._packages_checked,) if self.checked else ()),
            *(("its project's advisories",) if self.upstream_read_at is not None else ()),
        ]
        return f"Checked {get_text_list(parts, 'and')}" if parts else ""

    @property
    def _packages_checked(self: ImageStanding) -> str:
        """How many packages OSV was asked about, of the ones its publisher
        lists where it asked about fewer, so it agrees with that list."""

        checked = int(self.checked.get("checked") or 0)
        listed = self.packages
        return f"{checked} of {counted(listed, 'package')}" if listed > checked else counted(checked, "package")

    @property
    def vulnerabilities_said(self: ImageStanding) -> Answer:
        """``vulnerabilities`` as a fact says it, over its sentence and the
        first of what is known against it, in its tone."""

        minor = {str(item.get("id", "")) for item in self.findings if item not in self.serious_findings}
        lower = (f"{len(minor)} of lower severity",) if minor and not self.urgent else ()
        return Answer(
            Phrase(capfirst(self.vulnerabilities), self.vulnerability_tone),
            (*lower, self.vulnerabilities_note, *named(self.known_vulnerabilities)),
        )

    @property
    def recommended(self: ImageStanding) -> bool:
        """Whether moving to its newest release is worth doing: it brings no
        known vulnerability of its own and, where the running version has one
        to act on, fixes at least one. Everything that offers the move reads this."""

        return bool(self.newer) and not self.held_back

    @property
    def held_back(self: ImageStanding) -> str:
        """Why its newest release is no move to make, "" where it is one or none is published."""

        if not self.newer:
            return ""
        fixes, introduces = weigh(self, self.latest, self.target_advisories, self.target_checked)
        if introduces:
            return f"{self.latest} has a known vulnerability of its own"
        if self.actionable and not fixes:
            return f"{self.latest} is not known to fix {agreed(len(self.known_vulnerabilities), 'it', 'them')}"
        return ""

    @property
    def update_state(self: ImageStanding) -> str:
        """Whether a newer version is published and worth moving to, whatever
        is known against this one: for a pulled image, the one judgment its
        row, its count and its finding read (``app_updates.has_update``)."""

        if self.newer:
            return UPDATE_HELD if self.held_back else UPDATE_AVAILABLE
        if self.built_here:
            # Its repository's open pull request or a merge its host has not
            # built says it is behind (``app_updates.update_state``), never a registry.
            return UPDATE_UNKNOWN
        if self.repository is not None:
            # Built by a repository HQ reads: its registry may refuse an
            # anonymous read, and its release pipeline, not a tag, says what
            # is newer. Newer is the default branch moving past production.
            behind = self.repository.undeployed
            return UPDATE_UNKNOWN if behind is None else UPDATE_AVAILABLE if behind else UP_TO_DATE
        if self.build is not None and self.build.get("signed"):
            return UP_TO_DATE
        return UP_TO_DATE if self.newest else UPDATE_UNKNOWN

    @property
    def update(self: ImageStanding) -> str:
        """The update state in a few words."""

        if self.built_here:
            return "from its repository"
        state = self.update_state
        if state == UPDATE_AVAILABLE and self.repository is not None and not self.newer:
            return f"{self.repository.default_branch or 'its branch'} is ahead"
        if state in (UPDATE_AVAILABLE, UPDATE_HELD):
            return f"{self.latest} available"
        return "up to date" if state == UP_TO_DATE else "unknown"

    @property
    def update_note(self: ImageStanding) -> str:
        """Why the update state is unknown or its newest release held back,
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


def named(advisories: tuple[Mapping[str, Any], ...]) -> tuple[EntityLink, ...]:
    """The first two of ``advisories``, each linked by its id with its
    severity and package beside it: a fact's reasons."""

    return tuple(
        replace(
            declared_link(str(each.get("id", "")), str(each.get("url", "")), "dependency"),
            detail=" ".join(
                filter(None, (str(each.get("severity") or ""), f"in {each['package']}" if each.get("package") else ""))
            )
            or "advisory",
        )
        for each in advisories[:2]
    )
