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
from django.db.models import BooleanField, Case, DateTimeField, Exists, ExpressionWrapper, F, Min, Q, Value, When
from django.dispatch import Signal
from django.utils import timezone

from hq.domains.control_plane.reading_due import ReadingDue

# How long a take holds a row. A read that ends says when the next is; one that
# died says nothing, and its row comes due again once this has passed.
LEASE = timedelta(minutes=5)

# Sent as a pass is considered and as one begins, before its rows are taken:
# what was ``asked``, the ``verdict`` and, for a pass that begins, its
# ``controller_id``. The rows are held against it from above all that decides it,
# and sent robustly, so a failure there is logged and changes no answer.
TOLD = Signal()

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

        waited = Q(tried_at=None) | Q(due_at__gte=F("tried_at") + self.slack)
        clocked = ReadingDue.objects.filter(own(self.joining) & self._by(now) & waited, asked_at=None)
        return self._by(now) | own(self.joining) & self._by(now + self.slack) & Q(Exists(clocked))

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
    interval from now, which a release may have shortened."""

    now = timezone.now()
    ReadingDue.objects.exclude(kind__in=kinds).delete()
    for rows, clocks in ((Q(subject=_LIST), kinds), (~Q(subject=_LIST), {**kinds, **(subjects or {})})):
        for clock in set(clocks.values()):
            each = ReadingDue.objects.filter(rows, kind__in=[kind for kind, on in clocks.items() if on == clock])
            each.filter(due_at__gt=now + clock.every).update(due_at=now + clock.every)
            if clock.soon is not None:
                each.filter(soon_at__gt=now + clock.soon).update(soon_at=now + clock.soon)
    _add(kinds, (_LIST,))


def sync(kind: str, subjects: Iterable[str]) -> None:
    """The rows of ``kind`` as ``subjects`` lists them: one that is new is due
    at once, and one that left goes."""

    rows = ReadingDue.objects.filter(kind=kind).exclude(subject=_LIST)
    held, listed = set(rows.values_list("subject", flat=True)), set(subjects)
    if gone := held - listed:
        rows.filter(subject__in=gone).delete()
    _add((kind,), listed - held)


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


def take_pass(reach: Reach, began: datetime) -> frozenset[tuple[str, str]]:
    """Take what of ``reach`` is due for the pass that ``began`` then: each
    row's kind and subject. One statement, so no two passes take the same row."""

    taken = ReadingDue.objects.filter(reach.due(began))
    if not taken.update(tried_at=began, due_at=began + LEASE, soon_at=began + LEASE):
        return frozenset()
    return frozenset(ReadingDue.objects.filter(tried_at=began).values_list("kind", "subject"))


def stored(taken: Taken, subjects: Iterable[str], for_good: Iterable[str] = ()) -> None:
    """``subjects`` were read and what they answered is stored, so each is due
    its kind's interval after the run began, the list of them with it.
    Nothing reads one ``for_good`` again unless it is asked for."""

    mine = taken_by(taken.at)
    settle(of(taken.kind, (_LIST, *subjects)) & mine, taken.at, taken.at + taken.every)
    settle(of(taken.kind, for_good) & mine, taken.at, None)


def failed(taken: Taken, refused: Mapping[str, datetime | None], retry: timedelta) -> None:
    """Each of ``refused`` could not be read: it is due after ``retry``, or at
    the moment its service named where that is later, and no later than its
    kind's interval."""

    now = timezone.now()
    for subject, named in refused.items():
        due_at, _ = again(now, Clock(taken.every), retry, named)
        settle(of(taken.kind, (subject,)) & taken_by(taken.at), taken.at, due_at)


def again(
    now: datetime, clock: Clock, retry: timedelta, named: datetime | None = None
) -> tuple[datetime, datetime | None]:
    """When a row whose read failed is next due, by each of its moments: after
    ``retry`` or its own interval where that is shorter, or at the moment its
    service ``named`` where that is later, and no later than ``clock`` reads
    it at all."""

    def moment(every: timedelta) -> datetime:
        soonest = now + min(retry, every)
        return min(max(soonest, named or soonest), now + clock.every)

    return moment(clock.every), None if clock.soon is None else moment(clock.soon)


def settle(rows: Q, began: datetime, due_at: datetime | None, soon_at: datetime | None = None) -> None:
    """End the read of ``rows`` that ``began`` then. One asked for since stays
    due as the ask left it, and one a later read has taken is that read's."""

    since = When(asked_at__gt=began, then=F("asked_at"))

    def unless_asked(at: datetime | None) -> Case:
        return Case(since, default=Value(at, DateTimeField()))

    ReadingDue.objects.filter(rows, Q(tried_at=None) | Q(tried_at__lte=began)).update(
        tried_at=began, due_at=unless_asked(due_at), soon_at=unless_asked(soon_at), asked_at=unless_asked(None)
    )


def leave(rows: Q, began: datetime) -> None:
    """The read that ``began`` then left ``rows`` unread, refused by nobody:
    each is due once a take that died would be, an ask of it still owed."""

    at = began + LEASE
    ReadingDue.objects.filter(rows, Q(tried_at=None) | Q(tried_at__lte=began)).update(
        due_at=Case(When(due_at__lt=at, then=F("due_at")), default=Value(at)),
    )


def ask(kind: str, subjects: Iterable[str], at: datetime) -> int:
    """Have each of ``subjects`` read by a run that begins at ``at`` or later; how many it has."""

    return ask_rows(of(kind, subjects), at)


def ask_rows(rows: Q, at: datetime) -> int:
    """Have each of ``rows`` read by a run that begins at ``at`` or later; how many there are."""

    return ReadingDue.objects.filter(rows).update(
        asked_at=at, due_at=Case(When(due_at__lt=at, then=F("due_at")), default=Value(at))
    )


def ask_once(kind: str, subject: str, at: datetime) -> None:
    """Have ``subject`` of ``kind`` read once, by a run that begins at ``at``
    or later: its row is the ask, which goes once it is answered (``answered``)."""

    _add((kind,), (subject,))
    ask(kind, (subject,), at)


def answered(kind: str, began: datetime) -> None:
    """The read that ``began`` then answered every ask of one subject of ``kind`` made by then."""

    ReadingDue.objects.filter(~Q(subject=_LIST), kind=kind, asked_at__lte=began).delete()


def next_due(kinds: Iterable[str]) -> datetime | None:
    """When the first read of any of ``kinds`` is next due, in the past while one is owed."""

    return Reach(frozenset(kinds)).next()


@dataclass(frozen=True, slots=True)
class Row:
    """One row as it stands, and whether a pass that begins now takes it."""

    kind: str
    subject: str
    due_at: datetime | None
    soon_at: datetime | None
    tried_at: datetime | None
    asked_at: datetime | None
    due: bool


def standing(reach: Reach, now: datetime) -> tuple[Row, ...]:
    """Every row of ``reach`` as it stands ``now``."""

    rows = ReadingDue.objects.filter(kind__in=reach.kinds).annotate(
        due=ExpressionWrapper(reach.due(now), output_field=BooleanField())
    )
    moments = ("due_at", "soon_at", "tried_at", "asked_at")
    return tuple(Row(*row) for row in rows.values_list("kind", "subject", *moments, "due"))
