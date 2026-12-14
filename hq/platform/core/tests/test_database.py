"""SQLite's one write lock: refreshed statistics, turns between writers, and a lock taken only to write."""

import threading
import time
from unittest.mock import patch

from django.db import OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from hq.platform.core import bindings, database
from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog


def optimizations(queries) -> list[str]:
    return [query["sql"] for query in queries if "optimize" in query["sql"].lower()]


class OptimizeTests(TestCase):
    def test_another_database_is_left_alone(self):
        with patch.object(connection, "vendor", "postgresql"), CaptureQueriesContext(connection) as queries:
            database.optimize()
        self.assertEqual(optimizations(queries), [])


class GivesWayTests(TransactionTestCase):
    """A connection waiting for the lock gets it while another writes back to back."""

    def test_a_waiting_writer_gets_in_within_about_a_turn(self):
        stop, going = threading.Event(), threading.Event()
        commits = [0]
        # Each importer transaction holds the lock at least this long.
        held = 0.02

        def importing():
            try:
                with database.gives_way():
                    while not stop.is_set():
                        with transaction.atomic():
                            AuditLog.objects.create(action="imported", object_type="bench", message="batch")
                            time.sleep(held)
                        commits[0] += 1
                        if commits[0] == 5:
                            going.set()
            finally:
                connection.close()

        writer = threading.Thread(target=importing)
        writer.start()
        try:
            self.assertTrue(going.wait(10))
            before = commits[0]
            with transaction.atomic():
                AuditLog.objects.create(action="updated", object_type="report", message="the controller")
            landed = commits[0] - before
        finally:
            stop.set()
            writer.join()

        # Within two turns of the importer's writing, however long its commits take.
        self.assertLessEqual(landed, 2 * database.HOLDS / held)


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
            refused = another_writer()
        self.assertIn("database is locked", refused)
        self.assertIn("example.slow", refused)
