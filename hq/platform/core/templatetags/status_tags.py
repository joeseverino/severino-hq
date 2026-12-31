"""A status: one short state, drawn in its tone and said in sentence case.

The one way a page draws a state (`{% status %}`, `status_pill` in Python), so
every state reads alike wherever it stands.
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
lazy from hq.platform.application.tables import Cell, DataTable, Field, quiet

register = template.Library()

register.filter("tone_class", tone_class)


def status(
    *parts: Annotated[Any, Describe("Its words, several being one label, only the first sentence-cased.")],
    tone: Annotated[str, Describe("The tone of the quoted words it is written beside."), Reads(tone_of)] = "",
    css: Annotated[str, Describe("The classes of where it stands.")] = "",
    href: Annotated[Any, Describe("Where it leads.")] = "",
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
    state = Field(
        "Status",
        kind="status",
        value=lambda each: replace(Cell.state(each), lines=quiet(notes[each])),
    )
    return DataTable.of(
        "Example states",
        (Field("Check", value=lambda each: Cell(f"Example {each.lower()} check")), state),
        tuple(notes),
    )


slotted(
    Part(
        purpose=Purpose.VALUES,
        name="status",
        rules="""
        A state is a pill, `{% status row.state %}` (`status_pill` from Python). No template or module
        writes one by hand.

        - A pill holds one declared state, a `Toned` member with its words and tone (a machine's
          `MachineState`, a model's `TonedChoices`). Any other words are drawn in their tone, never as a
          pill.
        - Words from data carry their tone, as a `Phrase` or a `Toned` (`{% status sight.said %}`). `tone=`
          goes only beside quoted words (`{% status "Problem" tone="attention" %}`), or is the tone of the
          value the words are read from (`{% status verdict.label tone=verdict.tone %}`). The tag refuses
          any other.
        - Several parts are one label: `{% status "HQ expects" desired tone="serious" %}`.
        - It says the state in sentence case. A first part that is `Code` or `Quoted` stays as written.
        - `chip=True` is one of a record's names (a technology, a domain, a role), with no tone.
          `pill=False` says a declared state as words in its tone, for a headline or a line of text.
        - `icon=` leads the words with a mark, so a cell says its state by more than color. `ink="context"`
          tones only the mark. `shown=False` leaves the mark alone, its words for a screen reader.
        - A cell that is a state is `Cell.state(member)`, any note it needs on the line under it.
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
