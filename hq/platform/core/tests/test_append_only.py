"""The audit log keeps what it is told: a row names who acted, leaves HQ as one
line once its write commits, and is refused an UPDATE or DELETE on every write
path but the ones HQ's contract makes, of which routine rows' expiry is one."""

import json
import threading
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import IntegrityError, connection, transaction
from django.db.utils import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone

from hq.platform.application.security import Principal, cli_principal
from hq.platform.core.audit import CONNECTION_AUDIT_TYPE, prune_routine, record_event, record_operation
from hq.platform.core.bindings import Rebound, audit_operation, operation_context
from hq.platform.core.log_lines import LineFormatter
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator


class AppendOnlyTests(TestCase):
    def test_no_write_path_changes_or_removes_a_row(self):
        first, second = (operator(username=name) for name in ("example-a", "example-b"))
        row = AuditLog.objects.create(
            action=AuditLog.Action.UPDATED, object_type="Example", message="Changed a record", user=first
        )
        rows = AuditLog.objects.filter(pk=row.pk)
        table = connection.ops.quote_name(AuditLog._meta.db_table)
        columns = ", ".join(field.column for field in AuditLog._meta.concrete_fields if not field.generated)

        def sql(statement: str) -> None:
            with connection.cursor() as cursor:
                cursor.execute(statement, [row.pk])

        row.message = "Something else happened"
        for name, change in (
            ("save", row.save),
            ("update", lambda: rows.update(message="rewritten")),
            ("another actor", lambda: rows.update(user=second)),
            ("a cleared user carrying a change", lambda: rows.update(user=None, message="rewritten")),
            ("delete", rows.delete),
            ("raw update", lambda: sql(f"UPDATE {table} SET message = 'rewritten' WHERE id = %s")),
            ("raw delete", lambda: sql(f"DELETE FROM {table} WHERE id = %s")),
            (
                "raw replace",
                lambda: sql(f"REPLACE INTO {table} ({columns}) SELECT {columns} FROM {table} WHERE id = %s"),
            ),
        ):
            with (
                self.subTest(name),
                self.assertRaisesMessage((DatabaseError, IntegrityError), "append-only"),
                transaction.atomic(),
            ):
                change()

        self.assertEqual(rows.values_list("message", "user").get(), ("Changed a record", first.pk))


class UnattributedRowTests(TestCase):
    """A row written where no door bound anyone is refused, and a binding
    opened inside an operation cannot replace its actor.

    The test runner binds each test's own thread as the test, so the unbound
    write runs on a thread of its own.
    """

    def test_a_row_with_no_actor_or_another_actor_is_refused(self):
        raised: list[BaseException] = []

        def unbound():
            try:
                record_event(action=AuditLog.Action.UPDATED, message="unbound")
            except RuntimeError as exc:
                raised.append(exc)

        thread = threading.Thread(target=unbound)
        thread.start()
        thread.join()

        person = Principal("example-person", "web", frozenset())
        with (
            audit_operation(operation="example.page", principal=person),
            self.assertRaises(RuntimeError) as rebound,
            audit_operation(operation="example.import", principal=cli_principal()),
        ):
            record_operation("example.door", "as the shell", action=AuditLog.Action.UPDATED)

        self.assertEqual(len(raised), 1)
        self.assertIn("web/example-person", str(rebound.exception))
        self.assertFalse(AuditLog.objects.filter(message__in=("unbound", "as the shell")).exists())


class Rollback(Exception):
    pass


class AuditLineTests(TestCase):
    def test_a_committed_event_leaves_one_line_and_a_rolled_back_one_none(self):
        def rolled_back():
            with transaction.atomic():
                record_event(action=AuditLog.Action.UPDATED, type_label="Example", message="Undone")
                raise Rollback

        with self.assertLogs("severino.audit", "INFO") as logs, self.captureOnCommitCallbacks(execute=True):
            self.assertRaises(Rollback, rolled_back)
            record_event(
                action=AuditLog.Action.UPDATED,
                type_label="Example",
                message="Changed a record",
                metadata={"actor": "example-agent", "interface": "mcp"},
            )

        (line,) = [json.loads(LineFormatter().format(record))["audit"] for record in logs.records]
        row = AuditLog.objects.get()
        self.assertEqual((line["id"], line["message"], line["actor"]), (row.pk, "Changed a record", "example-agent"))


class PruneTests(TestCase):
    def test_a_retention_under_a_day_is_refused(self):
        with self.assertRaises(ValueError):
            prune_routine(days=0)

    @override_settings(SEVERINO_AUDIT_ROUTINE_DAYS=10)
    def test_the_command_deletes_what_the_setting_says_is_old_and_records_it(self):
        for days_old in (11, 9):
            AuditLog.objects.create(
                action=AuditLog.Action.OBSERVED,
                object_type=CONNECTION_AUDIT_TYPE,
                created_at=timezone.now() - timedelta(days=days_old),
            )

        call_command("prune_audit", "--check-only", stdout=StringIO())
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.OBSERVED).count(), 2)

        call_command("prune_audit", stdout=StringIO())
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.OBSERVED).count(), 1)
        # The prune is itself on the record, and not routine.
        self.assertTrue(AuditLog.objects.filter(object_type="audit.prune", action=AuditLog.Action.DELETED).exists())


class _BindsSomeoneElse(BaseCommand):
    def handle(self, *args, **options):
        with operation_context(interface="cli", actor="someone-else", operation="example.import"):
            record_operation("example.command", "as someone else", action=AuditLog.Action.UPDATED)


class CommandBindingTests(TestCase):
    """A command a test starts runs inside the shell's door, as ``manage.py``
    runs it in production, so one that binds someone else fails here."""

    def test_a_command_that_binds_someone_else_inside_it_is_refused(self):
        with self.assertRaises(Rebound):
            call_command(_BindsSomeoneElse())

        self.assertFalse(AuditLog.objects.filter(message="as someone else").exists())
