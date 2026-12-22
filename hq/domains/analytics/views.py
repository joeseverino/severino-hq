"""The analytics page. A delivery adapter and nothing else.

Every number here is computed in ``services``; this chooses the
window, asks once, and renders. Nothing is joined or summed in a template.
"""

from typing import override

from django.views.generic import TemplateView

from hq.domains.analytics.services import DEFAULT_WINDOW_DAYS, overview
from hq.platform.application.pages import PageMixin
from hq.platform.application.tables import Fact

# Each vital by the name a reader knows it by, its abbreviation after it.
VITAL_NAMES = {"lcp": "Loading (LCP)", "inp": "Responsiveness (INP)", "cls": "Layout shift (CLS)"}


class AnalyticsOverviewView(PageMixin, TemplateView):
    template_name = "analytics/overview.html"
    page_title = "Analytics"
    # Visits are read by an action of the Cloudflare API connection, not a reading.
    page_reads = ("cloudflare_api",)

    @override
    def get_context_data(self, **kwargs):
        try:
            days = int(self.request.GET.get("days", DEFAULT_WINDOW_DAYS))
        except TypeError, ValueError:
            # An unreadable window is the default window, not an error page.
            # The value comes from a link, and a mistyped one should still show
            # the operator their traffic.
            days = DEFAULT_WINDOW_DAYS
        context = super().get_context_data(**kwargs) | overview(days=days)
        # Page speed is three rates or, with no visit measured, one sentence.
        vitals = context.get("vitals", {})
        if any(metric["percent"] is not None for metric in vitals.values()):
            context["speeds"] = [
                Fact(VITAL_NAMES.get(key, key.upper()), metric["said"])
                if metric["percent"] is not None
                else Fact(VITAL_NAMES.get(key, key.upper()), "–", "Not enough visits to measure")
                for key, metric in vitals.items()
            ]
        context["page_aside"] = "analytics/_window.html"
        return context
