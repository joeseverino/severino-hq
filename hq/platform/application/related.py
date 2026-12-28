"""What a record's page lists as related to it, a section for each group.

Each group is a `references.Mentions`: a heading and its items, each a link and
a few words beside it. A page composes its groups with `related(...)`, so
every record page draws its related records in one shape.
"""

from collections.abc import Callable, Iterable
from typing import Any

from hq.platform.application.labels import dotted

from .entity_links import NODE_KINDS, EntityLink, entity_link
from .moments import when_day
from .money import money
from .page_body import Section
from .references import Kind, Mention, Mentions
from .short_lists import short_list
from .tables import Cell


def related(*groups: Mentions) -> tuple[Section, ...]:
    """A section for each group, in the order given; an empty one is not drawn,
    nor one of records whose section is off."""

    return tuple(
        Section(group.heading, short_list(group.heading, ((Cell.of(item.link), item.note) for item in group.items)))
        for group in groups
    )


def _of(kind: str, heading: str, rows: Iterable[Any], mention: Callable[[Any], Mention]) -> Mentions:
    """``rows`` of one kind of record, none of them where its section is off."""

    return Mentions(heading, tuple(map(mention, rows)) if NODE_KINDS[kind].there else ())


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

    return _of(
        Kind.WRITEUP,
        "Writeups and pages",
        rows,
        lambda row: Mention(
            entity_link(Kind.WRITEUP, row.slug, label=row.title), row.get_status_display() if status else ""
        ),
    )


def assets(rows: Iterable[Any]) -> Mentions:
    """Assets by name, with what each cost where that was recorded."""

    return _of(
        Kind.ASSET,
        "Assets",
        rows,
        lambda row: Mention(
            entity_link(Kind.ASSET, row.slug, label=row.item_name),
            money(row.total_cost) if row.total_cost is not None else "",
        ),
    )


def expenses(rows: Iterable[Any]) -> Mentions:
    """Expenses by who was paid for what, with the day and the amount."""

    return _of(
        Kind.EXPENSE,
        "Expenses",
        rows,
        lambda row: Mention(
            entity_link(Kind.EXPENSE, str(row.pk), label=row.label),
            str(dotted(when_day(row.date), money(row.total_cost))),
        ),
    )


def receipts(rows: Iterable[Any]) -> Mentions:
    """Receipts by who issued them, with the amount."""

    return _of(
        Kind.RECEIPT,
        "Receipts",
        rows,
        lambda row: Mention(entity_link(Kind.RECEIPT, str(row.pk), label=row.label), money(row.amount)),
    )
