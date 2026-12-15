"""What HQ was told happened outside it, on its page, and the listener's
standing beside the controller's. Its list read is held with every other
by test_list_paging."""

from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.provider_adapters import INBOUND
from hq.domains.control_plane.provider_spec import InboundSpec
from hq.domains.control_plane.providers import registry_label
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.entity_links import kind_label
from hq.platform.application.inbound_events import SILENT_AFTER
from hq.platform.core.testing import channel_heard, operator

SOURCE = override_settings(SEVERINO_HQ_SOURCE="https://github.com/example/hq")
GUIDE = "docs/Install.md#12-hear-providers-events"


def told(
    source: InboundSource,
    event: str,
    *,
    hours: int,
    outcome: InboundOutcome = InboundOutcome.APPLIED,
    provider: str = "example",
) -> None:
    InboundEvent.objects.create(
        provider=provider,
        event=event,
        subject="example/site",
        delivery_id=f"{source}-{event}",
        source=source,
        received_at=timezone.now() - timedelta(hours=hours),
        applied_at=timezone.now() - timedelta(hours=hours),
        outcome=outcome,
    )


@SOURCE
class EventsPageTests(TestCase):
    def setUp(self):
        operator(self.client)

    def test_events_stand_in_the_order_the_chosen_sort_gives_whatever_channel_each_came_by(self):
        told(InboundSource.WORKER, "example.old", hours=5)
        told(InboundSource.HOST, "example.host", hours=1)
        told(InboundSource.WORKER, "example.new", hours=2, outcome=InboundOutcome.IGNORED)

        def order(**query):
            table = self.client.get(reverse("control_plane:events"), query).context["table"]["drawn"]
            return [row.cells[0].text for row in table.rows]

        # An event no declaration takes is said in words all the same.
        self.assertEqual(order(), ["Example host", "Example new", "Example old"])
        self.assertEqual(order(sort="applied_at"), ["Example old", "Example new", "Example host"])

    def test_a_row_is_in_the_tone_of_what_its_event_reports_and_says_only_an_outcome_hq_did_not_take(self):
        told(InboundSource.HOST, "unit.job.failed", hours=1, provider="host")
        told(InboundSource.HOST, "unit.job.done", hours=2, provider="host")
        told(InboundSource.WORKER, "example.new", hours=3, outcome=InboundOutcome.IGNORED)

        table = self.client.get(reverse("control_plane:events")).context["table"]["drawn"]
        rows = table.rows
        outcome = [column.label for column in table.columns].index("Outcome")

        def tone(cell):
            return getattr(cell.status.parts[0], "tone", "") if cell.status else ""

        self.assertEqual([tone(row.cells[0]) for row in rows], ["serious", "", ""])
        self.assertEqual(
            [row.cells[outcome].status.words if row.cells[outcome].status else "" for row in rows],
            ["", "", InboundOutcome.IGNORED.label],
        )

    def test_what_hq_takes_is_each_declared_event_under_its_provider_by_what_it_makes_due(self):
        declared = InboundSpec(
            {
                "example.started": ("example.reading",),
                "example.stopped": ("example.reading",),
                "example.moved": ("example.place",),
            },
            complete=("example.place",),
            named={"example.started": "Started", "example.stopped": "Stopped", "example.moved": "Moved"},
        )
        with mock.patch.dict(INBOUND, {"example": declared}):
            taken = self.client.get(reverse("control_plane:events")).context["taken"]

        group = next(group for group in taken.groups if group.label == "Example")
        self.assertEqual(
            [tuple(cell.text for cell in row.cells[:3]) for row in group.rows],
            [
                ("Started, Stopped", kind_label("example.reading"), ""),
                ("Moved", kind_label("example.place"), kind_label("example.place")),
            ],
        )
        # A source that reports over the bridge alone arrives by HQ's host jobs.
        self.assertEqual({row.cells[3].text for row in group.rows}, {InboundSource.HOST.label})

    def test_a_listener_never_heard_points_to_its_setup_and_the_host_is_not_called_unset(self):
        empty = self.client.get(reverse("control_plane:events"))
        channel_heard(InboundSource.WORKER)
        channel_heard(InboundSource.LOCAL)
        listening = self.client.get(reverse("control_plane:events"))

        self.assertContains(empty, "No events yet.")
        self.assertIn(GUIDE, empty.context["page_facts"])
        self.assertIn("Host: Nothing yet", strip_tags(empty.context["page_facts"]))
        self.assertNotIn(GUIDE, listening.context["page_facts"])
        self.assertIn("seen just now", strip_tags(listening.context["page_facts"]))

    def test_the_controller_page_shows_the_listener_beside_the_controller(self):
        never = self.client.get(reverse("control_plane:controller"))
        channel_heard(InboundSource.WORKER)
        arrived = self.client.get(reverse("control_plane:controller"))

        self.assertContains(never, GUIDE)
        self.assertNotContains(arrived, GUIDE)
        self.assertIn("Last seen just now.", strip_tags(arrived.content.decode()))
        self.assertContains(arrived, reverse("control_plane:events"))

    def test_the_listener_gone_silent_stands_on_events_and_the_controller(self):
        channel_heard(InboundSource.WORKER, silent=True)

        for page in ("control_plane:events", "control_plane:controller"):
            with self.subTest(page):
                problems = self.client.get(reverse(page)).context["problems"]
                self.assertIn("The event listener stopped reporting", [item["label"] for item in problems])

    def test_the_listener_falls_silent_with_time_alone(self):
        """Nothing is written as a worker goes quiet: the clock alone turns its
        heartbeat overdue, and the findings drawn from it change then."""

        stopped = "The event listener stopped reporting"
        with frozen() as clock:
            channel_heard(InboundSource.WORKER)
            heard = self.client.get(reverse("control_plane:events")).context["problems"]
            clock.shift(SILENT_AFTER + timedelta(seconds=1))
            silent = self.client.get(reverse("control_plane:events")).context["problems"]

        self.assertNotIn(stopped, [item["label"] for item in heard])
        self.assertIn(stopped, [item["label"] for item in silent])


class MadeDueTests(SimpleTestCase):
    def test_every_reading_a_declared_event_makes_due_is_named(self):
        unnamed = registry_label("example.undeclared")
        for provider, spec in INBOUND.items():
            for kind in {kind for kinds in spec.events.values() for kind in kinds}:
                with self.subTest(provider=provider, kind=kind):
                    self.assertNotEqual(kind_label(kind), unnamed)
