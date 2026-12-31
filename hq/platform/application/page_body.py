"""A page's body as its view returns it: its sections, each a heading and what
stands under it. How each is drawn (``section_tags``) and which share a
row (``arranged``) follow from what it holds, so a page says neither."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import date
from hashlib import blake2s
from itertools import groupby
from statistics import median
from typing import TYPE_CHECKING, Any, Literal, TypeIs

from django.utils.text import slugify

from .absence import Absent
from .history import HistoryGroup
from .linked import Linked
from .pieces import Partial
from .tables import Cell, DataTable, Fact, Field, Filling, Piece, Row, Said
from .ui import PAGE_SECTION_ID
lazy from .pages import told_now

if TYPE_CHECKING:
    from django.forms import BaseForm

    from .approval_review import ChangePreview
    from .asks import Ask
    from .findings.told import Told
    from .history import HistoryLine
    from .pages import PageAction
    from .path_chart import PathChart
    from .path_model import Route
    from .sequence_steps import Sequence
    from .standards import CheckResult
    from .ui import LineChart, StackedBarChart

# The columns from which a table takes the whole row of a flow (layout.css,
# `.section-flow`); test_page_body holds the two to one.
ROW_COLUMNS = 4
# The characters past which what a row says beside its name is longer than a line of words.
LONG = 48


@dataclass(frozen=True, slots=True)
class Band:
    """The few facts that sum up what a page or a section is about, each a cell;
    ``large`` for the headline figures a page is read for, ``lead`` for those
    beside the drawing they sum up, ``line`` for counts read along one line."""

    facts: tuple[Fact, ...]
    size: Literal["regular", "large", "lead", "line"] = "regular"
    _: KW_ONLY

    def __post_init__(self) -> None:
        # A figure sums up the list it opens, so it is told to whoever that list opens to.
        object.__setattr__(self, "facts", tuple(each for each in self.facts if told_now(each.url)))


@dataclass(frozen=True, slots=True)
class Choice:
    """One view a ``Switch`` leads to: a figure beside it, nought included, a
    quiet word after its own and a symbol before them."""

    label: str
    url: str
    current: bool = False
    count: int | None = None
    note: str = ""
    mark: str = ""


@dataclass(frozen=True, slots=True)
class Switch:
    """A row of links to the same view, the current one marked, named by what it switches between."""

    label: str
    choices: tuple[Choice, ...]


@dataclass(frozen=True, slots=True)
class History:
    """Audit events, drawn as the audit log draws them, who did each left out
    where ``hide_who``, or where its reader may not read the audit log."""

    lines: tuple[HistoryLine, ...] = ()
    hide_who: bool = False
    # The audit log narrowed to all of them, linked beneath.
    whole: str = ""
    # Its lines under a heading each, where they are given so.
    groups: tuple[HistoryGroup, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "groups", self.groups or (HistoryGroup(self.lines),))
        object.__setattr__(self, "lines", tuple(line for group in self.groups for line in group.lines))


@dataclass(frozen=True, slots=True)
class Steps:
    """A workflow's way, step by step; ``offered`` are the presses the page's
    head already holds, so its person's step is its title alone."""

    of: Sequence
    offered: tuple[PageAction, ...] = ()


@dataclass(frozen=True, slots=True)
class Readout:
    """Text shown as it was read, each space kept: a traceback, a file, what a task wrote."""

    text: str


@dataclass(frozen=True, slots=True)
class Words:
    """A record's own free text, the names HQ knows in it linked."""

    text: str


@dataclass(frozen=True, slots=True)
class Notice:
    """What needs saying before what it is over, in its tone, and the presses
    that answer it: words, or a paragraph for each of several."""

    title: str
    said: Said
    presses: tuple[PageAction | Ask | None, ...] = ()
    _: KW_ONLY
    tone: Literal["warning", "info", "success", "error"] = "warning"


@dataclass(frozen=True, slots=True)
class Way:
    """A route as its stops, from where a request starts to where it ends."""

    route: Route


@dataclass(frozen=True, slots=True)
class Checks:
    """Checks read down, each opening to why it stands so."""

    results: tuple[CheckResult, ...]


@dataclass(frozen=True, slots=True)
class Change:
    """What a change does, before and after, under its section's heading."""

    of: ChangePreview


@dataclass(frozen=True, slots=True)
class Asked:
    """What a fold holds that is read only once it is opened, by the name the
    page answers it alone under (``PageMixin.asked``)."""

    name: str
    # What it holds, None until it is read.
    body: Body | tuple[Body, ...] | None = None
    # Until then, the words that ask for it, and what is said when it can't be read.
    words: str = ""
    failure: str = ""
    # What its section's heading counts before it is read.
    counts: tuple[Cell | Row, ...] | None = None

    @property
    def bodies(self) -> tuple[Body, ...]:
        """Each body it holds, in order; none until it is read."""

        return () if self.body is None else _held(self.body)


@dataclass(frozen=True, slots=True)
class Problems:
    """Where a page draws what is open about its thing, where that is neither
    first nor under the band it opens with."""


@dataclass(frozen=True, slots=True)
class Empty:
    """What is missing, said in its place, and what would fill it: for one
    standing on its page rather than in a section, what fills the page (``Page.remedy``)."""

    said: str | Absent
    _: KW_ONLY
    why: str = ""
    remedy: Filling = None


@dataclass(frozen=True, slots=True)
class Form:
    """A form and the row that closes it: its verb, the way out (``cancel``),
    and what sending it does (``note``). One that asks rather than writes is
    sent by GET."""

    of: BaseForm
    verb: str
    _: KW_ONLY
    cancel: str = ""
    note: str = ""
    method: Literal["post", "get"] = "post"
    # The template of its fields, where they are more than the form's own loop.
    fields: str = ""
    # Where it is sent, the page itself unless named.
    action: str = ""
    # The ``data-`` attribute it is found by; "" for none.
    hook: str = ""
    # What stands in it for its fields: tables whose cells are its controls.
    holds: tuple[Body, ...] = ()
    # Whether its closing row stays in view once something changed, for a long form.
    bar: bool = False
    # The press it makes, which stands refused in its verb's place where nothing it holds would be taken.
    submit: PageAction | None = None
    # The field a switch sets, and each value it may be set to with the words that press it.
    switch: tuple[str, tuple[tuple[str, str], ...]] = ("", ())


@dataclass(frozen=True, slots=True)
class Confirm:
    """What a press that cannot be taken back does, said before it is made, and
    the way back (``cancel``). The press is None for a reader who may not make
    it, or where nothing may."""

    said: tuple[Body, ...]
    press: PageAction | Ask | None
    cancel: str
    _: KW_ONLY
    # The fields sent with the press, each joined to its form by its own ``form``.
    asks: BaseForm | None = None


@dataclass(frozen=True, slots=True)
class Select:
    """One choice a filter bar sends: the name it is sent as, its options, the
    one chosen, and what its "Any" offers all of, "" for one that picks rather
    than narrows."""

    name: str
    options: Iterable[object]
    chosen: object
    label: str
    every: str = ""


@dataclass(frozen=True, slots=True)
class Filters:
    """What a page asks of what it lists, over it: its selects and its search,
    how many of ``total`` show, and ``clear``, the page with nothing narrowed."""

    selects: tuple[Select, ...] = ()
    clear: str = ""
    filtered: bool = False
    shown: int | None = None
    total: int | None = None
    # The words its search is named by; "" for a list no words narrow.
    search: str = ""
    query: str = ""
    # Whether the page is opened to ask it: its search takes the keyboard.
    asks: bool = False
    # What the page says of those shown, after how many.
    says: Said = None
    # The query's other fields, each sent again as it stands.
    keep: Mapping[str, str] = field(default_factory=dict)


# What stands under a heading: the facts of one thing, or one of these. A
# ``Piece`` is a real drawing, made by the typed function beside its part.
type Body = (
    tuple[Fact, ...]
    | Band
    | Switch
    | DataTable
    | History
    | Steps
    | Way
    | Checks
    | Change
    | Asked
    | Readout
    | Words
    | Notice
    | Empty
    | Form
    | Cell
    | Piece
    | Section
)


def _are_facts(body: Body | tuple[Body, ...]) -> TypeIs[tuple[Fact, ...]]:
    return isinstance(body, tuple) and all(isinstance(each, Fact) for each in body)


def _held(body: Body | tuple[Body, ...]) -> tuple[Body, ...]:
    return (body,) if not isinstance(body, tuple) or _are_facts(body) else body


def _derived_id(heading: str) -> str:
    """The id a section takes from its heading, whatever was typed or read into
    it: its words from their first letter ("1Password"), as ``PAGE_SECTION_ID``
    takes them, or a digest of it where none is in Latin letters. Headings
    alike on one page are numbered as they are drawn (``unique_id``)."""

    said = slugify(heading.replace("_", "-")).lstrip("-0123456789")
    return said or f"section-{blake2s(heading.encode(), digest_size=6).hexdigest()}"


@dataclass(frozen=True, slots=True)
class Section:
    """One part of a page: its heading, and its body or several, one under
    another. One whose body says nothing is not drawn, nor one whose rows are
    the latest of a list (``more``) its reader may not open."""

    heading: str
    body: Body | tuple[Body, ...]
    _: KW_ONLY
    # The day it is of, after its heading or in its place, said as ``when`` says.
    moment: date | None = None
    when: Literal["", "day", "month"] = ""
    # What a link or another section names it by, where that is not its heading's.
    id: str = ""
    # Reference beside what the page is opened for, drawn closed.
    folded: bool = False
    # A fold drawn open, which its reader may close.
    opened: bool = False
    # False where its rows are the first few of more, which a count would say
    # were all; the things themselves where its rows are not what is counted.
    counted: bool | tuple[Any, ...] = True
    # The way to everything its rows are the latest of ("All runs").
    more: Linked | None = None
    # A line under its heading.
    lede: str = ""
    # Said beside its heading.
    aside: Said = None
    # What may be asked of it, beside its heading; one its reader may not press is None.
    presses: tuple[PageAction | Ask | None, ...] = ()
    # What is rarely asked of it, behind the menu that ends its presses.
    menu: tuple[PageAction, ...] = ()
    # What is open about this part of the page's thing, drawn over its body;
    # None where nothing is ever filed here.
    problems: tuple[Told, ...] | None = None
    # The reading kinds whose records it lists, so a page leaves those out of
    # its Relationships rather than saying them twice.
    renders: tuple[str, ...] = ()
    # The read set (``derived_inputs``) it is drawn again from as a change to
    # it commits, while what it shows has yet to end; "" for none.
    follows: str = ""
    # The ``data-`` attribute a script finds it by; "" for none.
    hook: str = ""
    # Whether a link in it that opens its page again is answered in its place
    # alone, as its page's ``regions`` builds it, in the address's own entry.
    turns: bool = False
    # Whether it answers what the page's form holds, asked again as its fields
    # change; "nothing" where that would change nothing, so the form is not sent.
    # With nothing to say yet it keeps its place, undrawn.
    asks: bool | Literal["nothing"] = False
    # Each body under its heading that says something, in order.
    bodies: tuple[Body, ...] = field(init=False)

    def __post_init__(self) -> None:
        if not self.heading.strip() and self.moment is None:
            raise ValueError("A section's heading says what it holds.")
        if self.opened and not self.folded:
            raise ValueError(f"{self.heading!r} is no fold, so it is never drawn open.")
        held = _held(self.body)
        named = (replace(b, label=self.heading) if isinstance(b, DataTable) and not b.label else b for b in held)
        told = self.more is None or told_now(self.more.href)
        object.__setattr__(self, "bodies", tuple(body for body in named if told and _says(body)))
        object.__setattr__(self, "id", self.id or _derived_id(self.heading))
        if not PAGE_SECTION_ID.fullmatch(self.id):
            raise ValueError(f"{self.id!r} is no id of a page's section.")

    @property
    def sums_up(self) -> bool:
        """Whether it is a thing's facts or its band alone, its head its heading and
        no more, which the title of a page it opens already says, or it opens on an
        account, whose own name is its title. A fold is opened by its heading."""

        beside = (
            self.folded
            or self.more
            or self.lede
            or any(self.presses)
            or self.menu
            or not Cell.saying(self.aside).says_nothing
        )
        account = any(isinstance(each, Piece) and each.partial is Partial.IDENTITY for each in self.bodies[:1])
        return not beside and (account or isinstance(self.body, Band) or _are_facts(self.body))

    @property
    def names_itself(self) -> bool:
        """Whether its heading is only said aloud: a line of counts, each with its
        name, or the first rows of Notifications its page's head counts."""

        match self.bodies:
            case (Band(size="line"),) | (Piece(partial=Partial.NOTIFICATIONS, context={"glance": True}),):
                return True
        return False

    @property
    def counts(self) -> tuple[Any, ...] | None:
        """What its heading counts: the rows of the one list it is, or the names of its run, facts under it or none."""

        if isinstance(self.counted, tuple):
            return self.counted
        match self.bodies if self.counted else ():
            case (Cell(fit=True) as names,) | (Cell(fit=True) as names, tuple()):
                return tuple(names.parts)
            case (DataTable(groups=()) as table,):
                return table.things
            case (History(groups=(group,)),):
                return group.lines
            case (Asked() as asked,):
                return asked.counts
            case (Change(of=preview),):
                return preview.moves
        return None

    @property
    def spans_row(self) -> bool:
        """Whether it takes a whole row: a fold, a body that reads across one, as many
        parts of its own as fill one, or a part problems are filed under, so none moves
        as one opens or clears."""

        return (
            self.folded
            or self.problems is not None
            or any(map(_reads_across, self.bodies))
            or sum(isinstance(body, Section) for body in self.bodies) >= ROW_COLUMNS
        )


@dataclass(frozen=True, slots=True)
class Split:
    """What a page is opened for with narrower sections beside it, under it where the room is short."""

    main: Section | Piece
    beside: tuple[Section, ...]


# What a page is made of, in the order it is read: its sections, what stands
# between them, a choice of its view, a value alone, drawn as a quiet line, the one
# table or form a page is, with what narrows it, or what it lacks, and a real drawing.
type Part = Section | Split | Problems | Switch | Notice | Filters | DataTable | Form | Confirm | Empty | Cell | Piece


def charted(chart: LineChart | StackedBarChart | PathChart) -> Piece:
    """A chart, in the card its own title heads."""

    return Piece(Partial.CHART, {"chart": chart}, words=chart.title)


def listed(columns: Iterable[str | Field], rows: Iterable[Row | tuple[Cell, ...]]) -> DataTable:
    """A section's table built from its rows, each its cells or a ``Row`` that
    also holds presses or evidence, under ``columns``, each its heading or the
    column whole where it says more. Its section's heading names it."""

    return DataTable(
        "",
        tuple(Field(column) if isinstance(column, str) else column for column in columns),
        tuple(row if isinstance(row, Row) else Row(row) for row in rows),
    )


def changed(preview: ChangePreview) -> Section:
    """What a change does, under the name it gives itself, the whole of it linked where its rows are a part."""

    more = Linked(preview.more_label, preview.more_url) if preview.more_url else None
    return Section(preview.label, Change(replace(preview, more_url="") if more else preview), more=more)


def _shows(fact: Fact) -> bool:
    return bool(fact.press or fact.drawing or not fact.said.says_nothing)


def _says(body: Body | Split | Confirm) -> bool:
    match body:
        case Split():
            return _says(body.main) or any(map(_says, body.beside))
        case tuple() | Band():
            return any(map(_shows, body.facts if isinstance(body, Band) else body))
        case DataTable():
            return bool(body.things or body.region["empty"])
        case History():
            return bool(body.lines)
        case Switch():
            return bool(body.choices)
        case Readout() | Words():
            return bool(body.text.strip())
        case Section():
            return bool(body.bodies or body.asks)
        case Cell():
            return not body.says_nothing
        case Change():
            return bool(not body.of.empty or body.of.nothing)
        case Asked():
            return True
        case Steps() | Way() | Checks() | Piece() | Notice() | Empty() | Form() | Confirm():
            return True


def _line(cell: Cell) -> int:
    """How many characters a cell says on its line."""

    said = (
        each.status.words if each.status else each.link.label if each.link else each.text
        for each in (cell, *cell.parts)
    )
    return sum(len(str(words)) for words in said)


def _reads_across(body: Body) -> bool:
    """Whether a body reads across a row: any but short facts, a value, words, a route,
    a history, and a narrow band or short, narrow table, whose blank cells and columns are not drawn."""

    match body:
        case Form() if not body.holds and len(body.of.visible_fields()) == 1:
            # One question reads as a fact does.
            return False
        case tuple():
            # A value that is a run of many, as a machine's connections are, reads along a line.
            return any(len(fact.said.parts.items) >= ROW_COLUMNS for fact in body)
        case Cell() | Words() | Notice() | Empty() | Way() | History():
            return False
        case Band():
            return body.size in ("large", "line") or sum(map(_shows, body.facts)) >= ROW_COLUMNS
        case DataTable():
            if body.long:
                return True
            rows = [row for group in body.bodies for row in group.rows]
            # Text a row opens to (a diff) reads across, as it does under a heading.
            if any(block.readout for row in rows for cell in row.cells for block in cell.below):
                return True
            # A horizon sets its days side by side.
            if "horizon" in body.data and len(rows) >= ROW_COLUMNS:
                return True
            # A list whose usual row says more beside its name than a line of words holds reads along its line.
            lines = [_line(cell) for row in rows for cell in row.cells if cell.lead and cell.parts]
            if lines and median(lines) > LONG:
                return True
            said = (
                any(at < len(row.cells) and not row.cells[at].says_nothing for row in rows)
                for at in range(len(body.columns))
            )
            return sum(said) >= ROW_COLUMNS
        case Change() | Asked():
            return True
        case Piece(partial=Partial.MONTH_GRID):
            # A compact month marks where things are, never what.
            return not body.context.get("compact")
        case Section():
            # Closed, it is one line of the section it stands in.
            return not body.folded and body.spans_row
        case Steps() | Checks() | Readout() | Piece() | Switch() | Form():
            return True


def saying(parts: Iterable[Part]) -> list[Part]:
    """The parts that say something."""

    return [each for each in parts if isinstance(each, Problems | Filters) or _says(each)]


def shares(part: Part) -> Literal["drawings", "sections"] | None:
    """What a part shares its row with: a drawing, or the figures it is summed up
    by, other drawings, and a short section other short sections, whose heights
    a drawing's never sets. None for one that takes the row."""

    match part:
        case Piece(partial=Partial.CHART | Partial.CHART_TABS | Partial.ACTIVITY_CALENDAR | Partial.WEEK_PLAN):
            return "drawings"
        case Section(folded=False, bodies=(Band(size="lead"),) | (Band(size="lead"), Cell() | Words())):
            return "drawings"
        case Section(spans_row=False):
            return "sections"
    return None


def arranged(parts: Iterable[Part]) -> Iterator[tuple[Part, ...]]:
    """The parts that say something in the order they are read, each run of
    those that share a row together, and any other alone."""

    for kind, run in groupby(saying(parts), key=shares):
        held = tuple(run)
        yield from (held,) if kind else ((each,) for each in held)
