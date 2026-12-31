"""A record's workflows on the record's own page, said once: the same row
Notifications draws of each instance (``sequence_reads``' `row`), among the
record's problems as every list of them draws its rows, with its press. Every
page of a record composes these here, so no page draws a row of it a second time."""

from collections.abc import Iterable, Mapping, Sequence as Run
from typing import Any

from .sequence_steps import Sequence
from .sequences import named
lazy from .dashboard import readable_notifications
lazy from .findings.told import every_row
lazy from .problems import problems_about
lazy from .security import Principal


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
) -> tuple[Mapping[str, Any], ...]:
    """The problems of the record at ``url`` as ``principal`` reads its page
    (``problems``, else those about ``url``), holding the row of each of its
    ``ways`` and of each instance ``moving`` it (``instances.moving``),
    wherever that row is about."""

    found = tuple(problems_about(url, principal) if problems is None else problems)
    names = {name for way in ways if way is not None and (name := instance_of(way))} | set(moving)
    if not names:
        return found
    # The page's problems carry a row without its instance, so it is matched by its key.
    held = {item["key"] for item in found}
    notified = readable_notifications(
        principal, only=lambda row: any(each["instance"] in names or each["key"] in held for each in every_row(row))
    )
    rows = [item for item in notified if item["instance"] in names]
    # In the order Notifications gives them, most urgent first.
    order = {item["key"]: at for at, item in enumerate(notified)}
    return tuple(
        sorted(
            (*(row for row in rows if row["key"] not in held), *found),
            key=lambda item: order.get(item["key"], len(order)),
        )
    )
