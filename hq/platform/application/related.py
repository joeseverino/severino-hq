"""What a record's page lists as related to it, a section for each group.

Each group is a `references.Mentions`: a heading and its items, each a link and
a few words beside it. A page composes its groups with `related(...)`, so
every record page draws its related records in one shape.
"""

from collections.abc import Iterable
from typing import Any

from hq.platform.application.labels import dotted

from .entity_links import EntityLink, entity_link
from .moments import when_day
from .money import money
from .page_body import Section
from .references import Mention, Mentions
from .short_lists import short_list
from .tables import Cell


def related(*groups: Mentions) -> tuple[Section, ...]:
    """A section for each group, in the order given; an empty one is not drawn."""

    return tuple(
        Section(group.heading, short_list(group.heading, ((Cell.of(item.link), item.note) for item in group.items)))
        for group in groups
    )


def links(heading: str, found: Iterable[EntityLink]) -> Mentions:
    """Links a page already holds (a document's project, its source note)."""

    return Mentions(heading, tuple(Mention(link) for link in found))


def projects(rows: Iterable[Any], also: Iterable[EntityLink] = (), *, heading: str = "Projects") -> Mentions:
    """Projects by name, then any the record's documents name (``also``)."""

    return Mentions(
        heading,
        (
            *(Mention(entity_link("project", row.slug, label=row.name)) for row in rows),
            *(Mention(link) for link in also),
        ),
    )


def writeups(rows: Iterable[Any], *, status: bool = False) -> Mentions:
    """Writeups and pages by title; with ``status``, whether each is out."""

    return Mentions(
        "Writeups and pages",
        tuple(
            Mention(entity_link("writeup", row.slug, label=row.title), row.get_status_display() if status else "")
            for row in rows
        ),
    )


def assets(rows: Iterable[Any]) -> Mentions:
    """Assets by name, with what each cost where that was recorded."""

    return Mentions(
        "Assets",
        tuple(
            Mention(
                entity_link("asset", row.slug, label=row.item_name),
                money(row.total_cost) if row.total_cost is not None else "",
            )
            for row in rows
        ),
    )


def expenses(rows: Iterable[Any]) -> Mentions:
    """Expenses by who was paid for what, with the day and the amount."""

    return Mentions(
        "Expenses",
        tuple(
            Mention(
                entity_link("expense", str(row.pk), label=row.label),
                str(dotted(when_day(row.date), money(row.total_cost))),
            )
            for row in rows
        ),
    )


def receipts(rows: Iterable[Any]) -> Mentions:
    """Receipts by who issued them, with the amount."""

    return Mentions(
        "Receipts",
        tuple(Mention(entity_link("receipt", str(row.pk), label=row.label), money(row.amount)) for row in rows),
    )
