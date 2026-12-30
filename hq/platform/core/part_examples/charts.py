"""The chart parts' examples: a line, a month, a cadence and a week's plan."""

from datetime import UTC, date, datetime, timedelta
from typing import Literal

from hq.platform.core.template_parts import Example
lazy from hq.platform.application.activity_calendar import ActivityCalendar, CalendarDay, PlannedDay, PlanNote, WeekPlan
lazy from hq.platform.application.cadence_chart import Cadence, CadenceMatrix, CadenceRow, CadenceWeek
lazy from hq.platform.application.drawings import SERIES_SLOTS
lazy from hq.platform.application.moments import when_day
lazy from hq.platform.application.tone import Tone
lazy from hq.platform.application.ui import ChartSeries, LineChart, StackedBarChart, line_chart, stacked_bar_chart

# The first day of the week every chart's readings start on.
WEEK = date(2026, 1, 5)


def readings(
    title: str,
    lede: str,
    *names: str,
    unit: str = "min/km",
    marks: tuple[tuple[date, str], ...] = (),
    days: int = 7,
) -> LineChart:
    """A line chart of a run of daily readings, a week unless ``days`` says, one line for each name."""

    return line_chart(
        title,
        lede,
        tuple(
            (name, tuple((WEEK + timedelta(days=day), float((day * slot) % 5 + slot + 3)) for day in range(days)), slot)
            for slot, name in zip(SERIES_SLOTS[: len(names)], names, strict=True)
        ),
        unit=unit,
        marks=marks,
    )


def weeks(title: str, lede: str) -> StackedBarChart:
    """A stacked bar chart of four weeks, two kinds in each."""

    return stacked_bar_chart(
        title,
        lede,
        ("Week 1", "Week 2", "Week 3", "Week 4"),
        (ChartSeries("Running", (3, 4, 2, 5), 1), ChartSeries("Strength", (1, 2, 2, 1), 2)),
        unit="min",
    )


def matrix() -> CadenceMatrix:
    """Three things over the same six weeks, one a link with a line about it."""

    states: dict[str, Literal["hit", "miss", "no-data"]] = {"x": "hit", "-": "miss", ".": "no-data"}

    def marked(*marks: str) -> tuple[CadenceWeek, ...]:
        return tuple(
            CadenceWeek(label, states[mark], detail=f"Week of {label}")
            for label, mark in zip(("Jan 5", "Jan 12", "Jan 19", "Jan 26", "Feb 2", "Feb 9"), marks, strict=True)
        )

    return CadenceMatrix(
        ("Jan 5", "Jan 12", "Jan 19", "Jan 26", "Feb 2", "Feb 9"),
        (
            CadenceRow("Example run", marked("x", "x", "-", "x", "x", "x"), url="/example/run/", detail="3 a week"),
            CadenceRow("Example lift", marked("x", "-", ".", "x", "-", "x")),
            CadenceRow("An example habit with a name long enough to wrap", marked("-", "-", "x", "x", "x", "-")),
        ),
    )


# A period done twice, then one nothing is known about.
CADENCE_MARK = Example(
    '{% include "partials/_cadence_mark.html" with week=done %}{% include "partials/_cadence_mark.html" with week=unknown %}',
    lambda: {
        "done": CadenceWeek("Jan 5", "hit", count=2, detail="Week of Jan 5"),
        "unknown": CadenceWeek("Jan 12", "no-data"),
    },
)


def _month(*kinds: str, ahead: int = 0, known: int = 4) -> ActivityCalendar:
    """A month of plan against what was done, paged, with its period: each Friday
    of the plan missed, or, with weeks ``ahead`` still to come, every day due
    kept and those ahead planned. A day done is drawn in each of ``kinds`` in turn,
    and no day past the first ``known`` weeks holds data."""

    def day(at: int, weekday: int) -> CalendarDay:
        when = WEEK + timedelta(days=at * 7 + weekday)
        if at >= known:
            return CalendarDay(when, "no-data", detail="No data", planned=weekday in (0, 2, 4))
        if weekday not in (0, 2, 4):
            return CalendarDay(when)
        if at >= 4 - ahead:
            return CalendarDay(when, "planned", planned=True)
        if weekday == 4 and not ahead:
            return CalendarDay(when, "missed", planned=True)
        return CalendarDay(when, "done", slots=(SERIES_SLOTS[(at + weekday) % len(kinds)],), planned=True)

    return ActivityCalendar(
        "Example training",
        "Planned days against what was done.",
        tuple(tuple(day(at, weekday) for weekday in range(7)) for at in range(4)),
        series=tuple(ChartSeries(kind, (), slot) for slot, kind in zip(SERIES_SLOTS, kinds, strict=False)),
        period_label="January 2026",
        previous_url="/example/?month=2025-12",
        next_url="/example/?month=2026-02",
        current_url="/example/",
    )


# Shares of the largest, ranked: a whole row, a sliver, and a label long
# enough to wrap on a phone.
SHARES = (
    ("/", 1204),
    ("/example/articles/an-example-article-with-a-path-long-enough-to-wrap/", 312),
    ("/example/about/", 4),
)

# Each chart partial, its head a section's: the heading, the line under it,
# and its legend or a month's controls beside them; its data a folded section
# in its frame.
CHART = Example(
    context=lambda: {"chart": readings("Example pace", "Example readings over a week, two of them.", "Easy", "Hard")}
)
# Releases one step apart, each named by its commit: two on one day, and a
# week with none closing to one step, the last marked twice, its labels one.
RELEASED = tuple(
    datetime(2026, 1, day, hour, tzinfo=UTC) for day, hour in ((5, 9), (6, 9), (6, 15), (9, 11), (16, 10), (17, 12))
)
CHART_STATES = {
    "steps": Example(
        '{% include "partials/_chart.html" %}',
        lambda: {
            "chart": line_chart(
                "Example memory",
                "Example readings once each release went live.",
                (("Memory", tuple(zip(RELEASED, (72.0, 74.0, 71.0, 73.0, 85.0, 83.0), strict=True)), 1),),
                unit="MB",
                marks=((RELEASED[-1], "fffffff"), (RELEASED[-1], "40 pages")),
                steps={at: f"{index:x}" * 7 for index, at in enumerate(RELEASED, 10)},
            )
        },
    ),
    # Series that are states, each in the tone its words take: done, under
    # way and not started.
    "toned": Example(
        '{% include "partials/_chart.html" %}',
        lambda: {
            "chart": stacked_bar_chart(
                "Example credits by term",
                "Example credits each term holds, by how they stand.",
                ("Fall", "Spring", "Summer", "Fall"),
                (
                    ChartSeries("Completed", (6, 6, 0, 0), Tone.GOOD),
                    ChartSeries("In progress", (0, 0, 3, 0), Tone.ATTENTION),
                    ChartSeries("Not started", (0, 0, 3, 6), Tone.NEUTRAL),
                ),
                unit="credits",
            )
        },
    ),
    # More terms than a narrow card holds side by side, as the card beside
    # another draws them: each label wraps in its column, then thins.
    "crowded": Example(
        '<div style="inline-size: 340px; max-inline-size: 100%">{% include "partials/_chart.html" %}</div>',
        lambda: {
            "chart": stacked_bar_chart(
                "Example credits by term",
                "",
                tuple(f"{season} {year}" for year in (2025, 2026, 2027) for season in ("Spring", "Summer", "Fall")),
                (ChartSeries("Credits", (3, 3, 6, 3, 3, 3, 3, 3, 5), 1),),
                unit="credits",
            )
        },
    ),
    # A quarter's weeks, each labeled by its first day as pages write a day
    # (a no-break space inside it), in a card two to a row hold: the labels
    # thin once a day no longer fits its column.
    "weekly": Example(
        '<div style="inline-size: 520px; max-inline-size: 100%">{% include "partials/_chart.html" %}</div>',
        lambda: {
            "chart": stacked_bar_chart(
                "Example minutes each week",
                "",
                tuple(when_day(WEEK + timedelta(weeks=week)) for week in range(12)),
                (ChartSeries("Minutes", (90, 120, 60, 150, 90, 30, 120, 180, 90, 60, 120, 150), 1),),
                unit="min",
            )
        },
    ),
}
ACTIVITY_CALENDAR = Example(context=lambda: {"calendar": _month("Example running")})
ACTIVITY_CALENDAR_STATES = {
    # Half a month to come and nothing missed: its rings are the plan ahead, and the legend says so.
    "planned": Example(
        '{% include "partials/_activity_calendar.html" %}',
        lambda: {"calendar": _month("Example running", ahead=2)},
    ),
    # Three kinds and the missed ring, the legend a training month draws: the count
    # of days kept beside it keeps its line.
    "kinds": Example(
        '{% include "partials/_activity_calendar.html" %}',
        lambda: {"calendar": _month("Example running", "Example cycling", "Example strength")},
    ),
    # Its source ended halfway: no ring past it, and no count of days kept.
    "ended": Example(
        '{% include "partials/_activity_calendar.html" %}',
        lambda: {"calendar": _month("Example running", known=2)},
    ),
}
# Whether a thing happened, week by week: hits, a miss, a week counted more
# than once, one nothing is known of, and a run up to now.
CADENCE = Example(
    context=lambda: {
        "cadence": Cadence(
            "Example stretching",
            "Each week it happened at least once.",
            (
                CadenceWeek("Jan 5", "hit", detail="Week of Jan 5: once"),
                CadenceWeek("Jan 12", "miss", detail="Week of Jan 12: not done"),
                CadenceWeek("Jan 19", "no-data"),
                CadenceWeek("Jan 26", "hit", count=3, detail="Week of Jan 26: 3 times"),
                CadenceWeek("Feb 2", "hit", detail="Week of Feb 2: once"),
                CadenceWeek("Feb 9", "hit", count=2, detail="Week of Feb 9: twice"),
            ),
        )
    }
)
# The days of a week a thing is planned for: two on one day, a day with its
# note, the notes under the week and the link that changes it.
WEEK_PLAN = Example(
    context=lambda: {
        "plan": WeekPlan(
            "Example week",
            (
                PlannedDay("M", "Monday", (1,), detail="Example run"),
                PlannedDay("T", "Tuesday"),
                PlannedDay("W", "Wednesday", (1, 2), note="Long", detail="Example run and example lift"),
                PlannedDay("T", "Thursday"),
                PlannedDay("F", "Friday", (2,), detail="Example lift"),
                PlannedDay("S", "Saturday", (1,), note="Easy", detail="Example run"),
                PlannedDay("S", "Sunday"),
            ),
            notes=(PlanNote("Example runs", "3 a week"), PlanNote("Example lifts", "2 a week")),
            url="/example/plan/",
        )
    }
)
CHART_TABS = Example(
    context=lambda: {
        "charts": (readings("Example pace", "A week of pace.", "Pace"), weeks("Example load", "Load by week.")),
        "group": "example",
        "heading": "Example training",
    }
)
