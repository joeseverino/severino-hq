"""Upkeep the database asks of the application that holds it."""

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import batched
from typing import Any

from django.db import DEFAULT_DB_ALIAS, connections, transaction
lazy from django.db.models import Model, QuerySet
lazy from django.db.models.expressions import RawSQL

from .sqlite import base as sqlite

# Every table is checked, not only those this connection queried: the runs
# that call this (a migration, the nightly prune) touch few tables themselves.
# SQLite re-analyzes a table only when it has no statistics or its size moved
# tenfold, and the 0x10 bit, which a mask given in full must name, bounds each
# ANALYZE with a temporary analysis limit (sqlite.org/pragma.html#pragma_optimize),
# so a boot's run never reads a table whole.
OPTIMIZE = "PRAGMA optimize=0x10012"

# Rows a job changes in one transaction, since a person's write waits for the
# one in progress. Small because the statement itself is the cost: SQLite
# scrubs a searched row's old words from every full-text segment holding them.
ROWS = 25


def optimize(using: str = DEFAULT_DB_ALIAS) -> None:
    """Let SQLite refresh the statistics its query planner reads.

    After a schema change and once a day, as SQLite recommends for a database
    whose connections come and go. Never on a request: it can take the write
    lock.
    """

    connection = connections[using]
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute(OPTIMIZE)


def serialized[T](work: Callable[[], T], using: str = DEFAULT_DB_ALIAS) -> T:
    """Run ``work`` in one transaction that holds the write lock only from its first write.

    For work that reads and derives before it writes, as a capability does: it
    holds no other writer back while it reads, and reads one snapshot, so what
    it decides without writing is consistent too. Where another writer
    committed after its snapshot, or holds the lock, at its first write
    (``sqlite.Stale``), what it decided may be stale, so it runs again holding
    the lock from the start, whether or not the code it ran caught the error.
    That second run holds every writer back for all of ``work``, so work
    nobody waits on changes at most ``ROWS`` rows and is handed what is slow
    to derive, never derives it.
    Inside a transaction already open it is part of that one.
    """

    connection = connections[using]
    if isinstance(connection, sqlite.DatabaseWrapper) and not connection.in_atomic_block:
        try:
            with connection.optimistically(), transaction.atomic(using=using):
                answer = work()
        except Exception:
            if not connection.stale:
                raise
        if not connection.stale:
            return answer
    with transaction.atomic(using=using):
        return work()


def newest(model: type[Model], *kind: str, where: str = "TRUE") -> RawSQL:
    """The key of the newest row of each ``kind``, the fields that name one, of
    those that meet ``where``: one seek a kind, given an index on ``kind`` and
    ``created_at``, so it costs the same however many rows have accrued."""

    meta = model._meta
    columns = [f"{field.column}" for field in meta.concrete_fields if field.name in kind]
    alike = " AND ".join(f"each.{column} IS kinds.{column}" for column in columns)
    return RawSQL(  # noqa: S611 - built from a model's own names
        f"SELECT (SELECT each.{meta.pk.column} FROM {meta.db_table} AS each WHERE {alike} AND {where} "  # noqa: S608 - a model's own names
        f"ORDER BY each.created_at DESC LIMIT 1) FROM (SELECT DISTINCT {', '.join(columns)} FROM {meta.db_table}) AS kinds",
        (),
    )


def delete_by_rows(rows: QuerySet[Any]) -> Counter[str]:
    """Delete ``rows``, ``ROWS`` to a transaction; how many of each model went, by its label."""

    gone: Counter[str] = Counter()
    for chunk in batched(list(rows.values_list("pk", flat=True)), ROWS, strict=False):
        gone.update(rows.model._default_manager.filter(pk__in=chunk).delete()[1])
    return gone


def read_version(using: str = DEFAULT_DB_ALIAS) -> tuple[object, int] | None:
    """This connection's writes and rollbacks, without opening a connection to ask."""

    connection = connections[using]
    if not isinstance(connection, sqlite.DatabaseWrapper):
        return None
    return connection.read_epoch, connection.connection.total_changes if connection.connection is not None else 0


def changed(using: str = DEFAULT_DB_ALIAS) -> bool:
    """Whether this thread's connection has changed a row in the transaction it is in."""

    db = connections[using]
    return isinstance(db, sqlite.DatabaseWrapper) and db.in_atomic_block and db.connection.total_changes != db.began


def holds_write_lock(using: str = DEFAULT_DB_ALIAS) -> bool:
    """Whether this thread's connection holds the write lock until it commits
    (``sqlite.DatabaseWrapper``: from its first write, begun optimistically)."""

    connection = connections[using]
    return connection.holds_write_lock if isinstance(connection, sqlite.DatabaseWrapper) else connection.in_atomic_block


def reads_before_writing(using: str = DEFAULT_DB_ALIAS) -> bool:
    """Whether this thread's connection is in a transaction ``serialized``
    began, which has not written yet and so holds no writer back."""

    connection = connections[using]
    return isinstance(connection, sqlite.DatabaseWrapper) and connection.in_atomic_block and connection.reading


@contextmanager
def without_waiting(using: str = DEFAULT_DB_ALIAS) -> Iterator[None]:
    """Within the block, take the write lock only if it is free and no writer waits for it.

    For a write worth making and not worth waiting for: a request storing an
    answer it derived. A write that would wait for another writer (an import,
    the controller landing a report) fails at once instead of holding the page
    for as long as that writer takes. A connection that already holds the lock
    keeps it, so nothing changes.
    """

    connection = connections[using]
    if not isinstance(connection, sqlite.DatabaseWrapper) or holds_write_lock(using):
        yield
        return
    connection.ensure_connection()
    waits, connection.busy_timeout = connection.busy_timeout, 0
    try:
        yield
    finally:
        connection.busy_timeout = waits
