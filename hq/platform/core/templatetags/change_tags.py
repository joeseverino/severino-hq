"""The change table: what a change moves, each value before and after it."""

from typing import Any

from django import template
from django.utils.text import slugify

from hq.platform.application.payload_words import ChangeRow
from hq.platform.application.tables import Cell, DataTable, Field, Group, Row
from hq.platform.core.part_examples import tags
from hq.platform.core.template_parts import Part, Purpose, slotted
lazy from hq.platform.application.approval_review import (
    ChangeGroup,
    ChangePreview,
    change_cell,
    change_words,
)

register = template.Library()


def _head(group: ChangeGroup, preview: ChangePreview) -> ChangeRow:
    """The one row of a record that changes: its name, and for one that comes
    or goes whole what it is (its summary) on the side it is on."""

    if not group.whole:
        return ChangeRow(label=group.label, before="", after="", change="changed")
    words = group.summary.after if group.summary is not None else change_words(group.whole, preview)
    added = group.whole == "added"
    return ChangeRow(label=group.label, before="" if added else words, after=words if added else "", change=group.whole)


def _side(row: ChangeRow, side: str, *, whole: bool) -> Cell:
    """One side of a value: redacted, its words, or nothing. A side is left
    blank where the record its row is under comes or goes ``whole``, which
    the record's own row says; a value cleared says it is empty, and one HQ
    has not read says so."""

    gone = "added" if side == "before" else "removed"
    if row.redacted and row.change != gone:
        return Cell("redacted", muted=True, role="data")
    if side == "before" and row.change in ("sent", "cleared") and not row.before:
        return Cell("Not read", muted=True, role="data")
    if side == "after" and row.change == "cleared":
        return Cell("Empty", muted=True, role="data")
    return Cell(getattr(row, side), row.url if side == "after" else "", role="data", blank=whole)


def _cells(
    row: ChangeRow, preview: ChangePreview, *, whole: bool, status: bool = True, **head: Any
) -> tuple[Cell, ...]:
    sides = (_side(row, "before", whole=whole),) if preview.compares else ()
    after = _side(row, "after", whole=whole)
    tail = (change_cell(row.change, preview) if status else Cell(blank=True),) if preview.compares else ()
    note = (Cell(row.note, muted=True),) if row.note else ()
    return (Cell(row.label, header=True, lines=note, **head), *sides, after, *tail)


def change_table(preview: ChangePreview) -> dict[str, Any]:
    """The table of ``preview``: what belongs to no record, then each record
    that changes, one row with its fields folded under it by the id its fold
    is named by. A record that comes or goes ``whole`` says its change on its
    own row alone. A record the change lets do more is marked for attention.
    The rows keep the change's own order."""

    rows, groups = preview.folded
    bodies = [Group("", tuple(Row(_cells(row, preview, whole=False)) for row in rows))] if rows else []
    for group in groups:
        if group.changed:
            folds = f"change-{slugify(preview.label)}-{slugify(group.label)}"
            head = _head(group, preview)
            # The record's row: blank on the side it is not on, for one that comes or goes whole.
            named = _cells(head, preview, whole=not group.whole, fold=bool(group.rows))
            fields = tuple(
                Row(_cells(row, preview, whole=bool(group.whole), status=not group.whole), folded=folds)
                for row in group.rows
            )
            # A record with no fields to fold is still the row its id names.
            row = Row(named, attention=group.widens, folds=folds if group.rows else "", id="" if group.rows else folds)
            bodies.append(Group("", (row, *fields)))
    sides = (
        (Field("Before", css="key-col"), Field("After", css="key-col"))
        if preview.compares
        else (Field("Value", css="key-col"),)
    )
    status = (Field("Status", kind="status", css="key-col"),) if preview.compares else ()
    columns = (Field("Field", kind="identifier"), *sides, *status)
    # Each label says what its one value is.
    headed = preview.compares
    table = DataTable(preview.label, columns, groups=tuple(bodies), keeps_order=True, packed=True, headed=headed)
    return {"preview": preview, "table": table if bodies else None}


CHANGE_TABLE = Part(
    purpose=Purpose.RECORDS,
    name="change_table",
    about="What a change moves, each value before and after it, from an `approval_review.ChangePreview`.",
    rules="""
    A change's before and after is `{% change_table preview %}`, in the section around it, its rows in
    the change's own order.

    - Status says each row's kind of change, or how it stands once its request is settled
      (`ChangePreview.stands`). `ChangeRow.note` says under its field what a row leaves out.
    - A redacted value is said only to have changed. A cleared value is Empty under After, and one HQ
      has not read is Not read under Before.
    - Many records of one kind (`approval_review.grouped`) name each field by its record ("Empty a cache
      › Access"). A record a held request's warning names is marked, so the page does not say the
      warning again.
    - `more_label` and `more_url` name the larger change its rows are part of.
    - An empty preview says why (`ChangePreview.nothing`), or draws nothing where its title says all of
      it.
    """,
    partial="partials/_change_table.html",
    function=change_table,
    example=tags.CHANGE_TABLE,
    states=tags.CHANGE_TABLE_STATES,
)
slotted(CHANGE_TABLE, library=register)
