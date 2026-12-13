"""A form in a real browser: what a press sends while the form says it is
working, and what a long form's closing row does as it is edited."""

from typing import override
from urllib.parse import parse_qs

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.template import Context, Template
from django.test import Client

from hq.domains.projects.models import Project
from hq.domains.projects.services import DEPENDENCY_UPDATES
from hq.platform.application.capabilities import capability_words
from hq.platform.application.command_routes import command_url
from hq.platform.application.pages import PageAction
from hq.platform.application.tables import Cell, DataTable, Row, TableColumn
from hq.platform.core.tests.browser.answers import answered
from hq.platform.core.tests.browser.selectors import SELECTORS
from hq.platform.core.tests.browser.serving import NONCE, ORIGIN
from tools.browser.gate import BrowserGate
from tools.browser.probes.settle import PAINTED

# A page of HQ's sheets and app.js, after the fragment.js it builds on, with
# the form a posting button posts.
_PAGE = """{% load stylesheet_tags %}<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{{ title }}</title>
{% stylesheets %}{% include "scripts/fragment.html" %}
<script defer src="{{ static }}js/app.js" nonce="{{ nonce }}"></script></head>
<body><main class="content">{{ content }}</main>
<form id="hq-post" method="post" hidden></form></body></html>"""

# A settings form as an extension draws one: a table of rows in a section's
# frame, each with a select in a control cell and a row's own posting button,
# then the closing row pinned once the form changes, and a part after the frame.
_SETTINGS = (
    '{% section "Example settings" %}<form method="post" action="/example/settings/">'
    "{% data_table accounts %}"
    '{% include "partials/_form_actions.html" with verb="Save changes" bar=True only %}'
    "</form>{% endsection %}<p data-after>An example line after the settings.</p>"
)


def _accounts() -> DataTable:
    """The settings' table: a group to choose for each account, and its own posting button."""

    form = forms.Form()
    for row in range(1, 25):
        form.fields[f"group-{row}"] = forms.ChoiceField(
            label="Group", choices=[("", "No example group"), ("example", "Example")], required=False
        )
    remove = PageAction._built(label="Remove", url="/example/remove/", method="post")
    columns = (TableColumn("Account", kind="identifier"), TableColumn("Group", kind="control"))
    rows = tuple(
        Row((Cell(f"Example account {row}"), Cell(field=form[f"group-{row}"])), actions=(remove,))
        for row in range(1, 25)
    )
    return DataTable("Example accounts", columns, rows)


def _page(content, title="Example", **values):
    """``content``, through HQ's tags, alone in a page's main."""

    drawn = Template("{% load table_tags %}" + content).render(Context(values))
    return Template(_PAGE).render(
        Context({"static": settings.STATIC_URL, "nonce": NONCE, "csp_nonce": NONCE, "content": drawn, "title": title})
    )


# Where each part below the closing row stands, and how tall the row is.
_BELOW = """([bar, frame]) => {
  const box = (selector) => document.querySelector(selector).getBoundingClientRect();
  return {bar: box(bar).height, frame: box(frame).bottom, after: box('[data-after]').top};
}"""

# What the closing row paints of its own where it stands: a band is a fill on
# the row, or one behind it in a color other than the frame's.
_BAND = """([row, frameSelector]) => {
  const bar = document.querySelector(row);
  const own = getComputedStyle(bar);
  const behind = getComputedStyle(bar, '::before');
  const frame = getComputedStyle(bar.closest(frameSelector)).backgroundColor;
  const filled = (color) => !/^(transparent|rgba\\(0, 0, 0, 0\\))$/.test(color);
  const bands = [];
  if (own.backgroundImage !== 'none' || filled(own.backgroundColor)) bands.push('the row is filled');
  if (behind.content !== 'none' && behind.visibility === 'visible'
      && (behind.backgroundImage !== 'none' || behind.backgroundColor !== frame)) bands.push('a band is painted behind the row');
  return bands;
}"""

# Whether the form the closing row ends is marked changed.
_MARKED = "(bar) => document.querySelector(bar).parentElement.hasAttribute('data-changed')"

# Whether the row's ground is drawn behind it.
_GROUND_SHOWN = """(bar) => {
  const behind = getComputedStyle(document.querySelector(bar), '::before');
  return behind.content !== 'none' && behind.visibility === 'visible';
}"""


class CommandFormBrowserTests(BrowserGate):
    """A switch is pressed as one of two buttons: the one pressed is what posts."""

    scripted = True
    path: str

    @classmethod
    @override
    def render(cls):
        cls.path = command_url(DEPENDENCY_UPDATES)
        with transaction.atomic():
            Project.objects.create(
                name="Example",
                slug="example",
                repository_url="https://github.com/example/example",
                dependency_updates=True,
            )
            client = Client()
            client.force_login(get_user_model().objects.create_superuser(username="operator"))
            page = answered(client.get(command_url(DEPENDENCY_UPDATES, "example")))
            transaction.set_rollback(True)
        return {
            cls.path.strip("/"): page,
            # Where a command's post lands: a page of HQ's, which takes part
            # in the fade between pages as every page of HQ's does.
            "example/done": _page("Done", title="Done"),
            "example/settings": _page(_SETTINGS, accounts=_accounts()),
        }

    @override
    def start(self, **options):
        super().start(**options)
        self.posted = []

    @override
    def respond(self, route):
        if route.request.method == "POST" and route.request.url.endswith("/example/remove/"):
            # A row's posting button answered with no page, so the one it was
            # pressed on stays to be read.
            self.posted.append(parse_qs(route.request.post_data or ""))
            return route.fulfill(status=204)
        if route.request.method == "POST":
            self.posted.append(parse_qs(route.request.post_data or ""))
            return self.fulfill(route, self.pages["example/done"])
        return super().respond(route)

    def test_the_pressed_switch_stays_in_place_and_posts_its_value(self):
        self.page.goto(f"{ORIGIN}{command_url(DEPENDENCY_UPDATES, 'example')}", wait_until="load")

        button = self.page.get_by_role("button", name=capability_words(DEPENDENCY_UPDATES, "off"))
        # Read both sides of the press in the same turn, before navigation.
        before, after, busy = button.evaluate("""press => {
          const row = press.parentElement;
          const drawn = () => [row, ...row.querySelectorAll("button, a")].map(el => [
            el === row ? "" : el.textContent, el.getBoundingClientRect().toJSON()
          ]);
          const before = drawn();
          press.click();
          return [before, drawn(), press.ariaBusy];
        }""")
        self.assertEqual(busy, "true")
        self.assertEqual(after, before)
        self.page.wait_for_function("() => document.title === 'Done'")

        (posted,) = self.posted
        self.assertEqual(posted.get("dependency_updates"), ["false"])
        self.assertEqual(posted.get("__target"), ["example"])

    def open_settings(self):
        self.page.set_viewport_size({"width": 1360, "height": 900})
        self.page.goto(f"{ORIGIN}/example/settings/", wait_until="load")

    def test_an_edit_pins_the_closing_row_and_moves_nothing_below_it(self):
        self.open_settings()
        self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        before = self.page.evaluate(_BELOW, self.css([SELECTORS["save_bar"], SELECTORS["section_frame"]]))

        self.page.locator(self.css(SELECTORS["choice"])).last.select_option("Example")

        self.assertTrue(self.page.evaluate(_MARKED, self.css(SELECTORS["save_bar"])))
        self.assertEqual(
            self.page.evaluate(_BELOW, self.css([SELECTORS["save_bar"], SELECTORS["section_frame"]])), before
        )
        self.assertEqual(
            self.page.evaluate(_BAND, self.css([SELECTORS["save_bar"], SELECTORS["section_frame"]])),
            [],
            "the row paints a band in its place",
        )

    def test_the_closing_row_covers_what_scrolls_beneath_it_only_while_stuck(self):
        self.open_settings()
        if not self.page.evaluate("CSS.supports('container-type: scroll-state')"):
            self.skipTest("this engine cannot tell a stuck row from one in its place")
        self.page.locator(self.css(SELECTORS["choice"])).first.select_option("Example")
        self.page.evaluate("window.scrollTo(0, 0)")
        self.page.evaluate(PAINTED)

        self.assertTrue(
            self.page.evaluate(_GROUND_SHOWN, self.css(SELECTORS["save_bar"])),
            "a stuck row leaves what scrolls beneath it showing",
        )
        self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        self.page.evaluate(PAINTED)
        self.assertFalse(
            self.page.evaluate(_GROUND_SHOWN, self.css(SELECTORS["save_bar"])), "a row in its place paints its ground"
        )

    def test_a_rows_posting_button_posts_its_own_form_and_marks_nothing(self):
        self.open_settings()

        with self.page.expect_response(lambda response: response.request.method == "POST"):
            self.page.get_by_role("button", name="Remove").first.click(no_wait_after=True)

        self.assertEqual(len(self.posted), 1)
        self.assertFalse(self.page.evaluate(_MARKED, self.css(SELECTORS["save_bar"])))
