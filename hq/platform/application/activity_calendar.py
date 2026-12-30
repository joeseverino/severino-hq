"""The month a plan is judged against, day by day, and the week it repeats.

``hq_sdk.ui`` exports these beside the charts; they are kept here so what a
day can be, and the legend that names what its days draw, are in one module.
"""

from dataclasses import KW_ONLY
from datetime import date
from typing import TYPE_CHECKING

from .display_words import display
from .drawings import LegendKey, SeriesSlot
from .labels import capfirst

if TYPE_CHECKING:
    from .ui import ChartSeries

# What a calendar day can be, its ringed states in the legend's order. "planned"
# is a commitment not yet due; "missed" is one whose day has passed. They call
# for opposite reactions, so each draws a ring of its own. "no-data" is a day its
# source does not reach, so nothing says what happened on it.
RINGED = ("planned", "missed")
CALENDAR_STATES = frozenset({"done", "empty", "no-data", *RINGED})
# The states whose names are no words a screen reader could say of a day.
_STATE_WORDS = {"empty": "nothing logged", "no-data": "no data"}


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
    _: KW_ONLY
    slots: tuple[SeriesSlot, ...] = ()
    detail: str = ""
    # Whether the plan asked for this day, kept separately from `state` so a
    # completed day can still say whether it was scheduled or extra.
    planned: bool = False
    # A day outside the window, rendered as a spacer so the weekday columns
    # line up. Alignment is what makes the grid readable as weeks at all.
    filler: bool = False

    def __post_init__(self) -> None:
        if self.state not in CALENDAR_STATES:
            raise ValueError(
                f"CalendarDay state must be one of {', '.join(sorted(CALENDAR_STATES))}; got {self.state!r}."
            )
        if self.ring and not self.planned:
            raise ValueError(f"A {self.state!r} day is by definition planned; set planned=True.")

    @property
    def ring(self) -> str:
        """The state the day draws as a ring, or blank."""

        return self.state if self.state in RINGED else ""

    @property
    def said(self) -> str:
        """What a screen reader says of the day: its detail, else its state."""

        return self.detail or _STATE_WORDS.get(self.state, self.state)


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
    _: KW_ONLY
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
        """Each mark the days draw, and only those: a series' dot, then each ring."""

        slots, rings = {slot for day in self._days for slot in day.slots}, {day.ring for day in self._days}
        return (
            *(
                LegendKey(mark=f"swatch series-{each.slot}", label=each.label)
                for each in self.series
                if each.slot in slots
            ),
            *(
                LegendKey(mark=f"swatch calendar-dot is-{ring}", label=capfirst(ring))
                for ring in RINGED
                if ring in rings
            ),
        )

    @property
    def _days(self) -> tuple[CalendarDay, ...]:
        return tuple(day for week in self.weeks for day in week)

    def _count(self, state: str) -> int:
        return sum(1 for day in self._days if day.state == state)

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
        Blank too while a planned day has no data, since the count would claim
        the month without it.
        """
        if any(day.planned and day.state == "no-data" for day in self._days):
            return ""
        kept = sum(1 for day in self._days if day.planned and day.state == "done")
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
    _: KW_ONLY
    note: str = ""
    detail: str = ""

    @property
    def planned(self) -> bool:
        return bool(self.slots)


@display
class PlanNote:
    label: str
    value: str
    _: KW_ONLY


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
    _: KW_ONLY
    notes: tuple[PlanNote, ...] = ()
    url: str = ""

    def __post_init__(self) -> None:
        if len(self.days) != 7:
            raise ValueError(f"A week plan needs 7 days; got {len(self.days)}.")
