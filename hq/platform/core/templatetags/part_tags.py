"""The section part, which a template writes as a tag and a page built in code
(``section_tags``) draws through the same function, so the two look the same.

Not ``Library.simple_block_tag``, which parses only up to its end tag and
renders the body before the function runs, so a nested section could not head
itself a level down.
"""

from collections.abc import Callable, Mapping
from dataclasses import Field, fields
from typing import Any, cast, override

from django import template
from django.template import Context
from django.template.base import FilterExpression, Parser, Token
from django.template.library import TagHelperNode, parse_bits
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.page_parts import LAST_LEVEL, TOP_LEVEL, SectionPart
from hq.platform.core.part_examples import section
from hq.platform.core.template_literals import choices_of
from hq.platform.core.template_parts import Option, Part, Purpose

register = template.Library()

# The render context's own keys for the heading level the next section takes
# and for the heading ids sections have drawn, kept for the whole drawing of
# a page, its includes too.
_LEVEL = "hq.part_tags.level"
_IDS = "hq.part_tags.ids"


# The fields of SectionPart the tag fills itself rather than take as options:
# its heading first, its data_* options and its level.
_FILLED = frozenset({"heading", "data", "level"})


def _option(field: Field[Any]) -> Option:
    return Option(default=field.default, choices=choices_of(field.type), about=field.doc or "")


def _section() -> Part:
    named = {field.name: field for field in fields(SectionPart)}
    parts = ("content", "aside", "empty", "foot")
    return Part(
        purpose=Purpose.FRAME,
        name="section",
        rules="""
        `{% section "Agents" counts=agents lede="..." %}body{% aside %}a line, a link, a control{% empty
        %}No agent has connected yet.{% foot %}How to read the body.{% endsection %}` is a titled part of a
        page. The part draws the heading, its count, the frame and the spacing, so a page states only the
        content.

        - `counts` takes the rows themselves, never their number, so the count matches the body.
        - The aside holds a line that dates or sources the section, then its controls. Its words are quiet
          already.
        - `foot` says what a figure means, or where the numbers come from.
        - With no body the section draws its `empty` part, and with neither it draws nothing.
        - `more_label` and `more_url` link to the whole of what the section shows part of ("All records").
        - `figure=True` draws it as a `<figure>`, for a drawing with a title.
        - `fold=True` draws it closed with its head as the toggle, never a separate "Show all". `open`
          starts it open for any truthy value, such as a form's errors. With `line=True` it folds under
          another part's line, as a step's checks do, with no heading or frame.
        - A section inside a section, a card, a form or a dialog heads itself a level down and draws no
          frame.
        - A heading is plain words, and the part refuses markup in it. One that names a moment gives it as
          `moment`, in the form `when`: `{% section day.name moment=day.day when="day" %}`, or with no words
          where the moment is the whole heading.
        - `id` is the section's own. Two sections of one heading each name one.
        - `tracks=True` lays the section in the tracks of the grid it stands in, as the map's lanes are.
        """,
        classes=("section-fold", "section-line", "section-tracks"),
        pieces=("partials/_section_head.html",),
        partial="partials/_part_section.html",
        about="A titled part of a page in its frame, its head on the page and its body in the frame.",
        parts=parts,
        ordered={"heading": _option(named["heading"])},
        options={name: _option(field) for name, field in named.items() if name not in _FILLED},
        data=True,
        example='{% section "Agents" counts=agents %}<p>Body</p>{% aside %}A line.{% empty %}None yet.{% endsection %}',
        states=section.SECTION_STATES,
    )


SECTION = _section()


class SectionNode(TagHelperNode):
    def __init__(
        self, args: list[FilterExpression], kwargs: dict[str, FilterExpression], parts: dict[str, template.NodeList]
    ) -> None:
        super().__init__(SECTION, takes_context=False, args=args, kwargs=kwargs)
        SECTION.ruled(SECTION.compiled(kwargs), set(kwargs))
        self.child_nodelists = tuple(f"nodelist_{name}" for name in parts)
        for name, nodelist in parts.items():
            setattr(self, f"nodelist_{name}", nodelist)

    def _rendered(self, name: str, context: Context) -> SafeString:
        # Rendered by the page's own template, so escaped already.
        nodelist: template.NodeList = getattr(self, f"nodelist_{name}")
        return mark_safe(nodelist.render(context).strip())  # noqa: S308 - the template's own escaped output

    @override
    def render(self, context: Context) -> str:
        # Each value as the context holds it, which django-stubs declares as
        # an int or a SafeString.
        resolved = cast(tuple[list[Any], dict[str, Any]], self.get_resolved_arguments(context))
        args, options = resolved
        SECTION.held(options)
        data = {name.removeprefix("data_"): options.pop(name) for name in list(options) if name.startswith("data_")}
        heading = args[0] if args else ""
        options["moment"] = options.get("moment") or None
        # A name the context lacks resolves to "", which counts nothing.
        if options.get("counts") == "":
            options["counts"] = None
        return framed(
            context,
            heading,
            lambda: {"body" if name == "content" else name: self._rendered(name, context) for name in SECTION.parts},
            data=data,
            **options,
        )


def framed(context: Context, heading: str, drawn: Callable[[], Mapping[str, str]], **options: Any) -> SafeString:
    """A section drawn where ``context`` stands, headed a level under the one
    it stands in, whose parts ``drawn`` answers, each headed a level under it."""

    root = _kept(context)
    level = root.get(_LEVEL, TOP_LEVEL)
    part = SectionPart(heading=heading, level=level, **options)
    root[_LEVEL] = min(level + 1, LAST_LEVEL)
    try:
        parts = drawn()
    finally:
        root[_LEVEL] = level
    values = part.drawn(**parts, heading_id=unique_id(context, part.heading_id))
    if values is None:
        return SafeString("")
    assert context.template is not None  # noqa: S101 - a section draws only inside its page's template
    inside = context.new(values)
    return mark_safe(context.template.engine.get_template(SECTION.partial).render(inside).strip())  # noqa: S308 - the part's own escaped output


def _kept(context: Context) -> dict[str, Any]:
    """What this drawing of a page keeps across its parts and includes: the
    render context's first scope, whose values django-stubs declares as words."""

    return cast(dict[str, Any], context.render_context.dicts[0])


def drawn_ids(context: Context) -> set[str]:
    """Every id the parts have drawn on this page so far, which the next part
    to draw one numbers its own past."""

    drawn: set[str] = _kept(context).setdefault(_IDS, set())
    return drawn


def unique_id(context: Context, own: str) -> str:
    """The id this drawing takes (a heading's, a refused ask's note): its own,
    numbered past any other part on this page drew, so no two share one."""

    drawn = drawn_ids(context)
    unique, number = own, 1
    while unique in drawn:
        number += 1
        unique = f"{own}-{number}"
    drawn.add(unique)
    return unique


@register.tag(name="section")
def compile_section(parser: Parser, token: Token) -> SectionNode:
    options = list(SECTION.options)
    # Each option's default, which django-stubs narrows to an int.
    defaults: dict[str, Any] = {name: option.default for name, option in SECTION.options.items()}
    args, kwargs = parse_bits(
        parser,
        token.split_contents()[1:],
        list(SECTION.ordered),
        None,
        "data",
        tuple(option.default for option in SECTION.ordered.values()),
        options,
        defaults,
        "section",
    )
    if not args and "moment" not in kwargs:
        raise template.TemplateSyntaxError("section takes its heading, or the moment= its heading names")
    if not SECTION.admits(set(kwargs)):
        raise template.TemplateSyntaxError(SECTION.refused())
    found = {name: template.NodeList() for name in SECTION.parts}
    ahead = list(SECTION.parts)
    while True:
        found[ahead.pop(0)] = parser.parse((*ahead, "endsection"))
        marker = parser.next_token().contents
        if marker == "endsection":
            return SectionNode(args, kwargs, found)
        ahead = ahead[ahead.index(marker) :]


# The template contract reads a tag's declaration from what it wraps.
compile_section.__wrapped__ = SECTION  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare


class HeadedNode(template.Node):
    def __init__(self, nodelist: template.NodeList, *, top: bool = False) -> None:
        self.nodelist = nodelist
        self.top = top

    @override
    def render(self, context: Context) -> str:
        root = _kept(context)
        level = root.get(_LEVEL, TOP_LEVEL)
        root[_LEVEL] = TOP_LEVEL + 1 if self.top else min(level + 1, LAST_LEVEL)
        try:
            return self.nodelist.render(context)
        finally:
            root[_LEVEL] = level


@register.tag(name="headed")
def compile_headed(parser: Parser, token: Token) -> HeadedNode:
    """``{% headed %}body{% endheaded %}`` (its Part's rules)."""

    bits = token.split_contents()[1:]
    if bits not in ([], ["top"]):
        raise template.TemplateSyntaxError("headed takes nothing, or top")
    nodelist = parser.parse(("endheaded",))
    parser.delete_first_token()
    return HeadedNode(nodelist, top=bool(bits))


# The template contract reads a tag's declaration from what it wraps.
compile_headed.__wrapped__ = Part(  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
    purpose=Purpose.FRAME,
    name="headed",
    about="Wraps a body that already has a heading, so headings inside it start one level lower.",
    rules="""
    A part that draws its own title (a dialog, an insight card) wraps what it holds in `{% headed %}`,
    so a section inside heads itself a level under that title. `{% headed top %}` starts from the top
    level wherever the part stands, as a dialog does.
    """,
    # A title a part draws itself, as a dialog does, and a section under it.
    example=(
        '<h2>Example dialog</h2>{% headed top %}{% section "Example detail" %}'
        "<p>An example line under it.</p>{% endsection %}{% endheaded %}"
    ),
)
