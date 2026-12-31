"""The parts that frame what a page writes inside them: a card, muted
words, a row of buttons, the content column, a list of steps or sentences,
and a row of chips."""

from typing import Any

from django import template
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.page_parts import html_attributes, tipped
from hq.platform.core.part_examples import sequence, tags
from hq.platform.core.template_parts import Option, Part, Purpose, slotted
from hq.platform.core.templatetags.value_tags import OUTSIDE

register = template.Library()


def framed(given: dict[str, Any], own: str, named: dict[str, Any]) -> dict[str, Any]:
    """A part's opening and closing tags, its ``element`` the one given (a
    choice its option holds it to), its class ``own`` before the page's
    ``css``, and each ``data_*`` option an attribute. Built here rather than
    in its partial, since the element is a choice and every attribute but the
    class is drawn only when it has a value, as ``html_attributes`` draws one."""

    element = given["element"]
    named = {"class": " ".join((own, given.get("css") or "")).strip(), **named}
    named |= {option.replace("_", "-"): value for option, value in given.items() if option.startswith("data_")}
    # The element is one of its option's choices, a tag name and never text,
    # and html_attributes escapes the attributes.
    return {
        "opening": mark_safe(f"<{element}{html_attributes(named)}>"),  # noqa: S308 - see above
        "closing": mark_safe(f"</{element}>"),  # noqa: S308 - see above
    }


def card_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """A card's opening and closing tags."""

    named = {
        "id": given.get("id"),
        "aria-labelledby": given.get("heading"),
        "aria-label": given.get("label"),
        "aria-busy": "true" if given.get("busy") else None,
        "data-alone": True if given.get("alone") else None,
    }
    return framed(given, "card", named)


def muted_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """Muted words' opening and closing tags."""

    named = {
        "id": given.get("id"),
        "role": given.get("role"),
        "hidden": True if given.get("hidden") else None,
        **tipped(given.get("tip"), given.get("css") or ""),
    }
    return framed(given, "muted", named)


MUTED = Part(
    purpose=Purpose.VALUES,
    name="muted",
    rules="""
    Quiet words that name nothing (a context line, a sentence under a value) are
    `{% muted %}...{% endmuted %}`, or a paragraph with `element="p"`. `css` adds the classes of where
    it stands (`narrow-more`, `row-more`). What names a value (a `<dt>`, a tile's label) is drawn by its
    own part.
    """,
    classes=("muted",),
    partial="partials/_muted.html",
    about=(
        "Words said quietly beside what they are about: a context line, a sentence under a value. "
        'A cell or a list item holds it; a run of parts said quietly is `{% list kind="dots" muted=True %}`.'
    ),
    options={
        "element": Option(
            default="span", choices=("span", "p", "div"), about="A line among other words, a paragraph or a block."
        ),
        "css": Option(about="The classes of where it stands (`narrow-more`, `row-more`)."),
        "id": Option(about="Its `id`."),
        "tip": Option(about="What a press or a hover shows, as a status's tip is."),
        "hidden": Option(about="Drawn hidden, for a line a script shows."),
        "role": Option(about="Its `role`, for a line a script shows and a reader hears."),
    },
    data=True,
    example='{% muted element="p" %}A sentence under it.{% endmuted %}',
    shape=muted_frame,
    states=tags.MUTED_STATES,
)
slotted(MUTED, library=register)


def muted(content: str, **given: object) -> SafeString:
    """Words drawn already, muted from Python as ``{% muted %}`` mutes them:
    its partial writes the frame its shape builds around them."""

    frame = MUTED.values(given)
    return mark_safe(f"{frame['opening']}{content.strip()}{frame['closing']}")  # noqa: S308 - escaped by what drew each


STEPS = Part(
    purpose=Purpose.PROBLEMS,
    name="steps",
    rules="""
    Steps done in order are `{% steps %}`, each a `{% step %}`. A check's result is a
    `{% check_rung %}`, never a step.

    A step an operator takes is `partials/_operator_step.html` given `step`: a press (a `Press`, its
    control's `place` beside it), a command on their own machine (a `ByHand`) or words (a `Do`), each
    with its notes. HQ never runs what it hands out, and it carries no secret. A command never says why
    it is the person's.

    A workflow HQ declares (`sequences.SequenceSpec`) is drawn whole by `{% steps of=sequence %}`, which
    encloses nothing. It is drawn again as its read set commits (`Sequence.follows`), so no page says
    when it is live.

    - A step says in words only what its mark and its place cannot (`Step.words`), and says it once. A
      done step is its title, linked to the page that holds it, and at most one fact (`2 of 2 passed`),
      then when it finished and how long it took. An approval names who gave it.
    - The step it stands at gives its sentence: what it waits on, or why it stopped.
    - A step not reached yet (`Sequence.later`) is its title alone. A `StepSpec` declares `waiting`
      words only for what its place does not say ("Once it is due"), never the order ("After you
      approve").
    - The press that takes the person's step (`Sequence.yours`) is drawn once on a page, by its row or
      in the page's head, never in the step's line. Where the head offers it (`listed`) the step says
      "Waiting for you".
    - The line a page leads a workflow with names its subject, never the state its steps draw.
    - A step made of parts (a check, an app) is one line saying how many stand where, folding its parts
      (`{% section line=True %}`). That line is the fold's toggle, so it holds no link.
    """,
    example="{% steps %}{% step %}Register an example client.{% endstep %}{% endsteps %}",
    partial="partials/_steps.html",
    pieces=("partials/_operator_step.html",),
    about="Steps done in order, each a `{% step %}` led by its number, in as many columns as fit.",
    options={
        "of": Option(about="A `sequence_steps.Sequence`, drawn whole, each step numbered with its parts."),
        "listed": Option(
            about="With `of`, whether the page's head offers its press: the person's step waits for its reader."
        ),
    },
    bare_with="of",
    states={**tags.STEPS_STATES, **sequence.STATES},
)
slotted(STEPS, library=register)
STEP = Part(
    purpose=Purpose.PROBLEMS,
    name="step",
    example="{% steps %}{% step %}Pull the example image.{% endstep %}{% step %}Start it.{% endstep %}{% endsteps %}",
    draws=(OUTSIDE,),
    partial="partials/_step.html",
    about="One step of a `{% steps %}` list: its number, then what it says.",
)
slotted(STEP, library=register)
BUTTON_ROW = Part(
    purpose=Purpose.CONTROLS,
    name="button_row",
    rules="""
    A row of buttons that stands on its own (a confirmation's, a card's decisions, a page's way on) is
    `{% button_row %}`. A sentence beside them is `{% muted %}`. A folded section may be one of its
    items.
    """,
    partial="partials/_button_row.html",
    about="A row of buttons that stands on its own: a form's closing row, a card's decisions, a page's way on.",
    options={"bar": Option(about="Pinned to the bottom of the screen once its form has changed.")},
    example='{% button_row %}{% button "Save" submit=True look="primary" %}{% endbutton_row %}',
    states=tags.BUTTON_ROW_STATES,
)
slotted(BUTTON_ROW, library=register)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.FRAME,
        name="page_main",
        example=tags.PAGE_MAIN,
        partial="partials/_page_main.html",
        about="The content column every page and each catalog entry is drawn in, a region answered in place.",
        parts=("content", "print_footer"),
    ),
)
CARD = Part(
    purpose=Purpose.FRAME,
    name="card",
    rules="""
    `{% card css="example" heading="example-heading" %}...{% endcard %}` frames what it encloses. No
    template writes `class="card"` itself.

    - It draws a section unless `element=` names an article, figure or div.
    - `heading` is its heading's id, or `label` its name when it has no heading. `busy` marks content
      still coming.
    - `alone` makes it the whole of a page outside the page frame, as the sign-in is.
    - Each `data_*` option is a `data-` attribute, and True draws it bare. A state of the card is one of
      these, never a class written inside an `{% if %}`.
    - The box around a band of facts is `{% card element="div" %}`.
    """,
    partial="partials/_card.html",
    about="The frame a page's content is grouped in; a titled part of a page is a `{% section %}`.",
    options={
        "element": Option(
            default="section",
            choices=("section", "article", "figure", "div"),
            about="The element it is.",
        ),
        "id": Option(about="Its `id`."),
        "css": Option(about="The classes of where it stands."),
        "heading": Option(about="The id of the heading that names it."),
        "label": Option(about="What it holds, for a card with no heading."),
        "busy": Option(about="Its content is still coming."),
        "alone": Option(about="The whole of a page that stands outside the page frame (sign-in)."),
    },
    data=True,
    example='{% card label="Hosts" %}<p>Body</p>{% endcard %}',
    shape=card_frame,
    states=tags.CARD_STATES,
)
slotted(CARD, library=register)
