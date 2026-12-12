"""Findings about Pocket ID: a thing HQ read right there before and reads wrong now.

What HQ has never read right is a setup step (``getting_started``), never
one of these, so a step not taken yet arrives as a to-do and only a change
away from a state that held arrives as a problem (``pocket_id_reading``).
"""

from hq.domains.control_plane.provider_adapters.pocket_id import API_RECORD

from ..pocket_id_reading import current
from ..tone import Tone
from .model import Finding, FindingEstate, FindingRule
from .steps import Do, Yours


def _drifted(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each thing HQ read right in Pocket ID before and reads wrong now."""

    reading = current()
    held = estate.by_key().get(API_RECORD)
    if reading is None or held is None:
        return ()
    return tuple(
        Finding(
            rule="pocket-id-drifted",
            subject=held.placed["subject"],
            # Each thing left is an item of its own in the queue, which keys
            # an item by its rule, subject and part.
            part=f"{item.owner}: {item.claim}",
            claim=item.claim,
            part_label=item.owner,
            severity=Tone.SERIOUS,
            fixes=item.steps,
        )
        for item in reading.left
        if item.drifted
    )


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "pocket-id-drifted",
        "Pocket ID changed from what HQ read before",
        Tone.SERIOUS,
        _drifted,
        remedy=Yours(
            Do("Set it in Pocket ID as the steps say.", label="Set it in Pocket ID"),
            "HQ only reads Pocket ID's clients and policies, and never writes them.",
        ),
        bars={Tone.SERIOUS: "HQ read it right in Pocket ID before and reads it wrong now"},
    ),
)
