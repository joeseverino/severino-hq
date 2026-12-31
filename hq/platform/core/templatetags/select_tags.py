"""The select: a choice of one, which may say what is chosen in a status tone."""

from collections.abc import Iterable
from typing import Annotated, Any, Literal

from django import template

from hq.platform.application.tone import Tone
from hq.platform.core.part_examples import tags
from hq.platform.core.template_literals import Reads
from hq.platform.core.template_parts import Part, Purpose, slotted

register = template.Library()

SELECT_PARTIAL = "partials/_select.html"


def _named(name: str) -> str:
    if not name:
        raise ValueError("is the name its form posts the choice as")
    return name


def select(
    name: Annotated[str, Reads(_named)],
    options: Iterable[object] | None,
    chosen: object = None,
    label: str = "",
    id: str = "",
    tone: Tone | Literal[""] = "",
    every: str = "",
) -> dict[str, Any]:
    """A choice of one: its field's name, each option with whether it is the
    chosen one, and the tone's classes."""

    tone = Tone(tone) if tone else ""
    # None chooses the option with no value, as a field left at its default does.
    picked = str(chosen or "")
    # A value alone is its own words: a year, a port, a machine's name.
    pairs = tuple(option if isinstance(option, (tuple, list)) else (option, option) for option in options or ())
    if every:
        # A choice with no value of its own is a view's or an order's
        # default, named for what it shows, which "Any" would contradict.
        if any(not value for value, _ in pairs):
            raise template.TemplateSyntaxError(f"select every= narrows; {name} names its own default, so it picks")
        # With one choice of its own, none chosen, it narrows to what "Any"
        # shows already, so nothing is drawn.
        pairs = (("", f"Any {every}"), *pairs) if len(pairs) > 1 or picked else ()
    return {
        "name": name,
        "id": id,
        "label": label,
        "choices": [(str(value or ""), words, str(value or "") == picked) for value, words in pairs],
        "classes": f"toned tone-{tone}" if tone else "",
    }


SELECT = Part(
    purpose=Purpose.FORMS,
    name="select",
    about="A choice of one, which may say what is chosen in a status tone.",
    rules="""
    A choice of one drawn from data is
    `{% select "rule" choices chosen=rule label="What it sets" tone=tone %}`: its name, then an option
    for each `(value, words)`. A value alone is its own words.

    - `label` is heard only. With an `id` it is shown too, as a question's fields are (From, To, Port).
    - `tone` says the choice in a status tone.
    - A select that narrows names what it narrows (`every="type"`), which leads it with "Any type". The
      empty option comes only from `every=`. With one choice and none chosen it is not drawn.
    - A select that picks a view or an order offers only named choices, its default named for what it
      shows ("Main lanes"), never Any or All.
    """,
    partial=SELECT_PARTIAL,
    function=select,
    example=tags.SELECT,
)
slotted(SELECT, library=register)
