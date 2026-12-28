"""A release phase about to change the schema keeps the database first, where the host says."""

import sqlite3
import tempfile
from contextlib import closing
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.db.migrations import Migration
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from hq.platform.core.management.commands import release
from hq.platform.core.testing import declare, shipping


class ReleaseTests(TransactionTestCase):
    # A copy is made outside a transaction, as the release phase makes it.
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kept = self.dir / "severino.sqlite3.before-migrate"
        self.migrate = self.enterContext(patch.object(release, "call_command"))

    def release(self, *, pending: bool, named: str | None = None):
        environ = {"SEVERINO_SCHEMA_SNAPSHOT": str(self.kept) if named is None else named}
        with (
            patch.dict("os.environ", environ),
            patch.object(release, "pending", return_value=[Migration("0002", "example")] if pending else []),
        ):
            call_command("release", stdout=StringIO(), stderr=StringIO())

    def tables(self, path: Path) -> set[str]:
        with closing(sqlite3.connect(path)) as copy:
            return {name for (name,) in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def test_the_database_is_kept_whole_before_a_pending_migration_and_only_then(self):
        found = b"the database before the first attempt"
        for case, pending, named, before, kept in (
            ("nothing pending", False, None, None, False),
            ("a host that names no path", True, "", None, False),
            ("a schema about to change", True, None, None, True),
            # From an earlier attempt at this release, so it is never replaced.
            ("a copy already kept", True, None, found, True),
        ):
            with self.subTest(case):
                self.migrate.reset_mock()
                self.kept.unlink(missing_ok=True)
                if before:
                    self.kept.write_bytes(before)

                self.release(pending=pending, named=named)

                self.assertEqual([each.name for each in self.dir.iterdir()], [self.kept.name] if kept else [])
                self.migrate.assert_called_once_with("migrate", interactive=False, verbosity=1)
                if before:
                    self.assertEqual(self.kept.read_bytes(), before)
                elif kept:
                    self.assertLessEqual({"django_migrations", "jobs_job"}, self.tables(self.kept))

    def test_a_copy_that_fails_migrates_nothing(self):
        with (
            patch.object(release, "keep", side_effect=OperationalError("disk full")),
            self.assertRaises(OperationalError),
        ):
            self.release(pending=True)

        self.migrate.assert_not_called()

    def test_a_migration_a_live_webs_writes_cannot_wait_out_may_not_overlap(self):
        said = StringIO()
        with patch.dict(release.connection.settings_dict["OPTIONS"], timeout=0):
            call_command("release", stdout=said)
        self.assertEqual(said.getvalue().splitlines()[-1], "overlap=no:too-long migrate")

    def applied(self, *more: tuple[str, str], none: bool = False):
        """Django's record of what this database applied, with ``more`` in it, or empty."""

        held = {} if none else MigrationRecorder(release.connection).applied_migrations() | dict.fromkeys(more)
        return patch.object(MigrationRecorder, "applied_migrations", return_value=held)

    def test_only_a_standing_schema_with_a_migration_unapplied_is_pending(self):
        with shipping("jobs") as added:
            self.assertEqual([(each.app_label, each.name) for each in release.pending()], [added])
            with self.applied(none=True):
                self.assertEqual(release.pending(), [])

    def test_a_database_with_part_of_what_a_migration_replaces_is_refused_untouched(self):
        """Django leaves such a migration out of its plan and reports nothing to apply."""

        with (
            shipping("jobs", replaces=("9997_example", "9998_example")) as added,
            self.applied(("jobs", "9997_example")),
            self.assertRaisesMessage(CommandError, ".".join(added)),
        ):
            call_command("release", stdout=StringIO())

        self.migrate.assert_not_called()


class ReleaseReprojectionTests(TransactionTestCase):
    """A release phase that migrates the search index draws none of its rows;
    HQ does once it serves, on a job of its own, while search reads them as they stand."""

    def test_a_release_that_migrates_the_index_leaves_its_rows_to_a_job(self):
        from hq.domains.jobs.models import Job
        from hq.domains.jobs.testing import held_jobs
        from hq.platform.application import outbound_work
        from hq.platform.search_index.models import SearchDocument

        node = declare("lighthouse", "example.device", {"hostname": "alpha"})
        row = SearchDocument.objects.filter(scope="infrastructure", object_id=node.key)
        row.update(body="harbor")

        said = StringIO()
        with shipping("search_index") as added:
            # No flush between tests empties Django's own record of what it applied.
            self.addCleanup(MigrationRecorder(release.connection).record_unapplied, *added)
            call_command("release", stdout=said, stderr=StringIO())

        self.assertRegex(said.getvalue().splitlines()[-1], r"^overlap=(yes|no:[a-z-]+ \S+)$")
        self.assertEqual(row.get().body, "harbor")
        with held_jobs() as jobs:
            outbound_work.start_due_at_start()
            jobs.run()
            outbound_work.start_due_at_start()
        self.assertNotIn("harbor", row.get().body)
        self.assertEqual(Job.objects.filter(kind="search.reproject").count(), 1)

        # The release before, back for a while, drew its own copy of the log, which nothing keeps.
        SearchDocument.objects.create(scope="audit", object_id="1", body="harbor")
        with held_jobs() as jobs:
            outbound_work.start_due_at_start()
            jobs.run()
            outbound_work.start_due_at_start()
        self.assertFalse(SearchDocument.objects.filter(scope="audit").exists())
        self.assertEqual(Job.objects.filter(kind="search.reproject").count(), 2)
