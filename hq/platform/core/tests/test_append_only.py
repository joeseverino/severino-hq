"""The audit log keeps what it is told: a row names who acted, leaves HQ as one
line once its write commits, and is refused an UPDATE or DELETE on every write
path but the ones HQ's contract makes, of which routine rows' expiry is one."""

import json
import threading
from datetime import datetime, timedelta
from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import IntegrityError, connection, transaction
from django.db.utils import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowInstance
from hq.domains.jobs.models import Job
from hq.platform.application.host_work import prune_audit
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
    def test_the_daily_pass_deletes_old_routine_work_nothing_names_and_records_it(self):
        def ago(days: int) -> datetime:
            return timezone.now() - timedelta(days=days)

        def event(action: AuditLog.Action, days: int, **about: str) -> None:
            AuditLog.objects.create(action=action, object_type=CONNECTION_AUDIT_TYPE, created_at=ago(days), **about)

        def job(days: int, *, routine: bool = True) -> str:
            made = Job.objects.create(kind="example.tidy", state="succeeded", routine=routine)
            Job.objects.filter(pk=made.pk).update(created_at=ago(days), finished_at=ago(days))
            return str(made.pk)

        def run(days: int, **filed: Any) -> str:
            made = OperationRequest.objects.create(
                action="scan", state="succeeded", routine=True, completed_at=ago(days),
                idempotency_key=f"example-{OperationRequest.objects.count()}", **filed,
            )  # fmt: skip
            OperationRequest.objects.filter(pk=made.pk).update(created_at=ago(days))
            return str(made.pk)

        for days in (11, 9):
            event(AuditLog.Action.OBSERVED, days)
        gone = {job(12), run(12)}
        kept = {
            "the newest of its kind": {job(11), run(11)},
            "asked for, or changed something": {job(12, routine=False)},
            "filed in a workflow": {run(12, instance=WorkflowInstance.objects.create(workflow="example", key="a"))},
            "a kept audit row names": {named := job(12)},
            "a workflow's step links": {step := run(12)},
            "an approval answered with": {answer := run(12)},
        }
        event(AuditLog.Action.UPDATED, 12, operation_id=named)
        WorkflowInstance.objects.create(
            workflow="example",
            key="b",
            ended_at=timezone.now(),
            steps=[{"title": "Scan", "url": f"/jobs/runs/{step}/"}],
        )
        ApprovalRequest.objects.create(expires_at=timezone.now(), result={"operation": {"id": answer}})

        with audit_operation(operation="audit.prune", principal=cli_principal()):
            prune_audit()

        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.OBSERVED).count(), 1)
        left = {str(pk) for model in (Job, OperationRequest) for pk in model.objects.values_list("pk", flat=True)}
        self.assertEqual(left & gone, set())
        for why, ids in kept.items():
            with self.subTest(why):
                self.assertLessEqual(ids, left)
        # The prune is itself on the record once, and not routine.
        (said,) = AuditLog.objects.filter(action=AuditLog.Action.DELETED)
        self.assertEqual((said.object_type, said.metadata["deleted"], said.metadata["work"]), ("audit.prune", 1, 2))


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
