"""The shapes no template writes, each a defect in any markup.

Each ``Shape`` names what it finds in a template's source and what to write
instead. HQ's template loader (``template_engine``) refuses a template of HQ
that writes one as it loads. Each shape carries the sources it refuses and
keeps, which one test walks.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from .template_source import OPEN_COMMENT, Find, Source, matched, tagged, within

_DOTS, _ARROWS = "·•", "→←↗↑↓›‹»«"


def _typed_marks(source: Source) -> Iterator[int]:
    """Each dot, and each arrow a reader hears, typed as text."""

    def visit(around: list[tuple[str, dict]], data: str) -> Iterator[int]:
        tags = {tag for tag, _ in around}
        if tags & {"title", "script", "style"}:
            return iter(())
        # A name given to a control replaces its text; a landmark's does not.
        unheard = "kbd" in tags or any(
            named.get("aria-hidden") == "true" or (tag in {"a", "button"} and named.get("aria-label"))
            for tag, named in around
        )
        return (at for at, mark in enumerate(data) if mark in _DOTS or (mark in _ARROWS and not unheard))

    return source.walked(visit)


def _nested_forms(source: Source) -> Iterator[int]:
    """Each form opened while another is open."""

    depth = 0
    for match in re.finditer(r"<(/?)form\b", source.masked, re.IGNORECASE):
        if match.group(1):
            depth = max(depth - 1, 0)
            continue
        depth += 1
        if depth > 1:
            yield match.start()


@dataclass(frozen=True, kw_only=True)
class Shape:
    """What no template may write, with what to write instead."""

    name: str
    said: str
    instead: str
    find: Find
    refuses: tuple[str, ...]
    keeps: tuple[str, ...] = ()


SHAPES = (
    Shape(
        name="live-region",
        said="A live region's hooks written by hand, where the live region part draws them from a declared read set.",
        instead='<div{% live_region "estate" drawn at=url %}>, or a part\'s data_fragment_live= option',
        find=matched(r"data-fragment-live"),
        refuses=('<div data-fragment="" data-fragment-live="estate">',),
        keeps=('<div{% live_region "estate" drawn %}>', '{% card data_fragment_live="run" %}A{% endcard %}'),
    ),
    Shape(
        name="query",
        said="A query added to an address by hand, where the with_query tag adds and encodes it.",
        instead="{% with_query url name=value as named_url %}, or {% with_query url name=value %} where it stands",
        find=matched(r"\|add:\s*[\"'][?&]|(?:\}\}|%\})(?:\?|&(?:amp;)?)[\w.-]+="),
        refuses=('<a href="{{ url }}?page=2">A</a>', '{{ url|add:"?page=2" }}'),
        keeps=('<a href="?all=1">A</a>',),
    ),
    Shape(
        name="stretched-shape",
        said="A round shape or text inside a stretched drawing, which distorts it.",
        instead="a dot as a zero-length line of class chart-dot, and a label in the unscaled svg.chart-labels layer",
        find=lambda source: (
            start
            for start in tagged("svg", r"[\s}]preserveAspectRatio=[\"']none[\"']")(source)
            if re.search(r"<(?:circle|ellipse|text)\b", source.masked[start : source.masked.find("</svg", start)])
        ),
        refuses=('<svg preserveAspectRatio="none"><circle r="1"></circle></svg>',),
        keeps=('<svg><circle r="1"></circle></svg>',),
    ),
    Shape(
        name="typed-mark",
        said="A dot or an arrow typed as text, which a reader hears.",
        instead="{% dot %} between two parts, a .dot-list for a run of parts, {% arrow %} after a link",
        find=_typed_marks,
        refuses=("<p>{{ a }} &middot; {{ b }}</p>", '<a href="{{ url }}">All &rarr;</a>'),
        keeps=(
            '<span aria-hidden="true">→</span><a aria-label="Next" href="{{ url }}">&rsaquo;</a><kbd>↑</kbd>',
            '<span data-tip="{{ a }} · {{ b }}">{{ a }}</span><title>{{ a }} · HQ</title>',
        ),
    ),
    Shape(
        name="code-block",
        said="A code block a keyboard cannot reach, though it scrolls in its own box.",
        instead='<pre tabindex="0">',
        find=tagged("pre", without=r"[\s}]tabindex=\"0\""),
        refuses=("<pre>{{ log }}</pre>",),
        keeps=('<pre tabindex="0">{{ log }}</pre>',),
    ),
    Shape(
        name="control-in-summary",
        said="A control inside a summary, which is the control that opens its disclosure.",
        instead="the link or button in the disclosure's body",
        find=within(
            "summary",
            r"<(?:a|button|input|select|textarea)\b|\btabindex=|\{%\s*(?:entity|button|cell_line|page_action)\b",
        ),
        refuses=('<summary>More <a href="{{ url }}">all</a></summary>',),
        keeps=("<summary>More</summary>",),
    ),
    Shape(
        name="nested-form",
        said="A form opened inside a form, whose opening tag the parser drops, so the inner form's end closes the outer one.",
        instead="one form, or the second after the first closes",
        find=_nested_forms,
        refuses=('<form method="post"><form method="post"></form></form>',),
        keeps=('<form method="post"></form><form method="post"></form>',),
    ),
    Shape(
        name="open-comment",
        said="A comment left open on its line, which Django prints on the page.",
        instead="{# #} closed on its line, or {% comment %} for a longer note",
        find=lambda source: (match.start() for match in OPEN_COMMENT.finditer(source.text)),
        refuses=("{# A note\nthat runs on #}",),
        keeps=("{# A note #}\n{% comment %}\nA longer note\n{% endcomment %}",),
    ),
    Shape(
        name="dollar-amount",
        said='A dollar sign before a value, which writes a negative amount as "$-5.00".',
        instead="{{ amount|money }}",
        find=matched(r"\$\{\{"),
        refuses=("<td>${{ total|floatformat:2 }}</td>",),
        keeps=("<td>{{ total|money }}</td>",),
    ),
    Shape(
        name="command-url",
        said="A command's address built by hand, which encodes its target as the form does not read it.",
        instead="the link command_url builds (action_links)",
        find=matched(r"""\{%\s*url\s+["']command["']"""),
        refuses=("""<a href="{% url 'command' name %}?target={{ key }}">Run</a>""",),
        keeps=('<a href="{{ action.url }}">Run</a>',),
    ),
    Shape(
        name="link-address",
        said="A link's address written by hand, which leads its reader to a page that may refuse them.",
        instead="<a{{ url|href }}>, whose filter writes no address its reader may not open",
        # A place on this page (`#id`, `?query`) is its reader's already, and an
        # empty address is a script's to fill.
        find=tagged("a", r"""\shref\s*=\s*(?!["']?[#?]|""|'')"""),
        refuses=(
            '<a href="{{ url }}">All</a>',
            '<a class="all" href=\'{% url "projects:list" %}\'>All</a>',
            '<a href="/projects/">All</a>',
        ),
        keeps=(
            '<a class="all"{{ url|href }}>All</a>',
            '<a href="#content">Skip to content</a>',
            '<template><a href=""></a></template>',
        ),
    ),
)


def hand_drawn(source: str) -> list[tuple[int, str]]:
    """Each shape a template writes, by line: what it is and what to write instead."""

    read = Source(source)
    return sorted(
        (read.line(at), f"{shape.said} Write {shape.instead}.") for shape in SHAPES for at in set(shape.find(read))
    )
