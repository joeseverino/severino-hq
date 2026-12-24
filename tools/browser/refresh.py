"""What lands on a page in place moves nothing on it: a refresh, nor while it is
under way, an answered press with what the server says of it, a live region drawn again.

A page about one thing asks for its readings once it is showing, and swaps
what it read into the page in place (partials/_visit_refresh.html): every part
of the content but the ask, through fragment.js. Nothing moves once a page is
drawn (CLAUDE.md, "Frontend quality bar"), so what the swap brings may say
more or less than what was drawn, and every box stays where it stood. A
Refresh pressed in a page's head is the same: what it says while under way
takes no room (static/js/ask.js), and its result is drawn in place. Any
other press is answered with the page it was pressed on and the line the
server says of how it went (partials/_messages.html), and a live region is
drawn again when the read set it names changes. WebKit keeps no layout-shift
record, and Chromium's says nothing of a region answered in place, whose
parts are new, so the boxes are read before and after.
"""

import re
from types import SimpleNamespace
from typing import override
from urllib.parse import urlsplit

from django.template.loader import render_to_string
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from hq.platform.application.markup_testing import within
from hq.platform.core.templatetags.action_tags import live_region
from hq.platform.core.tests.browser.answers import sent
from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.estate import ExampleEstateGate
from tools.browser.gate import streamed
from tools.browser.probes.settle import SETTLE

# A phone and a laptop.
LANDS_AT = (402, 1360)

# Every box a reader sees of a page's content: each part of it under the head,
# but the ask (which draws nothing), the dialogs and what stands over the page
# out of its flow (the messages) aside. Each is named by its place on the
# page, wherever a press has scrolled it to, never by a state class the answer
# changes.
BOXES = """([content, ask]) => [...document.querySelector(content).children]
.filter((box) => !box.matches(ask) && box.tagName !== 'DIALOG' && box.getClientRects().length
  && getComputedStyle(box).position !== 'fixed').map((box, place) => {
  const r = box.getBoundingClientRect();
  return `${place} ${box.tagName.toLowerCase()} at ${[r.x + scrollX, r.y + scrollY, r.width, r.height].map(Math.round).join(',')}`;
})"""
BOXES_ARGS = [SELECTORS["content"], SELECTORS["ask"]]

# The page laid out again from nothing, its markup and its script's state as
# they stand. An engine may keep a measure from the layout a page came by in
# steps (the next face of the stack before its own, which the gates hold back
# until asked for, `serving.static_file`; rows swapped into a table already
# laid out) that the same markup laid out whole does not have, a row a pixel
# off in WebKit on Linux. A landing moves nothing when what it brought lays
# out as what was drawn did, so both are measured laid out whole.
LAID_OUT_AFRESH = """() => {
  const root = document.documentElement;
  root.style.setProperty('display', 'none');
  root.getBoundingClientRect();
  root.style.removeProperty('display');
}"""

# Every element's size, unrounded, with its parent's place: what a failure
# names, since a box that grew says only that something in it did.
SIZES = """(content) => {
  const all = [...document.querySelectorAll(`${content} *`)];
  const place = new Map(all.map((element, at) => [element, at]));
  return all.map((element) => {
    const box = element.getBoundingClientRect();
    const said = element.textContent.trim().replace(/\\s+/g, ' ').slice(0, 30);
    return [`${element.tagName.toLowerCase()}.${element.className} ${box.width}x${box.height} "${said}"`,
      place.get(element.parentElement) ?? -1];
  });
}"""


def _innermost(before, after):
    """The elements whose size differs and that hold no other that does."""

    differ = {at for at, (was, now) in enumerate(zip(before, after, strict=False)) if was[0] != now[0]}
    holding = {after[at][1] for at in differ}
    return [f"{before[at][0]} -> {after[at][0]}" for at in sorted(differ - holding)][:12]


# What a press is answered with: the page it was pressed on, its ask drawn
# under way with a sentence longer than a head has room for. Its stream then
# says the estate changed, and the page asked again draws it ended.
_WAITING = "Waiting for HQ's playbook worker to take it, then reading it again."
_CHANGED = "id: 1\ndata: estate\n\n"


def _under_way(page, anchor):
    """``page`` with the ask ``anchor`` names (and its copy in the head's menu)
    drawn as asks.Ask draws work under way, followed as the estate changes."""

    def live(found):
        return (
            f'{found["open"]}{live_region("estate")} aria-busy="true"'
            f'{found["between"]}data-ask-state="queued"{found["rest"]}'
            f'<span class="ask-word">Queued</span><span class="ask-sentence">{_WAITING}</span>'
        )

    pattern = rf'(?P<open>id="{re.escape(anchor)}(?:-menu)?")(?P<between>[^>]*?)data-ask-state="idle"(?P<rest>.*?data-ask-word>)'
    return sent(re.sub(pattern, live, str(page), flags=re.DOTALL), page.headers)


# A line the server says of how a post went.
_DONE = SimpleNamespace(level_tag="success", message="Example done.")
_CONTENT = re.compile(r"(<main\b[^>]*\bid=\"content\"[^>]*>)")


def _said(page):
    """``page`` as the server answers a post made on it: its messages first
    in its content, as base.html draws them."""

    said = render_to_string("partials/_messages.html", {"messages": [_DONE]})
    return sent(_CONTENT.sub(lambda found: found[1] + said, str(page), count=1), page.headers)


def _address(url):
    """``url``'s path and query, as the estate holds each page it drew."""

    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


# A press any page offers in its content: a posting button no refusal dims,
# outside a fold's head, where pressing it is also the reader opening the fold.
_PRESSES = 'main button[form="hq-post"]:not([disabled], [aria-disabled="true"], summary *)'
# The read sets the page's live regions are drawn from.
_LIVE_SETS = "() => [...new Set([...document.querySelectorAll('[data-fragment-live]')].map((r) => r.dataset.fragmentLive).filter(Boolean))]"


# Set before the press, so a page loaded again is told apart.
_MARK = "() => { window.probeDrawn = true; }"
_STILL_DRAWN = "() => window.probeDrawn === true"
_BUSY = "() => !!document.querySelector('[data-ask][aria-busy=\"true\"]')"
_IDLE = "() => !document.querySelector('[data-ask][aria-busy=\"true\"]')"


def _head_asks(paths, pages):
    """The estate's pages whose own head holds an ask among its actions,
    read from what the server drew. A head an example draws in a shadow root
    (the Design page's gallery) is the example's, never the page's."""

    return [
        path
        for path in paths
        if any(
            "data-ask-button" in element.attrs and not element.shadowed
            for element in within(pages[path, ""], "class", "page-actions")
        )
    ]


class PressedRefreshBrowserTests(ExampleEstateGate):
    """Every page of the example estate with an ask in its head, pressed
    where a reader finds it, beside the title or in the head's menu: while
    the work is under way and once it lands nothing on the page has moved,
    and what it read is drawn in place, never offered as a link."""

    # Where the ask pressed posts, which this answers as HQ would, and the
    # ask's id and the page it was pressed on.
    pressed = ""
    asking = ""
    on = ""
    # The streams the page opened, held until it shows its work under way, so
    # the reading lands after, as a real one does. One a live part of the page
    # opened before the press is the page's one stream, which hears the press
    # land too.
    streams: list
    under_way = False
    # A press answered with what the server says of it, where the head's ask is not the one pressed.
    answering = False
    # The session has ended, so a script is answered 401 until the page is opened again.
    signed_out = False

    @override
    def start(self, **options):
        super().start(**options)
        # What the page asked to have drawn again since the press.
        self.redrawn = []

    @override
    def answer(self, route):
        request = route.request
        path = urlsplit(request.url).path
        if request.is_navigation_request():
            self.signed_out = False
        if self.signed_out and request.headers.get("x-requested-with"):
            route.fulfill(status=401)
            return
        if request.method == "POST" and self.answering:
            self.fulfill(route, _said(self.pages[self.on, ""]))
            return
        if request.method == "POST" and path == self.pressed:
            self.fulfill(route, _under_way(self.pages[self.on, ""], self.asking))
            return
        if self.pressed and request.headers.get("x-requested-with"):
            self.redrawn.append(path)
        super().answer(route)

    @override
    def stream(self, route):
        if self.under_way:
            streamed(route, _CHANGED)
        else:
            self.streams.append(route)

    def land(self):
        """The reading the press asked for arrives: every stream held, and
        any opened from now on, says the estate changed."""

        self.under_way = True
        for route in self.streams:
            streamed(route, _CHANGED)
        self.streams = []

    def press(self):
        """The head's ask, pressed beside the title, or in the head's menu
        where the head keeps it there."""

        beside = self.page.locator(self.css(SELECTORS["head_ask_button"])).first
        if beside.count() and beside.is_visible():
            pressing = beside
        else:
            self.page.locator(self.css(SELECTORS["head_menu"] + " > button")).first.click()
            pressing = self.page.locator(self.css(SELECTORS["head_menu_panel"] + " [data-ask-button]")).first
        self.pressed = urlsplit(pressing.get_attribute("formaction") or "").path
        self.asking = pressing.evaluate("(button) => button.closest('[data-ask]').id.replace(/-menu$/, '')")
        self.on = urlsplit(self.page.url).path
        self.page.evaluate(_MARK)
        pressing.click()

    def test_pressing_a_heads_ask_moves_nothing_and_draws_the_reading_in_place(self):
        pages = _head_asks(self.estate, self.pages)
        self.assertGreater(len(pages), 1, "the estate drew almost no head with an ask")
        for path in pages:
            for width in LANDS_AT:
                with self.subTest(page=path, width=width):
                    self.pressed, self.redrawn, self.streams, self.under_way = "", [], [], False
                    self.visit(path, width)
                    self.page.evaluate(LAID_OUT_AFRESH)
                    self.page.evaluate(SETTLE)
                    drawn = self.page.evaluate(BOXES, self.css(BOXES_ARGS))
                    sizes = self.page.evaluate(SIZES, self.css(SELECTORS["content"]))
                    self.press()
                    self.page.wait_for_function(_BUSY)
                    self.settle()
                    self.assertEqual(self.page.evaluate(BOXES, self.css(BOXES_ARGS)), drawn, "moved while under way")
                    self.land()

                    self.page.wait_for_function(_IDLE)
                    self.in_flight.settle(f"{path} at {width}px, landed")
                    self.settle()
                    self.assertTrue(self.page.evaluate(_STILL_DRAWN), "loaded the page again")
                    as_swapped = self.page.evaluate(BOXES, self.css(BOXES_ARGS))
                    self.page.evaluate(LAID_OUT_AFRESH)
                    self.page.evaluate(SETTLE)
                    grew = _innermost(sizes, self.page.evaluate(SIZES, self.css(SELECTORS["content"])))
                    self.assertEqual(
                        self.page.evaluate(BOXES, self.css(BOXES_ARGS)),
                        drawn,
                        f"moved once landed (as swapped: {as_swapped}; what differs: {grew})",
                    )
                    self.assertFalse(
                        self.page.locator(self.css(SELECTORS["head_offer"])).count(), "offered the reading"
                    )
                    self.assertTrue(self.redrawn, "drew nothing in place")
                    self.assertEqual(self.unanswered, [])

    def test_a_live_page_whose_session_ended_is_opened_again(self):
        """Its own address, whose sign-in then brings the reader back to it."""

        path = next(path for path in self.estate if "data-fragment-live=" in str(self.pages[path, ""]))
        self.streams = []
        self.visit(path, LANDS_AT[0])
        self.page.evaluate(_MARK)
        self.signed_out = self.under_way = True
        sets = self.page.evaluate(_LIVE_SETS)
        with self.page.expect_navigation():
            for route in self.streams:
                streamed(route, f"id: 1\ndata: {' '.join(sets)}\n\n")

        self.assertFalse(self.page.evaluate(_STILL_DRAWN))
        self.assertEqual(_address(self.page.url), path)

    def drawn(self):
        """The content's boxes as the page lays them out from nothing."""

        self.page.evaluate(LAID_OUT_AFRESH)
        self.page.evaluate(SETTLE)
        return self.page.evaluate(BOXES, self.css(BOXES_ARGS))

    def test_an_answered_press_and_a_live_region_drawn_again_move_nothing(self):
        """Every page of the estate with a press in its content or a live
        region: each read set its live regions follow changes and they are
        drawn again, then its first press is answered with what the server
        says of it, and every box of its content stays where it stood."""

        pages = [
            path
            for path in self.estate
            if 'form="hq-post"' in str(self.pages[path, ""]) or "data-fragment-live=" in str(self.pages[path, ""])
        ]
        self.assertGreater(len(pages), 1, "the estate drew almost no page with a press or a live region")
        # What was drawn again and what was answered in place, page by width.
        again, answered = set(), set()
        for path in pages:
            for width in LANDS_AT:
                with self.subTest(page=path, width=width):
                    self.pressed, self.redrawn, self.streams, self.under_way = "", [], [], False
                    self.answering, self.unanswered = False, []
                    self.visit(path, width)
                    drawn = self.drawn()
                    if sets := self.page.evaluate(_LIVE_SETS):
                        self.pressed, self.under_way = path, True
                        for route in self.streams:
                            streamed(route, f"id: 1\ndata: {' '.join(sets)}\n\n")
                        self.streams = []
                        self.in_flight.settle(f"{path} at {width}px, drawn again")
                        self.assertEqual(self.drawn(), drawn, f"moved when {', '.join(sets)} was drawn again")
                        again |= {(path, width)} if self.redrawn else set()
                    press = self.page.locator(f"{_PRESSES} >> visible=true").first
                    if not press.count():
                        continue
                    # The page it was pressed on, its query included: one address draws it so.
                    self.on, self.answering = _address(self.page.url), True
                    self.page.evaluate(_MARK)
                    # A press that asks first (a confirmation) posts nothing until it is answered.
                    posted = True
                    try:
                        with self.page.expect_request(lambda request: request.method == "POST", timeout=5000):
                            press.click()
                    except PlaywrightTimeout:
                        posted = False
                    self.in_flight.settle(f"{path} at {width}px, answered")
                    # One answered with another page (its form's own address) is a page drawn anew.
                    if posted and self.page.evaluate(_STILL_DRAWN) and _address(self.page.url) == self.on:
                        self.assertEqual(self.drawn(), drawn, "moved when its press was answered")
                        # A press its own form's region answers draws only that region, the page's messages aside.
                        answered |= {(path, width)} if self.page.locator(".messages").count() else set()
                    self.assertEqual(self.unanswered, [])
        self.assertGreater(len(again), 1, "almost no live region was drawn again")
        self.assertGreater(len(answered), 1, "almost no press was answered with what the server said of it")
