"""Derived answers kept current for as long as the web application runs, the
pages open on HQ told once they are, the controller rung when a pass is due,
and scheduled work started as it comes due.

An answer stops standing when a table it reads is written or its moment comes,
and with a controller reporting on every event the next request would pay to
derive it again. So one thread asks again once the write commits
(docs/Architecture.md, Asked again when the change lands). A request that
comes meanwhile is served the answer this thread refreshes, unless the change
is its own (``derived_flight``).

The thread sleeps until a commit writes the database's write-ahead log, from
any connection in any process (``core.wal_watch``), the earliest answer's
moment comes, or a duty's does. It then learns that anything committed through
SQLite's ``PRAGMA data_version`` on a connection of its own
(sqlite.org/pragma.html#pragma_data_version), and which tables were written
from their revisions (``core.revisions``), which the database moves in the
writing transaction. A rolled-back write moves neither. A duty writes on that
same connection, which the pragma leaves out, so the revisions' sum is read
beside it.

A duty is work the same wake settles that is no derived answer, declared by
the module that owns it: whether a pass is due (``cadence.RINGS``), and the
work whose cadence has come round (``host_work.SCHEDULED``). A turn settles
each when a table it reads was written, when the moment it last named comes,
or when it is asked to (``Duty.ask``), so no request pays for it and an idle
HQ asks nothing, and settles it before it derives, so a ring never waits on
the answers.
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

from hq.platform.application import derivations, derived_flight, passes
from hq.platform.core import live, page_costs, revisions
from hq.platform.core.duties import Duty
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.wal_watch import Watch
lazy from hq.platform.core.models import Revision
lazy from hq.platform.core.unix_server import ANSWERING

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


def _version() -> tuple[int, int | None]:
    """What this thread's connection last saw committed by any other, and the
    revisions' sum, which its own commits move too, once every write in
    progress has ended.

    A commit's last write to the log, which wakes the thread, comes before
    the commit is visible: the writer syncs the log and only then publishes
    the commit in the log's index, which no file event reports. The write
    lock is held until then, so taking it and letting it go at once, writing
    nothing, waits for the writer that woke the thread.
    """

    with connection.cursor() as cursor:
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                f"SELECT data_version, (SELECT SUM(value) FROM {Revision._meta.db_table}) FROM pragma_data_version"  # noqa: S608 - a model's own table
            )
            version, written = cursor.fetchone()
        finally:
            cursor.execute("ROLLBACK")
    return version, written


class Keeper:
    """The one thread that asks again and settles its duties, and what it last saw."""

    def __init__(self) -> None:
        self.duties: tuple[Duty, ...] = ()
        self._stopping = threading.Event()
        self._started = threading.Event()
        self._thread: threading.Thread | None = None
        self._writes: Watch | None = None
        # Whether the thread visits each listed page once its first pass ends.
        self._visits = False
        # The revisions as the last pass read them; None before the first.
        self._seen: Mapping[str, int] | None = None
        # How long the next pass may wait for writes to settle.
        self.within = SETTLES_WITHIN

    def start(self, duties: tuple[Duty, ...] = (), *, visits: bool = False) -> None:
        """Start the thread, and return once it has read what it measures later
        writes from. It then settles ``duties``, once this process answers for HQ
        (``ANSWERING``), since what they ring or start asks HQ, and, with
        ``visits``, visits each listed page (``page_costs.visit_listed``),
        neither waited for."""

        self.duties = ()
        self._visits = visits
        self._stopping.clear()
        self._started.clear()
        self._writes = Watch(Path(connection.settings_dict["NAME"]))
        ANSWERING.then(lambda: self._take_up(duties))
        self._thread = threading.Thread(target=self._run, args=(self._writes,), name="hq-derive-ahead", daemon=True)
        derived_flight.kept_by(self._thread.is_alive, settles=SETTLES_LONGEST)
        self._thread.start()
        self._started.wait(STOPS_WITHIN)

    def _take_up(self, duties: tuple[Duty, ...]) -> None:
        if not self.running:
            return
        for duty in duties:
            # Settled as it starts, whatever an earlier keeper left it waiting for.
            duty.wakes, duty.at = self._asked, -math.inf
        self.duties = duties
        if self._thread is not None:
            self.wake()

    def stop(self) -> None:
        derived_flight.kept_by(None)
        self._stopping.set()
        writes, self._writes = self._writes, None
        for duty in self.duties:
            duty.wakes = None
        if writes is not None:
            writes.ring()
        if self._thread is not None:
            self._thread.join(STOPS_WITHIN)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._writes is not None

    def _asked(self) -> None:
        """A duty was asked: end the wait, the thread's or its pass's for requests."""

        self.wake()
        derived_flight.stop_giving_way()

    def wake(self) -> None:
        """End the thread's wait, if it runs."""

        if (writes := self._writes) is not None:
            writes.ring()

    def turn(self) -> set[str]:
        """One pass: the tables written since the last, each duty settled,
        every question that reads one asked again (every one on the first
        pass, or when an answer's moment has come), and only then the pages
        told. The tables written.

        Duties come first, and a duty asked or come due meanwhile is settled
        between two questions, so a ring never waits on deriving, which grows
        with the estate."""

        found = revisions.read()
        # A write from here on is one a later pass finds, so requests may come.
        self._started.set()
        if found is None:
            return set()
        was, now = self._seen, dict(found.counts)
        changed = (
            {table for table in was.keys() | now.keys() if was.get(table) != now.get(table)}
            if was is not None
            else set()
        )
        self._settle_duties(changed)
        try:
            derivations.derive_ahead(lambda: self._settle_duties(set()), written=changed if was is not None else None)
            # Every remembered question now stands at what this pass read,
            # which the next, or this one tried again, measures from.
            self._seen = now
            derived_flight.settled(found.total)
        finally:
            live.HUB.told(changed)
        return changed

    def _between(self) -> bool:
        """Between two first visits: settle what was asked; whether to go on."""

        self._settle_duties(set())
        return not self._stopping.is_set()

    def _settle_duties(self, changed: set[str]) -> None:
        for duty in self.duties:
            duty.settle(changed)

    def _run(self, writes: Watch) -> None:
        version: tuple[int, int | None] | None = None
        due = -math.inf
        # The watch is open before the first read, so a commit after any read
        # ends the wait that follows it.
        with writes, connections_of_its_own():
            while not self._stopping.is_set():
                try:
                    now = _version()
                    if now != version or monotonic() >= self._next(due) or any(duty.asked for duty in self.duties):
                        # The first pass reads what every later one is measured from.
                        if version is not None and now != version:
                            derived_flight.moved_on()
                            self._settle(writes)
                            now = _version()
                        with passes.PASSES.counted():
                            self.turn()
                        self.interrupted(written=_version() != now)
                        version, due = now, self._due()
                except Exception:  # the next pass tries again
                    logger.exception("ahead.pass_failed")
                    due = monotonic() + RESTS
                if self._visits:
                    self._visits = False
                    try:
                        page_costs.visit_listed(self._between)
                    except Exception:  # what it would have stored, a reader derives
                        logger.exception("ahead.first_visits_failed")
                if not self._stopping.is_set():
                    wakes = self._next(due)
                    writes.wait(None if wakes == math.inf else max(0.0, wakes - monotonic()))

    def _next(self, due: float) -> float:
        """The earliest of ``due`` and each duty's moment."""

        return min((due, *(duty.at for duty in self.duties)))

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
def keeping(duties: tuple[Duty, ...] = (), *, visits: bool = False) -> Iterator[None]:
    """Keep derived answers current, tell the pages open on HQ what changed,
    and settle ``duties``, until the block ends; with ``visits``, visit each
    listed page once the first pass ends."""

    KEEPER.start(duties, visits=visits)
    try:
        yield
    finally:
        KEEPER.stop()
