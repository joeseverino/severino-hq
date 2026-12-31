"""The host's templates: what each may write, and that each compiles."""

import io
from contextlib import redirect_stdout
from tempfile import TemporaryDirectory
from unittest import mock

from django.template import engines
from django.test import SimpleTestCase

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
