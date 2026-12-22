"""A block HQ draws for a person to paste parses as what HQ meant it to say:
what the Copy button copies from the page, never only what the function
returned, since the page's line breaks are drawn too."""

from importlib import import_module
from importlib.util import find_spec
from unittest import skipUnless

from django.test import TestCase, tag

from hq.platform.application.containers.running import containers
from hq.platform.application.markup_testing import copied, elements
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.tests.browser.estate_pages import ask_as_production, owner_client

# The module that registers the crowded set, loaded now: HQ imports lazily, so
# an import nothing reads would never run it.
import_module("hq.platform.core.tests.crowding")

# The example estate, so an override it comes to raise is held too, and
# the crowded set, whose frontend fails every check a compose file can meet.
SETS = ("showcase", "crowded")


@tag("walk")
class ComposeChangeTests(TestCase):
    @skipUnless(find_spec("yaml"), "the image installs no PyYAML")
    def test_every_drawn_compose_change_parses_as_its_changes(self):
        import yaml

        seen = 0
        for name in SETS:
            with self.subTest(set=name), throwaway_media(), owner_client(name) as client:
                for item in containers():
                    hardening = item.hardening
                    fixed = [
                        [change for change in hardening.changes if result.check.id in change.checks]
                        for result in item.posture.unmet
                    ]
                    if not any(fixed):
                        continue
                    page = ask_as_production(client, item.url)
                    drawn = [
                        yaml.safe_load(copied(block))
                        for block in elements(page, "pre")
                        if copied(block).startswith("services:")
                    ]
                    for changes in filter(None, fixed):
                        meant: dict = {}
                        for change in changes:
                            written = yaml.safe_load(change.yaml)
                            self.assertIn(change.key, written)
                            self.assertFalse(meant.keys() & written.keys(), change.key)
                            meant.update(written)

                        self.assertIn({"services": {hardening.service: meant}}, drawn, item.url)
                        seen += 1
        self.assertTrue(seen, "No set raises a compose change")
