"""A declared fact (``tables.Fact``) as ``partials/_fact.html`` sets it: its
value and each line under it drawn as any value is (``drawn_values``), and the
marks its band's columns are counted by read off its declaration."""

from collections.abc import Iterable
from dataclasses import replace
from hashlib import blake2s
from typing import Any

from django.utils.safestring import SafeString

from hq.platform.application.drawings import AllocationBar, Trend
from hq.platform.application.labels import Listed, capfirst, longest_run
from hq.platform.application.page_parts import html_attributes, tipped
from hq.platform.application.printable import format_html
from hq.platform.application.tables import Cell, Fact

from .drawn_values import Drawing, among_words, bare, block, joined, links, safe, value_html
from .template_parts import enclosed
from .templatetags.frame_tags import muted
from .templatetags.list_tags import LIST

# The most characters a run of a value's words (a word, or a figure held to
# its counted word) may hold and still fit a band's narrowest cell at the
# value's size; ``facts-band`` counts a band holding a longer one on the
# floor an identifier takes, so the run stands whole on its line.
_NARROW_RUN = 11


def drawn_fact(fact: Fact, context: Any) -> dict[str, Any]:
    """What ``_fact.html`` draws of ``fact``; nothing for one that says nothing."""

    said = fact.said
    if said.says_nothing and not (fact.press or fact.drawing):
        return {}
    drawing = Drawing.of(context, (said,))
    # The lines that are its value, several of them; what is under it follows.
    own = (len(Cell.saying(fact.value).lines) or len(said.lines)) if _plural(said) else 0
    words = (said.status.words if said.status else str(said.text)) or said.quoted
    # A panel that is one part's drawing heads itself.
    alone = [held.lines[0].piece for held in said.below if held.lines[0].piece]
    panel = drawing.pieces[alone[0]] if alone else ""
    return {
        "fact": fact,
        "tone": said.tone,
        "tip": html_attributes(tipped(fact.tip)),
        "value": _run(replace(_inked(said), lines=said.lines[:own]), drawing),
        "whole": not (said.readout or said.link) and longest_run(words) > _NARROW_RUN,
        "lines": [_line(line, drawing) for line in said.lines[own:] if not line.says_nothing],
        "id": fact.id or f"fact-each-{blake2s(_said(fact).encode(), digest_size=6).hexdigest()}",
        "each": safe(*(panel or block(held.lines, None, drawing) for held in said.below)),
        "panel": panel,
        # Its presses are all it says, so they stand as its value.
        "asks": said.says_nothing and bool(fact.press),
    }


def drawn_long(fact: Fact) -> bool:
    """Whether a line of readings or a bar of parts is drawn with it, which reads along a row."""

    match fact.drawing:
        case Trend(marks=drawn) | AllocationBar(drawn=drawn):
            return bool(drawn)
    return False


def drawn_heading(said: Cell, context: Any) -> SafeString:
    """What a run of facts is about, as a value is drawn."""

    return _run(said, Drawing.of(context, (said,)))


def _plural(said: Cell) -> bool:
    """Whether a value is several, a line each."""

    return bool(said.lines) and bare(said) and not said.parts


def _inked(said: Cell) -> Cell:
    """A value whose words are in a tone, as words alone: the fact it leads is in that tone, its ink the value's."""

    mark = said.status
    if not mark or mark.pill or any(given for name, given in mark.options.items() if name != "href"):
        return said
    return replace(said, status=None, text=capfirst(mark.parts[0]), url=mark.options.get("href") or "")


def _said(fact: Fact) -> str:
    """What a fact lists, which names its panel the same wherever and whenever it is drawn."""

    listed = (line for held in fact.said.below for line in held.lines)
    return "\n".join((str(fact.label), *(str(line.link or line.text) for line in listed)))


def _run(said: Cell, drawing: Drawing, *, later: bool = False) -> SafeString:
    """A value and what follows it on its line, as words where they hold a
    link; several values, names in code, or a dotted run of links or of things, which
    wraps only between them, as their list."""

    if _plural(said):
        return _several(said.lines, drawing)
    parts = _whole_parts(said)
    if len(parts) > 1 and all(part.link or links(part) for part in parts):
        return _dots(parts, drawing)
    if (
        bare(said)
        and len(said.parts) > 1
        and all(join == "spaced" and part.readout for join, part in said.parts.joined())
    ):
        return _items((value_html(part, None, drawing, own=False) for part in said.parts), "codes")
    drawn = joined(said, value_html(said, None, drawing, own=False, later=later), said.parts, None, drawing)
    return safe('<span class="prose">', drawn, "</span>") if among_words(said) else drawn


def _items(drawn: Iterable[SafeString], kind: str) -> SafeString:
    return enclosed(LIST, safe(*(safe("<li>", each, "</li>") for each in drawn)), kind=kind)


def _dots(parts: Iterable[Cell], drawing: Drawing) -> SafeString:
    return _items((_run(part, drawing, later=bool(at)) for at, part in enumerate(parts)), "dots")


def _several(lines: tuple[Cell, ...], drawing: Drawing) -> SafeString:
    """A value that is several, a line each, each after its label where they have one."""

    if not lines[0].header:
        return _items((_run(line, drawing) for line in lines), "down")
    pairs = ((line, _whole_parts(replace(line, text=""))) for line in lines)
    return _items(
        (
            format_html(
                "<span>{}</span> <div>{}</div>",
                line.text,
                _run(parts[0], drawing) if len(parts) == 1 else _dots(parts, drawing),
            )
            for line, parts in pairs
        ),
        "labeled",
    )


def _line(line: Cell, drawing: Drawing) -> SafeString:
    """A line under a value: links alone, a dotted run of words, which
    wraps only between its parts, else small print."""

    if line.cut:
        words = value_html(replace(line, cut=False, tip=""), None, drawing, own=False)
        return safe("<small>", muted(words, css="fact-cut", tip=line.tip or str(line.text)), "</small>")
    parts = _whole_parts(line)
    if len(parts) > 1 and not any(links(each) for part in parts for each in (part, *part.parts)):
        return _dots(parts, drawing)
    drawn = _run(line, drawing)
    alone = all(map(links, parts)) and not any(part.parts for part in parts)
    return drawn if alone else safe("<small>", drawn, "</small>")


def _whole_parts(line: Cell) -> list[Cell]:
    """Each part a dotted run wraps between, whole: a value and what stands after a space from it."""

    parts = [] if line.parts and bare(line) else [replace(line, parts=Listed(), muted=False)]
    for join, part in line.parts.joined():
        if join == "dots" or not parts:
            parts.append(part)
        else:
            parts[-1] = replace(parts[-1], parts=Listed(*parts[-1].parts, part, join="spaced"))
    return parts
