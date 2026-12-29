"""Fragments in a real browser: a region fetched, refreshed and drawn again as fragment.js answers it."""

import re
from functools import partial
from html import unescape
from typing import override
from urllib.parse import parse_qsl, urlsplit

from django.contrib.auth import get_user_model
from django.template import RequestContext, Template
from django.test import Client, RequestFactory
from django.urls import reverse

from hq.platform.core.testing import thrown_away
from hq.platform.core.tests.browser.answers import answered
from hq.platform.core.tests.browser.catalog.common import part_page
from hq.platform.core.tests.browser.selectors import SELECTORS
from hq.platform.core.tests.browser.serving import ORIGIN
from tools.browser.fragment_probes import (
    _BOARD,
    _DECLINED,
    _ELSEWHERE,
    _FIXED,
    _FOCUS,
    _FRAGMENT_PROBE,
    _HELD,
    _PRESSED,
    _PROBE_STATE,
    _PROBE_STRIP,
    _REACHED,
    _REFUSED,
    _ROWS_SHOWN,
    _SAID,
    _SEEN,
    _VISIT_DONE,
    _VISIT_LIVE,
    KEEP_WHAT_IS_SPOKEN,
    LIST,
    NOTED,
    NOTED_REFUSED,
    _asking_dialog_probe,
    _asking_head_probe,
    _burst_page,
    _dialog_probe,
    _followed_dialog_probe,
    _keyed_probe,
    _posted,
    _rows_pages,
    _stored,
    _turns_page,
    _visit_control,
    noted_page,
)
from tools.browser.gate import BrowserGate, streamed
from tools.browser.probes.settle import SETTLE


class FragmentBrowserTests(BrowserGate):
    """The fragment primitive, in a browser: what it swaps, keeps and stops."""

    scripted = True
    # The calendar's month, and the month after it.
    calendar: str
    following: str
    # The rows page in each state a press leaves it.
    rows: dict[str, str]

    @classmethod
    @override
    def render(cls):
        with thrown_away():
            client = Client()
            client.force_login(get_user_model().objects.create_superuser(username="operator"))
            url = reverse("calendar:month")
            page = client.get(url)
            following = unescape(re.findall(r'href="([^"]+)" rel="next"', page.text)[0])
            cls.calendar, cls.following = url, following
            answers = {
                (url, ""): answered(page),
                (following, "calendar"): answered(client.get(following, headers={"X-Fragment": "calendar"})),
                (reverse("notification_count"), ""): answered(client.get(reverse("notification_count"))),
            }
        cls.rows = _rows_pages(answers[(url, "")])
        return answers

    @override
    def start(self, **options):
        super().start(**options)
        self.asked = []
        # The page's stream, held open until a test answers it.
        self.streams = []
        self.drawn = ""
        self.asking, *self.panels = _asking_dialog_probe()
        self.heads = _asking_head_probe()
        self.visit = _VISIT_DONE
        self.order = "ABC"
        self.posted = []
        # What the board is drawn after, the addresses answered slowly, and
        # each slow answer held with what it read when it was asked.
        self.board_read = "as drawn"
        # Whether HQ answers that the session has ended, and the last form token sent it.
        self.signed_out = False
        self.token = ""
        self.slow = set()
        self.waiting = []

    def answer_rows(self, route, parts):
        """The rows page. A press posts and is answered with the page as it
        then stands, where HQ redirects back to it: a route answers no
        redirect, and the page is found in either answer the same way."""

        request = route.request
        if request.method == "POST":
            fields = _posted(request)
            self.posted.append((parts.path, fields))
            row = parts.path.removeprefix("/probe-rows/").strip("/")
            if row == "broken":
                return route.fulfill(status=500, body="Example failure")
            if row == "refused":
                # Refused, and answered with another page that says why: what
                # a redirect elsewhere answers, which a route cannot send.
                said = Template(_ELSEWHERE).render(
                    RequestContext(RequestFactory().get("/probe/"), {"refused": _REFUSED})
                )
                return self.fulfill(route, part_page("Elsewhere", "", main=said))
            if row == "declined":
                # Refused, answered with the sentence alone (``refusal_response``).
                return route.fulfill(status=409, content_type="text/plain; charset=utf-8", body=_DECLINED)
            if row == "quiet":
                # What a view gives a script that asks with nothing to show.
                return route.fulfill(status=204)
            if row == "held":
                return self.fulfill(route, self.rows["held"])
            if row in {"aside", "loose"}:
                self.order = "marked"
            elif row != "plain":
                self.order = _PRESSED[(self.order, row, fields["action"])]
        return self.fulfill(route, self.rows[self.order])

    def answer_keyed(self, route, answer):
        """What a write answers: HQ's answer, a refusal, a failure of the
        server's own, or none at all."""

        self.posted.append((answer, _posted(route.request)))
        # A write's first sending and its first resend get no answer; the next, HQ's.
        if answer == "lost" and sum(each == "lost" for each, _ in self.posted) < 3:
            return route.abort()
        if answer == "broken":
            return route.fulfill(status=500, body="Example failure")
        if answer == "refused":
            return route.fulfill(status=400, content_type="text/plain; charset=utf-8", body="Example refused.")
        return self.fulfill(route, _FIXED["/probe-sent/"])

    @override
    def stream(self, route):
        self.streams.append(route)

    def opened_stream(self):
        """The page's one live stream, once the route above has held it.
        Playwright tells of a request before its route's handler runs, so a
        wait on the request alone can find no stream yet; each wait here lets
        the handler run."""

        (stream,) = self.arrived(self.streams, "The page opened no live stream.")
        return stream

    def arrived(self, routes, failure):
        """``routes`` once a route's handler has held one in it."""

        for _ in range(500):
            if routes:
                return routes
            self.page.wait_for_timeout(20)
        raise self.failureException(failure)

    def slow_answer(self):
        """Answers the one question held back, as it was answered when asked."""

        self.arrived(self.waiting, "No question was held back.").pop()()

    def answer_or_hold(self, address, answer):
        """Gives ``answer``, or holds it back while its address is slow."""

        if address not in self.slow:
            return answer()
        self.slow.discard(address)
        return self.waiting.append(answer)

    @override
    def respond(self, route):
        request = route.request
        parts = urlsplit(request.url)
        address = parts.path + (f"?{parts.query}" if parts.query else "")
        part = request.headers.get("x-fragment", "")
        self.asked.append((address, part))
        if self.signed_out:
            return route.fulfill(status=401)
        if parts.path == LIST and parts.query:
            return route.abort()
        if parts.path.startswith("/probe-rows/"):
            return self.answer_rows(route, parts)
        if parts.path == "/probe-keyed-form/":
            return self.fulfill(route, _keyed_probe())
        if parts.path.startswith("/probe-keyed/"):
            return self.answer_keyed(route, parts.path.removeprefix("/probe-keyed/").strip("/"))
        if parts.path == "/probe-turns/":
            board = _turns_page(int(dict(parse_qsl(parts.query)).get("turn", 1)), self.board_read)
            return self.answer_or_hold(address, partial(self.fulfill, route, board))
        if parts.path == "/probe-burst/":
            return self.answer_or_hold(address, partial(self.fulfill, route, _burst_page(self.board_read)))
        if parts.path == "/probe-noted/":
            return self.fulfill(route, noted_page())
        if parts.path == "/probe-noted/save/":
            # Refused with a sentence the first time, saved the next.
            fields = _posted(request)
            note, self.token = fields["note"], fields["csrfmiddlewaretoken"]
            self.posted.append((parts.path, note))
            if len(self.posted) > 1:
                return self.fulfill(route, noted_page(note))
            refused = {"status": 409, "content_type": "text/plain; charset=utf-8", "body": NOTED_REFUSED}
            return self.answer_or_hold(address, partial(route.fulfill, **refused))
        if parts.path == "/probe/":
            # The page hears what commits from the change it was drawn after.
            return self.fulfill(route, part_page("Probe", _FRAGMENT_PROBE, live=f"/live/?after={self.drawn}"))
        if (fixed := _FIXED.get(parts.path)) is not None:
            return self.fulfill(route, fixed)
        if parts.path == "/probe-strip/":
            return self.fulfill(route, _PROBE_STRIP)
        if parts.path == "/probe-dialog/":
            return self.fulfill(route, _dialog_probe())
        if parts.path == "/probe-asking-dialog/":
            return self.fulfill(route, self.asking)
        if parts.path == "/probe-panel/":
            return self.fulfill(route, self.panels.pop(0) if len(self.panels) > 1 else self.panels[0])
        if parts.path.startswith("/probe-followed-dialog/"):
            in_main = parts.path.endswith("/main/")
            return self.fulfill(route, _followed_dialog_probe(in_main=in_main)[0])
        if parts.path == "/probe-followed-panel/":
            return self.fulfill(route, _followed_dialog_probe(in_main=True)[1])
        if parts.path == "/probe-asking-head/":
            return self.fulfill(route, self.heads.pop(0) if len(self.heads) > 1 else self.heads[0])
        if parts.path == reverse("control_plane:visit"):
            # The control, as the readings it asked for stand: landed, unless a test says under way.
            posted = re.findall(r'name="(\w+)"\r\n\r\n([^\r]*)', request.post_data or "")
            form = dict(posted) if request.method == "POST" else dict(parse_qsl(parts.query))
            named = {name: form.get(name, "") for name in ("subject", "name", "refresh")}
            return self.fulfill(route, _visit_control(self.visit, **named))
        if (address, part) in self.pages:
            return self.fulfill(route, self.pages[(address, part)])
        return super().respond(route)

    def reach(self, row, title):
        """Opens the rows, marks the page, and puts the keyboard on ``row``'s button scrolled
        into view, as whether focus() scrolls is each engine's own; answers where the page is."""

        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        return self.button(row, title).evaluate(_REACHED)

    def refused_below(self, name, before="() => {}"):
        """Presses a button of the page's own, reached by scrolling down past the
        rows, and waits for the refusal: it is seen where the reader then looks."""

        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        self.page.evaluate(before)
        self.assertGreater(self.page.get_by_role("button", name=name, exact=True).evaluate(_REACHED), 0)
        self.page.keyboard.press("Enter")
        self.page.wait_for_function(f"() => ({_SAID})().length > 0")
        self.assertTrue(self.page.evaluate(_SEEN))

    def press(self, row, title):
        self.reach(row, title)
        self.page.keyboard.press("Enter")

    def button(self, row, name):
        return self.page.get_by_role("listitem").filter(has_text=f"Example {row}").get_by_role("button", name=name)

    def rows_are(self, order):
        self.page.wait_for_function(f"(order) => ({_ROWS_SHOWN})() === order", arg=order)

    def test_a_press_answers_in_place_and_the_keyboard_stays_on_the_pressed_button(self):
        self.press("C", "Move up")
        self.rows_are("ACB")

        # No page was loaded: the page is the one the press was made on, and
        # what base.html draws in the content (the message) came with it.
        self.assertTrue(self.page.evaluate("() => window.kept === true"))
        self.assertEqual(self.page.evaluate(_SAID), ["Example moved."])
        self.assertEqual(self.page.evaluate(_FOCUS), ["/probe-rows/C/", "up"])
        # What the plain post sends: the button's value, to the button's address.
        ((sent_to, body),) = self.posted
        self.assertEqual((sent_to, body["action"]), ("/probe-rows/C/", "up"))

    def test_a_row_moved_where_its_button_is_off_keeps_the_keyboard_in_the_row(self):
        self.press("B", "Move up")
        self.rows_are("BAC")

        self.assertTrue(self.page.evaluate("() => window.kept === true"))
        self.assertEqual(self.page.evaluate(_FOCUS), ["/probe-rows/B/", "down"])

    def test_a_deleted_row_hands_the_keyboard_to_the_row_after_it(self):
        at = self.reach("B", "Delete")
        self.page.keyboard.press("Enter")
        self.rows_are("AC")

        self.assertTrue(self.page.evaluate("() => window.kept === true"))
        self.assertEqual(self.page.evaluate(_FOCUS), ["/probe-rows/C/", "up"])
        # The rows are reached by scrolling, and the page stays where it was.
        self.assertGreater(at, 0)
        self.assertEqual(self.page.evaluate("() => window.scrollY"), at)

    def test_a_press_in_a_region_of_its_own_answers_only_that_region(self):
        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        self.page.get_by_role("button", name="Mark").focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("() => document.querySelector('[data-probe=aside]').textContent === 'Marked'")

        self.assertTrue(self.page.evaluate("() => window.kept === true"))
        self.assertEqual(
            self.page.evaluate("() => document.querySelector('[data-probe=other]').textContent"),
            "An example part beside the rows.",
        )

    def test_a_press_in_a_region_with_no_id_is_answered_in_the_content_around_it(self):
        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        self.page.get_by_role("button", name="Loose").click()
        self.page.wait_for_function("() => document.querySelector('[data-probe=aside]').textContent === 'Marked'")

        self.assertTrue(self.page.evaluate("() => window.kept === true"))

    def test_a_press_answered_with_no_page_shows_the_page_it_was_made_on(self):
        """What the press did is done, so an answer with nothing to place is
        read as the page; the content is never emptied in its place."""

        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        with self.page.expect_navigation(wait_until="load"):
            self.page.get_by_role("button", name="Quiet").click()

        self.assertFalse(self.page.evaluate("() => window.kept === true"))
        self.assertTrue(self.page.url.endswith("/probe-rows/"))
        self.assertEqual(self.page.evaluate(_ROWS_SHOWN), "ABC")

    def test_a_press_refused_keeps_the_page_and_says_why_once_among_its_messages(self):
        # The reader opened the card's fold (tables.js) before pressing.
        opens = "() => document.getElementById('probe-card').toggleAttribute('data-open', true)"
        for name, said, before in (
            ("Broken", "Couldn't send. Try again.", "() => {}"),
            # Sent on to another page.
            ("Refused", _REFUSED, "() => {}"),
            ("Declined", _DECLINED, "() => {}"),
            ("Held", _HELD, opens),
        ):
            with self.subTest(name):
                self.refused_below(name, before)

                self.assertTrue(self.page.evaluate("() => window.kept === true"))
                self.assertTrue(self.page.url.endswith("/probe-rows/"))
                self.assertEqual(self.page.evaluate(_ROWS_SHOWN), "ABC")
                self.assertEqual(self.page.evaluate(_SAID), [said])
        # Pressed on a card, it is never said inside it, and what was opened stays open.
        self.assertFalse(self.page.evaluate("() => document.querySelector('#probe-card [role=alert]') !== null"))
        self.assertTrue(self.page.evaluate("() => document.getElementById('probe-card').hasAttribute('data-open')"))

    def test_the_content_answers_no_link_or_form_of_its_own(self):
        """The page's content is a region only for presses: its own links and
        forms lead where they lead, as they did."""

        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        for role, name in (("link", "Again"), ("button", "Send")):
            with self.subTest(name), self.page.expect_navigation(wait_until="load"):
                self.page.evaluate("() => { window.kept = true; }")
                self.page.get_by_role(role, name=name).click()
            self.assertFalse(self.page.evaluate("() => window.kept === true"))

    def test_without_script_a_press_posts_and_its_answer_is_the_page(self):
        self.start(java_script_enabled=False)
        self.page.goto(f"{ORIGIN}/probe-rows/", wait_until="load")
        with self.page.expect_navigation(wait_until="load"):
            self.button("C", "Move up").click()

        self.assertEqual(self.page.evaluate(_ROWS_SHOWN), "ACB")
        ((sent_to, body),) = self.posted
        self.assertEqual((sent_to, body["action"]), ("/probe-rows/C/", "up"))

    def test_a_live_region_is_drawn_again_when_a_change_to_it_commits(self):
        from hq.platform.core import live

        self.drawn = live.now()
        with self.page.expect_request(lambda request: urlsplit(request.url).path == "/live/"):
            self.page.goto(f"{ORIGIN}/probe/", wait_until="load")
        self.page.evaluate(
            "() => { const first = document.querySelector('[data-fragment-part=\"first\"]');"
            " first.kept = true; first.open = true;"
            " document.querySelector('[data-fragment-part=\"second\"] [popovertarget]').click(); }"
        )
        stream = self.opened_stream()
        heard = dict(parse_qsl(urlsplit(stream.request.url).query))["after"]
        _stored()
        streamed(stream, live.said(*live.HUB.since(heard)))
        self.page.wait_for_function(
            "() => document.querySelector('[data-fragment-part=\"second\"]').textContent.includes('read again')"
        )
        state = self.page.evaluate(_PROBE_STATE, self.css(SELECTORS["fragment_failure"]))

        # The part that did not change is the same node, still open; the one
        # that did was replaced, its menu open as the reader left it. The
        # answer no longer draws it live, so it is no longer.
        self.assertTrue(state["first"])
        self.assertTrue(state["firstOpen"])
        self.assertEqual(state["second"].strip(), "Secondread again")
        self.assertTrue(state["secondOpen"])
        self.assertFalse(state["live"])

    def test_a_placeholder_waits_for_its_disclosure_and_refuses_a_whole_page(self):
        self.page.goto(f"{ORIGIN}/probe/", wait_until="load")
        self.page.wait_for_selector(self.css(SELECTORS["fragment_failure"]))
        state = self.page.evaluate(_PROBE_STATE, self.css(SELECTORS["fragment_failure"]))

        self.assertNotIn(("/probe-slot/", ""), self.asked)
        self.assertEqual(state["page"], ["Could not be read."])
        self.assertEqual(state["titles"], 0)

        self.page.locator(self.css(SELECTORS["fragment_fold"])).click()
        self.page.wait_for_function(
            "() => document.querySelector('[data-probe=\"fold\"]').textContent.includes('read when opened')"
        )
        self.assertEqual(self.asked.count(("/probe-slot/", "")), 1)

    def test_a_form_answered_in_place_sends_what_a_plain_submit_sends(self):
        self.page.goto(f"{ORIGIN}/probe-form/", wait_until="load")
        self.page.evaluate("() => document.querySelector('button[name=\"key\"]').click()")
        self.page.wait_for_function("() => document.getElementById('sent').textContent === 'sent'")

        sent = [urlsplit(address).query for address, _part in self.asked if address.startswith("/probe-sent/?")]
        # The button among the fields in tree order, beside the field of its name.
        self.assertEqual(
            [parse_qsl(query) for query in sent], [[("key", "field"), ("key", "button"), ("note", "last")]]
        )

    def test_a_dialog_reads_what_it_holds_back_when_it_opens_and_closes_by_its_own_button(self):
        self.page.goto(f"{ORIGIN}/probe-dialog/", wait_until="load")
        self.page.evaluate(SETTLE)
        self.assertNotIn(("/probe-slot/", ""), self.asked)

        self.page.evaluate("() => document.querySelector('[data-probe=\"open\"]').click()")
        self.page.wait_for_function("() => document.querySelector('dialog').textContent.includes('read when opened')")
        self.page.evaluate("() => document.querySelector('dialog [aria-label=\"Close\"]').click()")
        self.page.wait_for_function("() => !document.querySelector('dialog').open")
        self.assertEqual(self.asked.count(("/probe-slot/", "")), 1)

    def landed(self):
        """The readings asked for land, and the page's stream says so."""

        self.page.wait_for_function("() => document.querySelector('[data-fragment-live]')")
        self.visit = _VISIT_DONE
        streamed(self.opened_stream(), "id: 1\ndata: estate\n\n")

    def test_a_dialogs_panel_asks_for_its_readings_once_shown_and_fills_in_place(self):
        visit = (reverse("control_plane:visit"), "")
        self.visit = _VISIT_LIVE
        self.page.goto(f"{ORIGIN}/probe-asking-dialog/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        self.page.evaluate(SETTLE)
        # Shut, it is not being looked at: nothing is fetched or asked.
        self.assertNotIn(visit, self.asked)

        self.page.evaluate("() => document.querySelector('[data-probe=\"open\"]').click()")
        self.landed()
        self.page.wait_for_function("() => document.querySelector('dialog').textContent.includes('as it is now')")

        self.assertEqual(self.asked.count(visit), 1)
        # Fetched from the panel's own address, not the page the dialog is on.
        self.assertEqual(self.asked.count(("/probe-panel/", "")), 2)
        self.assertTrue(self.page.evaluate("() => window.kept === true"))

    def test_a_pages_ask_outlives_the_swap(self):
        self.visit = _VISIT_LIVE
        self.page.goto(f"{ORIGIN}/probe-asking-head/", wait_until="load")
        note = self.css(SELECTORS["page_note"])
        self.page.evaluate("(note) => { document.querySelector(note).was = true; }", note)
        self.landed()
        # Landed, everything but the ask is drawn again, the note with it,
        # and the new note is the one its form names.
        self.page.wait_for_function("() => document.querySelector('[data-probe=said]').textContent === 'as it is now'")
        state = self.page.evaluate(
            "(note) => ({asks: document.querySelectorAll('[data-ask]').length,"
            " newNote: document.querySelector(note).was !== true,"
            " named: [...document.querySelector('form[data-fragment-auto]').elements].some((field) => field.matches(note))})",
            note,
        )
        self.assertEqual(state, {"asks": 1, "newNote": True, "named": True})

    def test_a_press_followed_in_a_dialog_stays_when_the_page_does_not_draw_it(self):
        for where in ("main/", "frame/"):
            with self.subTest(where=where):
                self.streams.clear()
                address = f"/probe-followed-dialog/{where}"
                self.page.goto(f"{ORIGIN}{address}", wait_until="load")
                self.page.evaluate("() => document.querySelector('[data-probe=\"open\"]').click()")
                self.page.wait_for_function("() => document.querySelector('dialog [data-ask]')")
                stream = self.opened_stream()
                # The change it follows asks the page, which draws no such part.
                with self.page.expect_request(lambda request, address=address: urlsplit(request.url).path == address):
                    streamed(stream, "id: 1\ndata: estate\n\n")
                self.page.evaluate(SETTLE)

                state = self.page.evaluate(
                    "() => ({ask: !!document.querySelector('dialog [data-ask]'),"
                    " open: document.querySelector('dialog').open})"
                )
                self.assertEqual(state, {"ask": True, "open": True})

    def test_paging_the_calendar_asks_for_its_part_and_keeps_the_page(self):
        self.page.goto(f"{ORIGIN}{self.calendar}", wait_until="load")
        was = self.page.locator(self.css(SELECTORS["calendar_period"])).text_content()
        self.page.evaluate("() => { window.kept = true; }")
        self.page.locator(self.css(SELECTORS["calendar_next"])).focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function(
            "([period, was]) => document.querySelector(period).textContent !== was",
            arg=self.css([SELECTORS["calendar_period"], was]),
        )

        self.assertIn((self.following, "calendar"), self.asked)
        self.assertTrue(self.page.evaluate("() => window.kept === true"))
        self.assertTrue(self.page.url.endswith(self.following))
        # The keyboard is where it was: on the control that was pressed.
        self.assertEqual(self.page.evaluate("() => document.activeElement.getAttribute('rel')"), "next")

    def test_a_region_that_would_add_to_history_is_asked_the_ordinary_way(self):
        """Back restores no region's own entry, so a region asking to push
        one has its links followed as links."""

        self.page.goto(f"{ORIGIN}/probe-push/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        with self.page.expect_navigation(wait_until="load"):
            self.page.evaluate("() => document.querySelector('[data-probe=\"push\"]').click()")
        self.assertTrue(self.page.url.endswith("/probe-push/?turn=2"))
        self.assertFalse(self.page.evaluate("() => window.kept === true"))

    def forgive_lost_loads(self):
        """Chromium logs a request the route aborted as a failed load: the
        test's own doing, as a failed status is (gate's _FAILED_ANSWER)."""

        self.refusals = [heard for heard in self.refusals if "Failed to load resource: net::" not in heard]

    def lines(self):
        """The page's messages, as the reader sees them."""

        return self.page.evaluate(_SAID)

    def test_a_typed_search_that_fails_keeps_the_page_and_what_was_typed(self):
        self.page.goto(f"{ORIGIN}{LIST}", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        search = self.page.locator("[name=q]")
        search.press_sequentially("example")
        self.page.get_by_text("Couldn't load results.").wait_for()

        self.assertEqual((self.page.evaluate("() => window.kept"), search.input_value()), (True, "example"))
        self.forgive_lost_loads()

    def test_a_session_that_ends_keeps_what_was_typed_and_a_save_works_once_signed_in(self):
        """Reads nobody pressed for are told the session ended: the page says
        so once and offers a sign-in that leaves it standing. Signed in
        beside it, the line goes and the form is sent with the new token."""

        self.page.goto(f"{ORIGIN}/probe-noted/", wait_until="load")
        self.page.evaluate("() => { window.kept = true; }")
        self.page.locator("[name=note]").fill("example")
        self.signed_out = True
        for _ in range(2):
            self.page.evaluate("() => hqFragment.swap(document.getElementById('noted'), {background: true})")
        self.assertEqual(self.lines(), ["Signed out. Sign in to continue."])
        link = self.page.get_by_role("link", name="Sign in to continue.")
        self.assertEqual(link.evaluate("(link) => [link.href, link.target]"), [f"{ORIGIN}/probe-noted/", "_blank"])

        self.signed_out = False
        self.page.context.add_cookies([{"name": "csrftoken", "value": "example-after", "url": ORIGIN}])
        self.page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        link.wait_for(state="detached")
        self.page.get_by_role("button", name="Save").click()
        self.page.wait_for_function("() => document.querySelector('[data-fragment-status]').textContent")

        self.assertEqual(self.posted, [("/probe-noted/save/", "example")])
        self.assertEqual((self.token, self.page.evaluate("() => window.kept")), ("example-after", True))

    def test_a_write_form_takes_a_new_key_once_hq_has_answered_and_keeps_it_when_none_did(self):
        """A write no answer came back for is sent again with its key, so
        HQ acts on it once, until HQ answers, and is never said to have
        failed: the page says it is still trying, until it lands."""

        for answer, spent in (("ok", True), ("refused", True), ("broken", False), ("lost", True)):
            with self.subTest(answer):
                self.start()
                self.page.goto(f"{ORIGIN}/probe-keyed-form/", wait_until="load")
                key = f'form[action="/probe-keyed/{answer}/"] input[name="__retry_key"]'
                before = self.page.locator(key).input_value()
                self.page.locator(f'[data-probe="{answer}"]').click()
                if answer == "lost":
                    self.page.get_by_text("No connection. Still trying.").wait_for()
                if spent:
                    self.page.wait_for_function(
                        "([key, was]) => document.querySelector(key).value !== was", arg=[key, before]
                    )
                # Over once the server has seen it and the page has settled.
                self.page.wait_for_function("() => document.readyState === 'complete'")
                self.page.evaluate(SETTLE)
                after = self.page.locator(key).input_value()

                sent = [fields["__retry_key"] for each, fields in self.posted if each == answer]
                self.assertEqual(sent, [before] * (3 if answer == "lost" else 1))
                self.assertEqual(self.lines(), [])
                if spent:
                    self.assertRegex(after, r"^web:[0-9a-f]{48}$")
                else:
                    self.assertEqual(after, before)
                self.forgive_lost_loads()

    def board(self):
        return self.page.evaluate(_BOARD)

    def read_again(self, stream):
        """HQ draws the board after another change, and the page hears it."""

        self.board_read = "read again"
        streamed(stream, "id: 1\ndata: estate\n\n")

    def turned_and_read(self):
        self.page.wait_for_function(
            "() => document.querySelector('[data-probe=turn]').textContent === 'Turn 2'"
            " && document.querySelector('[data-probe=read]').textContent === 'read again'"
            " && !document.querySelector('[aria-busy]')"
        )
        self.page.evaluate(SETTLE)
        return self.board()

    def test_a_burst_of_changes_asks_its_page_once_more_when_the_first_answer_lands(self):
        """Whatever parts it names, a change heard while the page is being
        read is read with every other once that read is in."""

        self.page.goto(f"{ORIGIN}/probe-burst/", wait_until="load")
        self.slow = {"/probe-burst/"}
        streamed(
            self.opened_stream(),
            "".join(f"data: {sets}\n\n" for sets in ("run", "notifications", "run", "run notifications")),
        )
        self.arrived(self.waiting, "The change's read was not asked.")
        self.page.evaluate(SETTLE)
        under_way = self.asked.copy()
        self.board_read = "read again"
        self.slow_answer()
        self.page.wait_for_function(
            "() => ['item', 'runs'].every((id) => document.getElementById(id).textContent === 'read again')"
        )
        self.page.evaluate(SETTLE)

        opened, first, again = ("/probe-burst/", ""), ("/probe-burst/", "runs"), ("/probe-burst/", "")
        self.assertEqual([each for each in under_way if each[0] == "/probe-burst/"], [opened, first])
        self.assertEqual([each for each in self.asked if each[0] == "/probe-burst/"], [opened, first, again])

    def test_a_slow_read_overtaken_by_the_readers_own_never_overwrites_it(self):
        """A change's read still out when the reader turns a page lands
        under their answer, never over it, and is read again as they left it."""

        self.page.goto(f"{ORIGIN}/probe-turns/", wait_until="load")
        self.slow = {"/probe-turns/"}
        self.read_again(self.opened_stream())
        self.arrived(self.waiting, "The change's read was not asked.")
        self.page.locator("[data-probe=next]").click()
        self.page.wait_for_function("() => document.querySelector('[data-probe=turn]').textContent === 'Turn 2'")
        self.slow_answer()
        board = self.turned_and_read()

        self.assertEqual((board["turn"], board["address"]), ("Turn 2", "?turn=2"))
        self.assertIn(("/probe-turns/?turn=2", ""), self.asked[-1:])

    def test_a_change_heard_while_the_reader_waits_is_read_after_their_answer(self):
        """The reader's answer is never ended by a read nobody pressed for:
        the change is read once it is in, from where it left the page."""

        self.page.goto(f"{ORIGIN}/probe-turns/", wait_until="load")
        stream = self.opened_stream()
        self.slow = {"/probe-turns/?turn=2"}
        self.page.locator("[data-probe=next]").click()
        self.arrived(self.waiting, "The turn was not asked.")
        self.read_again(stream)
        self.page.evaluate(SETTLE)
        self.slow_answer()
        board = self.turned_and_read()

        self.assertEqual((board["turn"], board["address"]), ("Turn 2", "?turn=2"))
        self.assertNotIn(("/probe-turns/", ""), self.asked[1:])

    def test_a_live_read_keeps_what_the_reader_is_typing_and_where(self):
        """A field the reader changed keeps their value, the keyboard and its
        selection stay where they were, a field they left takes HQ's new
        value, and nothing on the page moves."""

        self.page.goto(f"{ORIGIN}/probe-turns/", wait_until="load")
        stream = self.opened_stream()
        self.page.locator("[name=other]").fill("chosen")
        self.page.locator("[name=kind]").select_option("b")
        note = self.page.locator("[name=note]")
        note.fill("typed by hand")
        note.evaluate("(field) => field.setSelectionRange(2, 5)")
        before = self.board()
        self.read_again(stream)
        self.page.wait_for_function("() => document.querySelector('[data-probe=read]').textContent === 'read again'")
        self.page.evaluate(SETTLE)
        after = self.board()

        self.assertEqual(after["values"], ["typed by hand", "chosen", "read again", "b"])
        self.assertEqual((after["focus"], after["selection"]), ("note", [2, 5]))
        self.assertEqual((after["top"], after["scroll"], after["busy"]), (before["top"], before["scroll"], 0))

    def noted(self):
        return self.page.evaluate(NOTED)

    def test_a_refused_form_says_its_sentence_keeps_its_edit_and_sends_again(self):
        """A form answered in place is sent once while it is out, says the
        server's sentence on its line and to assistive technology, keeps the
        reader's words and the keyboard on its button, and sends again when
        pressed again."""

        self.page.add_init_script(KEEP_WHAT_IS_SPOKEN)
        self.page.goto(f"{ORIGIN}/probe-noted/", wait_until="load")
        self.page.locator("[name=note]").fill("example")
        self.slow = {"/probe-noted/save/"}
        save = self.page.get_by_role("button", name="Save")
        save.focus()
        self.page.keyboard.press("Enter")
        self.arrived(self.waiting, "The form was not sent.")
        self.page.keyboard.press("Enter")
        self.page.evaluate(SETTLE)
        sending = self.noted()
        self.slow_answer()
        self.page.wait_for_function(
            "(said) => document.querySelector('[data-fragment-status]').textContent === said", arg=NOTED_REFUSED
        )
        self.page.evaluate(SETTLE)
        refused = self.noted()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function(
            "() => document.querySelector('[data-probe=saved]').textContent === 'Saved example.'"
        )
        self.page.evaluate(SETTLE)
        saved = self.noted()

        self.assertEqual((sending["heard"], sending["busy"] > 0), ("Working…", True))
        self.assertEqual(
            refused, {"line": NOTED_REFUSED, "heard": NOTED_REFUSED, "focus": "Save", "note": "example", "busy": 0}
        )
        self.assertEqual(self.posted, [("/probe-noted/save/", "example")] * 2)
        self.assertEqual((saved["heard"], saved["focus"], saved["busy"]), ("Saved example.", "Save", 0))
