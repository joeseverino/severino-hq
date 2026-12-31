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
    Labeled values, in one of three layouts.

    - A list, the default, is the facts about one thing, each label beside its value. Where it stands
      sets its spacing (a page, a dialog, a popover, a row), never an option.
    - `layout="band"` is the few figures that sum up a page or a part, each a cell. It draws no box of
      its own: a box is the card around it. Its `size` is `small` (figures read across, as a forecast's
      hours), `regular` (status facts), `large` (headline figures), `lead` (three or four of them, the
      first larger, as a domain's overview is) or `glance` (the readings beside a page's title).
    - `layout="inline"` is a card's summary, each fact one phrase, its value then its words ("3 rules"),
      then a dot and its detail ("1 Draft · 22 published").

    **A fact is declared, never written.** `Field(label, value)` beside a kind's read says a fact of its
    record once, and its list's column and its page both draw it (`facts(record, *fields)`). A one-off
    is a `Fact`. A template only places facts.

    - Its value is what it is: words, a `Phrase` in its tone, a declared state, `Code`, `Quoted` words,
      a `Commit`, an entity's link, a `Linked` word, a moment, an amount, a count, a run of them
      (`Listed`, `dotted`), a tuple for a line each, or an `Absent` that says why there is none. The
      drawing leaves out one that says nothing, so its declaration needs no branch.
    - A value is the short answer: a state, a count, a version. It is never a sentence, and never
      repeats its label or its state. The words that explain it are its `detail`, a line each. A tone
      other than neutral or good says why there.
    - A value a domain object words is an `Answer`: its lead is the value and its `because` the line
      under it. One said in several phrases is `Answer.of(...)`, led by the most severe.
    - A figure that counts things takes a `Counted` as its label, which agrees with it ("1 Draft", "2
      Drafts"). A list that grows with it is the answer's `each`, which the value opens.
    - The part sets the case of a value's words. A name, an acronym, code and quoted words stay as
      written.
    - A line that may be longer than its cell is a `Cell(cut=True)`, read whole from its tip.
    - Facts about several things are a list for each, the thing's name its `heading`. What the things
      agree on is said once.
    - A value that is several on one record and one on another is `own_row`, so it reads alike on both.
    - A record page's facts are a `{% card %}` that opens its `{% layout %}`, with notes and related
      records beside it.

    A `Fact` takes one `drawing`, which repeats what its words say, so the words stay:

    - `Dots`, a part of a whole: `Dots.of(filled, whole)` when the parts are only a count, and
      `Dots((Dot(...), ...))` when each has a page and a `tone`.
    - `Trend`, recent readings, oldest first, as a line.
    - `AllocationBar`, the parts of a whole as a bar with its legend.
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
