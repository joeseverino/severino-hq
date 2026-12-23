"""When HQ next reads each thing it reads itself, and every move of that moment.

One stored row per subject says when it is next read (``ReadingDue``), so what
is due is one query and when the next comes due another. A row is moved by a
read that takes it, by how that read ended, and by an ask, each here and
nowhere else. ``freshness`` judges a reading's age without it, which is what
notices a row that never comes due.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import connection
from django.db.models import Case, F, Min, Q, Value, When
from django.utils import timezone

from hq.domains.control_plane.reading_due import ReadingDue

# How long a take holds a row. A read that ends says when the next is; one that
# died says nothing, and its row comes due again once this has passed.
LEASE = timedelta(minutes=5)

# The row of a kind itself: when the subjects it has are next listed.
_LIST = ""


@dataclass(frozen=True, slots=True)
class Taken:
    """What one run, begun at ``at``, took of ``kind``, read ``every`` so
    often: the subjects to read, and whether their list was due to be checked."""

    kind: str
    every: timedelta
    at: datetime
    subjects: tuple[str, ...]
    listing: bool


def declare(declared: Mapping[str, timedelta]) -> None:
    """The rows as this release declares its kinds, each read so often: one
    for each kind, none for a kind it no longer reads, and none due later than
    its kind's interval from now, which a release may have shortened."""

    now = timezone.now()
    ReadingDue.objects.exclude(kind__in=declared).delete()
    for kind, every in declared.items():
        ReadingDue.objects.filter(kind=kind, due_at__gt=now + every).update(due_at=now + every)
    _add(declared, (_LIST,))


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


def stored(taken: Taken, subjects: Iterable[str], for_good: Iterable[str] = ()) -> None:
    """``subjects`` were read and what they answered is stored, so each is due
    its kind's interval after the run began, the list of them with it.
    Nothing reads one ``for_good`` again unless it is asked for."""

    _settle(taken, (_LIST, *subjects), taken.at + taken.every)
    _settle(taken, for_good, None)


def failed(taken: Taken, refused: Mapping[str, datetime | None], retry: timedelta) -> None:
    """Each of ``refused`` could not be read: it is due after ``retry``, or at
    the moment its service named where that is later, and no later than its
    kind's interval."""

    now = timezone.now()
    soonest = now + retry
    for subject, named in refused.items():
        _settle(taken, (subject,), min(max(soonest, named or soonest), now + taken.every))


def _settle(taken: Taken, subjects: Iterable[str], at: datetime | None) -> None:
    """End the read that took ``subjects``. One asked for since it began stays
    due as the ask left it, and one another read has taken is that read's."""

    ReadingDue.objects.filter(
        Q(asked_at=None) | Q(asked_at__lte=F("tried_at")),
        kind=taken.kind,
        subject__in=tuple(subjects),
        tried_at=taken.at,
    ).update(due_at=at, asked_at=None)


def ask(kind: str, subjects: Iterable[str], at: datetime) -> None:
    """Have each of ``subjects`` read by a run that begins at ``at`` or later."""

    ReadingDue.objects.filter(kind=kind, subject__in=tuple(subjects)).update(
        asked_at=at, due_at=Case(When(due_at__lt=at, then=F("due_at")), default=Value(at))
    )


def next_due(kinds: Iterable[str]) -> datetime | None:
    """When the first read of any of ``kinds`` is next due, in the past while one is owed."""

    return ReadingDue.objects.filter(kind__in=tuple(kinds)).aggregate(at=Min("due_at"))["at"]
