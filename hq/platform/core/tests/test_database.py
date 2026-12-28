"""SQLite's one write lock: refreshed statistics, the order writers take it in, and a lock taken only to write."""

import tempfile
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch

from django.db import OperationalError, connection, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from hq.domains.projects.models import Project
from hq.platform.application import http_read, problems, sweep
from hq.platform.application.records.timeline import record_timeline, row_timeline
from hq.platform.application.tests.network import Response, answering
from hq.platform.core import bindings, database, outbound
from hq.platform.core.audit import last_activity, record_event
from hq.platform.core.models import AuditLog
from hq.platform.core.outbound_allowed import allowed
from hq.platform.core.sqlite import write_queue
from hq.platform.core.testing import declare


def optimizations(queries) -> list[str]:
    return [query["sql"] for query in queries if "optimize" in query["sql"].lower()]


class OptimizeTests(TestCase):
    def test_another_database_is_left_alone(self):
        with patch.object(connection, "vendor", "postgresql"), CaptureQueriesContext(connection) as queries:
            database.optimize()
        self.assertEqual(optimizations(queries), [])


class NamedRowTests(TestCase):
    def test_a_read_of_what_a_row_names_takes_the_index_that_holds_only_such_rows(self):
        """SQLite takes one only for a query that leaves the blanks out as the
        index does, and reads the whole log for any other."""

        project, node = Project.objects.create(name="Example"), declare("example-node", "example.device")
        for name, rows, index in (
            ("a declaration's story", record_timeline(node.key), "audit_named_subject"),
            ("a record's story", row_timeline(project), "audit_named_subject"),
            ("a connection's last act", None, "audit_named_connection"),
        ):
            with self.subTest(name), CaptureQueriesContext(connection) as queries:
                list(rows) if rows is not None else last_activity(["example-dns"])
                read = queries[-1]["sql"]
            with self.subTest(name), connection.cursor() as cursor:
                cursor.execute(f"EXPLAIN QUERY PLAN {read}")
                plan = " ".join(row[3] for row in cursor.fetchall())
                self.assertIn(index, plan)
                self.assertNotIn("SCAN core_auditlog", plan)


class RowLockTests(TestCase):
    def test_a_row_locked_outside_a_transaction_is_refused_though_a_test_holds_one(self):
        locking = AuditLog.objects.select_for_update()
        with self.assertRaises(transaction.TransactionManagementError):
            locking.first()
        with transaction.atomic():
            self.assertIsNone(locking.first())


class QueueTests(TransactionTestCase):
    """Writers get the lock in the order they asked, whatever writes back to back."""

    def test_a_writer_that_commits_and_begins_again_is_behind_every_writer_that_waited(self):
        placed, wrote = threading.Event(), []
        queued = write_queue.queued

        @contextmanager
        def seen(name):
            with queued(name) as first:
                placed.set()
                yield first

        def write(name):
            try:
                # As a save in a request, which may wait here and on nothing outside the process.
                with outbound.serving(RequestFactory().post("/example/")), transaction.atomic():
                    AuditLog.objects.create(action="updated", object_type="example", message=name)
                    wrote.append(name)
            finally:
                connection.close()

        waiting = [threading.Thread(target=write, args=(f"waiter {n}",)) for n in range(3)]
        with patch.object(write_queue, "queued", seen):
            with transaction.atomic():
                for waiter in waiting:
                    placed.clear()
                    waiter.start()
                    self.assertTrue(placed.wait(10))
            with transaction.atomic():
                wrote.append("importer")
        for waiter in waiting:
            waiter.join()
        self.assertEqual(wrote, ["waiter 0", "waiter 1", "waiter 2", "importer"])

    def test_a_first_write_after_reading_never_passes_a_waiting_writer(self):
        waiting = write_queue.queued(connection.settings_dict["NAME"])
        waiting.__enter__()
        runs = []

        def work():
            runs.append(AuditLog.objects.count())
            try:
                AuditLog.objects.create(action="updated", object_type="example", message="derived")
            finally:
                if len(runs) == 1:
                    waiting.__exit__(None, None, None)

        database.serialized(work)
        self.assertEqual(runs, [0, 0])
        self.assertEqual(AuditLog.objects.filter(message="derived").count(), 1)

    def test_only_a_write_takes_a_place(self):
        with patch.object(write_queue, "queued", side_effect=AssertionError("took a place")) as queued:
            AuditLog.objects.count()
            database.serialized(AuditLog.objects.count)
            # A backup's copy only reads, so it holds no writer back.
            with tempfile.TemporaryDirectory() as beside, connection.cursor() as cursor:
                cursor.execute("VACUUM INTO %s", [f"{beside}/copy.sqlite3"])
            queued.assert_not_called()


def another_writer() -> str:
    """What a write from another connection that will not wait answers: "wrote", or its error."""

    answered = []

    def write():
        try:
            with database.without_waiting():
                AuditLog.objects.create(action="updated", object_type="report", message="another writer")
            answered.append("wrote")
        except OperationalError as exc:
            answered.append(str(exc))
        finally:
            connection.close()

    writer = threading.Thread(target=write)
    writer.start()
    writer.join()
    return answered[0]


class WriteLockTests(TransactionTestCase):
    """A serialized transaction holds the write lock from its first write, and
    never commits a decision another writer's commit made stale."""

    def written(self) -> list[str]:
        return list(AuditLog.objects.filter(object_type="example").values_list("message", flat=True))

    def test_reading_holds_no_writer_back_and_a_decision_it_made_stale_runs_again(self):
        seen, after = [], []

        def work():
            with transaction.atomic():
                seen.append(AuditLog.objects.filter(object_type="report").count())
            if len(seen) == 1:
                self.assertEqual(another_writer(), "wrote")
            # Best effort: its own failure is caught where it is written.
            record_event(action="created", type_label="example", message=f"saw {seen[-1]}")
            after.append(another_writer())

        with bindings.operation_context(interface="web", actor="example", operation="example.write"):
            database.serialized(work)
        self.assertEqual(seen, [0, 1])
        self.assertEqual(self.written(), ["saw 1"])
        self.assertIn("database is locked", after[-1])

    def test_a_look_at_what_is_open_holds_no_writer_back_while_it_derives(self):
        seen = []

        def derived():
            AuditLog.objects.count()
            seen.append(another_writer())
            return ()

        with (
            patch.object(problems, "look_due", return_value=True),
            patch.object(problems.domains, "domain_notifications", side_effect=derived),
        ):
            sweep._note_open_problems()
        self.assertEqual(seen, ["wrote"])

    def test_a_change_commits_only_with_its_row_and_a_record_beside_none_undoes_nothing(self):
        with patch.object(AuditLog.objects, "create", side_effect=RuntimeError("db")):
            with self.assertRaises(RuntimeError), transaction.atomic():
                AuditLog(action="updated", object_type="example.change", message="the change").save()
                record_event(action="updated", type_label="example.import")
            with self.assertRaises(RuntimeError):
                record_event(action="updated", type_label="example.import", required=True)
        self.assertFalse(AuditLog.objects.filter(object_type="example.change").exists())
        with transaction.atomic():
            self.assertIsNone(
                record_event(action="viewed", type_label="example.viewed", metadata={"unwritable": object()})
            )
            AuditLog(action="updated", object_type="example.change", message="the change").save()
        self.assertTrue(AuditLog.objects.filter(object_type="example.change").exists())

    def test_a_statement_holds_the_lock_only_when_it_writes(self):
        statements = {
            "WITH seen AS (SELECT 'delete' AS word) SELECT word FROM seen": False,
            'WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT "i" FROM n': False,
            "WITH seen AS (SELECT 1 AS i) INSERT INTO core_auditlog (action) SELECT 'x' FROM seen WHERE 0": True,
            "UPDATE core_auditlog SET message = '' WHERE 0": True,
        }
        for sql, held in statements.items():
            with self.subTest(sql=sql), connection.optimistically(), transaction.atomic():
                connection.cursor().execute(sql)
                self.assertEqual(database.holds_write_lock(), held)

    def test_a_writer_that_gives_up_names_what_holds_the_lock(self):
        with (
            bindings.operation_context(interface="web", actor="example", operation="example.slow"),
            transaction.atomic(),
        ):
            refused = [another_writer()]
            # Behind a writer already waiting, it gives up in Notifications.
            with write_queue.queued(connection.settings_dict["NAME"]):
                refused.append(another_writer())
        for answer in refused:
            self.assertIn("database is locked", answer)
            self.assertIn("example.slow", answer)


def read_outside() -> bytes:
    return http_read.fetch("GET", "https://example.com/", timeout=1, limit=100)[1]


class NothingWaitsUnderTheWriteLockTests(TransactionTestCase):
    def test_a_wait_is_refused_from_the_first_write_whatever_makes_it(self):
        def waits_then_writes():
            time.sleep(0)
            AuditLog.objects.create(action="updated", object_type="example", message="first")
            with self.assertRaises(outbound.OutboundInWrite):
                time.sleep(0)

        database.serialized(waits_then_writes)
        asked = []
        with answering(lambda request: asked.append(request) or Response({})):
            # An exception lets a request wait, never the lock.
            with transaction.atomic(), allowed("lookup"), self.assertRaises(outbound.OutboundInWrite):
                read_outside()
            self.assertEqual(asked, [])
            self.assertEqual(read_outside(), b"{}")

    @override_settings(SEVERINO_STRICT_REQUESTS=False)
    def test_in_production_the_call_goes_and_is_logged_once_for_its_operation(self):
        with answering(lambda _request: Response({})), self.assertLogs("severino.request", "ERROR") as logged:
            for operation in ("example.first", "example.second"):
                with (
                    bindings.operation_context(interface="web", actor="example", operation=operation),
                    transaction.atomic(),
                ):
                    self.assertEqual([read_outside(), read_outside()], [b"{}", b"{}"])
        self.assertEqual(len(logged.records), 2)
        self.assertIn("read_outside", logged.output[0])
