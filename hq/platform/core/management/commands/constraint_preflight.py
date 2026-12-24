"""Count the rows each pending constraint would refuse when it is added.

Adding a check or a unique constraint fails if the rows a table stores break
it. A migration may delete or rewrite those rows
first, so a copy is migrated as ``migrate`` would, counting just before each
added constraint. Exit status 1 when a pending constraint would be refused by a row.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeIs, override

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, FieldError
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connection, connections, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import AddConstraint
from django.db.models.sql.query import Query

from hq.platform.application.ui import counted
from hq.platform.core.database_copy import on_a_copy

# Amounts of money, counted for the owner and held by no constraint: whether a
# negative amount means something (a refund) is not this command's to decide.
INFORMATIONAL = (
    ("assets.Asset", "total_cost"),
    ("expenses.Expense", "total_cost"),
    ("receipts.Receipt", "amount"),
)


@dataclass(frozen=True, slots=True)
class ConstraintCheck:
    """One ``AddConstraint``, as its migration states it."""

    app: str
    migration: str
    position: int
    name: str
    table: str
    key: str
    # The rows it refuses: a query's FROM clause and what follows it.
    refused: str

    @property
    def counting(self) -> str:
        return f"SELECT COUNT(*) {self.refused}"

    @property
    def sampling(self) -> str:
        return f'SELECT "{self.key}" {self.refused} LIMIT 5'


def _broken(constraint: models.CheckConstraint, model, editor) -> str:
    """The rows a check refuses: those its condition is false for, since a
    check passes when it is true or unknown."""

    # django-stubs leaves out the private `_get_check_sql`, the SQL Django itself checks rows with.
    condition = constraint._get_check_sql(model, editor)  # type: ignore[attr-defined]
    return f'FROM "{model._meta.db_table}" WHERE NOT ({condition})'


def _alike(constraint: models.UniqueConstraint, model, editor) -> str:
    """The rows a unique constraint refuses: of those it covers, every one
    that holds what another does. A null is like no other value unless the
    constraint says so."""

    query = Query(model, alias_cols=False)
    compiler = query.get_compiler(connection=editor.connection)
    parts = []
    for part in constraint.expressions or map(models.F, constraint.fields):
        sql, params = compiler.compile(part.resolve_expression(query))  # type: ignore[union-attr]  # an ``F`` or a function, which both resolve
        parts.append(sql % tuple(map(editor.quote_value, params)))
    covers = [] if constraint.nulls_distinct is False else [f"{part} IS NOT NULL" for part in parts]
    # django-stubs leaves out the private `_get_condition_sql`, the SQL of the index Django makes.
    if condition := constraint._get_condition_sql(model, editor):  # type: ignore[attr-defined]
        covers.append(f"({condition})")
    covered = " AND ".join(covers) or "TRUE"
    alike = f'"{model._meta.pk.column}", COUNT(*) OVER (PARTITION BY {", ".join(parts)}) AS alike'
    return f'FROM (SELECT {alike} FROM "{model._meta.db_table}" WHERE {covered}) WHERE alike > 1'  # noqa: S608 - a model's own identifiers and its migration's constraint, which no parameter can carry


def _refused(constraint: models.BaseConstraint, model, editor) -> str:
    if isinstance(constraint, models.UniqueConstraint):
        return _alike(constraint, model, editor)
    assert isinstance(constraint, models.CheckConstraint), constraint  # noqa: S101 - what ``_counts`` lets through
    return _broken(constraint, model, editor)


def _check(app: str, migration: str, position: int, operation: AddConstraint, model, editor) -> ConstraintCheck:
    constraint = operation.constraint
    return ConstraintCheck(
        app=app,
        migration=migration,
        position=position,
        name=constraint.name,
        table=model._meta.db_table,
        key=model._meta.pk.column,
        refused=_refused(constraint, model, editor),
    )


def _counts(operation: object) -> TypeIs[AddConstraint]:
    return isinstance(operation, AddConstraint) and isinstance(
        operation.constraint, models.CheckConstraint | models.UniqueConstraint
    )


def checks() -> Iterator[ConstraintCheck]:
    """Every constraint a migration on disk adds, in migration order,
    stated against the models as they are now."""

    loader = MigrationLoader(None, ignore_no_migrations=True)
    editor = connection.SchemaEditorClass(connection, collect_sql=True)
    for app, name in sorted(loader.disk_migrations):
        migration = loader.disk_migrations[app, name]
        for position, operation in enumerate(migration.operations, start=1):
            if not _counts(operation):
                continue
            try:
                check = _check(app, name, position, operation, apps.get_model(app, operation.model_name), editor)
            except LookupError, FieldDoesNotExist, FieldError:  # noqa: S112 - a model or field a later migration removed has nothing to count
                continue
            yield check


@dataclass(frozen=True, slots=True)
class Counted:
    check: ConstraintCheck
    count: int
    sample: list[object]


class _CountFirst(AddConstraint):
    """An ``AddConstraint`` that counts the rows it refuses at the point
    in the plan where it runs, and adds the constraint only when there are none,
    so the run goes on and counts the rest."""

    def __init__(self, operation: AddConstraint, migration: str, position: int, found: list[Counted]):
        super().__init__(operation.model_name, operation.constraint)
        self.migration = migration
        self.position = position
        self.found = found

    @override
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        check = _check(app_label, self.migration, self.position, self, model, schema_editor)
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(check.counting)
            (count,) = cursor.fetchone()
            cursor.execute(check.sampling)
            sample = [row[0] for row in cursor.fetchall()]
        self.found.append(Counted(check, count, sample))
        if not count:
            super().database_forwards(app_label, schema_editor, from_state, to_state)


# Through SQLite's backup API from a read-only handle, so the original file is
# never written; the copy lives in a temporary folder and is deleted with it.
def _migrate(found: list[Counted]) -> list[tuple[str, str]]:
    """Run the plan ``migrate`` runs with no arguments, counting before each
    added constraint, and name the migrations it applied."""

    copy = connections[DEFAULT_DB_ALIAS]
    copy.prepare_database()
    executor = MigrationExecutor(copy)
    executor.loader.check_consistent_history(copy)
    if conflicts := executor.loader.detect_conflicts():
        raise CommandError(f"Conflicting migrations: {conflicts}.")
    targets = executor.loader.graph.leaf_nodes()
    plan = executor.migration_plan(targets)
    for migration, _backwards in plan:
        # Each migration the loader made is given a list of its own, so the
        # migration module stays as it was.
        migration.operations = [
            _CountFirst(operation, migration.name, number, found) if _counts(operation) else operation
            for number, operation in enumerate(migration.operations, 1)
        ]
    # django-stubs leaves out the private `_create_project_state`, the state `migrate` starts from.
    state = executor._create_project_state(with_applied_migrations=True)  # type: ignore[attr-defined]
    try:
        executor.migrate(targets, plan=plan, state=state)
    except Exception as failed:
        raise CommandError(f"The pending migrations fail on this database: {failed}") from failed
    return [(migration.app_label, migration.name) for migration, _backwards in plan]


def _informational() -> Iterator[tuple[str, str]]:
    for label, column in INFORMATIONAL:
        table = apps.get_model(label)._meta.db_table
        yield (
            f"{table}.{column} below zero",
            f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" < 0',  # noqa: S608 - a model's own identifiers
        )


class Command(BaseCommand):
    help = "Migrate a copy of the database and count the rows each added constraint would refuse."
    requires_system_checks = ()

    @override
    def add_arguments(self, parser):
        parser.add_argument(
            "--path",
            help="The SQLite database file to copy. Defaults to the configured database.",
        )
        parser.add_argument(
            "--sql",
            action="store_true",
            help="Print the counting statements and read nothing.",
        )

    @override
    def handle(self, *args, **options):
        if options["sql"]:
            self._print_sql()
            return
        found: list[Counted] = []
        with on_a_copy(Path(options["path"] or connection.settings_dict["NAME"])):
            applied = _migrate(found)
            refused = self._report(applied, found)
        if refused:
            raise CommandError(
                f"{counted(refused, 'pending constraint', 'pending constraints')} would be refused by a stored row."
            )

    def _print_sql(self) -> None:
        for check in checks():
            self.stdout.write(f"-- {check.app}.{check.migration} #{check.position} {check.name}")
            self.stdout.write(f"{check.counting};")
        for label, statement in _informational():
            self.stdout.write(f"-- informational: {label}")
            self.stdout.write(f"{statement};")

    def _report(self, applied: list[tuple[str, str]], found: list[Counted]) -> int:
        self.stdout.write(f"{counted(len(applied), 'pending migration', 'pending migrations')} run on a copy")
        heading = None
        for item in found:
            check = item.check
            if heading != (check.app, check.migration):
                heading = (check.app, check.migration)
                self.stdout.write(f"{check.app}.{check.migration} (pending)")
            line = f"  #{check.position} {check.name}: {item.count} of {check.table} refused"
            if item.count:
                line += f" (for example {check.key} {', '.join(map(str, item.sample))})"
            self.stdout.write(line)
        self.stdout.write("informational (no constraint is added)")
        with connection.cursor() as cursor:
            for label, statement in _informational():
                cursor.execute(statement)
                (count,) = cursor.fetchone()
                self.stdout.write(f"  {label}: {count}")
        return sum(1 for item in found if item.count)
