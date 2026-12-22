"""Every installed extension's part of a shared page is derived once per change."""

from dataclasses import replace
from datetime import date

from django.test import TestCase

from hq.platform.application.calendar import CalendarEvent, CalendarSource, gather
from hq.platform.application.card_items import Counted
from hq.platform.application.dashboard import dashboard_highlights, work_queue
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.derivations import counting
from hq.platform.application.domains import (
    domain_attention_items,
    domain_dashboard_sections,
)
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.steps import Do
from hq.platform.application.plugin_testing import (
    ComposedPluginTestCase,
    installed,
    providers_derived_again,
    raising,
    sibling,
)
from hq.platform.application.plugins import (
    installed_plugins,
    plugin_attention_items,
)
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import cli_principal
from hq.platform.application.tables import Fact
from hq.platform.application.ui import DomainOverview
from hq.platform.core.models import UpstreamReading
from hq.platform.core.testing import operator

from .test_derivations import MOMENT

WINDOW = (date(2026, 1, 1), date(2026, 12, 31))
ITEM = Finding(
    rule="alpha-wrong",
    subject="",
    severity="serious",
    claim="Something is wrong",
    gist="Body.",
    steps=(Do("Look into it.", label="Look into it"),),
)
CARDS = (
    {"id": "alpha-open", "label": Counted(3, "Open item", "Open items"), "url": "/alpha/"},
    {"id": "alpha-late", "label": Counted(1, "Late item", "Late items"), "url": "/alpha/"},
)


def _readings() -> int:
    return UpstreamReading.objects.count()


def _write(key: str = "one") -> None:
    UpstreamReading.objects.create(key=key, value={}, observed_at=MOMENT)


def _events(first, last):
    yield CalendarEvent(id=f"example:{_readings()}", title="Example", starts=first)


def _sources():
    return (CalendarSource(id="example.alpha.reviews", label="Reviews", events=_events),)


OVERVIEW = DomainOverview("Current state.", "/alpha/", (Fact("Open", "3"),))


def _with_calendar(manifest, contribution):
    """The kit's sibling declares no calendar; this one does."""

    return manifest, replace(contribution, calendars=_sources)


class ComposedTests(ComposedPluginTestCase, TestCase):
    """An extension is installed beside whatever this suite already loads."""

    siblings = (_with_calendar(*sibling(cards=CARDS, findings=(raising("alpha-wrong", ITEM),), overview=OVERVIEW)),)

    def setUp(self):
        super().setUp()
        self.enterContext(frozen())
        self.reader = operator()

    def _compose(self):
        with projection_scope():
            domain_attention_items()
            work_queue()
            domain_dashboard_sections(cli_principal())
            dashboard_highlights(cli_principal())
            gather(*WINDOW)
            plugin_attention_items(reader=self.reader)

    def test_every_installed_plugin_is_answered_from_what_is_stored(self):
        for plugin in installed_plugins():
            with self.subTest(plugin=plugin.id):
                self.assertEqual(providers_derived_again(plugin.id, window=WINDOW), [])

    def test_a_write_to_a_table_one_provider_reads_derives_only_what_reads_it(self):
        self._compose()
        _write()

        with counting() as (ran, _served):
            self._compose()

        self.assertEqual(ran["extension.example.alpha.calendar.example.alpha.reviews"], 1)
        self.assertNotIn("extension.example.alpha.dashboard", ran)

    def test_a_write_to_a_table_one_sections_rules_read_runs_only_its_rules_again(self):
        ran: list[str] = []

        def detecting(name, reads):
            def detect(_estate):
                ran.append(name)
                reads()
                return ()

            return replace(raising(name), detect=detect)

        reading = sibling(identifier="example.reading", findings=(detecting("example-reading", _readings),))
        still = sibling(identifier="example.still", name="Still", findings=(detecting("example-still", lambda: None),))
        with installed(reading, still):
            estate_findings(principal=cli_principal())
            _write()
            ran.clear()
            estate_findings(principal=cli_principal())

        self.assertEqual(ran, ["example-reading"])

    def test_the_kit_names_a_provider_whose_answer_cannot_be_kept(self):
        manifest, contribution = sibling(identifier="example.unkept", name="Unkept")
        unkept = replace(
            contribution, dashboard=lambda: ({"id": "unkept", "label": "Unkept", "value": "Kept", "url": lambda: None},)
        )

        with installed((manifest, unkept)), self.assertLogs("severino.derivations", level="ERROR"):
            found = providers_derived_again(manifest.id)

        self.assertTrue(found)
