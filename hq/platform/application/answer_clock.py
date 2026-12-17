"""The derivation in progress, and the moment its answer stops standing.

Apart from ``derivations``, so a module that reads the clock (``moments``,
``expiry``) holds the answer in progress without importing the store that
keeps answers, and everything that store reaches.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.utils import timezone


@dataclass
class Frame:
    """One derivation in progress: what it may read, and the moment its
    answer stops standing."""

    tables: frozenset[str]
    until: datetime | None = None
    # The derivation's name, which a refusal of what it reads names.
    name: str = ""
    undeclared: set[str] = field(default_factory=set)
    # The derivations whose answers, not their tables, key it, by name, and
    # those it was seen to ask beyond them (``derivations.derivation``).
    answers: frozenset[str] = frozenset()
    unanswered: set[Any] = field(default_factory=set)
    # Whether what it reads is learned as it reads, not declared ahead.
    learns: bool = False
    # The refusal of one of its reads, kept with the read's own stack so a
    # catch between the refusal and this frame still fails it (``derivations._refused``).
    refused: Exception | None = None
    # Whether it read an answer served while the keeper refreshes it: built
    # from what no longer stands, so served unstored, and the keeper's pass
    # derives it anew (``derivations._answer``).
    refreshed: bool = False

    def given_up(self) -> bool:
        """Whether its answer stands for no time (``unstored``), so is never
        kept and nothing read after keys it."""

        return self.until is not None and self.until <= timezone.now()

    def hold_until(self, moment: datetime) -> None:
        if self.until is None or moment < self.until:
            self.until = moment


FRAME: ContextVar[Frame | None] = ContextVar("hq_derivation_frame", default=None)


def reached(moment: datetime) -> bool:
    """Whether ``moment`` has come. False now turns true at ``moment``, so the
    derivation in progress, and each that asks it, is stored until then."""

    if timezone.now() >= moment:
        return True
    if (frame := FRAME.get()) is not None:
        frame.hold_until(moment)
    return False


@contextmanager
def holding_nothing() -> Iterator[None]:
    """Run the block as no derivation's, so what it reads neither holds nor
    keys the one in progress: the clock read for words worded again when read
    back (``moments.Reworded``), and the error a request keeps of a failure
    met while deriving (``server_errors.keep``)."""

    with FRAME.set(None):
        yield


def unstored() -> None:
    """Say the answer in progress, and each that asks it, stands for no time,
    so none of them is stored."""

    if (frame := FRAME.get()) is not None:
        frame.hold_until(timezone.now())
