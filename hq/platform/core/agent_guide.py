"""How an agent is added: the guide the Agents page opens, and the page it is on its own."""

from collections.abc import Iterator
from typing import Any, override

from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application import agent_activity
from hq.platform.application.agent_devices import placement_posture
from hq.platform.application.findings.steps import ByHand
from hq.platform.application.page_body import Empty, Section
from hq.platform.application.pages import PageDialog, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, Piece
from hq.platform.application.web_addresses import web_url
lazy from hq.platform.application import pocket_id_manager
lazy from hq.platform.application.findings.derived import offered
lazy from hq.platform.mcp import address as mcp_address

TITLE = "Add an agent"
OFF = "Off: agents cannot connect until HQ's settings name the address their tokens are issued for."


def lede() -> str:
    """What follows once a person's agent is told where HQ is; "" while HQ has nowhere to tell it."""

    if not mcp_address():
        return ""
    said = "It signs in as you, in the browser it opens, then has a row in Agents."
    return f"{said} Approve its device there unless it is one you own." if placement_posture() else said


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
        lede="Give it this address. Pocket ID lets it in once it allows the agent's metadata document.",
        aside=Cell("Caller guide", web_url(agent_activity.CLIENT_SETUP), external=True),
    )


def _code(text: str) -> Piece:
    return Piece(Partial.COMMAND, {"text": text}, words=text)


def _steps(about: str, steps: Any) -> Piece:
    return Piece(Partial.OPERATOR_STEPS, {"steps": steps, "place": "add-agent"}, about)


def guide(user: Any) -> tuple[Section | Empty, ...]:
    """Every way to add an agent ``user`` may take."""

    address = mcp_address()
    if not address:
        return (Empty(OFF),)
    alone = "One that signs in as itself"
    itself = offered(pocket_id_manager.agent_steps(), web_principal(user))
    steps = (
        _steps(alone, itself)
        if itself
        else Cell("Register HQ's manager client", f"{reverse('control_plane:connections')}#pocket-id")
    )
    return *_signed_in(address), Section(alone, steps, id="add-itself", folded=True, lede="A nightly job, a bot")


def dialog(user: Any) -> PageDialog:
    return PageDialog("add-agent", TITLE, guide(user), lede())


class AddAgentView(PageMixin, TemplateView):
    """The guide on a page of its own, for a new tab or a link from the docs."""

    page_title = TITLE
    page_trail = (("Agents", reverse_lazy("agent_policy")),)

    @override
    def get_page_lede(self) -> str:
        return lede()

    @override
    def body(self) -> tuple[Section | Empty, ...]:
        return guide(self.request.user)
