"""dev:look's pages of the API reference, a vendored viewer HQ serves, drawn whole."""

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import thrown_away
from hq.platform.core.tests.browser.answers import answered
from hq.platform.core.tests.browser.selectors import SELECTORS, css

# The API reference: a vendored viewer mounted inside HQ's frame. Its markup is
# the vendor's, so what reads it finds it by tag and ARIA, never by class.
REFERENCE = "api/docs"

REFERENCE_DARK = "api/docs/dark"

# The viewer draws an entry once it nears the view and holds the place of one
# not drawn yet with a blank box (`data-placeholder` on its Lazy wrapper), so a
# shot of the whole page shows blank bands where no reader ever sees one. Once
# the viewer has mounted (its own heading drawn), each blank is brought into
# view a frame at a time until none is left, then the page goes back to its top.
_DRAWN_WHOLE = """(root) => {
  if (!document.querySelector('main main h1')) return false;
  const blank = document.querySelector(root).querySelector('[data-placeholder="true"]');
  if (blank) {
    blank.scrollIntoView({block: 'center'});
    return false;
  }
  window.scrollTo(0, 0);
  return true;
}"""


def draw_whole_reference(page):
    """Every entry of the reference drawn, as a reader scrolling through it
    sees each, within the page's own wait for anything it asks (the
    context's default timeout), whose failure names the wait."""

    page.wait_for_function(_DRAWN_WHOLE, arg=css(page, SELECTORS["reference"]))


def render_reference():
    """The reference in each theme, the document its viewer reads and the count
    the header asks for, by path."""

    with thrown_away():
        client = Client()
        client.force_login(get_user_model().objects.create_user(username="operator"))
        page = reverse("api_reference:reference")
        pages = {
            url.strip("/"): answered(client.get(url))
            for url in (page, reverse("hq_api:openapi"), reverse("notification_count"))
        }
        client.post(reverse("theme"), form_keyed({"theme": "dark"}))
        pages[REFERENCE_DARK] = answered(client.get(page))
    return pages
