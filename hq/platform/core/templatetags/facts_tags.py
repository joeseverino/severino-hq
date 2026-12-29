"""Facts: every label and its value a page shows, each declared (``tables.Fact``) and drawn by one part."""

from collections.abc import Iterable, Sized
from typing import Annotated, Any, Literal

from django import template

from hq.platform.application.describe import Describe
from hq.platform.application.tables import Cell, Fact, Said
from hq.platform.core import drawn_facts
from hq.platform.core.part_examples import facts as examples
from hq.platform.core.template_literals import Reads
from hq.platform.core.template_parts import Part, Purpose, slotted
from hq.platform.core.templatetags.frame_tags import STEP
from hq.platform.core.templatetags.value_tags import OUTSIDE

register = template.Library()


def _declared(items: Iterable[Any] | None) -> tuple[Fact, ...]:
    """``items``, each a `Fact`: anything else is refused where the part is placed."""

    held = tuple(items or ())
    for item in held:
        if not isinstance(item, Fact):
            raise ValueError(f"holds only a `Fact` each; got {type(item).__name__} {item!r}")
    return held


@register.filter
def band(cells: Sized) -> str:
    """``data-band="{{ items|band }}"``: how many cells a band holds, which the
    stylesheet counts into whole rows (figures.css), one way for every count past six."""

    held = len(cells)
    return str(held) if held <= 6 else "many"


def facts(
    context: Any,
    *,
    items: Annotated[Iterable[Fact], Describe("Its facts, each a `Fact` the view declares."), Reads(_declared)],
    layout: Annotated[
        Literal["list", "band", "inline"],
        Describe(
            "A list, each label beside its value; a band, the few facts that sum up a page, each a cell; "
            "a line (`inline`), a card's summary, each fact its value then its words."
        ),
    ] = "list",
    size: Annotated[
        Literal["small", "regular", "large", "lead", "glance"],
        Describe(
            "How large a band sets its values: small figures read across, status facts, the headline "
            "figures a page is read for, headline figures led by the first, or the readings beside a page's title."
        ),
    ] = "regular",
    label: Annotated[str, Describe("What the whole is, for a reader, when nothing on the page heads it.")] = "",
    heading: Annotated[Said, Describe("What its facts are about, over them: a name, its kind, its state.")] = None,
) -> dict[str, Any]:
    """Facts as their declarations say them, one that says nothing left out."""

    held = [drawn for fact in items if (drawn := drawn_facts.drawn_fact(fact, context))]
    # A lead of three or four that counts something stands ahead of the rest, and of four one with nothing
    # drawn beside it shares its row.
    led = size == "lead" and len(held) in (3, 4) and not held[0]["fact"].is_zero
    return {
        "facts": held,
        "layout": layout,
        "size": size,
        "led": led,
        "halved": led and len(held) == 4 and not drawn_facts.drawn_long(held[0]["fact"]),
        "label": label,
        "heading": drawn_facts.drawn_heading(Cell.saying(heading), context) if heading else "",
    }


FACTS = Part(
    purpose=Purpose.VALUES,
    name="facts",
    rules="""
    A band of facts (`layout="band"`) is every run of small labeled figures: a page's status facts,
    its headline figures, a forecast's hours, the dashboard's glance. It is the few facts that sum up
    a page or a part, each a cell with its label and mark over its value over its detail. Its cells
    are counted into whole even rows on columns every row shares: four stand four across, two over
    two or one to a row, never three over one, and N stand in a row once the band holds N of its
    floor and the gaps between them. A band holding an
    identifier (a version, a tag), or words with a run longer than its narrowest cell (a figure held
    to its counted word), counts its rows on a floor as wide as one, so a short version stands whole
    on its line and no word breaks. Each cell is its own stack, top-aligned, its value right under its
    label, no taller than what it holds; a ragged line across cells is better than a gap inside one.

    A band draws no box of its own: a box is the card around it, so a band outside a card draws none.
    Anywhere but a card holding it alone (a section's body, a card holding more, the page's ground)
    the facts stand apart by a gap (`--band-gap`) with no edges (`--band-rules`), their words at the
    content's edge.

    `size` sets the values: `small`, an even grid of small centered figures read across, as a
    forecast's hours are, a note under one marked; `regular`, status facts; `large`, the headline
    figures a page is read for; `lead`, headline figures led by the first, which stands larger and on
    a row of its own where the band has no room for it beside them, and is one size with the others
    where it counts nothing; `glance`, the readings beside a
    page's title. Under 24rem a band reads as a list, each fact a row of its own, its
    value beside its label; a value holding an identifier stays there only while it fits whole, and
    takes a line of its own under the label where it does not. Small figures keep their grid, and a band beside a page's title its counted rows, two to a
    row (a phone's head: label beside value, over a note whose run wraps whole parts to the lines it
    needs). Headline figures (`large` and `lead`) count their rows on the floor what they hold
    needs, so each label, value, legend entry and line of parts stands whole: a legend's entry or a
    line of parts as wide as an identifier, anything else a short figure's. That floor widens only
    the cell that needs it: where the band would hold one cell to a row on it, a cell that cannot
    share (a legend, a value wider than half the row) keeps a row of its own, and
    the others share rows two to a row on a short figure's floor, one left over taking its row
    whole, so no row is left half empty. Of three or four led by the first, all
    stand on one line where the band holds the lead at two such floors and each other at one: the
    lead at those two, or its figure's width where wider, its bar of parts no longer than two, and
    the others in even shares of what it leaves. Where not, the lead takes a row of its own, its
    bar across it, and the others share the rows under it in even shares: two share a row where
    each holds a short figure's floor, a detail wrapping at its words, and take a row each where
    not; three stand three across where the lead holds a line of readings or a bar of parts. A lead
    of four with no such drawing stands beside the first figure after it, each half the row, over
    the other two, so no row holds it alone beside empty room; one whose figure is wider than the
    room a third leaves takes its row, over the three. Beside
    the lead each of the others is never narrower than its longest word and wraps its words in
    its share, so none is pushed to a row alone. A headline's drawing, a run of dots or a line of
    readings, stands beside its value as any figure's does, a run of dots in two rows at most where
    one does not hold it, and takes the line under it only where the line does not hold even one dot.
    Every `large` value is one size, and a figure alone on
    a row narrower than it wraps at its words.

    A domain's overview is a band of facts at `size="lead"`, in its contributor's order. Overview cards fit their available width, placing three domains side by side
    when space permits; empty contributors take no space.

    A band of facts beside a page's title (`glance`, the dashboard's) stands on the page's ground: beside
    the title while its facts fit there, and on a line of its own under it, from the page's edge,
    where not. Fewer than four readings take a column each as wide as four would, so two stand
    together rather than at the far ends of the head.

    A list, the default, is the facts about one thing, each label beside its value. It lays as many
    pairs to a row as keep each a short label and a short value wide, so a few short facts fill a
    wide frame rather than stacking down its start. The pairs stand in columns every row shares, so
    each label stands under the label above it, and a list of fewer pairs than its columns spreads
    them over the row; a column's label is as wide as its longest label and its value takes the
    rest, so the values of a column line up. A value that is a run of several (a `labeled` or `codes`
    list, addresses) takes the row, and so does one that is several on one record and one on another
    (`own_row`), so it reads alike on both. Narrower than two pairs it is one pair to a row. A
    label with several values holds them as a list inside one fact. Code in a value is
    a chip on each line it wraps to, so a value's first line stands on its label's line and
    a label longer than its column wraps inside its own row; the value keeps a chip's end padding free at its end,
    so a wrapped line's chip stays inside its column in any face. A list opened to read more (in a disclosure, a
    popover, a dialog) or set above what a form changes keeps one pair to a row and sits
    closer. A table row's small print, and an approval card's facts, which set its width
    with its change, keep one pair to a row too. Where it stands
    decides this, never an option, so the same summary drawn on a page and in a dialog takes each
    one's spacing.

    **Facts about several things are grouped by thing.** Where one thing is several (a machine HQ
    declares that is a tailnet device too, a certificate and each place it is installed), what they
    agree on is said once for the thing, and what each says apart is a list of its own under its
    name, the tag's `heading`: a line in the list's voice, set closer to its facts
    than to the group before it, with no box or inset of its own. A group with nothing apart is its
    heading alone.

    A line (`layout="inline"`) is a card's summary, the counts across a domain or the whole of HQ:
    each fact one phrase, its bold value then its words ("3 rules"), agreeing with it, then a dot
    and its detail ("1 Draft · 22 published"), a fixed gap apart, wrapping fact by fact, so a wide
    card holds them on one line. Under the card's head it takes a rule above.

    **A frame is filled.** A list of facts lays its pairs across its frame. A card of only a pair or
    two shares a row with the sections beside it, so its values never end a third of the way across
    the page. A record page's facts are a `{% card %}` that opens its `{% layout %}`, beside its
    notes and related records. In a flow, a frame of facts grows into its row as every member does.

    **A fact is declared, never written.** `Field(label, value)` beside a kind's read says a fact of its
    record once, and its list's column and its page both draw it (`facts(record, *fields)`); a one-off
    is a `Fact`. Its value is what it is: words, a `Phrase` in its tone, a declared state, `Code`,
    `Quoted` words, a `Commit`, an entity's link, a `Linked` word, a moment, an amount, a count, a run
    of them (`Listed`, `dotted`), several as a tuple, a line each, or why there is none (an `Absent`).
    One that says nothing is left out by the drawing, never by a branch where it is declared. A
    template can only place facts: it has no way to write one.

    **A value is the short answer.** A state, a count, a version: never a sentence, never its label's
    or its state's word again. The words that explain it are its `detail`, a line each, and a tone
    other than neutral or good says why there. A value a domain object words is an `Answer`: its lead
    is the value, its `because` the one line under it, and one that opens with the answer again is
    dropped; a thing said in several phrases is `Answer.of(...)`, led by the most severe that asks
    something of a reader. A figure that counts things takes a `Counted` as its label, which agrees
    with it ("1 Draft", "2 Drafts").

    **What a figure counts is a click deeper.** A list that grows with what it counts is an answer's
    `each`: the value is the button that opens the panel holding it, so a cell is never taller than
    its neighbors for how many things it counts.

    A tone is its words' own, and the fact that opens with them takes it. A value that sets a link
    among its words is drawn as words, its link underlined as one of them. A value opens on a
    capital and words in the middle of a line are lowered, whatever case they are handed in; a name, an acronym, code and quoted words stay as written. A line longer than
    its cell is a `Cell(cut=True)`, cut at its end and read whole from its tip.

    **A figure may be drawn as well as said.** A `Fact` takes one `drawing`, beside its value or
    under its detail:

    - `Dots`, a part of a whole, one dot each. `Dots.of(filled, whole)` when the parts are only a
      count; `Dots((Dot(...), ...))` when each is something with a page of its own, which then names
      itself when pointed at and links there, beside the figure's own link on its value, and is
      drawn in its own `tone`. Beside a value the dots fill two rows at most,
      keeping those that need a reader, as the `dots` part's rules say. Where the column has no room for even one beside the
      value they take the line under it, so a figure's dots never reach the figure beside it (the
      survey's `into a neighbor`). A history is `Dots(..., ordered=True)`, as the HQ page draws a
      piece of scheduled work's recent runs.
    - `Trend`, recent readings oldest first, drawn as a line beside its value, a headline's too,
      narrowing toward its least width before it takes the line under it, each reading saying what it
      is when pointed at.
    - `AllocationBar`, the parts of a whole, drawn under the figure and its line as a bar with its
      legend set one under another (`partials/_allocation.html`), each part linking where it has a
      page. In a card the line and the parts share the line's row, so the figures beside it keep their
      lines level.

    A drawing repeats what the value and its detail already say, so the words stay. An `icon` is on
    figures only: headings carry none.
    """,
    classes=("fact-cut",),
    draws=(OUTSIDE, STEP),
    partial="partials/_facts.html",
    pieces=("partials/_fact.html", "core/_glance_panel.html"),
    about="Every label and its value a page shows, each a `Fact` its view declares.",
    function=facts,
    example=examples.FACTS,
    states=examples.FACTS_STATES,
)
slotted(FACTS, library=register)
