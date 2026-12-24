"""Whether the release before can keep serving while this one's migrations land, and after.

It can when they only add to the schema it was built with: a deploy then swaps
the two webs with both running. One that takes away or changes anything, holds
the older web's writes to a rule it never knew, or rewrites rows while that web
writes them, stops it first. What is judged is the database itself, before and
after, so no list of Django's operations is kept in step with it, and SQLite's
table remake is judged by the table it leaves (docs/Deployment.md, How a deploy
runs). It fails closed: what is not known to be safe is a reason.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from django.db import connection
from django.db.migrations.migration import Migration
from django.db.migrations.operations import DeleteModel, RemoveField, RunPython, RunSQL, SeparateDatabaseAndState

# Each token that opens, closes or hides a CHECK in the SQL a table was made with.
_CHECKS = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|\bCHECK\b|[()]""", re.IGNORECASE)
# How pragma_table_xinfo marks a column SQLite computes (sqlite.org/pragma.html).
_COMPUTED = (2, 3)


class Reason(NamedTuple):
    """Why the two may not overlap: a word for the deploy's public log, and where, for the private one."""

    word: str
    where: str


class Column(NamedTuple):
    type: str
    required: int
    default: str | None
    key: int
    computed: int


@dataclass(frozen=True)
class Table:
    columns: Mapping[str, Column]
    unique: frozenset[Any]
    checks: frozenset[str]
    references: frozenset[tuple[Any, ...]]
    triggers: frozenset[tuple[str, str]]


def _checks(sql: str) -> frozenset[str]:
    found, start, depth = set(), None, 0
    for token in _CHECKS.finditer(sql):
        if start is None:
            if token[0].upper() == "CHECK":
                start, depth = token.end(), 0
        elif token[0] in "()":
            depth += 1 if token[0] == "(" else -1
            if depth == 0:
                found.add(sql[start : token.end()].strip())
                start = None
    return frozenset(found)


def read() -> dict[str, Table]:
    """Every table of the database, as SQLite holds it."""

    with connection.cursor() as cursor:

        def rows(sql: str, *params: Any) -> list[tuple[Any, ...]]:
            cursor.execute(sql, params)
            return cursor.fetchall()

        def unique(table: str) -> Iterable[Any]:
            for name, sql in rows(
                "SELECT list.name, made.sql FROM pragma_index_list(%s) AS list"
                " LEFT JOIN sqlite_master AS made ON made.type = 'index' AND made.name = list.name"
                ' WHERE list."unique"',
                table,
            ):
                # A constraint's own index has no SQL, so its columns name it.
                yield sql or tuple(rows("SELECT name FROM pragma_index_info(%s)", name))

        return {
            table: Table(
                columns={
                    name: Column(*rest)
                    for name, *rest in rows(
                        'SELECT name, type, "notnull", dflt_value, pk, hidden FROM pragma_table_xinfo(%s)', table
                    )
                },
                unique=frozenset(unique(table)),
                checks=_checks(sql),
                references=frozenset(
                    rows(
                        'SELECT "from", "table", "to", on_update, on_delete FROM pragma_foreign_key_list(%s)',
                        table,
                    )
                ),
                # A view of it too: what reads one is built again as its words change,
                # under the write lock (``search_index.in_place``).
                triggers=frozenset(
                    rows(
                        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = %s"
                        """ OR type = 'view' AND instr(sql, '"' || %s || '"')""",
                        table,
                        table,
                    )
                ),
            )
            for table, sql in rows("SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name")
        }


def _rewritten(operations: Iterable[Any], migration: Migration) -> Reason | None:
    """The first operation that may write or drop rows, which a later one can make
    again: one of Django's own that runs code or SQL or removes, or any that is not Django's."""

    for operation in operations:
        if isinstance(operation, SeparateDatabaseAndState):
            if found := _rewritten(operation.database_operations, migration):
                return found
        elif isinstance(operation, (DeleteModel, RemoveField, RunPython, RunSQL)) or not type(
            operation
        ).__module__.startswith("django.db.migrations.operations."):
            return Reason("data-rewritten", f"{migration.app_label}.{migration.name}")
    return None


def _changed(name: str, was: Table, now: Table) -> Reason | None:
    """The first way ``now`` is not ``was`` with something added that its web never meets."""

    for column, held in was.columns.items():
        if column not in now.columns:
            return Reason("column-removed", f"{name}.{column}")
        if now.columns[column] != held:
            return Reason("column-changed", f"{name}.{column}")
    for column, added in now.columns.items():
        if column not in was.columns and added.required and added.default is None and added.computed not in _COMPUTED:
            return Reason("column-required", f"{name}.{column}")
    if now.unique != was.unique:
        return Reason("unique-changed", name)
    if now.checks != was.checks:
        return Reason("check-changed", name)
    if any(reference[0] in was.columns for reference in now.references - was.references):
        return Reason("reference-added", name)
    if now.triggers != was.triggers:
        return Reason("trigger-changed", name)
    return None


def refused(before: Mapping[str, Table], after: Mapping[str, Table], ran: Iterable[Migration]) -> Reason | None:
    """The first reason the release that ``before`` was built for may not
    serve beside the one whose migrations ``ran``, or None."""

    for migration in ran:
        if found := _rewritten(migration.operations, migration):
            return found
    for name, was in before.items():
        if name not in after:
            return Reason("table-removed", name)
        if found := _changed(name, was, after[name]):
            return found
    return None
