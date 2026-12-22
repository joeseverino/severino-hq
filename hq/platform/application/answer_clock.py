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


@dataclass(slots=True)
class Shared:
    """What a read shared for the rest of an answer (``projection.projected``)
    was told as it was made, so each derivation that reuses it is told too."""

    # The moment it stops standing: its own under "", and by its name that of
    # each derivation it asked, which moves no reader keyed on that one.
    until: dict[str, datetime] = field(default_factory=dict)
    # Whether it asked for an answer served while the keeper refreshes it.
    refreshed: bool = False

    def hold_until(self, moment: datetime, name: str = "") -> None:
        self.until[name] = min(moment, self.until.get(name, moment))


_SHARED: ContextVar[Shared | None] = ContextVar("hq_shared_read", default=None)


@contextmanager
def within(frame: Frame | None) -> Iterator[None]:
    """Run the block as the derivation in ``frame``, or as none, apart from
    whatever asked for it: what it reads tells its asker nothing here."""

    with FRAME.set(frame), _SHARED.set(None):
        yield


def alone() -> None:
    """Leave a context kept for later out of the derivation and the shared
    read it was copied from."""

    FRAME.set(None)
    _SHARED.set(None)


@contextmanager
def sharing() -> Iterator[Shared]:
    """Make a read to share, noting what it is told (``reuse``)."""

    asker, made = _SHARED.get(), Shared()
    with _SHARED.set(made):
        yield made
    if asker is not None:
        _pass_on(made, asker)


def reuse(made: Shared) -> None:
    """Tell whatever reads a shared answer again what making it was told."""

    if (asker := _SHARED.get()) is not None:
        _pass_on(made, asker)
    if (frame := FRAME.get()) is not None:
        frame.refreshed |= made.refreshed
        for name, moment in made.until.items():
            if name not in frame.answers:
                frame.hold_until(moment)


def _pass_on(made: Shared, asker: Shared) -> None:
    asker.refreshed |= made.refreshed
    for name, moment in made.until.items():
        asker.hold_until(moment, name)


def note_asked(name: str, until: datetime | None, *, refreshed: bool) -> None:
    """Note, for the read being made to share, the derivation it asked."""

    if (shared := _SHARED.get()) is not None:
        shared.refreshed |= refreshed
        if until is not None:
            shared.hold_until(until, name)


def kept() -> bool:
    """Whether what is made now may be kept past this moment: in a derivation,
    or in a read one may reuse."""

    return FRAME.get() is not None or _SHARED.get() is not None


def _hold_until(moment: datetime) -> None:
    for asker in (FRAME.get(), _SHARED.get()):
        if asker is not None:
            asker.hold_until(moment)


def reached(moment: datetime) -> bool:
    """Whether ``moment`` has come. False now turns true at ``moment``, so the
    derivation in progress, and each that asks it, is stored until then."""

    if timezone.now() >= moment:
        return True
    _hold_until(moment)
    return False


@contextmanager
def holding_nothing() -> Iterator[None]:
    """Run the block as no derivation's, so what it reads neither holds nor
    keys the one in progress: the clock read for words worded again when read
    back (``moments.Reworded``), and the error a request keeps of a failure
    met while deriving (``server_errors.keep``)."""

    with within(None):
        yield


def unstored() -> None:
    """Say the answer in progress, and each that asks it, stands for no time,
    so none of them is stored."""

    _hold_until(timezone.now())
