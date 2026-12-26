"""When HQ next reads each thing, and every move of that moment.

One stored row per subject says when it is next read (``ReadingDue``), so what
is due is one query and when the next comes due another. A row is moved by a
read that takes it, by how that read ended, and by an ask, each here and
nowhere else. ``freshness`` judges a reading's age without it, which is what
notices a row that never comes due.

A kind the controller sweeps is read often while somebody uses HQ and rarely
while nobody does. Its row holds both moments, and the query picks which one
counts (``Reach``), so somebody arriving writes nothing.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import connection
from django.db.models import Case, DateTimeField, Exists, F, Min, Q, Value, When
from django.utils import timezone

from hq.domains.control_plane.reading_due import ReadingDue

from .answer_clock import reached

# How long a take holds a row. A read that ends says when the next is; one that
# died says nothing, and its row comes due again once this has passed.
LEASE = timedelta(minutes=5)

# A read that failed is tried again by its clock no sooner than the first of
# these, and by its clock or an event no later than the second: GitHub's
# allowance is by the hour, so an hour lets a read it refused succeed.
RETRY_SOONEST = timedelta(minutes=5)
RETRY_LATEST = timedelta(hours=1)

# The row of a kind itself: when the subjects it has are next listed.
_LIST = ""


@dataclass(frozen=True, slots=True)
class Clock:
    """How often a row is read: ``every`` so long whoever is watching, and
    ``soon`` while the condition of its second moment holds."""

    every: timedelta
    soon: timedelta | None = None


@dataclass(frozen=True, slots=True)
class Taken:
    """What one run, begun at ``at``, took of ``kind``, read ``every`` so
    often: the subjects to read, and whether their list was due to be checked."""

    kind: str
    every: timedelta
    at: datetime
    subjects: tuple[str, ...]
    listing: bool


@dataclass(frozen=True, slots=True)
class Row:
    """One row as it stands."""

    kind: str
    subject: str
    tried_at: datetime | None
    asked_at: datetime | None
    # The creation context of its latest ask, which its answer continues.
    traceparent: str
    due_at: datetime | None
    # Whether a person waits on that ask.
    awaited: bool

    def owes(self, since: datetime) -> bool:
        """Whether a read of it asked for at ``since`` is still to come or under way."""

        return self.tried_at is None or self.tried_at < since or bool(self.asked_at and self.asked_at <= self.tried_at)

    def waits(self) -> bool:
        """Whether a pass has its ask to answer: an event's of what keeps failing is none before its next try."""

        if self.tried_at is None or (self.asked_at and self.tried_at >= self.asked_at):
            return True
        return self.due_at is not None and reached(self.due_at)


@dataclass(frozen=True, slots=True)
class Reach:
    """The kinds one pass reads, and whose second moment counts now."""

    kinds: frozenset[str]
    # Of a kind's own row, then of its subjects'.
    soon: frozenset[str] = frozenset()
    soon_subjects: frozenset[str] = frozenset()
    # The kinds whose own row joins a pass that runs anyway once it is within
    # ``slack`` of due, so what is read together stays together.
    joining: frozenset[str] = frozenset()
    slack: timedelta = timedelta(0)

    @property
    def _counted(self) -> Q:
        return Q(kind__in=self.soon, subject=_LIST) | Q(kind__in=self.soon_subjects) & ~Q(subject=_LIST)

    def _by(self, at: datetime) -> Q:
        return Q(kind__in=self.kinds) & (Q(due_at__lte=at) | self._counted & Q(soon_at__lte=at))

    def due(self, now: datetime) -> Q:
        """The rows a pass that begins ``now`` takes: every one due, and each
        that joins, with one of the joining kinds that its interval made due. A
        read somebody asked for, or one tried again, brings none with it."""

        clocked = ReadingDue.objects.filter(own(self.joining) & self._by(now), asked_at=None, failing_since=None)
        return self._by(now) | own(self.joining) & self._by(now + self.slack) & Q(Exists(clocked))

    def clocked(self, now: datetime) -> Q:
        """Each row due ``now`` by its interval, whether or not it was asked for besides."""

        first = Q(asked_at=None) | Q(due_at__lt=F("asked_at")) | self._counted & Q(soon_at__lte=now)
        return self._by(now) & first

    def next(self) -> datetime | None:
        """When the first of its rows is next due, in the past while one is owed."""

        found = ReadingDue.objects.filter(kind__in=self.kinds).aggregate(
            due=Min("due_at"), soon=Min("soon_at", filter=self._counted)
        )
        return min((at for at in found.values() if at is not None), default=None)


def own(kinds: Iterable[str]) -> Q:
    """The row of each of ``kinds`` itself."""

    return Q(kind__in=tuple(kinds), subject=_LIST)


def of(kind: str, subjects: Iterable[str]) -> Q:
    """The rows of ``subjects`` of ``kind``."""

    return Q(kind=kind, subject__in=tuple(subjects))


def taken_by(began: datetime) -> Q:
    """The rows the run or pass that ``began`` then took."""

    return Q(tried_at=began)


def declare(kinds: Mapping[str, Clock], subjects: Mapping[str, Clock] | None = None) -> None:
    """The rows as this release declares its kinds, each read on its clock and
    each subject on its kind's, or the one ``subjects`` gives it: one for each
    kind, none for a kind it no longer reads, and none due later than its
    interval from now, which a release may have shortened. A kind only
    ``subjects`` names has no row of its own, since nothing lists what it has."""

    now = timezone.now()
    all_of = {**kinds, **(subjects or {})}
    ReadingDue.objects.exclude(kind__in=all_of).delete()
    for rows, clocks in ((Q(subject=_LIST), kinds), (~Q(subject=_LIST), all_of)):
        for clock in set(clocks.values()):
            each = ReadingDue.objects.filter(rows, kind__in=[kind for kind, on in clocks.items() if on == clock])
            each.filter(due_at__gt=now + clock.every).update(due_at=now + clock.every)
            if clock.soon is not None:
                each.filter(soon_at__gt=now + clock.soon).update(soon_at=now + clock.soon)
    _add(kinds, (_LIST,))


def sync(kind: str, subjects: Iterable[str]) -> set[str]:
    """The rows of ``kind`` as ``subjects`` lists them: one that is new is due
    at once, and one that left goes. The new ones."""

    rows = ReadingDue.objects.filter(kind=kind).exclude(subject=_LIST)
    held, listed = set(rows.values_list("subject", flat=True)), set(subjects)
    if gone := held - listed:
        rows.filter(subject__in=gone).delete()
    _add((kind,), listed - held)
    return listed - held


def _add(kinds: Iterable[str], subjects: Iterable[str]) -> None:
    now = timezone.now()
    ReadingDue.objects.bulk_create(
        [ReadingDue(kind=kind, subject=subject, due_at=now) for kind in kinds for subject in subjects],
        ignore_conflicts=True,
    )


def take(kind: str, every: timedelta, limit: int, began: datetime) -> Taken:
    """Take what of ``kind`` is due now, at most ``limit`` subjects, the
    longest due first, for the run that ``began`` then: what one run reads
    comes due together again. One statement, so no two runs take the same row."""

    now = timezone.now()
    table = ReadingDue._meta.db_table
    tried, at, until = (connection.ops.adapt_datetimefield_value(each) for each in (began, now, now + LEASE))
    with connection.cursor() as cursor:
        cursor.execute(
            f"UPDATE {table} SET tried_at = %s, due_at = %s WHERE kind = %s AND due_at <= %s AND (subject = %s"  # noqa: S608 - a model's own table
            f" OR id IN (SELECT id FROM {table} WHERE kind = %s AND due_at <= %s AND subject <> %s"
            " ORDER BY due_at, tried_at, id LIMIT %s)) RETURNING subject",
            (tried, until, kind, at, _LIST, kind, at, _LIST, limit),
        )
        taken = {subject for (subject,) in cursor.fetchall()}
    return Taken(kind, every, began, tuple(sorted(taken - {_LIST})), _LIST in taken)


def take_pass(reach: Reach, began: datetime) -> tuple[Row, ...]:
    """Take what of ``reach`` is due for the pass that ``began`` then. One
    statement, so no two passes take the same row."""

    taken = ReadingDue.objects.filter(reach.due(began))
    if not taken.update(tried_at=began, due_at=began + LEASE, soon_at=began + LEASE):
        return ()
    return _rows(taken_by(began))


def stored(taken: Taken, subjects: Iterable[str], for_good: Iterable[str] = ()) -> None:
    """``subjects`` were read and what they answered is stored, so each is due
    its kind's interval after the run began, the list of them with it.
    Nothing reads one ``for_good`` again unless it is asked for."""

    mine = taken_by(taken.at)
    settle(of(taken.kind, (_LIST, *subjects)) & mine, taken.at, taken.at + taken.every)
    settle(of(taken.kind, for_good) & mine, taken.at, None)


def refused(taken: Taken, named: Mapping[str, datetime | None]) -> None:
    """Each of ``named`` could not be read (``failed``), with the moment its service named, if any."""

    for at in set(named.values()):
        rows = of(taken.kind, (subject for subject, each in named.items() if each == at)) & taken_by(taken.at)
        failed(rows, taken.at, Clock(taken.every), at)


def waited(
    tried_at: datetime,
    since: datetime,
    soonest: timedelta = timedelta(0),
    latest: timedelta = RETRY_LATEST,
) -> datetime:
    """When what has failed ``since`` then, last ``tried_at``, is worth
    another try: once it has waited as long as it had been failing. Each wait
    is as long as all before it, so they double with nothing to count."""

    return tried_at + max(min(tried_at - since, latest), soonest)


def failed(
    rows: Q, began: datetime, clock: Clock, named: datetime | None = None, soonest: timedelta = RETRY_SOONEST
) -> None:
    """The read of ``rows`` that ``began`` then failed. Each is due once it
    has waited (``waited``), ``soonest`` at least, or at the moment its service
    ``named`` where that is later, and no later than its interval. One a
    person asked for since stays due as they asked, and an event's waits on."""

    ends: dict[tuple[datetime, datetime, datetime | None], list[int]] = {}
    mine = ReadingDue.objects.filter(rows, Q(tried_at=None) | Q(tried_at__lte=began))
    for pk, first, asked_at, due_at in mine.values_list("pk", "failing_since", "asked_at", "due_at"):
        since = first or began
        again = waited(began, since, soonest)
        again = min(max(again, named or again), began + clock.every)
        if asked_at is None or asked_at <= began:
            asked_at = None
        elif due_at is None or due_at <= asked_at:
            again = asked_at
        else:
            again = min(again, max(asked_at, waited(began, since)))
        ends.setdefault((since, again, asked_at), []).append(pk)
    for (since, again, asked_at), pks in ends.items():
        ReadingDue.objects.filter(pk__in=pks).update(
            tried_at=began, failing_since=since, due_at=again, soon_at=again if clock.soon else None, asked_at=asked_at
        )


def settle(rows: Q, began: datetime, due_at: datetime | None, soon_at: datetime | None = None) -> None:
    """The read of ``rows`` that ``began`` then ended well. One asked for since stays
    due as the ask left it, and one a later read has taken is that read's."""

    since = When(asked_at__gt=began, then=F("asked_at"))

    def unless_asked(at: datetime | None) -> Case:
        return Case(since, default=Value(at, DateTimeField()))

    ReadingDue.objects.filter(rows, Q(tried_at=None) | Q(tried_at__lte=began)).update(
        tried_at=began,
        failing_since=None,
        due_at=unless_asked(due_at),
        soon_at=unless_asked(soon_at),
        asked_at=unless_asked(None),
    )


def leave(rows: Q, began: datetime) -> None:
    """The read that ``began`` then left ``rows`` unread, refused by nobody:
    each is due once a take that died would be, an ask of it still owed."""

    at = began + LEASE
    ReadingDue.objects.filter(rows, Q(tried_at=None) | Q(tried_at__lte=began)).update(
        due_at=Case(When(due_at__lt=at, then=F("due_at")), default=Value(at)),
    )


def give_back(rows: Q, began: datetime) -> None:
    """The pass that ``began`` then took ``rows`` and has their read wait:
    each is due once its lease ends, its ask as it stood."""

    ReadingDue.objects.filter(rows & taken_by(began)).update(tried_at=None)


def ask(kind: str, subjects: Iterable[str], at: datetime, chain: str = "", *, told: bool = False) -> int:
    """Have each of ``subjects`` read by a run that begins at ``at`` or later; how many it has."""

    return ask_rows(of(kind, subjects), at, chain, told=told)


def ask_rows(rows: Q, at: datetime, chain: str = "", *, awaited: bool = False, told: bool = False) -> int:
    """Have each of ``rows`` read by a run that begins at ``at`` or later, which
    continues the ``chain`` it was asked in; how many there are. An event that
    ``told`` of a change says nothing of whether what fails answers again, so
    one that has failed waits first (``waited``)."""

    waits: dict[datetime, list[int]] = {}
    if told:
        failing = ReadingDue.objects.filter(rows, failing_since__isnull=False, tried_at__isnull=False)
        for pk, tried_at, since in failing.values_list("pk", "tried_at", "failing_since"):
            if tried_at and since and (due_at := waited(tried_at, since)) > at:
                waits.setdefault(due_at, []).append(pk)
    asks = [(Q(pk__in=pks), due_at) for due_at, pks in waits.items()]
    if waits:
        rows &= ~Q(pk__in=[pk for pks in waits.values() for pk in pks])
    return sum(
        ReadingDue.objects.filter(each).update(
            asked_at=at,
            due_at=Case(When(due_at__lt=due_at, then=F("due_at")), default=Value(due_at)),
            traceparent=chain,
            awaited=awaited,
        )
        for each, due_at in ((rows, at), *asks)
    )


def owe(rows: Q, at: datetime) -> None:
    """Have each of ``rows`` read by a run that begins at ``at``, which may be
    to come, or later, once: one read since, or asked for since, is left as it is."""

    unread = Q(tried_at=None) | Q(tried_at__lt=at)
    ask_rows(rows & unread & (Q(asked_at=None) | Q(asked_at__lt=at)), at)


def ask_once(kind: str, subject: str, at: datetime, chain: str = "", *, awaited: bool = False) -> None:
    """Have ``subject`` of ``kind``, which nothing lists, read by a run that
    begins at ``at`` or later: its row is made by the ask, and goes with it
    where nothing but an ask has it read (``answered``)."""

    _add((kind,), (subject,))
    ask_rows(of(kind, (subject,)), at, chain, awaited=awaited)


def answered(kind: str, at: datetime) -> None:
    """A read of ``kind`` made ``at`` answered every ask of one subject of it made before that no pass gave back."""

    ReadingDue.objects.filter(~Q(subject=_LIST), kind=kind, asked_at__lt=at, tried_at__isnull=False).delete()


def forget(rows: Q | None = None) -> None:
    """Drop each of ``rows`` somebody asked for, or every one, unanswered. A
    kind's own comes back, due, as HQ starts (``declare``)."""

    ReadingDue.objects.filter(rows or Q(), asked_at__isnull=False).delete()


def next_due(kinds: Iterable[str]) -> datetime | None:
    """When the first read of any of ``kinds`` is next due, in the past while one is owed."""

    return Reach(frozenset(kinds)).next()


def _rows(rows: Q) -> tuple[Row, ...]:
    """``rows`` as they stand, the oldest ask first."""

    found = ReadingDue.objects.filter(rows).order_by("asked_at", "kind", "subject")
    return tuple(
        Row(*row)
        for row in found.values_list("kind", "subject", "tried_at", "asked_at", "traceparent", "due_at", "awaited")
    )


def due(reach: Reach, now: datetime) -> tuple[Row, ...]:
    """What a pass that begins ``now`` would take."""

    return _rows(reach.due(now))


def held(kinds: Iterable[str]) -> dict[tuple[str, str], Row]:
    """The row of each subject of ``kinds``, by its kind and name."""

    return {(row.kind, row.subject): row for row in _rows(Q(kind__in=tuple(kinds)))}


def asked() -> tuple[Row, ...]:
    """Every row a read is owed of because somebody asked, some for a moment to come."""

    return _rows(Q(asked_at__isnull=False))


def clocked(reach: Reach, kind: str) -> frozenset[str]:
    """The subjects of ``kind`` due now by their interval, "" for the kind itself."""

    rows = ReadingDue.objects.filter(reach.clocked(timezone.now()), kind=kind)
    return frozenset(rows.values_list("subject", flat=True))


def ended(kinds: Iterable[str]) -> dict[str, datetime]:
    """When the last read of each of ``kinds`` began, of those nobody waits for a read of."""

    rows = ReadingDue.objects.filter(own(kinds), asked_at=None).values_list("kind", "tried_at")
    return {kind: tried_at for kind, tried_at in rows if tried_at is not None}
