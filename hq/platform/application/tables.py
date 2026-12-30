"""A table's columns and cells: how each column sets, sorts and leaves a narrow box."""

import inspect
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import KW_ONLY, dataclass, field, fields, replace
from datetime import date, datetime
from decimal import Decimal
from operator import attrgetter
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict, Unpack
from uuid import UUID

from django.db.models import Model

from hq.platform.application.table_layout import SAYS_NOTHING, TRACKS

from .absence import Absent, DoesNotApply
from .card_items import Answer, Counted
from .column_kinds import check_drop, column_kind, field_kind
from .describe import Describe
from .display_words import QUOTED, Code, display, quoted_when
from .drawings import AllocationBar, Dots, Trend
from .figured import Figure
from .labels import Commit, Listed, as_later, as_opening, prose, restates, short_commit
from .linked import Linked
from .moments import epoch
from .pieces import Partial
from .quoted import Quoted
from .status_pill import Ink, pilled, status_pill
from .tone import Phrase, Toned, words_and_tone
from .web_addresses import web_url
lazy from .freshness import reading_age
lazy from .page_reads import here

if TYPE_CHECKING:
    from django.forms import BaseForm, BoundField

    from .asks import Ask, Standing
    from .entity_links import EntityLink
    from .freshness import Freshness
    from .page_reads import Remedy
    from .pages import PageAction, RowMark, RowOrder
    from .run_evidence import RunEvidence


# The rows from which a table is longer than a card (`DataTable.long`).
LONG_ROWS = 9


def typed(columns: tuple[Field[Any], ...], model: type[Model] | None) -> tuple[Field[Any], ...]:
    """The columns, each that declares no kind given the kind of the field it sorts by."""

    return tuple(column if column.kind else replace(column, kind=field_kind(model, column.sort)) for column in columns)


# Where a value of a cell shows: on its row's line (""), only once the row
# opens ("more"), only in a narrow box ("narrow"), on the line until a
# narrow box lets it go to the open line ("narrow-more"), or as what the row
# means, quiet and wrapped after its title ("gist").
type Shows = Literal["", "more", "narrow", "narrow-more", "gist"]
# What a value is beyond its column's kind: free text, which breaks wherever
# it must ("data"), or what the row means told in words ("prose").
type Role = Literal["", "data", "prose"]


@dataclass(frozen=True, slots=True, init=False)
class StatusMark:
    """A state drawn as ``status_pill`` draws it, given its own arguments,
    which are bound to its signature when the mark is made."""

    parts: tuple[Any, ...]
    options: Mapping[str, Any]

    def __init__(self, *parts: Any, **options: Any) -> None:
        bound = inspect.signature(status_pill).bind(*parts, **options)
        object.__setattr__(self, "parts", tuple(bound.arguments.get("parts", ())))
        given = {name: value for name, value in bound.arguments.items() if name not in ("parts", "data")}
        object.__setattr__(self, "options", {**given, **bound.arguments.get("data", {})})

    @property
    def words(self) -> str:
        """What it says on its line: its words, or nothing for a mark alone."""

        if self.options.get("shown", True) is False:
            return ""
        return prose(*(getattr(part, "label", part) for part in self.parts))

    @property
    def boxed(self) -> bool:
        """Whether it is a box of its own on its line: a state's pill, or a chip."""

        return self.pill or bool(self.options.get("chip"))

    @property
    def pill(self) -> bool:
        """Whether it is drawn as a state's pill, which a column's drop order
        keeps as a state: never words in a tone, a dot's or a chip's name."""

        return pilled(
            self.parts, **{name: self.options[name] for name in ("pill", "chip", "dot", "icon") if name in self.options}
        )

    def __html__(self) -> str:
        return status_pill(*self.parts, **self.options)


class Look(TypedDict, total=False):
    """How a state's words are drawn beside their tone, as ``status_pill`` takes
    it: a ``tip``, a steady ``dot`` or an ``icon`` before them in
    ``ink``, the words ``shown`` or said only aloud, a class, ``data-`` attributes."""

    tip: str
    dot: bool
    icon: str
    ink: Ink
    shown: bool
    css: str
    data: Mapping[str, str]


def _mark(*parts: Any, data: Mapping[str, str] = frozendict(), **options: Any) -> StatusMark:
    return StatusMark(*parts, **options, **{f"data_{name}": value for name, value in data.items()})


@dataclass(frozen=True, slots=True)
class Below:
    """A block its row shows only on its open line: under its label, or,
    with none, whole before the labeled ones. Each line one value, then text
    shown as it was read, each space kept (a diff, a log)."""

    label: str
    lines: tuple[Cell, ...] = ()
    _: KW_ONLY
    readout: str = field(default="", metadata=QUOTED)


@dataclass(frozen=True, slots=True, eq=False)
class Piece:
    """A declared part's partial drawn as a cell's value, given its variables.
    ``words`` are what it says on its line, which the layout reads for its
    length and emptiness, never its drawing."""

    partial: Partial
    context: Mapping[str, Any]
    words: str
    # It draws a field a reader fills in (a select), which fills its column.
    field: bool = False
    # It draws words only its row's open line shows (``row-more``), so its
    # row opens at every width to show them.
    more: bool = False


@display
class Cell:
    """What a cell of a table or a fact says, said once: its value, drawn by what it is (words,
    a link, an entity, a state, a moment, an amount), then what follows it
    on its line and the lines beneath it. Everything the stylesheet reads off
    a cell (its emptiness, its length, whether it names the row or holds a
    control) is known from this before it is drawn."""

    # A record's own text when the cell is a ``readout``, shown as it arrived;
    # or why there is none (``absence``).
    text: str | Absent = field(default="", metadata=quoted_when("readout"))
    url: str = ""
    _: KW_ONLY
    # Leaves HQ. Rendered so the operator knows before clicking, and so the
    # linked page cannot reach back through window.opener.
    external: bool = False
    muted: bool = False
    # A name its line moves whole to the next rather than break inside.
    whole: bool = False
    # An entity mention, rendered through the link builder's answer.
    link: EntityLink | None = None
    # In bold: a word its row stresses. The column that names each row draws
    # its value as the row's name without it (``drawn_tables``).
    name: bool = False
    # It shows nothing at all, not even the empty value's mark: the side of a
    # change its row's record already says.
    blank: bool = False
    # It labels its row in a table with no headings (``th scope="row"``). Under
    # headings the column that names each row heads it, and no table says so (``drawn_tables``).
    header: bool = False
    role: Role = ""
    # Its words as a readout draws them, an identifier in code; or as a line
    # its box cuts, read whole on a press (``{% cell_line %}``).
    readout: bool = False
    cut: bool = False
    # A record's own words in place of ``text``, shown as written, each
    # backticked span code (``code_spans``): a server's own description.
    quoted: str = field(default="", metadata=QUOTED)
    # Words after it, inside its link and its bold: what follows a key that
    # names the row ("and 3 more").
    after: str = ""
    shows: Shows = ""
    # A gist an approval is decided on, never held to its first lines.
    in_full: bool = False
    # Its line is its row's title, bold, each mark after it a box of its own
    # (`row-line`) that wraps whole, as a line holding a gist always is.
    lead: bool = False
    # A moment, drawn as ``when`` draws it in ``form``, or an amount of money.
    moment: datetime | date | None = None
    form: str = ""
    amount: Decimal | None = None
    # How many it stands for, after it: a group's rows, an event's changes.
    count: int | None = None
    # It leads with the toggle that opens the rows folded under its row.
    fold: bool = False
    # What follows it on its line, a run its value leads as the run's first
    # item; then its lines beneath, each one value. Any given with more of its
    # own is opened there (``_open``).
    parts: Listed[Cell] = Listed()
    # Its parts, a dotted run (``drawn_tables._line_run``):
    # the first few size the column, the rest show as far as the line holds.
    fit: bool = False
    lines: tuple[Cell, ...] = ()
    # A field of the page's form the reader fills in, standing in for a value.
    field: BoundField | None = None
    # The value it sorts by on the page, where its words are not it.
    sort: str = ""
    # A state drawn as ``status_pill`` draws it, standing in for its words.
    status: StatusMark | None = None
    # What a press, a focus or a hover shows of it.
    tip: str = ""
    # What a screen reader hears in place of its words ("ending in 1234").
    aloud: str = ""
    # The blocks its row shows only on its open line.
    below: tuple[Below, ...] = ()
    # A declared part drawn as its value.
    piece: Piece | None = None
    # Each ``data-`` attribute a script or a test finds its value by, by its
    # name after ``data-``: on its line's item, else around the value alone.
    # Read-only, since ``field`` here names its field of the page's form.
    data: Mapping[str, str] = frozendict()

    def __post_init__(self) -> None:
        if self.plain:
            return
        held_data(self.data, "A cell")
        values = [
            bool(self.text or self.quoted or self.url or self.link),
            self.moment is not None,
            self.amount is not None,
        ]
        values += [self.status is not None, self.piece is not None]
        if sum(values) + (self.field is not None) > 1:
            raise ValueError("A cell's value is one of words, a moment, an amount, a state, a piece or a field.")
        if any(map(_holds_more, self.parts)) or any(line.lines or line.below for line in self.lines):
            self._open()
        within = (*self.parts, *self.lines, *(line for block in self.below for line in block.lines))
        held = [part.fold or part.field is not None or part.lines or part.below for part in within]
        if any(held) or (self.fit and any(join != "dots" for join, _ in self.parts.joined())):
            raise ValueError(
                "A cell's parts are each one value or its gist's run, a fitted run's dotted, and each of its lines one value and its parts."
            )
        beneath = within[len(self.parts) :]
        apart = (*(self.parts if self.fit else ()), *beneath, *(part for line in beneath for part in line.parts))
        if any(part.shows == "gist" for part in apart):
            raise ValueError("A gist follows the words of its cell's own line, never in a run or a line beneath.")

    def _open(self) -> None:
        """Take what each cell on its line and beneath it holds as its own: what
        follows one there follows on, and its lines and blocks go beneath."""

        each = (*self.parts, *self.lines)
        beneath = [line for part in self.parts for line in part.lines]
        beneath += [one for line in self.lines for one in (replace(line, lines=(), below=()), *line.lines)]
        object.__setattr__(self, "below", (*self.below, *(block for one in each for block in one.below)))
        object.__setattr__(self, "parts", _on_a_line(self.parts))
        object.__setattr__(self, "lines", tuple(beneath))

    @classmethod
    def saying(cls, said: Said) -> Cell:
        """What a declaration answers, drawn by its kind: words, code, a
        commit, a state, a link, a moment, an amount, a figure, a run of
        them, an answer over its reasons, or nothing."""

        match said:
            case Cell():
                return said
            case None:
                return cls()
            case Listed():
                return cls(parts=_run(said))
            case tuple():
                return cls(lines=tuple(map(cls.saying, said)))
            case Answer():
                each = (Below("", tuple(map(cls.saying, said.each))),) if said.each else ()
                return replace(cls.saying(said.lead), lines=tuple(map(cls.saying, said.because)), below=each)
            case Commit():
                return cls(short_commit(said), readout=True).leading_to(said.href)
            case Code():
                return cls(said, readout=True)
            case Linked():
                return cls(str(said)).leading_to(said.href)
            case Toned():
                return cls.state(said)
            case Phrase() if said.tone:
                return cls.toned(said, said.tone)
            case date():
                return cls(moment=said)
            case Decimal():
                return cls(amount=said)
            case int():
                return cls(Figure(f"{said:,}", said))
            case str() | Absent():
                return cls(said)
        # An entity's link: its module reads the registry, which this one stands under.
        return replace(cls.of(said), parts=Listed(*quiet(said.detail), join="spaced"))

    @classmethod
    def opening(cls, said: Said) -> Cell:
        """``said`` where it stands alone, as a fact's value and the words beside
        a heading do: it, or the run it leads, opens on a raised letter."""

        cell = cls.saying(said)
        if cell.parts and replace(cell, parts=Listed()).says_nothing:
            return replace(cell, parts=_opening_run(cell.parts))
        return _cased(cell, as_opening)

    def leading_to(self, url: str) -> Cell:
        """It with its value a link to ``url``, or as it is for none, or where it says nothing."""

        if not url or self.says_nothing:
            return self
        outside = bool(web_url(url))
        if self.status is None:
            return replace(self, url=url, external=outside)
        if outside and not self.status.pill:
            return replace(self, status=None, text=self.status.parts[0], url=url, external=True)
        options = {**self.status.options, "href": url}
        return replace(self, status=StatusMark(*self.status.parts, **options))

    def beside(self, *said: Said) -> Cell:
        """It leading its row's line (``lead``), and what the row says after it
        there: words in the quiet voice, a state or a link as itself, and none
        that says nothing or only says its own words again."""

        own = self.link.label if self.link else str(self.text)
        after = (
            Cell(each, muted=True) if isinstance(each, str) and not getattr(each, "tone", "") else Cell.saying(each)
            for each in said
            if not (isinstance(each, str) and restates(each, own))
        )
        follow = (each for each in after if not each.says_nothing)
        return replace(self, lead=True, parts=Listed(*self.parts, *follow, join="spaced"))

    @property
    def tone(self) -> str:
        """The tone of the words it opens with, their own ink and never the
        text's around them; "" for none."""

        mark = self.status
        lead = mark.parts[0] if mark and mark.parts and mark.options.get("ink") != "context" else self.text
        return words_and_tone(lead)[1] if isinstance(lead, str) else ""

    @classmethod
    def of(cls, link: EntityLink, *, muted: bool = False, name: bool = False) -> Cell:
        """A cell naming one entity, from ``entity_link``."""

        return cls(link.label, link.url, external=link.external, muted=muted, link=link, name=name)

    @classmethod
    def state(cls, state: Toned, url: str = "", **look: Unpack[Look]) -> Cell:
        """A cell saying a subject's state in its own words and tone, a pill,
        leading to ``url`` where it has one."""

        return cls(status=_mark(state, href=url, **look))

    @classmethod
    def toned(cls, text: str, tone: str, url: str = "", **look: Unpack[Look]) -> Cell:
        """Words in a tone, leading to ``url`` where they have one; the missing
        mark for none. A pill only where they are one declared state."""

        said = Phrase(text, tone) if tone and not isinstance(text, Toned) else text
        return cls(status=_mark(said, href=url, **look)) if text else cls()

    @classmethod
    def standing(cls, standing: Standing, *, says_its_work: bool = False) -> Cell | None:
        """How work stands, as every follower of it says it: its word in its
        tone, linked to its page, then what it does; only the linked word
        where the words beside it are that work's own (``says_its_work``),
        and None when that leaves nothing to say."""

        if says_its_work and not standing.url:
            return None
        note = cls(standing.note) if standing.note and not says_its_work else None
        return replace(cls.toned(standing.label, standing.tone, standing.url), parts=Listed(note))

    @classmethod
    def chip(cls, name: str, tip: str = "") -> Cell:
        """A record's name in no tone and its own case."""

        return cls(status=StatusMark(name, chip=True, tip=tip))

    @classmethod
    def reading(
        cls,
        *,
        reading: Freshness | None = None,
        at: datetime | None = None,
        unread: Absent | None = None,
        tried: datetime | None = None,
        muted: bool = False,
        lines: tuple[Cell, ...] = (),
    ) -> Cell:
        """A reading's age as every page words it (``partials/_reading_age.html``):
        of its ``Freshness``, with when a try that failed was made (``tried``), of
        the moment ``at`` it was taken, else why there is none."""

        taken = at or (reading.observed_at if reading else None)
        return cls(
            piece=reading_age(reading, at=at, unread=unread, tried=tried),
            muted=muted,
            sort=str(epoch(taken)) if taken else "",
            lines=lines,
        )

    @classmethod
    def meter(cls, marks: Iterable[Any], label: str) -> Cell:
        """A segment for each of ``marks`` in its tone, named and tipped by
        ``label``, as every meter draws them (``partials/_meter.html``)."""

        return cls(piece=Piece(Partial.METER, {"marks": tuple(marks), "label": label}, words=label))

    @property
    def says_nothing(self) -> bool:
        """Whether it shows nothing: no value, nothing after it, nothing beneath."""

        if isinstance(self.text, Absent):
            return isinstance(self.text, DoesNotApply)
        return (
            not (self.url or self.link or self.quoted or not SAYS_NOTHING.fullmatch(self.text))
            and self.moment is None
            and self.amount is None
            and self.count is None
            and not (self.status and self.status.parts)
            and not (self.piece and not SAYS_NOTHING.fullmatch(self.piece.words))
            and not (self.fold or self.field is not None)
            and all(part.says_nothing for part in (*self.parts, *self.lines))
        )

    @property
    def plain(self) -> bool:
        """Whether it says words and no more: whatever else a cell may declare
        stands at its default, so cells alike but for their words are drawn alike."""

        return type(self.text) in _WORDS and _beyond_words(self) == _NO_MORE_THAN_WORDS

    @property
    def sort_value(self) -> str:
        """What it sorts by on the page (``data-sort``) where that is not its
        words: its declared ``sort``, else a moment's instant, an amount, or the
        number its words say (``Figure``). A cell that says only words, or is a
        row's title, sorts by them as drawn, so it writes nothing."""

        if self.sort or self.says_nothing or self.lead:
            return self.sort
        if self.moment is not None:
            return str(epoch(self.moment))
        if self.amount is not None:
            return str(self.amount)
        drawn = self.status or self.piece
        words = self.text or self.quoted or (drawn.words if drawn else "")
        if (figure := getattr(words, "figure", None)) is not None:
            return str(figure)
        return "" if words else next((said for each in (*self.parts, *self.lines) if (said := each.sort_value)), "")


def _holds_more(part: Cell) -> bool:
    """Whether a part of a line is more than one value, or its gist's run."""

    return bool(part.lines or part.below or (part.parts and part.shows != "gist"))


def _on_a_line(run: Listed[Cell]) -> Listed[Cell]:
    """``run`` with each part one value, those that followed it a run it leads."""

    def one(part: Cell | Listed[Cell]) -> Cell | Listed[Cell]:
        if isinstance(part, Listed):
            return _on_a_line(part)
        if not _holds_more(part):
            return part
        if part.shows == "gist":
            return replace(part, lines=(), below=())
        value = replace(part, parts=Listed(), lines=(), below=())
        return Listed(None if value.says_nothing else value, part.parts, join=part.parts.join)

    return Listed(*map(one, run.items), join=run.join)


# The words drawn as written wherever they stand; a ``Phrase`` or an ``Age`` opens on a capital.
_WORDS = frozenset({str, Figure, Code, Quoted})
# What a plain cell declares beside its words: that it heads or names its row, and its role.
_BEYOND_WORDS = tuple(each for each in fields(Cell) if each.name not in ("text", "name", "header", "role"))
_beyond_words = attrgetter(*(each.name for each in _BEYOND_WORDS))
_NO_MORE_THAN_WORDS = tuple(each.default for each in _BEYOND_WORDS)

# What a declaration may answer for one value (``Cell.saying``).
type Said = Cell | Answer | tuple[Said, ...] | Listed[Any] | EntityLink | Absent | str | date | Decimal | int | None


def _cased(cell: Cell, said_as: Callable[[Any], Any]) -> Cell:
    """A value with its first letter as its place on a line takes it
    (``said_as``), where its words are HQ's own: a name, a link, a pill, code
    or a quotation is as written."""

    mark = cell.status
    words = mark.parts[0] if mark else cell.text
    if cell.url or cell.link or cell.name or cell.readout or (mark and (mark.pill or mark.options.get("chip"))):
        return cell
    if cell.piece:
        # Its partial, told its place, words itself.
        later = {"later": True} if said_as is as_later else {}
        return replace(cell, piece=replace(cell.piece, context={**cell.piece.context, **later}))
    said = said_as(words)
    return replace(cell, status=StatusMark(said, *mark.parts[1:], **mark.options)) if mark else replace(cell, text=said)


def _opening_run(run: Listed[Cell]) -> Listed[Cell]:
    first, *rest = run.items
    return Listed(_opening_run(first) if isinstance(first, Listed) else Cell.opening(first), *rest, join=run.join)


def _names(said: Any) -> bool:
    """Whether a part of a run is a thing it names: a link or an identifier."""

    cell = Cell.saying(said) if not isinstance(said, Listed) else Cell()
    return bool(cell.url or cell.link or cell.readout)


def _run(said: Listed[Any], *, opens: bool = True) -> Listed[Cell]:
    """A run of values, each drawn by its kind, a run inside it one of its
    own; one that says nothing is left out, and each after the first is lowered."""

    kept: list[Cell | Listed[Cell]] = []
    names = said.join == "spaced" and any(_names(each) for each in said.items)
    for each in said.items:
        first = opens and not kept
        if isinstance(each, Listed):
            if inner := _run(each, opens=first).items:
                kept.append(Listed(*inner, join=each.join))
        elif not (cell := Cell.saying(each)).says_nothing:
            # HQ's words that join a thing to its line are quieter than the thing.
            joins = names and type(each) is str and each[:1].islower()
            itself = replace(cell, muted=cell.muted or joins)
            kept.append(itself if first else _cased(itself, as_later))
    return Listed(*kept, join=said.join)


def labeled(pairs: Iterable[tuple[str, Said]]) -> Cell:
    """Several values, each after its label, the labels in one column: a machine's address on each network."""

    return Cell(lines=tuple(Cell(label, header=True, parts=_run(Listed(said))) for label, said in pairs))


def links(things: Iterable[EntityLink]) -> Cell:
    """Each thing's link on one line, a dot between each."""

    return Cell(parts=Listed(*map(Cell.of, things)))


def codes(names: Iterable[str | EntityLink]) -> Cell:
    """Identifiers on one line, each in the box code is drawn in, which says
    where it ends; one that is an entity's links to it."""

    said = (
        Cell.saying(Code(each)) if isinstance(each, str) else replace(Cell.of(each), readout=True) for each in names
    )
    return Cell(parts=Listed(*said, join="spaced"))


def names(each: Iterable[str]) -> Listed[Cell]:
    """Names in the muted voice, a comma between them, their line breaking only between two."""

    *first, last = each or ("",)
    said = (*(Cell(name, muted=True, whole=True, after=",") for name in first), Cell(last, muted=True, whole=True))
    return Listed(*(cell for cell in said if cell.text), join="spaced")


def quiet(text: str) -> tuple[Cell, ...]:
    """A muted note beneath a value, or after it in a run, or none where it says nothing."""

    return (Cell(text, muted=True),) if text else ()


@display
class RowEditor:
    """A row's editor (``{% row_editor %}``): the form the view declares for the
    table's editors, the row's key, the words of the press that opens it, where
    it posts, its button's words, the row's values by field name, and whether
    that press is what the row asks for."""

    form: BaseForm
    key: int | UUID | str = field(metadata=QUOTED)
    label: str
    action: str
    verb: str
    _: KW_ONLY
    initial: Mapping[str, Any] = field(default_factory=dict)
    primary: bool = False


@dataclass(frozen=True, slots=True)
class Field[R = Any]:
    """One fact of a record of type ``R``, declared once beside its read: what
    it is called and what it says of a record, or nothing. A list draws it as
    a column and the record's page as a fact (``facts``)."""

    # Left blank for a column of a row's controls, which shows no heading and
    # is named "Actions" to a screen reader.
    label: str
    # What it says; None for a column whose rows are built whole.
    value: Callable[[R], Said] | None = None
    _: KW_ONLY
    # What it says in a column too narrow for the whole of it.
    brief: Callable[[R], Said] | None = None
    # The mark before its label as a fact of a band, and what a hover over it says.
    icon: str = ""
    # The sort of its list a column is ordered by if it sorts, which the list
    # read declares both ways (``ListSort.both``).
    sort: str = ""
    # Classes for the heading. ``key-col`` keeps the column at every width;
    # what a narrow box lets go is listed when a row is expanded.
    css: str = ""
    # One of ``COLUMN_KINDS``; left empty, it follows from ``css``, else from
    # the model field the column sorts by (``typed``), so a list declares it
    # only where neither says.
    kind: str = ""
    # The order a narrow table lets the column go in, 1 first; 0 keeps it.
    # Never on the column that names the row or on a key column.
    drop: int = 0
    # In a column it is held to a line or two, whole on a press.
    cut: bool = False
    # In a column it is said in the muted voice, beside what the row is read for.
    quiet: bool = False
    # Its heading unseen, its words still said to a screen reader.
    hidden: bool = False
    # False for a column whose values have no order, such as prose, in a
    # table whose other columns sort on the page.
    sorts: bool = True
    # What a hover over its heading says of it (an agent's client).
    title: str = ""
    # The tools that fill it, by connection provider or by a kind one reads: a
    # table draws the column where the install has one (``page_reads.here``).
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", column_kind(self.kind, self.css, otherwise=""))
        check_drop(self.drop, self.css, self.label)

    def fact(self, record: R) -> Fact:
        """What ``record``'s page says of it."""

        return Fact(self.label, self.value(record) if self.value else None, icon=self.icon)

    def cell(self, record: R) -> Cell:
        """What a column says of ``record``."""

        said = self.brief or self.value
        if said is None:
            raise TypeError(f"The column {self.label!r} says nothing of a record: its rows are built whole.")
        cell = Cell.saying(said(record))
        cell = replace(cell, muted=True) if self.quiet else cell
        return replace(cell, cut=True) if self.cut and not cell.says_nothing else cell


# A ``data-`` attribute's name after ``data-``.
_DATA_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def held_data(data: Mapping[str, str], whose: str) -> None:
    """Refuse a ``data-`` attribute whose name an attribute cannot hold, so
    every declaration's names are written as they are."""

    if not all(_DATA_NAME.fullmatch(name) for name in data):
        raise ValueError(f"{whose}'s data names are lowercase words joined by hyphens, never {sorted(data)!r}.")


@display
class Fact:
    """A label, its value, and what is said under it. A figure that counts
    things takes a ``Counted`` as its label and no value: both are drawn from it."""

    label: str | Counted
    value: Said = field(default=None, metadata=QUOTED)
    # Said under the value, a line each.
    detail: Said | tuple[Said, ...] = field(default=(), metadata=QUOTED)
    # The page its value opens.
    url: str = ""
    _: KW_ONLY
    # A mark before the label, by its symbol in ``static/img/icons.svg``.
    icon: str = ""
    # What the value looks like beside it, or, under it, the parts it is made of.
    drawing: Dots | Trend | AllocationBar | None = None
    # What pointing at it says, where its cell holds only a word or two of it.
    tip: str = ""
    # What may be asked of it, under the value.
    press: PageAction | tuple[PageAction, ...] | None = None
    # All of it as the one value it is drawn from.
    said: Cell = field(init=False, default=Cell())
    # Nothing counted, drawn quiet.
    is_zero: bool = False
    # What the panel its value opens is found by, where a refresh draws it again.
    id: str = ""
    # Each ``data-`` attribute a script or a test finds it by.
    data: Mapping[str, str] = frozendict()
    # Lines that take a list's whole row however many they are, as several
    # values do: what is one line on one record is ten on another.
    own_row: bool = False

    @property
    def presses(self) -> tuple[PageAction, ...]:
        return self.press if isinstance(self.press, tuple) else (self.press,) if self.press else ()

    def __post_init__(self) -> None:
        held_data(self.data, "A fact")
        if isinstance(count := self.label, Counted):
            if self.value:
                raise ValueError("A fact counting things takes its figure from its Counted, and no value.")
            object.__setattr__(self, "label", count.words)
            object.__setattr__(self, "value", Figure(count.figure, count.count))
            object.__setattr__(self, "is_zero", self.is_zero or not count.count)
        elif type(self.value) is int and not self.value:
            object.__setattr__(self, "is_zero", True)
        # A state is its words in its tone beside its label; a pill is a ``Cell.state``.
        value = Phrase(self.value.label, self.value.tone) if isinstance(self.value, Toned) else self.value
        said = Cell.opening(Cell.saying(value).leading_to(self.url))
        under = self.detail if isinstance(self.detail, tuple) else (self.detail,)
        lines = (*said.lines, *(line for each in under if not (line := Cell.saying(each)).says_nothing))
        object.__setattr__(self, "said", replace(said, lines=lines))


def facts[R](record: R, *fields: Field[R]) -> tuple[Fact, ...]:
    """Each of ``fields`` as ``record``'s page says it."""

    return tuple(each.fact(record) for each in fields)


@dataclass(frozen=True, slots=True)
class Row:
    """One row: its cells, what may be done to its record, the run evidence its
    open line shows, its tick-box's key in a table whose rows are selected
    together, and how it folds: the id the rows folded under it name
    (``folds``), or the id of the row or group it is folded under."""

    cells: tuple[Cell, ...]
    _: KW_ONLY
    actions: tuple[PageAction | Ask, ...] = ()
    # Its editor: the press that opens it first of its actions, its form on its open line.
    editor: RowEditor | None = None
    evidence: RunEvidence | None = None
    key: int | UUID | str | None = None
    folds: str = ""
    folded: str = ""
    # A row that asks to be read first, a message not yet read.
    emphasized: bool = False
    # Its one cell spans every column: the count of a fold's rest.
    across: bool = False
    # It names the family of rows folded under it, which are counted in its place.
    heads: bool = False
    # Its id, which a link to the row names, and each ``data-`` attribute a
    # script finds it by, by its name after ``data-``.
    id: str = ""
    data: Mapping[str, str] = field(default_factory=dict)
    # The reader's own mark on its record and the pair that moves it in the
    # reader's order, first of its controls (``partials/_row_actions.html``).
    mark: RowMark | None = None
    order: RowOrder | None = None
    # The reader's own way to set it aside, last of its controls.
    put_away: PageAction | None = None
    # Work a press asks for now, each after its actions (``partials/_ask.html``).
    asks: tuple[Ask, ...] = ()
    # It asks to be weighed first, washed in the attention tone: a change
    # that lets a record do more.
    attention: bool = False

    def __post_init__(self) -> None:
        held_data(self.data, "A row")

    @property
    def plain(self) -> bool:
        """Whether it is its cells and no more, each of them plain."""

        return _beyond_cells(self) == _NO_MORE_THAN_CELLS and all(cell.plain for cell in self.cells)

    @property
    def controls(self) -> bool:
        """Whether it ends with a cell of controls."""

        return bool(self.actions or self.editor or self.mark or self.order or self.put_away or self.asks)


_beyond_cells = attrgetter(*(each.name for each in fields(Row) if each.name != "cells"))
_NO_MORE_THAN_CELLS = _beyond_cells(Row(()))


@dataclass(frozen=True, slots=True)
class Group:
    """Rows under one heading (``partials/_row_group.html``): its name, whether
    it says how many it holds, the id its rows fold under when it starts folded
    away, the page they are dealt with on together, and whether a reader should
    weigh it first."""

    label: str
    rows: tuple[Row, ...]
    _: KW_ONLY
    # Its heading says how many things its rows show (``things``), or, given
    # them, how many of those are what is counted.
    counted: bool | tuple[Any, ...] = False
    # What holds for its rows alike, said once beside its name.
    shares: Listed[Cell] = field(default_factory=Listed)
    folds: str = ""
    href: str = ""
    attention: bool = False
    # Its body's id and each ``data-`` attribute a script finds it by, as a row's are.
    id: str = ""
    data: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        held_data(self.data, "A group")

    @property
    def things(self) -> tuple[Row, ...]:
        """The rows that each show a thing: every row but the count of a fold's
        rest and the name of a family, whose own rows are counted instead."""

        return tuple(row for row in self.rows if not (row.across or row.heads))

    @property
    def count(self) -> int | None:
        """What its heading counts, when it counts."""

        return len(self.things if self.counted is True else self.counted) if self.counted else None

    @property
    def says_more(self) -> bool:
        """Whether its heading says more than its rows do, alone in its table:
        a name that is not only their count, where they are dealt with, a
        weight, or the fold it opens."""

        return not self.counted or bool(self.href or self.attention or self.folds or self.shares)


# What would fill an empty table: the connection that reads it, or its page's own lead action.
type Filling = Remedy | PageAction | None


class Region(TypedDict, total=False):
    """The box a table stands in (``data_table``'s rules): what ``DataTable(region=)`` takes."""

    css: Annotated[str, Describe("The classes of where it stands.")]
    chart: Annotated[bool, Describe("A chart's table, read whole in the chart's order and scrolled.")]
    pane: Annotated[bool, Describe("A box of its own height, which scrolls.")]
    empty: Annotated[str, Describe("With no rows, what is missing.")]
    why: Annotated[str, Describe("With no rows, a sentence beside it.")]
    # Asked only while the table is empty, so one that reads the database may be handed uncalled.
    remedy: Annotated[Filling | Callable[[], Filling], Describe("With no rows, what would fill it.")]
    action_url: Annotated[str, Describe("With no rows, where the link that fills it leads.")]
    action_label: Annotated[str, Describe("That link's label.")]
    filtered: Annotated[bool, Describe("Its own search narrows it, so no rows says nothing matches.")]


# Each of a box's options where a table names none.
_UNBOXED: Region = {
    "css": "",
    "chart": False,
    "pane": False,
    "empty": "",
    "why": "",
    "remedy": None,
    "action_url": "",
    "action_label": "",
    "filtered": False,
}


def _plain(cell: Cell) -> bool:
    """Whether a cell is one word or pill alone, which a line above a table
    can say for every row: nothing after it, beneath it or behind a press."""

    return (
        (bool(cell.text) or cell.status is not None)
        and not cell.says_nothing
        and not (cell.url or cell.link or cell.parts or cell.lines or cell.below or cell.fold or cell.tip)
        and not (cell.status and cell.status.options.get("href"))
        and not isinstance(cell.text, Absent)
        and cell.count is None
    )


@dataclass(frozen=True, slots=True)
class DataTable:
    """A table drawn whole by ``{% data_table %}``: its columns, each of which
    the region lets leave a narrow box by its rank or its own rule
    (``table_layout``), then its rows, or its groups of rows. A list
    its server sorts names the sort it stands in (``sorted_by``), and its
    headings sort there; any other table sorts on the page."""

    label: str
    columns: tuple[Field[Any], ...]
    rows: tuple[Row, ...] = ()
    _: KW_ONLY
    groups: tuple[Group, ...] = ()
    selectable: bool = False
    sorted_by: str | None = None
    # Its rows stand in an order of their own, which no heading changes.
    keeps_order: bool = False
    # False for a table whose rows are the rest of what a part says
    # (Notifications, a short list of records): no heading names its columns, so a
    # value a row does not have is left out rather than marked missing.
    headed: bool = True
    # The row of its totals, drawn last, in its ``tfoot``.
    footer: Row | None = None
    # What holds for every row (how its figures were reckoned), said once
    # beneath them rather than in each row.
    note: str = ""
    # What its box takes beside its label (``Region``): where it stands, and
    # what it says with no rows.
    region: Region = field(default_factory=Region)
    # Each ``data-`` attribute a script or a test finds the table by, by its
    # name after ``data-``, as a row's are.
    data: Mapping[str, str] = field(default_factory=dict)
    # In a table of one column with no headings (Notifications), each row's
    # controls end its line, after its words, rather than standing in a
    # column shared down the table: a row is one line of words and presses at
    # every width, and a fold that opens moves no other row.
    controls_per_row: bool = False
    # Each column as wide as its values, the room past them left at the
    # row's end rather than given to the column that names the rows: a
    # table of a few short values (a change's fields), each read beside its name.
    packed: bool = False
    # Each column of states whose every row says the same, as its heading where
    # words alone need it ("TTL:") and that one value: said once above the rows,
    # its column gone. Found by the table itself (``_share``), and kept by a copy
    # (``replace``).
    shared: tuple[tuple[str, Cell], ...] = ()
    # Whether any row ends with a cell of controls, so every row keeps that
    # column: found once, since each drawn row asks it.
    has_actions: bool = field(init=False, default=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        held_data(self.data, "A table")
        if self.controls_per_row and (self.headed or len(self.columns) != 1):
            raise ValueError("Only a table of one column with no headings draws its rows' controls in their line.")
        if self.rows and self.groups:
            raise ValueError("A table holds rows or groups of them, not both.")
        # A column leaves by its place, so a total stands under its own heading only with a cell for each.
        if self.footer is not None and len(self.footer.cells) != len(self.columns):
            raise ValueError(f"{self.label!r} totals {len(self.footer.cells)} of its {len(self.columns)} columns.")
        self._leave_out({at for at, column in enumerate(self.columns) if column.tools and not here(column.tools)})
        self._share()
        held = not self.controls_per_row and any(row.controls for group in self.bodies for row in group.rows)
        object.__setattr__(self, "has_actions", held)
        # A column past its grid's last track would be drawn over that one.
        if (drawn := len(self.columns) + self.has_actions) > TRACKS:
            raise ValueError(f"{self.label!r} draws {drawn} columns; a table holds {TRACKS}, its controls among them.")
        object.__setattr__(self, "columns", self._dated())
        if unknown := self.region.keys() - _UNBOXED.keys():
            raise TypeError(f"A table's box takes no {', '.join(sorted(unknown))}.")
        object.__setattr__(self, "region", {**_UNBOXED, **self.region})

    @classmethod
    def of(cls, label: str, columns: tuple[Field[Any], ...], records: Iterable[Any], **options: Any) -> DataTable:
        """The table of ``records``, each cell the one its column declares."""

        return cls(label, columns, tuple(Row(tuple(c.cell(r) for c in columns if c.value)) for r in records), **options)

    @property
    def things(self) -> tuple[Row, ...]:
        """The rows that each show a thing, in every group (``Group.things``)."""

        return tuple(row for group in self.bodies for row in group.things)

    @property
    def long(self) -> bool:
        """Whether it outgrows a card of facts beside it: a page cannot compare
        two cards' heights, so its rows stand for its own. A short list (no
        headings) is a card's own size."""

        return self.headed and len(self.things) >= LONG_ROWS

    @property
    def bodies(self) -> tuple[Group, ...]:
        """Its groups, or its rows as one group with no heading. A lone group's
        heading stands only where it says more than its rows."""

        match self.groups:
            case ():
                return (Group("", self.rows),)
            case (group,) if not group.says_more:
                return (replace(group, label=""),)
        return self.groups

    def _share(self) -> None:
        """Say once above the rows each state every row of two or more says
        alike, and drop its column, so a column never repeats one word down
        the table. Only a headed column past the one naming the row, of states
        or pills and never figures, whose value is one plain word or pill. A
        mark says what it is a state of; words alone need their heading
        ("All 13 · TTL: 1 hour")."""

        things = self.things
        width = len(self.columns)
        if not self.headed or len(things) < 2 or any(len(row.cells) != width for row in things):
            return
        alike = {
            at: first
            for at, column in enumerate(self.columns)
            if at and _plain(first := things[0].cells[at]) and column.kind != "numeric"
            if column.kind == "status" or first.status
            if all(row.cells[at] == first for row in things)
        }
        if not alike:
            return
        found = tuple(
            ("" if cell.status or not label else f"{label}:", cell)
            for at, cell in alike.items()
            for label in [self.columns[at].label]
        )
        object.__setattr__(self, "shared", (*self.shared, *found))
        self._leave_out(alike)

    def _leave_out(self, places: Collection[int]) -> None:
        """Drop the columns at ``places``, with each row's cell of them."""

        if not places:
            return
        width = len(self.columns)

        def kept(row: Row) -> Row:
            if row.across or len(row.cells) != width:
                return row
            return replace(row, cells=tuple(cell for at, cell in enumerate(row.cells) if at not in places))

        object.__setattr__(self, "columns", tuple(c for at, c in enumerate(self.columns) if at not in places))
        object.__setattr__(self, "rows", tuple(map(kept, self.rows)))
        object.__setattr__(self, "groups", tuple(replace(g, rows=tuple(map(kept, g.rows))) for g in self.groups))
        if self.footer is not None:
            object.__setattr__(self, "footer", kept(self.footer))

    def _dated(self) -> tuple[Field[Any], ...]:
        """Its columns, each whose rows each say a moment or nothing marked a
        date (``date-col``), which a row keeps as it keeps its state."""

        rows = [row for group in self.bodies for row in group.rows if not row.across]

        def dated(at: int) -> bool:
            cells = [row.cells[at] for row in rows if at < len(row.cells)]
            return any(cell.moment for cell in cells) and all(cell.moment or cell.says_nothing for cell in cells)

        return tuple(
            column
            if "date-col" in column.css.split() or not dated(at)
            else replace(column, css=f"{column.css} date-col".strip())
            for at, column in enumerate(self.columns)
        )
