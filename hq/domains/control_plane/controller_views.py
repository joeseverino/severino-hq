"""The controller's own page."""

from dataclasses import replace
from functools import cached_property
from typing import override

from django.views.generic import TemplateView

from hq.domains.control_plane.models import InboundSource
from hq.platform.application.asks import FAILED, Standing
from hq.platform.application.cadence import CONTROLLER_REFRESH, controller_possible
from hq.platform.application.connections.guides import docs_url
from hq.platform.application.controller_page import ControllerPage, controller_page, controller_problems
from hq.platform.application.findings.steps import ByHand, Why
from hq.platform.application.inbound_events import channel_standing, setup_guide
from hq.platform.application.labels import Listed, capfirst, say
from hq.platform.application.linked import Linked
from hq.platform.application.moments import length, when
from hq.platform.application.page_body import Band, Empty, Section
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.read_requests import AskedRead
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.service_context import change_table, work_cells
from hq.platform.application.tables import Cell, Fact, Piece, Said
from hq.platform.application.tone import Phrase
from hq.platform.application.ui import ended


class ControllerView(PageMixin, TemplateView):
    """Whether the controller is arriving, what it last read, and what waits for it.

    Read-only. The controller is not something HQ operates: it arrives, pulls
    its work and reports, and this page is what HQ knows of that.
    """

    page_title = "Controller"

    @override
    def get_page_actions(self):
        return (
            PageAction("Events", reverse("control_plane:events")),
            PageAction("Connections", reverse("control_plane:connections")),
        )

    @cached_property
    def controller(self) -> ControllerPage:
        return controller_page()

    @override
    def problems(self):
        return controller_problems(web_principal(self.request.user))

    @override
    def body(self):
        seen, known = self.controller.sight, self.controller.standing.known
        starts = controller_possible() and not known
        # A link to the readings opens the steps instead while they wait on them.
        waits = seen.absent and not known
        return (
            # How current the readings are, counted as HQ's own page counts them.
            Section("Controller status", Band(_facts(self.controller, seen.said))),
            _starting(seen.anchor if waits else "start") if starts else None,
            self._pending(),
            # Each reading's row is where a link to that reading leads (``sight_part.readings_url``).
            None if waits else Section("Readings", Empty(seen.absent) if seen.absent else seen.table, id=seen.anchor),
        )

    def _pending(self) -> Section:
        reads = (_read_cells(read, standing) for read, standing in self.controller.reads)
        waiting = change_table(self.controller.waiting, *reads, principal=web_principal(self.request.user))
        table = replace(waiting, region={"empty": "Nothing pending."})
        return Section("Pending", table, id="pending", follows="estate")

    regions = frozendict({"pending": _pending})


def _read_cells(read: AskedRead, standing: Standing) -> tuple[tuple[Cell, ...], tuple[Cell, ...]]:
    """A read asked of the controller, beside the changes: what it reads, how
    it stands, why where it failed, and when it was asked."""

    state = Cell.state(standing.mark) if standing.mark else Cell()
    why = standing.note if standing.state == FAILED else ""
    return (Cell.of(read.reads), Cell(CONTROLLER_REFRESH.words())), work_cells(state, why, read.requested_at)


def _starting(anchor: str) -> Section:
    """How to start the controller and see why it has not arrived, from the
    unit HQ ships (deploy/systemd/severino-hq-controller.*)."""

    guide = docs_url("Install.md", "is-it-well")
    steps = (
        ByHand("Install it", "sudo hq-host install", Why.SUDO),
        ByHand("Start it", "sudo systemctl start severino-hq-controller.service", Why.SUDO),
        ByHand("If nothing arrives", "sudo journalctl -u severino-hq-controller.service -n 50", Why.SUDO),
    )
    return Section(
        "Start the controller",
        Piece(Partial.OPERATOR_STEPS, {"steps": steps}, "Start the controller"),
        id=anchor,
        aside=Linked("Install guide", guide) if guide else None,
    )


def _facts(controller: ControllerPage, current: Phrase) -> tuple[Fact, ...]:
    """Whether the controller and the listener arrive, how current what they
    read is, and when it reads next."""

    standing, listener = controller.standing, channel_standing(InboundSource.WORKER)
    possible = controller_possible()
    seen: str = ""
    if standing.known:
        seen = say(t"Last connected {when(standing.seen_at)}.")
    else:
        seen = "No controller has connected to this HQ yet." if possible else "This HQ is given none."
    if standing.known and standing.silent:
        seen = say(t"Last connected {when(standing.seen_at)}. Nothing has been read or changed since.")
    if listener.known:
        heard: Said = say(t"Last seen {when(listener.seen_at)}.")
    else:
        guide = setup_guide(InboundSource.WORKER, listener)
        heard = Linked("Setup guide", guide) if guide else None
    read = Cell.reading(at=controller.read_at)
    reading = Fact("Reading", current, read, icon="eye") if controller.read_at else Fact("Reading", read, icon="eye")
    return (
        Fact("Controller", Cell.state(standing.state, dot=True, ink="context"), seen, icon="activity"),
        Fact(capfirst(listener.named), Cell.state(listener.state, dot=True, ink="context"), heard, icon="bell"),
        reading,
        *((Fact("Next read", *_next_read(controller), icon="clock"),) if possible or standing.known else ()),
    )


def _next_read(controller: ControllerPage) -> tuple[Said, tuple[Said, ...]]:
    cadence = ended(controller.cadence)
    if not controller.standing.known:
        return "After the first run", (f"{controller.cadence} once it runs.",)
    if controller.overdue and (oldest := controller.oldest):
        late = Listed(oldest.sight.label, Cell.reading(at=oldest.sight.tried_at))
        return controller.overdue_said, (late, cadence)
    if controller.sweep_due:
        return "Shortly", (cadence,)
    if controller.next_sweep_at:
        return say(t"In {length(controller.next_sweep_at)}"), (cadence,)
    return "After the first run", ()
