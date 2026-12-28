"""The install pages still hold each step a release's text and the install's walk take from them."""

import contextlib
import io

from django.test import SimpleTestCase, tag

from tools.pipeline import install_blocks


@tag("source")
class InstallBlockTests(SimpleTestCase):
    def test_every_step_taken_is_on_its_page(self):
        refused = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(refused):
            install_blocks.main([f"ghcr.io/joeseverino/severino-hq@sha256:{'0' * 64}"])
        self.assertEqual(refused.getvalue(), "")
