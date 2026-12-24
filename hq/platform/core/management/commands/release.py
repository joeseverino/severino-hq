"""The release phase: migrate, in a one-shot container of the release's image, before any web of it serves.

Migrating keeps the database first when the schema is about to change. The
host names where (``SEVERINO_SCHEMA_SNAPSHOT``), and a release that fails puts
that copy back before the previous image starts: an image only knows the
schema it was built with. A copy already there is the database as the release
found it, from an earlier attempt at this release, so it is never replaced.

It then says whether the release before could have served meanwhile
(``schema_overlap``), which the deploy's rehearsal reads (controller/host/
rehearse.go): ``overlap=yes``, or ``overlap=no:`` with the first reason's word
and then where, which names a table or a migration.
"""

import os
import time
from pathlib import Path
from typing import Any, override

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration

from hq.platform.core import schema_overlap


def pending() -> list[Migration]:
    """What this release changes a schema that exists by: a database with
    nothing applied yet has nothing a previous release could run on."""

    executor = MigrationExecutor(connection)
    if not executor.loader.applied_migrations:
        return []
    return [migration for migration, _ in executor.migration_plan(executor.loader.graph.leaf_nodes())]


def keep(target: Path) -> None:
    """A consistent copy of the database at ``target``, whole or not at all."""

    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    # As the backup copies it: one statement, which refuses inside a
    # transaction rather than waiting on one.
    with connection.cursor() as cursor:
        cursor.execute("VACUUM INTO %s", [str(partial)])
    partial.replace(target)


class Command(BaseCommand):
    help = "Apply migrations, keeping the database first where the host asks."

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        named = os.environ.get("SEVERINO_SCHEMA_SNAPSHOT", "")
        plan = pending()
        if named and not Path(named).exists() and plan:
            keep(Path(named))
            self.stdout.write(f"Kept the database before migrating, at {named}.")
        before, began = schema_overlap.read(), time.monotonic()
        call_command("migrate", interactive=False, verbosity=options["verbosity"])
        reason = schema_overlap.refused(before, schema_overlap.read(), plan)
        # One writer at a time: a web's write waits this long for a migration, then fails.
        if time.monotonic() - began > connection.settings_dict["OPTIONS"]["timeout"]:
            reason = reason or schema_overlap.Reason("too-long", "migrate")
        self.stdout.write(f"overlap=no:{reason.word} {reason.where}" if reason else "overlap=yes")
