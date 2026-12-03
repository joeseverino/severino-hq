"""Holding the clock every derivation reads, or its cache, for a test."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Token
from datetime import datetime, tzinfo

from django.utils import timezone

from .derivations import _UNCACHED


@contextmanager
def frozen(moment: datetime | None = None) -> Iterator[datetime]:
    """Django's clock held at ``moment`` (now, when not given) for the block,
    the derived cache's expiry with it, so asking twice and being served the
    second time holds across midnight and on a slow machine alike."""

    at = moment or timezone.now()
    with following(lambda: at):
        yield at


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


@contextmanager
def following(clock: Callable[[], datetime]) -> Iterator[None]:
    """Django's clock read from ``clock`` for the block."""

    held, read = _Held.clock, timezone.datetime  # type: ignore[attr-defined]  # django-stubs leave out the module's imports
    hold(clock)
    try:
        yield
    finally:
        _Held.clock = staticmethod(held)  # type: ignore[assignment]  # a function, as the class declares
        timezone.datetime = read  # type: ignore[attr-defined]  # django-stubs leave out the module's imports


def uncached() -> Token[bool]:
    """Derive inside ``with uncached():``, reading and storing nothing.

    For measuring what a derivation itself costs: a budget on its queries, a
    profile of its work.
    """

    return _UNCACHED.set(True)
