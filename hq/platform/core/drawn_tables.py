"""A declared table (``tables.DataTable``) as ``partials/_data_table.html``
draws it: each heading and cell's facts read off its declaration, laid out
by ``table_layout.lay_out``, and every mark it gives written where the
template draws the element it belongs to. No markup is read back."""

from dataclasses import dataclass, field, replace
from typing import Any, Literal

from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe
from django.utils.text import get_text_list, slugify

from hq.platform.application.column_kinds import column_kind
from hq.platform.application.pieces import Partial
from hq.platform.application.printable import format_html
from hq.platform.application.table_layout import (
    LINES,
    SAYS_NOTHING,
    SHORT,
    CellFacts,
    Moved,
    RowFacts,
    TableFacts,
    lay_out,
)
from hq.platform.application.tables import Below, Cell, DataTable, Group, Row
from hq.platform.application.ui import cut_after, measured
from hq.platform.core.drawn_values import (
    SHOWN,
    Drawing,
    as_read,
    bare,
    block,
    fitted,
    joined,
    linked,
    safe,
    value_html,
    values,
    voice,
    words_html,
)
from hq.platform.core.templatetags.list_tags import KINDS
from hq.platform.core.templatetags.table_tags import LINE_FRAME, table_heading
from hq.platform.core.templatetags.value_tags import (
    data_attributes,
    money,
    when_text,
)
from hq.platform.core.templatetags.write_tags import row_editor
lazy from hq.platform.application.run_pages import pieces

# The classes of a column its cells carry too: a moment keeps its line (tables.css).
_CELL_CLASSES = frozenset({"date-col"})
# What a closed row never shows of a value, in a wide box and in a narrow one.
_OFF_LINE = frozenset({"more", "narrow"})
_OFF_NARROW = frozenset({"more", "narrow-more"})
# The characters a join before a value adds to its line: a no-break space
# and the dot, or a space.
_JOINS = {"dots": 2, "spaced": 1}
# Where a cell's words go in the line drawn once for every plain row of a shape: a
# private character, which no engine or pattern reads as a word, a seam or code.
_SLOT = "\ue000"


@dataclass(slots=True)
class DrawnCell:
    """One cell as the template draws it: its declaration, its start tag's
    attributes, the toggle drawn last in it (whether its row is drawn open),
    and whether its bold names the row."""

    cell: Cell
    facts: CellFacts
    # What the value is to the stylesheet beyond its column's kind (``Cell.role``).
    role: str = ""
    attributes: SafeString = field(default_factory=SafeString)
    toggle: bool | None = None
    named: bool = False
    # Saying nothing, it draws nothing, not the empty value's mark: a blank
    # cell, one in the foot beside a total, or one in a column of controls.
    quiet: bool = False
    # The cell whole: its start tag, its value in its box, and its toggle.
    drawn: SafeString = field(default_factory=SafeString)


@dataclass(slots=True)
class DrawnRow:
    row: Row
    facts: RowFacts
    cells: list[DrawnCell] = field(default_factory=list)
    attributes: SafeString = field(default_factory=SafeString)
    # Its editor as ``{% row_editor %}`` answers it, and the press that opens it.
    way_in: dict[str, Any] | None = None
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
    # A row of a table with no headings that ends in no press, which may be one place to go.
    short: bool = False
    presses: SafeString = field(default_factory=SafeString)
    # What it shares with the rows alike, a plain one's.
    alike: Alike | None = None
    # Its line whole, where it holds no tick-box, actions or open line.
    drawn: SafeString | None = None

    @property
    def named(self) -> str:
        """The words that name the row, which name its tick-box."""

        return _words(self.row.cells[0])


@dataclass(slots=True)
class Alike:
    """What the plain rows of one shape share (``_shape``): their facts, laid
    out once, and their line, drawn once with a slot for each cell's words."""

    row: DrawnRow
    # Each cell with words of its own, by its place, and whether they name the row.
    slots: list[tuple[int, bool]]
    pieces: list[str] = field(default_factory=list)
    # Whether its line writes what each figure sorts by, ahead of its words.
    sorts: bool = False

    def filled(self, row: Row) -> SafeString:
        said = []
        for at, names in self.slots:
            cell = row.cells[at]
            if self.sorts and (sort := cell.sort_value):
                said.append(escape(sort))
            said.append(words_html(cell.text, names=names))
        return safe(self.pieces[0], *(piece for pair in zip(said, self.pieces[1:], strict=True) for piece in pair))


@dataclass(slots=True)
class DrawnGroup:
    """A group of rows, and how many columns its heading spans."""

    group: Group
    rows: list[DrawnRow]
    across: int
    # What its rows share, drawn.
    shares: SafeString = field(default_factory=SafeString)


def drawn(table: DataTable, context: Any, *, empty: str = "") -> dict[str, Any]:
    """What ``_data_table.html`` draws of ``table``."""

    headings = _headings(table)
    width = len(headings)
    shapes: dict[tuple[Any, ...], Alike] = {}
    # A column of tick-boxes or actions stands in every row, whatever it holds.
    lone = not (table.selectable or table.has_actions)

    def of(row: Row) -> DrawnRow:
        if not (lone and row.plain):
            return _row(table, row, context, width)
        shape = tuple(map(_shape, row.cells))
        if (alike := shapes.get(shape)) is None:
            alike = shapes[shape] = _alike(_row(table, row, context, width))
        else:
            alike.row.facts.times += 1
        return DrawnRow(row, alike.row.facts, alike=alike)

    groups = [DrawnGroup(group, [of(row) for row in group.rows], width) for group in table.bodies]
    footer = _row(table, table.footer, context, width) if table.footer else None
    if footer:
        footer.facts.section = "tfoot"
    facts = [RowFacts("thead", cells=[facts for _, facts in headings])] if table.headed else []
    facts += [row.facts for group in groups for row in group.rows if row.alike is None]
    facts += [alike.row.facts for alike in shapes.values()]
    facts += [footer.facts] if footer else []
    sorts = table.headed and table.sorted_by is None and not table.keeps_order and not table.region["chart"]
    laid = lay_out(facts, sorts=sorts, unheaded=[facts.kind for _, facts in headings])
    # A row across the table stands in the gutter its names keep, holding no toggle.
    gutter = any("row-gutter" in facts.added for _, facts in headings)
    held = [row for group in table.bodies for row in group.rows] + ([table.footer] if table.footer else [])
    drawing = Drawing.of(context, (cell for row in held for cell in row.cells))
    for alike in shapes.values():
        _mark(alike.row, width, drawing, sorts=laid.sorts)
        alike.pieces, alike.sorts = (alike.row.drawn or "").split(_SLOT), laid.sorts
    for group in groups:
        group.shares = joined(Cell(), SafeString(), group.group.shares, None, drawing)
        for row in group.rows:
            if row.alike is not None:
                row.drawn = row.alike.filled(row.row)
                continue
            if row.row.across and gutter:
                row.cells[0].facts.added.append("row-gutter")
            _mark(row, width, drawing, sorts=laid.sorts)
    if footer:
        _mark(footer, width, drawing, sorts=False)
    sorting = {"table": {"selected_sort": table.sorted_by or ""}}
    rows = any(group.rows for group in groups)
    return {
        "box": _box(table, groups, laid.controls) if rows else "",
        "empty": "" if rows else _empty(table, empty),
        "table": table,
        "headings": [_heading(sorting, column, facts, laid) for column, facts in headings] if table.headed else [],
        "groups": groups,
        "footer": footer,
        "marks": mark_safe("".join(laid.marks)) + data_attributes(table.data),  # noqa: S308 - the layout's own attributes
        "rows": rows,
        "shared": [(named, value_html(cell, None, drawing, own=False)) for named, cell in table.shared],
        # Two rows are seen whole, so what they share is said with no count.
        "every": f"All {len(table.things):,}" if len(table.things) > 2 else "",
        # The open line a table whose rows hold cells back draws once, which tables.js clones.
        "frame": mark_safe(LINE_FRAME) if laid.held else "",  # noqa: S308 - the table's own literal markup
    }


def _box(table: DataTable, groups: list[DrawnGroup], controls: str) -> SafeString:
    """The attributes of the box a table fits past its classes (``data_table``'s rules).

    A box that scrolls is a stop for the keyboard, named so the stop says what
    it holds: a group and no landmark, since a landmark around it (its
    section, its card) already has its place in the page's outline. A table
    whose rows open an editor is a region of the page's own, found by its id
    in the page that answers it.
    """

    region = table.region
    edits = any(row.row.editor for group in groups for row in group.rows)
    return format_html(
        "{}{}{}{}{}",
        format_html(' role="group" aria-label="{}" tabindex="0"', table.label)
        if region["pane"] or region["chart"]
        else "",
        mark_safe(" data-chart") if region["chart"] else "",
        mark_safe(" data-long") if table.long else "",
        format_html(' data-controls="{}"', controls) if controls else "",
        format_html(' id="table-{}" data-fragment=""', slugify(table.label)) if edits else "",
    )


def _empty(table: DataTable, empty: str) -> dict[str, Any]:
    """What a table with no rows says in their place: that its filter emptied
    it, or what is missing and what would fill it. What would fill it
    (``page.remedy`` reads the database) is asked only here."""

    region = table.region
    if region["filtered"]:
        return {"message": "Nothing matches."}
    remedy = region["remedy"]
    return {
        "message": empty or region["empty"] or f"{table.label}: none yet.",
        "why": region["why"],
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


def _shape(cell: Cell) -> tuple[Any, ...]:
    """What the layout and the drawing read of a plain cell beside its words:
    which it is, whether it says anything, and how long a line it is."""

    return cell.header, cell.name, cell.role, type(cell.text), _length(cell) > SHORT if _length(cell) else cell.text


def _alike(row: DrawnRow) -> Alike:
    """The first plain row of a shape, a slot in place of its words."""

    slots = []
    for at, cell in enumerate(row.cells):
        if not cell.facts.says_nothing:
            slots.append((at, cell.cell.name))
            cell.cell = replace(cell.cell, text=_SLOT, sort=_SLOT if cell.cell.sort_value else "")
    return Alike(row, slots)


def _row(table: DataTable, row: Row, context: Any, width: int) -> DrawnRow:
    footer = row is table.footer
    cells = [
        _cell(_name(cell, table, across=row.across) if at == 0 and not footer else cell, context)
        for at, cell in enumerate(row.cells)
    ]
    for drawn_cell, column in zip(cells, table.columns, strict=False):
        drawn_cell.facts.classes = tuple(name for name in column.css.split() if name in _CELL_CLASSES)
        drawn_cell.quiet |= footer or not table.headed or column_kind(column.kind, column.css) == "control"
    if row.across and cells:
        cells[0].facts.colspan, cells[0].facts.spans = width, True
    drawn_row = DrawnRow(row, RowFacts("tbody", cells=[cell.facts for cell in cells]), cells)
    drawn_row.short = not (table.headed or table.controls_per_row or row.controls)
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
        if (asked := row.editor) is not None:
            words = {"label": asked.label, "action": asked.action, "verb": asked.verb}
            editor = row_editor(context, asked.form, asked.key, **words, **asked.initial)
            drawn_row.way_in = {
                **editor,
                "look": "primary compact" if asked.primary and not editor["open"] else "compact",
            }
            if editor["open"]:
                drawn_row.editor = editor
                actions.facts.moved.append(Moved("editor", None, editor))
        # An ask shows its state's word alone in the row, so its open line
        # says its note whole, where ask.js keeps it (``_ask.html``): how its
        # work stands, or why its press is refused. Presses refused for one
        # reason say it once, under all their labels; a refused one follows no
        # work, so no script keeps its line. A row whose controls end its line
        # (Notifications) leaves the reason to the press's panel alone, so a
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
                Moved("below", label, Below(label, (Cell(reason),)))
                for label, reason in ((get_text_list(labels, "and"), reason) for reason, labels in refused.items())
            ),
        ]
        # In line, what its controls say beneath the row is its line's cell's to hold.
        if table.controls_per_row:
            drawn_row.in_line = cells[0].facts.line = True
            cells[0].facts.moved += actions.facts.moved
        else:
            drawn_row.actions = actions
            drawn_row.facts.cells.append(actions.facts)
    if row.evidence and drawn_row.facts.cells:
        drawn_row.facts.cells[-1].moved.append(Moved("below", "evidence", row.evidence))
    return drawn_row


def _presses_held(cells: list[DrawnCell]) -> list[bool]:
    """Each thing to press a row's cells hold, by whether it is the row's name.
    A short list's row that holds its name's link alone, or nothing but the
    toggle of its open line, is one target whole."""

    held = [value for cell in cells for value in values(cell.cell)]
    return [
        each.name
        for each in held
        if each.url
        or each.link
        or each.fold
        or each.field
        or each.piece
        or each.tip
        or (each.status and each.status.options.get("href"))
    ]


def _name(cell: Cell, table: DataTable, *, across: bool) -> Cell:
    """The cell of the column that names each row (the grid's `name` track),
    which heads its row under headings, so a screen reader says it before each
    value read across; and in bold as the row's name, where its value is words
    or a link to its record's page: so every table names its rows alike, and no
    table declares it. A row's label in a table with no headings, an identifier
    drawn as code, a sentence, a muted note, a moment, an amount or a state is
    not bold. One with nothing in it, or nothing beside it, heads nothing."""

    beside = not across and (len(table.columns) > 1 or table.has_actions)
    if table.headed:
        cell = replace(cell, header=beside and not cell.says_nothing)
    plain = not (cell.header and not table.headed) and not (cell.readout or cell.muted or cell.quoted)
    return replace(cell, name=True) if plain and cell.role != "prose" and (cell.text or cell.link) else cell


def _actions(row: Row) -> CellFacts:
    return CellFacts(classes=("row-actions",), says_nothing=not row.controls, controls=row.controls, presses=_asks(row))


def _asks(row: Row) -> str:
    """What the presses ``_row_actions.html`` draws for a row ask of a narrow
    box (``table_layout.CONTROLS``)."""

    icons = len(row.order.presses if row.order else ()) + bool(row.mark)
    own = bool(row.editor) + len(row.actions) + len(row.asks)
    if icons + own + bool(row.put_away) > 2:
        return "crowded"
    if own or row.put_away:
        return "labeled"
    return "icons" if icons else ""


def _mark(row: DrawnRow, width: int, drawing: Drawing, *, sorts: bool) -> None:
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
        cell.toggle, cell.named = cell.facts.toggle, cell.facts.named
        if cell.facts.room < LINES:
            cell.cell = _held(cell.cell, cell.facts.room, "narrow-more")
    if row.in_line:
        row.presses = _presses(row, drawing)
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
    if row.short and _presses_held(row.cells) == ([] if row.facts.detail else [True]):
        attributes.append(" data-whole")
    if row.row.emphasized:
        attributes.append(" data-emphasized")
    if row.row.attention:
        attributes.append(" data-attention")
    if classes := [*(["tone-attention"] if row.row.attention else []), *row.facts.added]:
        attributes.insert(0, format_html(' class="{}"', " ".join(classes)))
    row.attributes = mark_safe("".join(attributes))  # noqa: S308 - each piece escaped above or the layout's own
    if row.select is None and row.actions is None and not row.facts.detail:
        row.drawn = safe("<tr", row.attributes, ">", *(cell.drawn for cell in row.cells), "</tr>")
    if row.facts.detail:
        row.detail, blocks, entries = row.facts.detail
        row.blocks = [_below(moved.content, drawing) for moved in blocks if isinstance(moved.content, Below)]
        row.entries = [
            (moved.content.label, _below(moved.content, drawing))
            for moved in entries
            if isinstance(moved.content, Below)
        ]
        row.entries += [
            (piece.words, drawing.included(piece.partial, **piece.context)) for piece in pieces(row.row.evidence)
        ]


def _below(kept: Below, drawing: Drawing) -> SafeString:
    """A block of a row's open line: its lines, then its text as it was read."""

    lines = block(kept.lines, None, drawing) if kept.lines or not kept.readout else SafeString()
    return safe(lines, as_read(kept.readout)) if kept.readout else lines


def _attributes(facts: CellFacts, role: str, own: str = "", sort: str = "") -> SafeString:
    classes = " ".join(name for name in (*facts.classes, *facts.added) if name != own)
    return mark_safe(  # noqa: S308 - each value escaped, the rest the layout's own attributes
        (' scope="row"' if facts.row_header else "")
        + (f' class="{escape(classes)}"' if classes else "")
        + (f' data-cell="{escape(role)}"' if role else "")
        + (f' data-sort="{escape(sort)}"' if sort else "")
        + "".join(facts.marks)
    )


def _held(cell: Cell, room: int, shows: Literal["more", "narrow-more"]) -> Cell:
    """The cell with each line beneath it past the last its closed row has
    room for, its own value the first, showing as ``shows`` says: only on the
    row's open line, or not in a narrow box until the row is open."""

    wide, narrow = 0 if shows == "narrow-more" else int(_leads(cell)), int(_leads(cell))
    lines = []
    for line in cell.lines:
        if not line.says_nothing:
            wide += line.shows not in _OFF_LINE and shows == "more"
            narrow += line.shows not in _OFF_NARROW
        past = max(wide, narrow) > room and line.shows != "more"
        lines.append(replace(line, shows="more" if line.shows == "narrow" else shows) if past else line)
    return replace(cell, lines=tuple(lines))


# The characters of a day and its time. One of another year says its year too,
# and is longer than a phone's line may be.
DAY_AND_TIME = len("Sep 30, 10:00 PM")


def _cuts(value: Cell, *, beneath: bool = False) -> bool:
    """Whether a value can be longer than its lines: any that says more than a
    moment, an amount, a pill or a drawing, each whole in the lines it has. A
    line ``beneath`` a value has one, which a moment that says its year may outrun."""

    return any(
        not (
            part.says_nothing
            or (part.moment and not (beneath and _length(part) > DAY_AND_TIME))
            or part.amount is not None
            or (part.status and part.status.pill)
            or _draws(part)
        )
        for part in (value, *value.parts)
    )


def _leads(cell: Cell) -> bool:
    """Whether a value or a run stands over the cell's lines, not the first of them."""

    return bool(cell.parts) or not bare(cell)


def _lead(cell: Cell) -> int:
    """How many of a fitted run's parts its row shows before how many more
    there are, each on a line of its own at the worst."""

    return max(1, LINES - 1 - (not bare(cell)) - len(cell.lines))


def _cell(cell: Cell, context: Any) -> DrawnCell:
    """A cell's facts, read off its declaration."""

    # A fold's head opens its rows, never a line of its own.
    cell = _held(cell, LINES, "more") if len(cell.lines) >= LINES and not cell.fold else cell
    # A run's parts past its lead ask its column for nothing.
    lead, rest = cut_after(tuple(cell.parts), _lead(cell)) if cell.fit else ((), ())
    lengths = [*map(_length, (cell, *lead))] if cell.fit else [_line_length(cell)]
    lengths += [_line_length(each) for each in cell.lines if each.shows not in _OFF_LINE]
    on_a_line = cell.lead or any(part.shows == "gist" for part in cell.parts)
    fields = cell.field is not None or bool(cell.piece and cell.piece.field)
    tops = [bool(cell.status and cell.status.pill)] + [False] * (
        (bool(cell.parts) if cell.fit else len(cell.parts)) + bool(cell.lines) + (cell.count is not None) + cell.fold
    )
    facts = CellFacts(
        says_nothing=cell.says_nothing,
        long=max(lengths) > SHORT,
        beneath=tuple(
            max(0, sum(not each.says_nothing and each.shows not in off for each in cell.lines) - (not _leads(cell)))
            for off in (_OFF_LINE, _OFF_NARROW)
        ),
        boxes=(
            *((_cuts(replace(cell, lines=())),) if _leads(cell) or not cell.lines else ()),
            *(
                each.shows != "more" and _cuts(each, beneath=True)
                for each in cell.lines
                if not (each.says_nothing or each.fit)
            ),
        ),
        controls=bool(cell.url or (cell.link and cell.link.url) or cell.fold or fields),
        fields=fields,
        # A block with nothing in it would open a line that draws nothing.
        moved=[Moved("below", block.label or None, block) for block in cell.below if block.lines or block.readout],
        holds={SHOWN[part.shows] for part in (cell, *cell.parts, *cell.lines) if part.shows in ("more", "narrow-more")}
        | ({"line-rest"} if rest else set())
        | ({SHOWN["more"]} if any(part.piece and part.piece.more for part in (cell, *cell.parts)) else set()),
        names=int(cell.name),
        row_header=cell.header,
        line=on_a_line,
        folds=cell.fold,
        tops=tops,
        said=[not cell.says_nothing] + [True] * (len(tops) - 1),
    )
    # A role whose words are one link is that link's, which no rule for a link among words reaches.
    role = "" if linked(cell) else cell.role
    return DrawnCell(cell, facts, role=role, quiet=cell.blank)


def _line_length(value: Cell) -> int:
    """The characters a value and its run show on its line, each part with the join before it."""

    on_line = (_JOINS[join] + _length(part) for join, part in value.parts.joined() if part.shows not in _OFF_LINE)
    return _length(value) + sum(on_line)


def _words(cell: Cell) -> str:
    """What a value shows on its line, spaces collapsed; "" where it says nothing."""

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
    return "" if SAYS_NOTHING.fullmatch(words) else " ".join(words.split())


def _draws(cell: Cell) -> bool:
    """Whether it is a drawing, whose words are read and never shown."""

    return cell.piece is not None and cell.piece.partial in (Partial.METER, Partial.DOTS)


def _length(cell: Cell) -> int:
    """The characters a value shows on its line."""

    return 1 if _draws(cell) else len(_words(cell))


def _presses(drawn_row: DrawnRow, drawing: Drawing) -> SafeString:
    """A row's controls as its line ends with them (``_row_actions.html``)."""

    row = drawn_row.row
    said = {"editor": drawn_row.way_in, "actions": row.actions, "mark": row.mark, "order": row.order}
    return drawing.included("partials/_row_actions.html#presses", **said, put_away=row.put_away, asks=row.asks)


def _whole(cell: DrawnCell, drawing: Drawing, presses: SafeString) -> SafeString:
    """A cell whole: its fold's toggle, then its field or its value, and
    its row's toggle last. A row's ``presses`` end its line."""

    value = cell.cell
    if value.field:
        inside = drawing.included("partials/_row_field.html", field=value.field)
    else:
        inside = _content(cell, drawing, presses)
    # A fold's toggle is the cell's own child, outside the value's box, so it
    # stands in the gutter where the row's toggle does (tables.css) and the
    # value's words start where every row's do.
    if value.fold:
        inside = safe(drawing.included("partials/_row_fold.html", label=value.text), inside)
    toggle = drawing.toggle(cell.toggle) if cell.toggle is not None else ""
    tag = "th" if value.header else "td"
    return safe("<", tag, cell.attributes, ">", inside, toggle, "</", tag, ">")


def _line_run(drawn: list[SafeString], lead: int) -> SafeString:
    """A fitted cell's parts, each drawn already, as a dotted run: the first
    few on the row's line and how many more there are, the rest only on its open line (table_layout.HELD)."""

    if not drawn:
        return safe()
    css, (parts, tail) = KINDS["dots"].css, cut_after(drawn, lead)
    rest = '<li class="line-count muted">{}</li><li class="line-rest"><ul class="{} line-run">{}</ul></li>'
    more = format_html(rest, measured(len(tail), "more"), css, safe(*tail)) if tail else ""
    return format_html('<ul class="{} line-list">{}{}</ul>', css, safe(*parts), more)


def _content(cell: DrawnCell, drawing: Drawing, presses: SafeString) -> SafeString:
    """A cell's value, then what follows it on its line, after a space or its
    dot; or, a row's title, its line whole (`_line`). Its lines stand beneath."""

    value = cell.cell
    if cell.facts.line:
        line = _line(cell, drawing, presses)
        return safe(line, block(value.lines, cell, drawing)) if value.lines else line
    drawn = [value_html(value, cell, drawing, beside=() if value.fit else tuple(value.parts))]
    if value.fit:
        drawn.append(_line_run(fitted(value, cell, drawing), _lead(value)))
    else:
        drawn = [joined(value, drawn[0], value.parts, cell, drawing)]
    cuts = [mark_safe(each) for each in cell.facts.cuts] if not value.field else []  # noqa: S308 - the layout's own attributes
    if cuts and (_leads(value) or not value.lines):
        cut = cuts.pop(0)
        css = f"cell-clamp {voice(value)}".strip()
        drawn = [safe('<div class="', css, '"', cut, ">", *drawn, "</div>")] if cut else drawn
    if value.lines:
        drawn.append(block(value.lines, cell, drawing, cuts))
    return safe(*drawn)


def _line(cell: DrawnCell, drawing: Drawing, presses: SafeString) -> SafeString:
    """A row's line: one box of all it says, its title and what takes no room
    beside it (a mark only a screen reader is told, a closed panel), then the
    rest (`row-said`); then its presses, so no word is drawn after a press."""

    value = cell.cell
    beside, rest = [value_html(value, cell, drawing, beside=tuple(value.parts))], list[SafeString]()
    for part in value.parts:
        unseen = part.says_nothing or (part.status and "visually-hidden" in part.status.options.get("css", ""))
        (beside if unseen else rest).append(value_html(part, cell, drawing, own=False, later=True))
    if rest:
        beside.append(safe('<span class="row-said">', " ".join(rest), "</span>"))
    said = safe('<div class="cell-clamp"', mark_safe(*cell.facts.cuts), ">", " ".join(beside), "</div>")  # noqa: S308 - the layout's own attributes
    ends = safe('<span class="row-actions">', presses, "</span>") if presses else ""
    return safe('<div class="row-line">', said, ends, "</div>")
