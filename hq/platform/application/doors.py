"""How each interface a principal comes through is named: alone, and in a sentence beside who came through it,
who did something said whole (``Attribution``), and who did each act on the records a page names (``who_did_each``)."""

import re
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import cache, partial
from typing import Any

from django.db.models import Case, Exists, OuterRef, Q, Value, When

lazy from hq.domains.control_plane.bridge_actions import CONTROLLER
lazy from hq.domains.jobs.runner import SCHEDULER
lazy from hq.platform.application.agent_access import client_names
lazy from hq.platform.core.attribution import bound
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.audit_words import who
lazy from hq.platform.core.models import AuditLog

from .derivations import written_with
from .labels import dotted
from .projection import read_once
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
        return Cell(self.asker, lines=lines)


# Who did something no audit row records.
NOBODY: Attribution = Attribution("")


@dataclass(frozen=True)
class Acts:
    """The records ``ids`` names, of any of ``object_types``, whose first audit
    row (of ``action``, and changing the field ``changed``, given either) says
    who did each."""

    object_types: tuple[str, ...]
    ids: Iterable[object]
    action: str = ""
    changed: str = ""
    # Who each record says did it itself, for one no row records.
    own: Mapping[str, Attribution] = field(default_factory=dict)


def who_did_each(*asked: Acts) -> list[dict[str, Attribution]]:
    """Who did each act ``asked`` names, by id, for each of ``asked`` in its
    order, read in one query: a page naming records of several kinds asks once, and a record of one kind
    is never taken for another's of the same id. A part of the page asking
    again for any of ``asked``, alone or with others, is answered by that one
    query (``read_once``)."""

    wanted = [frozenset(str(one) for one in acts.ids) for acts in asked]
    keys = [
        f"doors.who_did_each:{(acts.object_types, sorted(ids), acts.action, acts.changed)!r}"
        for acts, ids in zip(asked, wanted, strict=True)
    ]
    found = read_once("|".join(keys), lambda: _who_did_each(asked, wanted))
    for key, each in zip(keys, found, strict=True):
        # Kept as a call asking for that part alone keeps it.
        read_once(key, partial(list, (each,)))
    return [{**acts.own, **each} for acts, each in zip(asked, found, strict=True)]


def _who_did_each(asked: Sequence[Acts], ids: Sequence[frozenset[str]]) -> list[dict[str, Attribution]]:
    each = []
    for place, (acts, wanted) in enumerate(zip(asked, ids, strict=True)):
        # Asked about no record it still asks, so a page costs the same
        # whether it names none or many.
        condition = Q(object_type__in=acts.object_types) & (Q(object_id__in=wanted) if wanted else Q(pk__lt=0))
        if acts.action:
            condition &= Q(action=acts.action)
        if acts.changed:
            condition &= Q(metadata__changes__has_key=acts.changed)
        each.append((place, condition))
    found: list[dict[str, Attribution]] = [{} for _ in asked]
    rows = AuditLog.objects.filter(Q(*(condition for _place, condition in each), _connector=Q.OR))
    if any(acts.action == AuditLog.Action.CREATED for acts in asked):
        rows = rows.annotate(retried=_made_in_its_like())
    # Which act a row answers, which only a call asking for several has to be told.
    if len(each) > 1:
        rows = rows.annotate(asked=Case(*(When(condition, then=Value(place)) for place, condition in each)))
    labels = {label for acts in asked for label in acts.object_types}
    records = frozenset(model._meta.db_table for model, label in audited_labels().items() if label in labels)
    # A record's audit row is written in the transaction that writes the
    # record, and changes after only when its user is deleted, a write to the
    # user table read with it: who did each moves with the records.
    reading = written_with(AuditLog._meta.db_table, records) if len(records) == len(labels) else nullcontext()
    with reading:
        # A record has few rows of an act, so the first is kept as they are read.
        for row in rows.select_related("user").order_by("created_at", "pk"):
            answers = found[getattr(row, "asked", 0)]
            if row.object_id not in answers:
                answers[row.object_id] = replace(who(row), retried=getattr(row, "retried", False))
    return found


def _made_in_its_like() -> Exists:
    """Whether a row that created a record was written in the operation of an earlier one of the same
    kind and name: the same work, which HQ asked for again as that ended. A step that only follows another is named apart."""

    earlier = AuditLog.objects.filter(
        action=AuditLog.Action.CREATED,
        object_type=OuterRef("object_type"),
        object_id=OuterRef("operation_id"),
        object_repr=OuterRef("object_repr"),
    )
    return Exists(earlier.exclude(object_id=OuterRef("object_id")).exclude(object_repr=""))


def asking(model: type, records: Iterable[Any], *, changed: str = "") -> Acts:
    """The audit rows that created each of ``records`` (or first changed its
    field ``changed``: a decision's), of ``model``, under its audit label,
    read with others' by ``who_did_each``. Each record holds who asked for it,
    which answers for work HQ asked itself for: that leaves no row."""

    label, held = audited_labels()[model], list(records)
    ids = [record.pk for record in held]
    if changed:
        return Acts((label,), ids, AuditLog.Action.UPDATED, changed)
    own = {str(record.pk): Attribution(record.requested_actor, record.requested_interface) for record in held}
    return Acts((label,), ids, AuditLog.Action.CREATED, own=own)


def asked_by(model: type, records: Iterable[Any]) -> dict[str, Attribution]:
    """Who asked for each of ``records`` (a held change, a queued operation),
    by id (``asking``)."""

    (found,) = who_did_each(asking(model, records))
    return found
