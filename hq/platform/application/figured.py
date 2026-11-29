"""Words that say a number, carrying it.

A leaf, importing nothing, so each function that words a number (an amount,
a measure, a count, a length of time) returns it, and a table orders the
words by what they say, never by reading them back.
"""

from decimal import Decimal
from string.templatelib import Interpolation, Template
from typing import Self

# The units a length is said in, for one and for many. ``counted`` refuses
# them, so ``moments.Span`` is the one place a length is counted.
UNITS = {
    "second": "seconds",
    "minute": "minutes",
    "hour": "hours",
    "day": "days",
    "week": "weeks",
    "month": "months",
    "year": "years",
}


class Figure(str):
    """Words saying a number ("$1,234.50", "4.25 mi", "3 jobs", "2 days"), with the number."""

    figure: Decimal | float | int

    def __new__(cls, words: str, figure: Decimal | float | int) -> Self:
        said = super().__new__(cls, words)
        said.figure = figure
        return said

    # A derived read is cached pickled, and str's own arguments would leave the number out.
    def __getnewargs__(self) -> tuple[str, Decimal | float | int]:  # type: ignore[override]  # str declares one argument
        return str(self), self.figure


class Joined(str):
    """Words joined from parts, keeping each part that says a number (a
    ``Figure``, or a ``Joined`` of one), so what the words say is read from
    the parts: a moment worded "5 minutes ago", later "Nov 3, 3:04 PM", is
    the one moment either way."""

    parts: tuple[str, ...]

    def __new__(cls, words: str, parts: tuple[str, ...]) -> Self:
        said = super().__new__(cls, words)
        said.parts = parts
        return said

    def __getnewargs__(self) -> tuple[str, tuple[str, ...]]:  # type: ignore[override]  # str declares one argument
        return str(self), self.parts


def joined(parts: tuple[str, ...], between: str = "") -> str:
    """``parts`` joined by ``between``: a ``Joined`` keeping them when one says a number, else plain words."""

    words = between.join(parts)
    return Joined(words, parts) if any(isinstance(part, Figure | Joined) for part in parts) else words


def told(template: Template) -> str:
    """A t-string's words, keeping each value that says a number, as ``joined`` keeps it."""

    return joined(tuple(part if isinstance(part, str) else _said(part) for part in template))


def _said(part: Interpolation) -> str:
    value = part.value
    if isinstance(value, Figure | Joined) and not part.conversion and not part.format_spec:
        return value
    converted = {"r": repr, "s": str, "a": ascii}[part.conversion](value) if part.conversion else value
    return format(converted, part.format_spec)
