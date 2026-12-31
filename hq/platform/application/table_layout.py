"""What the stylesheet reads off a table, decided from what each cell holds.

A table's facts (``RowFacts`` of ``CellFacts``) come from its declaration
(``tables.DataTable``, by ``drawn_tables``). ``lay_out`` decides from them every mark the
stylesheet reads: blank cells and columns, each column's kind and the width
it leaves at, clamped and short values, the row's name, the gutter and its
toggles, and each row's open line. The stylesheet never reads a cell's
content.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html import escape
from typing import Any

# A value that says nothing: dashes and space, and nothing drawn but the
# empty value's own mark.
SAYS_NOTHING = re.compile(r"[\s\u2013\u2014-]*")
# The lines a closed row takes at most, at any width: a cell that may take more
# is held to them (`data-held`, cuts.css), whole where its row opens or on the
# page its row's name links.
LINES = 3
# The characters of a line of a value past which it is longer than a line of words.
LONG = 48
# The characters of the longest identifier that stands beside other columns in
# a narrow box: an address and its port, a host, a mailbox or a project's name
# is no longer, and a line of a column in a wide box is reckoned to hold as many.
SHORT = 32
# The characters a row is reckoned to hold across its columns (`_share`) in a
# wide box, in one below 56rem, and in a narrow one, where words break short
# and each column past the first takes ``GAP`` for its padding.
ACROSS, SNUG, TIGHT, GAP = 112, 56, 30, 6
_HELD_KINDS = frozenset({"status", "numeric", "control"})
# What a cell holds that its row shows only on its open line: at any width
# (`row-more`, a list's rest), or once a narrow box lets it go (`narrow-more`).
# What a row means, said on its line after its title. One longer than a line
# of words (``LONG``) is held to two (cuts.css), whole once its row opens.
GIST = "row-gist"
HELD = frozenset({"row-more", "line-rest", "narrow-more", GIST})
# How many widths of its region a table's columns leave at, one rule each in
# tables.css, the narrowest wider than a narrow box (36rem), so a narrow box
# holds only the columns a row keeps.
RANKS = 4
# The width below every rank's (20rem, tables.css), where a row's state, which
# stands while any other column can, moves to its open line too.
STATES_LEAVE = RANKS + 1
# What a row's presses ask of a narrow box (`data-controls`, tables.css), least
# first: glyphs alone (an order's arrows, a star), any that says words, three or more.
CONTROLS = ("icons", "labeled", "crowded")
# The width of its region, in rem, below which a table is in a narrow box
# (tables.css).
NARROW = 36
# The room a column of a row's choices asks, in rem: a select's longest
# choice, its chevron and a cell's padding. A table of such columns is in a
# narrow box while its region is narrower than this for each of them and two
# more, the row's name and what stands beside it (the first of
# `NARROW_BELOW` that holds them, one rule each in tables.css, else the
# widest, as wide as a page's content gets), so its choices stand on lines of their own however many columns
# there are.
FIELD_ROOM = 8.5
NARROW_BELOW = (40, 48, 56, 64, 72, 80, 88, 100)
# How many columns at most a table draws, its row's controls among them: the
# tracks of its grid (tables.css) after a row's tick-box, which leads.
TRACKS = 16


@dataclass(slots=True)
class Moved:
    """What a cell moves to its row's open line: a block kept beneath the
    row (``below``) or the row's editor (``editor``), by its label, and
    ``content``, what is drawn there."""

    kind: str
    label: str | None
    content: Any = None


@dataclass(slots=True)
class CellFacts:
    """What one cell holds, as the layout reads it, and the marks it is given."""

    # Its own attributes: its span, classes, kind, a heading's rank, a row header.
    colspan: int = 1
    spans: bool = False
    classes: tuple[str, ...] = ()
    kind: str = ""
    drop: int = 0
    row_header: bool = False
    # A heading's words, which a cell under it standing apart in a narrow box is named by.
    label: str = ""
    says_nothing: bool = True
    # The characters of each line its row shows, spaces collapsed, in a wide box and in a narrow one.
    wide: tuple[int, ...] = ()
    narrow: tuple[int, ...] = ()
    # How many lines stand beneath its first, in a wide box and in a narrow
    # one, and how many it may take in all in a narrow one.
    beneath: tuple[int, ...] = (0, 0)
    room: int = LINES
    # Whether it holds a control and a field a reader fills in, and in a
    # row's actions what its presses ask (``CONTROLS``).
    controls: bool = False
    fields: bool = False
    presses: str = ""
    moved: list[Moved] = field(default_factory=list)
    # What it holds that its row shows only on its open line (``HELD``).
    holds: set[str] = field(default_factory=set)
    # How many elements name the row: a leading bold, or the bold in a leading link.
    names: int = 0
    # Whether it names the row with a link to the row's record, whose page
    # shows every value of the row whole.
    record: bool = False
    # Whether its words are its row's line (`row-line`), each part and press on it a box of its own.
    line: bool = False
    # Whether it holds the toggle that opens a folded group.
    folds: bool = False
    # Whether each value it shows is a pill, and whether each says a word: a
    # cell said by its pills alone is what a row is (`states`).
    tops: list[bool] = field(default_factory=list)
    said: list[bool] = field(default_factory=list)

    # What the layout gives it: what is written in its start tag, the classes
    # added to its own, whether it is held to its lines, the toggle drawn last
    # in it (whether its row is drawn open), and whether its leading bold
    # names the row.
    marks: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    held: bool = False
    toggle: bool | None = None
    named: bool = False

    @property
    def states(self) -> bool:
        pills = [pill for pill, said in zip(self.tops, self.said, strict=True) if pill or said]
        return bool(pills) and all(pills)


@dataclass(slots=True)
class RowFacts:
    """One row, and what the layout gives it: its marks, its classes, and its
    open line (the blocks it shows whole, then each labeled entry)."""

    section: str
    cells: list[CellFacts] = field(default_factory=list)
    # How many rows of the table it is the facts of.
    times: int = 1
    marks: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    detail: tuple[int, list[Moved], list[Moved]] | None = None


@dataclass(slots=True)
class TableFacts:
    """What the layout gives a table: what its start tag says, whether its
    rows sort on the page, whether a row holds back a cell tables.js copies
    onto its open line (so the table draws the frame it clones), the level
    each column leaves at, and what its rows' controls ask (``CONTROLS``)."""

    marks: list[str] = field(default_factory=list)
    sorts: bool = True
    held: bool = False
    levels: dict[int, int] = field(default_factory=dict)
    controls: str = ""


def lay_out(
    rows: list[RowFacts], *, sorts: bool = True, unheaded: Sequence[str] = (), wraps: bool = False
) -> TableFacts:
    """What each cell says of itself that its heading cannot: whether it is
    blank and whether its whole column is, its kind and the width its
    column leaves at, and where a long one is clamped; a group's span; and
    each row's open line. ``unheaded`` are the kinds of the columns of a table with
    no headings to declare them, and ``wraps`` says what ends a row stands
    beneath its name where the two do not fit on a line (a short list)."""

    table = TableFacts()
    heads = [row.cells for row in rows if row.section == "thead"]
    records = [row for row in rows if row.section == "tbody"]
    kinds = _kinds(heads, records, unheaded)
    # A table of row headers and no headings is a list of labels and
    # values: no column names its rows.
    named = -1 if not heads and kinds.get(0) == "status" else _kept_naming_column(heads)
    empty = _empty_columns(heads, named, records)
    width = _width(heads, records)
    # The columns a narrow box does not draw (`wide-only`), and those of a
    # row's choices, which it stands each on a line of its own beneath the
    # row's name (tables.css).
    wide = {at for at, cell in enumerate(heads[-1] if heads else []) if "wide-only" in cell.classes}
    fielded = _fielded(heads[-1] if heads else [], kinds, named, records)
    if fielded and (asks := FIELD_ROOM * (len(set(fielded) - empty) + 2)) > NARROW:
        below = next((width for width in NARROW_BELOW if width >= asks), NARROW_BELOW[-1])
        table.marks.append(f' data-narrow-below="{below}"')
    drops = _drops(heads[-1] if heads else [])
    # The columns no heading's rank takes away: what a row is (a cell said
    # by its pills alone; a pill beside a value is a note on it), what it
    # does (its controls, a field a reader fills in, a button), and words
    # every row must show (`key-col`). Controls never leave, since the
    # open line copies what leaves, where a control would be drawn twice.
    # A key (`key-col`, or the closing figure of a table that marks none)
    # never leaves. The row's state (below) stands while any other column
    # can, and goes to the open line only below every rank's width (`STATES_LEAVE`),
    # where the name, the keys and the controls take the row.
    heading = heads[-1] if heads else []
    # A heading of kind `status` with a rank leaves by it, whatever its
    # cells hold, though never before another ranked column (`declared`).
    statuses = {at for at, cell in enumerate(heading) if cell.kind == "status" and at != named}
    declared = statuses & set(drops)
    dated = {at for at in statuses if "date-col" in heading[at].classes}
    # A table stands one state: its pills where a column of them says what a
    # row is, else its first status, else its first date; any other such
    # column leaves as a spare one does, so a figure or a date is whole on
    # the row or on its open line, never broken to make room.
    pills = {place for row in records for place, cell in _placed(row) if place != named and cell.states} - declared
    said = sorted((statuses if drops else set()) - dated - declared) or sorted(dated - declared)
    states = pills or set(said[:1])
    keys = set(_keys([(kinds.get(at, ""), cell.classes) for at, cell in enumerate(heading)]))
    does = {place for row in records for place, cell in _placed(row) if cell.fields}
    asked: set[str] = set()
    for row in records:
        controls = _row_controls(row, kinds, named)
        does |= {place for place, _ in controls}
        if pressing := {cell.presses or "labeled" for _, cell in controls if cell.controls}:
            row.marks.append(" data-presses")
            asked |= pressing
    table.controls = max(asked, key=CONTROLS.index, default="")
    pressed = {place for row in records for place, cell in _placed(row) if cell.presses}
    kept = states | keys | does
    ranked = {at: rank for at, rank in drops.items() if at not in kept | empty | declared}
    # Each rank is a width of the region (tables.css), counted from the
    # widest: a table's first rank leaves at the widest, and its others
    # each at the next width down, the ranks past the last width leaving
    # with it. Nothing is measured, so a column may leave a box that could
    # still hold it.
    order = sorted(set(ranked.values()))
    levels = {at: min(RANKS, order.index(rank) + 1) for at, rank in ranked.items()}
    if heads:
        levels |= _narrow_levels(heading, kinds, kept | pressed | empty | {named} | set(drops), after=len(order))
        levels |= dict.fromkeys(states - keys - does - pressed - empty - {named}, STATES_LEAVE)
    # A ranked status leaves with the last column that leaves before every
    # state does, so a row never shows a spare column without its status.
    last = max((level for level in levels.values() if level <= RANKS), default=1)
    levels |= dict.fromkeys(declared - kept - empty, last)
    table.levels = levels
    # The columns holding an identifier longer than a short value, which never
    # stands whole beside another column in a narrow box.
    wider = {
        place
        for row in records
        for place, cell in _placed(row)
        if kinds.get(place) == "identifier"
        and not cell.spans
        and not cell.says_nothing
        and max(cell.wide, default=0) > SHORT
    }
    lined = _lined(
        heading,
        named,
        wider,
        named_by_identifier=kinds.get(named) == "identifier",
        apart=set(fielded) | wide | empty | does | set(_left(levels)),
    )
    if fielded or lined:
        table.marks.append(" data-apart")
    needs = dict.fromkeys(set(range(width)) - empty, 0)
    for at, cell in (placed for row in records for placed in _placed(row) if placed[0] in needs):
        needs[at] = ACROSS if at in does | pressed else max((needs[at], *cell.wide, *cell.narrow))
    share, snug = (min(SHORT, _share(needs.values(), across)) for across in (ACROSS, SNUG))
    apart = needs.keys() if wraps else {*_left(levels), *lined, *fielded, *wide, *does, *pressed}
    beside = [needs[at] for at in needs.keys() - apart]
    tight = min(TIGHT, _share(beside, TIGHT + GAP - GAP * len(beside)))
    for row in records:
        _hold(row, kinds, named, set(lined), share, snug, tight)
    # A table whose rows can hold anything back (a column that leaves, a
    # value held to its lines, a part only the open line shows, a fold)
    # keeps the gutter in the column that names each row, so every such
    # row carries the toggle that opens what left.
    # A table with no headings keeps it in its first column, where each row is named.
    holds = any(map(_holds_back, records))
    gutter = (named if levels or holds else None) if heads else (0 if holds else None)
    opens = False
    table.sorts = sorts and _sorts(records)
    for row in rows:
        _mark_cells(row, kinds, named, empty, levels, wide, fielded | lined, lined=set(lined))
        _name(row, kinds, named)
        if gutter is not None:
            _gutter(row, gutter)
        if row.section == "tbody":
            shown, held = _detail(row, width, levels)
            opens = opens or shown
            table.held = table.held or held
    if opens:
        table.marks.append(" data-rows-can-open")
    return table


def _gutter(row: RowFacts, place: int) -> None:
    """The cell of a row in the column that keeps the gutter stands in
    the gutter, and a record's holds the toggle that opens it, last in
    the cell."""

    cell = _at_place(row.cells, place)
    if cell is None:
        return
    if "row-gutter" not in cell.classes:
        cell.added.append("row-gutter")
    if row.section != "tbody" or cell.folds:
        return
    cell.toggle = any(_moved(each, "editor") for each in row.cells)


def _mark_cells(
    row: RowFacts,
    kinds: dict[int, str],
    named: int,
    empty: set[int],
    levels: dict[int, int],
    wide: set[int],
    fielded: dict[int, str],
    *,
    lined: set[int],
) -> None:
    """What each cell says of itself: blank, its whole column blank, the
    width its column leaves at, that it stands only in a wide box as its
    heading does (`wide-only`), that its column holds a field (`data-field`)
    or stands on a line of its own beside a long identifier (`data-lined`),
    and in the body the heading's words, and in the body its kind."""

    body = row.section == "tbody"
    for at, cell in _placed(row):
        marks = [" data-blank"] if body and cell.says_nothing else []
        if not cell.spans:
            marks += [" data-blank-column"] if at in empty else []
            marks += [f' data-drop="{levels[at]}"'] if at in levels else []
            marks += [" data-wide-only"] if body and at in wide else []
            if at in fielded:
                mark = " data-lined" if at in lined else " data-field"
                marks.append(f'{mark} data-label="{escape(fielded[at])}"' if body else mark)
            if row.section != "thead" and not cell.kind:
                marks.append(f' data-kind="{_kind_at(at, kinds, named)}"')
        cell.marks.extend(marks)


def _hold(row: RowFacts, kinds: dict[int, str], named: int, lined: set[int], share: int, snug: int, tight: int) -> None:
    """Hold each cell of the row that may take more than its lines
    (`data-held`, cuts.css), as many as ``LINES`` in all: each line beneath
    its first takes one, and its first the lines they leave. In a narrow box
    a column on a line of its own beneath the name (``lined``) takes one of
    the row's, and a line the cell has no room for waits for the open row
    (`narrow-more`). The row says where it holds one in a wide box too
    (`data-clamped`): where a line of ``share`` characters may not do,
    offering its toggle, or below 56rem alone (`snug`), where one of ``snug``
    may not; or where its name links the page that shows it whole, or it
    opens at every width anyway (`page`), so holding one costs nothing and
    owes a toggle only for a value long in any column."""

    cells = [(at, cell) for at, cell in _placed(row) if cell.line or _wraps(cell, _kind_at(at, kinds, named))]
    beneath = sum(at in lined for at, _ in cells)
    folds = any(cell.folds for cell in row.cells)
    page = folds or any(cell.record or cell.moved or cell.holds & {"row-more", "line-rest"} for cell in row.cells)
    wide, close = any(GIST in cell.holds for cell in row.cells), False
    for at, cell in cells:
        if cell.line:
            # A title longer than a line of words takes two, and what is said of it the rest.
            if _takes(cell.narrow[:1], TIGHT) + _takes(cell.narrow[1:], TIGHT // 2) > LINES:
                cell.held = True
                cell.marks.append(f' data-held-narrow="{1 if cell.narrow[0] > LONG else 2}"')
            continue
        cell.room = 1 if at in lined else max(1, LINES - beneath) if at == named else LINES
        over = _takes(cell.wide, SHORT if page else share) > LINES
        # One value alone loses nothing by being held where its words may break short.
        loose = _takes(cell.wide, share // 2 if page and not cell.beneath[0] else snug) > LINES
        narrow = folds or (loose and not page) or _takes(cell.narrow, tight) > cell.room
        wide, close, cell.held = wide or over, close or loose, over or narrow or loose
        if cell.held:
            # A name that may need a second line takes the last of two beneath it, some only below 72rem.
            last = at == named and cell.beneath[0] == LINES - 1
            cell.marks.append(f' data-held="{LINES - cell.beneath[0] + (last and cell.wide[0] > share)}"')
            cell.marks += [" data-held-snug"] if last and share >= cell.wide[0] > share * 2 // 3 else []
        if narrow:
            if cell.beneath[1] >= cell.room:
                cell.holds.add("narrow-more")
            cell.marks.append(f' data-held-narrow="{max(1, cell.room - cell.beneath[1])}"')
    if wide:
        row.marks.append(' data-clamped=""')
    elif close or (page and any(cell.held for _, cell in cells)):
        row.marks.append(f' data-clamped="{"page" if page else "snug"}"')


def _share(needs: Iterable[int], across: int) -> int:
    """The characters a line of a column holds where they share ``across``: a
    column takes no more than its longest line, and the longer ones share
    the rest alike."""

    share = across
    for left, need in reversed(list(enumerate(sorted(needs, reverse=True), 1))):
        share = max(GAP, across // left)
        across -= min(need, share)
    return share


def _takes(lines: tuple[int, ...], width: int) -> int:
    """The lines a cell's own lines take in a column ``width`` characters wide."""

    return sum(-(-length // width) for length in lines)


def _name(row: RowFacts, kinds: dict[int, str], named: int) -> None:
    """Mark what names the row, in each cell of words that leads with it:
    a held column's bold (a status said in bold) names nothing."""

    for at, cell in _placed(row):
        if _kind_at(at, kinds, named) not in _HELD_KINDS and cell.names:
            cell.named = True


def _detail(row: RowFacts, width: int, levels: dict[int, int]) -> tuple[bool, bool]:
    """The row's open line as the server draws it, each moved block under
    its label; and whether the row can open, and holds back a cell.

    What a cell holds back is written once, in the cell, and tables.js
    copies it onto the line, so such a cell holds no control, which a copy
    would draw twice.
    """

    blocks: list[Moved] = []
    entries: list[Moved] = []
    always = opens = held = False
    for at, cell in _placed(row):
        if cell.spans:
            continue
        # The row's editor leads its line, moved there: its ids are its own.
        blocks[:0] = _moved(cell, "editor")
        moved = _moved(cell, "below")
        blocks += [part for part in moved if not part.label]
        entries += [part for part in moved if part.label]
        shown = bool(cell.holds & {"row-more", "line-rest"}) and not cell.says_nothing
        if (shown or at in levels) and not cell.says_nothing:
            if cell.presses or cell.fields:
                raise ValueError(
                    "A cell that holds something back for its row's open line holds no control: "
                    "it stands in place or moves there whole (row-below)."
                )
            held = True
        always = always or bool(moved) or shown
        opens = opens or shown or cell.held or bool(moved) or at in levels or bool(cell.holds & {"narrow-more", GIST})
    if always:
        row.marks.append(" data-below")
    if blocks or entries:
        row.detail = (width, blocks, entries)
    if any(_moved(cell, "editor") for cell in row.cells):
        # The row is open: its editor stands open on the line beneath it.
        row.added.append("is-expanded")
    return opens, held


def _row_controls(row: RowFacts, kinds: dict[int, str], named: int) -> list[tuple[int, CellFacts]]:
    """Each cell of the row's controls, by its place: a row's actions or a
    cell of a column of controls, holding a control or the words that stand
    where a row has none. Never the cell that names the row, a column of
    tick-boxes, nor a field a reader fills in, which is the row's value."""

    found = []
    for at, cell in _placed(row):
        if at == named or cell.spans or "select-column" in cell.classes:
            continue
        controls = "control" in (kinds.get(at), cell.kind) or "row-actions" in cell.classes
        if controls and not cell.fields and (cell.controls or not cell.says_nothing):
            found.append((at, cell))
    return found


def _placed(row: RowFacts) -> list[tuple[int, CellFacts]]:
    """Each cell of the row with the column it starts at, past the spans before it."""

    found, place = [], 0
    for cell in row.cells:
        found.append((place, cell))
        place += cell.colspan
    return found


def _kept_naming_column(heads: list[list[CellFacts]]) -> int:
    """The column that names each row, which never leaves."""

    named = _naming_column(heads)
    if rank := next((cell.drop for cells in heads[-1:] for cell in cells[named : named + 1] if cell.drop), None):
        raise ValueError(f"The column that names each row has no drop rank, not {rank}.")
    return named


def leaving_order(columns: Sequence[tuple[str, Sequence[str]]]) -> list[int]:
    """The places of a table's columns, each by its kind and its classes, in
    the order a narrow table lets them go: ``optional-col`` columns first,
    then the rest, each from the far end. Never the first, which names the
    row, a ``key-col``, a column of the row's controls, the closing figure of
    a table that marks no key."""

    keys = _keys(columns)

    def spare(index: int, kind: str, classes: Sequence[str]) -> bool:
        return index > 0 and index not in keys and kind != "control"

    far_first = [index for index in reversed(range(len(columns))) if spare(index, *columns[index])]
    return sorted(far_first, key=lambda index: "optional-col" not in columns[index][1])


def _keys(columns: Sequence[tuple[str, Sequence[str]]]) -> list[int]:
    """The places of the columns every row keeps, each by its kind and its
    classes: its ``key-col`` ones, or with none the closing figure, the last
    column before the row's controls when it holds a number."""

    if keys := [index for index, (_, classes) in enumerate(columns) if "key-col" in classes]:
        return keys
    closing = next((index for index in reversed(range(len(columns))) if columns[index][0] != "control"), None)
    return [closing] if closing and columns[closing][0] == "numeric" else []


def _fielded(heading: list[CellFacts], kinds: dict[int, str], named: int, records: list[RowFacts]) -> dict[int, str]:
    """The heading's words of each column of a row's choices: a column of
    controls whose cells each hold a field a reader fills in, the words that
    stand where one cannot be, or nothing, never a button or a link."""

    found = {}
    for place, head in enumerate(heading):
        if place == named or kinds.get(place) != "control" or "select-column" in head.classes:
            continue
        cells = [cell for row in records if (cell := _at_place(row.cells, place))]
        if any(cell.fields or not cell.says_nothing for cell in cells) and not any(
            cell.controls and not cell.fields for cell in cells
        ):
            found[place] = head.label
    return found


def _left(levels: dict[int, int]) -> list[int]:
    """The columns a narrow box has let go: each one ranked to leave above it."""

    return [at for at, level in levels.items() if level <= RANKS]


def _lined(
    heading: list[CellFacts], named: int, wider: set[int], *, named_by_identifier: bool, apart: set[int]
) -> dict[int, str]:
    """The heading's words of each column that stands on a line of its own
    beneath the row's name in a narrow box (`data-lined`, tables.css): a
    column of identifiers ``wider`` than a short value, and every column the
    box still draws beside a name that is one, or beside a name of
    identifiers sharing its line with two more, which a phone's line never
    holds whole. ``apart`` is what stands apart already: a field, a control, a column the box does not draw."""

    beside = [at for at in range(len(heading)) if at != named and at not in apart]
    every = named in wider or (named_by_identifier and len(beside) >= 2)
    return {at: heading[at].label for at in beside if every or at in wider}


def _narrow_levels(heading: list[CellFacts], kinds: dict[int, str], kept: set[int], *, after: int) -> dict[int, int]:
    """The levels of the columns a table's headings rank none for: each
    column a row can do without (`leaving_order`) leaves at the narrowest
    widths, after every ranked one (``after`` levels), the first to go at the
    widest of them and the last at the narrowest rank's width, so a table
    stands whole until a narrow box and keeps only what a row keeps there."""

    columns = [(kinds.get(at, ""), cell.classes) for at, cell in enumerate(heading)]
    spare = [at for at in leaving_order(columns) if at not in kept]
    return {at: min(RANKS, max(after + 1, RANKS - len(spare) + place)) for place, at in enumerate(spare, 1)}


def _drops(heading: list[CellFacts]) -> dict[int, int]:
    """The rank of each column that may leave."""

    return {index: cell.drop for index, cell in enumerate(heading) if cell.drop}


def _wraps(cell: CellFacts, kind: str) -> bool:
    """Whether the cell says words that may be held to its lines: any value but
    a figure, or what a cell of controls says where it holds none. A row's line
    is held by its own parts (cuts.css), so no press on it is cut."""

    if cell.spans or cell.says_nothing or cell.line:
        return False
    return kind != "numeric" and not (kind == "control" and cell.controls)


def _holds_back(row: RowFacts) -> bool:
    """Whether the row can hold back from its line what its open line shows:
    a cell held to its lines, a part held for the open line, a block moved
    there, its editor, or a fold."""

    return any(cell.held or cell.folds or cell.holds & HELD or cell.moved for cell in row.cells)


def _sorts(records: list[RowFacts]) -> bool:
    """Whether rows sort on the page: where there are two to put in order. A
    row that spans the table holds its place (tables.js, sortRows)."""

    return sum(row.times for row in records if not any(cell.spans for cell in row.cells)) >= 2


def _at_place(cells: list[CellFacts], place: int) -> CellFacts | None:
    """The cell that starts at column ``place``, counting each cell's span;
    None when one spans across it or the row is shorter."""

    at = 0
    for cell in cells:
        if at == place:
            return None if cell.spans else cell
        at += cell.colspan
    return None


def _moved(cell: CellFacts, kind: str) -> list[Moved]:
    """Each part of ``kind`` the cell moves to its row's open line."""

    return [part for part in cell.moved if part.kind == kind]


def _kinds(heads: list[list[CellFacts]], body: list[RowFacts], unheaded: Sequence[str]) -> dict[int, str]:
    """Each column's kind, by place, from the heading that declares it. A
    column of a row's actions is its controls whatever its heading says, so
    they keep one line. A table with no headings is read off its columns'
    declarations and its rows, where a row's header is held to what it says."""

    actions = {place for row in body for place, cell in _placed(row) if "row-actions" in cell.classes}
    if heads:
        declared = {index: cell.kind for cells in heads for index, cell in enumerate(cells) if cell.kind}
        return declared | dict.fromkeys(actions, "control")
    kinds = {at: kind for at, kind in enumerate(unheaded) if at and kind != "prose"}
    for row in body:
        for index, cell in enumerate(row.cells):
            if "row-actions" in cell.classes or cell.kind == "control":
                kinds[index] = "control"
            elif cell.row_header:
                kinds.setdefault(index, "status")
    return kinds


def _kind_at(at: int, kinds: dict[int, str], named: int) -> str:
    """The kind of the column at ``at``: the naming column's own, else its heading's."""

    return "name" if at == named else kinds.get(at, "prose")


def _width(heads: list[list[CellFacts]], body: list[RowFacts]) -> int:
    """How many columns the headings declare, or in a table with none its widest
    row: what a group's heading row spans."""

    rows = heads or [row.cells for row in body]
    return max((sum(cell.colspan for cell in cells) for cells in rows), default=0)


def _naming_column(heads: list[list[CellFacts]]) -> int:
    """The place of the column that names the row: the first, or the second
    after a column of tick-boxes."""

    return int(any(cells and "select-column" in cells[0].classes for cells in heads))


def _empty_columns(heads: list[list[CellFacts]], named: int, body: list[RowFacts]) -> set[int]:
    """The columns with nothing in any row. Never the column that names the row."""

    width = max((len(cells) for cells in heads or [row.cells for row in body]), default=0)
    empty = set()
    for index in range(named + 1, width):
        cells = [row.cells[index] for row in body if index < len(row.cells)]
        if cells and all(cell.says_nothing for cell in cells):
            empty.add(index)
    return empty
