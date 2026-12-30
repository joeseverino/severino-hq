"""The Agents page's tables: the devices waiting for approval, each agent,
each agent's devices, the reader's own apps, and what the MCP endpoint offers."""

from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

from hq.domains.control_plane.provider_adapters.pocket_id import in_words
from hq.platform.application.agent_activity import CLIENT_SETUP, Activity, Admission, AgentStanding, DeviceRow, Streams
from hq.platform.application.connections.setup import docs_url
from hq.platform.application.doors import interface_label
from hq.platform.application.labels import Listed, capfirst, system_name
from hq.platform.application.moments import when
from hq.platform.application.pieces import Partial
from hq.platform.application.tables import Below, Cell, DataTable, Field, Group, Piece, Row, RowEditor
from hq.platform.application.ui import counted, measured


def prompts(found: Sequence[tuple[Any, Any]]) -> DataTable:
    """Each device waiting for the reader's approval, linked to its row below."""

    rows = tuple(
        Row(
            (Cell(prompt.text, f"#{prompt.device.anchor}", role="data"),),
            actions=actions,
            data={"prompt": prompt.device.anchor},
        )
        for prompt, actions in found
    )
    return DataTable("Needs approval", (Field("Device"),), rows)


# What an agent that signs in as itself is given, each value by its label.
type Values = tuple[tuple[str, str], ...]
# An agent, what may be done to it, its grant's editor, and what it is given.
type AgentRow = tuple[AgentStanding, Any, RowEditor | None, Values]

_AGENT_COLUMNS = (
    Field("Agent", kind="identifier"),
    Field("Access", kind="status"),
    Field("Last seen", kind="status", drop=3),
    Field("Activity", drop=1),
)


def agents(found: Sequence[AgentRow]) -> DataTable:
    """Each agent HQ has seen: what it is, whether its tokens are let in and
    what of its grant HQ lets it use, with a machine's grant chosen there,
    when it was last seen and what it did, and in its detail what it holds."""

    rows = tuple(_agent(*each) for each in found)
    return DataTable("Agents", _AGENT_COLUMNS, rows)


def clients(found: Sequence[tuple[str, str, Any]]) -> DataTable:
    """Each client Pocket ID lists that HQ grants nothing, with the press that grants it."""

    return DataTable(
        "Other clients in Pocket ID",
        (Field("Client", kind="identifier"),),
        tuple(
            Row((Cell(name, lead=True, lines=(_code(client),)),), actions=actions, data={"client": client})
            for client, name, actions in found
        ),
    )


def _agent(standing: AgentStanding, actions: Any, editor: RowEditor | None, values: Values) -> Row:
    identity = standing.identity
    data = {"agent": standing.subject, "client": identity.client_id, "admission": standing.admission.name.lower()}
    if identity.blocked_at:
        data["blocked"] = ""
    # An agent reads as its client's name, and its open line says the id.
    named = standing.name != identity.client_id
    name = Cell(
        standing.name if named else "",
        quoted="" if named else f"`{identity.client_id}`",
        lines=_dotted(_about(standing)),
        below=(*_held(standing, given=bool(values)), *_given(values)),
    )
    # Whether it is let in, then of what it may hold: in force, beyond its
    # person's role, and what a new sign-in would add.
    access = [Cell.state(standing.admission)]
    if standing.in_force:
        access.append(Cell(_how_much(standing), muted=True))
        if standing.beyond_role:
            access.append(Cell(f"{len(standing.beyond_role)} above the user's role", muted=True))
        if standing.missing:
            access.append(Cell(f"{len(standing.missing)} more after signing in again", muted=True))
    if standing.undeclared:
        access.append(Cell(f"{len(standing.undeclared)} more in Pocket ID", muted=True))
    cells = (
        name,
        Cell(lines=tuple(access), sort=str(standing.admission.tone.rank)),
        Cell(moment=identity.last_seen) if standing.called else Cell("Never", muted=True),
        _activity(standing.activity, standing.streams, f"#{entries_id(standing)}" if standing.activity.latest else ""),
    )
    return Row(cells, actions=actions, editor=editor, data=data)


def _how_much(standing: AgentStanding) -> str:
    """What of HQ it may use: one permission by its title, a machine's by how
    many it was given, and a person's agent's out of what its person could give."""

    held = len(standing.in_force)
    if held == 1 and not standing.missing:
        return in_words(standing.in_force[0])
    if not standing.identity.person_key or not held + len(standing.missing):
        return counted(held, "permission")
    every = counted(held + len(standing.missing), "permission")
    return f"{held} of {every}" if standing.missing else f"All {every}"


def _about(standing: AgentStanding) -> list[Cell]:
    """What an agent is, said under its name: whom it acts for, how it signs
    in, what it calls over, and the devices it called from."""

    identity = standing.identity
    said = []
    if person := identity.person:
        role = standing.role_label.lower() if standing.role else "no role"
        said.append(Cell(f"For {person.get_username()}, {role}", data={"person": ""}))
    elif standing.for_people:
        said.append(Cell("For anyone signing in"))
    else:
        how = "through an operator's sign-in" if identity.person_key else "as itself"
        said.append(Cell(f"Signs in {how}"))
    if identity.interfaces:
        said.append(Cell(f"Over {', '.join(map(interface_label, identity.interfaces))}"))
    if standing.secret:
        said.append(Cell("Replace its secret with a key", f"{standing.page}#credentials", external=True))
    if standing.devices:
        said.append(Cell(f"From {counted(len(standing.devices), 'device')}", f"#devices-{identity.pk}"))
    return said


def _given(values: Values) -> Iterable[Below]:
    """What the agent is set up with, each value under its label with its Copy."""

    return (
        Below(label, (Cell(piece=Piece(Partial.COMMAND, {"text": value}, words=value)),)) for label, value in values
    )


def _held(standing: AgentStanding, *, given: bool) -> tuple[Below, ...]:
    """What its row opens to: its client's id unless it is among the values
    ``given``, its block, its person's role, the streams it holds open, and
    the permissions it holds, holds beyond its role or lacks."""

    identity = standing.identity
    lines = []
    there = Cell("Open in Pocket ID", standing.page, external=True)
    if given:
        lines.append(there)
    elif standing.page or standing.name != identity.client_id:
        client = Listed(_code(identity.client_id), there if standing.page else None, join="spaced")
        lines.append(Cell("Client", parts=client))
    if identity.blocked_at:
        lines.append(Cell(_by(f"Blocked {when(identity.blocked_at)}", identity.blocked_by)))
    if person := identity.person:
        if standing.acts_for_nobody:
            said = f"{person.get_username()} holds no role, so its calls are refused."
            lines.append(Cell(said, data={"role": "none"}))
        else:
            confirmed = Cell(moment=standing.role_confirmed)
            lines.append(Cell("Role confirmed", parts=Listed(confirmed, join="spaced"), data={"role": standing.role}))
    for watched in standing.streams.watching:
        changed = (
            Listed(Cell("changed"), Cell(moment=watched.changed_at), join="spaced") if watched.changed_at else None
        )
        lines.append(
            Cell(
                "Watching",
                parts=Listed(_code(watched.resource), changed, join="spaced"),
                data={"watching": watched.resource},
            )
        )
    if standing.in_force:
        lines.append(Cell("Permissions:", parts=_titles(standing.in_force)))
    if standing.beyond_role and identity.person is not None:
        said = f"Granted, but beyond {identity.person.get_username()}'s role:"
        lines.append(Cell(said, parts=_titles(standing.beyond_role)))
    if standing.missing and standing.in_force:
        lines.append(Cell("Not in its token:", parts=_titles(standing.missing), data={"missing": ""}))
    if standing.undeclared:
        lines.append(
            Cell("In Pocket ID, not granted here:", parts=_titles(standing.undeclared), data={"undeclared": ""})
        )
    if fix := _fix(standing):
        lines.append(fix)
    return (Below("", tuple(lines)),) if lines else ()


def _fix(standing: AgentStanding) -> Cell | None:
    """What lets its tokens in, or carries what a new sign-in adds, where its
    row's own press does not: a new sign-in once HQ grants it, or a grant
    given by hand in a sign-in service HQ does not manage."""

    admission = standing.admission
    if admission is Admission.SIGN_IN_AGAIN or (admission is Admission.ALLOWED and standing.missing):
        return Cell("Sign in again", data={"missing": ""})
    if admission is not Admission.NOT_GRANTED or standing.grant:
        return None
    grant = Listed(
        _code(standing.identity.client_id),
        Cell("in your sign-in service, then sign it in again."),
        Cell("Client setup", docs_url(*CLIENT_SETUP), external=True),
        join="spaced",
    )
    return Cell("Grant HQ's permissions to", parts=grant, data={"missing": ""})


def _titles(permissions: Iterable[str]) -> Listed[Cell]:
    return Listed(Cell(", ".join(in_words(key) for key in permissions)), join="spaced")


def _code(name: str) -> Cell:
    """A name drawn as code whatever its words, as a permission's and a client's are."""

    return Cell(quoted=f"`{name}`")


def _by(said: str, person: Any) -> str:
    return f"{said} by {person.get_username()}." if person else f"{said}."


def _dotted(said: list[Cell]) -> tuple[Cell, ...]:
    """Words said in a muted line, each a whole part past a dot."""

    return (Cell(muted=True, fit=True, parts=Listed(*said)),) if said else ()


def entries_id(standing: AgentStanding) -> str:
    """The id of an agent's group among the latest entries."""

    return f"entries-{standing.identity.pk}"


def _activity(activity: Activity, streams: Streams | None, entries: str = "") -> Cell:
    """What an agent or one of its devices did over the window: its actions,
    what was refused and why, each opening its ``entries``, and a full set of streams."""

    lines = [Cell(counted(activity.changes, "action"), entries if activity.changes else "")]
    if activity.refused:
        refused = Cell.toned(measured(activity.refused, "refused"), "attention", entries)
        too_much = "by a limit"
        if activity.limited and activity.limited != activity.refused:
            too_much = f"{activity.limited} {too_much}"
        reason = Listed(Cell(too_much, muted=True) if activity.limited else None, join="spaced")
        lines.append(replace(refused, parts=reason))
    if streams is not None and streams.full:
        full = Cell.toned(
            f"{streams.open} of {counted(streams.cap, 'stream')} open", "attention", data={"streams": "full"}
        )
        lines.append(replace(full, parts=Listed(Cell("stream limit reached", muted=True), join="spaced")))
    return Cell(lines=tuple(lines), sort=str(activity.changes))


_DEVICE_COLUMNS = (
    Field("Device", kind="identifier"),
    Field("Approval", kind="status"),
    Field("First seen", kind="status", drop=2),
    Field("Last seen", kind="status", drop=3),
    Field("Activity", drop=1),
)


def devices(found: Sequence[tuple[AgentStanding, Sequence[tuple[DeviceRow, Any]]]]) -> DataTable:
    """The tailnet devices each agent called from, a group per agent that has any."""

    groups = tuple(
        Group(
            standing.label,
            tuple(_device(device, actions) for device, actions in rows),
            counted=True,
            id=f"devices-{standing.identity.pk}",
            data={"agent-devices": standing.subject},
        )
        for standing, rows in found
    )
    return DataTable("Devices", _DEVICE_COLUMNS, groups=groups)


def _device(device: DeviceRow, actions: Any) -> Row:
    said = [Cell(system_name(device.os))] if device.os else []
    if device.owner:
        said.append(Cell(f"Owned by {device.owner}", data={"owner": ""}))
    elif device.record:
        said.append(Cell("Tagged"))
    elif device.refusal:
        said.append(Cell(capfirst(device.refusal.said), data={"unplaced": ""}))
    name = Cell(device.name, lines=_dotted(said), below=_record(device.record))
    approval = [Cell.state(device.standing)]
    if device.owned_by_person and device.record is not None and (person := device.record.person) is not None:
        owner = "you" if device.yours else person.get_username()
        approval.append(Cell(f"Tailnet owner is {owner}", muted=True))
    if device.waits_for:
        approval.append(Cell(f"For {device.waits_for}", muted=True))
    cells = (
        name,
        Cell(lines=tuple(approval)),
        Cell(moment=device.first_seen),
        Cell(moment=device.last_seen),
        _activity(device.activity, None),
    )
    return Row(cells, actions=actions, id=device.anchor, data={"device-standing": str(device.standing)})


def _record(record: Any) -> tuple[Below, ...]:
    """When a device was approved or blocked, and by whom."""

    if record is None:
        return ()
    lines = []
    if record.approved_at:
        lines.append(Cell(_by(f"Approved {when(record.approved_at)}", record.approved_by)))
    if record.blocked_at:
        lines.append(Cell(_by(f"Blocked {when(record.blocked_at)}", record.blocked_by)))
    return (Below("", tuple(lines)),) if lines else ()


def offers(endpoint: Any) -> DataTable:
    """What the MCP endpoint offers, a group for each kind: each by its name
    and whether it only reads, what it says of itself, and the rest of it on
    its open line."""

    columns = (Field("Name", kind="identifier"), Field("Description"))
    groups = tuple(
        Group(offer.label, tuple(_offered(item) for item in offer.items), counted=True) for offer in endpoint.offers
    )
    return DataTable("MCP server", columns, groups=groups)


def _offered(item: Any) -> Row:
    reads = Listed(Cell("Reads only", muted=True) if item.reads_only else None)
    more = (Below("", tuple(Cell(quoted=paragraph) for paragraph in item.more)),) if item.more else ()
    name = replace(_code(item.name), parts=reads, below=more)
    summary = Cell(quoted=item.summary, role="data")
    if item.title:
        summary = Cell(item.title, name=True, role="data", parts=Listed(Cell(quoted=item.summary), join="spaced"))
    return Row((name, summary))
