"""A record's workflow on the record's own page, said once: the card of its
way while its instance has a row on Needs you (``sequence_reads``' `row`),
carrying that row's tone and press, and the record's problems less that row;
otherwise the one step it waits at, a fact of the record. Every page that
draws a record and its way composes them here, so no page says the way twice."""

from collections.abc import Mapping, Sequence as Run
from dataclasses import dataclass
from typing import Any

from .instances import record_way
from .sequences import Sequence, Step
lazy from .action_links import revived
lazy from .dashboard import readable_queue
lazy from .pages import PageAction
lazy from .problems import problems_about
lazy from .security import Principal


@dataclass(frozen=True, slots=True)
class WayHere:
    """A record's way as its page draws it, and the page's problems beside it."""

    sequence: Sequence | None
    # The instance's row on Needs you as the reader reads it, None for none;
    # the page's problems name it by its key, which they carry without its instance.
    row: Mapping[str, Any] | None
    problems: tuple[Mapping[str, Any], ...]
    # The press of the person's next step, the one its row offers.
    capability: str = ""

    @property
    def card(self) -> bool:
        """Whether its way is drawn whole: while its instance is listed."""

        return self.sequence is not None and self.row is not None

    @property
    def tone(self) -> str:
        return str((self.row or {}).get("status") or "")

    @property
    def press(self) -> PageAction | None:
        """The press its row offers for the person's next step, as the row draws it."""

        steps = (self.row or {}).get("steps", ())
        link = next(
            (
                step["link"]
                for step in steps
                if step["kind"] == "press" and step["link"]["capability"] == self.capability
            ),
            None,
        )
        return PageAction.of(revived(link)) if link is not None and self.capability else None

    @property
    def waits(self) -> Step | None:
        """The step it stands at, said as a fact of the record while its way is not drawn."""

        return None if self.card or self.sequence is None else self.sequence.at


def way_here(
    kind: str, key: str, url: str, principal: Principal, problems: Run[Mapping[str, Any]] | None = None
) -> WayHere:
    """The way of the record ``key`` of ``kind``, at ``url``, as ``principal``
    reads its page, with the page's problems (``problems``, else those about
    ``url``) less its instance's row."""

    found = tuple(problems_about(url, principal) if problems is None else problems)
    spec = record_way(kind)
    subject = spec.now().get(key) if spec is not None else None
    if spec is None or subject is None:
        return WayHere(None, None, found)
    sequence = spec.of(subject, key)
    instance = f"{spec.name}:{spec.instance(key, subject)}"
    row = next((item for item in readable_queue(principal) if item["instance"] == instance), None)
    press = spec.press(subject)
    return WayHere(
        sequence if sequence.steps else None,
        row,
        tuple(item for item in found if row is None or item["key"] != row["key"]),
        press.capability if press is not None else "",
    )
