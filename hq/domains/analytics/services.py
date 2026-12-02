"""What the site earned, and which published thing earned it.

The controller reads Cloudflare and posts what it found; this records it and
answers every surface in HQ that asks. Matching a requested path to what HQ
publishes there (``location_of``) turns "this path was requested 412 times"
into "that writeup was read 412 times", the reason this exists beside
Cloudflare's own dashboard.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from hq.domains.analytics.contracts import (
    BACKFILL_DAYS,
    MAX_QUERY_DAYS,
    REFRESH_DAYS,
    completed_window,
)
from hq.domains.analytics.models import AnalyticsCoverage, AnalyticsSite, RumDaily, VitalsDaily
from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.absence import Unreadable
from hq.platform.application.cadence import sweep_interval
from hq.platform.application.card_items import Answer
from hq.platform.application.derivations import clock, holds_until
from hq.platform.application.display_words import Code
from hq.platform.application.freshness import freshness
from hq.platform.application.moments import Span, stamp_day
from hq.platform.application.projection import page_of
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import measured
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission
lazy from hq.platform.application.projection import iso

# The window the analytics page opens on. A day, because the question that
# brings someone to this page is "what is happening", and a four-week average is
# the wrong shape for it: yesterday's spike disappears into it entirely.
DEFAULT_WINDOW_DAYS = 1

# What a content section means by "views". Deliberately not the above: a
# writeup published last spring earns its traffic over months, and a day's
# figure beside it would say almost every writeup is worth nothing.
CONTENT_TRAFFIC_DAYS = 28

# Why a content item has no count: it has no address, or its site is not measured.
NOT_PUBLISHED = Unreadable("not published")
NOT_MEASURED = Unreadable("its site is not measured")


def location_of(url: str) -> tuple[str, str]:
    """The measured host and path for one published URL.

    A path is only unique inside a host. Keeping both parts here prevents a
    writeup at ``example.com/about/`` inheriting traffic from another measured
    site that happens to publish ``/about/`` too.
    """

    if not url:
        return "", ""
    parsed = urlparse(url.strip())
    host = normalized_hostname(parsed.hostname or "")
    return host, parsed.path or "/"


def path_of(url: str) -> str:
    """The request path a published URL would be requested as.

    Cloudflare reports what the browser asked for, so this keeps the trailing
    slash rather than tidying it away: the site serves one form and redirects
    the other, and a normalization here would silently match a path that never
    gets requested. Location parsing lives in one place; path-only consumers
    derive their view from it.
    """

    return location_of(url)[1]


# ----- Recording -------------------------------------------------------------


# What a reported row and a reported day of vitals carry besides their grain,
# named as the columns they are stored in.
_ROW_COLUMNS = ("pageviews", "visits", "sample_interval")
_VITALS_COLUMNS = (
    "largest_contentful_paint_ms",
    "interaction_to_next_paint_ms",
    "first_contentful_paint_ms",
    "time_to_first_byte_ms",
    "cumulative_layout_shift",
    "lcp_good",
    "lcp_needs_improvement",
    "lcp_poor",
    "inp_good",
    "inp_needs_improvement",
    "inp_poor",
    "cls_good",
    "cls_needs_improvement",
    "cls_poor",
    "sample_interval",
)


def _restate(model: Any, grain: tuple[str, ...], columns: tuple[str, ...], rows: dict) -> None:
    """Store ``rows``, one per grain: a new one is inserted, and one already
    stored takes ``columns`` and the moment it was restated and keeps the rest.

    One statement per batch, by the unique constraint on ``grain``.
    """

    model.objects.bulk_create(
        list(rows.values()),
        update_conflicts=True,
        unique_fields=grain,
        # ``observed_at`` is set on every write, so a restated day says when.
        update_fields=(*columns, "observed_at"),
    )


def _restate_rows(site: AnalyticsSite, reported: list[dict[str, Any]]) -> int:
    """Store one site's reported counts; how many were taken."""

    taken = 0
    rows: dict[tuple[Any, ...], RumDaily] = {}
    for row in reported:
        day = stamp_day(row["date"])
        value = row["value"].strip()
        # A count with no day or no value has no grain to be stored at.
        if not day or not value:
            continue
        taken += 1
        # A grain reported twice is stored as the report last said it.
        rows[(day, row["dimension"], value)] = RumDaily(
            site=site,
            date=day,
            dimension=row["dimension"],
            value=value,
            **{column: row[column] for column in _ROW_COLUMNS},
        )
    _restate(RumDaily, ("site", "date", "dimension", "value"), _ROW_COLUMNS, rows)
    return taken


def _restate_vitals(site: AnalyticsSite, reported: list[dict[str, Any]]) -> int:
    """Store one site's reported days of vitals; how many were taken."""

    taken = 0
    days: dict[date, VitalsDaily] = {}
    for reading in reported:
        day = stamp_day(reading["date"])
        if not day:
            continue
        taken += 1
        days[day] = VitalsDaily(site=site, date=day, **{column: reading[column] for column in _VITALS_COLUMNS})
    _restate(VitalsDaily, ("site", "date"), _VITALS_COLUMNS, days)
    return taken


@transaction.atomic
def record_analytics(
    payload: dict[str, Any],
    *,
    admitted: Admitted,
) -> dict[str, Any]:
    """Store one controller's reading of every site it can see.

    Accumulates rather than replaces, unlike every other controller report: a
    day of traffic that happened should not stop having happened because the
    window moved past it. ``payload`` is the contract's ``AnalyticsReadings``,
    which the bridge holds every report to before this runs.
    """

    # Sites are keyed by their tag, not by controller, so the admission is
    # only checked.
    admission(admitted)
    recorded = {"sites": 0, "coverage": 0, "rows": 0, "vitals": 0}
    for entry in payload["sites"]:
        site_tag = entry["site_tag"].strip()
        host = normalized_hostname(entry["host"])
        connection_ref = entry["connection_ref"][:100]
        if not site_tag or not host:
            continue
        site, _ = AnalyticsSite.objects.update_or_create(
            connection_ref=connection_ref,
            site_tag=site_tag,
            defaults={
                "host": host[:255],
            },
        )
        recorded["sites"] += 1

        start = stamp_day(entry["start"])
        end = stamp_day(entry["end"])
        if start and end and start <= end and (end - start).days < MAX_QUERY_DAYS:
            covered = [
                AnalyticsCoverage(site=site, date=start + timedelta(days=offset))
                for offset in range((end - start).days + 1)
            ]
            AnalyticsCoverage.objects.bulk_create(covered, ignore_conflicts=True)
            recorded["coverage"] += len(covered)

        # Only the days reported are touched, each restated at its unique
        # grain, so replaying a sweep, or an older one, never doubles a day.
        recorded["rows"] += _restate_rows(site, entry["rows"])
        recorded["vitals"] += _restate_vitals(site, entry["vitals"])

    return {"ok": True, "recorded": recorded, "observed_at": iso(timezone.now())}


# ----- Reading ---------------------------------------------------------------


def _window(days: int) -> tuple[date, date]:
    """The requested number of completed days, ending yesterday.

    The provider deliberately excludes today because a partial day reads as a
    collapse every morning. Readers use the same boundary, which holds a
    derivation's answer until the next UTC day begins.
    """

    day = clock().astimezone(UTC).date()
    holds_until(datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC))
    return completed_window(days, today=day)


def analytics_plan(sites: list[dict[str, Any]]) -> dict[str, Any]:
    """The exact bounded window the controller should read for each site.

    Coverage is emitted by successful provider reads, including real zeroes.
    Missing days therefore describe work rather than traffic. A new site gets
    a quarter; a complete site refreshes three completed days; a hole reopens
    the smallest rolling span that fills it. One provider request may restate
    already-covered days, which the unique storage grain makes idempotent.
    """

    identities = tuple(
        sorted({(item["connection_ref"][:100], item["site_tag"].strip()) for item in sites if item["site_tag"].strip()})
    )
    end = _window(1)[1]
    target_start = end - timedelta(days=BACKFILL_DAYS - 1)
    covered: dict[tuple[str, str], set[date]] = {identity: set() for identity in identities}
    for connection_ref, site_tag, day in AnalyticsCoverage.objects.filter(
        date__gte=target_start,
        date__lte=end,
    ).values_list("site__connection_ref", "site__site_tag", "date"):
        identity = (connection_ref, site_tag)
        if identity in covered:
            covered[identity].add(day)

    windows = []
    for connection_ref, site_tag in identities:
        missing = [
            target_start + timedelta(days=offset)
            for offset in range(BACKFILL_DAYS)
            if target_start + timedelta(days=offset) not in covered[(connection_ref, site_tag)]
        ]
        start = min(missing) if missing else end - timedelta(days=REFRESH_DAYS - 1)
        windows.append(
            {
                "connection_ref": connection_ref,
                "site_tag": site_tag,
                "start": iso(start),
                "end": iso(end),
                "reason": "backfill" if missing else "refresh",
            }
        )
    return {"ok": True, "windows": windows}


def coverage_summary(*, days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    """How much of a requested window HQ can honestly answer."""

    start, end = _window(days)
    site_count = AnalyticsSite.objects.count()
    expected = site_count * days
    covered = AnalyticsCoverage.objects.filter(date__gte=start, date__lte=end).count()
    missing = max(expected - covered, 0)
    return {
        "start": start,
        "end": end,
        "sites": site_count,
        "covered_days": covered,
        "expected_days": expected,
        "missing_days": missing,
        "complete": bool(site_count) and missing == 0,
    }


# The breakdowns whose values are Cloudflare's own identifiers for a country,
# a device type, a browser or an operating system: shown as it sends them, in
# code, never worded as a sentence.
IDENTIFIED = frozenset(
    (RumDaily.Dimension.COUNTRY, RumDaily.Dimension.DEVICE, RumDaily.Dimension.BROWSER, RumDaily.Dimension.OS)
)


def breakdown(dimension: str, *, days: int = DEFAULT_WINDOW_DAYS, limit: int | None = 50) -> list[dict[str, Any]]:
    """One breakdown over a window, biggest first, every row of it with no ``limit``.

    Summed across days rather than read per day, because a window is the
    question: "which pages did well this month" is not answered by twenty-eight
    separate answers to "which pages did well on the 3rd".
    """

    start, end = _window(days)
    rows = (
        RumDaily.objects.filter(dimension=dimension, date__gte=start, date__lte=end)
        .values("value")
        .annotate(pageviews=Sum("pageviews"), visits=Sum("visits"))
        .order_by("-pageviews", "value")[:limit]
    )
    kind = Code if dimension in IDENTIFIED else str
    return [{**row, "value": kind(row["value"])} for row in rows]


def _traffic_for_locations(
    locations: set[tuple[str, str]], *, days: int = DEFAULT_WINDOW_DAYS
) -> dict[tuple[str, str], dict[str, int]]:
    """Traffic for exact published locations in one bounded query.

    The caller supplies the locations it can render. That keeps attribution at
    its real ``(host, path)`` grain and avoids loading an estate's entire path
    history merely to annotate one page of content.
    """

    locations = {(host.lower(), path) for host, path in locations if host and path}
    if not locations:
        return {}
    hosts = {host for host, _ in locations}
    paths = {path for _, path in locations}
    start, end = _window(days)
    rows = (
        RumDaily.objects.filter(
            site__host__in=hosts,
            dimension=RumDaily.Dimension.PATH,
            value__in=paths,
            date__gte=start,
            date__lte=end,
        )
        .values("site__host", "value")
        .annotate(pageviews=Sum("pageviews"), visits=Sum("visits"))
    )
    return {
        key: {"pageviews": row["pageviews"], "visits": row["visits"]}
        for row in rows
        if (key := (row["site__host"].lower(), row["value"])) in locations
    }


def traffic_for_hosts(hosts: set[str], *, days: int = DEFAULT_WINDOW_DAYS) -> dict[str, dict[str, int]]:
    """Traffic for whole hosts in one bounded query.

    The host-grain sibling of :func:`_traffic_for_locations`. A service in HQ
    *is* a hostname, and an observed connection target is one too, so a host
    is the key the rest of HQ already names these things by.
    """

    hosts = {normalized_hostname(host) for host in hosts if host and host.strip()}
    if not hosts:
        return {}
    start, end = _window(days)
    rows = (
        RumDaily.objects.filter(
            site__host__in=hosts,
            # One dimension, as in ``site_totals``: a row exists once per
            # dimension, so summing them all would count each visit six times.
            dimension=RumDaily.Dimension.PATH,
            date__gte=start,
            date__lte=end,
        )
        .values("site__host")
        .annotate(
            pageviews=Sum("pageviews"),
            visits=Sum("visits"),
            sample_interval=Max("sample_interval"),
        )
    )
    return {
        row["site__host"].lower(): {
            "pageviews": row["pageviews"] or 0,
            "visits": row["visits"] or 0,
            # Carried rather than hidden, as everywhere else: a figure
            # extrapolated from one beacon in ten is a different claim to a count.
            "sample_interval": row["sample_interval"] or 1,
        }
        for row in rows
        if row["site__host"]
    }


def measured_path_count(*, days: int = DEFAULT_WINDOW_DAYS) -> int:
    """How many site-local paths were measured in the window."""

    start, end = _window(days)
    return (
        RumDaily.objects.filter(dimension=RumDaily.Dimension.PATH, date__gte=start, date__lte=end)
        .values("site_id", "value")
        .distinct()
        .count()
    )


def attach_traffic(items, *, days: int = CONTENT_TRAFFIC_DAYS):
    """Give each content list item what its published URL earned, in two queries.

    Sets each item's ``pageviews`` in place, so a page of a list read keeps
    its rows and their order. A page of a measured site nobody visited has
    zero; one HQ cannot count says why, so nobody looking is never a zero.
    """

    items = list(items)
    if not items:
        return items
    locations = {location_of(item["published_url"]) for item in items}
    traffic = _traffic_for_locations(locations, days=days)
    sites = {
        site.lower()
        for site in AnalyticsSite.objects.filter(host__in={host for host, _path in locations if host}).values_list(
            "host", flat=True
        )
    }
    for item in items:
        host, path = location_of(item["published_url"])
        measured = traffic.get((host, path))
        if not host:
            item["pageviews"] = NOT_PUBLISHED
        elif host not in sites:
            item["pageviews"] = NOT_MEASURED
        else:
            item["pageviews"] = measured["pageviews"] if measured else 0
    return items


def item_traffic(published_url: str, *, days: int = CONTENT_TRAFFIC_DAYS) -> dict[str, Any]:
    """The traffic of the item published at ``published_url``, and its recent days for a trend.

    Answers the question the detail page is actually for: not "how did the site
    do" but "did anyone read this". Returns ``measured: False`` rather than
    zeros when the path was never seen, because an item published yesterday and
    an item nobody opens are different facts and a 0 says the wrong one.
    """

    host, path = location_of(published_url)
    if not host or not path:
        return {
            "path": "",
            "measured": False,
            "pageviews": 0,
            "visits": 0,
            "days": days,
        }

    start, end = _window(days)
    rows = list(
        RumDaily.objects.filter(
            dimension=RumDaily.Dimension.PATH,
            site__host=host,
            value=path,
            date__gte=start,
            date__lte=end,
        )
        .values("date")
        .annotate(pageviews=Sum("pageviews"), visits=Sum("visits"))
        .order_by("date")
    )
    return {
        "path": path,
        "measured": bool(rows),
        "pageviews": sum(row["pageviews"] for row in rows),
        "visits": sum(row["visits"] for row in rows),
        "days": days,
        "series": rows,
    }


def vitals_summary(*, days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    """Core Web Vitals pass rates over the window.

    Buckets are summed before dividing, which is why they are stored as counts:
    averaging each day's pass rate would weigh a day with two visits the same
    as a day with two hundred.
    """

    start, end = _window(days)
    totals = VitalsDaily.objects.filter(date__gte=start, date__lte=end).aggregate(
        **{
            f"{metric}_{bucket}": Sum(f"{metric}_{bucket}")
            for metric in ("lcp", "inp", "cls")
            for bucket in ("good", "needs_improvement", "poor")
        }
    )
    summary = {}
    for metric in ("lcp", "inp", "cls"):
        good = totals.get(f"{metric}_good") or 0
        total = good + (totals.get(f"{metric}_needs_improvement") or 0)
        total += totals.get(f"{metric}_poor") or 0
        summary[metric] = {
            "good": good,
            "total": total,
            # None, not zero. No samples is not a 0% pass rate, and a page that
            # renders it as one reports a failure that was never measured.
            "rate": round(good / total, 3) if total else None,
            "percent": round(good * 100 / total, 1) if total else None,
            # The 75% line is what "passes Core Web Vitals" means. Decided here
            # so every surface draws the same threshold.
            "passing": (good / total >= 0.75) if total else None,
        }
        if total:
            share = Phrase(measured(good * 100 / total, "%", -1), Tone.GOOD if good / total >= 0.75 else Tone.ATTENTION)
            summary[metric]["said"] = Answer(share, (f"{good} of {measured(total, 'good')}",))
    return summary


def latest_reading() -> date | None:
    """The most recent day any site reported, or None before the first sweep."""

    return RumDaily.objects.order_by("-date").values_list("date", flat=True).first()


def last_observed_at():
    """When the controller last wrote a reading, not what day it was about.

    Two different questions, and the page needs this one. "Last reading 28 Aug"
    reads as stale on the 28th; "read 40 seconds ago" is what says the number in
    front of you is current. The controller re-reads on its own cadence, so the
    honest thing is to show when it last did rather than offer a button that
    duplicates its timer.
    """

    return RumDaily.objects.order_by("-observed_at").values_list("observed_at", flat=True).first()


def site_totals(*, days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    """Headline numbers for the window, and how far they can be trusted."""

    start, end = _window(days)
    totals = RumDaily.objects.filter(dimension=RumDaily.Dimension.PATH, date__gte=start, date__lte=end).aggregate(
        pageviews=Sum("pageviews"),
        visits=Sum("visits"),
        sample_interval=Max("sample_interval"),
    )
    return {
        "pageviews": totals.get("pageviews") or 0,
        "visits": totals.get("visits") or 0,
        "start": start,
        "end": end,
        "days": days,
        # Carried, not hidden. A figure extrapolated from one beacon in ten is
        # still the best number available, and is a different claim than a count.
        # Different sites can be sampled differently. Carry the least precise
        # interval so the aggregate never claims stronger evidence than any
        # number included in it.
        "sample_interval": totals.get("sample_interval") or 1,
    }


# Windows an operator can ask for, with what to call each. A fixed set rather
# than a free number because the question is always "now, or this quarter",
# an arbitrary day count is a filter nobody tunes and every surface has to
# validate. A day is spelled "24 hours" because that is what it answers.
#
# 90 is the widest offered: the account refuses a single query wider than
# 13w2d, so a 184-day window is a request Cloudflare rejects rather than a
# reading anyone can get.
WINDOWS = ((1, "Last 24 hours"), (7, "7 days"), (28, "28 days"), (90, "90 days"))

WINDOW_DAYS = tuple(days for days, _ in WINDOWS)

# The breakdowns the overview shows, in the order it shows them. Ordered by how
# often the answer changes what you do: what people read first, how they got
# there, then who they are.
OVERVIEW_DIMENSIONS = (
    RumDaily.Dimension.PATH,
    RumDaily.Dimension.REFERRER,
    RumDaily.Dimension.COUNTRY,
    RumDaily.Dimension.DEVICE,
    RumDaily.Dimension.BROWSER,
    RumDaily.Dimension.OS,
)


def _with_share(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each row as ``partials/_share_list.html`` draws it: its label, its
    figure and its size relative to the largest.

    Relative to the biggest row rather than to the total, because the bar is
    there to compare rows with each other. Against a total, a breakdown with a
    long tail renders as a row of slivers that all look the same.
    """

    largest = max((row["pageviews"] for row in rows), default=0)
    return [
        {
            "label": row["value"],
            "code": isinstance(row["value"], Code),
            "figure": f"{row['pageviews']:,}",
            "share": round(row["pageviews"] * 100 / largest, 1) if largest else 0,
        }
        for row in rows
    ]


def overview(*, days: int = DEFAULT_WINDOW_DAYS, limit: int = 12) -> dict[str, Any]:
    """Everything the analytics page shows, assembled once.

    The page is a delivery adapter over this: it chooses no numbers and joins
    nothing, so the CLI and the API can ask the same question and get the same
    answer.
    """

    days = days if days in WINDOW_DAYS else DEFAULT_WINDOW_DAYS
    totals = site_totals(days=days)
    measured_paths = measured_path_count(days=days)
    coverage = coverage_summary(days=days)
    return {
        "kpis": (
            {
                "label": "Page views",
                "value": f"{totals['pageviews']:,}",
                "detail": Span(timedelta(days=days)),
                "is_zero": not totals["pageviews"],
            },
            {
                "label": "Visits",
                "value": f"{totals['visits']:,}",
                "detail": "",
                "is_zero": not totals["visits"],
            },
            {
                "label": "Different pages viewed",
                "value": f"{measured_paths:,}",
                "detail": "",
                "is_zero": not measured_paths,
            },
        ),
        "totals": totals,
        "coverage": coverage,
        "days": days,
        "windows": [{"days": option, "label": label, "current": option == days} for option, label in WINDOWS],
        "sites": list(AnalyticsSite.objects.all()),
        "latest": latest_reading(),
        # Recorded with each sweep, so judged by the sweep's cadence.
        "reading": freshness("", last_observed_at()),
        "sweep_seconds": int(sweep_interval().total_seconds()),
        "vitals": vitals_summary(days=days),
        "breakdowns": [
            {
                "dimension": dimension,
                "label": RumDaily.Dimension(dimension).label,
                "rows": _with_share(breakdown(dimension, days=days, limit=limit)),
            }
            for dimension in OVERVIEW_DIMENSIONS
        ],
    }


def list_analytics(*, dimension: str | None = None, days: int = DEFAULT_WINDOW_DAYS, limit: int = 50) -> dict[str, Any]:
    """One breakdown as a machine-readable collection.

    The same numbers the page shows, in the shape every registered resource
    returns, so the API, the MCP and the search box read this rather than
    re-deriving it. Defaults to pages, which is the breakdown anything asking
    "how is the site doing" wants first.
    """

    dimension = dimension or RumDaily.Dimension.PATH
    if dimension not in RumDaily.Dimension.values:
        raise ValueError(
            f"Unknown dimension {dimension!r}; expected one of {', '.join(sorted(RumDaily.Dimension.values))}."
        )
    window = site_totals(days=days)
    coverage = coverage_summary(days=days)
    return {
        **page_of(
            breakdown(dimension, days=days, limit=None),
            limit,
            each=lambda row: {
                "dimension": dimension,
                "value": row["value"],
                "pageviews": row["pageviews"],
                "visits": row["visits"],
            },
        ),
        "days": days,
        "start": iso(window["start"]),
        "end": iso(window["end"]),
        # Carried into the machine surface for the same reason it is on the
        # page: a consumer that treats an extrapolation as a count will
        # eventually publish it as one.
        "sample_interval": window["sample_interval"],
        "coverage": {key: iso(value) if isinstance(value, date) else value for key, value in coverage.items()},
    }


__all__ = [
    "BACKFILL_DAYS",
    "CONTENT_TRAFFIC_DAYS",
    "DEFAULT_WINDOW_DAYS",
    "MAX_QUERY_DAYS",
    "OVERVIEW_DIMENSIONS",
    "REFRESH_DAYS",
    "WINDOWS",
    "WINDOW_DAYS",
    "analytics_plan",
    "attach_traffic",
    "breakdown",
    "coverage_summary",
    "last_observed_at",
    "latest_reading",
    "list_analytics",
    "location_of",
    "measured_path_count",
    "overview",
    "path_of",
    "record_analytics",
    "site_totals",
    "vitals_summary",
]
