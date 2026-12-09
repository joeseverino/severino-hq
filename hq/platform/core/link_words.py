"""A link among words: markup that sets a link in line with letters is drawn
as words (`prose`), so base.css underlines the link at rest as it does in any
sentence (WCAG 1.4.1). The parts that hold such markup (a fact's value, a
list's item) decide it here from what they are handed, so no page marks it."""

import re
from html.parser import HTMLParser
from typing import override

from django.utils.safestring import SafeString, mark_safe

_LETTER = re.compile(r"[^\W\d_]")


class _Run(HTMLParser):
    """Whether markup is one run of words holding a link: letters and a link
    in line, outside every link, drawing and box set in the line (a state's
    pill, a chip). A line of small print already reads as words, and markup
    holding a block (a list, a paragraph) is never one run."""

    _BLOCKS = frozenset({"ul", "ol", "li", "div", "p", "table", "details", "figure"})
    _APART = frozenset({"a", "svg", "small", "button"})
    _BOXES = frozenset({"pill", "tag"})
    _VOID = frozenset({"br", "hr", "img", "input", "wbr", "source"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # Each element still open, and whether what it holds stands apart from the words.
        self.open: list[tuple[str, bool]] = []
        self.link = self.words = self.block = False

    def _apart(self) -> bool:
        return any(apart for _tag, apart in self.open)

    @override
    def handle_starttag(self, tag, attrs):
        boxed = not self._BOXES.isdisjoint((dict(attrs).get("class") or "").split())
        self.block = self.block or tag in self._BLOCKS
        self.link = self.link or (tag == "a" and not boxed and not self._apart())
        if tag not in self._VOID:
            self.open.append((tag, boxed or tag in self._APART))

    @override
    def handle_endtag(self, tag):
        tags = [name for name, _apart in self.open]
        if tag in tags:
            del self.open[len(tags) - 1 - tags[::-1].index(tag) :]

    @override
    def handle_data(self, data):
        self.words = self.words or (bool(_LETTER.search(data)) and not self._apart())


def among_words(markup: str) -> bool:
    """Whether ``markup`` sets a link among its words."""

    # Most markup holds no link, which settles it without parsing.
    if "<a" not in markup:
        return False
    run = _Run()
    run.feed(markup)
    return run.link and run.words and not run.block


# A list item's opening and closing tags, its class when it has one.
_ITEM = re.compile(r'<(/?)li\b(?:[^>]*?\sclass="([^"]*)")?[^>]*>')


def items_as_words(content: str) -> SafeString:
    """``content``, drawn already, with each of its own `<li>`s that sets a
    link among its words marked `prose`."""

    drawn: list[str] = []
    depth = done = 0
    opened: re.Match[str] | None = None
    for tag in _ITEM.finditer(content):
        if not tag.group(1):
            opened = tag if depth == 0 else opened
            depth += 1
            continue
        depth -= 1
        if depth or opened is None:
            continue
        drawn.append(content[done : opened.start()])
        drawn.append(_as_words(opened) if among_words(content[opened.end() : tag.start()]) else opened[0])
        done = opened.end()
    drawn.append(content[done:])
    return mark_safe("".join(drawn))  # noqa: S308 - a part of markup already drawn


def _as_words(opened: re.Match[str]) -> str:
    """An item's opening tag with `prose` among its classes."""

    tag, classes = opened[0], opened.group(2)
    if classes is None:
        return tag.replace("<li", '<li class="prose"', 1)
    if "prose" in classes.split():
        return tag
    at = opened.end(2) - opened.start()
    return f"{tag[:at]} prose{tag[at:]}"
