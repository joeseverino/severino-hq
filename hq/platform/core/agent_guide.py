"""How an agent is added: the guide the Agents page opens, and the page it is on its own."""

from collections.abc import Iterator
from typing import Any, override

from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application.agent_devices import placement_socket
from hq.platform.application.connections.guides import docs_url
from hq.platform.application.findings.steps import ByHand
from hq.platform.application.page_body import Empty, Section
from hq.platform.application.page_reads import Remedy
from hq.platform.application.pages import PageDialog, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.tables import Cell, Piece
lazy from hq.platform.application import pocket_id_manager
lazy from hq.platform.application.findings.derived import offered
lazy from hq.platform.mcp import address as mcp_address

TITLE = "Add an agent"
# Where the steps that enable agent access are written down.
ENABLING = ("AI.md", "let-an-agent-in")
# Where one the operator wrote is registered, and what its author has to know.
OWN = ("API.md", "an-agent-of-your-own")


def off() -> Empty:
    """What stands in place of agent access while it is off: the setting it waits for, and the guide."""

    return Empty(
        "Agent access is off. Set SEVERINO_API_RESOURCE to enable it.",
        remedy=Remedy("Let an agent in", docs_url(*ENABLING)),
    )


def lede() -> str:
    """What follows once a person's agent is told where HQ is; "" while HQ has nowhere to tell it."""

    if not mcp_address():
        return ""
    return "Approve its device in Agents unless it is one you own." if placement_socket() else ""


def _signed_in(address: str) -> Iterator[Section]:
    """Each agent a person signs in, by the one command that adds HQ to it."""

    allowed = pocket_id_manager.allowed_documents()
    for agent in pocket_id_manager.PERSON_AGENTS:
        match agent.steps(address, allowed=agent.document in allowed):
            case (ByHand(command=command),):
                yield Section(agent.name, _code(command))
            case steps:
                yield Section(agent.name, _steps(agent.name, steps))
    yield Section(
        "Another agent",
        _code(address),
        lede="If Pocket ID refuses it, allow its client metadata URL there.",
        aside=Cell("An agent of your own", docs_url(*OWN), external=True),
    )


def _code(text: str) -> Piece:
    return Piece(Partial.COMMAND, {"text": text}, words=text)


def _steps(about: str, steps: Any) -> Piece:
    return Piece(Partial.OPERATOR_STEPS, {"steps": steps, "place": "add-agent"}, about)


def guide(user: Any) -> tuple[Section | Empty, ...]:
    """Every way to add an agent ``user`` may take."""

    address = mcp_address()
    if not address:
        return (off(),)
    alone = "Service agent"
    itself = offered(pocket_id_manager.agent_steps(), web_principal(user))
    steps = _steps(alone, itself) if itself else Cell("Register HQ's manager client", pocket_id_manager.manager_url())
    return *_signed_in(address), Section(
        alone, steps, id="add-itself", folded=True, lede="For scripts and scheduled jobs"
    )


def dialog(user: Any) -> PageDialog:
    return PageDialog("add-agent", TITLE, guide(user), lede())


class AddAgentView(PageMixin, TemplateView):
    """The guide on a page of its own, for a new tab or a link from the docs."""

    page_title = TITLE
    required_capability = Capability.GOVERN_AGENTS
    page_trail = (("Agents", reverse_lazy("agent_policy")),)

    @override
    def get_page_lede(self) -> str:
        return lede()

    @override
    def body(self) -> tuple[Section | Empty, ...]:
        return guide(self.request.user)
