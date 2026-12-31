"""A value HQ shows (``tables.Cell``) as markup, wherever it stands: a table's
cell, a fact, a line beneath either. The one drawing of what a declaration
says, so a state, a link, a moment or why there is none looks alike on every
page. No markup is read back."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from django.utils.csp import CONTEXT_KEY
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.absence import Absent
from hq.platform.application.labels import DOT_MARKUP, Listed, capfirst
from hq.platform.application.moments import WHEN_FORMS, Age
from hq.platform.application.page_parts import href, html_attributes, tipped
from hq.platform.application.printable import code_html, format_html, name_html, printed
from hq.platform.application.status_pill import tone_class
from hq.platform.application.tables import Cell, Piece
from hq.platform.application.tone import Phrase
from hq.platform.core.template_parts import enclosed
from hq.platform.core.templatetags.frame_tags import muted
from hq.platform.core.templatetags.list_tags import LIST
from hq.platform.core.templatetags.value_tags import (
    absence,
    code_spans,
    data_attributes,
    dated_mark,
    empty_value,
    entity,
    money,
    outside,
    reads_as_code,
    time_html,
)

if TYPE_CHECKING:
    from .drawn_tables import DrawnCell

# The class a value that shows only part of the time is drawn in, which the
# open line reads (``table_layout.HELD``).
SHOWN = {"more": "row-more", "narrow": "narrow-only", "narrow-more": "narrow-more", "gist": "row-gist"}


def linked(value: Cell) -> bool:
    """Whether a value's words are one plain link of HQ's."""

    return bool(value.url) and not (value.link or value.external or value.name)


def bare(value: Cell) -> bool:
    """Whether a value has no words of its own, so its run is its line."""

    words = value.text or value.quoted or value.url or value.link or value.status or value.piece or value.fold
    return not words and value.moment is None and value.amount is None and value.count is None


def values(cell: Cell) -> tuple[Cell, ...]:
    """The cell, and each value it holds on its line, beneath it and below it."""

    lines = (*cell.lines, *(line for block in cell.below for line in block.lines))
    return (cell, *cell.parts, *lines, *(part for each in (*cell.parts, *lines) for part in each.parts))


@dataclass(slots=True)
class Drawing:
    """What a cell's markup reads beyond its declaration: the page being
    drawn, which an entity's link to itself reads and a partial is drawn in,
    each piece the table draws, and a row's toggle, drawn once each way."""

    context: Any
    pieces: Mapping[Piece, SafeString] = field(default_factory=dict)
    toggles: dict[bool, SafeString] = field(default_factory=dict)

    @classmethod
    def of(cls, context: Any, cells: Iterable[Cell]) -> Drawing:
        """What draws ``cells`` in ``context``, each piece they hold drawn once,
        by its part's partial as an include draws it, never through the page's
        context processors again. The space a partial's file keeps around its
        markup is cut: a value starts and ends at its words, so none stands
        after the dot that opens a run's part."""

        drawing = cls(context)
        pieces = {value.piece for cell in cells for value in values(cell) if value.piece is not None}
        drawing.pieces = {
            piece: mark_safe(drawing.included(piece.partial, **piece.context).strip())  # noqa: S308 - escaped by its own template
            for piece in pieces
        }
        return drawing

    def included(self, name: str, /, **values: Any) -> SafeString:
        """A partial as ``{% include name with ... only %}`` draws it here,
        with the response's nonce, which a script it loads carries."""

        inside = self.context.new({CONTEXT_KEY: self.context.get(CONTEXT_KEY), **values})
        return self.context.template.engine.get_template(name).render(inside)

    def toggle(self, shown: bool) -> SafeString:
        if shown not in self.toggles:
            self.toggles[shown] = self.included("partials/_row_toggle.html", open=shown)
        return self.toggles[shown]


def safe(*drawn: str) -> SafeString:
    """Pieces as one: each escaped by what drew it, the rest literal markup."""

    return SafeString("".join(drawn))


def joined(
    first: Cell,
    drawn: SafeString,
    parts: Listed[Cell],
    cell: DrawnCell | None,
    drawing: Drawing,
    *,
    hushed: bool = False,
) -> SafeString:
    """A value, then each part of its run after it on its line, as the run
    joins it: after a space, or after a dot, which shows as the part does. A
    value with no words of its own leaves its run alone on the line."""

    pieces = [] if parts and bare(first) else [drawn]
    for join, part in parts.joined():
        beside = (first, *(each for each in parts if each is not part))
        value = value_html(part, cell, drawing, own=False, hushed=hushed, beside=beside, later=bool(pieces))
        if not pieces:
            pieces.append(value)
        elif join == "dots":
            shown = SHOWN[part.shows] if part.shows and part.shows != "gist" else ""
            dot = safe('<span class="', shown, '">', DOT_MARKUP, "</span>") if shown else safe(DOT_MARKUP)
            pieces += [dot, value]
        else:
            pieces += [SafeString(" "), value]
    return safe(*pieces)


def links(value: Cell) -> bool:
    """Whether a value's words lead somewhere."""

    return bool(value.url or (value.link and value.link.url) or (value.status and value.status.options.get("href")))


def among_words(said: Cell) -> bool:
    """Whether a value's line sets a link in line with letters, which is then
    drawn as words (`prose`), so base.css underlines the link at rest as it
    does in any sentence (WCAG 1.4.1). A state's pill or a chip is a box of its own."""

    line = [each for each in (*(() if bare(said) else (said,)), *said.parts) if not (each.status and each.status.boxed)]
    return any(map(links, line)) and any(_says_letters(each) for each in line if not links(each))


def _says_letters(value: Cell) -> bool:
    words = value.status.words if value.status else str(value.link.label if value.link else value.text) + value.quoted
    return value.moment is not None or value.piece is not None or any(map(str.isalpha, words + value.after))


def lone_link(value: Cell, beside: tuple[Cell, ...]) -> bool:
    """Whether a value is a link of its own words with no words beside it
    on its line, every value there a link or a state. A muted voice is words
    to the stylesheet, which underlines a link among them (base.css), and a
    link keeps its own color inside it, so a lone link is drawn without it."""

    plain = value.url and not (value.link or value.external or value.name or value.role)
    return bool(plain) and all((each.url or each.link or each.status) and not each.after for each in beside)


def value_html(
    value: Cell,
    cell: DrawnCell | None,
    drawing: Drawing,
    *,
    own: bool = True,
    whole: bool = False,
    hushed: bool = False,
    beside: tuple[Cell, ...] = (),
    later: bool = False,
) -> SafeString:
    """One value as its declaration says it: around its words, from the
    inside out, its kind's markup, its bold or link, what a reader hears, its
    tip or muted voice, its box, its span when it shows only part
    of the time, its count, and its hooks. ``own`` is the cell's own value,
    whose bold names its row; ``whole`` a line, whose own box is its item;
    ``hushed`` a value on a line muted whole; ``beside`` the values on its
    line with it; ``later`` one that follows another on its line."""

    drawn = _named(value, cell, drawing, own=own, later=later)
    gist = value.shows == "gist"
    if value.whole:
        drawn = safe('<span class="whole">', drawn, "</span>")
    if value.aloud:
        drawn = format_html(
            '<span aria-hidden="true">{}</span><span class="visually-hidden">{}</span>', drawn, value.aloud
        )
    if gist:
        # A gist is the quiet words after its row's title, a run of its own, its hooks on it.
        drawn = joined(value, drawn, value.parts, cell, drawing, hushed=True)
        hooks = {f"data_{name.replace('-', '_')}": said or True for name, said in value.data.items()}
        drawn = muted(drawn, css=SHOWN["gist"], tip=value.tip, **hooks)
    elif value.muted and not hushed and not lone_link(value, beside):
        drawn = muted(drawn, tip=value.tip)
    elif value.tip:
        drawn = safe("<span", html_attributes(tipped(value.tip)), ">", drawn, "</span>")
    if value.shows and not (whole or gist):
        drawn = safe('<span class="', SHOWN[value.shows], '">', drawn, "</span>")
    if value.count is not None:
        drawn = safe(drawn, ' <span class="count">', printed(value.count), "</span>")
    if value.data and not (whole or gist or (linked(value) and (value.role or cell is None))):
        drawn = safe("<span", data_attributes(value.data), ">", drawn, "</span>")
    return drawn


def _named(value: Cell, cell: DrawnCell | None, drawing: Drawing, *, own: bool, later: bool) -> SafeString:
    """A value in bold where it is a name, a link round the bold of a name
    that only links, and in a span its role marks where it is one of a cell's parts."""

    names = ' data-cell="name"' if own and cell is not None and cell.named else ""
    if value.name and value.url and not (value.link or value.external):
        opened = safe("<a", href(value.url), data_attributes(value.data), ">")
        return safe(opened, "<strong", names, ">", _text(value), "</strong></a>")
    if value.name:
        return safe("<strong", names, ">", _words(value, cell, drawing, later=later), "</strong>")
    if value.role and linked(value):
        opened = format_html('<a data-cell="{}"{}', value.role, href(value.url))
        return safe(opened, data_attributes(value.data), ">", _text(value), "</a>")
    if value.role and not own:
        return safe(
            format_html('<span data-cell="{}">', value.role), _words(value, cell, drawing, later=later), "</span>"
        )
    return _words(value, cell, drawing, later=later)


def _words(value: Cell, cell: DrawnCell | None, drawing: Drawing, *, later: bool) -> SafeString:
    """A value's words as what it is draws them: a state, a piece, an entity,
    a link, a moment, an amount, text, or the empty value's mark.
    A moment's words, or a phrase of HQ's, open its line with a capital."""

    context = drawing.context
    if isinstance(value.text, Absent):
        return absence(value.text)
    if not later and isinstance(value.text, Phrase | Age):
        value = replace(value, text=capfirst(value.text))
    if value.status is not None:
        return printed(value.status)
    if value.piece is not None:
        return drawing.pieces.get(value.piece, SafeString())
    if value.link:
        return entity(context, value.link, code=value.readout)
    if value.url and value.external:
        return entity(context, outside(value.url), code=in_code(value), label=value.text)
    if value.url:
        hooks = data_attributes(value.data) if cell is None else ""
        return safe("<a", href(value.url), hooks, ">", _text(value), "</a>")
    if value.moment is not None and value.form == "mark":
        return time_html(value.moment, dated_mark(value.moment))
    if value.moment is not None:
        words = WHEN_FORMS[value.form](value.moment)
        return time_html(value.moment, words if later else capfirst(words))
    if value.amount is not None:
        return printed(money(value.amount))
    if value.text or value.quoted:
        return _text(value)
    if cell is not None and cell.cell.says_nothing and not cell.quiet:
        return empty_value()
    return SafeString()


def as_read(text: str) -> SafeString:
    """Text shown as it was read, each space kept, in a box that scrolls."""

    return format_html('<pre tabindex="0">{}</pre>', text)


def in_code(value: Cell) -> bool:
    """Whether a value is an identifier a readout draws in code."""

    return value.readout and reads_as_code(value.text if isinstance(value.text, str) else str(value.text))


def words_html(text: str | Absent, *, names: bool) -> SafeString:
    """Words as a cell says them, with a place to break in ones that name a thing."""

    return name_html(text) if names or reads_as_code(str(text)) else printed(text)


def _text(value: Cell) -> SafeString:
    if value.quoted:
        said = code_spans(value.quoted)
    elif in_code(value):
        # The words a box of their own, the one the row's line cuts (cuts.css).
        said = format_html('<code><span class="status-words">{}</span></code>', code_html(str(value.text)))
    else:
        said = words_html(value.text, names=bool(value.url or value.name))
    return safe(said, printed(value.after)) if value.after else said


def fitted(value: Cell, cell: DrawnCell | None, drawing: Drawing) -> list[SafeString]:
    """Each part of a fitted value's run, an item of its list."""

    parts = enumerate(value.parts, start=not bare(value))
    return [_item(part, value_html(part, cell, drawing, own=False, later=bool(at))) for at, part in parts]


def voice(value: Cell) -> str:
    """The class a box takes to be the color of the one value it holds, its ellipsis with it."""

    state = value.status
    if value.parts or value.after:
        return ""
    tone = getattr(state.parts[0], "tone", "") if state and not state.boxed else ""
    if tone and state and state.options.get("ink") != "context":
        return f"toned {tone_class(tone)}"
    return "muted" if value.muted and not lone_link(value, ()) else ""


def _item(line: Cell, drawn: SafeString, data: str = "", color: str = "") -> SafeString:
    """One line as its list's item, as words where it sets a link among them."""

    css = " ".join(filter(None, (SHOWN.get(line.shows), "prose" if among_words(line) else "", color)))
    return safe("<li", f' class="{css}"' if css else "", data, ">", drawn, "</li>")


def block(lines: tuple[Cell, ...], cell: DrawnCell | None, drawing: Drawing, cuts: Sequence[str] = ()) -> SafeString:
    """Lines read down, each one value and its parts, a muted one muted whole;
    a ``fit`` line is a dots list of its own, each part an item. ``cuts`` are
    the marks of each line its row cuts (``table_layout``)."""

    blocks: list[SafeString] = []
    items: list[SafeString] = []
    marks = iter(cuts)
    for line in lines:
        if line.says_nothing:
            continue
        if line.fit:
            if items:
                blocks.append(enclosed(LIST, safe(*items)))
                items = []
            run = fitted(line, cell, drawing)
            blocks.append(enclosed(LIST, safe(*run), kind="dots", muted=line.muted))
            continue
        hushed = line.muted and not lone_link(line, tuple(line.parts))
        drawn = value_html(line, cell, drawing, own=False, whole=True, hushed=hushed)
        drawn = joined(line, drawn, line.parts, cell, drawing, hushed=hushed)
        data = safe(data_attributes(line.data), next(marks, ""))
        items.append(_item(line, muted(drawn) if hushed else drawn, data, "muted" if hushed else voice(line)))
    if items or not blocks:
        blocks.append(enclosed(LIST, safe(*items)))
    return safe(*blocks)
