"""What a set of containers comes to, as a machine's band and the
containers page count it, each container by what its row says."""

from typing import Any

from .container_state import ContainerCount
from .container_words import UP_TO_DATE, UPDATE_AVAILABLE, UPDATE_HELD
from .containers import Container, containers
from .display_words import display
from .tone import Tone


@display
class Tally:
    """What a set of containers comes to, as a band counts it."""

    count: ContainerCount
    # Containers whose row counts a known vulnerability, the images they run,
    # and the worst tone those rows draw.
    vulnerable: int
    vulnerable_images: int
    vulnerable_tone: str
    # Counted per container and apart from vulnerabilities, a newer release
    # no move to make held apart from one that is, so with the unknown they
    # add up to the containers a registry holds (``pulled``):
    # a build on its host has no registry's version and no pin.
    update_available: int
    update_held: int
    up_to_date: int
    pinned: int
    pulled: int
    # Checked against its source's advisories or its packages against OSV.
    checkable: int

    @property
    def update_unknown(self) -> int:
        return self.pulled - self.update_available - self.update_held - self.up_to_date

    @property
    def unchecked(self) -> int:
        return self.count.total - self.checkable

    @property
    def updates_tone(self) -> str:
        """Updates as a tone: none until every one is known up to date."""

        if self.update_available:
            return Tone.ATTENTION
        return Tone.GOOD if self.up_to_date == self.pulled else ""

    @property
    def pinned_tone(self) -> str:
        return Tone.GOOD if self.pinned == self.pulled else ""

    @property
    def tone(self) -> str:
        """All of it in one tone, as a machine's band says it."""

        return Tone.worst(
            (
                self.vulnerable_tone,
                *((Tone.SERIOUS,) if self.count.stopped else ()),
                *((Tone.ATTENTION,) if self.update_available else ()),
            )
        )


def tally(found: list[Container]) -> Tally:
    """What ``found`` comes to, counted by what each one's row says."""

    vulnerable = [item.standing for item in found if item.standing.known_vulnerabilities]
    updates = [item.standing.update_state for item in found]
    return Tally(
        count=ContainerCount.of(item.running.state for item in found),
        vulnerable=len(vulnerable),
        vulnerable_images=len({standing.label for standing in vulnerable}),
        vulnerable_tone=Tone.worst(standing.vulnerability_tone for standing in vulnerable),
        update_available=updates.count(UPDATE_AVAILABLE),
        update_held=updates.count(UPDATE_HELD),
        up_to_date=updates.count(UP_TO_DATE),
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
