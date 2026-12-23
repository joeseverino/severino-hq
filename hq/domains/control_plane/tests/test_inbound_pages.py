"""What HQ was told happened outside it, on its page, and the listener's
standing beside the controller's."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.inbound_spec import InboundSpec
from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.provider_adapters import INBOUND
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.entity_links import kind_label
from hq.platform.application.inbound_events import SILENT_AFTER
from hq.platform.application.resources import list_resource
from hq.platform.application.security import web_principal
from hq.platform.core.testing import channel_heard, operator

GUIDE = "docs/Install.md#12-hear-providers-events"


def told(minutes: int, provider: str, event: str, *, subject="example/site", outcome=InboundOutcome.APPLIED) -> None:
    at = timezone.now() - timedelta(minutes=minutes)
    InboundEvent.objects.create(
        provider=provider,
        event=event,
        subject=subject,
        delivery_id=f"{provider}-{minutes}",
        source=InboundSource.WORKER,
        received_at=at,
        applied_at=at,
        outcome=outcome,
    )


@override_settings(SEVERINO_HQ_SOURCE="https://github.com/example/hq")
class EventsPageTests(TestCase):
    def setUp(self):
        self.person = operator(self.client)

    def page(self, name="events", **query):
        return self.client.get(reverse(f"control_plane:{name}"), query)

    def test_a_row_is_in_the_tone_of_what_its_event_reports_and_says_only_an_outcome_hq_did_not_take(self):
        told(1, "host", "unit.job.failed")
        told(2, "host", "unit.job.done")
        told(3, "example", "example.new", outcome=InboundOutcome.IGNORED)

        table = self.page().context["table"]["drawn"]
        outcome = [column.label for column in table.columns].index("Outcome")

        def status(cell, name):
            return getattr(cell.status.parts[0], name, "") if cell.status else ""

        self.assertEqual([status(row.cells[0], "tone") for row in table.rows], ["serious", "", ""])
        said = [row.cells[outcome].status for row in table.rows]
        self.assertEqual([each.words if each else "" for each in said], ["", "", InboundOutcome.IGNORED.label])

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
            taken = self.page().context["below"][-1].bodies[0]

        (group,) = (group for group in taken.groups if group.label == "Example")
        self.assertEqual(
            [tuple([part.text for part in cell.parts] for cell in row.cells[:3]) for row in group.rows],
            [
                (["Started", "stopped"], [kind_label("example.reading")], []),
                (["Moved"], [kind_label("example.place")], [kind_label("example.place")]),
            ],
        )

    def test_a_listener_never_heard_points_to_its_setup_and_one_gone_silent_is_a_problem(self):
        """Nothing is written as a listener goes quiet: the clock alone turns
        its heartbeat overdue."""

        def standing(name):
            page = self.page(name)
            stopped = "The event listener stopped reporting"
            return GUIDE in page.content.decode(), stopped in [item["label"] for item in page.context["problems"]]

        with frozen() as clock:
            for state, change, expected in (
                ("never heard", lambda: None, (True, False)),
                ("heard", lambda: channel_heard(InboundSource.WORKER), (False, False)),
                ("silent", lambda: clock.shift(SILENT_AFTER + timedelta(seconds=1)), (False, True)),
            ):
                change()
                for name in ("events", "controller"):
                    with self.subTest(state, page=name):
                        self.assertEqual(standing(name), expected)

    def test_one_read_finds_what_a_provider_sent_about_a_subject_in_a_window(self):
        review = "deployment_review"
        told(90, "github", f"{review}.approved")
        told(5, "github", f"{review}.requested")
        told(3, "github", f"{review}.approved")
        told(4, "github", "deployment_status.created")
        told(2, "github", f"{review}.approved", subject="example/other")
        told(1, "example", f"{review}.approved")
        now = timezone.now()
        asked = {
            "provider": "github",
            "subject": "example/site",
            "since": (now - timedelta(minutes=10)).isoformat(),
        }
        for query, found in (
            (asked, ["github-3", "github-4", "github-5"]),
            # An event's name keeps each of its actions, and nothing else.
            (asked | {"event": review}, ["github-3", "github-5"]),
            ({"event": f"{review}.requested"}, ["github-5"]),
            (asked | {"before": (now - timedelta(minutes=4, seconds=30)).isoformat()}, ["github-5"]),
        ):
            with self.subTest(query):
                principal = web_principal(self.person)
                page = list_resource("inbound_events", query, principal=principal, fields=["delivery_id"])
                self.assertEqual([item["delivery_id"] for item in page["items"]], found)

        # The page takes the window as a person's local time, and draws it back so.
        since = (timezone.localtime() - timedelta(minutes=10)).replace(tzinfo=None).isoformat(timespec="minutes")
        table = self.page(provider="github", since=since).context["table"]
        self.assertEqual(len(table["drawn"].rows), 4)
        (span,) = (menu for menu in table["filters"] if menu["name"] == "span")
        self.assertEqual([bound["value"] for bound in span["fields"]], [since, ""])
