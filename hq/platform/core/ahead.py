"""Derived answers kept current for as long as the web application runs, and
the pages open on HQ told once they are.

An answer stops standing when a table it reads is written or its moment comes,
and with a controller reporting every few minutes the next request would pay to
derive it again. So one thread asks again once the write commits
(docs/Architecture.md, Asked again when the change lands). Nothing here decides
what is true: a request that comes first derives for itself.

The thread sleeps until a commit writes the database's write-ahead log, from
any connection in any process (``core.wal_watch``), or the earliest answer's
moment comes. It then learns that anything committed through SQLite's
``PRAGMA data_version`` on a connection of its own
(sqlite.org/pragma.html#pragma_data_version), and which tables were written
from their revisions (``core.revisions``), which the database moves in the
writing transaction. A rolled-back write moves neither.
"""

import logging
import math
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

from django.db import connection
from django.utils import timezone

from hq.platform.application import derivations
from hq.platform.core import doorbell, live, revisions
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.wal_watch import Watch

logger = logging.getLogger("severino.ahead")

# A pass started by an answer's moment, or tried again after one failed, is
# no closer than this to the last one, in seconds, so an answer that cannot be
# kept is not derived in a loop.
RESTS = 1.0
# Writes that land together are one change: a pass starts once none has landed
# for this long, in seconds, and no later than ``SETTLES_WITHIN`` after the first.
SETTLES = 0.05
SETTLES_WITHIN = 0.5
# The longest that wait grows to while writes keep landing during passes.
SETTLES_LONGEST = 5.0
# How long stopping waits for a pass in flight, in seconds.
STOPS_WITHIN = 5.0


def _version() -> int:
    """What this thread's connection last saw committed by any other, once
    every write in progress has ended.

    A commit's last write to the log, which wakes the thread, comes before
    the commit is visible: the writer syncs the log and only then publishes
    the commit in the log's index, which no file event reports. The write
    lock is held until then, so taking it and letting it go at once, writing
    nothing, waits for the writer that woke the thread.
    """

    with connection.cursor() as cursor:
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("PRAGMA data_version")
            (version,) = cursor.fetchone()
        finally:
            cursor.execute("ROLLBACK")
    return int(version)


class Keeper:
    """The one thread that asks again, and what it last saw."""

    def __init__(self) -> None:
        self._stopping = threading.Event()
        self._started = threading.Event()
        self._thread: threading.Thread | None = None
        self._writes: Watch | None = None
        # The revisions as the last pass read them; None before the first.
        self._seen: Mapping[str, int] | None = None
        # How long the next pass may wait for writes to settle.
        self.within = SETTLES_WITHIN

    def start(self) -> None:
        """Start the thread, once it has read what it measures later writes from."""

        self._stopping.clear()
        self._started.clear()
        self._writes = Watch(Path(connection.settings_dict["NAME"]))
        self._thread = threading.Thread(target=self._run, args=(self._writes,), name="hq-derive-ahead", daemon=True)
        self._thread.start()
        self._started.wait(STOPS_WITHIN)

    def stop(self) -> None:
        self._stopping.set()
        if self._writes is not None:
            self._writes.ring()
            self._writes = None
        if self._thread is not None:
            self._thread.join(STOPS_WITHIN)
            self._thread = None

    def turn(self, *, due: bool = False) -> set[str]:
        """One pass: the tables written since the last, every question that
        reads one asked again (every one, when an answer's moment is ``due``),
        and only then the pages and the doorbell told. The tables written."""

        found = revisions.read()
        if found is None:
            return set()
        was, self._seen = self._seen, dict(found.counts)
        changed = (
            {table for table in was.keys() | self._seen.keys() if was.get(table) != self._seen.get(table)}
            if was is not None
            else set()
        )
        try:
            if due or any(map(derivations.asked_of, changed)):
                derivations.derive_ahead()
        finally:
            live.HUB.told(changed)
            doorbell.heard(changed)
        return changed

    def _run(self, writes: Watch) -> None:
        version: int | None = None
        due = -math.inf
        # The watch is open before the first read, so a commit after any read
        # ends the wait that follows it.
        with writes, connections_of_its_own():
            while not self._stopping.is_set():
                try:
                    now = _version()
                    if now != version or monotonic() >= due:
                        # The first pass reads what every later one is measured from.
                        if version is not None and now != version:
                            self._settle(writes)
                            now = _version()
                        self.turn(due=monotonic() >= due)
                        self.interrupted(written=_version() != now)
                        version, due = now, self._due()
                except Exception:  # the next pass tries again
                    logger.exception("ahead.pass_failed")
                    due = monotonic() + RESTS
                self._started.set()
                writes.wait(None if due == math.inf else max(0.0, due - monotonic()))

    def interrupted(self, *, written: bool) -> None:
        """A pass ended, with or without writes landing while it derived.

        While writes keep landing (an import) what a pass derives is unsettled
        before it is read, so each such pass doubles the wait for them to settle,
        up to ``SETTLES_LONGEST``; the first pass nothing interrupts restores it.
        """

        self.within = min(self.within * 2, SETTLES_LONGEST) if written else SETTLES_WITHIN

    def _settle(self, writes: Watch) -> None:
        """Wait until no write has landed for ``SETTLES``, or for ``within``."""

        latest = monotonic() + self.within
        while (left := latest - monotonic()) > 0 and writes.wait(min(SETTLES, left)):
            pass

    def _due(self) -> float:
        """When, on the monotonic clock, the earliest remembered answer stops standing."""

        pause = self._pause()
        return math.inf if pause is None else monotonic() + pause

    @staticmethod
    def _pause() -> float | None:
        """Seconds until the earliest remembered answer stops standing."""

        due = derivations.next_due()
        if due is None:
            return None
        return max(RESTS, (due - timezone.now()).total_seconds())


KEEPER = Keeper()


@contextmanager
def keeping() -> Iterator[None]:
    """Keep derived answers current, and tell the pages open on HQ what
    changed, until the block ends."""

    KEEPER.start()
    try:
        yield
    finally:
        KEEPER.stop()
