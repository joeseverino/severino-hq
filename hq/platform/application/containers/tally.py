"""What a set of containers comes to, as a machine's band and the
containers page count it, each container by what its row says."""

from typing import Any

from .. import tone
from ..card_items import Answer
from ..display_words import display
from ..tone import Phrase, Tone
from ..ui import counted, measured
from .running import BUILT_HERE, Container, containers
from .state import ContainerCount
from .words import NO_FIX, UPDATE_HELD, UPDATE_UNKNOWN
lazy from ..app_updates import has_update, update_said


@display
class Tally:
    """What a set of containers comes to, as a band counts it."""

    count: ContainerCount
    # Containers with a known vulnerability a newer release fixes, the images
    # they run, and the worst tone their rows draw; then those whose known
    # vulnerabilities nothing published fixes yet.
    vulnerable: int
    vulnerable_images: int
    vulnerable_tone: str
    unfixed: int
    # Counted per container and apart from vulnerabilities: an update as its
    # finding raises it (``app_updates.has_update``), one its row says is up
    # to date (``app_updates.update_said``), then among the containers a
    # registry holds (``pulled``) a newer release no move to make and one HQ
    # cannot tell: a build on its host has no registry's version and no pin.
    update_available: int
    update_held: int
    up_to_date: int
    update_unknown: int
    pinned: int
    pulled: int
    # All but an image built on its host with no update waiting, which no registry says a newer version of.
    compared: int
    # Checked against its source's advisories or its packages against OSV
    # (``ImageStandingWords.checkable``, as its row says it), and those
    # holding a vulnerability nobody rates yet.
    checkable: int
    unrated: int

    @property
    def unchecked(self) -> int:
        return self.count.total - self.checkable

    @property
    def vulnerable_said(self) -> Phrase:
        """The containers with a known vulnerability to act on, in the worst
        tone their rows draw, else those with one no release fixes yet."""

        if self.vulnerable:
            return Phrase(counted(self.vulnerable, "container"), self.vulnerable_tone)
        if self.unfixed:
            return Phrase(self.unfixed_said, Tone.NEUTRAL)
        if not self.checkable:
            return Phrase("Not checked")
        return Phrase("None serious", "" if self.unchecked or self.unrated else Tone.GOOD)

    @property
    def unfixed_said(self) -> str:
        return f"{counted(self.unfixed, 'container')}, {NO_FIX}"

    @property
    def updates_said(self) -> Phrase:
        """Updates as the containers page says them: good only once every one is known up to date."""

        if self.update_available:
            return Phrase(counted(self.update_available, "has an update", "have an update"), Tone.ATTENTION)
        if not self.compared:
            return Phrase(BUILT_HERE)
        if self.up_to_date == self.compared:
            return Phrase("All up to date", Tone.GOOD)
        return Phrase(
            f"{self.up_to_date} of {measured(self.compared, 'up to date')}" if self.up_to_date else "Unknown"
        )

    @property
    def pinned_said(self) -> Phrase:
        return Phrase(f"{self.pinned} of {self.pulled}", Tone.GOOD if self.pinned == self.pulled else "")

    @property
    def said(self) -> Answer:
        """All of it as a machine's band says it, led by what asks something of a reader."""

        if self.update_available or self.up_to_date == self.compared:
            updates: str | Phrase = self.updates_said
        else:
            updates = measured(self.up_to_date, "up to date") if self.up_to_date else "Updates not checked yet"
        return Answer.of(
            Phrase(self.count.said, Tone.SERIOUS if self.count.stopped else ""),
            Phrase(counted(self.vulnerable, "vulnerable", "vulnerable"), self.vulnerable_tone)
            if self.vulnerable
            else "",
            updates,
        )


def tally(found: list[Container]) -> Tally:
    """What ``found`` comes to, counted by what each one's row says."""

    vulnerable = [item.standing for item in found if item.standing.actionable]
    known = tone.Tally(item.standing.vulnerability_tone for item in found if item.standing.known_vulnerabilities)
    updates = [update_said(item) for item in found]
    pulled = [item.standing.update_state for item in found if not item.standing.built_here]
    return Tally(
        count=ContainerCount.of(item.running.state for item in found),
        vulnerable=len(vulnerable),
        vulnerable_images=len({standing.label for standing in vulnerable}),
        vulnerable_tone=Tone.worst(standing.vulnerability_tone for standing in vulnerable),
        unfixed=known.toned(Tone.NEUTRAL),
        update_available=sum(has_update(item) for item in found),
        update_held=pulled.count(UPDATE_HELD),
        up_to_date=sum(said.tone == Tone.GOOD for said in updates),
        update_unknown=pulled.count(UPDATE_UNKNOWN),
        pinned=sum(1 for item in found if item.standing.pinned),
        pulled=len(pulled),
        checkable=sum(1 for item in found if item.standing.checkable),
        unrated=sum(1 for item in found if item.standing.unrated),
        compared=sum(said != BUILT_HERE for said in updates),
    )


def on_machine(machine: Any) -> dict[str, Any]:
    """One machine's containers as its page counts them: each one's standing
    and how many are behind, vulnerable or stopped."""

    here = [item for item in containers() if item.machine.name == machine.name]
    return {
        "containers": machine.containers,
        "items": {item.running.name: item for item in here},
        "container_counts": tally(here),
    }
