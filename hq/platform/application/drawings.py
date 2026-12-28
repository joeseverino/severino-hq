"""What a figure may be drawn as, beside being said.

A ``Fact`` takes one drawing or none: dots for a part of a whole, a trend for
recent readings, or an ``AllocationBar``, the parts of one whole as one bar.
``hq_sdk.ui`` hands these to extensions.
"""

import math
from dataclasses import KW_ONLY
from typing import ClassVar, Literal, get_args

from .display_words import display
from .labels import dotted
from .tone import Tone
lazy from .ui import measured

# A color of the series palette, which charts, allocations and their legends share.
type SeriesSlot = Literal[1, 2, 3, 4, 5]
SERIES_SLOTS: tuple[SeriesSlot, ...] = get_args(SeriesSlot.__value__)
# A series' color: a slot of the palette, or where each series is a state (done,
# under way, not started) the tone that state's words are drawn in, so a chart
# of states and the words beside it share their colors (``.series-<tone>``).
type SeriesColor = SeriesSlot | Tone


@display(kw_only=True)
class LegendKey:
    """One key of a drawing's legend (``partials/_chart_legend.html``): its
    mark's classes and its name, and for a part of a whole its figure (in
    ``tone`` when one is given), its share and the page it leads to."""

    mark: str
    label: str
    figure: str = ""
    tone: Tone | Literal[""] = ""
    share: str = ""
    url: str = ""

    @property
    def said(self) -> str:
        """Its name and its share, one line."""

        return str(dotted(self.label, self.share))


@display
class Dot:
    """One of the things a figure counts: a machine among the machines.

    Named so it can be pointed at: what it says when hovered, and where it
    leads when it is a thing with a page of its own. A filled one is drawn in
    ``tone``, how the thing itself stands: neutral where nothing checks it. An
    empty ring is one that is not there, such as a machine that is away, or a
    run that failed.
    """

    filled: bool
    tip: str = ""
    url: str = ""
    tone: Tone = Tone.GOOD

    @property
    def rank(self) -> int:
        """Its place among those of a whole: the healthy, those that need a
        reader, the worst first, the empty, then those nothing checks."""

        return (Tone.GOOD, Tone.SERIOUS, Tone.ATTENTION, None, Tone.NEUTRAL).index(self.tone if self.filled else None)


@display
class Dots:
    """A part of a whole, drawn as one dot each beside the value.

    "5 of 5" is then seen rather than read. The words stay in the figure's
    note: dots that only repeat them are decoration and are not announced,
    and dots that lead somewhere are links and are.
    """

    dots: tuple[Dot, ...]
    # Drawn in the order given, as a history is, oldest first; otherwise the
    # healthy ones lead, as a part of a whole reads (``Dot.rank``).
    ordered: bool = False

    kind: ClassVar[str] = "dots"

    @classmethod
    def of(cls, filled: int, whole: int) -> Dots:
        """``filled`` of ``whole``, when the parts are a count and nothing more."""

        if not 0 <= filled <= whole:
            raise ValueError("Dots.of needs 0 <= filled <= whole.")
        return cls(tuple(Dot(filled=index < filled) for index in range(whole)))

    @property
    def shown(self) -> tuple[Dot, ...]:
        """Every dot, in the order drawn: a history's as given; of a whole, by ``Dot.rank``."""

        return self.dots if self.ordered else tuple(sorted(self.dots, key=lambda dot: dot.rank))

    @property
    def drawn(self) -> tuple[tuple[Dot, int], ...]:
        """Each dot as drawn, with how many dots a row must hold for it to be drawn: beside a value
        a run holds two rows (``partials/_dots.html``), so the dots kept are those that need a
        reader, then the empty, the healthy, those nothing checks last, and of a history the latest."""

        shown = self.shown
        if self.ordered:
            kept = list(range(len(shown) - 1, -1, -1))
        else:
            kept = sorted(range(len(shown)), key=lambda at: (1, 2, 3, 0, 4).index(shown[at].rank))
        needs = {at: rank // 2 + 1 for rank, at in enumerate(kept)}
        return tuple((dot, needs[at]) for at, dot in enumerate(shown))

    @property
    def links(self) -> bool:
        """Whether a dot leads somewhere, so the figure cannot itself be one link."""

        return any(dot.url for dot in self.shown)


@display
class Trend:
    """A figure's recent readings, oldest first, drawn as a line beside it.

    A direction, beside the value or under it where the card is narrow; the
    figure and its note still carry the numbers. ``tips`` says what each reading is when pointed at, in
    the domain's own words (its date, its amount); without them a point names
    its bare number.
    """

    values: tuple[float, ...]
    tips: tuple[str, ...] = ()
    _: KW_ONLY

    kind: ClassVar[str] = "trend"
    # A line has no part that leads anywhere.
    links: ClassVar[bool] = False
    # The line's box, in the units the template's viewBox is drawn in.
    WIDTH: ClassVar[int] = 100
    HEIGHT: ClassVar[int] = 24
    INSET: ClassVar[int] = 2

    def __post_init__(self) -> None:
        if self.tips and len(self.tips) != len(self.values):
            raise ValueError("Trend tips must name every reading in values.")

    @property
    def marks(self) -> tuple[dict[str, str | bool], ...]:
        """Each reading placed in the line's box, with the strip that answers for it.

        A point on a line this small is too fine to aim at, so a reading
        answers anywhere in the strip of the box nearest to it. Fewer than two
        readings is no line: one point drawn as a chart claims a direction
        nobody observed.
        """

        if len(self.values) < 2:
            return ()
        low, high = min(self.values), max(self.values)
        step = self.WIDTH / (len(self.values) - 1)
        reach = self.HEIGHT - 2 * self.INSET
        marks: list[dict[str, str | bool]] = []
        for index, value in enumerate(self.values):
            x = index * step
            left = max(0.0, x - step / 2)
            # A flat series sits on the middle of the box rather than its floor.
            level = (value - low) / (high - low) if high > low else 0.5
            marks.append(
                {
                    "x": f"{x:.1f}",
                    "y": f"{self.INSET + reach * (1 - level):.1f}",
                    "left": f"{left:.1f}",
                    "width": f"{min(self.WIDTH, x + step / 2) - left:.1f}",
                    "tip": self.tips[index] if self.tips else f"{value:g}",
                    "latest": index == len(self.values) - 1,
                }
            )
        return tuple(marks)

    @property
    def points(self) -> str:
        """The line as SVG polyline points; empty when there is no line to draw."""

        return " ".join(f"{mark['x']},{mark['y']}" for mark in self.marks)


@display
class Share:
    """One part of an ``AllocationBar``: what it is, how much, and its color slot.

    ``value`` is the part's own amount; the allocation divides it by the sum
    of every part, so a caller hands over the amounts it already has. A bar
    drawn with its legend shows ``detail`` (the amount as the page says it),
    in ``tone`` when one is given, and links the row to ``url``.
    """

    label: str
    value: float
    slot: SeriesColor
    _: KW_ONLY
    url: str = ""
    detail: str = ""
    tone: Tone | Literal[""] = ""


@display
class AllocationBar:
    """Parts of one whole as a single bar, each as wide as its share.

    Drawn by the host (``partials/_allocation.html``) from the shares alone,
    so a page writes no width of its own. ``label`` names the whole for a
    screen reader, which hears each part's label and share after it.
    """

    label: str
    parts: tuple[Share, ...]
    _: KW_ONLY

    kind: ClassVar[str] = "allocation"
    # The narrowest a part with any value is drawn, as a share of the bar, so
    # a sliver still shows; the widest part gives up what that takes.
    FLOOR: ClassVar[float] = 0.5

    def __post_init__(self) -> None:
        if any(part.value < 0 or not math.isfinite(part.value) for part in self.parts):
            raise ValueError("AllocationBar values must be finite and non-negative.")

    @property
    def drawn(self) -> tuple[dict[str, float | SeriesColor], ...]:
        """Each part with a value, placed: where it starts and how wide it is, in percent."""

        whole = sum(part.value for part in self.parts)
        shown = [part for part in self.parts if part.value > 0]
        if not whole:
            return ()
        widths = [max(self.FLOOR, part.value / whole * 100) for part in shown]
        widest = widths.index(max(widths))
        widths[widest] -= sum(widths) - 100
        at = 0.0
        drawn: list[dict[str, float | SeriesColor]] = []
        for part, width in zip(shown, widths, strict=True):
            drawn.append({"slot": part.slot, "at": round(at, 4), "width": round(width, 4)})
            at += width
        return tuple(drawn)

    @property
    def legend_keys(self) -> tuple[LegendKey, ...]:
        """Each part with a value as its legend's key, with its share of the whole as a percent."""

        whole = sum(part.value for part in self.parts)
        return tuple(
            LegendKey(
                mark=f"swatch-key series-{part.slot}",
                label=part.label,
                figure=part.detail,
                tone=part.tone,
                share=measured(part.value * 100 / whole, "%", 0),
                url=part.url,
            )
            for part in self.parts
            if part.value > 0
        )

    @property
    def links(self) -> bool:
        """Whether a part leads somewhere, so a figure drawn with the bar cannot itself be one link."""

        return any(key.url for key in self.legend_keys)

    @property
    def spoken(self) -> str:
        """The bar as a screen reader hears it: the whole, then each part and its share."""

        heard = ", ".join(f"{key.label} {key.share}" for key in self.legend_keys)
        return f"{self.label}: {heard}" if heard else self.label
