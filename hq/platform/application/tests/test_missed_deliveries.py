"""Webhook deliveries GitHub logged that HQ never stored: each is redelivered,
and while one stands, events keep nothing it would have made due current."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource, ReadRequest
from hq.domains.control_plane.observations import stored_record
from hq.domains.control_plane.observations.github import PROVIDER, REPOSITORY_KIND, WEBHOOK_KIND, WebhookRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import channel_heard, connection

from ..derivation_testing import frozen
from ..inbound_events import covers, webhook_plan as plan
from ..report_testing import bridged
from ..sweep_verdict import begin


def attempt(number: int, guid: str, status_code: int = 202, *, minutes: int = 15) -> dict:
    """Attempt ``number`` as GitHub's delivery log says it, ``minutes`` ago."""

    return {
        "id": number,
        "guid": guid,
        "event": "push",
        "action": "",
        "status": "Accepted" if status_code == 202 else "Bad Gateway",
        "status_code": status_code,
        "delivered_at": (timezone.now() - timedelta(minutes=minutes)).isoformat(),
        "redelivery": False,
    }


def stored(guid: str) -> None:
    """The event ``guid`` names, as HQ stores what the Worker passes on."""

    InboundEvent.objects.create(
        provider=PROVIDER,
        event="push",
        subject="example/hq",
        delivery_id=guid,
        source=InboundSource.WORKER,
        received_at=timezone.now(),
        outcome=InboundOutcome.APPLIED,
    )


class MissedDeliveryTests(TestCase):
    def setUp(self):
        connection("github_app", "example-app")
        channel_heard()
        # A pass read the repositories in full before any of these events.
        with frozen(timezone.now() - timedelta(hours=1)):
            self.assertTrue(begin("")["due"])

    def read(self, *attempts: dict) -> WebhookRecord:
        """The webhook's read reporting ``attempts``, newest first, and what HQ keeps of it."""

        record = {
            "connection_ref": "example-app",
            "app": "example-hq",
            "owner": "example",
            "events": ["push"],
            "newest": attempts[0],
            "deliveries": list(attempts),
        }
        bridged("inventory", {WEBHOOK_KIND: {"ok": True, "records": [record]}})
        return stored_record(WEBHOOK_KIND, ProviderInventory.objects.get(kind=WEBHOOK_KIND).records[0], WebhookRecord)

    def test_an_event_github_delivered_that_hq_never_stored_is_redelivered_and_its_readings_asked_for(self):
        self.assertTrue(covers(REPOSITORY_KIND))

        self.read(attempt(1, "example-a"))

        self.assertEqual(plan()["redeliver"], [1])
        self.assertFalse(covers(REPOSITORY_KIND), "events keep nothing the missed event would have made due")
        self.assertTrue(ReadRequest.objects.filter(kind=REPOSITORY_KIND).exists())

    def test_what_hq_stored_is_let_go_and_what_failed_is_redelivered_without_waiting(self):
        stored("example-b")

        kept = self.read(
            attempt(3, "example-d", minutes=1), attempt(2, "example-c", 502, minutes=2), attempt(1, "example-b")
        )

        self.assertEqual([each.guid for each in kept.deliveries], ["example-d", "example-c"])
        self.assertEqual(plan()["redeliver"], [2], "one answered a minute ago may still be on its way")

    def test_a_redelivered_event_that_arrives_is_settled(self):
        self.read(attempt(1, "example-a"))
        stored("example-a")

        kept = self.read(attempt(2, "example-e", minutes=1))

        self.assertEqual([each.guid for each in kept.deliveries], ["example-e"])
        self.assertEqual(plan()["redeliver"], [])
        self.assertTrue(covers(REPOSITORY_KIND))

    def test_redelivery_stops_after_three_attempts_at_one_event(self):
        self.read(attempt(3, "example-a", 502), attempt(2, "example-a", 502, minutes=20))
        self.assertEqual(plan()["redeliver"], [3])

        self.read(attempt(4, "example-a", 502))

        self.assertEqual(plan()["redeliver"], [])

    def test_a_read_in_full_since_the_missed_event_lets_events_keep_its_readings_again(self):
        self.read(attempt(1, "example-a"))
        self.assertFalse(covers(REPOSITORY_KIND))

        begin("")

        self.assertTrue(covers(REPOSITORY_KIND))
        self.assertEqual(plan()["redeliver"], [1], "it is still redelivered")

    def test_the_next_read_pages_back_to_the_newest_attempt_held(self):
        self.assertEqual(plan()["since"], "")

        newest = attempt(2, "example-b", minutes=1)
        self.read(newest, attempt(1, "example-a"))

        held = ProviderInventory.objects.get(kind=WEBHOOK_KIND).records[0]
        self.assertEqual(plan()["since"], held["newest"]["delivered_at"])
