"""The host's templates: what each may write, and that each compiles."""

import io
import re
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.template import engines
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, tag

from hq.platform.application.page_body import Empty
from hq.platform.application.pages import PageAction, PageDialog, page_context
from hq.platform.application.tests.source import template_files
from hq.platform.core import plugin_validation
from hq.platform.core.template_classes import CLASSES, class_words
from hq.platform.core.tests.browser.catalog.drawings import drawings
from hq_sdk.money import money
from hq_sdk.testing import plain

ROOT = Path(__file__).resolve().parents[4]


class ClassWordsTests(SimpleTestCase):
    def test_attributes_and_tag_options_are_read_outside_comments(self):
        self.assertEqual(
            class_words(
                '<p class="note {{ tone }} tone-{{ x }}{% if a == "b" %} on {% endif %}">\n{% card css="frame wide" %}'
                '{% comment %}<b class="gone">{% endcomment %}{# class="gone" #}{% button link_css=\'link\' %}'
            ),
            [(2, "frame"), (2, "wide"), (2, "link"), (1, "note"), (1, "tone-*"), (1, "on")],
        )

    def test_a_tag_ends_a_word_unless_a_hyphen_joins_it_across(self):
        words = class_words(
            '<a class="tab{% if a %} tab-current{% endif %}"><b class="{% if a %}band{% else %}list{% endif %}">'
            '<i class="table{% if dense %} is-dense{% endif %}"><s class="series-{{ slot }}{% if a %} is-start{% endif %}">'
            '<u class="tone-{% if a %}ok{% endif %} mark-{% if a %}{% endif %} {{ a }}-{{ b }}">'
        )

        self.assertEqual(
            {word for _, word in words},
            {"tab", "tab-current", "band", "list", "table", "is-dense", "series-*", "is-start", "tone-*", "mark-*"},
        )


@tag("source")
class LayoutClassTests(TestCase):
    def test_every_layout_class_is_written(self):
        """Each is written by a template, a script, or Python a part's catalog entry draws."""

        words = {
            word
            for path in (ROOT / "templates").rglob("*.html")
            for _, word in class_words(path.read_text(encoding="utf-8"))
        }
        for path in (ROOT / "static" / "js").rglob("*.js"):
            words |= set(re.findall(r"[\w-]*\w", path.read_text(encoding="utf-8")))
        words |= set().union(*(drawing.words for drawing in drawings().values()))
        built = tuple(word[:-1] for word in words if word.endswith("*"))

        unwritten = {name for name in CLASSES if name not in words and not name.startswith(built)}

        self.assertEqual(unwritten, set())


class ExtensionCheckTests(SimpleTestCase):
    def test_a_root_with_no_package_fails_rather_than_passes(self):
        with (
            TemporaryDirectory() as directory,
            mock.patch("sys.argv", ["validation", directory]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(plugin_validation.main(), 2)


class EveryTemplateTests(SimpleTestCase):
    """Every template HQ and its extensions serve compiles, so one no page
    walk draws is refused before it ships."""

    def test_every_template_compiles(self):
        for name, _path in template_files():
            with self.subTest(name):
                engines["django"].get_template(name)


class PageDialogTests(SimpleTestCase):
    def render(self, *actions):
        request = RequestFactory().get("/")
        return render_to_string("page.html", page_context("Example", actions=actions), request=request)

    def test_the_frame_draws_each_declared_dialog_once(self):
        dialog = PageDialog("import", "Import records", (Empty("None yet."),), "Known files are skipped.")
        html = self.render(PageAction("Import", "/example/import/", primary=True, modal=dialog), PageAction("All", "/"))

        self.assertEqual(html.count('id="modal-import"'), 1)
        self.assertIn('href="/example/import/" data-modal-open="import"', html)

    def test_a_dialog_the_host_draws_elsewhere_is_only_opened(self):
        html = self.render(PageAction("Your connection", "/connection/", modal="connection"))

        self.assertIn('data-modal-open="connection"', html)
        self.assertNotIn('id="modal-connection"', html)

    def test_a_dialog_needs_a_usable_id(self):
        # Only a link opens one: a command's control takes no dialog.
        with self.assertRaises(ValueError):
            PageDialog("Import Records", "Import", ())


class TextHelperTests(SimpleTestCase):
    def test_plain_reads_no_break_spaces_as_spaces_and_drops_word_joiners(self):
        self.assertEqual(plain("2\xa0weeks, 3 days"), "2 weeks, 3 days")
        self.assertEqual(plain(b"2&nbsp;weeks 2&#160;days 2\xc2\xa0hours"), "2 weeks 2 days 2 hours")
        self.assertEqual(plain(money(-5)), "\u2212$5.00")
        self.assertEqual(plain(b"\xe2\x88\x92&#8288;$5"), "\u2212$5")
