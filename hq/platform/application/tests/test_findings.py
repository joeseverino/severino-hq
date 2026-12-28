"""What an answer about findings says of those it leaves out, when a look for
new ones is due, and which HQ queues a repair of by itself."""

from datetime import timedelta
from unittest import mock

from django.db import connection as database
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest, ProviderConnection
from hq.platform.core.testing import MANAGER, connection, declare, managing_everything

from .. import first_seen
from ..controller import schedule_automatic_operations
from ..findings.derived import auto_remediable
from ..findings.read import findings
from ..problems import note_open_problems
from ..report_testing import bridged
from .host_only import host_only
from .inventory_records import kind_read


def observed(resource: ManagedResource, when, *, reason="Observed", revision=1, status=None):
    """Write the state a sweep or a reconcile would have left behind.

    A real sweep writes the whole rebuilt spec into ``status``; a reconcile
    writes a thinner summary. Defaulting to the full spec keeps the fixture
    honest, because "observed but confirming nothing" is a genuine finding and
    should not be the accidental default of every test. The kind counts as read
    at the newest moment any of its records was.
    """

    kind_read(resource.kind, when)
    ManagedResource.objects.filter(pk=resource.pk).update(
        last_observed_at=when,
        generation=revision,
        observed_generation=revision,
        status=dict(resource.spec) if status is None else status,
        conditions=[{"type": "Ready", "status": True, "reason": reason, "message": ""}],
    )


class RewriteCase(TestCase):
    """HQ's own rules over internal DNS records its connection manages, each last seen when a test says."""

    def setUp(self):
        self.enterContext(host_only())
        self.now = timezone.now()
        managing_everything()
        connection("adguard", manages=True, observed_at=self.now)

    def rewrite(self, key, seen: timedelta | None = timedelta(0)):
        resource = declare(key, "adguard.rewrite", {"domain": f"{key}.example.test", "answer": "192.0.2.10"})
        if seen is not None:
            observed(resource, self.now - seen)


class NarrowedAnswerTests(RewriteCase):
    def test_a_floor_and_a_limit_narrow_what_is_returned_and_never_the_totals(self):
        self.rewrite("skipped", timedelta(hours=9))
        self.rewrite("swept")
        self.rewrite("never", None)

        whole = findings(principal=MANAGER)
        floored = findings(principal=MANAGER, severity="serious")
        first = findings(principal=MANAGER, limit=1)
        severities = [item["severity"] for item in whole["findings"]]
        # The estate has something below the floor and more than one finding.
        self.assertIn("serious", severities)
        self.assertTrue(set(severities) - {"serious"})

        for narrowed in (floored, first):
            self.assertEqual(narrowed["summary"]["tones"], whole["summary"]["tones"])
            self.assertEqual(narrowed["summary"]["findings"], whole["summary"]["findings"])
            self.assertEqual(narrowed["summary"]["returned"], len(narrowed["findings"]))
        self.assertEqual(
            [item["key"] for item in floored["findings"]],
            [item["key"] for item in whole["findings"] if item["severity"] == "serious"],
        )
        self.assertEqual([item["key"] for item in first["findings"]], [whole["findings"][0]["key"]])
        self.assertEqual([each["summary"]["truncated"] for each in (whole, floored, first)], [False, False, True])


class FirstSeenTests(TestCase):
    def test_a_report_is_followed_by_a_look_only_when_one_is_due(self):
        with host_only():
            self.assertTrue(note_open_problems())
            self.assertFalse(note_open_problems())
            first_seen._looked.clear()
            # Another process: the stored look still says none is due.
            with CaptureQueriesContext(database) as asked:
                self.assertFalse(note_open_problems())

        # The read of the stored look, and no look, which derives Notifications and records it.
        self.assertLessEqual(len(asked), 1)

    def test_a_problem_one_look_missed_keeps_its_start_and_one_two_missed_begins_again(self):
        # Each look a minute after the last: what it holds, and since when "b" stands after it.
        began = timezone.now() - timedelta(minutes=10)
        for minute, (open_now, since) in enumerate(
            (("a", None), ("ab", 1), ("a", None), ("ab", 1), ("a", None), ("a", None), ("ab", 6))
        ):
            first_seen.note_open(open_now, now=began + timedelta(minutes=minute))
            expected = began + timedelta(minutes=since) if since is not None else None
            self.assertEqual(first_seen.stored_dates().get("b"), expected, minute)

    def test_a_look_that_fails_does_not_lose_the_report(self):
        with (
            host_only(),
            mock.patch("hq.platform.application.problems.note_open_problems", side_effect=RuntimeError("no")),
            self.assertLogs("severino.sweep", level="ERROR"),
        ):
            result = bridged("inventory", {"adguard.rewrite": {"ok": True, "records": []}})

        self.assertTrue(result["ok"])


class AutoRepairTests(RewriteCase):
    """What HQ queues on its own, and everything that stops it."""

    def test_a_skipped_record_is_queued_once_and_only_where_the_deployment_turns_it_on(self):
        self.rewrite("skipped", timedelta(hours=6))
        self.rewrite("swept")

        repaired = []
        for on in (False, True, True):
            with override_settings(SEVERINO_FINDINGS_AUTO_REMEDY=on):
                repaired.append(schedule_automatic_operations("example-controller")["repaired"])

        # Keyed on the evidence rather than the attempt, so a second pass over
        # the same unchanged finding adds nothing.
        self.assertEqual(repaired, [[], ["skipped"], []])
        (queued,) = OperationRequest.objects.filter(idempotency_key__startswith="finding:")
        self.assertEqual(
            (queued.action, queued.state, queued.requested_interface),
            (OperationRequest.Action.RECONCILE, OperationRequest.State.QUEUED, "controller"),
        )

    def test_nothing_is_queued_for_a_kind_no_live_connection_governs(self):
        self.rewrite("skipped", timedelta(hours=6))
        self.rewrite("swept")
        self.assertTrue(auto_remediable(principal=MANAGER))

        ProviderConnection.objects.update(reachable=False, probed=True)

        self.assertEqual(auto_remediable(principal=MANAGER), ())

    def test_a_provider_that_stopped_answering_is_not_sent_the_whole_kind_and_one_pass_is_capped(self):
        for index in range(6):
            self.rewrite(f"stale-{index}", timedelta(days=3))
        self.assertEqual(auto_remediable(principal=MANAGER), ())

        self.rewrite("swept")

        self.assertEqual(len(auto_remediable(principal=MANAGER, limit=4)), 4)
