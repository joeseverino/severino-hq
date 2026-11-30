"""What a set of containers comes to, as a machine's band and the
containers page count it, each container by what its row says."""

from typing import Any

from ..card_items import Answer
from ..display_words import display
from ..tone import Phrase, Tone
from ..ui import counted, measured
from .running import Container, containers
from .state import ContainerCount
from .words import UP_TO_DATE, UPDATE_HELD
lazy from ..app_updates import has_update


@display
class Tally:
    """What a set of containers comes to, as a band counts it."""

    count: ContainerCount
    # Containers whose row counts a known vulnerability, the images they run,
    # and the worst tone those rows draw.
    vulnerable: int
    vulnerable_images: int
    vulnerable_tone: str
    # Counted per container and apart from vulnerabilities: an update as its
    # finding raises it (``app_updates.has_update``), then of the rest a newer
    # release no move to make, one up to date and one HQ cannot tell, among
    # the containers a registry holds (``pulled``): a build on its host has no
    # registry's version and no pin.
    update_available: int
    update_held: int
    up_to_date: int
    update_unknown: int
    pinned: int
    pulled: int
    # Checked against its source's advisories or its packages against OSV.
    checkable: int

    @property
    def unchecked(self) -> int:
        return self.count.total - self.checkable

    @property
    def vulnerable_said(self) -> Phrase:
        """The containers with a known vulnerability, in the worst tone their rows draw."""

        words = counted(self.vulnerable, "container") if self.vulnerable else "None serious"
        return Phrase(words, self.vulnerable_tone)

    @property
    def updates_said(self) -> Phrase:
        """Updates as the containers page says them: good only once every one is known up to date."""

        if self.update_available:
            return Phrase(counted(self.update_available, "has an update", "have an update"), Tone.ATTENTION)
        if self.up_to_date == self.pulled:
            return Phrase("All up to date", Tone.GOOD)
        return Phrase(f"{self.up_to_date} of {measured(self.pulled, 'up to date')}" if self.up_to_date else "Unknown")

    @property
    def pinned_said(self) -> Phrase:
        return Phrase(f"{self.pinned} of {self.pulled}", Tone.GOOD if self.pinned == self.pulled else "")

    @property
    def said(self) -> Answer:
        """All of it as a machine's band says it, led by what asks something of a reader."""

        if self.update_available or self.up_to_date == self.pulled:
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

    vulnerable = [item.standing for item in found if item.standing.known_vulnerabilities]
    due = [has_update(item) for item in found]
    # The pulled containers with no update, each by what its registry says.
    rest = [
        item.standing.update_state
        for item, update in zip(found, due, strict=True)
        if not update and not item.standing.built_here
    ]
    held, current = rest.count(UPDATE_HELD), rest.count(UP_TO_DATE)
    return Tally(
        count=ContainerCount.of(item.running.state for item in found),
        vulnerable=len(vulnerable),
        vulnerable_images=len({standing.label for standing in vulnerable}),
        vulnerable_tone=Tone.worst(standing.vulnerability_tone for standing in vulnerable),
        update_available=sum(due),
        update_held=held,
        up_to_date=current,
        update_unknown=len(rest) - held - current,
        pinned=sum(1 for item in found if item.standing.pinned),
        pulled=sum(1 for item in found if not item.standing.built_here),
        checkable=sum(1 for item in found if item.standing.checkable),
    )


def on_machine(machine: Any) -> dict[str, Any]:
    """One machine's containers as its page counts them: each one's standing
    and how many are behind, vulnerable or stopped."""

    here = [item for item in containers() if item.machine.name == machine.name]
    standings = {item.running.name: item.standing for item in here}
    return {
        "shown_containers": machine.on_show,
        "folded_containers": machine.folded,
        "standings": standings,
        "uptimes": {item.running.name: item.uptime for item in here},
        "container_counts": tally(here),
    }
