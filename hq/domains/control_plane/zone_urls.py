"""Web → Domains.

Mounted apart from the infrastructure registry because it answers a different
question for a different reason, and an operator looking for what a domain
publishes should not have to know it is stored as a control-plane resource.
"""

from django.urls import path

from hq.platform.application.zones import ADOPT_ZONE
from hq.platform.core.writes import CommandPress

from . import zone_views

app_name = "zones"

urlpatterns = [
    path("", zone_views.ZoneIndexView.as_view(), name="index"),
    # <str:> rather than <slug:>, because a domain has dots in it and a slug
    # does not: the same reason the service routes use it.
    path("<str:zone>/", zone_views.ZoneDetailView.as_view(), name="detail"),
    # Declaring the domain is the decision, so everything published in it is taken on as it is.
    path("<str:zone>/adopt/", CommandPress.as_view(submits=ADOPT_ZONE, success_url_name="zones:detail"), name="adopt"),
    path("<str:key>/pin/", zone_views.ZonePinView.as_view(), name="pin"),
    path("<str:zone>/mail/", zone_views.ZoneMailView.as_view(), name="mail"),
    # No route for adopting records: taking on a domain takes on what is in it,
    # and every sweep takes on whatever appeared since.
]
