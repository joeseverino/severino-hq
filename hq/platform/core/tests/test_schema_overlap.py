"""A deploy keeps the release before serving only where this one's migrations leave everything it was built on."""

from types import SimpleNamespace

from django.db import connection, transaction
from django.db.migrations import AddField, DeleteModel, RemoveField, RunPython, RunSQL, SeparateDatabaseAndState
from django.db.migrations.operations.base import Operation
from django.db.models import TextField
from django.test import TestCase

from hq.platform.core import schema_overlap

THING = (
    "CREATE TABLE example_thing (id integer NOT NULL PRIMARY KEY, name varchar(20) NOT NULL, "
    'size integer NULL CHECK ("size" >= 0), maker_id integer NULL REFERENCES example_maker (id), '
    "CONSTRAINT short CHECK (name <> ')' AND length(name) < 9))"
)
STANDS = (
    "CREATE TABLE example_maker (id integer NOT NULL PRIMARY KEY, code varchar(9) NOT NULL UNIQUE)",
    THING,
    "CREATE INDEX example_by_size ON example_thing (size)",
    "CREATE UNIQUE INDEX example_one_name ON example_thing (name) WHERE size IS NULL",
    "CREATE TRIGGER example_counts AFTER INSERT ON example_thing BEGIN SELECT 1; END",
    'CREATE VIEW example_words AS SELECT name FROM "example_thing"',
)


def remade(sql: str) -> tuple[str, ...]:
    """The table made again as ``sql`` says, as Django remakes one on SQLite, with what else stood on it."""

    return (
        "DROP VIEW example_words",
        sql.replace("example_thing", "new__example_thing", 1),
        "DROP TABLE example_thing",
        "ALTER TABLE new__example_thing RENAME TO example_thing",
        *STANDS[2:],
    )


class SchemaOverlapTests(TestCase):
    def refused(self, changes: tuple[str, ...], operations: tuple[Operation, ...]) -> str:
        """The word for why the older web may not serve through ``changes``, which ``operations`` made, or none."""

        ran = [SimpleNamespace(app_label="example", name="0002_next", operations=operations)]

        with transaction.atomic(), connection.cursor() as cursor:
            for sql in STANDS:
                cursor.execute(sql)
            before = schema_overlap.read()
            for sql in changes:
                cursor.execute(sql)
            reason = schema_overlap.refused(before, schema_overlap.read(), ran)
            transaction.set_rollback(True)
        return reason.word if reason else ""

    def test_what_only_adds_lets_the_older_web_serve_and_nothing_else_does(self):
        class Unknown(Operation):
            pass

        adds = AddField("thing", "note", TextField(null=True))
        for case, word, changes, *operations in (
            ("nothing", "", ()),
            ("a table, whatever it holds", "", ('CREATE TABLE example_new (id integer NOT NULL UNIQUE CHECK ("id" > 0))',)),
            ("a nullable column", "", ("ALTER TABLE example_thing ADD COLUMN note text NULL",)),
            ("a column the database fills", "", ("ALTER TABLE example_thing ADD COLUMN note text NOT NULL DEFAULT 'x'",)),
            ("a column the database computes", "", ("ALTER TABLE example_thing ADD COLUMN twice integer NOT NULL GENERATED ALWAYS AS (size * 2) VIRTUAL",)),
            ("a new column that refers to a table", "", ("ALTER TABLE example_thing ADD COLUMN by_id integer NULL REFERENCES example_maker (id)",)),
            ("a plain index", "", ("CREATE INDEX example_by_name ON example_thing (name)",)),
            ("the same table made again", "", remade(THING)),
            ("a column added by a remake", "", remade(THING.replace("maker_id", "note text NULL, maker_id"))),
            ("a table gone", "table-removed", ("DROP TABLE example_thing",)),
            ("a column gone", "column-removed", ("ALTER TABLE example_thing DROP COLUMN maker_id",)),
            ("a column renamed", "column-removed", ("ALTER TABLE example_thing RENAME COLUMN maker_id TO made_by",)),
            ("a column's type", "column-changed", remade(THING.replace("varchar(20)", "varchar(9)"))),
            ("a column that must now hold a value", "column-changed", remade(THING.replace("size integer NULL", "size integer NOT NULL"))),
            ("a default gone or moved", "column-changed", remade(THING.replace("name varchar(20) NOT NULL", "name varchar(20) NOT NULL DEFAULT 'x'"))),
            ("a column the older web never fills", "column-required", remade(THING.replace("maker_id", "note text NOT NULL, maker_id"))),
            ("a rule that must be unique", "unique-changed", ("CREATE UNIQUE INDEX example_one_size ON example_thing (size)",)),
            ("a unique rule on other rows", "unique-changed", ("DROP INDEX example_one_name", "CREATE UNIQUE INDEX example_one_name ON example_thing (name)")),
            ("a unique rule an upsert names, gone", "unique-changed", ("DROP INDEX example_one_name",)),
            ("a unique column", "unique-changed", remade(THING.replace("NOT NULL, size", "NOT NULL UNIQUE, size"))),
            ("a check", "check-changed", remade(THING[:-1] + ", CHECK (id > 0))")),
            ("another check in one's place", "check-changed", remade(THING.replace(">= 0", "> 0"))),
            ("a check changed past a quoted parenthesis", "check-changed", remade(THING.replace("< 9", "< 8"))),
            ("a check gone", "check-changed", remade(THING.replace(' CHECK ("size" >= 0)', ""))),
            ("a reference on an old column", "reference-added", remade(THING.replace("NOT NULL, size", "NOT NULL REFERENCES example_maker (code), size"))),
            ("the words of a view", "trigger-changed", ("DROP VIEW example_words", 'CREATE VIEW example_words AS SELECT size FROM "example_thing"')),
            ("a trigger", "trigger-changed", ("CREATE TRIGGER example_refuses BEFORE DELETE ON example_thing BEGIN SELECT 1; END",)),
            ("an operation that adds", "", (), adds),
            ("a column emptied and made again", "data-rewritten", ("ALTER TABLE example_thing DROP COLUMN maker_id", "ALTER TABLE example_thing ADD COLUMN maker_id integer NULL REFERENCES example_maker (id)"), RemoveField("thing", "maker"), adds),
            ("a table emptied and made again", "data-rewritten", remade(THING), DeleteModel("Thing")),
            ("code", "data-rewritten", (), adds, RunPython(RunPython.noop)),
            ("SQL", "data-rewritten", (), RunSQL("SELECT 1")),
            ("SQL beside the state it stands for", "data-rewritten", (), SeparateDatabaseAndState([RunSQL("SELECT 1")])),
            ("the state alone", "", (), SeparateDatabaseAndState(state_operations=[RemoveField("thing", "maker")])),
            ("an operation that is not Django's", "data-rewritten", (), Unknown()),
        ):  # fmt: skip
            with self.subTest(case):
                self.assertEqual(self.refused(changes, operations), word)
