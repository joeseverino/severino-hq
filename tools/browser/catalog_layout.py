"""The catalog under the whole survey. It lives apart from the catalog itself,
which the Design page draws on a server, so a draw of the Design page imports
none of the browser harness."""

from typing import override

from django.test import tag

from hq.platform.core.tests.browser.catalog import PAGES, page, premise_of
from hq.platform.core.tests.shards import sweep
from tools.browser.layout import LayoutBrowserTests
from tools.browser.widths import ENTRY, SCRIPTED_ENTRY


# The catalog's two walks, each run in one engine: scripted in WebKit on macOS
# (browser:catalog), unscripted in Chromium on Linux (browser:chromium).
# browser:webkit leaves both out by this tag.
@tag("catalog")
class EntryLayoutTests(LayoutBrowserTests):
    """Every catalog entry under the whole survey, in one of the two states
    its page is read in (`widths.ENTRY`, `widths.SCRIPTED_ENTRY`): as the
    server drew it, and once HQ's scripts have run, which every entry's page
    loads as base.html does."""

    # Each walk is one sweep, the longest a leg runs.
    spread = True
    traced = False

    @classmethod
    @override
    def render(cls):
        return {name: page(name) for name in cls.pages_to_render(PAGES)}

    def sweep(self, judged, **where):
        """Every page at each width ``judged`` reads: closed, with every fold
        (and with script, every row) open, its tables at every width from its
        first load where ``judged`` asks, and without script in both palettes."""

        for name in self.mine(PAGES):
            for at, width in enumerate(self.across(name, judged, **where)):
                self.hold(name, width, [self.every_layout_check_holds], **where)
                # A palette is a color per token, the same at every width, so
                # the narrowest and widest read every part either draws.
                if not self.runs_script and width in (judged.widths[0], judged.widths[-1]):
                    was = self.in_scheme("dark")
                    self.hold(name, width, [self.every_palette_check_holds], scheme="dark")
                    self.in_scheme(was)
                self.hold_opened(name, width, popovers=width in judged.popovers_at, **where)
                if judged.every_width and not at and self.draws_a_table():
                    self.hold(name, width, [self.a_table_fits_its_box_at_every_width], **where)

    @override
    def premise_on(self, path):
        return premise_of(path)


class CatalogLayoutTests(EntryLayoutTests):
    """The one walk on a touch screen, whose larger fields and hit areas
    (`pointer: coarse`) no other walk draws."""

    @override
    def start(self, **options):
        super().start(**{"has_touch": True, **options})

    @sweep
    def test_every_entry_keeps_the_layout_rules_without_script(self):
        self.sweep(ENTRY)


class ScriptedCatalogLayoutTests(EntryLayoutTests):
    scripted = True

    @sweep
    def test_every_entry_keeps_the_layout_rules_once_its_script_has_run(self):
        self.sweep(SCRIPTED_ENTRY, script="on")
