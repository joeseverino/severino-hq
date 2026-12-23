"""The page parts a template writes as tags, each drawn by its ``page_parts``
dataclass's partial, so a page built in a template and one built in code
look the same.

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

from hq.platform.application import page_parts
from hq.platform.application.page_parts import LAST_LEVEL, SECTION_PARTIAL, TOP_LEVEL, SectionPart
from hq.platform.application.ui import counted_forms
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
# its heading first, its parts, its data_* options and its level, and the body
# code draws in place of the tag's own.
_FILLED = frozenset({"heading", "data", "level", "template", "context"})


def _option(field: Field[Any]) -> Option:
    return Option(default=field.default, choices=choices_of(field.type), about=field.doc or "")


def _counted(noun: str, nouns: str) -> None:
    """Refuse a noun written without the plural a rule cannot spell for it."""

    if noun:
        counted_forms(noun, nouns or None)


def _section() -> Part:
    named = {field.name: field for field in fields(SectionPart)}
    parts = ("content", "aside", "empty", "foot")
    return Part(
        purpose=Purpose.FRAME,
        name="section",
        rules="""
        `{% section "Agents" counts=agents lede="..." %}body{% aside %}a line, a link, a control{% empty %}No
        agent has connected yet.{% foot %}How to read the body.{% endsection %}` is a titled part of a
        page: a `<section>` labeled by its heading. Its head stands on the page: the heading with its count
        standing in it, the lede under it and the aside beside it. Its body follows in the frame. After
        the body comes its foot, drawn only with one: the line that says how to read it (what a figure
        means, where the numbers come from), quieter than the body. The heading's line is one control
        tall, so a control beside it adds no height and heads in one row are one height. The aside is one
        box at the row's end, its words and then its controls, so its parts (a count, a dot, a link) wrap
        as one line of text, and it keeps to one line while the row has room for it. A long heading shares
        its row with the aside while it keeps 20rem there, its words wrapping beside it, so the aside takes
        a line of its own only when the two cannot share one. On a screen 640px wide or narrower, a
        phone's, the head is laid out as Primer's PageHeader lays out a narrow one: the heading at the
        row's start, a control in the aside (a button, a form's, an ask, a calendar's arrows) at that row's
        end, and the aside's words after the controls, on that row while they fit there and otherwise on
        the next from its start, filling it; words with no control are one box, from the row's start when
        they take a row of their own. A fold's head is the same head. The aside draws its words in the
        count's quiet voice,
        a link in it set at the size of its link to the rest, so a page writes the words alone. What draws its own edges, cells or fill fills the frame
        with no inset and no second border, as a card's flush list group does in Bootstrap. That is a
        table's region, a band of facts, a row of metrics, a month's grid, or a list whose rows carry
        their own padding. Prose, facts and the empty line sit in the frame's padding. With no body it
        draws its empty part as the empty state's line, followed by the link that fills it when
        `remedy_label` and `remedy_url` name one (`{% section "Receipts" remedy_label="Upload one"
        remedy_url=url %}{% empty %}No receipts.{% endsection %}`), and with neither it draws nothing.
        When it counts nothing, its heading stands without a 0 over the line that says none, so that line
        is read under the name of what is missing; a closed fold keeps its 0.

        Its count is of what it holds: `counts` takes the rows themselves (a list, a table's `things`), never
        their number, so the heading cannot say more or fewer than the body shows. `noun` words the count
        where the number alone would not say what it counts (`counts=groups noun="image"`, "3 images"), and
        `nouns` its plural, which a noun of more than one word is written with (`noun="key set" nouns="key sets"`).

        `more_label` and `more_url` end the aside with the quiet link to the whole of what the section
        shows part of ("View Estate", "All runs"), after a dot when the aside says something too, never a
        foot under the list. With no address the link is left out, so a page passes the one it has. A
        line that dates or sources a section goes beside its heading, not loose under it. A section whose
        rows are the latest of more names the rest as its `more_label` and `more_url`.

        `figure=True` draws the section as a `<figure>`, its head the `<figcaption>`, for a drawing (a
        chart, a calendar) whose title, line under it and legend are a section's head like any other. A
        section inside a section heads itself a level down inside the outer frame, and so does one inside
        any other frame (a card, a form, a band's cell). The frame's `--surface-inset` is 0 there, so its
        head draws no rule and its body adds no frame or inset of its own, and its heading is a quiet
        subheading as tall as its words, close over what it heads. A part that draws its own title
        (a dialog, an insight card) wraps what it holds in `{% headed %}…{% endheaded %}`, so a section
        inside heads itself a level under that title. A dialog is the frame of everything its body
        holds: a section, a form or a card there draws no frame of its own, and sections stand a stack gap
        apart. A `<pre>` in a
        section's body wraps and scrolls only
        in height. Two of one heading name their own ids, and `id` is the section's own (a link to it, a
        region refreshed in place).

        `fold=True` draws it closed with its head as its toggle (`open`, any truthy value such as a form's
        errors, starts it open), its count beside it; never a separate "Show all". With `line=True` it is
        a fold under another part's line (a step's checks): the disclosure mark alone, ending the line that
        already says its heading, its body under it, with no heading element and no frame. What it holds sits on
        a panel like its neighbors: a fold of one table has the table's region, and any other fold is a
        folded section, its body in the section's frame. `css` and `data_*` are the section's, on a
        landmark that never pads itself, whatever `css` names: the frame holds the padding.

        A section draws its head inside its frame, over a rule, unless its body is one table region and
        nothing else. Then its head stands above the frame so the table reaches its edges (`:has()` in
        surfaces.css decides; a page picks nothing). Frames that share a row start together, so in a
        flow (`{% layout %}`) a table section takes its head inside its frame; elsewhere it keeps its head above. A section's heading that follows a form,
        a table or a list in the same box starts a section of its own: `.section-head` clears what is
        above it by the stack gap, so it is never closer to what came before than to what it heads.

        `edge` takes a status tone (`{% section "Request" edge=entry.tone %}`) for a section that stands
        out from those beside it while it is in a state, such as a request waiting for a decision. The
        tone runs down the starting edge of whichever box frames it, and with no tone it has no edge.

        `tracks=True` lays a section in the tracks of the grid it stands in: it spans them, its head
        across them and its body's members in them, so sections one over another (the map's lanes) line
        their members up through one declaration of tracks, the grid's, and none declares its own.

        `fits=True` draws a section as wide as what it holds, up to its frame's (`section-fit`): a few
        short fields and facts read beside their names, the room past them left to the page. Its facts keep
        one pair to a row, and its title, a table's first column and its facts start on one line: the frame
        is inset by the row toggle's gutter, where a table whose rows open holds its toggles.

        A heading is plain words, never markup a filter draws (`|when`): `SectionPart` refuses markup in
        it, and a template meets that only as it renders. A heading that names a moment gives it as
        `moment`, in the `when` form `|when` takes, and the part draws the `<time>`: after the heading's
        words, quieter than them (`{% section day.name moment=day.day when="day" %}`), or as the whole
        heading when it has none (`{% section moment=month when="month" %}`). A page built in code builds
        the same part as `page_parts.SectionPart`, its body drawn from `template` and `context`, and writes
        `{{ part }}`. The part is the head, the frame and the spacing between, so a page states the
        content and never the spacing, the frame or the count's look.
        """,
        classes=("section-edge", "section-fit", "section-fold", "section-line", "section-tracks"),
        pieces=("partials/_section_head.html",),
        partial=SECTION_PARTIAL,
        marked_in=page_parts,
        about="A titled part of a page in its frame, its head on the page and its body in the frame.",
        parts=parts,
        ordered={"heading": _option(named["heading"])},
        options={name: _option(field) for name, field in named.items() if name not in _FILLED | set(parts)},
        data=True,
        public=True,
        refuses=(_counted,),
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
    about="A body under a heading its part draws itself, so a section in it heads itself a level below.",
    rules="""
    A part that draws its own title (a dialog's, an insight's) wraps what it holds in `{% headed %}`, so
    a section in it heads itself a level under the one a section where the part stands would take.
    `{% headed top %}` is a body under a title at the top level wherever the part stands (a dialog's),
    so a dialog opened from inside a section still heads its own sections a level under its title.
    """,
    # A title a part draws itself, as a dialog does, and a section under it.
    example=(
        '<h2>Example dialog</h2>{% headed top %}{% section "Example detail" %}'
        "<p>An example line under it.</p>{% endsection %}{% endheaded %}"
    ),
)
