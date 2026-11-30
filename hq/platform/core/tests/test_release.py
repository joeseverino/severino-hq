"""A release phase about to change the schema keeps the database first, where the host says."""

import sqlite3
import tempfile
from contextlib import closing
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError
from django.test import TransactionTestCase

from hq.platform.core.management.commands import release


class ReleaseTests(TransactionTestCase):
    # A copy is made outside a transaction, as the release phase makes it.
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kept = self.dir / "severino.sqlite3.before-migrate"
        self.migrate = self.enterContext(patch.object(release, "call_command"))

    def release(self, *, pending: bool, named: str | None = None):
        environ = {"SEVERINO_SCHEMA_SNAPSHOT": str(self.kept) if named is None else named}
        with patch.dict("os.environ", environ), patch.object(release, "pending", return_value=pending):
            call_command("release", stdout=StringIO(), stderr=StringIO())

    def tables(self, path: Path) -> set[str]:
        with closing(sqlite3.connect(path)) as copy:
            return {name for (name,) in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def test_a_pending_migration_keeps_the_whole_database_first(self):
        self.release(pending=True)

        self.assertIn("django_migrations", self.tables(self.kept))
        self.assertIn("jobs_job", self.tables(self.kept))
        self.migrate.assert_called_once_with("migrate", interactive=False, verbosity=1)
        self.assertFalse(self.kept.with_name(self.kept.name + ".partial").exists())

    def test_nothing_pending_keeps_nothing(self):
        self.release(pending=False)

        self.assertFalse(self.kept.exists())
        self.migrate.assert_called_once()

    def test_a_copy_already_kept_is_the_one_the_release_found(self):
        self.kept.write_bytes(b"the database before the first attempt")

        self.release(pending=True)

        self.assertEqual(self.kept.read_bytes(), b"the database before the first attempt")

    def test_a_host_that_names_no_path_is_only_migrated(self):
        self.release(pending=True, named="")

        self.assertEqual(list(self.dir.iterdir()), [])
        self.migrate.assert_called_once()

    def test_a_copy_that_fails_migrates_nothing(self):
        with (
            patch.object(release, "keep", side_effect=OperationalError("disk full")),
            self.assertRaises(OperationalError),
        ):
            self.release(pending=True)

        self.migrate.assert_not_called()

    def test_what_is_pending_is_read_from_the_migration_graph(self):
        self.assertFalse(release.pending())

    def test_a_database_with_nothing_applied_has_nothing_to_keep(self):
        with patch("django.db.migrations.recorder.MigrationRecorder.applied_migrations", return_value={}):
            self.assertFalse(release.pending())

    def test_an_unapplied_migration_on_a_standing_schema_is_pending(self):
        applied = release.MigrationExecutor(release.connection).loader.applied_migrations
        latest = max(key for key in applied if key[0] == "jobs")
        rest = {key: value for key, value in applied.items() if key != latest}
        with patch("django.db.migrations.recorder.MigrationRecorder.applied_migrations", return_value=rest):
            self.assertTrue(release.pending())


class ReleaseReprojectionTests(TransactionTestCase):
    """A release phase that migrates the search index draws none of its rows;
    HQ does once it serves, on a job of its own, while search reads them as they stand."""

    def test_a_release_that_migrates_the_index_leaves_its_rows_to_a_job(self):
        from hq.domains.jobs.testing import held_jobs
        from hq.domains.projects.models import Project
        from hq.platform.application import outbound_work
        from hq.platform.search_index.models import SearchDocument

        project = Project.objects.create(name="Lighthouse")
        row = SearchDocument.objects.filter(scope="projects", object_id=project.slug)
        call_command("migrate", "search_index", "0008", verbosity=0)
        row.update(body="harbor")

        call_command("release", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(row.get().body, "harbor")
        with held_jobs() as jobs:
            self.assertEqual(outbound_work.start_due_at_start(), ("search.reproject",))
            jobs.run()
        self.assertIn("Lighthouse", row.get().body + row.get().title)
        self.assertEqual(outbound_work.start_due_at_start(), ())
