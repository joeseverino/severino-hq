"""How a chart rounds its axis and writes its numbers."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from .money import signed
lazy from .labels import restates
lazy from .ui import ChartTick, measured

# What an axis counts by, each times a power of ten, as D3's ``ticks`` and
# matplotlib's ``MaxNLocator`` choose: a tick is read at a glance, so it is a
# figure a reader counts in.
_STEPS = (1, 2, 5)
# The most parts an axis is cut into, so its labels stay apart on a phone.
_INTERVALS = 4
# A figure large enough to read in thousands or more, by the axis's largest.
_ABBREVIATED = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k"))
# Units written before the number, as money is. Every other unit follows it.
_CURRENCY = frozenset("$€£")
# A unit's sign, written against the number on every tick. The rest of a
# unit is words, said once over the axis (``axis_words``).
_SIGNS = frozenset("%°")


def _unit_parts(unit: str) -> tuple[str, str]:
    """A unit as the sign its ticks write and the words said over its axis:
    "$" is a sign, "bpm" words, "% of time" both."""

    return (unit[:1], unit[1:].strip()) if unit[:1] in _SIGNS | _CURRENCY else ("", unit)


def axis_words(unit: str) -> str:
    """What an axis says once over its ticks, the words of its unit: as
    Datawrapper and the FT label an axis, since a phone's gutter holds a
    figure and its sign and no more."""

    return _unit_parts(unit)[1]


@dataclass(frozen=True)
class Axis:
    """A value axis from ``low`` to ``high``, in round ``step``s."""

    low: float
    high: float
    step: float

    @property
    def values(self) -> tuple[float, ...]:
        count = round((self.high - self.low) / self.step)
        return tuple(round(self.low + at * self.step, 12) for at in range(count + 1))

    def ticks(self, unit: str, y: Callable[[float], float]) -> tuple[ChartTick, ...]:
        """Each round value, placed by ``y`` and written with its unit's sign."""

        return tuple(ChartTick(y(value), self._label(value, unit)) for value in self.values)

    def _label(self, value: float, unit: str) -> str:
        """One tick's figure at the step's precision, in the axis's thousands
        where it reaches them, with its unit's sign."""

        largest = max(abs(self.low), abs(self.high))
        scale, suffix = next(((at, said) for at, said in _ABBREVIATED if largest >= at), (1, ""))
        places = max(0, -int(Decimal(repr(self.step / scale)).normalize().as_tuple().exponent))
        figure = f"{abs(value) / scale:,.{places}f}"
        # A trailing zero says nothing a glance needs (D3's ``~``): 10.5, 11, 11.5.
        figure = f"{figure.rstrip('0').rstrip('.') if '.' in figure else figure}{suffix}" if value else "0"
        sign = _unit_parts(unit)[0]
        figure = f"{sign}{figure}" if sign in _CURRENCY else f"{figure}{sign}"
        return signed(figure, negative=value < 0)


def round_axis(low: float, high: float) -> Axis:
    """The least range holding ``low`` to ``high`` that a round step cuts into
    at most ``_INTERVALS`` parts, each tick a multiple of the step."""

    if high <= low:
        high = low + 1
    magnitude = 10 ** math.floor(math.log10((high - low) / _INTERVALS))
    while True:
        for factor in _STEPS:
            step = factor * magnitude
            # A hair inside each bound, so a bound a float puts a hair past a
            # multiple of the step still lands on it.
            start = math.floor(low / step + 1e-9) * step
            end = math.ceil(high / step - 1e-9) * step
            if round((end - start) / step) <= _INTERVALS:
                return Axis(round(start, 12), round(end, 12), step)
        magnitude *= 10


def fitted_range(values: list[float], minimum: float | None, maximum: float | None) -> Axis:
    """The axis a line chart runs on, fitted to its readings.

    The readings, or the bounds the caller gives, are padded so no point sits
    on the plot's edge, then rounded out to the axis's steps.
    """
    low = minimum if minimum is not None else min(values)
    high = maximum if maximum is not None else max(values)
    # Readings closer together than this differ only in digits a glance cannot
    # hold ("$62.7405k"), and a flat series has no range at all. Either is
    # drawn in the middle of a range wide enough for distinct, short ticks.
    least = max(abs(low), abs(high)) * 0.01
    if high == low:
        least = max(least, 1.0)
    if high - low < least:
        middle = (low + high) / 2
        # Never past a bound the caller gives, which no reading crosses.
        return round_axis(
            middle - least / 2 if minimum is None else max(minimum, middle - least / 2),
            middle + least / 2 if maximum is None else min(maximum, middle + least / 2),
        )
    padding = (high - low) * 0.08
    padded_low, padded_high = low - padding, high + padding
    # Do not invent axis below a floor the measure cannot cross. Walking
    # asymmetry is a percentage of steps and cannot be negative; padding it
    # to -0.3 draws a region no reading could ever occupy and makes the
    # data look like it is hovering above some boundary that means nothing.
    if low >= 0 > padded_low:
        padded_low = 0.0
    if high <= 100 < padded_high and low >= 0:
        padded_high = 100.0
    return round_axis(padded_low, padded_high)


def _format_reading(value: float, unit: str) -> str:
    """One reading with its unit, as a tooltip says it: "52 bpm", "$1,250".

    An axis tick is glanced at and can be rounded; a tooltip is the reason
    someone pointed at the bar, so it keeps the precision the axis dropped: a
    decimal below a thousand when the reading is not whole.
    """
    if unit in _CURRENCY:
        # Whole units and a true minus sign, as ``money`` writes a figure that is scanned.
        return signed(f"{unit}{abs(value):,.0f}", negative=value < 0)
    return measured(value, unit, 0 if abs(value) >= 1000 else -1)


def _format_table_value(value: float, unit: str) -> str:
    """One reading in the chart's data table, at the tooltip's precision.

    A column heading carries a unit that follows its numbers, so the cell is
    the number alone. Money carries its own sign in every cell.
    """
    return _format_reading(value, unit if unit in _CURRENCY else "")


def _table_heading(label: str, unit: str) -> str:
    """A data table column: the series, and its unit unless a cell or the label says it."""
    if not unit or unit in _CURRENCY or restates(label, unit):
        return label
    return f"{label} ({unit})"
