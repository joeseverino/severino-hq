"""Holding the clock every derivation reads, or its cache, for a test."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Token
from datetime import datetime

from django.utils import timezone

from . import derivations
from .derivations import _UNCACHED


@contextmanager
def frozen(moment: datetime | None = None) -> Iterator[datetime]:
    """Django's clock held at ``moment`` (now, when not given) for the block,
    the derived cache's expiry with it, so asking twice and being served the
    second time holds across midnight and on a slow machine alike."""

    at = moment or timezone.now()
    with following(lambda: at):
        yield at


@contextmanager
def following(clock: Callable[[], datetime]) -> Iterator[None]:
    """Django's clock read from ``clock`` for the block."""

    held = derivations._django_now
    derivations._django_now = clock
    try:
        yield
    finally:
        derivations._django_now = held


def uncached() -> Token[bool]:
    """Derive inside ``with uncached():``, reading and storing nothing.

    For measuring what a derivation itself costs: a budget on its queries, a
    profile of its work.
    """

    return _UNCACHED.set(True)
