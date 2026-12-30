"""How each interface a principal comes through is named: alone, and in a sentence beside who came through it,
and who did something said whole (``Attribution``)."""

import re
from dataclasses import dataclass
from functools import cache

lazy from hq.domains.control_plane.bridge_actions import CONTROLLER
lazy from hq.domains.jobs.runner import SCHEDULER
lazy from hq.platform.application.agent_access import client_names
lazy from hq.platform.core.attribution import bound

from .labels import dotted
from .quoted import Quoted
from .security import (
    API_INTERFACE,
    CLI_INTERFACE,
    CONTROLLER_INTERFACE,
    DEVICE_INTERFACE,
    INTERNAL_INTERFACE,
    JOB_INTERFACE,
    MCP_INTERFACE,
    WEB_INTERFACE,
    is_agent,
)
lazy from . import held_answer
lazy from .tables import Cell

# Each interface named on its own, as in a list of them: "MCP, API".
LABELS = {
    WEB_INTERFACE: "web",
    DEVICE_INTERFACE: "device",
    CLI_INTERFACE: "CLI",
    MCP_INTERFACE: "MCP",
    API_INTERFACE: "API",
    JOB_INTERFACE: "job",
    CONTROLLER_INTERFACE: "controller",
    INTERNAL_INTERFACE: "internal",
}

# How each door reads beside who came through it: "example, on the web".
DOORS = {
    WEB_INTERFACE: "on the web",
    DEVICE_INTERFACE: "on their own device",
    CLI_INTERFACE: "at the shell",
    MCP_INTERFACE: "over MCP",
    API_INTERFACE: "over the API",
    JOB_INTERFACE: "in a background job",
    CONTROLLER_INTERFACE: "through the controller",
    INTERNAL_INTERFACE: "inside HQ",
}


@cache
def _machinery() -> dict[tuple[str, str], str]:
    """HQ's own machinery, by the name it acts under and its door, as it reads
    in place of both: its door would only name it again. It acts through its
    own door, or inside HQ as the principal its work binds
    (``internal_principal``), and reads alike through either."""

    own = {CONTROLLER: ("HQ's controller", CONTROLLER_INTERFACE), SCHEDULER: ("HQ's schedule", JOB_INTERFACE)}
    return {(actor, door): name for actor, (name, its) in own.items() for door in (its, INTERNAL_INTERFACE)}


def is_hq(actor: str, interface: str) -> bool:
    """Whether HQ itself asked: its controller, by whatever name its host gives
    it, or its schedule. Only through a door no person comes by: a job keeps
    its asker's own name, which may be one of HQ's."""

    return interface == CONTROLLER_INTERFACE or (interface == INTERNAL_INTERFACE and (actor, interface) in _machinery())


def hq_asks() -> bool:
    """Whether the work under way here is HQ's own (``is_hq``), a job nobody
    but its schedule asked for included."""

    here = bound()
    if here is None:
        return False
    if (here.actor, here.interface) == (SCHEDULER, JOB_INTERFACE):
        return here.person is None or here.person() is None
    return is_hq(here.actor, here.interface)


def interface_label(interface: str) -> str:
    """An interface named on its own, as in a list of them: ``mcp`` → "MCP", ``device`` → "device".

    One HQ has not declared reads as its own name.
    """

    return LABELS.get(interface, interface)


def door_words(interface: str) -> str:
    """How ``interface`` reads beside who came through it, or nothing when no door is recorded."""

    if not interface:
        return ""
    return DOORS.get(interface, f"through {interface_label(interface)}")


# Who asked for work HQ asks for again by itself, wherever that is said.
RETRYING = "HQ, retrying"


def approved_words(approver: str) -> str:
    """Who agreed to something, as every page says it: "approved by joe"; nothing for nobody."""

    return f"approved by {approver}" if approver else ""


def by_name(text: str, *clients: str) -> str:
    """``text`` with each of ``clients``, and each client whose id is a web
    address, read by the name Pocket ID lists it by."""

    names = client_names() if any(clients) or "://" in text else {}
    for client, name in names.items():
        if client in text and (client in clients or "://" in client):
            text = name.join(re.split(rf"(?<![\w/]){re.escape(client)}(?![\w/])", text))
    return text


@dataclass(frozen=True, slots=True)
class Attribution:
    """Who did something, as every page and read says it: the actor, their door or agent, and who approved it.

    Built from the record that holds the act, so one act reads alike on every
    page.
    """

    actor: str
    interface: str = ""
    through: str = ""
    approved_by: str = ""
    # The held change whose decision ``approved_by`` took, by its id, where
    # one did: its entry is where "approved by" opens.
    approval: str = ""
    # Worded into a stored sentence, which keeps the verified client id: a
    # name read now would be frozen into the row.
    stored: bool = False
    # HQ asked for it again by itself, on what ``actor`` approved or asked for before.
    retried: bool = False

    def __post_init__(self) -> None:
        # A person who approves their own agent's request is still its
        # approver, so ``approved_by`` stays and opens the approval. Compared
        # as the verified ids, never the names an agent chooses for itself.
        if self.through == self.actor:
            object.__setattr__(self, "through", "")

    def __bool__(self) -> bool:
        return bool(self.actor)

    @property
    def door(self) -> str:
        return door_words(self.interface)

    @property
    def named(self) -> str:
        """Who acted, by name: a person first and then the agent that acted
        for them, "joe, through example-agent", else whoever acted alone."""

        return f"{self.actor}, through {self._agent(self.through)}" if self.through else self.actor

    @property
    def one_who_asked(self) -> str:
        """The one that asked, by name alone: the agent where one acted for a
        person, else whoever acted. Whose authority an agent acted under is
        ``named``'s to say, on the request's and the run's own pages."""

        if self.retried:
            return RETRYING
        return self._agent(self.through) if self.through else self._actor

    @property
    def asker(self) -> str:
        """Who acted and how: "example-agent, over MCP", or ``named`` where an
        agent acted for a person, or HQ's own machinery by itself, "HQ's schedule"."""

        if self.retried:
            return RETRYING
        if self.through:
            return Quoted(self.named)
        if own := _machinery().get((self.actor, self.interface)):
            return own
        return Quoted(f"{self._actor}, {self.door}" if self.door else self._actor)

    def words_as_stored(self, client: str) -> bool:
        """Whether ``client`` reads as the id it was verified as, never by its name."""

        return self._agent(client) == client

    @property
    def _actor(self) -> str:
        """Whoever acted alone: an agent signed in as itself by its name, a person by theirs."""

        return self._agent(self.actor) if is_agent(self.interface) else self.actor

    def _agent(self, client: str) -> str:
        """An agent's client as every page names it: the name Pocket ID lists
        it by (``client_names``), else its client id."""

        return client if self.stored else client_names().get(client, client)

    @property
    def approval_url(self) -> str:
        """The approval's own entry, or nothing where no held change was decided."""

        return held_answer.request_url(self.approval) if self.approval else ""

    @property
    def words(self) -> str:
        """The whole of it on one line: "example-agent, over MCP · approved by joe"."""

        return str(dotted(self.asker, self.approved))

    @property
    def approved(self) -> str:
        """Who agreed to it, in words: "approved by joe"; nothing for nobody.
        What HQ asks again rests on whoever asked for it first."""

        return approved_words(self.approver if self.approved_by or self.retried else "")

    @property
    def approver(self) -> str:
        """Who agreed to it, by name: whoever approved the request for it, else whoever asked."""

        return self.approved_by or self.named

    @property
    def cell(self) -> Cell:
        """``words`` as a table's cell draws it: who acted, then on its own
        line who approved it, opening the approval's entry."""

        approved = self.approved
        lines = (Cell(approved, self.approval_url),) if approved else ()
        return Cell(self.asker, cut=True, lines=lines)


# Who did something no audit row records.
NOBODY: Attribution = Attribution("")
