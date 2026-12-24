"""The records searched where they lie: a full-text index over a table's own rows, which holds no copy of their text.

For each search whose words are columns of its table
(``SearchDefinition.words``) the database holds a view that says them, an
FTS5 table that reads the view (sqlite.org/fts5.html, external content), and
triggers on the table that file each row as it is written. So a row is found
whatever stored it (a save, ``bulk_create``, SQL by hand), and what is stored
once is held once.

All of it is made from the declaration after each migrate, and built from the
table again wherever what stands is not exactly that: a new declaration, a
restored database that never had it, a table a migration made anew.
"""

from collections.abc import Iterable, Iterator

from django.db import connections, transaction
from django.db.models import QuerySet

from hq.platform.application.search_contracts import COLUMNS, SearchDefinition

PREFIX = "hq_search_"
_NAMES = ", ".join(COLUMNS)


def index_of(definition: SearchDefinition) -> str:
    """The full-text table of ``definition``'s records, its own alone: a scope
    (``contracts.DOTTED_NAME``) holds no ``$``, which SQLite takes unquoted in a name."""

    return PREFIX + definition.scope.replace(".", "$")


def _said(definition: SearchDefinition, connection) -> tuple[str, tuple[str, ...]]:
    """The query that says each row's words, and the columns it reads."""

    words = definition.words()
    if words is None:
        raise ValueError(f"{definition.scope} is not searched in place.")
    rows = QuerySet(definition.model).order_by().annotate(**{f"found_{name}": each for name, each in words.items()})
    rows = rows.values_list("pk", *(f"found_{name}" for name in words))
    sql, params = rows.query.get_compiler(connection=connection).as_sql()
    # A view takes no parameter, so each value is quoted as Django quotes one in an index's condition.
    quoted = tuple(connection.schema_editor().quote_value(value) for value in params)
    return sql % quoted, _columns(rows)


def _columns(rows: QuerySet) -> tuple[str, ...]:
    """The columns of its own table the words of ``rows`` are read from."""

    def read(expression) -> Iterator[str]:
        if target := getattr(expression, "target", None):
            yield target.column
        for part in expression.get_source_expressions():
            if part is not None:
                yield from read(part)

    return tuple(sorted({column for each in rows.query.annotations.values() for column in read(each)}))


def _wanted(definition: SearchDefinition, connection) -> dict[str, str]:
    """Each object ``definition``'s index is made of, by name, and the one statement that makes it."""

    quote = connection.ops.quote_name
    index, table = index_of(definition), quote(definition.model._meta.db_table)
    key = quote(definition.model._meta.pk.column)
    view = f"{index}_words"
    said, columns = _said(definition, connection)
    moved = " OR ".join(f"OLD.{quote(column)} IS NOT NEW.{quote(column)}" for column in columns)
    filed = f"INSERT INTO {index}(rowid, {_NAMES}) SELECT id, {_NAMES} FROM {view} WHERE id = NEW.{key};"  # noqa: S608 - names HQ declares
    # FTS5 takes a row out by the words it was filed under, so they are read while the row still says them.
    taken = (
        f"INSERT INTO {index}({index}, rowid, {_NAMES}) "  # noqa: S608 - names HQ declares
        f"SELECT 'delete', id, {_NAMES} FROM {view} WHERE id = OLD.{key};"
    )
    return {
        view: f"CREATE VIEW {view}(id, {_NAMES}) AS {said}",
        index: (
            f"CREATE VIRTUAL TABLE {index} USING fts5({_NAMES}, content='{view}', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2')"
        ),
        f"{index}_made": f"CREATE TRIGGER {index}_made AFTER INSERT ON {table} BEGIN {filed} END",
        f"{index}_gone": f"CREATE TRIGGER {index}_gone BEFORE DELETE ON {table} BEGIN {taken} END",
        f"{index}_was": f"CREATE TRIGGER {index}_was BEFORE UPDATE ON {table} WHEN {moved} BEGIN {taken} END",
        f"{index}_now": f"CREATE TRIGGER {index}_now AFTER UPDATE ON {table} WHEN {moved} BEGIN {filed} END",
    }


def install(definitions: Iterable[SearchDefinition], using: str, *, again: bool = False) -> list[str]:
    """Make the index of each of ``definitions`` searched in place as it is declared, and build again each that does not
    stand so, or every one ``again``; the ones built. One transaction holds it all, so a reader
    meanwhile searches what stood."""

    connection = connections[using]
    tables = set(connection.introspection.table_names())
    built = []
    with transaction.atomic(using=using), connection.cursor() as cursor:
        cursor.execute(
            "SELECT name, sql, type FROM sqlite_master WHERE name GLOB %s "
            "AND (type IN ('view', 'trigger') OR sql LIKE 'CREATE VIRTUAL TABLE%%') ORDER BY type = 'table'",
            [f"{PREFIX}*"],
        )
        found = {name: (sql, kind) for name, sql, kind in cursor.fetchall()}
        kept: set[str] = set()
        missing: dict[str, dict[str, str]] = {}
        for definition in definitions:
            if definition.in_place and definition.model._meta.db_table in tables:
                wanted = _wanted(definition, connection)
                if not again and all(found.get(name, ("",))[0] == sql for name, sql in wanted.items()):
                    kept |= wanted.keys()
                else:
                    missing[index_of(definition)] = wanted
        for name, (_sql, kind) in found.items():
            if name not in kept:
                cursor.execute(f"DROP {kind} {name}")
        for index, wanted in missing.items():
            for sql in wanted.values():
                cursor.execute(sql)
            cursor.execute(f"INSERT INTO {index}({index}) VALUES ('rebuild')")  # noqa: S608 - names HQ declares
            # A word taken out is scrubbed from the index as its row goes, never only marked.
            cursor.execute(f"INSERT INTO {index}({index}, rank) VALUES ('secure-delete', 1)")  # noqa: S608 - names HQ declares
            built.append(index)
    return built
