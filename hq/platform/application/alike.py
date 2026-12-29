"""Rows that read the same, said once: one row, how many times, and since when.

A list of things that happened (search's hits, the errors a release served)
repeats a row whenever the same thing happens again. Each repeat says nothing
the first did not, so a list draws the first of each run and counts the rest.
"""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from datetime import date

from .labels import dotted
from .moments import since_when
from .ui import counted


@dataclass(frozen=True, slots=True)
class Alike[T]:
    """The items that read alike, in the order given, from the earliest
    moment any holds to the latest."""

    items: tuple[T, ...]
    earliest: date | None = None
    latest: date | None = None

    @property
    def item(self) -> T:
        """The first, which stands for them all."""

        return self.items[0]

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def repeated(self) -> str:
        """How often it happened and since when ("8 times · since Oct 3"),
        "" for one that happened once."""

        if self.count < 2:
            return ""
        return str(dotted(counted(self.count, "time"), since_when(self.earliest) if self.earliest else ""))


def alike[T](
    items: Iterable[T], *, said: Callable[[T], Hashable], at: Callable[[T], date | None] = lambda _item: None
) -> list[Alike[T]]:
    """``items`` with each run that ``said`` words the same kept once, where
    its first stood; ``at`` is when each happened."""

    runs: dict[Hashable, list[T]] = {}
    for item in items:
        runs.setdefault(said(item), []).append(item)
    found = []
    for members in runs.values():
        moments = [moment for member in members if (moment := at(member)) is not None]
        found.append(Alike(tuple(members), min(moments, default=None), max(moments, default=None)))
    return found
