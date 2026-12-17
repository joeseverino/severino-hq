"""A status: one short state, drawn in its tone and said in sentence case.

The one way a page draws a state (`{% status %}`, `status_pill` in Python), so
every state reads alike wherever it stands. `lint:file-rules` refuses a
pill or tone class written by hand in any shipped template.
"""

from dataclasses import replace
from typing import Annotated, Any

from django import template
from django.utils.safestring import SafeString

from hq.platform.application.describe import Describe
from hq.platform.application.display_words import Code
from hq.platform.application.status_pill import Ink, refuse_mixed, status_pill, tone_class
from hq.platform.application.tone import Phrase, Toned, Urgency, tone_of
from hq.platform.core.template_literals import Reads
from hq.platform.core.template_parts import Example, Part, Purpose, slotted
from hq.platform.core.templatetags.icon_tags import drawn
lazy from hq.platform.application.tables import Cell, DataTable, TableColumn, quiet
lazy from hq.platform.application.ui import ended

register = template.Library()

register.filter("tone_class", tone_class)


def _value(thing: object, name: str) -> object:
    """A queue item's field, from its projection (a mapping) or a record."""

    return thing.get(name) if isinstance(thing, dict) else getattr(thing, name, None)


def _field(thing: object, name: str) -> str:
    """A queue item's field in words."""

    return str(_value(thing, name) or "")


@register.filter
def urgency_tone(item: object) -> str:
    """A queue item's tone: a notice reads as news, the rest as how urgent."""

    notice, status = _field(item, "notice") not in ("", "False"), _field(item, "status")
    return Urgency.of(status, notice=notice).tone if notice or status else ""


@register.filter
def origin_tip(item: object, mark: str = "") -> str:
    """What a queue item's urgency says on hover: how urgent on a row's mark
    (``item|origin_tip:"mark"``), then why, as its panel leads with it."""

    why = ended(_field(_value(item, "origin") or {}, "why"))
    return f"{f'{_field(item, "urgency")}. ' if mark else ''}{why} ⌘-click for more."


@register.filter
def drift_tip(reading: Any) -> str:
    """A drifted reading in a sentence: what HQ expects and what is live."""

    return f"{reading.label}: HQ expects {reading.desired}, live is {reading.value}"


def status(
    *parts: Annotated[Any, Describe("Its words, several being one label, only the first sentence-cased.")],
    tone: Annotated[str, Describe("The tone of the quoted words it is written beside."), Reads(tone_of)] = "",
    css: Annotated[str, Describe("The classes of where it stands.")] = "",
    href: Annotated[Any, Describe("Where it leads.")] = "",
    title: Annotated[Any, Describe("Its `title`.")] = "",
    tip: Annotated[Any, Describe("What a press or a hover shows.")] = "",
    pill: Annotated[bool, Describe("A declared state's pill; with `False`, its words in its tone.")] = True,
    chip: Annotated[bool, Describe("A neutral chip for a name, never a state.")] = False,
    dot: Annotated[bool, Describe("Its words after a steady dot in its tone.")] = False,
    ink: Annotated[
        Ink, Describe("Whose ink its words take beside a dot or an icon: its tone's or the text's.")
    ] = "tone",
    icon: Annotated[str, Describe("Its words after an icon in its tone."), Reads(drawn)] = "",
    shown: Annotated[bool, Describe("Its words shown; with `False`, its icon alone, the words said aloud.")] = True,
    **data: Annotated[Any, Describe("Each a `data-` attribute.")],
) -> SafeString:
    """``{% status machine.state %}``: a subject's state as a pill in its
    words and tone, other words in a tone; ``pill``, ``dot``, ``ink``,
    ``icon`` and ``chip`` are ``status_pill``'s, and several parts are one label."""

    if tone and not isinstance(parts[0], Toned):
        parts = (Phrase(parts[0], str(tone)), *parts[1:])
    return status_pill(
        *parts,
        css=css,
        href=str(href or ""),
        title=str(title or ""),
        tip=str(tip or ""),
        pill=bool(pill),
        chip=bool(chip),
        dot=bool(dot),
        ink=ink,
        icon=str(icon or ""),
        shown=bool(shown),
        **data,
    )


def _state_in_a_cell() -> DataTable:
    """States over their notes, which wrap between words, never inside one."""

    notes = {
        Urgency.URGENT: "exit-code 2",
        Urgency.NEEDS_ATTENTION: "since the example machine started",
        Urgency.FINE: "",
    }
    state = TableColumn(
        "State",
        kind="status",
        cell=lambda each: replace(Cell.state(each), lines=quiet(notes[each])),
    )
    return DataTable.of(
        "Example states",
        (TableColumn("Check", cell=lambda each: Cell(f"Example {each.lower()} check")), state),
        tuple(notes),
    )


slotted(
    Part(
        purpose=Purpose.VALUES,
        name="status",
        rules="""
        **A state is a pill drawn by `{% status %}`.** `{% status row.state %}` (`status_pill`
        from Python) says the state in sentence case (`labels.capfirst`), whatever its source wrote:
        Docker's "exited" reads "Exited" beside a model's "Done". A pill holds one declared state, a
        `Toned` member carrying its words and tone (a machine's `MachineState`, a model's status as
        `TonedChoices`), so it never wraps: any other words are drawn in their tone, never a pill. A state
        is drawn only in the tone of the words it leads with: words from data carry theirs, a `Phrase` or a
        `Toned` member (`{% status sight.said %}`). `tone=` is written only as one value with the words:
        a quoted tone beside quoted words (`{% status "Problem" tone="attention" %}`), or the tone of the
        value the words are read from (`{% status verdict.label tone=verdict.tone %}`), as an answer's part
        holds both. The tag refuses any other: a tone set on words from data, or read from another value. Several parts are one label (`{% status "HQ
        expects" desired tone="serious" %}`); `href`, `title`, `tip`, `css` and `data_*` say the rest. No template or module writes a pill by hand. A pill or a chip sets its own
        line height (cards.css), so it is one height wherever it stands, in a cell or beside a run of links
        whose line is a target tall; that line keeps its height around it. With `chip=True` it is one of
        a record's names (a technology, a domain, a role) as a neutral chip, said as written and taking no
        tone, so no template writes a `.tag` by hand. With `pill=False` a declared state is its words in
        its tone, as a headline or a line of text says a state. The sentence that says what a state means
        takes the same tone beside it. A drifted record's title line is its state and what changed, both
        in its tone, as parts of one `.dot-list`, so the sentence shares the state's line where it fits and
        wraps under it where it does not. With `icon=` a mark (`partials/_icon.html`)
        leads those words in their tone. So a table cell says its state by its mark as well as its
        color, as a container's standing does ("1 serious" after a shield). With `ink="context"` only the
        mark is toned ("Up to date"), and with `shown=False` the mark stands alone, its words said only
        to a screen reader, as a certificate's check after the name it serves is. A first part that is `Code` (a key, a hostname, a version) or `Quoted` is said as written. A cell
        that is a state is `Cell.state(member)`: a note its state needs is a line under it, which
        wraps between its words and never inside one. *Catalog:*
        `status/icon`. *Gates:* the `markup-drawn-by-templates` ast-grep rule and
        the `status-by-hand` file rule, which reads every template for a hand-written pill or a state's tone
        written as a class.
        """,
        about="One short state, drawn in its tone and said in sentence case, the one way a page draws a state.",
        function=status,
        refuses=(refuse_mixed,),
        paired=(
            "tone",
            (
                'status takes tone= only as one value with its words: {% status "Problem" tone="attention" %}, '
                "or the tone of the value the words are read from, {% status verdict.label tone=verdict.tone %}. "
                "Words from data carry their own tone, a Phrase or a Toned member: {% status state %}."
            ),
        ),
        public=True,
        example=Example("{% status state %}", context=lambda: {"state": Urgency.NEEDS_ATTENTION}),
        states={
            "in-a-cell": Example("{% data_table table %}", context=lambda: {"table": _state_in_a_cell()}),
            # States that open on a name and on an acronym, each said as written.
            "as-written": Example(
                "{% status key %} {% status device %}",
                context=lambda: {"key": Code("example-pull on example-host"), "device": "iOS example device"},
            ),
        },
    ),
    library=register,
)
