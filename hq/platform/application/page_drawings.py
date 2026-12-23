"""The drawings a page's body holds beside its charts (``page_body.charted``),
each made from what it draws. One that is a card of its own is a part of the
page, and one that is not stands in a section."""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from .pieces import Partial
from .tables import Piece

if TYPE_CHECKING:
    from hq.domains.jobs.models import Job

    from .activity_calendar import ActivityCalendar, WeekPlan
    from .cadence_chart import Cadence
    from .card_items import Insight
    from .ui import LineChart, StackedBarChart


def month_drawn(calendar: ActivityCalendar) -> Piece:
    """A month of a plan against what was done, in a card its title heads."""

    return Piece(Partial.ACTIVITY_CALENDAR, {"calendar": calendar}, words=calendar.title)


def week_drawn(plan: WeekPlan) -> Piece:
    """The week a plan repeats, in a card its title heads."""

    return Piece(Partial.WEEK_PLAN, {"plan": plan}, words=plan.title)


def tabbed(heading: str, charts: Iterable[LineChart | StackedBarChart], group: str) -> Piece:
    """Charts of one thing, one shown at a time; ``group`` tells its tabs from another set's on the page."""

    return Piece(Partial.CHART_TABS, {"charts": tuple(charts), "group": group, "heading": heading}, heading)


def strip_drawn(cadence: Cadence) -> Piece:
    """Whether one thing was kept up, period by period, for the section about it."""

    return Piece(Partial.CADENCE, {"cadence": cadence}, words=cadence.tally)


def insights_drawn(label: str, items: Iterable[Insight], *, level: int = 2) -> Piece:
    """Readings that need interpreting, a card each, their titles at heading
    ``level``: 2 under the page's own title, 3 in a section."""

    return Piece(Partial.INSIGHT_GRID, {"items": tuple(items), "label": label, "level": level}, words=label)


def job_drawn(job: Job) -> Piece:
    """A running job and what it is doing, followed until it ends, in a card of its own."""

    return Piece(Partial.JOB_PROGRESS, {"job": job}, words=job.label)
