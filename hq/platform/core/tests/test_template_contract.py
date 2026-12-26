"""The host's templates: what each may write, and that each compiles."""

import io
from contextlib import redirect_stdout
from tempfile import TemporaryDirectory
from unittest import mock

from django.template import engines
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from hq.platform.application.page_body import Empty
from hq.platform.application.pages import PageAction, PageDialog, page_context
from hq.platform.application.tests.source import template_files
from hq.platform.core import plugin_validation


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
        return render_to_string("page.html", page_context("Example", trail=(), actions=actions), request=request)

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
