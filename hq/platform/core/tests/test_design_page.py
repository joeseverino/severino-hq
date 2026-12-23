"""The Design page: every shared part drawn once as the page's own content,
and below it a page of each part's states, as the image build drew them once
or as the catalog draws them on a server that names no file, each part in a
tree of its own."""

import io
import json
import re
import tempfile
import warnings
from collections import Counter
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.middleware.csrf import CSRF_SECRET_LENGTH, CSRF_TOKEN_LENGTH
from django.test import SimpleTestCase, override_settings, tag
from django.urls import reverse

from hq.platform.application.markup_testing import all_elements, elements, hrefs, select
from hq.platform.core import design_gallery
from hq.platform.core.models import AuditLog, ServerError
from hq.platform.core.testing import SignedInTestCase
from hq.platform.core.tests.browser import catalog
from hq.platform.core.tests.browser.catalog.common import alone

# What points at an id: an example's in the page's own tree could reach the
# page's elements, its one form with a token among them.
POINTERS = ("id", "for", "form", "popovertarget", "commandfor", "aria-controls", "aria-labelledby", "aria-describedby")


def _light(html):
    """The elements of the page's own tree, out of every shadow root."""

    return [element for element in all_elements(html) if not element.shadowed]


def _regions(html):
    return [element.attrs.get("aria-label") for element in _light(html) if element.attrs.get("role") == "region"]


@tag("walk")
class DesignPageTests(SignedInTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.built = Path(folder.name) / "design-gallery.json"
        # DEBUG is when Django warns of a form drawn with no token.
        with override_settings(DEBUG=True), warnings.catch_warnings():
            warnings.simplefilter("error")
            call_command("design_gallery", output=cls.built, stdout=io.StringIO())
        cls.pages = {address: drawn["body"] for address, drawn in json.loads(cls.built.read_text()).items()}
        cls.index = cls.pages[design_gallery.INDEX]
        cls.every = "".join(cls.pages.values())

    def test_the_index_draws_every_part_once_and_the_pages_below_it_every_entry(self):
        framed = {name for name, entry in catalog.CATALOG.items() if entry.frame}
        self.assertEqual(
            Counter(_regions(self.index)),
            Counter(name for name in catalog.CATALOG.keys() - framed if catalog.part_of(name)),
        )
        opened = {address for address in hrefs(self.index) if address.startswith(reverse("design"))}
        self.assertEqual(opened, {reverse("design", args=[address]) for address in catalog.SHELVES})

        below = Counter(
            name for address, body in self.pages.items() if address != design_gallery.INDEX for name in _regions(body)
        )
        self.assertEqual(below, Counter(catalog.CATALOG.keys() - framed))

    def test_each_part_is_drawn_in_a_tree_of_its_own(self):
        # A region holds the entry's name in the page's tree and its part in
        # a shadow root, so nothing of an example meets the page or another.
        for address, body in self.pages.items():
            with self.subTest(address=address):
                self.assertEqual(body.count('<template shadowrootmode="open">'), len(_regions(body)))
                # The page's own ids are its groups', each named for the page.
                pointing = [
                    (element.tag, name)
                    for element in _light(body)
                    for name in POINTERS
                    if name in element.attrs and not element.attrs[name].startswith("design-")
                ]
                self.assertEqual(pointing, [])

    def test_no_example_takes_the_focus_or_sends_a_press_anywhere(self):
        """A part's autofocus would scroll the page to it, and the page's scripts
        never reach a shadow root, so a pressed example would leave for its
        made-up address."""

        def reaching(html):
            return {
                name
                for element in all_elements(html)
                for name in ("autofocus", "action", "formaction", "method", "formmethod")
                if name in element.attrs and not (name == "method" and element.attrs[name] == "dialog")
            }

        self.assertLessEqual(
            {"autofocus", "method"}, reaching(alone(catalog.CATALOG["form/filter-bar"], "form/filter-bar"))
        )
        self.assertEqual(reaching(self.every), set())
        forms = [element.attrs.get("method") for element in all_elements(self.every) if element.tag == "form"]
        self.assertEqual(set(forms), {"dialog"})
        # Nor holds a token a session issued.
        tokens = re.findall(r'name="csrfmiddlewaretoken" value="([^"]*)"', self.every)
        self.assertTrue(tokens)
        self.assertFalse({len(token) for token in tokens} & {CSRF_SECRET_LENGTH, CSRF_TOKEN_LENGTH})

    def test_a_signed_in_reader_is_drawn_what_the_build_drew_and_nothing_is_written(self):
        # Drawn live, each example is drawn inside the request, where a logged
        # exception would be kept on Errors.
        recorded = AuditLog.objects.count(), ServerError.objects.count()
        facts = reverse("design", args=["facts"])

        for gallery in (self.built, None):
            for address, url, title in ((design_gallery.INDEX, reverse("design"), "Design"), ("facts", facts, "Facts")):
                with self.subTest(gallery=gallery, url=url), override_settings(SEVERINO_DESIGN_GALLERY=gallery):
                    page = self.client.get(url)

                    self.assertEqual((AuditLog.objects.count(), ServerError.objects.count()), recorded)
                    self.assertEqual(page.status_code, 200)
                    # Each part that heads its own page draws its heading in its own tree.
                    self.assertEqual([element.words for element in _light(page) if element.tag == "h1"], [title])
                    self.assertEqual(elements(page, "iframe"), [])
                    self.assertIn(self.pages[address], page.content.decode())
                    self.assertEqual(self.client.get(reverse("design", args=["example-none"])).status_code, 404)

    def test_a_build_with_no_gallery_says_so_and_never_draws_one(self):
        absent = self.built.with_name("absent.json")
        for debug in (False, True):
            with (
                self.subTest(debug=debug),
                override_settings(DEBUG=debug, SEVERINO_DESIGN_GALLERY=absent),
                mock.patch.object(catalog, "index_body", side_effect=AssertionError("drawn live")),
            ):
                response = self.client.get(reverse("design"))

                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(select(response, "data-empty-state")), 1)
                self.assertFalse(absent.exists())

    def test_a_server_that_names_no_file_draws_it_live_from_the_catalog(self):
        # `mise run dev` runs with DEBUG off and `dev:scratch` with it on;
        # neither names a file, so each draws the catalog as it stands.
        for debug in (False, True):
            with self.subTest(debug=debug), override_settings(DEBUG=debug, SEVERINO_DESIGN_GALLERY=None):
                for edit in ("first", "second"):
                    body = f'<div role="region" aria-label="example/{edit}"></div>'
                    with mock.patch.object(catalog, "shelf_body", return_value=body):
                        page = self.client.get(reverse("design", args=["facts"]))

                    self.assertEqual(_regions(page), [f"example/{edit}"])


@tag("source")
class TheImageNamesItsGalleryTests(SimpleTestCase):
    """A server that names no file draws the gallery from test code on each
    request, so the image names the file its build wrote before it serves."""

    def test_the_image_names_the_file_before_its_build_writes_it(self):
        lines = (Path(settings.BASE_DIR) / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", "").splitlines()
        named = [
            at for at, line in enumerate(lines) if line.startswith("ENV ") and " SEVERINO_DESIGN_GALLERY=/" in line
        ]
        written = [at for at, line in enumerate(lines) if "manage.py design_gallery" in line]

        self.assertEqual(len(named), 1)
        self.assertEqual(len(written), 1)
        self.assertLess(named[0], written[0])
