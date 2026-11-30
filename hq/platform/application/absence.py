"""A value HQ does not hold, and why: the one way any surface says one.

A value slot is typed ``T | Absent``, so a view model hands the reason along
with the gap and never a word of its own. Each kind of absence carries what a
reader needs to know about it: one never read says what reads it and when;
one that cannot be read says why; a set with nothing in it says of what; a
value that has no meaning here says nothing at all. Zero is a value, never an
absence. ``value_tags.absence`` draws one; ``words`` is its plain text.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar

from django.utils.text import capfirst

from .labels import dotted
from .tone import Tone
lazy from .ui import counted

if TYPE_CHECKING:
    from .freshness import ReadCadence
    from .moments import Span

# The mark a value that does not apply is drawn as. Private: a view model
# says ``DoesNotApply()``, so a dash never stands in for a reason.
_MISSING = "–"


@dataclass(frozen=True, slots=True)
class Absent:
    """What is not there. Only its kinds are made."""

    # What the drawing names it by (``data-absent``).
    kind: ClassVar[str] = ""

    def __post_init__(self) -> None:
        if type(self) is Absent:
            raise TypeError("An absence is one of its kinds: NotRead, Unreadable, NoneHeld or DoesNotApply.")

    @property
    def head(self) -> str:
        """The words it leads with."""

        raise NotImplementedError

    @property
    def detail(self) -> str:
        """What follows them on their line, if anything."""

        return ""

    @property
    def tone(self) -> Tone:
        return Tone.NEUTRAL

    @property
    def words(self) -> str:
        """It in plain text: its head, then its detail after a dot."""

        return dotted(self.head, self.detail)

    def __str__(self) -> str:
        return self.words


@dataclass(frozen=True, slots=True)
class NotRead(Absent):
    """Never read yet: by what, and when it is read. ``read`` is its kind's
    cadence, or None for a thing read only when someone asks; ``after`` how
    long the thing runs before its first read."""

    kind: ClassVar[str] = "not-read"
    # Its head, which a status that keys on it compares with.
    HEAD: ClassVar[str] = "Not read yet"

    by: str
    read: ReadCadence | None = None
    after: Span | None = None

    @property
    def head(self) -> str:
        return self.HEAD

    @property
    def detail(self) -> str:
        said = "when asked" if self.read is None else "when its page opens" if self.read.on_open else self.read.said
        return f"read by {self.by} {said}" + (f" once it has run {self.after}" if self.after else "")


@dataclass(frozen=True, slots=True)
class Unreadable(Absent):
    """Cannot be read, and why: "not set up", "GitHub refused the read"."""

    kind: ClassVar[str] = "unreadable"

    why: str

    def __post_init__(self) -> None:
        if not self.why.strip():
            raise ValueError("An unreadable value says why it cannot be read.")

    @property
    def head(self) -> str:
        return capfirst(self.why)


@dataclass(frozen=True, slots=True)
class NoneHeld(Absent):
    """None exist: a set with nothing in it, named by what it holds ("networks")."""

    kind: ClassVar[str] = "none"

    of: str

    def __post_init__(self) -> None:
        if not self.of.strip():
            raise ValueError("An empty set names what it would hold.")

    @property
    def head(self) -> str:
        return f"No {self.of}"


@dataclass(frozen=True, slots=True)
class DoesNotApply(Absent):
    """The value has no meaning for this row, so nothing is said but the mark."""

    kind: ClassVar[str] = "not-applicable"

    @property
    def head(self) -> str:
        return _MISSING


@dataclass(frozen=True, slots=True)
class Summed:
    """A total over values some of which are absent: the sum of those held,
    and how many of how many it counts, so a total never passes for whole."""

    total: Decimal
    held: int
    of: int

    @property
    def whole(self) -> bool:
        return self.held == self.of

    def said(self, one: str, many: str | None = None) -> str:
        """How many it counts, "2 of 3 cards"; empty when it counts every one."""

        return "" if self.whole else f"{self.held} of {counted(self.of, one, many)}"


def summed(values: Iterable[Decimal | int | Absent]) -> Summed:
    """The total of ``values``, counting the absent among them as absent."""

    found = tuple(values)
    held = [Decimal(value) for value in found if not isinstance(value, Absent)]
    return Summed(sum(held, Decimal(0)), len(held), len(found))


# A field the reading that holds its record left out.
UNREPORTED = Unreadable("not reported")
# A part HQ would read or offer that nothing declares or runs yet.
NOT_SET_UP = Unreadable("not set up")
# A thing HQ holds no declaration of, and so does not change.
NOT_MANAGED = Unreadable("not managed")
# A thing HQ would test that it has not tested.
NOT_CHECKED = Unreadable("not checked")
