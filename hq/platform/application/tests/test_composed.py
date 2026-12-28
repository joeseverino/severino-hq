"""Every installed extension's part of a shared page is derived once per change,
and what a process builds on first use is built once, however many threads ask at once."""

import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from functools import partial
from typing import Any
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.application import composed_providers, plugins
from hq.platform.application.calendar import CalendarEvent, CalendarSource, calendar_sources, gather
from hq.platform.application.card_items import Counted
from hq.platform.application.composed_providers import _identity
from hq.platform.application.dashboard import composed_notifications, dashboard_highlights
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.derivations import counting, forget
from hq.platform.application.domains import (
    domain_dashboard_sections,
    domain_notifications,
)
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.model import Finding, Level
from hq.platform.application.findings.steps import Do
from hq.platform.application.plugin_testing import (
    HALF_A_YEAR,
    ComposedPluginTestCase,
    installed,
    providers_derived_again,
    raising,
    sibling,
)
from hq.platform.application.plugins import (
    installed_plugins,
    plugin_notifications,
)
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import cli_principal
from hq.platform.application.tables import Fact
from hq.platform.application.tone import Tone
from hq.platform.application.ui import DomainOverview
from hq.platform.core import page_costs, seeds
from hq.platform.core.example_estate import example_owner
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import UpstreamReading
from hq.platform.core.testing import operator

from .test_derivations import MOMENT

WINDOW = (date(2026, 1, 1), date(2026, 12, 31))
# The tables a stored answer and its freshness are kept in.
STORE = ("hq_derived", "core_revision")
ITEM = Finding(
    rule="alpha-wrong",
    crossed=Level(Tone.SERIOUS),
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
            domain_notifications()
            composed_notifications()
            domain_dashboard_sections(cli_principal())
            dashboard_highlights(cli_principal())
            gather(*WINDOW, reader=cli_principal())
            plugin_notifications(reader=self.reader)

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


class InstalledProviderTests(TestCase):
    """What the composed set declares, read over the showcase, where each extension plants its demo."""

    @classmethod
    def setUpTestData(cls):
        with throwaway_media():
            seeds.plant("showcase", example_owner())

    def test_every_installed_plugin_is_answered_from_what_is_stored(self):
        for plugin in installed_plugins():
            with self.subTest(plugin=plugin.id):
                self.assertEqual(providers_derived_again(plugin.id), [])

    def test_every_calendar_source_names_an_event_once_and_reads_its_rows_together(self):
        today = timezone.localdate()
        named: Counter[str] = Counter()
        for _domain, source in calendar_sources():
            forget()
            with self.subTest(source=source.id), projection_scope(), page_costs.sending() as sent:
                named.update(event.id for event in source.events(today - HALF_A_YEAR, today + HALF_A_YEAR))
                # Keeping its answer is the store's own work, a few statements for each thing kept.
                again = [sql for sql in page_costs.repeats(sent) if not any(table in sql for table in STORE)]
                self.assertEqual(again, [], "One statement for each event: read the window's rows in one.")

        self.assertEqual([event for event, times in named.items() if times > 1], [])


# Only a bound on a thread that never arrives; nothing waits it out.
BOUND = 30.0


class _Race:
    """Two threads asking at once: the first builds, and does not finish until the second
    has either reached the lock that should hold it or begun building too."""

    def __init__(self) -> None:
        self.second: threading.Thread | None = None
        self.building = threading.Event()
        self.arrived = threading.Event()

    def _arrive(self) -> None:
        if threading.current_thread() is self.second:
            self.arrived.set()

    def at(self, lock: Any) -> Any:
        """``lock``, saying when the second thread reaches it."""

        race = self

        class Arriving:
            def __enter__(self) -> Any:
                race._arrive()
                return lock.__enter__()

            def __exit__(self, *exc: Any) -> Any:
                return lock.__exit__(*exc)

        return Arriving()

    def building_with[T](self, build: Callable[..., T]) -> Callable[..., T]:
        """``build``, which the first thread finishes only once the second has arrived."""

        def built(*args: Any, **kwargs: Any) -> T:
            if threading.current_thread() is self.second:
                self._arrive()
            else:
                self.building.set()
                if not self.arrived.wait(BOUND):
                    raise AssertionError("The second thread never arrived.")
            return build(*args, **kwargs)

        return built

    def run(self, ask: Callable[[], Any]) -> tuple[list[Any], list[BaseException]]:
        answers: list[Any] = [None, None]
        errors: list[BaseException] = []

        def asking(index: int) -> None:
            try:
                answers[index] = ask()
            except Exception as error:  # noqa: BLE001 - what the thread raised is the finding
                errors.append(error)

        first = threading.Thread(target=asking, args=(0,))
        first.start()
        if not self.building.wait(BOUND):
            raise AssertionError("The first thread never began building.")
        self.second = threading.Thread(target=asking, args=(1,))
        self.second.start()
        first.join(BOUND)
        self.second.join(BOUND)
        return answers, errors


class BuiltOnceTests(SimpleTestCase):
    def test_a_new_provider_is_declared_once(self):
        race = _Race()
        lock = race.at(threading.Lock())
        derivation = race.building_with(composed_providers.derivation)

        with (
            mock.patch.object(composed_providers, "_DECLARING", lock, create=True),
            mock.patch.object(composed_providers, "derivation", derivation),
        ):
            answers, errors = race.run(
                lambda: composed_providers.provided("extension.example.at-once.dashboard", tuple)
            )

        self.assertEqual(errors, [])
        self.assertIs(answers[0], answers[1])

    def test_the_composition_is_admitted_once(self):
        race = _Race()

        with (
            mock.patch.object(plugins, "_COMPOSED", []),
            mock.patch.object(plugins, "_COMPOSING", race.at(threading.Lock()), create=True),
            mock.patch.object(plugins, "_admitted", race.building_with(tuple)),
        ):
            answers, errors = race.run(plugins.composition)

        self.assertEqual(errors, [])
        self.assertIs(answers[0], answers[1])


def _module_level() -> tuple[()]:
    return ()


class IdentityTests(SimpleTestCase):
    """Which function answers, told so that a stored answer is only ever its own."""

    def test_a_partial_is_its_function_and_what_it_was_given_and_the_rest_is_only_itself(self):
        def build():
            held = lambda: None  # noqa: E731 - a thing that does not pickle
            return lambda: held

        one = mock.Mock()
        self.assertEqual(_identity(partial(_module_level, 1)), _identity(partial(_module_level, 1)))
        self.assertEqual(_identity(one), _identity(one))
        for first, second in (
            (partial(_module_level, 1), partial(_module_level, 2)),
            (one, mock.Mock()),
            (build(), build()),
        ):
            self.assertNotEqual(_identity(first), _identity(second))
