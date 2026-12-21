"""The change table: what a change moves, each value before and after it."""

from typing import Annotated, Any

from django import template
from django.utils.safestring import SafeString
from django.utils.text import slugify

from hq.platform.application.describe import Describe
from hq.platform.application.payload_words import ChangeRow
from hq.platform.application.status_pill import status_pill
from hq.platform.application.tables import Cell, DataTable, Group, Row, TableColumn
from hq.platform.application.tone import Phrase
from hq.platform.core.part_examples import tags
from hq.platform.core.template_parts import Part, Purpose, slotted
lazy from hq.platform.application.approval_review import (
    CHANGE_KINDS,
    ChangeGroup,
    ChangePreview,
    change_cell,
    change_words,
)

register = template.Library()


def change_status(
    kind: Annotated[str, Describe("A row's kind of change (`ChangeRow.change`): added, changed or removed.")],
    preview: Annotated[Any, Describe("The `ChangePreview` the row is of, which says whether it was made.")] = None,
) -> SafeString:
    """A row's kind of change as the status its Status column says (its Part's about)."""

    return (
        status_pill(Phrase(change_words(kind, preview), CHANGE_KINDS[kind].tone))
        if kind in CHANGE_KINDS
        else SafeString("")
    )


slotted(
    Part(
        purpose=Purpose.VALUES,
        name="change_status",
        about=(
            "A row's kind of change as the status its Status column says, each kind in its own tone: what it "
            "did once made, else what approving it would do."
        ),
        function=change_status,
        example='{% change_status "added" %} {% change_status "changed" %} {% change_status "removed" %}',
    ),
    library=register,
)


def _head(group: ChangeGroup, preview: ChangePreview) -> ChangeRow:
    """The one row of a record that changes: its name, and for one that comes
    or goes whole what it is (its summary) on the side it is on."""

    if not group.whole:
        return ChangeRow(label=group.label, before="", after="", change="changed")
    words = group.summary.after if group.summary is not None else change_words(group.whole, preview)
    added = group.whole == "added"
    return ChangeRow(label=group.label, before="" if added else words, after=words if added else "", change=group.whole)


def _status(kind: str, preview: ChangePreview) -> Cell:
    """A row's kind of change under Status, nothing for a kind it has none of."""

    return change_cell(kind, preview) if kind in CHANGE_KINDS else Cell(blank=True)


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
    tail = (_status(row.change, preview) if status else Cell(blank=True),) if preview.compares else ()
    note = (Cell(row.note, muted=True),) if row.note else ()
    return (Cell(row.label, header=True, name=True, lines=note, **head), *sides, after, *tail)


def change_table(
    preview: ChangePreview,
    section: Annotated[
        bool, Describe("False draws the rows alone as part of the section around them, with no head of their own.")
    ] = True,
) -> dict[str, Any]:
    """The table of ``preview``: what belongs to no record, then each record
    that changes, one row with its fields folded under it by the id its fold
    is named by. A record that comes or goes ``whole`` says its change on its
    own row alone. A record the change lets do more is marked for attention.
    The rows keep the change's own order."""

    bodies = [Group("", tuple(Row(_cells(row, preview, whole=False)) for row in preview.rows))] if preview.rows else []
    for group in preview.groups:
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
        (TableColumn("Before", css="key-col"), TableColumn("After", css="key-col"))
        if preview.compares
        else (TableColumn("Value", css="key-col"),)
    )
    status = (TableColumn("Status", kind="status", css="key-col"),) if preview.compares else ()
    columns = (TableColumn("Field", kind="identifier"), *sides, *status)
    table = DataTable(preview.label, columns, groups=tuple(bodies), keeps_order=True, packed=True)
    return {"preview": preview, "table": table if bodies else None, "section": section}


slotted(
    Part(
        purpose=Purpose.RECORDS,
        name="change_table",
        about="What a change moves, each value before and after it, from an `approval_review.ChangePreview`.",
        rules="""
        A change's before and after is `{% change_table preview %}`: a section named by its label. Each
        value that moves stands under Field, Before and After, how each row stands under Status (its
        kind of change, or once its request is settled how that stands, `ChangePreview.stands`), or
        under Field and Value where nothing stood before. Each column is as wide as its values, so a
        value is read beside its field (`DataTable.packed`), and the value replaced is in view at every
        width: a column where it fits, a line above After on a phone. A redacted value is said only to have changed, and a document
        that would not parse is shown as its line diff. A comparison of many records of one kind (the
        adopted playbooks, from `approval_review.grouped`) names each field a record moves by the
        record and the field ("Empty a cache › Access"), says a record that comes or goes whole on one
        row (its name and its summary, its fields folded under it), and names the ones that stay on one
        line under the table. A record a held request's warning names has its rows marked for attention
        (`data-attention` on the `tr`), and the card does not say the warning again. The rows keep the
        change's own order. A preview whose rows are part of a larger change (an app update's pins, its files on GitHub) names
        the whole as `more_label` and `more_url`, the section's quiet link. An empty preview says why it is empty (`ChangePreview.nothing`), or
        draws nothing where its title says all of it. What a row leaves out for its reader is
        said under its field (`ChangeRow.note`). A value cleared is Empty under After, and one HQ has
        not read is Not read under Before.
        Drawn with `section=False`, its rows stand in the section around them with no head of their own,
        its more link in its foot. An approval card and an audit event draw it
        (*Gate:* the `change-table` shape of `hand_drawn.SHAPES`).
        """,
        partial="partials/_change_table.html",
        function=change_table,
        example=tags.CHANGE_TABLE,
        states=tags.CHANGE_TABLE_STATES,
    ),
    library=register,
)
