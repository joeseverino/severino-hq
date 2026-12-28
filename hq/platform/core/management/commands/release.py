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

``--restored`` is ``hq-host restore`` readying an archive's database before
HQ starts on it: one a later release migrated is refused, and its old work is
ended (``application.restore``), as the last line says.
"""

import os
import time
from pathlib import Path
from typing import Any, override

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration
from django.utils.text import get_text_list

from hq.platform.core import schema_overlap
lazy from hq.platform.application import restore


def pending() -> list[Migration]:
    """What this release changes a schema that exists by: a database with
    nothing applied yet has nothing a previous release could run on.

    A database that holds part of what one migration replaces is refused.
    Django leaves such a migration out of its graph and says nothing, so its
    app would keep the schema it stopped at and take the next change on it."""

    executor = MigrationExecutor(connection)
    if not executor.loader.applied_migrations:
        return []
    if left_out := sorted(executor.loader.replacements.keys() - executor.loader.graph.nodes.keys()):
        named = get_text_list([".".join(key) for key in left_out], "and")
        raise CommandError(
            f"This database has only some of the migrations that {named} replaces. "
            "Run the last release that ships them all, then this one."
        )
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


def unknown() -> list[str]:
    """What a later release applied, which Django passes over: a migration
    this one lacks, of an app it has, and that none of its own replaces."""

    loader = MigrationExecutor(connection).loader
    replaced = {key for migration in loader.replacements.values() for key in migration.replaces}
    applied = set(loader.applied_migrations) - set(loader.disk_migrations) - replaced
    return sorted(f"{app}.{name}" for app, name in applied if app in loader.migrated_apps)


class Command(BaseCommand):
    help = "Apply migrations, keeping the database first where the host asks."

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--restored", action="store_true", help="The database is an archive's: end its old work.")

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        if options["restored"] and (later := unknown()):
            raise CommandError(f"The archive is a later release's: this one lacks {later[-1]}.")
        stands = restore.last_act() if options["restored"] else ""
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
        if stands:
            self.stdout.write(f"restored={stands}|{restore.settle()}")
