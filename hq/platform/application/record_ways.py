"""A record's workflows on the record's own page, said once: the same row
Notifications draws of each instance (``sequence_reads``' `row`), among the
record's problems as every list of them draws its rows, with its press. Every
page of a record composes these here, so no page draws a way of it a second time."""

from collections.abc import Iterable, Mapping, Sequence as Run
from dataclasses import dataclass
from typing import Any

from .sequence_steps import Sequence, Step
from .sequences import named
lazy from .dashboard import readable_notifications
lazy from .findings.told import every_row
lazy from .problems import problems_about
lazy from .security import Principal


@dataclass(frozen=True, slots=True)
class WayHere:
    """A record's problems, its ways' rows among them, and the step its way
    waits at until a set time while none has a row."""

    problems: tuple[Mapping[str, Any], ...]
    # Whether an instance of its ways has a row in Notifications as the reader reads it.
    listed: bool = False
    waits: Step | None = None


def instance_of(way: Sequence) -> str:
    """The instance ``way`` is, by the name HQ files its work under; "" where its subject is gone."""

    workflow, _, key = way.key.partition(":")
    spec = named(workflow)
    subject = spec.now().get(key) if spec is not None else None
    return f"{workflow}:{spec.instance(key, subject)}" if spec is not None and subject is not None else ""


def way_here(
    url: str,
    principal: Principal,
    ways: Iterable[Sequence | None] = (),
    problems: Run[Mapping[str, Any]] | None = None,
    moving: Iterable[str] = (),
) -> WayHere:
    """The problems of the record at ``url`` as ``principal`` reads its page
    (``problems``, else those about ``url``), holding the row of each of its
    ``ways`` and of each instance ``moving`` it (``instances.moving``),
    wherever that row is about."""

    found = tuple(problems_about(url, principal) if problems is None else problems)
    drawn = tuple(way for way in ways if way is not None)
    own = {name for way in drawn if (name := instance_of(way))}
    names = own | set(moving)
    waits = next((way.at for way in drawn), None)
    waits = waits if waits is not None and waits.until else None
    if not names:
        return WayHere(found, waits=waits)
    # The page's problems carry a row without its instance, so it is matched by its key.
    held = {item["key"] for item in found}
    notified = readable_notifications(
        principal, only=lambda row: any(each["instance"] in names or each["key"] in held for each in every_row(row))
    )
    rows = [item for item in notified if item["instance"] in names]
    # In the order Notifications gives them, most urgent first.
    order = {item["key"]: at for at, item in enumerate(notified)}
    cut = sorted(
        (*(row for row in rows if row["key"] not in held), *found), key=lambda item: order.get(item["key"], len(order))
    )
    listed = any(row["instance"] in own for row in rows)
    return WayHere(tuple(cut), listed=listed, waits=None if listed else waits)
