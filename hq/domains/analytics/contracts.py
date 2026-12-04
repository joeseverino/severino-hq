"""Pure analytics boundaries shared by HQ and its provider adapter."""

from datetime import date, timedelta
from typing import Annotated, Literal, TypedDict

from django.utils import timezone
from pydantic import Field

from hq.platform.application.json_schemas import MESSAGE, POINTER, Day

# Cloudflare's widest accepted query is 13w2d. HQ backfills a quarter on first
# sight, then keeps the last few completed days warm so late provider updates
# restate rather than strand a day. These are transport-neutral policy: HQ
# plans with them and the provider adapter validates against the same values.
MAX_QUERY_DAYS = 93
BACKFILL_DAYS = 90
REFRESH_DAYS = 3


def completed_window(days: int, *, today: date | None = None) -> tuple[date, date]:
    """Return the most recent ``days`` whole UTC dates, never a partial today."""

    current = today or timezone.now().date()
    end = current - timedelta(days=1)
    return end - timedelta(days=max(days, 1) - 1), end


@MESSAGE
class AnalyticsSiteIdentity(TypedDict):
    connection_ref: str
    site_tag: str


@MESSAGE
class AnalyticsWindow(TypedDict):
    connection_ref: str
    site_tag: str
    start: Day
    end: Day
    reason: Literal["backfill", "refresh"]


@MESSAGE
class AnalyticsPlan(TypedDict):
    ok: bool
    windows: list[AnalyticsWindow]


# A count of days or samples, which is never negative.
Count = Annotated[int, Field(ge=0)]
# A 75th percentile in milliseconds, null when there were no samples.
Percentile = Annotated[int | None, POINTER, Field(ge=0)]


@MESSAGE
class AnalyticsRow(TypedDict):
    """One day's count for one value of one breakdown."""

    dimension: Literal["path", "referrer", "country", "device", "browser", "os"]
    value: Annotated[str, Field(max_length=512)]
    date: Annotated[str | None, POINTER]
    pageviews: Count
    visits: Count
    sample_interval: Annotated[int, Field(ge=1)]


@MESSAGE
class AnalyticsVitals(TypedDict):
    """One day's site-wide Core Web Vitals."""

    date: Annotated[str | None, POINTER]
    sample_interval: Annotated[int, Field(ge=1)]
    cumulative_layout_shift: Annotated[float | None, POINTER, Field(json_schema_extra={"x-go-type": "float64"})]
    largest_contentful_paint_ms: Percentile
    """p75 in milliseconds; null when there were no samples."""
    interaction_to_next_paint_ms: Percentile
    """p75 in milliseconds; null when there were no samples."""
    first_contentful_paint_ms: Percentile
    """p75 in milliseconds; null when there were no samples."""
    time_to_first_byte_ms: Percentile
    """p75 in milliseconds; null when there were no samples."""
    lcp_good: Count
    lcp_needs_improvement: Count
    lcp_poor: Count
    inp_good: Count
    inp_needs_improvement: Count
    inp_poor: Count
    cls_good: Count
    cls_needs_improvement: Count
    cls_poor: Count


@MESSAGE
class AnalyticsSiteReading(TypedDict):
    """One site's traffic and vitals over whole UTC days, start to end inclusive."""

    site_tag: str
    host: str
    connection_ref: str
    start: Day
    end: Day
    rows: list[AnalyticsRow]
    vitals: list[AnalyticsVitals]


@MESSAGE
class AnalyticsReadings(TypedDict):
    """One controller's reading of every analytics site it can see (record_analytics)."""

    sites: list[AnalyticsSiteReading]
