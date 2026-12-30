"""The events page: what HQ was told happened outside it, whether each
channel that tells it is listening, the Worker that hears providers as
Cloudflare runs it, and every event it takes."""

from typing import override

from django.views.generic import TemplateView

from hq.domains.control_plane.models import InboundEvent, InboundSource
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
from hq.platform.application.inbound_events import channel_standing, events_worker, setup_guide, taken
from hq.platform.application.inbound_reads import INBOUND_EVENTS
from hq.platform.application.labels import Listed, capfirst
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import when
from hq.platform.application.page_body import Band, Section
from hq.platform.application.page_reads import here
from hq.platform.application.pages import PageAction
from hq.platform.application.problems import About, problems_of
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.tone import Phrase

from .inbound_tables import EVENT_COLUMNS, taken_table


class InboundEventListView(ListPageMixin, TemplateView):
    """The ``inbound_events`` list read, in the order its sort chose, with
    each channel's standing in the head. Read-only: an event is written only
    as it arrives (``application.inbound``)."""

    required_capability = Capability.READ
    resource = INBOUND_EVENTS
    # The rows are the read's; a stored event is what a derived page fills it with.
    model = InboundEvent
    page_title = "Events"
    page_size = 50
    table_search_placeholder = "Search events and deliveries…"
    table_empty = "No events yet."
    table_empty_remedy = False
    table_columns = EVENT_COLUMNS
    table_live = "estate"

    @override
    def get_page_actions(self):
        return (PageAction("Controller", reverse("control_plane:controller")),)

    @override
    def status(self):
        """Each channel's standing, when it was last seen, and where setting it
        up is written down while it is not."""

        said: list[Listed | Linked] = []
        for source in InboundSource:
            stands = channel_standing(source)
            seen = f"seen {when(stands.seen_at)}" if stands.known else None
            state = Phrase(f"{capfirst(stands.state.label)}{',' if seen else ''}", stands.state.tone, as_written=True)
            said.append(Listed(f"{source.label}:", state, seen, join="spaced"))
            if guide := setup_guide(source, stands):
                said.append(Linked("Setup guide", guide))
        return tuple(said)

    @override
    def problems(self):
        """About no record with a page: each problem whose fix is read here."""

        return problems_of(About(under=(reverse("control_plane:events"),)), web_principal(self.request.user))

    @override
    def below(self):
        """The events Worker as Cloudflare runs it, then every event HQ takes."""

        return (
            Section("Events Worker", Band(events_worker().facts)) if here((WORKER_KIND,)) else None,
            Section("Event types", taken_table(taken())),
        )
