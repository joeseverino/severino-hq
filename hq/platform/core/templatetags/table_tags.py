"""The tags a data table is drawn through: ``data_table``, which draws a
``DataTable`` whole, and the parts of a table it draws.

Which columns show is the browser's to say (``data_table``'s rules).
"""

from typing import Annotated, Any

from django import template
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.column_kinds import check_drop, column_kind
from hq.platform.application.describe import Describe
from hq.platform.application.tables import Cell, DataTable, Field, Row
from hq.platform.core.part_examples import tags
from hq.platform.core.template_parts import Part, Purpose, slotted
lazy from hq.platform.core.drawn_tables import drawn

register = template.Library()


def _open_line(width: int, held: str, listed: list[tuple[str, str]]) -> str:
    """A row's open line: ``held`` first, then each listed entry's value
    under its label."""

    entries = [f"<div><dt>{escape(name)}</dt><dd>{value}</dd></div>" for name, value in listed]
    columns = f'<dl class="row-columns">{"".join(entries)}</dl>' if entries else ""
    return f'<tr class="row-detail" data-row-detail><td colspan="{width}">{held}{columns}</td></tr>'


# The open line a table whose rows hold cells back draws once, which
# tables.js clones for a row as it opens, an entry for each cell it holds back
# and a box for what the row's line already shows of one.
LINE_FRAME = f"<template data-open-line>{_open_line(1, '', [('', '<span data-row-shows></span>')])}</template>"


@register.simple_block_tag
def open_line(content: str) -> SafeString:
    """An open line holding one unlabeled entry (``OPEN_LINE``'s rules)."""

    return mark_safe(_open_line(1, "", [("", content)]))  # noqa: S308 - the body is rendered template output, escaped there


# The template contract reads a tag's declaration from what it wraps.
OPEN_LINE = register.tags["open_line"].__wrapped__ = Part(  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
    purpose=Purpose.RECORDS,
    name="open_line",
    rules="""
    The line a script adds under a row that comes to hold something once drawn (ask.js) is
    `{% open_line %}value{% endopen_line %}`. The script clones it and sets its label and width.
    """,
    about="The template a script copies to open an entry under a row.",
    # The frame an ask clones for the row it stands in, as `_ask.html` draws it.
    example=(
        '<template data-example>{% open_line %}<span class="row-below" data-label="Example">An example note.</span>'
        "{% endopen_line %}</template>"
    ),
)


def _server_sort(context: Any, ascending: str, descending: str) -> dict[str, str]:
    """A list's own sort for this column: the order its link asks for and which way it stands."""

    current = context["table"]["selected_sort"]
    descending = descending or f"-{ascending}"
    next_sort = descending if current == ascending else ascending
    return {
        "next": next_sort,
        "direction": "ascending" if current == ascending else "descending" if current == descending else "none",
        "next_direction": "descending" if next_sort == descending else "ascending",
    }


def _one_sort(*, label: str, sort: str, local_sort: object) -> None:
    if sort and local_sort:
        raise ValueError(f"Column {label!r} sorts on the server or on the page, not both.")


def table_heading(
    context: Any,
    label: Annotated[str, Describe("The column's name.")],
    kind: Annotated[str, Describe("What the column holds, one of `COLUMN_KINDS`; left out, its classes say.")] = "",
    *,
    css: Annotated[str, Describe("The column's classes.")] = "",
    drop: Annotated[int, Describe("The rank it leaves by when the table is too wide, 1 first.")] = 0,
    sort: Annotated[str, Describe("The field a server-sorted list orders this column by.")] = "",
    descending: Annotated[str, Describe("Its reverse, when that is not `-field`.")] = "",
    local_sort: Annotated[
        bool | None, Describe("Sorts the rows on the page; left out, it follows from what the column holds.")
    ] = None,
    hidden: Annotated[bool, Describe("The name for assistive technology only.")] = False,
    title: Annotated[str, Describe("Its `title`.")] = "",
    select_all: Annotated[bool, Describe("The tick-box that selects every row.")] = False,
) -> dict[str, Any]:
    """One column heading (its Part's rules)."""

    _one_sort(label=label, sort=sort, local_sort=local_sort)
    kind = "control" if select_all else column_kind(kind, css)
    if local_sort is None:
        local_sort = not sort and kind != "control" and not hidden and bool(label)
    check_drop(drop, css, label)
    classes = [css] if css else []
    classes += ["select-column"] if select_all else []
    return {
        "label": label,
        "kind": kind,
        "css": " ".join(classes),
        "drop": drop,
        "server_sort": _server_sort(context, sort, descending) if sort else None,
        "local_sort": local_sort,
        "hidden": hidden,
        "title": title,
        "select_all": select_all,
    }


@register.filter
def chart_table(chart: Any) -> DataTable:
    """``{% data_table chart|chart_table %}``: what a chart (``ui.ChartDrawing``)
    draws, as a table read in its own order: a row per period or date, headed
    by it, a column per series, each value as its tooltip writes it."""

    columns = (
        Field(chart.heading, kind="status"),
        *(Field(heading, kind="numeric") for heading in chart.table_headings),
    )
    rows = tuple(Row((Cell(row.label), *map(Cell, row.cells))) for row in chart.table_rows)
    return DataTable(chart.title, columns, rows, region={"chart": True})


def data_table(
    context: Any,
    table: Annotated[Any, Describe("A `DataTable`: its columns and its rows, or its groups of rows.")],
    *,
    empty: Annotated[str, Describe("With no rows, what is missing.")] = "",
) -> dict[str, Any]:
    """A table drawn whole from its declaration, so a page writes no heading
    or cell of its own."""

    if not isinstance(table, DataTable):
        raise TypeError(f"data_table draws a DataTable, and was handed {table!r}")
    return drawn(table, context, empty=empty)


TABLE_HEADING = Part(
    purpose=Purpose.RECORDS,
    name="",
    rules="""
    Every table sorts. A list its server sorts names each heading's sort (`Field(sort=)`). Any other
    sorts the rows on the page by the words a cell shows.

    - A cell whose value is not its words is sorted by that value: a moment, an amount and a figure say
      theirs already, and `Cell(sort=)` gives any other.
    - `DataTable(keeps_order=True)` keeps an order that means something, as a change's fields do.
    - `DataTable(selectable=True)` starts each row with a tick-box, keyed by `Row(key=)`. On a list the
      selection holds across searches, page turns and live reads.
    """,
    about="One column heading: its type, when it drops out on a narrow screen, and its sort control.",
    partial="partials/_table_heading.html",
    function=table_heading,
    refuses=(_one_sort,),
    example=tags.TABLE_HEADING,
)
ROW_GROUP = Part(
    purpose=Purpose.RECORDS,
    name="",
    rules="""
    Rows that belong to sections share one table, a `Group` for each with its label and count, never two
    tables kept aligned by hand.

    - A table's only group is headed only where its heading says more than its rows (`Group.says_more`).
    - `shares=` says once, beside the name, what holds for its rows alike.
    - `Group(folds=<id>)` folds the group away, its rows naming that id (`folded`). With no script they
      all show.
    """,
    about="The heading row of one group of a table's rows, first in its `tbody`: its name and how many rows.",
    partial="partials/_row_group.html",
    example=tags.ROW_GROUP,
)
ROW_ACTIONS = Part(
    purpose=Purpose.RECORDS,
    name="",
    rules="""
    What can be done to a row's record ends the row as `Row(actions=)`, under a heading of kind
    `control`. Each is a `PageAction` drawn compact, on the row's first line. They stand in the row at
    every width.

    - A label keeps one line, uncut.
    - `Row(put_away=)` is the reader's way to set the row aside, last of its controls and quiet.
    - `Row(mark=)` and `Row(order=)` are a reader's star and the pair that moves the row, a `RowMark`
      and a `RowOrder` (`application.pages`). They are never part of the cell that names the row.
    - A field a reader fills in (a select) is the row's value, so its column never leaves.
    """,
    about="The cell that ends a row with what can be done to its record, each a compact control.",
    partial="partials/_row_actions.html",
    example=tags.ROW_ACTIONS,
    states=tags.ROW_ACTIONS_STATES,
)
ROW_SELECT = Part(
    purpose=Purpose.RECORDS,
    name="",
    example=tags.ROW_SELECT,
    about="The cell that holds a row's tick-box, first in a row under the heading that selects every row.",
    partial="partials/_row_select.html",
)
DATA_TABLE = Part(
    purpose=Purpose.RECORDS,
    name="data_table",
    about="A table drawn whole from its declaration: its columns' headings and a row of cells for each record.",
    rules="""
    A table is a `DataTable` its view declares, never one a template writes. It fits its box at every
    width: columns leave as the box narrows, and what leaves shows on the row's open line. No page sizes
    a column, or a box inside a cell (`lint:css`).

    **Which columns stay.** The column that names the row, its state and its controls stay in a narrow
    box.

    - `Field(drop=N)` ranks a column to leave, 1 first. The region reads four ranks, and any past the
      fourth leave with it. A table that ranks none has its order derived. A ranked column holds no
      control, since the open line would draw it twice.
    - `key-col` marks a column every row must show, such as what a change sets. It never leaves. A table
      whose kept columns cannot stand at a phone's width declares too many.
    - A column of kind `status` with no rank is the row's own state. Give its secondary checks a rank.
    - A table takes at most `table_layout.TRACKS` columns, and refuses more.

    **What a cell says.** A closed row says three lines at most (`table_layout.LINES`), so a cell leads
    with what you need first. The browser's find does not reach the rest until the row opens.

    - The value of the column that names the row is its name, drawn bold. No table declares it.
    - Free text (a message, a record's words) is `Cell(role="data")`, and what a row means in words is
      `Cell(role="prose")`. A context line is a muted cell.
    - `Cell(fit=True, parts=...)` is a run of short parts, as many as the line holds and how many more
      there are.
    - A figure, a date, a pill or a control is never cut.

    | Class | Shows |
    | --- | --- |
    | `row-more` | once the row is open, as an identifier in a column of prose does |
    | `row-below` | a block, on the line beneath the open row |
    | `narrow-more` | in a narrow box, once the row is open |
    | `narrow-only` | in a narrow box alone, standing in for columns that left |
    | `wide-only` | never in a narrow box, for what a page of its own says |

    The row's one toggle opens all it holds back, so a cell never holds a `<details>`. A part that reads
    differently on the two lines asks `@container style(--cell: line)`, or `open`, and never names the
    table.

    **What the table takes.**

    - `packed=True` is for a few short values read beside their names, as a change's fields are.
    - `controls_per_row=True` draws each row's controls at the end of its line, for a table of one
      column with no headings.
    - `note` is what holds for every row, said once beneath them. A state every row says alike is said
      once above them, its column gone (`DataTable.shared`).
    - With no rows the region draws the empty state: `empty=` what is missing, `remedy=` (or
      `action_url=` and `action_label=`) what would fill it, and `filtered=` that its filter emptied it.
    - `pane=True` scrolls past a fixed height, as a ledger does, and `chart=True` is a chart's table. No
      other table scrolls.
    - A table whose rows open an editor (`Row(editor=)`) is a region of its page, so the editor saves
      and closes in place.
    - `data-marks` is a table of marks, a row for each thing and a column for each period.
      `data-line="flat"` draws the open line in one column with no panel, where it is the rest of what a
      row says and does.
    """,
    partial="partials/_data_table.html",
    function=data_table,
    example=tags.DATA_TABLE,
    states=tags.DATA_TABLE_STATES,
    # Its box, and a row that is open.
    classes=("is-expanded",),
)
slotted(DATA_TABLE, library=register)
ROW_TOGGLE = Part(
    purpose=Purpose.RECORDS,
    name="",
    about="The toggle that opens a row to all it holds, last in the cell that names it, in a table with no headings.",
    partial="partials/_row_toggle.html",
    example=tags.ROW_TOGGLE,
)
