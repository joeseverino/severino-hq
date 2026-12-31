"""The layout: how a page lays out a run of its sections, each way one kind
of one part, so no page writes a layout container of its own."""

from typing import Any

from django import template

from hq.platform.application.page_parts import html_attributes
from hq.platform.core.part_examples import layout
from hq.platform.core.template_parts import Option, Part, Purpose, slotted

register = template.Library()

# Each way a run of sections lays out, as layout.css draws it, and what it is for.
KINDS = {
    "flow": "as many to a row as keep each at least 22rem wide: the sections that close a page, a run of cards",
    "split": "a main and its companion, sized to what it holds, sharing a row while both keep a readable width",
    "row": "a line of small things (buttons, a name and its marks), wrapping where it is full",
}


def layout_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """The class and attributes the partial draws from what a page gave."""

    css = {
        "flow": "section-flow",
        "split": "split",
        "row": "layout-row",
    }
    named = {"id": given["id"]} | {
        option.replace("_", "-"): value for option, value in given.items() if option.startswith("data_")
    }
    return given | {"css": css[given["kind"]], "attributes": html_attributes(named)}


LAYOUT = Part(
    purpose=Purpose.FRAME,
    name="layout",
    rules="""
    A run of sibling sections or cards is one `{% layout %}`, the flow. It lays as many to a row as keep
    a readable width, and four to six in even rows. No page writes a layout's class or an auto-fit grid
    of its own (`lint:css`). An empty layout draws nothing.

    - Members are drawn in the order written, which is also the order they are read aloud. Write wide
      ones first, so the short ones after them share rows.
    - A table of four columns or more, or a fold, takes the whole row.
    - `kind="split"` sets content beside a narrower companion while both stay readable. A run of
      sections in the companion is a flow with `aside=True`.
    - `kind="row"` is a part's own line of small things.
    - Sections a view declares are laid out by `{% page_sections %}`.
    """,
    example=(
        '{% layout %}{% section "Example identity" %}<p>An example line.</p>{% endsection %}'
        '{% section "Example link" %}<p>Another example line.</p>{% endsection %}{% endlayout %}'
    ),
    states=layout.LAYOUT_STATES,
    classes=("layout-row", "section-flow", "split"),
    partial="partials/_layout.html",
    about="A run of a page's sections, laid out as its kind says.",
    options={
        "kind": Option(
            default="flow",
            choices=tuple(KINDS),
            about="; ".join(f"`{name}`, {about}" for name, about in KINDS.items()) + ".",
        ),
        "aside": Option(default=False, choices=(False, True), about="Drawn as an `<aside>`, a split's companion."),
        "id": Option(about="The layout's own id, for a region refreshed in place."),
    },
    data=True,
    shape=layout_frame,
)
slotted(LAYOUT, library=register)
