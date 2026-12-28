"""What a reader sees on a drawn page: its open notifications and the way each
offers on, its links, and its text line by line; and a visit to one of the
built demo's."""

import re
from html import unescape
from html.parser import HTMLParser
from typing import override

from tools.browser.in_flight import InFlight

# Until the page is the document a visitor stays on: demo-theme.js opens the
# saved copy of an address with a query in its place before anything is drawn
# (``hqDemo.leaving``), and the load of the address can end before the copy's
# begins. An address with no query, or a query it holds no copy of, stays.
LANDED = "() => window.hqDemo?.leaving === false"


class Visit(InFlight):
    """What a page of the built demo has asked for, once a visitor has landed on it."""

    @override
    def landed(self) -> None:
        self.page.wait_for_function(LANDED)


class _OpenItems(HTMLParser):
    """Each notification on a page outside the part that holds what was
    dismissed, by its id, and whether its row offers a way on: a control
    that ends its line, or else a title that opens the work it waits on."""

    def __init__(self):
        super().__init__()
        self.offers: dict[str, bool] = {}
        self._row = ""
        self._controls = False
        self._aside: list[str] = []
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        found = {name: value or "" for name, value in attrs}
        if self._aside:
            self._depth += tag == self._aside[0]
        elif "data-dismissed" in found:
            self._aside, self._depth = [tag], 1
        elif "data-notification-row" in found:
            self._row, self._controls = found.get("id", ""), False
            self.offers[self._row] = False
        elif tag == "tr":
            self._row = ""
        elif "row-actions" in found.get("class", "").split():
            self._controls = True
        elif self._row and (
            (self._controls and tag in ("a", "button"))
            or (tag == "a" and "data-notification-title" in found and found.get("href"))
        ):
            self.offers[self._row] = True

    def handle_endtag(self, tag):
        if self._aside and tag == self._aside[0]:
            self._depth -= 1
            if not self._depth:
                self._aside = []


def _offers(page: str) -> dict[str, bool]:
    parser = _OpenItems()
    parser.feed(page)
    return parser.offers


def open_items(page: str) -> list[str]:
    return list(_offers(page))


def dead_ends(page: str) -> list[str]:
    """The open notifications whose row offers no way on, by id."""

    return [item for item, offered in _offers(page).items() if not offered]


class _Anchors(HTMLParser):
    """Each link on a page, its attributes by name, and the ids of the
    dialogs it sits in."""

    def __init__(self):
        super().__init__()
        self.anchors: list[tuple[dict[str, str], tuple[str, ...]]] = []
        self._dialogs: list[str] = []

    def handle_starttag(self, tag, attrs):
        found = {name: value or "" for name, value in attrs}
        if tag == "dialog":
            self._dialogs.append(found.get("id", ""))
        elif tag == "a":
            self.anchors.append((found, tuple(self._dialogs)))

    def handle_endtag(self, tag):
        if tag == "dialog" and self._dialogs:
            self._dialogs.pop()


def anchors(page: str) -> list[tuple[dict[str, str], tuple[str, ...]]]:
    parser = _Anchors()
    parser.feed(page)
    return parser.anchors


def visible_lines(page: str) -> list[str]:
    """The text a reader sees in ``<main>``, one line per block."""

    main = re.search(r"<main.*?</main>", page, re.DOTALL)
    return lines(main.group(0)) if main else []


def lines(markup: str) -> list[str]:
    """The text a reader sees in ``markup``, one line per block."""

    text = re.sub(r"<(script|style|template)[^>]*>.*?</\1>", "", markup, flags=re.DOTALL)
    # A newline in the markup is a space on screen; only a block starts a line.
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"</?(?:p|div|li|dd|dt|td|th|h\d|section|header|footer|ul|ol|dl)\b[^>]*>", "\n", text)
    text = unescape(re.sub(r"<[^>]+>", "", text))
    return [line for line in (re.sub(r"\s+", " ", raw).strip() for raw in text.split("\n")) if line]
