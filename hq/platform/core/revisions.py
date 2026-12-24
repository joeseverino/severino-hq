"""A revision per table, moved by the database on every write.

A derived fact is computed once per change, so a table's count must move in the
same transaction as its rows. SQLite triggers move it inside the writing
statement, on every write path, which neither a signal (it sees only ``save()``)
nor a count written from Python after autocommit does (docs/Architecture.md,
Derived once per change).
"""

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from django.apps import apps
from django.conf import settings
from django.core.cache.backends.db import DatabaseCache
from django.db import DatabaseError, connection as default_connection, connections
lazy from django.core.management import call_command

from . import append_only
lazy from .models import Revision

logger = logging.getLogger("severino.revisions")

TRIGGER_PREFIX = "hq_revision_"
EVENTS = ("insert", "update", "delete")
# The cache holding derived facts, keyed by the revisions they were derived at.
CACHE_ALIAS = "derived"


class DerivedDatabaseCache(DatabaseCache):
    """Django's database cache, which deletes only what has expired.

    An answer stands until a write it reads moves it or its own moment
    passes, so nothing else may delete it. Before a store into a table holding
    more than ``MAX_ENTRIES`` rows, Django culls it: it deletes what has
    expired, then, while more remain, every key below the one
    ``CULL_FREQUENCY`` of the way through them, standing or not
    (``DatabaseCache._base_set`` and ``_cull``). Here every store culls, the
    empty table's included, so each costs the same statements, and the cull is
    handed no more rows than it keeps, so it stops after the first step. The
    table is then bounded by the cache's ``TIMEOUT``: one entry per derivation
    and variant asked within it, whichever code stored it.
    """

    def __init__(self, table, params):
        super().__init__(table, params)
        self._max_entries = -1

    def _cull(self, db, cursor, now, num):
        super()._cull(db, cursor, now, self._max_entries)  # type: ignore[misc]  # private, which django-stubs leaves out


def _trigger(table: str, event: str) -> str:
    return f"{TRIGGER_PREFIX}{table}_{event}"


def _uncounted() -> set[str]:
    """Tables whose writes are the bookkeeping itself."""

    tables = {Revision._meta.db_table}
    for config in settings.CACHES.values():
        if config.get("BACKEND", "").endswith("DatabaseCache"):
            tables.add(config["LOCATION"])
    return tables


def counted_tables(connection=default_connection) -> list[str]:
    """Every model table in the database, host and extension alike."""

    present = set(connection.introspection.table_names())
    declared = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    }
    return sorted((declared & present) - _uncounted())


def install(connection=default_connection) -> list[str]:
    """Put the triggers on every counted table, and the audit log's guard
    (``append_only``); return the tables counted.

    A table found without its triggers has been written to uncounted, as one
    SQLite made again is while a release migrates it, so its revision moves.
    A table no model owns any longer (a deleted model's, an uninstalled
    extension's) loses its triggers and its revision with them, so only a
    counted table has a revision to read."""

    if connection.vendor != "sqlite":
        return []
    quote = connection.ops.quote_name
    revision = quote(Revision._meta.db_table)
    tables = counted_tables(connection)
    wanted = {_trigger(table, event) for table in tables for event in EVENTS}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name GLOB %s",
            [f"{TRIGGER_PREFIX}*"],
        )
        found = {name for (name,) in cursor.fetchall()}
        for name in found - wanted:
            cursor.execute(f"DROP TRIGGER {quote(name)}")
        cursor.execute(
            f"DELETE FROM {revision} WHERE name NOT IN (SELECT value FROM json_each(%s))",  # noqa: S608 - a model's own table, quoted
            [json.dumps(tables)],
        )
        for table in tables:
            # The table name is a model's own, quoted as an identifier and
            # as a literal; nothing a request supplies reaches this SQL, and
            # SQLite takes no parameter in a trigger's body.
            counts = f"INSERT INTO {revision} (name, value) VALUES ('{table}', 1) ON CONFLICT (name) DO UPDATE SET value = value + 1"  # noqa: S608 - see above
            made = [event for event in EVENTS if _trigger(table, event) not in found]
            for event in made:
                cursor.execute(
                    f"CREATE TRIGGER {quote(_trigger(table, event))} AFTER {event.upper()} ON {quote(table)} "
                    f"BEGIN {counts}; END"
                )
            if made:
                cursor.execute(counts)
    append_only.install(connection)
    return tables


@dataclass(frozen=True, slots=True)
class Revisions:
    """Every table's revision as one statement saw them, and which are kept."""

    counts: Mapping[str, int]
    triggers: frozenset[str]

    @property
    def total(self) -> int:
        """Every revision summed: each counted write moves it up, so it orders
        the snapshots it is read from."""

        return sum(self.counts.values())

    def of(self, tables: Iterable[str]) -> tuple[int, ...] | None:
        """Each table's revision, in the order asked; None when one is not kept."""

        found = []
        for table in tables:
            if any(_trigger(table, event) not in self.triggers for event in EVENTS):
                logger.error("Table %s has no revision triggers; deriving instead.", table)
                return None
            found.append(int(self.counts.get(table, 0)))
        return tuple(found)


def read(connection=default_connection) -> Revisions | None:
    """The revisions as they stand; None when they cannot be read.

    One statement reads the counts and the triggers that keep them, so the
    answer and the proof it can be trusted come from the same snapshot.
    """

    if connection.vendor != "sqlite":
        return None
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT name, value FROM {connection.ops.quote_name(Revision._meta.db_table)} "  # noqa: S608 - a model's own table, quoted
                "UNION ALL "
                "SELECT name, -1 FROM sqlite_master WHERE type = 'trigger' AND name GLOB %s",
                [f"{TRIGGER_PREFIX}*"],
            )
            rows = cursor.fetchall()
    except DatabaseError:
        logger.exception("The table revisions could not be read; deriving instead.")
        return None
    return Revisions(
        {name: value for name, value in rows if value >= 0},
        frozenset(name for name, value in rows if value < 0),
    )


def after_migrate(using="default", **kwargs) -> None:
    """Create the cache table and count every table, once per migrate, after
    the last app. A value older code stored is never read: the cache's key
    carries the code's identity (``code_identity``)."""

    call_command("createcachetable", database=using, verbosity=0)
    install(connections[using])
