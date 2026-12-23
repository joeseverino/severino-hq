"""The short lists a page draws, each a table with no headings: records that
speak for themselves, a horizon of what is due, and shares measured against
the largest."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

from .display_words import Code
from .page_body import Section
from .pieces import Partial
from .quoted import Quoted
from .tables import Cell, DataTable, Field, Piece, Row, Said, quiet

if TYPE_CHECKING:
    from .dashboard import QueueItem

_DUE = (Field("Day"), Field("Due"), Field("State", kind="status"))
_SHARES = (Field("Name"), Field("Count", kind="numeric"))


def short_list(label: str, rows: Iterable[Row | tuple[Said, ...]], *, empty: str = "") -> DataTable:
    """Records that speak for themselves: each row what names it, with what is
    said of it beside that (``Cell.beside``), then what ends it in the quiet
    voice, a moment as its day. ``empty`` is what the list says with none."""

    held = tuple(row if isinstance(row, Row) else Row(tuple(map(Cell.saying, row))) for row in rows)
    named = tuple(
        replace(row, cells=(row.cells[0], *(_ending(cell) for cell in row.cells[1:] if not cell.says_nothing)))
        for row in held
    )
    ends = max((len(row.cells) for row in named), default=1) - 1
    columns = (Field("Name"), *(Field(f"End {at}", kind="status") for at in range(ends)))
    return DataTable(label, columns, named, headed=False, region={"empty": empty}, data={"records": ""})


def _ending(cell: Cell) -> Cell:
    return replace(cell, muted=not cell.status, form=cell.form or ("day" if cell.moment else ""))


def queued(rows: Iterable[QueueItem]) -> Piece | None:
    """The queue's own rows a page shows of what waits on its reader; None with none."""

    held = tuple(rows)
    return Piece(Partial.WORK_QUEUE, {"items": held, "grouped": True}, "") if held else None


def due(when: date, title: str, url: str = "", *, detail: str = "", state: Said = None) -> Row:
    """What falls on a day, headed by the day."""

    return Row(
        (
            Cell(moment=when, form="mark", header=True),
            Cell(title, url, name=True, lines=quiet(detail)),
            Cell.saying(state),
        )
    )


def horizon(heading: str, dated: Iterable[Row]) -> Section:
    """What is ``due``, soonest first, counted in its heading; nothing drawn when nothing is."""

    def order(row: Row) -> tuple[date | None, str]:
        day, name, *_rest = row.cells
        return day.moment, str(name.text)

    return Section(
        heading, DataTable(heading, _DUE, tuple(sorted(dated, key=order)), headed=False, data={"horizon": ""})
    )


def shares(label: str, found: Iterable[tuple[str, int]]) -> DataTable:
    """Each name with its count over a bar of its size against the largest, so
    the rows are compared with each other: against a total, a long tail is a
    row of slivers that all look the same. A name is as its provider sent it."""

    held = tuple(found)
    largest = max((count for _name, count in held), default=0) or 1

    def bar(name: str, count: int) -> Cell:
        share = round(count * 100 / largest, 1)
        return Cell(piece=Piece(Partial.METER, {"value": share, "max": 100}, words=name))

    rows = (
        Row(
            (
                Cell(name, readout=True, lines=(bar(name, count),))
                if isinstance(name, Code)
                else Cell(quoted=Quoted(name), lines=(bar(name, count),)),
                Cell(f"{count:,}", name=True),
            )
        )
        for name, count in held
    )
    return DataTable(label, _SHARES, tuple(rows), headed=False)
