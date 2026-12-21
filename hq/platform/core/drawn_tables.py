"""A declared table (``tables.DataTable``) as ``partials/_data_table.html``
draws it: each heading and cell's facts read off its declaration, laid out
by ``table_layout.lay_out``, and every mark it gives written where the
template draws the element it belongs to. No markup is read back."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe
from django.utils.text import get_text_list, slugify

from hq.platform.application.absence import Absent
from hq.platform.application.labels import Listed, dot_after
from hq.platform.application.line_breaks import breakable, code_spans
from hq.platform.application.linked import Linked
from hq.platform.application.page_parts import html_attributes
from hq.platform.application.table_layout import (
    GIST,
    SAYS_NOTHING,
    SHORT,
    CellFacts,
    Moved,
    RowFacts,
    TableFacts,
    lay_out,
)
from hq.platform.application.tables import Below, Cell, DataTable, Group, Piece, Row, column_kind
from hq.platform.core.held_values import format_html
from hq.platform.core.link_words import items_as_words
from hq.platform.core.template_parts import enclosed
from hq.platform.core.templatetags.frame_tags import muted
from hq.platform.core.templatetags.list_tags import KINDS, LINE_LEAD, LIST
from hq.platform.core.templatetags.table_tags import LINE_FRAME, data_attributes, table_heading
from hq.platform.core.templatetags.value_tags import (
    absence,
    cell_line,
    empty_value,
    entity,
    money,
    outside,
    readout,
    reads_as_code,
    when,
    when_text,
)
from hq.platform.core.templatetags.write_tags import row_editor

# The class a value that shows only part of the time is drawn in, which the
# open line reads (``table_layout.HELD``).
SHOWN = {"more": "row-more", "narrow": "narrow-only", "narrow-more": "narrow-more", "gist": GIST}
# The classes of a column its cells carry too: a moment keeps its line (tables.css).
_CELL_CLASSES = frozenset({"date-col"})
# What the row's line never measures of a value: one drawn only once it opens
# or in a narrow box, and a gist, wrapped in the room its line leaves.
_OFF_LINE = frozenset({"more", "narrow", "gist"})
# The characters a join before a value adds to its line: a no-break space
# and the dot, or a space.
_JOINS = {"dots": 2, "spaced": 1}


@dataclass(slots=True)
class DrawnCell:
    """One cell as the template draws it: its declaration, its start tag's
    attributes, the box its value is held in, the toggle drawn last in it
    (whether its row is drawn open), and whether its bold names the row."""

    cell: Cell
    facts: CellFacts
    # What the value is to the stylesheet beyond its column's kind (``Cell.role``).
    role: str = ""
    attributes: SafeString = field(default_factory=SafeString)
    box: str = ""
    toggle: bool | None = None
    named: bool = False
    # The row's editor as ``{% row_editor %}`` answers it.
    editor: dict[str, Any] | None = None
    # Saying nothing, it draws nothing, not the empty value's mark: a blank
    # cell, one in the foot beside a total, or one in a column of controls.
    quiet: bool = False
    # Each value on its lines is whole (`cell-part`), so the state they say
    # wraps only between them.
    whole_parts: bool = False
    # The cell whole: its start tag, its value in its box, and its toggle.
    drawn: SafeString = field(default_factory=SafeString)


@dataclass(slots=True)
class DrawnRow:
    row: Row
    facts: RowFacts
    cells: list[DrawnCell] = field(default_factory=list)
    attributes: SafeString = field(default_factory=SafeString)
    # Its open line: how many columns it spans, the editor it leads with, and
    # whether it lists the row's run evidence.
    detail: int = 0
    editor: dict[str, Any] | None = None
    # The blocks its cells keep for its open line, drawn: whole, then each under its label.
    blocks: list[SafeString] = field(default_factory=list)
    entries: list[tuple[str, SafeString]] = field(default_factory=list)
    # A cell for its tick-box and one for its actions, each with its marks;
    # or its actions at the end of its line (``DataTable.controls_per_row``), drawn.
    select: DrawnCell | None = None
    actions: DrawnCell | None = None
    in_line: bool = False
    presses: SafeString = field(default_factory=SafeString)


@dataclass(slots=True)
class DrawnGroup:
    """A group of rows, and how many columns its heading spans."""

    group: Group
    rows: list[DrawnRow]
    across: int


def drawn(table: DataTable, context: Any, *, empty: str = "") -> dict[str, Any]:
    """What ``_data_table.html`` draws of ``table``."""

    headings = _headings(table)
    width = len(headings)
    groups = [
        DrawnGroup(group, [_row(table, row, context, width) for row in group.rows], width) for group in table.bodies
    ]
    footer = _row(table, table.footer, context, width) if table.footer else None
    if footer:
        footer.facts.section = "tfoot"
    facts = [RowFacts("thead", cells=[facts for _, facts in headings])] if table.headed else []
    facts += [row.facts for group in groups for row in group.rows]
    facts += [footer.facts] if footer else []
    laid = lay_out(facts, sorts=table.sorted_by is None and not table.keeps_order and not table.region["chart"])
    # A row across the table stands in the gutter its names keep, holding no toggle.
    gutter = any("row-gutter" in facts.added for _, facts in headings)
    drawing = _Drawing(context)
    drawing.pieces = _pieces(table, drawing)
    for group in groups:
        for row in group.rows:
            if row.row.across and gutter:
                row.cells[0].facts.added.append("row-gutter")
            _mark(row, width, drawing, sorts=laid.sorts)
    if footer:
        _mark(footer, width, drawing, sorts=False)
    sorting = {"table": {"selected_sort": table.sorted_by or ""}}
    rows = any(group.rows for group in groups)
    return {
        "box": _box(table, groups) if rows else "",
        "empty": "" if rows else _empty(table, empty),
        "table": table,
        "headings": [_heading(sorting, column, facts, laid) for column, facts in headings] if table.headed else [],
        "groups": groups,
        "footer": footer,
        "marks": mark_safe("".join(laid.marks)) + data_attributes(table.data),  # noqa: S308 - the layout's own attributes
        "rows": rows,
        "shared": [(every, _value(cell, None, drawing, own=False)) for every, cell in table.shared],
        # The open line a table whose rows hold cells back draws once, which tables.js clones.
        "frame": mark_safe(LINE_FRAME) if laid.held else "",  # noqa: S308 - the table's own literal markup
    }


# The rows past which a table outgrows a card of facts beside it, where a
# row of cards stops sharing its height (`data-long`, layout.css): a page
# cannot compare two cards' heights, so the count stands for it.
LONG_ROWS = 9


def _box(table: DataTable, groups: list[DrawnGroup]) -> SafeString:
    """The attributes of the box a table fits past its classes (``data_table``'s rules).

    A box that scrolls is a stop for the keyboard, named so the stop says what
    it holds: a group and no landmark, since a landmark around it (its
    section, its card) already has its place in the page's outline. A table
    whose rows open an editor is a region of the page's own, found by its id
    in the page that answers it.
    """

    region = table.region
    edits = any(cell.editor for group in groups for row in group.rows for cell in row.row.cells)
    return format_html(
        "{}{}{}{}",
        format_html(' role="group" aria-label="{}" tabindex="0"', table.label)
        if region["pane"] or region["chart"]
        else "",
        mark_safe(" data-chart") if region["chart"] else "",
        mark_safe(" data-long") if sum(len(group.rows) for group in groups) >= LONG_ROWS else "",
        format_html(' id="table-{}" data-fragment=""', slugify(table.label)) if edits else "",
    )


def _empty(table: DataTable, empty: str) -> dict[str, Any]:
    """What a table with no rows says in their place: that its filter emptied
    it, or what is missing and what would fill it. What would fill it
    (``page.remedy`` reads the database) is asked only here."""

    region = table.region
    if region["filtered"]:
        return {"message": "Nothing matches.", "action_url": region["clear"], "action_label": "Clear filters"}
    remedy = region["remedy"]
    return {
        "message": empty or region["empty"] or f"{table.label}: none yet.",
        "remedy": remedy() if callable(remedy) else remedy,
        "action_url": region["action_url"],
        "action_label": region["action_label"],
    }


def _headings(table: DataTable) -> list[tuple[dict[str, Any], CellFacts]]:
    """Each heading as ``table_heading`` takes it, with its facts."""

    found: list[tuple[dict[str, Any], CellFacts]] = []
    if table.selectable:
        found.append(
            ({"label": "Select all rows", "select_all": True}, CellFacts(classes=("select-column",), kind="control"))
        )
    for column in table.columns:
        label = column.label or "Actions"
        found.append(
            (
                {
                    "label": label,
                    "kind": column.kind,
                    "css": column.css,
                    "sort": column.sort,
                    "hidden": column.hidden or not column.label,
                    "sorts": column.sorts,
                    "title": column.title,
                },
                CellFacts(
                    classes=tuple(column.css.split()),
                    kind=column_kind(column.kind, column.css),
                    drop=column.drop,
                    label=label,
                ),
            )
        )
    if table.has_actions:
        found.append(
            (
                {"label": "Actions", "css": "actions-col", "hidden": True, "kind": "control"},
                CellFacts(classes=("actions-col",), kind="control"),
            )
        )
    return found


def _heading(sorting: dict[str, Any], column: dict[str, Any], facts: CellFacts, laid: TableFacts) -> dict[str, Any]:
    """What ``_table_heading.html`` draws of a heading: its marks (the level
    it leaves at for its rank among them), and a sort on the page only where
    its rows can be put in order."""

    css = " ".join([*column.get("css", "").split(), *facts.added])
    sorts = laid.sorts and column.get("sorts", True)
    said = {name: value for name, value in column.items() if name != "sorts"}
    drawn = table_heading(sorting, **{**said, "css": css}, local_sort=None if sorts else False)
    return {**drawn, "marks": mark_safe("".join(facts.marks))}  # noqa: S308 - the layout's own attributes


def _row(table: DataTable, row: Row, context: Any, width: int) -> DrawnRow:
    footer = row is table.footer
    cells = [_cell(_name(cell) if at == 0 and not footer else cell, context) for at, cell in enumerate(row.cells)]
    for drawn_cell, column in zip(cells, table.columns, strict=False):
        drawn_cell.facts.classes = tuple(name for name in column.css.split() if name in _CELL_CLASSES)
        drawn_cell.quiet |= footer or column_kind(column.kind, column.css) == "control"
    if row.across and cells:
        cells[0].facts.colspan, cells[0].facts.spans = width, True
    drawn_row = DrawnRow(row, RowFacts("tbody", cells=[cell.facts for cell in cells]), cells)
    # A row of one cell across the table spans its tick-box's column and its actions' too.
    if row.across:
        return drawn_row
    if table.selectable:
        ticked = row.key is not None
        drawn_row.select = DrawnCell(
            Cell(), CellFacts(classes=("select-column",), says_nothing=not ticked, controls=ticked, fields=ticked)
        )
        drawn_row.facts.cells.insert(0, drawn_row.select.facts)
    if table.has_actions or (table.controls_per_row and row.controls):
        actions = DrawnCell(Cell(), _actions(row))
        # An ask shows its state's word alone in the row, so its open line
        # says its note whole, where ask.js keeps it (``_ask.html``): how its
        # work stands, or why its press is refused. Presses refused for one
        # reason say it once, under all their labels; a refused one follows no
        # work, so no script keeps its line. A row whose controls end its line
        # (the queue) leaves the reason to the press's panel alone, so a
        # refusal opens no fold of its own.
        asks = [ask for ask in (*row.asks, *(action.asked for action in row.actions if action.asked)) if ask.said]
        refused: dict[str, list[str]] = {}
        for ask in asks:
            if ask.refusal and not table.controls_per_row:
                refused.setdefault(ask.refusal, []).append(ask.label)
        actions.facts.moved += [
            *(
                Moved("below", ask.label, Below(ask.label, (Cell(ask.said, data={"ask-why": ask.url}),)))
                for ask in asks
                if not ask.refusal
            ),
            *(
                Moved("below", label, Below(label, (Cell(reason, reason.href if isinstance(reason, Linked) else ""),)))
                for label, reason in ((get_text_list(labels, "and"), reason) for reason, labels in refused.items())
            ),
        ]
        # A change its connection cannot make says why there too, its needs
        # in the row (``_write_gap.html``).
        if row.gap:
            actions.facts.moved.append(Moved("below", row.gap.needs, Below(row.gap.needs, (Cell(row.gap.reason),))))
        # In line, what its controls say beneath the row is its line's cell's to hold.
        if table.controls_per_row:
            drawn_row.in_line = True
            cells[0].facts.moved += actions.facts.moved
        else:
            drawn_row.actions = actions
            drawn_row.facts.cells.append(actions.facts)
    if row.evidence and drawn_row.facts.cells:
        drawn_row.facts.cells[-1].moved.append(Moved("below", "evidence", row.evidence))
    drawn_row.editor = next((cell.editor for cell in cells if cell.editor and cell.editor["open"]), None)
    return drawn_row


def _name(cell: Cell) -> Cell:
    """The cell of the column that names each row (the grid's `name` track)
    as the row's name, where its value is words or a link to its record's
    page: so every table names its rows alike, and no table declares it. A
    row's label, an identifier drawn as code, a sentence, a muted note, a
    moment, an amount or a state names nothing."""

    plain = not (cell.header or cell.readout or cell.muted or cell.quoted or cell.role == "prose")
    return replace(cell, name=True) if plain and (cell.text or cell.link) else cell


def _actions(row: Row) -> CellFacts:
    return CellFacts(
        classes=("row-actions",), says_nothing=not row.controls, controls=row.controls, presses=row.controls
    )


def _mark(row: DrawnRow, width: int, drawing: _Drawing, *, sorts: bool) -> None:
    """Write the marks the layout gave the row and its cells, and draw their
    values: in a table that sorts on the page, each cell's with what it sorts by."""

    for cell in (row.select, *row.cells, row.actions):
        if cell is None:
            continue
        if row.row.across:
            cell.facts.marks.insert(0, f' colspan="{width}"')
        # The tick-box's and the actions' partials write their own class.
        own = "select-column" if cell is row.select else "row-actions" if cell is row.actions else ""
        cell.attributes = _attributes(cell.facts, cell.role, own, cell.cell.sort_value if sorts else "")
        cell.box, cell.toggle, cell.named = cell.facts.box, cell.facts.toggle, cell.facts.named
        cell.whole_parts = cell.box == "cell-state" and any(each.parts for each in (cell.cell, *cell.cell.lines))
    if row.in_line:
        row.presses = _presses(row.row, drawing)
    for at, cell in enumerate(row.cells):
        cell.drawn = _whole(cell, drawing, row.presses if at == 0 else SafeString())
    attributes = [*row.facts.marks]
    if row.row.id:
        attributes.append(format_html(' id="{}"', row.row.id))
    # Each name is held to an attribute's (``Row``), so it is written as it is.
    attributes.append(data_attributes(row.row.data))
    if row.row.folds:
        attributes.append(format_html(' id="{}" data-folds', row.row.folds))
    if row.row.folded:
        attributes.append(format_html(' data-folded="{}"', row.row.folded))
    if row.row.emphasized:
        attributes.append(" data-emphasized")
    if row.row.attention:
        attributes.append(" data-attention")
    if classes := [*(["tone-attention"] if row.row.attention else []), *row.facts.added]:
        attributes.insert(0, format_html(' class="{}"', " ".join(classes)))
    row.attributes = mark_safe("".join(attributes))  # noqa: S308 - each piece escaped above or the layout's own
    if row.facts.detail:
        row.detail, blocks, entries = row.facts.detail
        row.blocks = [
            _block(moved.content.lines, None, drawing) for moved in blocks if isinstance(moved.content, Below)
        ]
        row.entries = [
            (moved.content.label, _block(moved.content.lines, None, drawing))
            for moved in entries
            if isinstance(moved.content, Below)
        ]


def _attributes(facts: CellFacts, role: str, own: str = "", sort: str = "") -> SafeString:
    classes = " ".join(name for name in (*facts.classes, *facts.added) if name != own)
    return mark_safe(  # noqa: S308 - each value escaped, the rest the layout's own attributes
        (' scope="row"' if facts.row_header else "")
        + (f' class="{escape(classes)}"' if classes else "")
        + (f' data-cell="{escape(role)}"' if role else "")
        + (f' data-sort="{escape(sort)}"' if sort else "")
        + "".join(facts.marks)
    )


def _cell(cell: Cell, context: Any) -> DrawnCell:
    """A cell's facts, read off its declaration."""

    editor = None
    if cell.editor is not None:
        asked = cell.editor
        editor = row_editor(
            context, asked.form, asked.key, label=asked.label, action=asked.action, verb=asked.verb, **asked.initial
        )
    # A run's parts past its lead ask its column for nothing, and it wraps
    # between its parts, so its line is its longest part (``_line_run``).
    runs = cell.fit and len(cell.parts) > LINE_LEAD
    if cell.fit:
        lead = tuple(cell.parts)[:LINE_LEAD]
        on_line = _length(cell) + max((_length(part) + 1 for part in lead if part.shows not in _OFF_LINE), default=0)
    else:
        on_line = _line_length(cell)
    line = on_line + (len(str(cell.count)) if cell.count is not None else 0) + cell.fold
    lines = [_line_length(each) for each in cell.lines if each.shows not in _OFF_LINE]
    fields = cell.field is not None or bool(cell.piece and cell.piece.field)
    tops = [bool(cell.status and cell.status.pill)] + [False] * (
        (bool(cell.parts) if cell.fit else len(cell.parts)) + bool(cell.lines) + (cell.count is not None) + cell.fold
    )
    facts = CellFacts(
        says_nothing=cell.says_nothing,
        longest=max([line, *lines]),
        controls=bool(cell.url or (cell.link and cell.link.url) or cell.fold or fields or editor),
        fields=fields,
        moved=[Moved("editor", None, editor)]
        if editor and editor["open"]
        # A block with no lines would open a line that draws nothing.
        else [] + [Moved("below", block.label or None, block) for block in cell.below if block.lines],
        holds={
            SHOWN[part.shows]
            for part in (cell, *cell.parts, *cell.lines)
            if part.shows in ("more", "narrow-more", "gist")
        }
        | ({"line-rest"} if runs else set())
        | ({SHOWN["more"]} if any(part.piece and part.piece.more for part in (cell, *cell.parts)) else set()),
        names=int(cell.name),
        record=cell.name and bool(cell.url or cell.link),
        chip=any(
            part.readout
            and not part.link
            and len(str(part.text)) > SHORT
            and reads_as_code(part.text if isinstance(part.text, str) else str(part.text))
            for part in (cell, *cell.parts, *cell.lines)
        ),
        row_header=cell.header,
        parted=any(part.role for part in (*cell.parts, *cell.lines)),
        folds=cell.fold,
        tops=tops,
        said=[not cell.says_nothing] + [True] * (len(tops) - 1),
    )
    # A role whose words are one link is that link's, which no rule for a link among words reaches.
    role = "" if _linked(cell) else cell.role
    return DrawnCell(cell, facts, role=role, editor=editor, quiet=cell.blank)


def _linked(value: Cell) -> bool:
    """Whether a value's words are one plain link of HQ's."""

    return bool(value.url) and not (value.link or value.external or value.cut or value.name)


def _line_length(value: Cell) -> int:
    """The characters a value and its run show on its line, each part with the join before it."""

    on_line = (_JOINS[join] + _length(part) for join, part in value.parts.joined() if part.shows not in _OFF_LINE)
    return _length(value) + sum(on_line)


def _bare(value: Cell) -> bool:
    """Whether a value has no words of its own, so its run is its line."""

    words = value.text or value.quoted or value.url or value.link or value.status or value.piece or value.fold
    return not words and value.moment is None and value.amount is None and value.count is None


def _length(cell: Cell) -> int:
    """The characters a value shows on its line, spaces collapsed."""

    if cell.status is not None:
        words = cell.status.words
    elif cell.piece is not None:
        words = cell.piece.words
    elif cell.moment is not None:
        words = when_text(cell.moment, cell.form if cell.form != "mark" else "")
    elif cell.amount is not None:
        words = str(money(cell.amount))
    else:
        words = (cell.link.label if cell.link else str(cell.text) or cell.quoted) + cell.after
    return 0 if SAYS_NOTHING.fullmatch(words) else len(" ".join(words.split()))


def _pieces(table: DataTable, drawing: _Drawing) -> dict[Piece, SafeString]:
    """Each piece a cell of the table draws, drawn by its part's partial as an
    include draws it, never through the page's context processors again. The
    space a partial's file keeps around its markup is cut: a value starts and
    ends at its words, so none stands after the dot that opens a run's part."""

    rows = [row for group in table.bodies for row in group.rows] + ([table.footer] if table.footer else [])
    pieces = {value.piece for row in rows for cell in row.cells for value in _values(cell) if value.piece is not None}
    drawn = {piece: drawing.included(piece.partial, **piece.context) for piece in pieces}
    return {piece: mark_safe(markup.strip()) for piece, markup in drawn.items()}  # noqa: S308 - escaped by its own template


def _values(cell: Cell) -> tuple[Cell, ...]:
    """The cell, and each value it holds on its line, beneath it and below it."""

    lines = (*cell.lines, *(line for block in cell.below for line in block.lines))
    return (cell, *cell.parts, *lines, *(part for each in (*cell.parts, *lines) for part in each.parts))


@dataclass(slots=True)
class _Drawing:
    """What a cell's markup reads beyond its declaration: the page being
    drawn, which an entity's link to itself reads and a partial is drawn in,
    each piece the table draws, and a row's toggle, drawn once each way."""

    context: Any
    pieces: Mapping[Piece, SafeString] = field(default_factory=dict)
    toggles: dict[bool, SafeString] = field(default_factory=dict)

    def included(self, name: str, **values: Any) -> SafeString:
        """A partial as ``{% include name with ... only %}`` draws it here."""

        return self.context.template.engine.get_template(name).render(self.context.new(values))

    def toggle(self, shown: bool) -> SafeString:
        if shown not in self.toggles:
            self.toggles[shown] = self.included("partials/_row_toggle.html", open=shown)
        return self.toggles[shown]


def _safe(*drawn: str) -> SafeString:
    return mark_safe("".join(drawn))  # noqa: S308 - each piece escaped by what drew it, the rest literal markup


def _presses(row: Row, drawing: _Drawing) -> SafeString:
    """A row's controls as its line ends with them (``_row_actions.html``)."""

    said = {"actions": row.actions, "mark": row.mark, "order": row.order, "gap": row.gap}
    return drawing.included("partials/_row_actions.html#presses", **said, put_away=row.put_away, asks=row.asks)


def _whole(cell: DrawnCell, drawing: _Drawing, presses: SafeString) -> SafeString:
    """A cell whole: its fold's toggle, then its field, its row's way into
    its editor beneath any lines it holds, or its value, held in its box, and
    its row's toggle last. A row's ``presses`` end its line."""

    value, editor = cell.cell, cell.editor
    if value.field:
        inside = drawing.included("partials/_row_field.html", field=value.field)
    elif editor:
        said = {name: editor[name] for name in ("open", "slug", "label", "open_url", "close_url")}
        inside = drawing.included("partials/_row_editor.html#way_in", **said)
        if value.lines:
            inside = _safe(_block(value.lines, cell, drawing), inside)
    else:
        inside = _content(cell, drawing, presses)
    if cell.box == "cell-state":
        inside = _safe("<div>", inside, "</div>")
    if cell.box:
        inside = _safe('<div class="', cell.box, '">', inside, "</div>")
    # A fold's toggle is the cell's own child, outside the value's box, so it
    # stands in the gutter where the row's toggle does (tables.css) and the
    # value's words start where every row's do.
    if value.fold:
        inside = _safe(drawing.included("partials/_row_fold.html", label=value.text), inside)
    toggle = drawing.toggle(cell.toggle) if cell.toggle is not None else ""
    tag = "th" if value.header else "td"
    return _safe("<", tag, cell.attributes, ">", inside, toggle, "</", tag, ">")


def _line_run(drawn: list[SafeString]) -> str:
    """A fitted cell's parts, each drawn already, as a dotted run: the first
    few on the row's line, the rest only on its open line (table_layout.HELD)."""

    if not drawn:
        return ""
    css, parts, tail = KINDS["dots"].css, drawn[:LINE_LEAD], drawn[LINE_LEAD:]
    rest = '<li class="line-rest"><ul class="{} line-run">{}</ul></li>'
    more = format_html(rest, css, items_as_words(_safe(*tail))) if tail else ""
    return format_html('<ul class="{} line-list">{}{}</ul>', css, items_as_words(_safe(*parts)), more)


def _content(cell: DrawnCell, drawing: _Drawing, presses: SafeString) -> SafeString:
    """A cell's value, then what follows it on its line, after a space or its
    dot, and its lines beneath; or, a row's title, its line whole (`_line`)."""

    value = cell.cell
    if value.lead or presses or any(part.shows == "gist" for part in value.parts):
        return _line(cell, drawing, presses)
    drawn = [_value(value, cell, drawing, beside=() if value.fit else tuple(value.parts))]
    if value.fit:
        parts = [_safe("<li>", _value(part, cell, drawing, own=False), "</li>") for part in value.parts]
        drawn.append(_line_run(parts))
    else:
        drawn = [_joined(value, drawn[0], value.parts, cell, drawing)]
    if value.lines:
        drawn.append(_block(value.lines, cell, drawing))
    return _safe(*drawn)


def _line(cell: DrawnCell, drawing: _Drawing, presses: SafeString) -> SafeString:
    """A row's line: its title and what takes no room beside it (a mark only a
    screen reader is told, a closed panel), then one box (`row-rest`) of the
    rest of what the row says (`row-said`) and, ending it, its presses, so no
    word of the row is drawn after a press."""

    value = cell.cell
    beside, rest = [_value(value, cell, drawing, beside=tuple(value.parts))], []
    for part in value.parts:
        unseen = part.says_nothing or (part.status and "visually-hidden" in part.status.options.get("css", ""))
        (beside if unseen else rest).append(_value(part, cell, drawing, own=False))
    if rest:
        rest = [_safe('<div class="row-said">', " ".join(rest), "</div>")]
    if presses:
        rest.append(_safe('<span class="row-actions">', presses, "</span>"))
    if rest:
        beside.append(_safe('<div class="row-rest">', " ".join(rest), "</div>"))
    return _safe('<div class="row-line">', " ".join(beside), "</div>")


def _block(lines: tuple[Cell, ...], cell: DrawnCell | None, drawing: _Drawing) -> SafeString:
    """Lines read down, each one value and its parts, a muted one muted whole;
    a ``fit`` line is a dots list of its own, each part an item."""

    blocks: list[SafeString] = []
    items = []
    for line in lines:
        if line.says_nothing:
            continue
        if line.fit:
            if items:
                blocks.append(enclosed(LIST, _safe(*items)))
                items = []
            run = _safe(*(_safe("<li>", _value(part, cell, drawing, own=False), "</li>") for part in line.parts))
            blocks.append(enclosed(LIST, run, kind="dots", muted=line.muted))
            continue
        shown = f' class="{SHOWN[line.shows]}"' if line.shows else ""
        hushed = line.muted and not _lone_link(line, tuple(line.parts))
        drawn = _value(line, cell, drawing, own=False, whole=True, hushed=hushed)
        drawn = _joined(line, drawn, line.parts, cell, drawing, hushed=hushed)
        items.append(_safe("<li", shown, data_attributes(line.data), ">", muted(drawn) if hushed else drawn, "</li>"))
    if items or not blocks:
        blocks.append(enclosed(LIST, _safe(*items)))
    return _safe(*blocks)


def _joined(
    first: Cell,
    drawn: SafeString,
    parts: Listed[Cell],
    cell: DrawnCell | None,
    drawing: _Drawing,
    *,
    hushed: bool = False,
) -> SafeString:
    """A value, then each part of its run after it on its line, as the run
    joins it: after a space, or after a dot, which is drawn inside the box
    before it and shows as the part does. A value with no words of its own
    leaves its run alone on the line. A value of one word ("on") leads the
    part after it, held to it as ``entity``'s ``lead`` is (`led`), so it
    never ends a line alone."""

    pieces = [] if parts and _bare(first) else [drawn]
    before = first
    for join, part in parts.joined():
        beside = (first, *(each for each in parts if each is not part))
        value = _value(part, cell, drawing, own=False, hushed=hushed, beside=beside)
        if not pieces:
            pieces.append(value)
        elif join == "dots":
            shown = SHOWN[part.shows] if part.shows and part.shows != "gist" else ""
            pieces[-1] = dot_after(pieces[-1], shown)
            pieces.append(value)
        elif _leads(before):
            pieces[-1] = _safe('<span class="led">', pieces[-1], " <span>", value, "</span></span>")
        else:
            pieces += [SafeString(" "), value]
        before = part
    return _safe(*pieces)


def _leads(value: Cell) -> bool:
    """Whether a value is one plain word, which leads what follows it."""

    plain = not (value.url or value.link or value.status or value.piece or value.name)
    return plain and str(value.text).isalpha() and value.moment is None and value.amount is None


def _lone_link(value: Cell, beside: tuple[Cell, ...]) -> bool:
    """Whether a value is a link of its own words with no words beside it
    on its line, every value there a link or a state. A muted voice is words
    to the stylesheet, which underlines a link among them (base.css), and a
    link keeps its own color inside it, so a lone link is drawn without it."""

    plain = value.url and not (value.link or value.external or value.cut or value.name or value.role)
    return bool(plain) and all((each.url or each.link or each.status) and not each.after for each in beside)


def _value(
    value: Cell,
    cell: DrawnCell | None,
    drawing: _Drawing,
    *,
    own: bool = True,
    whole: bool = False,
    hushed: bool = False,
    beside: tuple[Cell, ...] = (),
) -> SafeString:
    """One value as its declaration says it: around its words, from the
    inside out, its kind's markup, its bold or link, what a reader hears, its
    tip or muted voice, its box, its span when it shows only part
    of the time, its count, and its hooks. ``own`` is the cell's own value,
    whose bold names its row; ``whole`` a line, whose own box is its item;
    ``hushed`` a value on a line muted whole; ``beside`` the values on its
    line with it."""

    drawn = _named(value, cell, drawing, own=own)
    gist = value.shows == "gist"
    if value.aloud:
        drawn = format_html(
            '<span aria-hidden="true">{}</span><span class="visually-hidden">{}</span>', drawn, value.aloud
        )
    if gist:
        # A gist is the quiet words after its row's title, a run of its own, its hooks on it,
        # cut to its line by its own box, the run a box inside it the line can hide.
        drawn = _joined(value, drawn, value.parts, cell, drawing, hushed=True)
        if value.cut:
            drawn = _safe("<span>", drawn, "</span>")
        hooks = {f"data_{name.replace('-', '_')}": said or True for name, said in value.data.items()}
        drawn = muted(drawn, css=SHOWN["gist"], tip=value.tip, title=value.title, **hooks)
    elif value.muted and not hushed and not _lone_link(value, beside):
        drawn = muted(drawn, tip=value.tip, title=value.title)
    elif value.tip or value.title:
        tipped = html_attributes({"title": value.title, "tabindex": "0" if value.tip else None, "data-tip": value.tip})
        drawn = _safe("<span", tipped, ">", drawn, "</span>")
    if cell is not None and cell.whole_parts:
        drawn = _safe('<span class="cell-part">', drawn, "</span>")
    if value.shows and not (whole or gist):
        drawn = _safe('<span class="', SHOWN[value.shows], '">', drawn, "</span>")
    if value.count is not None:
        drawn = _safe(drawn, ' <span class="count">', breakable(value.count), "</span>")
    if value.data and not (whole or gist or (value.role and _linked(value))):
        drawn = _safe("<span", data_attributes(value.data), ">", drawn, "</span>")
    return drawn


def _named(value: Cell, cell: DrawnCell | None, drawing: _Drawing, *, own: bool) -> SafeString:
    """A value in bold where it is a name, a link round the bold of a name
    that only links, and in a span its role marks where it is one of a cell's parts."""

    names = ' data-cell="name"' if own and cell is not None and cell.named else ""
    if value.name and value.url and not (value.link or value.external or value.cut):
        opened = _safe(format_html('<a href="{}"', value.url), data_attributes(value.data), ">")
        return _safe(opened, "<strong", names, ">", _text(value), "</strong></a>")
    if value.name:
        return _safe("<strong", names, ">", _words(value, cell, drawing), "</strong>")
    if value.role and _linked(value):
        opened = format_html('<a data-cell="{}" href="{}"', value.role, value.url)
        return _safe(opened, data_attributes(value.data), ">", _text(value), "</a>")
    if value.role and not own:
        return _safe(format_html('<span data-cell="{}">', value.role), _words(value, cell, drawing), "</span>")
    return _words(value, cell, drawing)


def _words(value: Cell, cell: DrawnCell | None, drawing: _Drawing) -> SafeString:
    """A value's words as what it is draws them: a state, a piece, an entity,
    a link, a cut line, a moment, an amount, text, or the empty value's mark."""

    context = drawing.context
    if isinstance(value.text, Absent):
        return absence(value.text)
    if value.status is not None:
        return breakable(value.status)
    if value.piece is not None:
        return drawing.pieces.get(value.piece, SafeString())
    if value.link:
        return entity(context, value.link, code=value.readout)
    if value.url and value.external:
        return entity(context, outside(value.url), label=value.text)
    if value.cut and value.shows != "gist":
        return cell_line(value.text, value.url)
    if value.url:
        return _safe(format_html('<a href="{}">', value.url), _text(value), "</a>")
    if value.moment is not None:
        return when(value.moment, value.form)
    if value.amount is not None:
        return breakable(money(value.amount))
    if value.text or value.quoted:
        return _text(value)
    if cell is not None and cell.cell.says_nothing and not cell.quiet:
        return empty_value()
    return SafeString()


def _text(value: Cell) -> SafeString:
    said = code_spans(value.quoted) if value.quoted else readout(value.text) if value.readout else breakable(value.text)
    return _safe(said, breakable(value.after))
