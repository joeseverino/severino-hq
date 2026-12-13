"""Stable view models consumed by HQ's shared server-rendered UI primitives."""

import math
import re
from collections.abc import Callable, Mapping, Sized
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import cached_property
from itertools import pairwise
from numbers import Number
from typing import ClassVar, override

# A day with its year, in the layout moments declares and config.formats hands
# Django: ui stays below moments, which reaches the workflow engine.
from django.utils.formats import date_format

from .card_items import Kpi, TimelineItem
from .chart_numbers import (
    Axis,
    _format_reading,
    _format_table_value,
    _table_heading,
    axis_words,
    fitted_range,
    round_axis,
)
from .display_words import Code, display, refused
from .drawings import LegendKey, SeriesColor, SeriesSlot
from .figured import UNITS, Figure
from .labels import Listed, dotted, longest_run, plural
from .moments import rewords
from .money import signed_number
from .quoted import Quoted
from .tone import Phrase, Tone
lazy from .absence import DoesNotApply

# What a button may look like beside a plain one. The button's own class is
# written by ``button_classes`` alone, so a control that looks like a button
# is drawn by the button tag (action_tags.button) or a Python part through it.
BUTTON_LOOKS = frozenset({"primary", "ghost", "danger", "compact", "glyph", "link", "quiet", "menu", "bar"})
# The looks that paint a button's box, which a row of a menu or a link among
# words (quiet or not) is drawn without, so no rule takes that paint back off.
_PAINTED = frozenset({"primary", "ghost"})


def button_classes(look: str = "") -> str:
    """A button's classes, its looks (``"primary compact"``) after its own."""

    words = look.split()
    unknown = sorted(set(words) - BUTTON_LOOKS)
    if unknown:
        raise ValueError(f"A button looks {', '.join(sorted(BUTTON_LOOKS))}, never {', '.join(unknown)}.")
    if {"link", "quiet", "menu"} & set(words):
        words = [word for word in words if word not in _PAINTED]
    return " ".join(dict.fromkeys(("btn", *words)))


def _one_of(name: str, value: str, allowed: frozenset[str], *, or_empty: bool = False) -> None:
    """Refuse a state outside its vocabulary, naming the vocabulary."""

    if value in allowed or (or_empty and not value):
        return
    empty = " or empty" if or_empty else ""
    raise ValueError(f"{name} must be one of {', '.join(sorted(allowed))}{empty}; got {value!r}.")


def no_value(value: object) -> bool:
    """Whether ``value`` is not there and is drawn as a value that does not apply: None, the
    empty string or an empty collection. Zero and False are values, and show."""

    if value is None or value == "":
        return True
    return isinstance(value, Sized) and not isinstance(value, str) and len(value) == 0


def counted(count: int, one: str, many: str | None = None) -> str:
    """A count with its words: "1 project needs output", "3 projects need output".

    The phrase is given whole for one and for many, so a noun and its verb agree
    by construction rather than by a suffix guessed afterwards. ``many`` may be
    left out only for a single regular noun, which ``labels.plural`` spells
    ("entry" counts as "entries"); a phrase has a verb, and a verb cannot be
    pluralized by adding a letter.
    """
    return Figure(f"{count:,} {agreed(count, one, many)}", count)


def urgencies(tones: Mapping[str, int]) -> tuple[Phrase, ...]:
    """How many stand at each urgency someone has to act on, worst first, each
    in its words and its tone: "2 urgent", "3 need attention". ``tones`` is
    how many stand in each tone (``Tally.tones``)."""

    return tuple(
        Phrase(counted(count, *Tone(tone).urgency.counted), tone)
        for tone, count in tones.items()
        if Tone(tone).acted_on
    )


def agreed(count: int, one: str, many: str | None = None) -> str:
    """``counted``'s words without the figure, for a phrase that agrees with a
    count said elsewhere: "X and Y are in place", "fix them"."""

    one, many = counted_forms(one, many)
    return one if count == 1 else many


def measured(
    value: Decimal | float | str | None, unit: str, places: int | None = None, *, plus: bool = False
) -> Figure | Phrase:
    """A figure and its unit: "4.25 mi", "1,250 ft", "12%", "72°", "3 more", or with no unit the figure alone.

    ``places`` rounds half away from zero, as ``floatformat`` does, a negative
    count only when the figure is not whole. Grouped and signed as
    ``money.signed_number`` does, so a figure that rounds to zero is never
    negative; ``plus`` signs a change. A ``no_value`` is the missing mark.
    """

    if no_value(value):
        return Phrase(DoesNotApply().words)
    joint = "" if unit in ("%", "°", "") else " "
    number = _figure(value)
    if number is None:
        return Phrase(f"{value}{joint}{unit}")

    # Decimals are settled by the figure before it is signed, so zero is
    # written to the same decimals and a figure that rounds to it reads as zero.
    decimals = _decimals(number, places)

    def written(magnitude: Decimal) -> str:
        if decimals is not None:
            magnitude = magnitude.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
        return f"{magnitude:,f}{joint}{unit}"

    return signed_number(number, written, plus=plus)


def _figure(value: object) -> Decimal | None:
    """``value`` as a number, or None when it is words; a float through its
    shortest form, so 1.1 means 1.1."""

    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value)) if isinstance(value, (Number, str)) else None
    except InvalidOperation:
        return None
    return number if number is not None and number.is_finite() else None


def _decimals(number: Decimal, places: int | None) -> int | None:
    """How many decimals ``measured`` writes ``number`` to; None, as it came."""

    if places is None:
        return None
    return 0 if places < 0 and number == number.to_integral_value() else abs(places)


def counted_forms(one: str, many: str | None = None) -> tuple[str, str]:
    """The singular and plural ``counted`` says, or ValueError when they cannot agree.

    The one rule, which the ``counted`` filter reads a template's literal
    phrase by as the template compiles (``template_literals``).
    """
    if not one.strip():
        raise ValueError("A count needs the words it counts.")
    # A length of time is a ``Span``, said in the one unit its length holds.
    if one.split(maxsplit=1)[0] in UNITS:
        refused(f"{one!r} counts a unit of time: say the length as a Span.", "A length of time is said as a Span.")
    if many is None:
        # Only one word is pluralized by a rule; a phrase has a verb or a
        # qualifier, which the caller pluralizes.
        if not re.fullmatch(r"[\w-]+", one.strip()):
            raise ValueError(f"{one!r} is a phrase, so its plural is given too.")
        many = plural(one)
    return one, many


@rewords
def ended(text: str | Listed[str]) -> str:
    """``text`` as a sentence: a full stop added unless it already ends in one.

    For sentences that end on a value HQ did not write, which may carry its
    own period ("Example, Inc."). ``tests/test_sentence_ends.py`` holds every
    page sentence that closes on a value to it. A ``Code`` or ``Quoted`` value
    alone is a value, never a sentence, so it is left as written.
    """

    if isinstance(text, Code | Quoted):
        return text
    stripped = str(text or "").rstrip()
    if not stripped or stripped[-1] in ".!?":
        return stripped
    return f"{stripped}."


@rewords
def unended(text: str) -> str:
    """``text`` as a clause of a longer sentence: its closing full stop left out."""

    return str(text).rstrip().removesuffix(".")


PAGE_SECTION_ID = re.compile(r"[a-z][a-z0-9-]*\Z")


@display
class PageSection:
    """One stable destination in a dense page.

    Extensions declare the page's information architecture as data while HQ
    owns the navigation, responsive overflow, sticky positioning and active
    state. ``id`` is deliberately a fragment-safe public identifier: links to
    a section should survive a label being improved later.
    """

    id: str
    label: str

    def __post_init__(self) -> None:
        if not PAGE_SECTION_ID.fullmatch(self.id):
            raise ValueError(
                "PageSection id must start with a lowercase letter and contain "
                "only lowercase letters, numbers and hyphens."
            )
        if not self.label.strip():
            raise ValueError("PageSection label must not be empty.")

    @property
    def url(self) -> str:
        return f"#{self.id}"


@display
class PageNavigation:
    """The ordered map of a single page, rendered by HQ."""

    items: tuple[PageSection, ...]
    label: str = "On this page"

    def __post_init__(self) -> None:
        if not self.items:
            raise ValueError("PageNavigation needs at least one section.")
        if not self.label.strip():
            raise ValueError("PageNavigation label must not be empty.")
        ids = tuple(item.id for item in self.items)
        if len(set(ids)) != len(ids):
            raise ValueError("PageNavigation section ids must be unique.")


# The plot rectangle every chart in HQ draws inside. Stated once so a line and
# a bar chart placed one above the other share an axis position rather than
# nearly sharing one.
# The plot runs to the drawing's right edge: what stands past it is the last
# category label, which ends at its point (figures.css), so no strip is kept
# for it. The gutter before it holds the value labels.
PLOT_LEFT, PLOT_TOP, PLOT_WIDTH, PLOT_HEIGHT = 48.0, 12.0, 654.0, 202.0
# The drawing is only the drawing. Labels are a layer over it placed by
# percentage, so one geometry serves a half-width card and a full-width one.
STANDARD_SVG = round(PLOT_LEFT + PLOT_WIDTH)
STANDARD_HEIGHT = 260
# What an axis label costs, in pixels, at the 11px it is rendered at: roughly
# six per character, plus a gap before the next one. Decides at which card
# widths a set of labels stands apart: a count cannot, because "Jan 2026"
# needs half again what "Jul 6" does.
LABEL_CHAR_PX = 6.0
LABEL_GAP_PX = 8.0
# The frame of a card on a 320px screen, the narrowest any chart draws in:
# labels that fit it never thin.
SCREEN_FRAME_PX = 254.0
# The frame widths figures.css asks its container queries at: an axis thins
# at or below the first of them its labels need, or at every width past the
# last.
THIN_STEPS = (300, 460, 640, 960)


@display
class ChartSeries:
    label: str
    values: tuple[float, ...]
    slot: SeriesColor


@display
class ChartBar:
    x: float
    y: float
    width: float
    height: float
    value: float
    label: str
    slot: SeriesColor
    # Rendered by the host's own tooltip rather than an SVG <title>. The native
    # one waits a second or two before appearing, which is long enough that
    # reading a chart stops feeling like reading and starts feeling like
    # querying.
    tooltip: str = ""


@display
class ChartTick:
    y: float
    label: str


@display
class ChartCategory:
    x: float
    label: str


@display
class PlacedLabel:
    """An axis label and where it sits, as a share of the drawing.

    Drawn in a layer of its own with no viewBox, so it needs its position as a
    percentage rather than in chart units. Derived by the chart rather than supplied with the
    category, because the share depends on the chart's width and a caller
    building its own categories (the mile profile and the route elevation
    both do) has no reason to know it.
    """

    at: float
    label: str
    # The end of it at ``at``, its end or start at an edge so it is drawn whole.
    anchor: str = "middle"


@display
class ChartRow:
    label: str
    values: tuple[float, ...]


@display
class ChartTableRow:
    """One row of a chart's data table, as the words it shows."""

    label: str
    cells: tuple[str, ...]


@display(kw_only=True)
class Chart:
    """What every chart in HQ is, and the one place its axis is derived.

    A bar chart and a line chart differ only in what they draw (rectangles or a
    path); the plot, ticks, categories, table and the derivations that position
    them are this class, so a new chart type inherits a correct axis.
    Keyword-only, so subclasses can add required fields after defaulted ones.
    """

    title: str
    description: str
    unit: str
    ticks: tuple[ChartTick, ...]
    categories: tuple[ChartCategory, ...]
    rows: tuple[ChartRow, ...]
    empty: bool
    # What each subclass draws: bars stacked from one, lines from the other.
    series: tuple[ChartSeries | LineSeries, ...] = ()
    width: int = STANDARD_SVG
    height: int = STANDARD_HEIGHT
    # The plot's own edges, carried so no template hardcodes them.
    plot_left: float = PLOT_LEFT
    plot_right: float = PLOT_LEFT + PLOT_WIDTH
    plot_top: float = PLOT_TOP
    plot_bottom: float = PLOT_TOP + PLOT_HEIGHT
    # Which marks partials/_chart.html draws: bars stacked from zero, or lines.
    stacked: ClassVar[bool] = False

    # Whether the last axis label ends at its point (figures.css), as a
    # line's does, rather than centering on it.
    ends_last: ClassVar[bool] = False

    def _label_chars(self, label: str) -> int:
        """The characters of a label that stand on one line: all of them, in a
        line chart's axis, whose label marks a point and has no room to wrap."""
        return len(label)

    def _frame_px(self, categories: tuple[ChartCategory, ...]) -> float:
        """The frame width these labels want to stand clear of each other,
        measured rather than counted: for each neighboring pair, what half of
        each label's line and the gap between them cost, over the share of the
        drawing between their points, the last label whole where it ends there."""

        wanted = 0.0
        for left, right in pairwise(categories):
            ends = self.ends_last and right is self.categories[-1]
            text = (
                self._label_chars(left.label) / 2 + self._label_chars(right.label) * (1 if ends else 0.5)
            ) * LABEL_CHAR_PX
            wanted = max(wanted, (text + LABEL_GAP_PX) * self.width / max(right.x - left.x, 1.0))
        return wanted

    @staticmethod
    def _step(wanted: float) -> str:
        """The container query step at or below which labels wanting this frame thin."""
        if wanted <= SCREEN_FRAME_PX:
            return ""
        return next((str(step) for step in THIN_STEPS if wanted <= step), "always")

    @property
    def half_at(self) -> str:
        """The frame width at or below which every other label stands alone.

        This says the half knowable here, how wide the labels want the frame;
        a container query (figures.css) says whether the card is that narrow.
        """
        return self._step(self._frame_px(self.categories))

    @property
    def ends_at(self) -> str:
        """The frame width at or below which even every other label touches,
        so only the first and last, which say the range, stand."""
        return self._step(self._frame_px(self.categories[::2]))

    @property
    def gutter(self) -> float:
        """Where the plot starts, as a share of the drawing.

        The y-axis labels sit in the strip left of it, and a share scales with
        the drawing so the first date label clears the bottom tick on a phone.
        """
        # From `plot_left` rather than the module constant, so a chart given a
        # non-standard plot reports the gutter it actually has.
        return self.plot_left / self.width * 100

    @property
    def legend_keys(self) -> tuple[LegendKey, ...]:
        """Each series as its legend's key, in its place in the palette."""

        return tuple(LegendKey(mark=f"swatch-key series-{series.slot}", label=series.label) for series in self.series)

    @property
    def table_headings(self) -> tuple[str, ...]:
        """The data table's value columns, one per series."""
        return tuple(_table_heading(series.label, self.unit) for series in self.series)

    @property
    def table_rows(self) -> tuple[ChartTableRow, ...]:
        """The data table's rows, each value written as its tooltip writes it."""
        return tuple(
            ChartTableRow(
                row.label,
                tuple(_format_table_value(value, self.unit) for value in row.values),
            )
            for row in self.rows
        )

    @property
    def axis_x(self) -> tuple[PlacedLabel, ...]:
        return tuple(PlacedLabel(item.x / self.width * 100, item.label) for item in self.categories)

    @property
    def axis_y(self) -> tuple[PlacedLabel, ...]:
        return tuple(PlacedLabel(item.y / self.height * 100, item.label) for item in self.ticks)

    @property
    def axis_unit(self) -> str:
        return axis_words(self.unit)

    @property
    def plot_share(self) -> float:
        """The plot's width, as a share of the drawing: a bar chart's labels
        divide it into the columns its bars stand in."""
        return (self.plot_right - self.plot_left) / self.width * 100

    @property
    def bottom_row(self) -> float:
        """Where the plot ends and its category labels begin, as a share of the drawing's height."""
        return self.plot_bottom / self.height * 100

    @property
    def below_plot(self) -> float:
        return 100 - self.bottom_row

    @property
    def top_row(self) -> float:
        """Where the axis's unit and a line's mark labels stand: on the plot's
        top edge, which they clear upward (figures.css)."""
        return self.plot_top / self.height * 100


@display(kw_only=True)
class StackedBarChart(Chart):
    """Quantities that add up, on a zero-based axis."""

    series: tuple[ChartSeries, ...]
    bars: tuple[ChartBar, ...]
    stacked: ClassVar[bool] = True

    @override
    def _label_chars(self, label: str) -> int:
        """A bar's label wraps within its bar's column, so its longest word is
        what must fit there."""
        return longest_run(label)


@display
class LinePoint:
    """One reading, placed."""

    x: float
    y: float
    value: float
    label: str
    tooltip: str = ""


@display
class LineSeries:
    """One line, already projected into the plot's coordinates."""

    label: str
    slot: SeriesColor
    path: str
    points: tuple[LinePoint, ...]
    # A fitted line through the same points, drawn dashed. Optional because a
    # trend is a claim: it belongs on a series where the direction is the
    # question, and nowhere else.
    trend: str = ""

    # Past this many points a dot on each reads as a beaded line rather than
    # as readings; the line carries the shape and the hover targets the values.
    DOT_LIMIT = 24

    @property
    def dotted(self) -> bool:
        return len(self.points) <= self.DOT_LIMIT


@display
class LineMark:
    """A vertical rule at a date: the day something began."""

    x: float
    label: str


@display(kw_only=True)
class LineChart(Chart):
    """A measure over time, on an axis fitted to the measure.

    For anything that varies around a level, where `stacked_bar_chart`'s
    zero-based axis would draw a run's 140 to 160 bpm as identical bars. Where
    its axis sits comes from `Chart`; this declares only what a line has and a
    bar does not.
    """

    series: tuple[LineSeries, ...]
    marks: tuple[LineMark, ...]
    ends_last: ClassVar[bool] = True

    @property
    def axis_marks(self) -> tuple[PlacedLabel, ...]:
        """Each mark's label over its rule, as a share of the drawing, read
        inward at an edge; marks whose labels would print over one another on
        a phone-wide drawing share one, over the rightmost."""

        placed: list[PlacedLabel] = []
        for mark in sorted(self.marks, key=lambda mark: mark.x):
            at = mark.x / self.width * 100
            anchor = "end" if at >= 100 else "start" if at <= 0 else "middle"
            if placed:
                last = placed[-1]
                ahead = len(last.label) * {"start": 1, "middle": 0.5, "end": 0}[last.anchor]
                behind = len(mark.label) * {"start": 0, "middle": 0.5, "end": 1}[anchor]
                if at - last.at < (ahead + behind + 1) * MARK_CHAR:
                    placed[-1] = PlacedLabel(at, f"{last.label}, {mark.label}", anchor)
                    continue
            placed.append(PlacedLabel(at, mark.label, anchor))
        return tuple(placed)


# How much room a date label needs beside its neighbor. "Aug 14" is about
# forty pixels at the axis size, and two of them closer than this print over
# one another rather than beside each other.
LABEL_GAP = 52.0
# The share of a phone-wide drawing one character of a mark's label takes.
MARK_CHAR = 2.2


type DatedPoints = tuple[tuple[date, float], ...]
type DatedSeries = tuple[str, DatedPoints, SeriesColor]


def line_chart(
    title: str,
    description: str,
    series: tuple[DatedSeries, ...],
    *,
    unit: str,
    marks: tuple[tuple[date, str], ...] = (),
    trend: bool = False,
    minimum: float | None = None,
    maximum: float | None = None,
    steps: Mapping[date, str] | None = None,
) -> LineChart:
    """Dated readings as lines, on an axis fitted to what they actually are.

    Each series is `(label, ((date, value), ...), slot)`. Dates rather than
    positions: readings are not evenly spaced, and plotting against index
    silently restates a month's gap as one step. `steps` names the events
    whose sequence is the question (releases, two on one day among them),
    each by the instant its readings are dated by: each is one step after
    the one before, and the axis, a point and the data say its name.
    """
    if steps and trend:
        # A line fitted against steps would claim a rate per event, not per day.
        raise ValueError("A chart of steps draws no trend.")
    cleaned = tuple((label, tuple(sorted(points)), slot) for label, points, slot in series if points)
    _check_line_slots([slot for _, _, slot in cleaned])
    every = [value for _, points, _ in cleaned for _, value in points]
    if len(every) < 2:
        return LineChart(
            title=title,
            description=description,
            unit=unit,
            series=(),
            ticks=(),
            categories=(),
            marks=(),
            rows=(),
            empty=True,
        )
    days = [day for _, points, _ in cleaned for day, _ in points]
    # Fitted to the data's own range, so the variation is the drawing. A fitted
    # axis exaggerates small movements, which is why the range is printed on
    # the axis and the numbers stay in the table underneath.
    plot = DatePlot(min(days), max(days), fitted_range(every, minimum, maximum), names=steps or {})
    return LineChart(
        title=title,
        description=description,
        unit=unit,
        series=tuple(_placed_line(item, plot, unit=unit, trend=trend) for item in cleaned),
        ticks=plot.axis.ticks(unit, plot.y),
        categories=plot.categories(),
        marks=tuple(LineMark(plot.x(day), label) for day, label in marks if plot.holds(day)),
        rows=_dated_rows(cleaned, plot),
        empty=False,
    )


def _check_line_slots(slots: list[SeriesColor]) -> None:
    """Refuse two lines drawn in one color."""
    if len(set(slots)) != len(slots):
        # The slot is the color. Two series sharing one draws a legend with
        # the same swatch twice and two indistinguishable lines under it,
        # a chart that looks finished and cannot be read. Caught here because
        # it is invisible in the data and only shows up on the rendered page.
        raise ValueError(f"Chart series must not share a color slot: {sorted(map(str, slots))}.")


@dataclass(frozen=True)
class DatePlot:
    """Where a dated reading lands in the plot: days across, or with
    ``names`` its place among the named steps, and the fitted range up."""

    first_day: date
    last_day: date
    axis: Axis
    names: Mapping[date, str] = field(default_factory=dict)

    @cached_property
    def order(self) -> tuple[date, ...]:
        return tuple(sorted(self.names))

    def said(self, day: date) -> str:
        """A reading's step by its name, else its day."""

        return self.names.get(day) or date_format(day)

    @property
    def span(self) -> int:
        return max(1, len(self.order) - 1 if self.order else (self.last_day - self.first_day).days)

    def x(self, day: date) -> float:
        across = self.order.index(day) if self.order else (day - self.first_day).days
        return PLOT_LEFT + PLOT_WIDTH * (across / self.span)

    def holds(self, day: date) -> bool:
        return day in self.order if self.order else self.first_day <= day <= self.last_day

    def y(self, value: float) -> float:
        return PLOT_TOP + PLOT_HEIGHT * (1 - (value - self.axis.low) / (self.axis.high - self.axis.low))

    def stamps(self) -> list[date]:
        """The days the axis labels: six at most, always ending on the last day."""
        # Six labels at most: a date every few pixels is a smear, not an axis.
        every = max(1, (self.span + 1) // 5)
        if self.order:
            stamps = list(self.order[::every])
        else:
            stamps = []
            cursor = self.first_day
            while cursor <= self.last_day:
                stamps.append(cursor)
                cursor += timedelta(days=every)
        if stamps[-1] == self.last_day:
            return stamps
        # The last day is always labeled (it is the one an eye goes to) but
        # stepping from the first rarely lands on it, so the step before it can
        # fall a couple of days short and the two labels print on top of each
        # other. Whichever of the pair is not the last day gives way. The last
        # label ends at its point (figures.css), so the one before it needs
        # half a label more.
        while len(stamps) > 1 and self.x(self.last_day) - self.x(stamps[-1]) < LABEL_GAP * 1.5:
            stamps.pop()
        stamps.append(self.last_day)
        return stamps

    def categories(self) -> tuple[ChartCategory, ...]:
        """The labeled days, placed."""
        # Day and month where the chart covers less than a year, month and year
        # where it covers more. "Sep 15" across six years of history reads as a
        # single year, which hides the thing the chart is for.
        stamp = "%b %Y" if (self.last_day - self.first_day).days > 400 else "%b %-d"
        # Readings timed within one day stamp it twice; the later stamp stands.
        labeled = {self.names.get(day) or f"{day:{stamp}}": day for day in self.stamps()}
        return tuple(ChartCategory(self.x(day), label) for label, day in labeled.items())


def _placed_line(series: DatedSeries, plot: DatePlot, *, unit: str, trend: bool) -> LineSeries:
    """One series' readings projected into the plot, as a path and its points."""
    label, points, slot = series
    placed = tuple(
        LinePoint(
            x=plot.x(day),
            y=plot.y(value),
            value=value,
            label=plot.said(day),
            tooltip=str(dotted(plot.said(day), f"{label}: {_format_reading(value, unit)}")),
        )
        for day, value in points
    )
    path = " ".join(f"{'M' if index == 0 else 'L'} {p.x:.1f} {p.y:.1f}" for index, p in enumerate(placed))
    return LineSeries(
        label=label,
        slot=slot,
        path=path,
        points=placed,
        trend=_trend_path(points, plot.x, plot.y) if trend else "",
    )


def _dated_rows(series: tuple[DatedSeries, ...], plot: DatePlot) -> tuple[ChartRow, ...]:
    """The data table: one row per day any series has a reading, zero where one has none."""
    dated: dict[date, dict[str, float]] = {}
    for label, points, _ in series:
        for day, value in points:
            dated.setdefault(day, {})[label] = value
    return tuple(
        ChartRow(
            plot.said(day),
            tuple(dated[day].get(label, 0.0) for label, _, _ in series),
        )
        for day in sorted(dated)
    )


def _trend_path(points: DatedPoints, place_x: Callable[[date], float], place_y: Callable[[float], float]) -> str:
    """A least-squares line across the plot, or nothing when it cannot be fit."""
    if len(points) < 3:
        return ""
    xs = [float(day.toordinal()) for day, _ in points]
    ys = [float(value) for _, value in points]
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    variation = sum((x - x_mean) ** 2 for x in xs)
    if variation == 0:
        return ""
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True)) / variation
    intercept = y_mean - slope * x_mean
    first, last = points[0][0], points[-1][0]
    return (
        f"M {place_x(first):.1f} {place_y(intercept + slope * first.toordinal()):.1f} "
        f"L {place_x(last):.1f} {place_y(intercept + slope * last.toordinal()):.1f}"
    )


# What a calendar day can be. "planned" is a commitment not yet due; "missed"
# is one whose day has passed. They are separate states because they call for
# opposite reactions, and a single hollow ring for both makes the plan look
# broken on any mid-week check.
CALENDAR_STATES = frozenset({"done", "missed", "planned", "empty"})


@display
class CalendarDay:
    """One day: what the plan asked for, and what actually happened.

    `slots` are ChartSeries slot numbers, so a filled dot takes the same color
    as that series' band in the chart beside it. The shared vocabulary is the
    point: "green is strength" has to mean the same thing in both, or reading
    them together is worse than reading either alone.
    """

    when: date
    state: str = "empty"
    slots: tuple[SeriesSlot, ...] = ()
    detail: str = ""
    # Whether the plan asked for this day, kept separately from `state` so a
    # completed day can still say whether it was scheduled or extra.
    planned: bool = False
    # A day outside the window, rendered as a spacer so the weekday columns
    # line up. Alignment is what makes the grid readable as weeks at all.
    filler: bool = False

    def __post_init__(self) -> None:
        _one_of("CalendarDay state", self.state, CALENDAR_STATES)
        if self.state in ("missed", "planned") and not self.planned:
            raise ValueError(f"A {self.state!r} day is by definition planned; set planned=True.")


@display
class ActivityCalendar:
    """Plan against execution, day by day, laid out as weeks.

    A chart answers how much and a cadence strip answers whether, per week.
    This answers *when*, which days the plan asks for, which were kept, and
    which were not. None of that survives aggregation into a weekly bar: four
    sessions crammed into a weekend and four spread across the week produce
    the same bar and are not the same training.
    """

    title: str
    description: str
    weeks: tuple[tuple[CalendarDay, ...], ...]
    series: tuple[ChartSeries, ...] = ()
    # The period being shown, e.g. "May 2026". A calendar without one asks the
    # reader to infer the month from the date numbers, which they cannot do
    # when the grid spans two.
    period_label: str = ""
    # Paging. Blank means this surface does not offer it: a composed overview
    # shows the current period and links to the domain for the rest.
    previous_url: str = ""
    next_url: str = ""
    # Jump back to the period the data ends in. Blank when already there.
    current_url: str = ""

    def __post_init__(self) -> None:
        for week in self.weeks:
            if len(week) != 7:
                raise ValueError(
                    f"A calendar week needs 7 days for the columns to line up; "
                    f"got {len(week)}. Pad the ends with filler days."
                )

    @property
    def legend_keys(self) -> tuple[LegendKey, ...]:
        """Each series as a dot, as its days mark it, then the mark of a day missed."""

        keys = tuple(LegendKey(mark=f"swatch series-{series.slot}", label=series.label) for series in self.series)
        return (*keys, LegendKey(mark="swatch calendar-dot is-missed", label="Missed")) if keys else ()

    def _count(self, state: str) -> int:
        return sum(1 for week in self.weeks for day in week if day.state == state)

    @property
    def done(self) -> int:
        return self._count("done")

    @property
    def missed(self) -> int:
        return self._count("missed")

    @property
    def kept(self) -> str:
        """Planned days kept, as "n/m": blank when nothing has come due.

        Counts only days the plan asked for and whose day has passed. Unplanned
        training is real work and shows as a filled dot, but crediting it here
        would let extra sessions paper over a schedule that is not being kept;
        counting days still ahead would make every Monday look like a failure.
        """
        kept = sum(1 for week in self.weeks for day in week if day.planned and day.state == "done")
        due = kept + self.missed
        return f"{kept}/{due}" if due else ""


@display
class PlannedDay:
    """One weekday in a recurring plan.

    Several things can be scheduled on the same day (a run and a lift) so
    marks are a tuple of ChartSeries slots rather than one flag. `note` names
    what the day is for when the dot alone does not say it.
    """

    label: str
    full_label: str
    slots: tuple[SeriesSlot, ...] = ()
    note: str = ""
    detail: str = ""

    @property
    def planned(self) -> bool:
        return bool(self.slots)


@display
class PlanNote:
    label: str
    value: str


@display
class WeekPlan:
    """The recurring shape of a week: what is scheduled, on which days.

    Distinct from an ActivityCalendar, which records what happened on real
    dates. This is the commitment those dates get judged against, and it is
    worth stating on its own: a plan that lives only in the operator's head
    cannot be compared to anything.
    """

    title: str
    days: tuple[PlannedDay, ...]
    notes: tuple[PlanNote, ...] = ()
    url: str = ""

    def __post_init__(self) -> None:
        if len(self.days) != 7:
            raise ValueError(f"A week plan needs 7 days; got {len(self.days)}.")


@display
class DomainOverview:
    """One plugin's useful contribution to a cross-domain surface.

    The domain owns readings and interpretation and HQ the rendering, so adding
    a domain changes nothing in the composer. It carries no insights: a display
    surface truncates, so "this needs a decision" goes only through the
    domain's finding rules, which the host keeps complete and ordered.
    """

    description: str
    url: str
    kpis: tuple[Kpi, ...]
    charts: tuple[StackedBarChart, ...] = ()
    calendars: tuple[ActivityCalendar, ...] = ()
    timeline: tuple[TimelineItem, ...] = ()
    # The window every KPI shares, such as "Latest 4 weeks". Said once beside
    # the domain's name rather than repeated in each label.
    period: str = ""


def stacked_bar_chart(
    title: str,
    description: str,
    labels: tuple[str, ...],
    series: tuple[ChartSeries, ...],
    *,
    unit: str,
    maximum: float | None = None,
) -> StackedBarChart:
    """Project raw series into one accessible, dependency-free SVG contract.

    ``maximum`` is the axis top in place of the data's largest total, for
    scales that are known rather than observed; either rounds out to a step.
    """
    _check_stacked_series(labels, series)
    totals = tuple(sum(item.values[index] for item in series) for index in range(len(labels)))
    # A caller that knows the scale says so. Shares of a whole always run to
    # 100, and letting the axis round up to 150 leaves a third of the plot
    # permanently empty and makes a full bar look like a partial one.
    axis = round_axis(0.0, maximum or max(totals, default=0.0))
    scale_max = axis.high
    column = PLOT_WIDTH / max(len(labels), 1)
    bar_width = min(34.0, column * 0.62)
    lefts = tuple(PLOT_LEFT + index * column + (column - bar_width) / 2 for index in range(len(labels)))
    bars = tuple(
        bar
        for index, label in enumerate(labels)
        for bar in _stacked_column(
            label,
            tuple(float(item.values[index]) for item in series),
            series,
            x=lefts[index],
            width=bar_width,
            scale_max=scale_max,
            unit=unit,
        )
    )
    ticks = axis.ticks(unit, lambda value: PLOT_TOP + PLOT_HEIGHT - (value / scale_max) * PLOT_HEIGHT)
    rows = tuple(
        ChartRow(label, tuple(float(item.values[index]) for item in series)) for index, label in enumerate(labels)
    )
    return StackedBarChart(
        title=title,
        description=description,
        unit=unit,
        series=series,
        bars=bars,
        ticks=ticks,
        categories=tuple(ChartCategory(x + bar_width / 2, label) for x, label in zip(lefts, labels, strict=True)),
        rows=rows,
        empty=not any(totals),
        width=STANDARD_SVG,
        plot_right=PLOT_LEFT + PLOT_WIDTH,
    )


def _check_stacked_series(labels: tuple[str, ...], series: tuple[ChartSeries, ...]) -> None:
    """Refuse series a stacked bar cannot draw: misaligned, or not a quantity."""
    if any(len(item.values) != len(labels) for item in series):
        raise ValueError("Every chart series must align with the category labels.")
    if any(value < 0 or not math.isfinite(value) for item in series for value in item.values):
        raise ValueError("Chart values must be finite and non-negative.")


def _stacked_column(
    label: str,
    values: tuple[float, ...],
    series: tuple[ChartSeries, ...],
    *,
    x: float,
    width: float,
    scale_max: float,
    unit: str,
) -> list[ChartBar]:
    """One category's bars, each series' value stacked on the ones before it."""
    bars = []
    stacked = 0.0
    for item, value in zip(series, values, strict=True):
        height = (value / scale_max) * PLOT_HEIGHT if scale_max else 0.0
        stacked += height
        bars.append(
            ChartBar(
                x=x,
                y=PLOT_TOP + PLOT_HEIGHT - stacked,
                width=width,
                height=height,
                value=value,
                label=item.label,
                slot=item.slot,
                tooltip=str(dotted(label, f"{item.label}: {_format_reading(value, unit)}")),
            )
        )
    return bars
