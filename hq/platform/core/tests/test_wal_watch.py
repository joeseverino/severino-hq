"""A commit by any process ends the wait on its database's write-ahead log."""

import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from django.test import SimpleTestCase

# A bound on a wait for the kernel's event, never a pause: a commit's event is
# queued before the process that wrote it exits.
WITHIN = 30.0

_COMMITS = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], autocommit=True) as database:
    for statement in sys.argv[2:]:
        database.execute(statement)
database.close()
"""


def committed_elsewhere(database: Path | str, *statements: str) -> None:
    """Each statement committed by a process of its own, which is the last
    connection to ``database`` when nobody else holds one, so it deletes the
    log as it closes."""

    subprocess.run([sys.executable, "-I", "-c", _COMMITS, str(database), *statements], check=True)


class WaitTests(SimpleTestCase):
    def setUp(self):
        from hq.platform.core.wal_watch import Watch

        self.database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "example.sqlite3"
        committed_elsewhere(self.database, "PRAGMA journal_mode=WAL", "CREATE TABLE example (n)")
        self.writes = self.enterContext(Watch(self.database))

    def _quiet(self) -> None:
        """Every event queued so far read."""

        while self.writes.wait(0):
            pass

    def _commit_ends_the_wait(self) -> None:
        self._quiet()
        self.assertFalse(self.writes.wait(0))
        committed_elsewhere(self.database, "INSERT INTO example VALUES (1)")
        self.assertTrue(self.writes.wait(WITHIN))

    def test_a_commit_by_another_process_ends_the_wait(self):
        self._commit_ends_the_wait()

    def test_a_commit_ends_the_wait_after_a_checkpoint_truncates_the_log(self):
        with closing(sqlite3.connect(self.database)) as reader:
            # An open connection keeps the log in place through the checkpoint.
            reader.execute("SELECT count(*) FROM example").fetchone()
            committed_elsewhere(self.database, "INSERT INTO example VALUES (1)", "PRAGMA wal_checkpoint(TRUNCATE)")
            self.assertEqual(Path(f"{self.database}-wal").stat().st_size, 0)

            self._commit_ends_the_wait()

    def test_a_commit_ends_the_wait_after_the_last_connection_deletes_the_log(self):
        committed_elsewhere(self.database, "INSERT INTO example VALUES (1)")
        self.assertFalse(Path(f"{self.database}-wal").exists())

        self._commit_ends_the_wait()
        self._commit_ends_the_wait()

    def test_a_ring_ends_the_wait_and_every_later_one(self):
        self.writes.ring()

        self.assertFalse(self.writes.wait(None))
        self.assertFalse(self.writes.wait(None))
