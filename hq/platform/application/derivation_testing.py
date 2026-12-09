"""Holding the clock every derivation reads, or its cache, for a test."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Token
from datetime import UTC, datetime, timedelta, tzinfo

from django.utils import timezone

from .derivations import _UNCACHED

# How far a ``Clock`` moves at each read, unless a test holds it still.
TICK = timedelta(microseconds=1)


class Clock:
    """A clock held at a moment and a ``TICK`` on at each read, so how long a
    run takes never shows in what a test writes or reads, while its acts keep
    their order. The suite reads one (``isolation_testing``)."""

    at = datetime.min.replace(tzinfo=UTC)
    step = TICK

    def __call__(self) -> datetime:
        self.at += self.step
        return self.at

    def shift(self, by: timedelta) -> None:
        """Move the clock on ``by``, as that much time passing would."""

        self.at += by


@contextmanager
def frozen(moment: datetime | None = None) -> Iterator[Clock]:
    """Django's clock held still at ``moment`` (where it stands, when not
    given) for the block and moved only by the ``shift`` of the clock it
    yields, the derived cache's expiry with it, so asking twice and being
    served the second time holds across midnight and on a slow machine alike.

    The suite's clock is the one held, so a reader of it that bypasses Django
    reads the held moment too; outside the suite a still clock is read for the
    block. Either way the clock stands where it stood once the block ends."""

    at = moment or timezone.now()
    held, read = _Held.clock, timezone.datetime  # type: ignore[attr-defined]  # django-stubs leave out the module's imports
    still = current if isinstance(current := clock(), Clock) else Clock()
    stood = still.at, still.step
    still.at, still.step = at, timedelta(0)
    hold(still)
    try:
        yield still
    finally:
        still.at, still.step = stood
        _Held.clock = staticmethod(held)  # type: ignore[assignment]  # a function, as the class declares
        timezone.datetime = read  # type: ignore[attr-defined]  # django-stubs leave out the module's imports


class _Instances(type):
    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, datetime)


class _Held(datetime, metaclass=_Instances):
    """What ``django.utils.timezone`` calls ``datetime``, its ``now`` read
    from the clock a test holds. ``timezone.now`` reads that module's name on
    every call, so a reader that bound the function before the test (a
    field's default, the database cache's expiry) reads the held clock too."""

    clock: Callable[[], datetime] = staticmethod(datetime.now)

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]  # read from the held clock
        return cls.clock().astimezone(tz)


def clock() -> Callable[[], datetime]:
    """The clock Django reads now."""

    return _Held.clock if timezone.datetime is _Held else datetime.now  # type: ignore[attr-defined]  # django-stubs leave out the module's imports


def hold(clock: Callable[[], datetime]) -> None:
    """Django's clock read from ``clock`` from now on."""

    _Held.clock = staticmethod(clock)  # type: ignore[assignment]  # a function, as the class declares
    timezone.datetime = _Held  # type: ignore[attr-defined]  # django-stubs leave out the module's imports


def uncached() -> Token[bool]:
    """Derive inside ``with uncached():``, reading and storing nothing.

    For measuring what a derivation itself costs: a budget on its queries, a
    profile of its work.
    """

    return _UNCACHED.set(True)
