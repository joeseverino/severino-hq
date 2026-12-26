"""The dashboard's glance: what a panel says of its reading, and which readings HQ asks for and takes."""

import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import (
    DashboardConfiguration,
    DashboardMachine,
    ManagedResource,
    ProviderConnection,
)
from hq.domains.control_plane.observations.glance import MACHINE_KIND, PANEL_KINDS, WEATHER_KIND
from hq.platform.application import reading_due
from hq.platform.application.inventory_testing import asked_kinds, store
from hq.platform.application.markup_testing import select, text, with_class
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.writers import keyed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import connection, declare, operator
from hq.platform.core.tests.estate_sizes import assert_subject_cost_does_not_grow

from ..asks import REFRESHING
from ..capabilities import execute_capability
from ..freshness import cadence
from ..glance import DASHBOARD_SETTINGS, dashboard_panels, panel_fact
from ..glance_refresh import dashboard_refresh_plan
from ..report_testing import bridged
from ..security import web_principal
from .glance_readings import (
    DOCKER,
    keep_machine,
    keep_weather,
    kept_machine,
    kept_weather,
    reported_hour,
    reported_machine,
    reported_weather,
)
from .test_containers import running

# The weather point every test here configures.
POINT = "41.0000,-87.0000"
# A clear hour, the forecast's first.
CLEAR = reported_weather(POINT, reported_hour("2026-07-01T13:00:00-05:00", forecast="Clear"), city="A town")


@contextmanager
def doorbells() -> Iterator[Callable[[], list[str]]]:
    """The host's doorbells in a directory of their own, and a way to ask
    which of them have been rung."""

    with (
        tempfile.TemporaryDirectory() as directory,
        override_settings(SEVERINO_CONTROLLER_DOORBELL=str(Path(directory) / "controller-doorbell")),
    ):
        yield lambda: sorted(path.name for path in Path(directory).iterdir())


def drawn(*panels) -> str:
    return render_to_string("core/_dashboard_glance.html", {"glance": tuple(map(panel_fact, panels))})


class GlanceCase(TestCase):
    """One machine on the dashboard, a controller on it that reaches it, and a point for the weather."""

    def setUp(self):
        self.machine = declare(
            "app-server", "machine", {"name": "app", "addresses": ["100.64.0.10"]}, status={"kept": True}
        )
        connection("portainer", "app-docker", controller_id="app-server", reaches=["app"])
        # A server HQ manages Caddy on is opened over SSH too, which measures nothing.
        connection("ssh", "app-ssh", controller_id="app-server", endpoint="100.64.0.10:22", reaches=["app"])
        DashboardConfiguration.objects.create(weather_point=POINT)
        DashboardMachine.objects.create(machine=self.machine)
        self.panel_id = f"machine-{self.machine.pk}"

    def panel(self, name="") -> dict:
        return next(panel for panel in dashboard_panels() if panel["id"] == (name or self.panel_id))

    def reading(self, name="") -> tuple[str, str]:
        return (WEATHER_KIND, POINT) if name else (MACHINE_KIND, "app-server")

    def ask(self, name="", at=None):
        reading_due.ask_once(*self.reading(name), at or timezone.now())

    def asked_at(self, name=""):
        """When the reading was last asked for, None once it is answered."""

        return reading_due.held(PANEL_KINDS)[self.reading(name)].asked_at


class PanelTests(GlanceCase):
    def test_a_machines_head_leads_with_its_containers_and_holds_its_readings_in_a_menu(self):
        keep_machine(reported_machine("app-server", docker=DOCKER))
        store(
            "portainer.container",
            running("web", "example/web:1", "app"),
            {**running("job", "example/job:1", "app"), "state": "exited"},
        )
        panel = self.panel()
        html = drawn(panel)

        self.assertEqual(
            (panel["lead"]["label"], panel["lead"]["value"], panel["lead"]["detail"]), ("Containers", "1", "running")
        )
        (opener,) = select(html, "popovertarget")
        (opened,) = select(html, "id", opener.attrs["popovertarget"])
        self.assertIn("popover", opened.attrs)
        self.assertIn("2.0 GB of 8.0 GB", text(html))

    def test_a_machines_head_names_it_beside_another_machines(self):
        other = declare("db-server", "machine", {"name": "db"})
        DashboardMachine.objects.create(machine=other, position=1)
        for machine in (self.machine, other):
            keep_machine(reported_machine(machine.key, docker=DOCKER))
        html = drawn(*dashboard_panels())

        for machine, name in ((self.machine, "app"), (other, "db")):
            (part,) = select(html, "data-fragment-part", f"machine-{machine.pk}")
            (head,) = (
                element
                for element in with_class(html, "fact-label")
                if part in element.ancestors and not any("fact-panel" in up.classes for up in element.ancestors)
            )
            self.assertIn(name, head.text)

    @override_settings(TIME_ZONE="America/Chicago")
    def test_weather_leads_with_the_temperature_and_names_what_is_coming(self):
        keep_weather(
            reported_weather(
                POINT,
                reported_hour("2026-07-01T20:00:00+00:00", 83, forecast="Mostly Cloudy"),
                reported_hour("2026-07-01T21:00:00+00:00", 86, forecast="Showers", chance=60),
                reported_hour("2026-07-01T22:00:00+00:00", 71.5, forecast="Cloudy"),
                alerts=[
                    {"event": "Heat Advisory", "headline": "Until 8 PM", "severity": "Severe"},
                    {"event": "Other", "severity": "Moderate"},
                ],
            )
        )
        weather = self.panel("weather")

        # The alerts' tone is the most severe of them.
        self.assertEqual(
            (weather["lead"]["value"], weather["alert"], weather["alert"].tone), ("83°F", "Heat Advisory +1", "serious")
        )
        # The hour rain comes is the reading's instant on HQ's clock, and each
        # reading is led by its name but the conditions, whose words say it.
        self.assertLessEqual(
            {("", "Mostly Cloudy"), ("Rain", "4\xa0PM\xa0· 60%"), ("Range", "71.5–86°")},
            {(m["unit"], m["value"]) for m in weather["caption"]},
        )
        # Each hour by its time, and a chance of rain said only when there is one.
        hours = {hour.attrs["title"]: hour.text for hour in with_class(drawn(weather), "fact") if "title" in hour.attrs}
        self.assertIn("60%", hours["Showers"])
        self.assertIn("4\xa0PM", hours["Showers"])
        self.assertNotIn("%", hours["Cloudy"])

    def test_an_hour_with_no_temperature_leads_with_its_conditions_and_no_alert_says_none(self):
        keep_weather(
            reported_weather(POINT, reported_hour("2026-07-01T01:00:00+00:00", temperature=None, forecast="Clear"))
        )
        weather = self.panel("weather")

        self.assertEqual(weather["lead"]["label"], "Conditions")
        self.assertEqual([reading["label"] for reading in weather["readings"]], ["Conditions"])

    def test_with_no_machine_chosen_no_panel_is_drawn(self):
        # Get started's "Choose a machine" step asks instead.
        DashboardMachine.objects.all().delete()

        self.assertEqual(dashboard_panels(DashboardConfiguration(infrastructure_label="Homelab")), ())

    def test_weather_waits_on_a_machine_a_controller_reaches(self):
        ProviderConnection.objects.all().delete()
        self.ask("weather")

        weather = self.panel("weather")

        self.assertEqual((weather["refreshable"], weather["pending"]), (False, False))

    def test_glance_query_cost_does_not_grow_with_machine_count(self):
        def arrange(count):
            ManagedResource.objects.filter(key__startswith="other-").delete()
            ManagedResource.objects.bulk_create(
                ManagedResource(key=f"other-{number}", kind="machine", spec={"name": f"other-{number}"})
                for number in range(count)
            )

        # The glance reads the one machine it was asked about, never the rest.
        assert_subject_cost_does_not_grow(self, sizes=(1, 20), arrange=arrange, draw=lambda _count: dashboard_panels())

    def test_weather_settings_validate_and_normalize_coordinates(self):
        answer = execute_capability(
            DASHBOARD_SETTINGS, keyed({"weather_point": " 41.1, -87.2 "}), principal=web_principal(operator())
        )

        self.assertTrue(answer["ok"], answer)
        self.assertEqual(DashboardConfiguration.objects.get().weather_point, "41.1000,-87.2000")


class ReportedTests(GlanceCase):
    """What a controller is asked to read, and which of what it reports is kept."""

    def report(self, panel_id, *, as_of=None, **reading):
        planned = timezone.now().isoformat() if as_of is None else as_of
        return bridged("glance", [{"panel_id": panel_id, "as_of": planned, **reading}], controller_id=self.machine.key)

    def report_machine(self, key="app-server", as_of=None):
        return self.report("infrastructure", as_of=as_of, machines=[reported_machine(key, docker=DOCKER)])

    def weather(self, reading):
        self.ask("weather")
        self.report("weather", weather=reading)
        return kept_weather(POINT)

    def test_a_plan_names_the_machine_and_its_connection_to_the_controller_that_reaches_it(self):
        self.ask()

        self.assertEqual(
            dashboard_refresh_plan("app-server")["targets"]["infrastructure"],
            [{"key": "app-server", "request_id": self.panel_id}],
        )
        other = dashboard_refresh_plan("another-controller")
        self.assertEqual((other["panels"], other["targets"]["infrastructure"]), ([], []))

    def test_a_reading_is_no_change_to_the_machine_it_is_of(self):
        self.ask()

        self.report_machine()

        self.machine.refresh_from_db()
        self.assertEqual(self.machine.status, {"kept": True})
        self.assertLessEqual(reported_machine("app-server", docker=DOCKER).items(), kept_machine("app-server").items())
        self.assertFalse(AuditLog.objects.filter(object_id=self.machine.pk, action=AuditLog.Action.UPDATED).exists())
        self.assertIsNone(self.asked_at())

    def test_a_failed_refresh_keeps_the_last_good_reading_and_its_time_until_the_next_good_one(self):
        failed = reported_weather(POINT, refresh_failed="network")
        # With nothing to keep, the failure is what is shown.
        self.assertEqual(self.weather(failed)["refresh_failed"], "network")
        self.assertEqual(self.panel("weather")["readings"], ())

        good = self.weather(CLEAR)
        self.assertNotIn("refresh_failed", good)

        self.assertEqual(self.weather(failed), {**good, "refresh_failed": "network"})
        self.assertEqual(self.panel("weather")["payload"]["refresh_failed"], "network")

    def test_a_report_nobody_asked_for_of_no_machine_hq_knows_or_of_no_plan_is_refused(self):
        with self.assertRaisesMessage(ValueError, "No refresh is pending"):
            self.report_machine()

        self.ask()
        with self.assertRaisesMessage(ValueError, "No machine HQ knows matched"):
            self.report_machine("not-declared")
        for as_of in ("", "yesterday", "2026-01-01T00:00:00"):
            with self.subTest(as_of=as_of), self.assertRaisesMessage(ValueError, "does not say when its plan was made"):
                self.report_machine(as_of=as_of)

        self.assertFalse(ManagedResource.objects.filter(key="not-declared").exists())
        self.assertIsNotNone(self.asked_at())

    def test_a_request_made_while_a_reading_was_under_way_waits_for_the_next(self):
        now = timezone.now()
        # The controller took its plan a minute ago, and the panel was asked
        # for again while it read.
        self.ask(at=now - timedelta(seconds=30))

        self.report_machine(as_of=(now - timedelta(minutes=1)).isoformat())

        # The reading is kept, but it began before the second request.
        self.assertIsNotNone(kept_machine("app-server"))
        self.assertIsNotNone(self.asked_at())

        self.report_machine(as_of=dashboard_refresh_plan("app-server")["as_of"])

        self.assertIsNone(self.asked_at())


class DueReadingTests(GlanceCase):
    """Reading the glance writes nothing; the post a due one makes as it opens asks for what is due."""

    def setUp(self):
        super().setUp()
        operator(self.client, "op")
        DashboardConfiguration.objects.update(weather_point="")
        self.kept(ago=timedelta(hours=1))

    def kept(self, ago=timedelta(0)):
        read = timezone.now() - ago
        keep_machine(reported_machine("app-server", docker=DOCKER), at=read)
        reading_due.ask_once(MACHINE_KIND, "app-server", read)
        reading_due.settle(reading_due.of(MACHINE_KIND, ("app-server",)), read, read + cadence(MACHINE_KIND).every)

    def opened(self):
        """The strip as the post a due reading makes leaves it."""

        return self.client.post(reverse("dashboard_glance_stale"), form_keyed(), follow=True)

    def asked(self) -> list[str]:
        return asked_kinds()

    def test_a_get_on_a_due_glance_requests_nothing(self):
        with mock.patch("hq.platform.application.cadence._ring") as doorbell:
            for page in ("dashboard_glance", "dashboard"):
                self.assertEqual(self.client.get(reverse(page)).status_code, 200)

        self.assertEqual(self.asked(), [])
        doorbell.assert_not_called()

    def test_a_due_post_asks_for_the_due_panels_unsaid(self):
        with doorbells() as rung:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.opened()

            # One rung on the controller's doorbell during a sweep waits for
            # that sweep to end; the glance's starts a pass of its own.
            self.assertIn("glance-doorbell", rung())
        self.assertEqual(self.asked(), [MACHINE_KIND])
        # Nobody pressed for it: the panel keeps the reading it has without
        # saying a refresh is under way.
        (part,) = select(response, "data-fragment-part", self.panel_id)
        self.assertNotIn(REFRESHING, part.text)

    def test_it_asks_again_only_for_an_ask_that_went_unanswered_which_is_said_stale(self):
        within = cadence(MACHINE_KIND).stale_after
        for waited, unanswered in ((within / 2, False), (within, True)):
            with self.subTest(waited=waited):
                asked = timezone.now() - waited
                self.ask(at=asked)
                self.assertEqual(self.panel()["outdated"], unanswered)

                self.opened()

                self.assertEqual(self.asked_at() > asked, unanswered)

    def test_a_current_reading_is_not_asked_for_and_a_weather_never_read_is(self):
        self.kept()
        self.opened()
        self.assertEqual(self.asked(), [])

        DashboardConfiguration.objects.update(weather_point=POINT)
        self.opened()
        self.assertEqual(self.asked(), [WEATHER_KIND])
