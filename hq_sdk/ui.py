"""For an extension's pages: the view models and charts the host's shared templates draw."""

from hq.platform.application.absence import (
    DoesNotApply,
    NoneHeld,
    Summed,
    Unreadable,
    summed,
)
from hq.platform.application.activity_calendar import ActivityCalendar, CalendarDay, PlannedDay, PlanNote, WeekPlan
from hq.platform.application.cadence_chart import (
    Cadence,
    CadenceMatrix,
    CadenceRow,
    CadenceWeek,
)
from hq.platform.application.card_items import (
    Badge,
    Counted,
    Insight,
    Kpi,
    ListRow,
    RowTitle,
    Timeline,
    TimelineItem,
)
from hq.platform.application.display_words import Code
from hq.platform.application.drawings import SERIES_SLOTS, AllocationBar, SeriesColor, SeriesSlot, Share, Trend
from hq.platform.application.labels import dotted, say
from hq.platform.application.moments import (
    Span,
    days_away,
    span,
    when,
    when_day,
    when_exact,
    when_range,
)
from hq.platform.application.path_chart import PathChart, PathMarker, PathScale, PathSegment
from hq.platform.application.quoted import Quoted
from hq.platform.application.tone import Phrase, Tone, TonedChoices
from hq.platform.application.ui import (
    ChartCategory,
    ChartSeries,
    DomainOverview,
    LineChart,
    LinePoint,
    StackedBarChart,
    counted,
    ended,
    line_chart,
    measured,
    stacked_bar_chart,
)

__all__ = [
    "SERIES_SLOTS",
    "ActivityCalendar",
    "AllocationBar",
    "Badge",
    "Cadence",
    "CadenceMatrix",
    "CadenceRow",
    "CadenceWeek",
    "CalendarDay",
    "ChartCategory",
    "ChartSeries",
    "Code",
    "Counted",
    "DoesNotApply",
    "DomainOverview",
    "Insight",
    "Kpi",
    "LineChart",
    "LinePoint",
    "ListRow",
    "NoneHeld",
    "PathChart",
    "PathMarker",
    "PathScale",
    "PathSegment",
    "Phrase",
    "PlanNote",
    "PlannedDay",
    "Quoted",
    "RowTitle",
    "SeriesColor",
    "SeriesSlot",
    "Share",
    "Span",
    "StackedBarChart",
    "Summed",
    "Timeline",
    "TimelineItem",
    "Tone",
    "TonedChoices",
    "Trend",
    "Unreadable",
    "WeekPlan",
    "counted",
    "days_away",
    "dotted",
    "ended",
    "line_chart",
    "measured",
    "say",
    "span",
    "stacked_bar_chart",
    "summed",
    "when",
    "when_day",
    "when_exact",
    "when_range",
]
