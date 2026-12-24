"""HQ's database engine: Django's SQLite backend, which can hold the write lock only while it writes.

SQLite has one write lock for the whole file, and Django takes it with
``BEGIN IMMEDIATE`` as ``atomic`` opens, so what a transaction reads and
derives before it writes holds every other writer back. A transaction begun
``optimistically`` is ``BEGIN DEFERRED`` instead: WAL gives it one snapshot
from its first read, and its first statement that writes asks for the lock.
SQLite grants it only while that snapshot is the newest, so everything it read
is what the lock now holds, as if it had held the lock from the start, and a
transaction that never writes decided on one consistent state. Inside a read
transaction SQLite never waits for the lock (sqlite.org/rescode.html#busy):
refused, what it decided may be stale, so it is ``Stale`` and can never
commit; ``database.serialized`` runs it again holding the lock from the start.

Every statement that takes the lock takes its turn first (``write_queue``).

The connection that takes the lock notes who it is beside the database file,
so a writer that gives up names what last took it in its error, which the
server error log keeps.
"""

import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, override

from django.db import DatabaseError, ProgrammingError
from django.db.backends.sqlite3 import base, operations, schema

from hq.platform.core.demo_mode import showing_demo
lazy from hq.platform.core import bound_operation, tracing

from . import write_queue

# A statement that starts with one of these takes no lock of its own: a read
# (``VACUUM INTO`` only reads the database it copies, sqlite.org/lang_vacuum.html),
# or the ``BEGIN`` that takes it.
UNLOCKED = ("SELECT", "PRAGMA", "EXPLAIN", "VALUES", "BEGIN", "VACUUM INTO")
# Statements that mark or end a transaction's part, which change no row.
MARKS = ("SAVEPOINT", "RELEASE", "ROLLBACK")
# What ``writes`` reads of a statement that opens with common table
# expressions: its quoted text and parenthesized parts, which it drops, and the
# verb of what remains, the statement they lead (sqlite.org/lang_with.html).
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NESTED = re.compile(r"\([^()]*\)")
_VERB = re.compile(r"\b(SELECT|VALUES|INSERT|REPLACE|UPDATE|DELETE)\b", re.IGNORECASE)
LOCKED = "database is locked"
# SQLite's answers to a read transaction's first write: another connection
# holds the lock (SQLITE_BUSY), or committed after this one's snapshot
# (SQLITE_BUSY_SNAPSHOT).
BUSY, BUSY_SNAPSHOT = 5, 517


def writes(sql: str) -> bool:
    """Whether a statement asks for the write lock: the one answer HQ gives of
    every statement it runs."""

    head = sql.lstrip()[:15].upper()
    # The one pragma HQ runs that writes: the statistics its ANALYZE stores.
    if head == "PRAGMA OPTIMIZE":
        return True
    if not head.startswith("WITH"):
        return not head.startswith(UNLOCKED + MARKS)
    flat = _QUOTED.sub("''", sql)
    while (fewer := _NESTED.sub(" ", flat)) != flat:
        flat = fewer
    verb = _VERB.search(flat)
    return verb is not None and verb[1].upper() not in UNLOCKED


# A schema change that leaves a view of its table naming what is gone.
_TAKES_AWAY = re.compile(r'(?:DROP TABLE|ALTER TABLE(?= "[^"]+" (?!ADD ))) ("[^"]+")', re.IGNORECASE)


class Stale(DatabaseError):
    """Another connection committed, or was writing, while this transaction read before its first write."""


class StandInsShown(ProgrammingError):
    """A write asked for while a demo shows stand-ins, which its words could be made of."""


class DatabaseOperations(operations.DatabaseOperations):
    compiler_module = "hq.platform.core.sqlite.compiler"


class DatabaseSchemaEditor(schema.DatabaseSchemaEditor):
    @override
    def add_field(self, model, field):
        # SQLite refuses ALTER TABLE ADD COLUMN of a STORED column on a table
        # with rows (sqlite.org/gencol.html), and Django takes that path for a
        # nullable field with no default. Remaking the table, as Django does for
        # every column ALTER TABLE cannot add, computes the column for each row.
        if field.generated and field.db_persist:
            self._remake_table(model, create_field=field)  # type: ignore[attr-defined]  # private, left out of django-stubs
        else:
            super().add_field(model, field)

    @override
    def execute(self, sql, params=()):
        # SQLite refuses to rename a table, or drop a column, while a view
        # names a table that is not there, as one being remade is not. So the
        # views of that table, and the triggers that read them, go first, and
        # are made again after the migrate (``search_index.in_place``).
        if not self.collect_sql and (taken := _TAKES_AWAY.match(str(sql))):
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT made.type, made.name FROM sqlite_master AS made JOIN sqlite_master AS view"
                    " ON view.type = 'view' AND instr(view.sql, %s) AND (made.name = view.name"
                    " OR made.type = 'trigger' AND instr(made.sql, view.name)) GROUP BY 1, 2 ORDER BY 1",
                    [taken[1]],
                )
                for kind, name in cursor.fetchall():
                    cursor.execute(f"DROP {kind} {self.quote_name(name)}")
        super().execute(sql, params)


class Cursor(base.SQLiteCursorWrapper):
    """Runs each statement through its connection, which knows what it locks."""

    wrapper: DatabaseWrapper

    @override
    def execute(self, query, params=None):
        return self.wrapper.running(super().execute, query, params)

    @override
    def executemany(self, query, param_list):
        return self.wrapper.running(super().executemany, query, param_list)


class DatabaseWrapper(base.DatabaseWrapper):
    SchemaEditorClass = DatabaseSchemaEditor
    ops_class = DatabaseOperations

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.next_optimistic = False
        # Inside a transaction begun optimistically that has not written yet.
        self.reading = False
        # Whether the transaction begun last went stale, kept once it ends, and its ``total_changes`` as it began.
        self.stale, self.began = False, 0
        # total_changes never runs backwards. Give even a savepoint rollback
        # a fresh identity so reads of discarded rows cannot be reused.
        self.read_epoch = object()

    @override
    def create_cursor(self, name=None):
        cursor = self.connection.cursor(factory=Cursor)
        cursor.wrapper = self
        return cursor

    @contextmanager
    def optimistically(self) -> Iterator[None]:
        """Begin the transaction ``atomic`` opens within the block optimistically."""

        self.next_optimistic = True
        try:
            yield
        finally:
            self.next_optimistic = False

    def _start_transaction_under_autocommit(self):
        self.stale, self.began = False, self.connection.total_changes
        if not self.next_optimistic:
            super()._start_transaction_under_autocommit()  # type: ignore[misc]  # private, which django-stubs leaves out
            _note_holder(self.settings_dict["NAME"])
            return
        self.next_optimistic = False
        self.cursor().execute("BEGIN DEFERRED")
        self.reading = True

    @property
    def holds_write_lock(self) -> bool:
        """Whether this connection holds the write lock until it commits."""

        return self.in_atomic_block and not self.reading

    def running(self, execute, query, *args):
        head = query.lstrip()[:9].upper()
        # Marks still run, so the blocks it is inside end as they began.
        if self.stale and self.in_atomic_block and not head.startswith(MARKS):
            raise Stale("This transaction read what another has since changed.")
        if showing_demo() and writes(query):
            raise StandInsShown("HQ stores only what is real: run this write in demo_mode.stored_values().")
        upgrades = self.reading and writes(query)
        # Outside a transaction, a ``BEGIN`` that is not deferred or a write.
        takes_lock = upgrades or (
            not self.connection.in_transaction and (head.startswith("BEGIN IMM") or writes(query))
        )
        try:
            with self._turn(waits=not upgrades) if takes_lock else nullcontext():
                ran = execute(query, *args)
        except sqlite3.OperationalError as exc:
            if upgrades and (
                exc.sqlite_errorcode == BUSY_SNAPSHOT or (exc.sqlite_errorcode == BUSY and self.busy_timeout)
            ):
                self.stale = True
                raise Stale("This transaction read what another has since changed.") from exc
            if str(exc) != LOCKED:
                raise
            raise sqlite3.OperationalError(f"{LOCKED}: {_holder(self.settings_dict['NAME'])}") from exc
        if head.startswith("ROLLBACK"):
            self.read_epoch = object()
        if upgrades:
            self.reading = False
            _note_holder(self.settings_dict["NAME"])
        return ran

    @contextmanager
    def _turn(self, *, waits: bool) -> Iterator[None]:
        """Run the block, which takes the write lock, once no writer that asked earlier still waits for it.

        The wait for a turn and SQLite's own for the lock share the one busy
        timeout. The kernel's, for the turn, has none: a ``BEGIN`` ahead asked
        earlier, so it ends sooner. Only a statement that writes for longer, or
        a stopped process, outlasts it, and the write is then refused. A read transaction's first write never waits, as in SQLite.
        """

        with write_queue.queued(self.settings_dict["NAME"]) as first:
            if first(False):
                yield
                return
            allowed = self.busy_timeout
            asked = time.monotonic()
            waits = waits and allowed > 0 and first(True)
            left = allowed - int((time.monotonic() - asked) * 1000)
            if left <= 0 or not waits:
                refused = sqlite3.OperationalError(LOCKED)
                refused.sqlite_errorcode = BUSY
                raise refused
            self.busy_timeout = left
            try:
                yield
            finally:
                self.busy_timeout = allowed

    @property
    def busy_timeout(self) -> int:
        """How long a write here waits for the lock, in milliseconds (``database.without_waiting`` makes it none)."""

        # The raw connection's own cursor, outside ``running``.
        (waits,) = self.connection.execute("PRAGMA busy_timeout").fetchone()
        return int(waits)

    @busy_timeout.setter
    def busy_timeout(self, waits: int) -> None:
        self.connection.execute(f"PRAGMA busy_timeout = {waits}")

    def _commit(self):
        if self.stale:
            # Even where the code it ran caught the error, it never commits.
            self._rollback()
            raise Stale("This transaction read what another has since changed.")
        self.reading = False
        return super()._commit()  # type: ignore[misc]  # private, which django-stubs leaves out

    def _rollback(self):
        self.read_epoch = object()
        self.reading = False
        return super()._rollback()  # type: ignore[misc]  # private, which django-stubs leaves out

    def _close(self):
        self.read_epoch = object()
        self.reading = False
        return super()._close()  # type: ignore[misc]  # private, which django-stubs leaves out


def _note_path(database: str) -> Path:
    return Path(f"{database}-writer")


def _note_holder(database: str) -> None:
    """Write who took the lock beside ``database``; only the holder writes, so writes never overlap."""

    if not write_queue.on_disk(database):
        return
    door = bound_operation.OPERATION.get()
    note = {
        "at": time.time(),
        "pid": os.getpid(),
        "operation": door.operation if door else "",
        "by": f"{door.interface}/{door.actor}" if door and door.actor else "",
        "request": tracing.trace_id(),
    }
    path = _note_path(database)
    staged = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        staged.write_text(json.dumps(note), encoding="utf-8")
        staged.replace(path)
    except OSError:
        # The note names a holder for an error; a write that fails costs only that.
        return


def _holder(database: str) -> str:
    """Who last took the write lock of ``database``, and how long ago, as a writer that gave up says it."""

    try:
        note = json.loads(_note_path(database).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return "no HQ connection has noted taking the write lock"
    held = max(time.time() - float(note.get("at") or 0), 0)
    parts = [f"last taken {held:.1f}s ago by {note.get('operation') or 'work outside any operation'}"]
    if note.get("by"):
        parts.append(f"for {note['by']}")
    if note.get("request") and note["request"] != tracing.NO_TRACE:
        parts.append(f"in request {note['request']}")
    parts.append(f"in process {note.get('pid')}")
    return " ".join(parts)
