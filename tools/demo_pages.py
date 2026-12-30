"""What a reader sees on a drawn page: its open notifications and the way each
offers on, its links, and its text line by line; and a visit to one of the
built demo's."""

import re
from html import unescape
from html.parser import HTMLParser
from typing import NamedTuple, override
from urllib.parse import urlencode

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


class Ask(NamedTuple):
    """An address a page asks for as it stands in the markup, whether one of
    the Design page's examples, drawn in a shadow root, asks it, and whether a
    choice of a filter does."""

    address: str
    example: bool
    choice: bool = False


class _Asks(HTMLParser):
    """Every address on a page: what a tag links or loads, what a script
    reads from it (a region's own, data-fragment, is asked by its part,
    and no script reaches an example's), and
    where a filter asks, with each of its choices alone. A form that posts
    sends nothing in the demo, whose scripts answer its press."""

    def __init__(self):
        super().__init__()
        self.found: list[Ask] = []
        self._templates: list[bool] = []
        self._form: str | None = None
        self._select = ""

    def handle_starttag(self, tag, attrs):
        given = {name: value or "" for name, value in attrs}
        if tag == "template":
            self._templates.append("shadowrootmode" in given)
        for name, value in given.items():
            script = (
                name.startswith("data-")
                and not name.startswith("data-fragment")
                and value.startswith("/")
                and not any(self._templates)
            )
            if name in ("href", "src") or script:
                self._ask(value)
        if tag == "form":
            self._form = given.get("action", "") if given.get("method", "get").lower() == "get" else None
            if self._form is not None:
                self._ask(self._form)
        elif tag == "select":
            self._select = given.get("name", "")
        choice = self._select if tag == "option" else given.get("name") if given.get("type") == "checkbox" else ""
        if self._form is not None and choice and given.get("value"):
            self._ask(f"{self._form}?{urlencode({choice: given['value']})}", choice=True)

    def handle_endtag(self, tag):
        if tag == "template" and self._templates:
            self._templates.pop()
        elif tag == "form":
            self._form = None

    def _ask(self, address, *, choice=False):
        self.found.append(Ask(address, any(self._templates), choice))


def asks(page: str) -> list[Ask]:
    parser = _Asks()
    parser.feed(page)
    return parser.found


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
