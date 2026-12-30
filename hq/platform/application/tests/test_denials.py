"""Refusals, recorded: attributed when the caller is known, counted when not."""

from unittest import mock

from django.db import DatabaseError, transaction
from django.test import TestCase

from hq.platform.core.models import AuditLog

from ..denials import COALESCE_WINDOW, record_denial, record_limited, settle
from ..refusal_codes import Code
from ..security import Principal


class NeverInTheWayTests(TestCase):
    def test_a_failure_to_record_is_swallowed(self):
        with mock.patch("hq.platform.application.denials.record_event", side_effect=RuntimeError("disk full")):
            record_denial(interface="mcp", reason=Code.AGENTS_PAUSED, actor="example-agent")

        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.DENIED).exists())

    def test_a_failed_count_never_undoes_the_change_around_it(self):
        record_denial(interface="mcp", reason=Code.AGENTS_PAUSED, authenticated=False, source="192.0.2.7")

        def failing(row, **kwargs):
            # As Django's own save fails: the transaction it is in is marked for rollback.
            with transaction.mark_for_rollback_on_error():
                raise DatabaseError("disk I/O error")

        with transaction.atomic():
            AuditLog.objects.bulk_create([AuditLog(action="updated", object_type="example", message="the change")])
            with mock.patch.object(AuditLog, "save", failing):
                record_denial(interface="mcp", reason=Code.AGENTS_PAUSED, authenticated=False, source="192.0.2.7")
        self.assertTrue(AuditLog.objects.filter(object_type="example").exists())


class LimitedTests(TestCase):
    """An agent refused for asking too much is one audit row a window, with the count of its refusals."""

    def setUp(self):
        self.now = 5000.0
        self.enterContext(mock.patch("hq.platform.application.denials.monotonic", lambda: self.now))

    def counted(self, times: int) -> list[int]:
        for _ in range(times):
            record_limited(Principal("example-flood", "api", frozenset()), Code.RATE_LIMITED, source="192.0.2.10")
        rows = AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__actor="example-flood").order_by("id")
        return [row.metadata["count"] for row in rows]

    def test_a_flood_is_one_row_a_window_given_its_count_when_the_window_closes_or_the_agent_is_admitted(self):
        self.assertEqual(self.counted(3), [1])

        self.now += COALESCE_WINDOW.total_seconds()
        self.assertEqual(self.counted(2), [3, 1])

        self.now += COALESCE_WINDOW.total_seconds()
        settle("example-flood")
        self.assertEqual(self.counted(0), [3, 2])


class WhoColumnTests(TestCase):
    def test_an_unsigned_caller_is_named_by_its_address(self):
        self.assertIn("100.64.0.7", AuditLog(metadata={"source": "100.64.0.7"}).actor_label)
