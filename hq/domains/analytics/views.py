"""The analytics page. A delivery adapter and nothing else.

Every number here is computed in ``services``; this chooses the
window, asks once, and says what it answered.
"""

from datetime import timedelta
from functools import cached_property
from typing import Any, override

from django.views.generic import TemplateView

from hq.domains.analytics.models import RumDaily
from hq.domains.analytics.services import DEFAULT_WINDOW_DAYS, WINDOWS, overview
from hq.platform.application.countries import country_name
from hq.platform.application.labels import plural
from hq.platform.application.moments import Span, when_range
from hq.platform.application.page_body import Band, Choice, Empty, Section, Switch
from hq.platform.application.pages import PageMixin
from hq.platform.application.short_lists import shares
from hq.platform.application.tables import Cell, Fact
from hq.platform.application.ui import counted, ended
from hq.platform.application.url_query import with_query

# Each vital by the name a reader knows it by, its abbreviation after it.
VITAL_NAMES = {"lcp": "Loading (LCP)", "inp": "Responsiveness (INP)", "cls": "Layout shift (CLS)"}


class AnalyticsOverviewView(PageMixin, TemplateView):
    page_title = "Analytics"
    # Visits are read by an action of the Cloudflare API connection, not a reading.
    page_reads = ("cloudflare_api",)

    @cached_property
    def found(self) -> dict[str, Any]:
        try:
            return overview(days=int(self.request.GET.get("days", DEFAULT_WINDOW_DAYS)))
        except ValueError:
            # An unreadable window is the default window, not an error page.
            # The value comes from a link, and a mistyped one should still show
            # the operator their traffic.
            return overview()

    @override
    def status(self):
        """The window the readings cover, how they were sampled and how old they are."""

        found = self.found
        if not found["recorded"]:
            return ()
        totals, coverage, sampled = found["totals"], found["coverage"], found["totals"]["sample_interval"]
        return (
            when_range(totals["start"], totals["end"]),
            f"estimated from 1 in {counted(sampled, 'visit')}" if sampled > 1 else None,
            Cell.reading(reading=found["reading"]) if found["reading"].said else None,
            f"{coverage['covered_days']} of {Span(timedelta(days=coverage['expected_days']))} read so far, the rest still loading"
            if coverage["expected_days"] and not coverage["complete"]
            else None,
        )

    @override
    def body(self):
        found = self.found
        if not found["recorded"]:
            return (Empty("No visits recorded yet."),)
        # Page speed is three rates or, with no visit measured, one sentence.
        measured = any(metric["percent"] is not None for metric in found["vitals"].values())
        return (
            Switch(
                "Reporting window",
                tuple(
                    Choice(label, with_query("", {"days": days}), current=days == found["days"])
                    for days, label in WINDOWS
                ),
            ),
            Section("Traffic", Band(found["kpis"], size="large")),
            *(
                Section(
                    each["label"],
                    shares(
                        each["label"],
                        ((_name(each["dimension"], row["value"]), row["pageviews"]) for row in each["rows"]),
                    )
                    if each["rows"]
                    # A visit may name none of it, as a direct one names no referrer.
                    else Empty(
                        ended(f"No {plural(each['label'].lower())}")
                        if found["totals"]["pageviews"]
                        else "No visits in this window."
                    ),
                    counted=False,
                )
                for each in found["breakdowns"]
            ),
            Section(
                "Page speed",
                Band(tuple(_speed(VITAL_NAMES[key], metric) for key, metric in found["vitals"].items()))
                if measured
                else Empty("Not enough visits to measure."),
            ),
        )


def _name(dimension: str, value: str) -> str:
    """A breakdown's value as its reader knows it: a country by its name."""

    return country_name(value) if dimension == RumDaily.Dimension.COUNTRY else value


def _speed(name: str, metric: dict[str, Any]) -> Fact:
    if metric["percent"] is None:
        return Fact(name, "–", "Not enough visits to measure")
    return Fact(name, metric["said"])
